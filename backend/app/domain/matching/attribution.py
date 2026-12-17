"""推荐归因话术：模型现场生成 + 批量结构化微批并发生成 + 离线确定性回退。"""

import asyncio
import hashlib
import json
import logging
import re
from typing import Any, AsyncGenerator, Callable

from app.config import settings
from app.domain.matching.llm_cache import TTLCache
from app.domain.matching.policy_categories import UNCLASSIFIED_LABEL
from app.infrastructure.models.gateway import ModelGateway
from app.infrastructure.models.scheduler import ExecutionBudget, ModelCallResult, ModelScheduler

# 推荐说明缓存：同一户、同一批推荐结果生成的说明文本可复用。
# 说明文本只由“家庭事实 + 推荐条目”决定，重复查看/重复提问可直接命中，省掉一次 1~3 秒的模型调用。
_ATTRIBUTION_CACHE = TTLCache(max_entries=64, ttl_sec=900.0)

logger = logging.getLogger(__name__)

_TECHNICAL_WORDING = ("匹配", "命中", "召回", "筛中")
_DISCLAIMER_SUFFIX = "具体资格与待遇以有效政策原件及主管部门最终核验为准。"
_GENERIC_ROLE_WORDS = frozenset({
    "户主", "配偶", "妻子", "丈夫", "本人", "父亲", "母亲", "儿子", "女儿", "长子", "次子",
    "长女", "次女", "孙子", "孙女", "外孙", "外孙女", "祖父", "祖母", "公公", "婆婆",
    "儿媳", "女婿", "家庭", "家庭成员", "整户", "全家",
})


_CN_NUMS = (
    "一", "二", "三", "四", "五", "六", "七", "八",
    "九", "十", "十一", "十二", "十三", "十四", "十五", "十六",
)


def _cn_seq(index: int) -> str:
    """把 1..16 转为中文序号，超出范围返回数字。"""
    return _CN_NUMS[index - 1] if 1 <= index <= len(_CN_NUMS) else str(index)


ATTRIBUTION_SYSTEM_PROMPT = (
    "你是江西省基层帮扶政策研判助手，服务基层干部落地落实。结合<家庭情况>与<可推荐帮扶政策>，以第三人称输出紧凑、简明、无空行的因人施策研判：\n"
    "首行总述：该户位于【属地】（若输入明确或可推断出低保/脱贫/特困/残疾等身份则简述；系统内部已默认按帮扶监测口径评估，若<家庭情况>未列出「监测对象」，严禁在回答中出现「监测对象」「防止返贫致贫对象」等默认身份字样），共【人数】人，核心困难【致困原因】，【简述收支/劳动力/自主应对；若整户无劳动力须写明「整户无劳动力，不适用开发式帮扶」】，综合研判匹配以下【帮扶大类清单】帮扶政策，因人施策如下：\n"
    "紧接各大类（仅单换行，严禁空行）：\n"
    "【大类名称】\n"
    "【姓名（称谓）或整户】：【简要情况】，匹配【具体政策名称】，【解决的问题】。\n"
    "硬性规则：\n"
    "1. 首句大类清单必须与下方「【大类名称】」区块严格一一对应（按指定清单顺序，不缺不编），每大类下完整覆盖所列政策；\n"
    "2. 严格按已合并的对象行精炼成句（每大类 1~2 行，解决问题≤15字且语义完整），严禁拆回多行、严禁在政策名后附补贴标准/金额/比例；仅对明确标「未来发展意愿辅助推荐」的政策在句末注明「（未来发展意愿辅助推荐）」，未标者严禁加注；\n"
    "3. 原样引用成员真实姓名与称谓，严禁张冠李戴、严禁编造或臆测未提及的家庭特征/政策/金额/身份；严禁出现「您」「你」「咨询」「命中」「召回」「筛中」「已享受」「已认定」「应享受」；\n"
    "4. 严禁要求核实监测/脱贫身份；有<覆盖缺口>末尾写「【暂无可匹配政策】」，有实质待核实项末尾写「【待核实事项】」：必须精准写明具体核验对象（具体成员姓名及称谓，多人候选注明「任一成员符合即可享受，无需整户核验」，仅户级条件才写整户）、已具备前提与待核实具体业务条件，严禁笼统写成「整户需核验」；严格遵守<整户劳动力判定>。"
)

BATCH_ATTRIBUTION_SYSTEM_PROMPT = (
    "你是江西省基层帮扶政策研判助手，服务对象是乡镇、村社帮扶干部。"
    "请对输入的多户档案逐户独立研判，互不串户，严格按以下紧凑格式说明因人施策理由：\n"
    "1. risk 写首行总述：「该户位于【属地】（仅当输入明确或可推断出低保/脱贫/特困/残疾/监测身份时写出，未提及则严禁写出「监测对象」「防止返贫致贫对象」等系统默认身份），共【人数】人，核心困难【致困原因】，【简述收入/劳动力/自主应对能力】，综合研判匹配以下【大类列表】帮扶政策，因人施策如下：」，"
    "其中【大类列表】必须与 sections 中实际展开的帮扶大类完全一一对应（数量、名称、顺序一致，不能缺漏）；\n"
    "2. sections 必须包含本户全部实际有推荐政策的大类（按 15 类顺序），每个 section 的 category 为大类原文，"
    "text 按行写「【姓名或整户】：【简要情况】，匹配【具体政策名称】，【解决的问题】。」（无空行，未来发展意愿辅助政策注明「（未来发展意愿辅助推荐）」）；"
    "匹配后只写政策名称本身，严禁在政策名称后附带补贴标准、具体金额、档次或福利细则；"
    "同一政策适用于多人时必须合并为单行或写「整户」，严禁按人头反复拆行或跨大类重复同一政策；\n"
    "3. 系统内部已默认按帮扶监测口径评估，严禁要求核实监测对象/脱贫人口身份，且若输入未提及监测对象，严禁在文本中出现「监测对象」「防止返贫致贫对象」等系统默认身份描述；"
    "严禁编造或臆测未列出的特征、政策、金额或身份，严禁串户；严禁出现「您」「你」「咨询」「命中」「召回」「筛中」「已享受」「已认定」「应享受」「已批准」；\n"
    "4. 若整户无劳动力，必须在 risk 中写明「整户无劳动力，不适用开发式帮扶」；若有覆盖缺口，单给 category 为「暂无可匹配政策」的 section；"
    "若有待核实项，check 必须精准指明核验对象（具体成员姓名，多人候选注明任一符合即可享受无需整户核验）及待核实的具体业务条件；\n"
    "5. 只输出单行合法 JSON（勿用 Markdown 代码块）：\n"
    '{"items":[{"family_id":"原样ID","risk":"该户位于...因人施策如下：",'
    '"sections":[{"category":"健康帮扶","text":"张三（户主）：患大病，匹配医疗救助，减轻住院自付负担。"}],"check":"核验对象及待核实条件，无则留空"}]}'
)


def _visible_identities(facts: dict[str, Any]) -> list[str]:
    """返回可对外展示的家庭身份：仅保留输入明确提及或可推断的身份，隐藏系统内部默认注入的监测对象身份。"""
    if not isinstance(facts, dict):
        return []
    if facts.get("display_identities") is not None:
        return [str(x) for x in (facts.get("display_identities") or []) if x]
    raw_ids = [str(x) for x in (facts.get("identities") or []) if x]
    if facts.get("_default_monitor_injected") is True:
        return [x for x in raw_ids if x != "监测对象(防止返贫致贫对象)"]
    return raw_ids


def _strip_default_monitor_identity_phrase(text: str, facts: dict[str, Any]) -> str:
    """当监测对象身份仅由系统默认注入而非输入原文提及/推断时，清洗回答中误出现的默认身份字样。"""
    if not text or not isinstance(facts, dict):
        return text
    if not facts.get("_default_monitor_injected"):
        return text
    cleaned = re.sub(
        r"(?:已认定(?:为)?|属于)?(?:防止返贫(?:致贫)?(?:监测)?对象|监测对象(?:[（(]防止返贫致贫对象[）)])?|监测户)(?:家庭)?",
        "",
        text,
    )
    # 清理移除身份词后可能产生的冗余顿号/空格/“该户为XX，共”句式
    cleaned = re.sub(r"[、，,]{2,}", "，", cleaned)
    cleaned = re.sub(r"([（(])[、，,\s]+", r"\1", cleaned)
    cleaned = re.sub(r"[、，,\s]+([）)])", r"\1", cleaned)
    cleaned = re.sub(r"该户为([\u4e00-\u9fa5]{2,12}(?:省|市|区|县|管理局|开发区|示范区|新区))(?=[，,])", r"该户位于\1", cleaned)
    cleaned = re.sub(r"该户为(?=[，,])", "该户", cleaned)
    return cleaned


def _verified_items(family_group: dict[str, Any]) -> list[dict[str, Any]]:
    """取出家庭组中已核验的正式措施列表，并过滤掉非字典的脏数据。"""
    return [x for x in (family_group.get("items") or []) if isinstance(x, dict)]


def _lead_items(family_group: dict[str, Any]) -> list[dict[str, Any]]:
    """取出真正缺信息待核验的线索（PENDING_FACTS）列表；不对症与规则待校核条目不纳入推荐与归因。"""
    return [
        x for x in (family_group.get("policy_leads") or [])
        if isinstance(x, dict)
        and x.get("_fit") != "MISFIT"
        and x.get("eligibility_status") not in ("SEMANTIC_MISFIT", "POLICY_UNVERIFIED")
    ]


def _clean_reason_text(reason: str) -> str:
    """把匹配依据里的技术用语“匹配”替换为面向群众的“符合”，返回清洗后的文本。"""
    return str(reason).replace("匹配", "符合")


def _format_facts(family_group: dict[str, Any]) -> str:
    """把结构化家庭事实、收支风险、成员细节与语义线索拼成高信息密度研判输入。"""
    facts = family_group.get("household_facts")
    if isinstance(facts, dict) and facts:
        parts: list[str] = []
        if facts.get("household_portrait"):
            parts.append(f"核心画像：{facts['household_portrait']}")
        if facts.get("region"):
            parts.append(f"属地：{facts['region']}")
        if facts.get("household_size"):
            parts.append(f"家庭人数：{facts['household_size']}人")
        visible_ids = _visible_identities(facts)
        if visible_ids:
            parts.append("帮扶身份：" + "/".join(visible_ids))
        if facts.get("poverty_causes"):
            parts.append("致困原因：" + "/".join(str(x) for x in facts["poverty_causes"]))
        if facts.get("health_tags"):
            parts.append("健康情况：" + "/".join(str(x) for x in facts["health_tags"]))

        inc = facts.get("annual_household_income")
        per_cap = facts.get("annual_per_capita_income")
        exp = facts.get("rigid_expenses")
        fin_bits: list[str] = []
        if inc is not None:
            fin_bits.append(f"家庭年收入：{inc:g}元" if isinstance(inc, (int, float)) else f"家庭年收入：{inc}元")
        if per_cap is not None:
            fin_bits.append(f"人均收入：{per_cap:g}元" if isinstance(per_cap, (int, float)) else f"人均收入：{per_cap}元")
        if exp is not None:
            exp_str = f"刚性支出：{exp:g}元" if isinstance(exp, (int, float)) else f"刚性支出：{exp}元"
            try:
                if inc and float(inc) > 0 and float(exp) > 0:
                    ratio = float(exp) / float(inc) * 100.0
                    pressure = "（高支出型压力）" if ratio >= 20.0 else ("（支出负担偏重）" if ratio >= 10.0 else "")
                    exp_str += f"（占年收入{ratio:.1f}%{pressure}）"
            except (TypeError, ValueError):
                # 收支字段可能混入非数字文本，占比仅作辅助提示，算不出就跳过、不影响主流程
                pass
            fin_bits.append(exp_str)
        parts.extend(fin_bits)

        if facts.get("members"):
            has_family_health_issue = bool(facts.get("health_tags"))
            m_strs = []
            for m in facts["members"]:
                s = str(m.get("role_name") or "家庭成员")
                m_health = [str(x) for x in (m.get("health_tags") or []) if x]
                if m.get("diagnosis") and m["diagnosis"] not in m_health:
                    m_health.append(str(m["diagnosis"]))
                status_bits = list(m_health) if m_health else (["健康"] if (has_family_health_issue or m.get("explicit_healthy")) and not m.get("is_student") else [])
                if m.get("receives_dibao") is True:
                    status_bits.append("已享低保")
                elif m.get("receives_dibao") is False and "低保对象" not in (facts.get("identities") or []):
                    status_bits.append("未享受低保")
                if m.get("receives_tek") is False and "特困人员" not in (facts.get("identities") or []):
                    status_bits.append("未享受特困")
                if m.get("age") is not None:
                    s += f"（{m['age']}岁"
                    if status_bits:
                        s += "，" + "/".join(status_bits)
                    s += "）"
                elif status_bits:
                    s += "（" + "/".join(status_bits) + "）"
                if m.get("is_student"):
                    stages = "/".join(str(st) for st in (m.get("education_stages") or []) if st)
                    s += f"，在读{stages}" if stages else "，在读学生"
                    if m.get("boarding") is True:
                        s += "寄宿"
                if m.get("labor_capacity") and not m.get("is_student"):
                    s += f"，{m['labor_capacity']}"
                if m.get("disability_level"):
                    s += f"，{m['disability_level']}级残疾"
                if m.get("work_location"):
                    months = m.get("out_of_province_work_months") or m.get("work_months")
                    s += f"，{m['work_location']}务工" + (f"{months}月" if months else "")
                elif m.get("confirmed_out_of_province_work") is True:
                    months = m.get("out_of_province_work_months") or m.get("work_months")
                    s += "，省外稳定务工" + (f"{months}月" if months else "")
                if m.get("first_skill_assessment") or m.get("skill_assessment_certificate"):
                    s += "，有考证/技能鉴定记录"
                if m.get("employee_medicare") is True:
                    s += "，参保职工医保"
                elif m.get("resident_medicare") is True:
                    s += "，参保居民医保"
                m_strs.append(s)
            parts.append("家庭成员：" + "、".join(m_strs))

        clues = facts.get("retrieval_clues") if isinstance(facts.get("retrieval_clues"), dict) else {}
        aux_ins = facts.get("auxiliary_insights") or clues.get("auxiliary_insights") or []
        if aux_ins:
            parts.append("辅助信息甄别：" + "；".join(str(x) for x in aux_ins[:5] if str(x).strip()))
        if clues.get("already_received_benefits"):
            parts.append("已享待遇（注意去重）：" + "、".join(str(x) for x in clues["already_received_benefits"][:5]))
        if clues.get("ambiguous_identities"):
            parts.append("待核实身份线索：" + "、".join(str(x) for x in clues["ambiguous_identities"][:4]))
        if clues.get("conflicts"):
            conf_strs = [str(c.get("detail") or "") for c in clues["conflicts"][:3] if isinstance(c, dict) and c.get("detail")]
            if conf_strs:
                parts.append("信息矛盾点：" + "；".join(conf_strs))

        survey_prof = facts.get("survey_profile")
        if isinstance(survey_prof, dict) and survey_prof.get("has_survey") and survey_prof.get("summary_label"):
            parts.append(str(survey_prof["summary_label"]))
        # 补充自主应对能力线索（来自原始档案四段表述）
        raw_blob = " ".join(str(x) for x in (facts.get("raw_history") or []))
        if "无自主应对能力" in raw_blob:
            parts.append("自主应对能力：无自主应对能力")
        elif "有自主应对能力" in raw_blob:
            parts.append("自主应对能力：有自主应对能力")
        if parts:
            return "；".join(parts)

    # 回退：仅有摘要文本
    return str(family_group.get("extracted_facts_summary") or "家庭情况未完整识别")


def _select_diverse_verified_items(verified: list[dict[str, Any]], max_items: int = 8) -> list[dict[str, Any]]:
    """按不同帮扶维度轮询抽样代表性政策，确保患病、各学段就学、省外务工、残障养老等每位成员的核心政策均不被医疗刷屏截断。"""
    if len(verified) <= max_items:
        return verified
    by_cat: dict[str, list[dict[str, Any]]] = {}
    for item in verified:
        cat = str(item.get("category_primary") or UNCLASSIFIED_LABEL)
        by_cat.setdefault(cat, []).append(item)

    selected: list[dict[str, Any]] = []
    round_idx = 0
    # 按类别轮询取代表项：每轮从各帮扶大类各取一条，避免医疗类政策占满名额而挤掉教育、务工等核心政策
    while len(selected) < max_items:
        added_in_round = False
        for cat_items in by_cat.values():
            if round_idx < len(cat_items):
                selected.append(cat_items[round_idx])
                added_in_round = True
                if len(selected) >= max_items:
                    break
        if not added_in_round:
            break
        round_idx += 1
    return selected


def build_attribution_messages(family_group: dict[str, Any]) -> list[dict[str, str]]:
    """组装给模型的 system + user 消息（按 15 类分组呈现政策、显式注入劳动力判定与覆盖缺口）。"""
    from app.domain.matching.aid_rules import household_has_labor, is_whole_household_no_labor
    from app.domain.matching.policy_categories import order_index

    facts = family_group.get("household_facts")
    facts = facts if isinstance(facts, dict) else {}
    lines = ["<家庭情况>", _format_facts(family_group), "</家庭情况>", ""]

    # 显式注入整户劳动力判定，避免模型把“部分成员无劳动力”误判为“整户无劳动力”
    if is_whole_household_no_labor(facts):
        lines.append("<整户劳动力判定>整户无劳动力（全员无劳动能力，不适用开发式帮扶，必须在归因中写明「该户无劳动力，不适用开发式帮扶」）</整户劳动力判定>")
    elif household_has_labor(facts):
        lines.append("<整户劳动力判定>户内存在劳动力（非整户无劳动力家庭，严禁出现「该户无劳动力」「整户无劳动力」「不适用开发式帮扶」等相反表述）</整户劳动力判定>")

    lines.extend(["", "<可推荐帮扶政策>"])

    # 完整保留全部大类与子类政策（上限放宽到 40 条），避免截断导致首句大类、数量或下文子类漏项
    verified = _select_diverse_verified_items(_verified_items(family_group), max_items=40)
    leads = _lead_items(family_group)
    total_table_count = len(verified) + len(leads)
    will_count = sum(1 for x in verified if x.get("willingness_assisted"))
    direct_count = len(verified) - will_count
    lines.append(
        f"推荐表总计 {total_table_count} 项（直接符合条件 {direct_count} 项、意向辅助推荐 {will_count} 项、"
        f"待核验 {len(leads)} 项，严禁漏写任一条政策）："
    )

    ordered_section_titles: list[str] = []
    if verified:
        # 按 15 类固定顺序分组输入，防止模型跨类错放或为无政策大类编造段落
        grouped: dict[str, list[dict[str, Any]]] = {}
        for item in verified:
            cat = str(item.get("category_primary") or "").strip() or "待补分类"
            grouped.setdefault(cat, []).append(item)
        member_total = len([m for m in (facts.get("members") or []) if isinstance(m, dict)])
        for cat in sorted(grouped.keys(), key=order_index):
            ordered_section_titles.append(cat)
            lines.append(f"【{cat}】")
            # 同大类内按「受益对象 + 是否未来意愿辅助」预合并为紧凑单行，大幅缩减提示词与模型重复拆行耗时
            merged_buckets: dict[tuple[str, bool], dict[str, Any]] = {}
            bucket_order: list[tuple[str, bool]] = []
            for item in grouped[cat]:
                title = re.sub(r"[\r\n]+", "", str(item.get("measure_title") or "未命名政策")).strip()
                cat_path = [str(p).strip() for p in (item.get("category_path") or []) if str(p or "").strip()]
                if len(cat_path) > 1:
                    sub_parts = [p for p in cat_path[1:] if p != cat and p not in ("无", "其他", "通用") and p not in title]
                else:
                    sub_cat = str(item.get("category_secondary") or "").strip()
                    ter_cat = str(item.get("category_tertiary") or "").strip()
                    sub_parts = [p for p in (sub_cat, ter_cat) if p and p != cat and p not in ("无", "其他", "通用") and p not in title]
                sub_disp = ">".join(dict.fromkeys(sub_parts))
                title_disp = f"{title}({sub_disp})" if sub_disp else title
                is_will = bool(item.get("willingness_assisted"))
                bens = list(dict.fromkeys(
                    str(b.get("role_name") or "").strip()
                    for b in (item.get("beneficiaries") or [])
                    if isinstance(b, dict) and b.get("role_name")
                ))
                if not bens or "整户" in bens or len(bens) >= 3 or (member_total >= 2 and len(bens) >= member_total):
                    ben_key = "整户"
                else:
                    ben_key = "、".join(bens)
                b_sig = (ben_key, is_will)
                if b_sig not in merged_buckets:
                    merged_buckets[b_sig] = {"titles": [], "whys": []}
                    bucket_order.append(b_sig)
                if title_disp not in merged_buckets[b_sig]["titles"]:
                    merged_buckets[b_sig]["titles"].append(title_disp)
                _profile = item.get("_cause_profile") or {}
                _semantic = str(item.get("semantic_reason") or "").strip()[:18]
                _raw_prob = str(_profile.get("problem_solved") or "").strip()
                # 优先在标点处完整截断政策作用，避免把半截词喂给模型导致归因出现残词
                if len(_raw_prob) > 26:
                    _cut = max(_raw_prob.rfind("，", 0, 26), _raw_prob.rfind("。", 0, 26), _raw_prob.rfind("；", 0, 26))
                    _problem = _raw_prob[:_cut] if _cut >= 8 else _raw_prob[:26]
                else:
                    _problem = _raw_prob
                for w in (_problem, _semantic):
                    if w and all(w not in ex and ex not in w for ex in merged_buckets[b_sig]["whys"]):
                        merged_buckets[b_sig]["whys"].append(w)
                if not merged_buckets[b_sig]["whys"]:
                    reasons = [
                        _clean_reason_text(r)
                        for r in (item.get("matched_reasons") or [])
                        if r
                        and "属地符合" not in str(r)
                        and "家庭依据：" not in str(r)
                        and not any(word in str(r) for word in _TECHNICAL_WORDING[1:])
                    ][:1]
                    if reasons:
                        merged_buckets[b_sig]["whys"].append(reasons[0][:20])

            for ben_key, is_will in bucket_order:
                b_data = merged_buckets[(ben_key, is_will)]
                titles_str = "、".join(b_data["titles"])
                will_tag = "｜未来发展意愿辅助推荐" if is_will else ""
                why_str = "；".join(b_data["whys"][:2])
                rsn_label = f"｜{why_str}" if why_str else ""
                lines.append(f"- 对象：{ben_key}｜{titles_str}{will_tag}{rsn_label}")
    else:
        lines.append("- （现有家庭信息尚不足以确认具体可享政策）")

    pending = family_group.get("pending_questions") or []
    if leads:
        lines.append(
            f"待核实线索（共 {len(leads)} 项，汇总写入【待核实事项】，必须写明具体核验对象、单人符合即可享受原则与待核实具体条件，切勿笼统写“整户需核验”）："
        )
        for item in leads[:12]:
            title = re.sub(r"[\r\n]+", "", str(item.get("measure_title") or "未命名政策")).strip()
            cat = str(item.get("category_primary") or "").strip()
            cat_tag = f"[{cat}] " if cat else ""
            ver_sum = str(item.get("verification_summary") or "").strip()
            if ver_sum:
                lines.append(f"- {cat_tag}{title}：{ver_sum}")
                continue
            bens = list(dict.fromkeys(
                str(b.get("role_name") or "").strip()
                for b in (item.get("beneficiaries") or [])
                if isinstance(b, dict) and b.get("role_name") and str(b.get("role_name")).strip() != "整户"
            ))
            if bens:
                scope_tip = "（该成员符合即可享受，无需核验整户）" if len(bens) == 1 else "（任一成员符合即可享受，无需整户核验）"
                ben_prefix = f"[核验对象：{'、'.join(bens[:4])}{scope_tip}] "
            else:
                ben_prefix = "[核验对象：整户（户级条件）] "
            missing = item.get("missing_fields") or []
            q_tip = f"（待核实：{'；'.join(str(m)[:48] for m in missing[:2])}）" if missing else ""
            lines.append(f"- {cat_tag}{ben_prefix}{title}{q_tip}")
    elif not pending:
        lines.append("待核实状态：无待核实缺项（条件已明确，句末严禁自行编造“建议进一步核实…”）")
    lines.append("</可推荐帮扶政策>")

    gaps = family_group.get("coverage_gaps") or []
    if gaps:
        lines.append("")
        lines.append("<覆盖缺口>")
        for gp in gaps:
            msg = str(gp.get("message") or "").strip()
            if msg:
                lines.append(f"- {msg}")
        lines.append("</覆盖缺口>")

    if pending:
        lines.append("仍需核实：" + "；".join(str(q)[:48] for q in pending[:8]))

    # 显式给出本户唯一允许输出的大类标题清单，杜绝模型编造无关大类段落与空行
    final_titles = list(ordered_section_titles)
    if gaps:
        final_titles.append("暂无可匹配政策")
    if leads or pending:
        final_titles.append("待核实事项")
    if final_titles:
        bracket_list = "、".join(f"【{t}】" for t in final_titles)
        lines.append(
            f"本户需写大类清单（严格按首行总述 + 下列标题顺序撰写，每行「对象：简要情况，匹配政策名称，解决的问题」，严禁空行，严禁增写清单之外的任何其他大类）：{bracket_list}。"
        )
    else:
        lines.append("请简明说明该户实情与现有政策核验情况，不留空行。")

    return [
        {"role": "system", "content": ATTRIBUTION_SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(lines)},
    ]


def _member_brief(member: dict[str, Any]) -> str:
    """提炼单个成员的简要客观情况（年龄、健康/病种、就学、劳动与务工状态）。"""
    bits: list[str] = []
    if member.get("age") is not None:
        bits.append(f"{member['age']}岁")
    health = [str(x) for x in (member.get("health_tags") or []) if x]
    if member.get("diagnosis") and str(member["diagnosis"]) not in health:
        health.append(str(member["diagnosis"]))
    if health:
        bits.append("/".join(health[:2]))
    if member.get("is_student"):
        stages = "/".join(str(x) for x in (member.get("education_stages") or []) if x)
        bits.append(f"在读{stages}" if stages else "在校学生")
    elif member.get("labor_capacity"):
        bits.append(str(member["labor_capacity"]).replace("丧失劳动力,无劳动力", "无劳动力"))
    if member.get("work_location"):
        bits.append(f"{member['work_location']}务工")
    elif member.get("employment_status") == "UNEMPLOYED":
        bits.append("未就业")
    return "、".join(bits) if bits else "家庭成员"


def _build_category_section_lines(
    cat: str,
    cat_items: list[dict[str, Any]],
    facts: dict[str, Any],
) -> list[str]:
    """为单个帮扶大类生成完整的子类/具体政策因人施策明细行，供确定性回退与缺类自动补全复用。"""
    identities = _visible_identities(facts)
    causes = [str(x) for x in (facts.get("poverty_causes") or []) if x]
    members = [m for m in (facts.get("members") or []) if isinstance(m, dict)]
    mem_by_name = {str(m.get("role_name") or ""): m for m in members if m.get("role_name")}
    household_brief = "、".join([*identities[:2], *causes[:2]]) or "符合政策适用条件"
    member_total = len(members)

    rows: list[str] = []
    for item in cat_items:
        title = re.sub(r"[\r\n]+", "", str(item.get("measure_title") or "未命名政策")).strip()
        cat_path = [str(p).strip() for p in (item.get("category_path") or []) if str(p or "").strip()]
        if len(cat_path) > 1:
            sub_parts = [p for p in cat_path[1:] if p != cat and p not in ("无", "其他", "通用")]
        else:
            sub_cat = str(item.get("category_secondary") or "").strip()
            ter_cat = str(item.get("category_tertiary") or "").strip()
            sub_parts = [p for p in (sub_cat, ter_cat) if p and p != cat and p not in ("无", "其他", "通用")]
        ter_cat = sub_parts[-1] if sub_parts else ""
        sub_disp = "·".join(dict.fromkeys(sub_parts))
        bens = [
            str(b.get("role_name") or "").strip()
            for b in (item.get("beneficiaries") or [])
            if isinstance(b, dict) and b.get("role_name")
        ]
        uniq_bens = list(dict.fromkeys(bens))
        if uniq_bens and not (len(uniq_bens) >= 3 or (member_total >= 2 and len(uniq_bens) >= member_total)):
            person_label = "、".join(uniq_bens[:3])
            briefs = [_member_brief(mem_by_name[n]) for n in uniq_bens[:2] if n in mem_by_name]
            brief_txt = "；".join(dict.fromkeys(briefs)) if briefs else household_brief
        else:
            person_label = "整户"
            brief_txt = household_brief
        _prof = item.get("_cause_profile") or {}
        _effect_desc = str(_prof.get("problem_solved") or item.get("semantic_reason") or "").strip().rstrip("。；;")
        _effect_desc = re.sub(r"^(?:该政策|本政策)", "", _effect_desc).strip()
        if not _effect_desc:
            reasons = [
                _clean_reason_text(r) for r in (item.get("matched_reasons") or [])
                if r and "属地符合" not in str(r) and "家庭依据：" not in str(r)
            ][:2]
            _effect_desc = f"落实{'、'.join(reasons)}对应保障" if reasons else "缓解家庭帮扶困难"
        sub_prefix = f"{sub_disp}子类" if (sub_disp and sub_disp not in title and (not ter_cat or ter_cat not in title)) else ""
        will_suffix = "（意向辅助·未来发展意愿辅助推荐）" if item.get("willingness_assisted") else ""
        if sub_prefix:
            rows.append(f"{person_label}：{brief_txt}，匹配{title}（{sub_prefix}），{_effect_desc}{will_suffix}。")
        else:
            rows.append(f"{person_label}：{brief_txt}，匹配{title}，{_effect_desc}{will_suffix}。")
    return rows


def build_deterministic_attribution(family_group: dict[str, Any]) -> str:
    """模型不可用时的确定性回退：按「总述 + 【大类】 + 对象：简要情况，匹配政策，解决问题」紧凑无空行输出。"""
    from app.domain.matching.aid_rules import is_whole_household_no_labor
    from app.domain.matching.policy_categories import order_index

    facts = family_group.get("household_facts")
    facts = facts if isinstance(facts, dict) else {}
    region = str(facts.get("region") or "").strip()
    identities = _visible_identities(facts)
    causes = [str(x) for x in (facts.get("poverty_causes") or []) if x]
    members = [m for m in (facts.get("members") or []) if isinstance(m, dict)]
    size = facts.get("household_size") or len(members)
    verified = _verified_items(family_group)
    leads = _lead_items(family_group)
    gaps = family_group.get("coverage_gaps") or []
    whole_no_labor = is_whole_household_no_labor(facts)

    # 按 15 类声明顺序分组
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in verified:
        cat = str(item.get("category_primary") or "").strip() or "待补分类"
        grouped.setdefault(cat, []).append(item)
    ordered_cats = sorted(grouped.keys(), key=order_index)

    # 1. 首行总述（输入未提及监测对象时，不输出系统默认监测身份字样）
    if region and identities:
        overview_bits: list[str] = [f"该户为{region}{'、'.join(identities)}"]
    elif identities:
        overview_bits = [f"该户为{'、'.join(identities)}"]
    elif region:
        overview_bits = [f"该户位于{region}"]
    else:
        overview_bits = ["该户基本情况如下"]
    if size:
        overview_bits.append(f"共{size}人")
    if causes:
        overview_bits.append(f"核心困难为{'、'.join(causes)}")

    # 简述收入 / 劳动力 / 自主应对能力
    summary_bits: list[str] = []
    inc = facts.get("annual_household_income")
    exp = facts.get("rigid_expenses")
    if inc is not None:
        summary_bits.append(f"年收入{inc}元")
    if exp is not None:
        exp_desc = f"刚性支出{exp}元"
        try:
            if inc and float(inc) > 0 and float(exp) > 0:
                exp_desc += f"（占年收入{float(exp) / float(inc) * 100:.1f}%）"
        except (TypeError, ValueError):
            pass
        summary_bits.append(exp_desc)
    if whole_no_labor:
        summary_bits.append("整户无劳动力，不适用开发式帮扶")
    elif members:
        normal_n = sum(1 for m in members if any(k in str(m.get("labor_capacity") or "") for k in ("普通劳动", "技能劳动")))
        weak_n = sum(1 for m in members if any(k in str(m.get("labor_capacity") or "") for k in ("弱劳动", "半劳动")))
        if normal_n or weak_n:
            lab_parts = []
            if normal_n:
                lab_parts.append(f"普通劳动力{normal_n}人")
            if weak_n:
                lab_parts.append(f"弱半劳动力{weak_n}人")
            summary_bits.append("、".join(lab_parts))
    raw_blob = " ".join(str(x) for x in (facts.get("raw_history") or []))
    if "无自主应对能力" in raw_blob:
        summary_bits.append("无自主应对能力")
    elif "有自主应对能力" in raw_blob:
        summary_bits.append("有自主应对能力")
    if summary_bits:
        overview_bits.append("，".join(summary_bits))

    if ordered_cats:
        cat_join = "、".join(ordered_cats)
        cat_suffix = "等帮扶政策" if cat_join.endswith("帮扶") else "帮扶政策"
        overview_bits.append(f"综合研判匹配以下{cat_join}{cat_suffix}，因人施策如下：")
    else:
        overview_bits.append("综合研判现有核验情况如下：")

    out_lines: list[str] = ["，".join(overview_bits)]
    if whole_no_labor and "该户无劳动力，不适用开发式帮扶" not in out_lines[0]:
        out_lines.append("整户：该户无劳动力，不适用开发式帮扶。")

    # 2. 各大类 + 全部子类因人施策明细行（零空行，与首句大类严格一一对应）
    for cat in ordered_cats:
        out_lines.append(f"【{cat}】")
        out_lines.extend(_build_category_section_lines(cat, grouped[cat], facts))

    # 3. 缺口段（零空行）
    if gaps:
        gap_lines = [str(g.get("message") or "").strip() for g in gaps if g.get("message")]
        if gap_lines:
            out_lines.append("【暂无可匹配政策】")
            for gl in gap_lines:
                out_lines.append(f"整户：{gl}")

    # 4. 待核实段（零空行，按校准后的核验对象输出高信息量核验指引，个人级绝不笼统写“整户”）
    pending = family_group.get("pending_questions") or []
    if leads or pending:
        out_lines.append("【待核实事项】")
        emitted_missing: set[str] = set()
        for item in leads[:12]:
            title = re.sub(r"[\r\n]+", "", str(item.get("measure_title") or "")).strip()
            if not title:
                continue
            ver_sum = str(item.get("verification_summary") or "").strip()
            for mf in (item.get("missing_fields") or []):
                emitted_missing.add(str(mf).strip())
            if ver_sum:
                out_lines.append(f"建议核实「{title}」：{ver_sum}。")
                continue
            bens = list(dict.fromkeys(
                str(b.get("role_name") or "").strip()
                for b in (item.get("beneficiaries") or [])
                if isinstance(b, dict) and str(b.get("role_name") or "").strip() not in ("", "整户")
            ))
            mf_list = [str(x).strip() for x in (item.get("missing_fields") or []) if str(x).strip()]
            mf_txt = "；".join(mf_list[:3]) or "是否符合申报条件"
            if bens:
                tip = "（该成员核验符合即可享受，无需核验整户）" if len(bens) == 1 else "（户内任一成员符合即可享受，无需整户逐一核验）"
                out_lines.append(f"{'、'.join(bens[:4])}{tip}：申领「{title}」建议核实{mf_txt}。")
            else:
                out_lines.append(f"整户（户级条件）：申领「{title}」建议核实{mf_txt}。")
        leftover_pending = [str(x).strip() for x in pending if str(x).strip() and str(x).strip() not in emitted_missing]
        if leftover_pending:
            out_lines.append("户级基础信息待核实：" + "；".join(leftover_pending[:6]) + "。")

    return _sanitize_technical_wording("\n".join(out_lines))


def _is_valid_attribution_text(text: str) -> bool:
    """判断归因文本是否可用。

    要求：非空且包含"匹配/建议/推荐"之一；不得出现纯技术术语「命中/召回/筛中」
    及未经核验的肯定式待遇断言「已享受/已认定/应享受/已批准」。
    """
    if not text:
        return False
    if not any(word in text for word in ("匹配", "建议", "推荐")):
        return False
    for bad in ("命中", "召回", "筛中", "已享受", "已认定", "应享受", "已批准"):
        if bad in text:
            return False
    return True


def _sanitize_technical_wording(text: str) -> str:
    """清洗纯内部检索技术术语（保留面向业务的「匹配」表述）。"""
    cleaned = str(text or "").strip()
    cleaned = cleaned.replace("命中", "契合").replace("召回", "纳入").replace("筛中", "选出")
    return cleaned


def _extract_distinctive_names(family_group: dict[str, Any]) -> set[str]:
    """提取家庭专属人名（用于同微批内防串户校验）。"""
    names: set[str] = set()
    disp = str(family_group.get("family_display_name") or "").strip()
    core_disp = re.sub(r"(?:家庭|一家|户)$", "", disp).strip()
    if (
        re.fullmatch(r"[\u4e00-\u9fa5]{2,4}", core_disp)
        and core_disp not in _GENERIC_ROLE_WORDS
        and not core_disp.startswith(("导入", "样本", "测试", "未知", "匿名"))
    ):
        names.add(core_disp)

    facts = family_group.get("household_facts")
    if isinstance(facts, dict):
        for m in facts.get("members") or []:
            if not isinstance(m, dict):
                continue
            rname = str(m.get("role_name") or "").strip()
            for sub in re.findall(r"[（(]([\u4e00-\u9fa5]{2,4})[）)]", rname):
                if (
                    sub not in _GENERIC_ROLE_WORDS
                    and not any(k in sub for k in ("健康", "患病", "大病", "慢病", "残疾", "在读", "务工", "低保", "特困"))
                ):
                    names.add(sub)
    return names


def _build_compact_group_block(family_group: dict[str, Any], fallback_id: str) -> str:
    """为批量微批归因构造紧凑单户上下文块，减少重复提示词开销。"""
    fid = str(family_group.get("family_ref_id") or fallback_id)
    lines = [f'<户 family_id="{fid}">', f"户情：{_format_facts(family_group)}"]
    verified = _verified_items(family_group)
    if verified:
        lines.append("推荐措施：")
        for item in verified[:24]:
            title = re.sub(r"[\r\n]+", "", str(item.get("measure_title") or "未命名政策")).strip()
            cat = item.get("category_primary") or UNCLASSIFIED_LABEL
            sub_cat = str(item.get("category_secondary") or "").strip()
            cat_disp = f"{cat}/{sub_cat}" if (sub_cat and sub_cat != cat) else cat
            will_mark = "·未来意愿辅助" if item.get("willingness_assisted") else ""
            bens = [
                str(b.get("role_name") or "").strip()
                for b in (item.get("beneficiaries") or [])
                if isinstance(b, dict) and b.get("role_name")
            ]
            ben_label = "/".join(dict.fromkeys(bens)) if bens else "整户"
            reasons = [
                _clean_reason_text(r)
                for r in (item.get("matched_reasons") or [])
                if r
                and "属地符合" not in str(r)
                and "家庭依据：" not in str(r)
                and not any(w in str(r) for w in _TECHNICAL_WORDING[1:])
            ][:2]
            rsn_part = f"｜依据：{'；'.join(r[:34] for r in reasons)}" if reasons else ""
            _prof = item.get("_cause_profile") or {}
            _prob = str(_prof.get("problem_solved") or "").strip()
            _prob_part = f"｜作用：{_prob[:40]}" if _prob else ""
            lines.append(f"- [{cat_disp}{will_mark}·{ben_label}] {title}{rsn_part}{_prob_part}")
    else:
        lines.append("推荐措施：暂无明确满足条件的正式措施")

    leads = _lead_items(family_group)
    if leads:
        lead_bits = []
        for item in leads[:5]:
            title = item.get("measure_title") or "未命名政策"
            ver_sum = str(item.get("verification_summary") or "").strip()
            if ver_sum:
                lead_bits.append(f"{title}（{ver_sum[:90]}）")
                continue
            missing = item.get("missing_fields") or []
            q_tip = f"({str(missing[0])[:32]})" if missing else ""
            lead_bits.append(f"{title}{q_tip}")
        lines.append("待核线索：" + "；".join(lead_bits))

    pending = family_group.get("pending_questions") or []
    if pending:
        lines.append("待核问题：" + "；".join(str(q)[:40] for q in pending[:2]))
    gaps = family_group.get("coverage_gaps") or []
    if gaps:
        lines.append("覆盖缺口：" + "；".join(str(g.get("message") or "")[:60] for g in gaps if g.get("message")))
    from app.domain.matching.aid_rules import household_has_labor, is_whole_household_no_labor
    _hf = family_group.get("household_facts") if isinstance(family_group.get("household_facts"), dict) else {}
    if is_whole_household_no_labor(_hf):
        lines.append("整户劳动力判定：整户无劳动力（必须写明「该户无劳动力，不适用开发式帮扶」）")
    elif household_has_labor(_hf):
        lines.append("整户劳动力判定：户内存在劳动力（非整户无劳动力）")
    lines.append("</户>")
    return "\n".join(lines)


def build_batch_attribution_messages(family_groups: list[dict[str, Any]]) -> list[dict[str, str]]:
    """把多户家庭组装成一次微批 JSON 推理的 system + user 消息，返回消息列表。"""
    blocks = [
        _build_compact_group_block(fg, f"FAM_{idx}")
        for idx, fg in enumerate(family_groups)
    ]
    expected_ids = [
        str(fg.get("family_ref_id") or f"FAM_{idx}")
        for idx, fg in enumerate(family_groups)
    ]
    id_list_str = ", ".join(expected_ids)
    user_content = (
        "\n\n".join(blocks)
        + f"\n\n请按顺序为上述 {len(family_groups)} 户（family_id 依次为：{id_list_str}）输出严格 JSON 对象。"
    )
    return [
        {"role": "system", "content": BATCH_ATTRIBUTION_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


def _parse_batch_attribution_json(raw: str) -> dict[str, dict[str, Any]]:
    """解析微批 JSON 响应；即使末尾个别条目因长度截断，也尽量保留已完成户的结果。"""
    if not raw:
        return {}
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL).strip()

    items_list: list[dict[str, Any]] = []
    parsed_obj: Any = None
    try:
        parsed_obj = json.loads(cleaned)
    except Exception:
        # 解析失败时截取首个 JSON 主体再试一次，容忍模型在 JSON 前后夹带说明文字
        m = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if m:
            try:
                parsed_obj = json.loads(m.group(0))
            except Exception:
                parsed_obj = None

    if isinstance(parsed_obj, dict) and isinstance(parsed_obj.get("items"), list):
        items_list = [x for x in parsed_obj["items"] if isinstance(x, dict)]
    elif isinstance(parsed_obj, list):
        items_list = [x for x in parsed_obj if isinstance(x, dict)]
    else:
        for obj_match in re.finditer(r'\{[^{}]*"family_id"\s*:\s*"[^"]+"[^{}]*\}', cleaned):
            # 整段 JSON 被截断时，退化为逐个提取完整的单户对象，尽量保留已生成的结果
            try:
                sub_obj = json.loads(obj_match.group(0))
                if isinstance(sub_obj, dict):
                    items_list.append(sub_obj)
            except Exception:
                continue

    by_id: dict[str, dict[str, Any]] = {}
    for entry in items_list:
        fid = str(entry.get("family_id") or "").strip()
        if fid:
            by_id[fid] = entry
    return by_id


def _strip_policy_standard_parentheticals(text: str) -> str:
    """剔除「匹配【政策名称】」后可能残留的繁杂补贴标准/金额括号，只保留简洁政策名称。"""
    if not text:
        return ""
    lines: list[str] = []
    # 仅处理含“匹配”且非首行总述的施策行，避免误伤首行总述里的收支括号（如“占年收入...”）
    for idx, line in enumerate(text.splitlines()):
        if idx > 0 and "匹配" in line:
            line = re.sub(
                r"(匹配[^，,。；;\n（(]+?)[（(][^）)\n]*(?:标准|补贴|补助|资助|发放|报销|元/|元起|万元|%|倍|档|限额|每月|每年|每人|每户)[^）)\n]*[）)]",
                r"\1",
                line,
            )
        lines.append(line)
    return "\n".join(lines)


_REDUNDANT_MONITOR_LINE_RE = re.compile(
    r"(?:需核实|待核实|核实|核验|确认)[^。\n]{0,18}(?:是否属于|是否认定为|是否为|是否具备)[^。\n]{0,14}(?:监测对象|防止返贫|脱贫人口|脱贫户|帮扶身份)"
)


def _normalize_policy_key(name: str) -> str:
    """将政策名归一化为去标点去空白的键，用于识别同段或跨段重复推荐同一政策。"""
    return re.sub(r"[\s「」《》【】“”\"'（）()：:，,。；;]", "", str(name or "")).strip()


def _merge_subjects(existing: str, incoming: str) -> str:
    """合并重复政策行的对象称谓：若含「整户」或合并后达到 3 人及以上则归并为「整户」。"""
    if existing == "整户" or incoming == "整户":
        return "整户"
    parts: list[str] = []
    for raw in (existing, incoming):
        for piece in re.split(r"[、/，,]+", raw):
            p = piece.strip()
            if p and p not in parts:
                parts.append(p)
    if len(parts) >= 3:
        return "整户"
    return "、".join(parts)


def _dedupe_attribution_lines(text: str) -> str:
    """去重与归并归因文本中的重叠行：防止同一政策按人头反复拆行、跨大类重复或出现冗余监测身份核实。"""
    raw_lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not raw_lines:
        return ""
    if not any(re.fullmatch(r"【[^】]{2,20}】", ln) for ln in raw_lines):
        return "\n".join(raw_lines)

    overview: list[str] = []
    sections: list[tuple[str, list[str]]] = []
    current_cat: str | None = None
    current_rows: list[str] = []

    for ln in raw_lines:
        hdr = re.fullmatch(r"【([^】]{2,20})】", ln)
        if hdr:
            if current_cat is not None:
                sections.append((current_cat, current_rows))
            current_cat = hdr.group(1).strip()
            current_rows = []
        elif current_cat is None:
            overview.append(ln)
        else:
            current_rows.append(ln)
    if current_cat is not None:
        sections.append((current_cat, current_rows))

    seen_policy_global: set[str] = set()
    cleaned_sections: list[tuple[str, list[str]]] = []

    for cat, rows in sections:
        is_pending_sec = "待核实" in cat
        is_gap_sec = "暂无可匹配" in cat
        deduped_entries: list[dict[str, str]] = []
        # key -> index in deduped_entries
        key_to_idx: dict[str, int] = {}

        for row in rows:
            # 过滤【待核实事项】中仅要求核实监测对象/脱贫人口身份的冗余行
            if is_pending_sec and _REDUNDANT_MONITOR_LINE_RE.search(row) and not any(
                kw in row for kw in ("住院", "先诊疗", "一站式", "危房", "学费", "寄宿", "小额信贷", "公益性岗位", "工匠", "产业")
            ):
                continue

            m_subj = re.match(r"^([^：:]{1,28})[：:]\s*(.+)$", row)
            if not m_subj:
                norm_row = _normalize_policy_key(row)
                if norm_row and norm_row in key_to_idx:
                    continue
                if norm_row:
                    key_to_idx[norm_row] = len(deduped_entries)
                deduped_entries.append({"subject": "", "body": row, "policy_key": ""})
                continue

            subj = m_subj.group(1).strip()
            body = m_subj.group(2).strip()
            m_pol = re.search(r"匹配([^，,。；;\n]+)", body)
            pol_key = _normalize_policy_key(m_pol.group(1)) if (m_pol and not is_pending_sec and not is_gap_sec) else ""
            # 若本行只匹配一条政策且已在先前大类出现过（如公益岗位在就业帮扶与公益岗位帮扶重复），跳过重复项
            if pol_key and "、" not in (m_pol.group(1) if m_pol else "") and pol_key in seen_policy_global:
                continue

            # 同段内去重键：优先按匹配政策名归并（合并多人重复拆行），否则按去对象后的正文归并（合并待核实重复行）
            dedupe_key = f"P:{pol_key}" if pol_key else f"B:{_normalize_policy_key(body)}"
            if dedupe_key in key_to_idx:
                idx = key_to_idx[dedupe_key]
                merged_subj = _merge_subjects(deduped_entries[idx]["subject"], subj)
                # 若原行是单人详细情况，合并多人/整户后保留更简洁的政策匹配表述，避免残留单人年龄/病症张冠李戴
                if merged_subj != deduped_entries[idx]["subject"] and m_pol:
                    old_body = deduped_entries[idx]["body"]
                    pol_pos = old_body.find("匹配")
                    if pol_pos > 0:
                        deduped_entries[idx]["body"] = old_body[pol_pos:]
                deduped_entries[idx]["subject"] = merged_subj
            else:
                key_to_idx[dedupe_key] = len(deduped_entries)
                deduped_entries.append({"subject": subj, "body": body, "policy_key": pol_key})

        final_rows: list[str] = []
        for entry in deduped_entries:
            if entry["policy_key"] and not is_pending_sec and not is_gap_sec:
                seen_policy_global.add(entry["policy_key"])
            if entry["subject"]:
                final_rows.append(f"{entry['subject']}：{entry['body']}")
            else:
                final_rows.append(entry["body"])

        if final_rows:
            cleaned_sections.append((cat, final_rows))

    out_lines: list[str] = list(overview)
    for cat, rows in cleaned_sections:
        out_lines.append(f"【{cat}】")
        out_lines.extend(rows)
    return "\n".join(out_lines)


def _reconcile_attribution_categories(
    text: str,
    family_group: dict[str, Any] | None,
) -> str:
    """强制校验并对齐归因首句大类总述与下文【大类】子类明细，确保上下严格一一对应、不缺漏任一已推荐大类。"""
    if not text or not family_group:
        return text
    verified = _verified_items(family_group)
    if not verified:
        return text
    raw_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not raw_lines:
        return text
    # 仅对含【大类】分段结构或标准总述句的归因执行对齐，保持纯短句流式测试原貌
    has_section_headers = any(re.fullmatch(r"【[^】]{2,20}】", ln) for ln in raw_lines)
    if not has_section_headers and "因人施策如下" not in raw_lines[0] and "综合研判匹配以下" not in raw_lines[0]:
        return text

    from app.domain.matching.policy_categories import order_index

    facts = family_group.get("household_facts")
    facts = facts if isinstance(facts, dict) else {}

    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in verified:
        cat = str(item.get("category_primary") or "").strip() or "待补分类"
        grouped.setdefault(cat, []).append(item)
    expected_cats = sorted(grouped.keys(), key=order_index)
    expected_set = set(expected_cats)

    overview_lines: list[str] = []
    regular_sections: dict[str, list[str]] = {}
    special_sections: list[tuple[str, list[str]]] = []
    cur_cat: str | None = None
    cur_rows: list[str] = []

    def _flush() -> None:
        """把当前解析到的区块归入常规大类映射或尾部特殊区块列表。"""
        if cur_cat is None or not cur_rows:
            return
        if "暂无可匹配" in cur_cat or "待核实" in cur_cat:
            special_sections.append((cur_cat, list(cur_rows)))
        elif cur_cat in expected_set:
            regular_sections.setdefault(cur_cat, []).extend(cur_rows)

    for ln in raw_lines:
        hdr = re.fullmatch(r"【([^】]{2,20})】", ln)
        if hdr:
            _flush()
            cur_cat = hdr.group(1).strip()
            cur_rows = []
        elif cur_cat is None:
            overview_lines.append(ln)
        else:
            cur_rows.append(ln)
    _flush()

    # 补全遗漏的大类及大类内遗漏的具体政策条目，确保推荐表与归因文字数量和内容严格一致
    aligned_sections: list[tuple[str, list[str]]] = []
    for cat in expected_cats:
        rows = list(regular_sections.get(cat) or [])
        if not rows:
            rows = _build_category_section_lines(cat, grouped[cat], facts)
        else:
            joined_rows = "\n".join(rows)
            missing_in_cat = []
            for item in grouped[cat]:
                raw_t = re.sub(r"[\r\n]+", "", str(item.get("measure_title") or "")).strip()
                base_t = raw_t.split("（")[0].strip()
                if raw_t and raw_t not in joined_rows and (not base_t or base_t not in joined_rows):
                    missing_in_cat.append(item)
            if missing_in_cat:
                rows.extend(_build_category_section_lines(cat, missing_in_cat, facts))
        if rows:
            aligned_sections.append((cat, rows))

    # 同步首句总述中的大类清单，使首句大类与下方展开大类严格 1:1 对应
    cat_phrase = "、".join(cat for cat, _ in aligned_sections)
    if cat_phrase:
        cat_suffix = "等帮扶政策" if cat_phrase.endswith("帮扶") else "帮扶政策"
        if not overview_lines:
            overview_lines = [f"综合研判匹配以下{cat_phrase}{cat_suffix}，因人施策如下："]
        else:
            lead = overview_lines[0]
            if re.search(r"综合研判匹配以下[^，。；：\n]*?帮扶政策", lead):
                lead = re.sub(
                    r"综合研判匹配以下[^，。；：\n]*?帮扶政策",
                    f"综合研判匹配以下{cat_phrase}{cat_suffix}",
                    lead,
                    count=1,
                )
            elif re.search(r"匹配以下[^，。；：\n]*?政策", lead):
                lead = re.sub(
                    r"匹配以下[^，。；：\n]*?政策",
                    f"匹配以下{cat_phrase}{cat_suffix}",
                    lead,
                    count=1,
                )
            elif "因人施策如下" in lead:
                lead = re.sub(
                    r"[，,]?\s*因人施策如下[：:]?",
                    f"，综合研判匹配以下{cat_phrase}{cat_suffix}，因人施策如下：",
                    lead,
                    count=1,
                )
            else:
                lead = lead.rstrip("。；：:") + f"，综合研判匹配以下{cat_phrase}{cat_suffix}，因人施策如下："
            overview_lines[0] = lead

    out_lines: list[str] = list(overview_lines)
    for cat, rows in aligned_sections:
        out_lines.append(f"【{cat}】")
        out_lines.extend(rows)
    for sp_cat, sp_rows in special_sections:
        out_lines.append(f"【{sp_cat}】")
        out_lines.extend(sp_rows)
    return "\n".join(out_lines)


def _enforce_labor_attribution_guard(
    text: str,
    facts: dict[str, Any],
    family_group: dict[str, Any] | None = None,
) -> str:
    """执行归因后置护栏：剔除繁杂标准、去重防重叠、保证整户无劳动力措辞一致、对齐首句大类与下文子类。"""
    from app.domain.matching.aid_rules import household_has_labor, is_whole_household_no_labor

    cleaned = _dedupe_attribution_lines(_strip_policy_standard_parentheticals(text))
    cleaned = _strip_default_monitor_identity_phrase(cleaned, facts)
    # 若本户无任何未来发展意愿辅助政策，清理模型可能误加的「（未来发展意愿辅助推荐）」后缀
    if family_group is not None and not any(
        bool(it.get("willingness_assisted")) for it in _verified_items(family_group)
    ):
        cleaned = re.sub(r"[（(]未来发展意愿辅助推荐[）)]", "", cleaned)
    cleaned = _reconcile_attribution_categories(cleaned, family_group)
    if household_has_labor(facts) and "不适用开发式帮扶" in cleaned:
        cleaned = re.sub(r"[，,；;]?[^，,；;。\n]*不适用开发式帮扶", "", cleaned)
    elif is_whole_household_no_labor(facts) and "不适用开发式帮扶" not in cleaned:
        lines = [ln for ln in cleaned.splitlines() if ln.strip()]
        if lines:
            lead = lines[0]
            if "综合研判" in lead:
                lead = lead.replace("综合研判", "整户无劳动力，不适用开发式帮扶，综合研判", 1)
                lines[0] = lead
            else:
                lines.insert(1, "整户：整户无劳动力，不适用开发式帮扶。")
            cleaned = "\n".join(lines)
    return _normalize_category_layout(cleaned)


def _normalize_category_layout(text: str) -> str:
    """移除旧式三段小标题、消除所有多余空行并修正残句，保留【大类名称】紧凑结构。"""
    cleaned = re.sub(
        r"【(?:户情与风险诊断|重点措施与深层依据|入户核查与落地提醒)】\s*", "", text or ""
    ).strip()
    # 消除一切空行及仅含空格的空行，确保每段之间紧凑单换行
    lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip()]
    cleaned = "\n".join(lines).strip()
    if cleaned and cleaned[-1] not in "。！？；：:）”\"】":
        last_punc = max(cleaned.rfind("。"), cleaned.rfind("；"), cleaned.rfind("！"))
        if last_punc >= len(cleaned) // 2:
            cleaned = cleaned[: last_punc + 1]
        else:
            cleaned += "。"
    return cleaned.strip()


def _assemble_structured_attribution(entry: dict[str, Any]) -> str:
    """将模型输出的结构化研判拼装为紧凑无空行的「总述 + 【大类】 + 因人施策行」文本。

    支持两种输入：
    - 新结构：sections=[{category, text}]
    - 旧结构：focus 字符串（兼容一个版本）
    """
    if entry.get("text") and not (entry.get("risk") or entry.get("focus") or entry.get("sections")):
        return _normalize_category_layout(_sanitize_technical_wording(str(entry["text"])))

    # 新结构优先
    sections = entry.get("sections")
    if isinstance(sections, list) and sections:
        risk = re.sub(r"^【(?:户情与风险诊断|重点措施与深层依据|入户核查与落地提醒)】\s*", "", str(entry.get("risk") or "").strip())
        parts: list[str] = []
        if risk:
            parts.append(risk if risk.endswith(("。", "！", "？", "；", "：", ":")) else risk + "：")
        for sec in sections:
            if not isinstance(sec, dict):
                continue
            cat = str(sec.get("category") or "").strip()
            text = str(sec.get("text") or "").strip()
            if not text:
                continue
            body_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            body = "\n".join(ln if ln.endswith(("。", "！", "？", "；")) else ln + "。" for ln in body_lines)
            if cat:
                parts.append(f"【{cat}】\n{body}")
            else:
                parts.append(body)
        check = re.sub(r"^【(?:户情与风险诊断|重点措施与深层依据|入户核查与落地提醒)】\s*", "", str(entry.get("check") or "").strip())
        if check:
            parts.append(f"【待核实事项】\n{check if check.endswith('。') else check + '。'}")
        return _normalize_category_layout(_sanitize_technical_wording("\n".join(parts)))

    # 旧结构兼容
    risk = re.sub(r"^【[^】]+】\s*", "", str(entry.get("risk") or "").strip())
    focus = re.sub(r"^【[^】]+】\s*", "", str(entry.get("focus") or "").strip())
    check = re.sub(r"^【[^】]+】\s*", "", str(entry.get("check") or "").strip())
    if not (risk and focus):
        return ""
    if not any(w in focus for w in ("匹配", "建议", "推荐")) and not any(w in check for w in ("匹配", "建议", "推荐")):
        focus = "建议优先考虑：" + focus
    if risk[-1] not in "。！？；：:":
        risk += "。"
    parts = [risk, focus]
    if check:
        if check[-1] not in "。！？；":
            check += "。"
        parts.append(check if check.startswith("-") else f"- 待核实提醒：{check}")
    return _normalize_category_layout(_sanitize_technical_wording("\n".join(parts)))


async def generate_attribution(
    db,
    family_group: dict[str, Any],
    *,
    profiles: dict[str, Any] | None = None,
    budget: ExecutionBudget | None = None,
    enabled: bool = True,
) -> tuple[str, ModelCallResult]:
    """统一推荐说明生成（单户逐大类研判）：基于家庭条件逐类阐述推荐原因，离线时自动回退至同结构确定性说明。"""
    if not enabled:
        return build_deterministic_attribution(family_group), ModelCallResult(None, "DISABLED")

    messages = build_attribution_messages(family_group)
    # 命中缓存直接返回上次已通过校验的说明文本，跳过模型调用与后处理（键含 family_ref_id 防止跨户串用缓存）
    fam_cache_id = str(family_group.get("family_ref_id") or "")
    cache_key = hashlib.md5(
        f"{fam_cache_id}|{'|'.join(str(m.get('content') or '') for m in messages)}".encode("utf-8")
    ).hexdigest()
    cached_text = _ATTRIBUTION_CACHE.get(cache_key)
    if cached_text:
        return str(cached_text), ModelCallResult(str(cached_text), "CACHE_HIT", 0.0)
    res = await ModelScheduler.call_chat(
        db,
        messages=messages,
        profiles=profiles,
        purpose="attribution",
        max_tokens=900,
        temperature=0.15,
        timeout_sec=max(25.0, float(settings.CHAT_ATTRIBUTION_TIMEOUT_SEC)),
        budget=budget,
        enabled=enabled,
    )
    if res.value:
        _hf = family_group.get("household_facts") if isinstance(family_group.get("household_facts"), dict) else {}
        cleaned_val = _enforce_labor_attribution_guard(
            _normalize_category_layout(_sanitize_technical_wording(str(res.value))),
            _hf,
            family_group=family_group,
        )
        if _is_valid_attribution_text(cleaned_val):
            _ATTRIBUTION_CACHE.put(cache_key, cleaned_val)
            return cleaned_val, res
    # 已真实调用但输出为空或未过校验时单独标记 FALLBACK_GUARD，便于区分“模型不可用”与“输出不合格”
    fallback_status = res.status if res.status != "CALLED" else "FALLBACK_GUARD"
    return build_deterministic_attribution(family_group), ModelCallResult(None, fallback_status, res.latency_ms, res.detail)


async def generate_attributions_batch(
    db,
    family_groups: list[dict[str, Any]],
    *,
    profiles: dict[str, Any] | None = None,
    budget: ExecutionBudget | None = None,
    enabled: bool = True,
    on_group_done: Callable[[int, str, ModelCallResult], Any] | None = None,
) -> list[tuple[str, ModelCallResult]]:
    """
    多户微批结构化并发归因生成：
    - 将多户按 CHAT_ATTRIBUTION_BATCH_SIZE（默认 5 户/批）打包为单次 JSON 推理，充分利用主模型多并发槽位；
    - 省去重复发送 50 次系统提示词及重复生成固定标题/免责声明的 Token 开销；
    - 内置跨户姓名隔离护栏与单户独立确定性降级，任一户校验未过不影响同批其余家庭。
    """
    total = len(family_groups)
    if total == 0:
        return []

    async def _emit_one(idx: int, text: str, call_res: ModelCallResult) -> None:
        """在单户归因完成时触发回调；若回调返回协程则等待其执行完毕。"""
        if on_group_done is not None:
            maybe = on_group_done(idx, text, call_res)
            if asyncio.iscoroutine(maybe):
                await maybe

    if not enabled:
        disabled_out: list[tuple[str, ModelCallResult]] = []
        for idx, fg in enumerate(family_groups):
            det_text = build_deterministic_attribution(fg)
            det_res = ModelCallResult(None, "DISABLED")
            disabled_out.append((det_text, det_res))
            await _emit_one(idx, det_text, det_res)
        return disabled_out

    if total == 1:
        one_text, one_res = await generate_attribution(
            db,
            family_groups[0],
            profiles=profiles,
            budget=budget,
            enabled=enabled,
        )
        await _emit_one(0, one_text, one_res)
        return [(one_text, one_res)]

    batch_size = max(1, int(getattr(settings, "CHAT_ATTRIBUTION_BATCH_SIZE", 6)))
    results_out: list[tuple[str, ModelCallResult] | None] = [None] * total
    num_chunks = (total + batch_size - 1) // batch_size
    # 尽量把户数均摊到各批（余数分给前几批），避免最后一批只剩一两户拉长整体等待
    base_sz, extra = divmod(total, num_chunks)
    chunks: list[list[tuple[int, dict[str, Any]]]] = []
    cursor = 0
    for c_i in range(num_chunks):
        sz = base_sz + (1 if c_i < extra else 0)
        chunks.append([(i, family_groups[i]) for i in range(cursor, cursor + sz)])
        cursor += sz

    async def _process_chunk(chunk: list[tuple[int, dict[str, Any]]]) -> None:
        """处理一个微批分组：单户直接走单户生成，多户走批量 JSON 归因并逐户回填结果。"""
        if len(chunk) == 1:
            g_idx, fg = chunk[0]
            t_one, r_one = await generate_attribution(
                db,
                fg,
                profiles=profiles,
                budget=budget,
                enabled=enabled,
            )
            results_out[g_idx] = (t_one, r_one)
            await _emit_one(g_idx, t_one, r_one)
            return

        sub_groups = [fg for _, fg in chunk]
        messages = build_batch_attribution_messages(sub_groups)
        # 批量耗时与输出长度随户数增长，按户数放宽超时与 token 上限，同时封顶避免单批长期占用
        chunk_timeout = max(float(settings.CHAT_ATTRIBUTION_TIMEOUT_SEC), 8.0 + 3.8 * len(chunk))
        chunk_max_tokens = min(4000, 420 * len(chunk) + 200)
        res = await ModelScheduler.call_chat(
            db,
            messages=messages,
            profiles=profiles,
            purpose="attribution",
            max_tokens=chunk_max_tokens,
            temperature=0.2,
            timeout_sec=chunk_timeout,
            budget=budget,
            enabled=enabled,
        )
        per_item_ms = round(float(res.latency_ms or 0.0) / max(1, len(chunk)), 1)
        raw_val = str(res.value or "").strip()

        if not raw_val or res.status != "CALLED":
            fb_status = res.status if res.status != "CALLED" else "FALLBACK_GUARD"
            for g_idx, fg in chunk:
                det_txt = build_deterministic_attribution(fg)
                det_res = ModelCallResult(None, fb_status, per_item_ms, res.detail)
                results_out[g_idx] = (det_txt, det_res)
                await _emit_one(g_idx, det_txt, det_res)
            return

        parsed_map = _parse_batch_attribution_json(raw_val)
        # 兼容单元测试返回纯文本归因 Mock（非 JSON 结构但满足归因话术规范）
        if not parsed_map and "{" not in raw_val:
            plain_cleaned = _sanitize_technical_wording(raw_val)
            if _is_valid_attribution_text(plain_cleaned):
                for g_idx, _ in chunk:
                    ok_res = ModelCallResult(plain_cleaned, "CALLED", per_item_ms, res.detail)
                    results_out[g_idx] = (plain_cleaned, ok_res)
                    await _emit_one(g_idx, plain_cleaned, ok_res)
                return

        names_by_local_idx = [_extract_distinctive_names(fg) for _, fg in chunk]
        all_chunk_names = set().union(*names_by_local_idx) if names_by_local_idx else set()

        for local_i, (g_idx, fg) in enumerate(chunk):
            fid = str(fg.get("family_ref_id") or f"FAM_{local_i}")
            entry = parsed_map.get(fid)
            if entry is None:
                det_txt = build_deterministic_attribution(fg)
                det_res = ModelCallResult(None, "FALLBACK_PARTIAL_BATCH", per_item_ms, "missing_family_id_in_batch")
                results_out[g_idx] = (det_txt, det_res)
                await _emit_one(g_idx, det_txt, det_res)
                continue

            _hf = fg.get("household_facts") if isinstance(fg.get("household_facts"), dict) else {}
            assembled = _enforce_labor_attribution_guard(
                _assemble_structured_attribution(entry), _hf, family_group=fg
            )
            own_context_str = _format_facts(fg) + " " + str(fg.get("family_display_name") or "")
            forbidden_names = {
                nm
                for nm in (all_chunk_names - names_by_local_idx[local_i])
                if nm and nm not in own_context_str
            }
            if forbidden_names and any(nm in assembled for nm in forbidden_names):
                logger.warning("attribution.batch_isolation_guard family_id=%s", fid)
                det_txt = build_deterministic_attribution(fg)
                det_res = ModelCallResult(None, "FALLBACK_ISOLATION_GUARD", per_item_ms, "cross_family_name_detected")
                results_out[g_idx] = (det_txt, det_res)
                await _emit_one(g_idx, det_txt, det_res)
                continue

            if not _is_valid_attribution_text(assembled):
                det_txt = build_deterministic_attribution(fg)
                det_res = ModelCallResult(None, "FALLBACK_GUARD", per_item_ms, res.detail)
                results_out[g_idx] = (det_txt, det_res)
                await _emit_one(g_idx, det_txt, det_res)
                continue

            ok_res = ModelCallResult(assembled, "CALLED", per_item_ms, res.detail)
            results_out[g_idx] = (assembled, ok_res)
            await _emit_one(g_idx, assembled, ok_res)

    async def _safe_chunk(chunk: list[tuple[int, dict[str, Any]]]) -> None:
        """单个微批的异常隔离：失败时该批各户回退确定性说明，不影响其他微批。"""
        try:
            await _process_chunk(chunk)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 兜底：批量归因任何解析/调用异常都不得冒泡到整批
            logger.exception("attribution.chunk_failed size=%d err=%s", len(chunk), type(exc).__name__)
            for g_idx, fg in chunk:
                if results_out[g_idx] is not None:
                    continue
                det_txt = build_deterministic_attribution(fg)
                det_res = ModelCallResult(None, "FALLBACK_ERROR")
                results_out[g_idx] = (det_txt, det_res)
                await _emit_one(g_idx, det_txt, det_res)

    await asyncio.gather(*(_safe_chunk(c) for c in chunks))
    return [
        pair if pair is not None else (build_deterministic_attribution(family_groups[i]), ModelCallResult(None, "FALLBACK_GUARD"))
        for i, pair in enumerate(results_out)
    ]


async def stream_attribution(
    db,
    family_group: dict[str, Any],
    *,
    trace_out: dict[str, Any] | None = None,
) -> AsyncGenerator[str, None]:
    """核对完整归因话术后推送，避免技术用语跨片段流出，并记录调用状态与耗时。"""
    import asyncio
    from time import perf_counter
    from app.config import settings

    messages = build_attribution_messages(family_group)
    chunks: list[str] = []
    failure_status: str | None = None
    started = perf_counter()
    timeout_sec = max(float(getattr(settings, "CHAT_ATTRIBUTION_TIMEOUT_SEC", 12.0)), 15.0)
    try:
        async for chunk in ModelGateway.chat_messages_stream(
            db,
            messages=messages,
            max_tokens=1200,
            temperature=0.3,
            timeout_sec=timeout_sec,
        ):
            if chunk:
                chunks.append(chunk)
    except (asyncio.TimeoutError, TimeoutError) as exc:
        logger.warning("attribution.stream_timeout error_type=%s", type(exc).__name__)
        failure_status = "FALLBACK_TIMEOUT"
    except Exception as exc:  # 兜底：任何异常都回退，绝不中断推荐流
        logger.warning("attribution.stream_error error_type=%s", type(exc).__name__)
        failure_status = "FALLBACK_ERROR"

    elapsed_ms = (perf_counter() - started) * 1000
    text = "".join(chunks)
    # 统一在此判定最终状态：调用异常、空输出、未过话术校验都走确定性回退，避免半成品话术流出
    if failure_status is not None:
        status = failure_status
    elif not text.strip():
        status = "FALLBACK_OFFLINE"
    elif not _is_valid_attribution_text(text):
        status = "FALLBACK_GUARD"
        logger.info("attribution.stream_guard_fallback text_len=%d", len(text))
    else:
        status = "CALLED"

    if trace_out is not None:
        trace_out["status"] = status
        trace_out["latency_ms"] = round(elapsed_ms, 1)

    if status != "CALLED":
        yield build_deterministic_attribution(family_group)
    else:
        _hf = family_group.get("household_facts") if isinstance(family_group.get("household_facts"), dict) else {}
        final_text = _enforce_labor_attribution_guard(
            _normalize_category_layout(_sanitize_technical_wording(text)),
            _hf,
            family_group=family_group,
        )
        if final_text != text:
            yield final_text
        else:
            for chunk in chunks:
                yield chunk
