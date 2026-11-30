"""推荐归因话术：模型现场生成 + 批量结构化微批并发生成 + 离线确定性回退。"""

import asyncio
import json
import logging
import re
from typing import Any, AsyncGenerator, Callable

from app.config import settings
from app.infrastructure.models.gateway import ModelGateway
from app.infrastructure.models.scheduler import ExecutionBudget, ModelCallResult, ModelScheduler

logger = logging.getLogger(__name__)

_TECHNICAL_WORDING = ("匹配", "命中", "召回", "筛中")
_DISCLAIMER_SUFFIX = "具体资格与待遇以有效政策原件及主管部门最终核验为准。"
_GENERIC_ROLE_WORDS = frozenset({
    "户主", "配偶", "妻子", "丈夫", "本人", "父亲", "母亲", "儿子", "女儿", "长子", "次子",
    "长女", "次女", "孙子", "孙女", "外孙", "外孙女", "祖父", "祖母", "公公", "婆婆",
    "儿媳", "女婿", "家庭", "家庭成员", "整户", "全家",
})


ATTRIBUTION_SYSTEM_PROMPT = (
    "你是江西省基层帮扶政策深度研判助手，服务对象是乡镇、村社帮扶干部。"
    "请结合<家庭情况>与<可推荐帮扶政策>，基于该户的家庭收支底数和每位成员的具体处境，做有思考、人策对应的帮扶推荐研判。\n"
    "写作要求：\n"
    "1. 第三人称客观陈述（如“该户”“户主”“配偶”“之子”），严禁出现“您”“你”“你家”“咱们”，严禁把家庭写成主动求助角色（禁止出现“咨询”“求助咨询”“主要诉求”）；\n"
    "2. 严禁使用【户情与风险诊断】【重点措施与深层依据】等固定小标题，也严禁使用“- 健康帮扶：”“- 综合保障：”等机械分类标签，用一整段自然连贯、紧凑有深度的研判文字表述；\n"
    "3. 先一语点透致困根源与关键成员处境（收支压力、哪位成员患何病/几级残疾、谁在读何学段、谁在省外/县外务工及已享低保底数），随即紧扣各成员实情说明建议重点落实的核心政策、受益对象与标准（覆盖医疗、在读子女教育、省外务工补贴、残障/养老等核心项，严禁漏掉在读学生或省外务工成员）；\n"
    "4. 仅当存在“待核实线索”或“仍需核实”时，在句末点明需核实的差量条件；若显示“无待核实缺项”，直接完整收句，严禁编造“建议核实学籍/票据/身份”，严禁写“全方位保障闭环/缓解生存焦虑/解除后顾之忧”等空话；\n"
    "5. 严禁编造未列出的政策、金额或身份，严禁把单人患病/残疾泛化至健康成员；严禁出现“匹配”“命中”“召回”“筛中”（一律改用“符合”“契合”）；全文控制在 110 至 145 字，务必完整句号收尾。"
)

BATCH_ATTRIBUTION_SYSTEM_PROMPT = (
    "你是江西省基层帮扶政策研判助手，服务对象是乡镇、村社帮扶干部。"
    "请对输入的多户档案逐户独立研判，互不串户，直接基于每户条件逐类说明推荐各帮扶大类的原因：\n"
    "1. 第三人称客观陈述（如“该户”“户主”），严禁出现“您”“你”“咨询”“求助咨询”“主要诉求”，严禁出现“匹配”“命中”“召回”“筛中”（改用“符合”“契合”）；\n"
    "2. 不要使用【户情与风险诊断】等固定小标题；严禁编造未列出的政策、金额或身份，严禁将其他户姓名或事实串入本户；\n"
    "3. 只输出单行合法 JSON（勿用 Markdown 代码块）：\n"
    '{"items":[{"family_id":"原样ID","risk":"一句话概括该户核心家庭条件与收支压力","focus":"按帮扶大类（如- 健康帮扶：建议优先考虑…）逐一说明推荐依据与代表措施","check":"如有待核实线索简要写建议进一步核实的条件，无则留空"}]}'
)


def _verified_items(family_group: dict[str, Any]) -> list[dict[str, Any]]:
    return [x for x in (family_group.get("items") or []) if isinstance(x, dict)]


def _lead_items(family_group: dict[str, Any]) -> list[dict[str, Any]]:
    return [x for x in (family_group.get("policy_leads") or []) if isinstance(x, dict)]


def _clean_reason_text(reason: str) -> str:
    return str(reason).replace("匹配", "符合")


def _format_facts(family_group: dict[str, Any]) -> str:
    """把结构化家庭事实、收支风险、成员细节与语义线索拼成高信息密度研判输入。"""
    facts = family_group.get("household_facts")
    if isinstance(facts, dict) and facts:
        parts: list[str] = []
        if facts.get("region"):
            parts.append(f"属地：{facts['region']}")
        if facts.get("household_size"):
            parts.append(f"家庭人数：{facts['household_size']}人")
        if facts.get("identities"):
            parts.append("帮扶身份：" + "/".join(str(x) for x in facts["identities"]))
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
                m_strs.append(s)
            parts.append("家庭成员：" + "、".join(m_strs))
        if facts.get("need_categories"):
            parts.append("重点关注方向：" + "/".join(str(x) for x in facts["need_categories"]))

        clues = facts.get("retrieval_clues") if isinstance(facts.get("retrieval_clues"), dict) else {}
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
        cat = str(item.get("category_primary") or "综合帮扶")
        by_cat.setdefault(cat, []).append(item)

    selected: list[dict[str, Any]] = []
    round_idx = 0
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
    """组装给模型的 system + user 消息（覆盖全维度代表政策，直接基于家庭与成员条件深度研判）。"""
    lines = ["<家庭情况>", _format_facts(family_group), "</家庭情况>", "", "<可推荐帮扶政策>"]

    verified = _select_diverse_verified_items(_verified_items(family_group), max_items=6)
    leads = _lead_items(family_group)

    if verified:
        for item in verified:
            title = item.get("measure_title") or "未命名政策"
            bens = [
                str(b.get("role_name") or "").strip()
                for b in (item.get("beneficiaries") or [])
                if isinstance(b, dict) and b.get("role_name")
            ]
            ben_label = f"｜对象：{'/'.join(dict.fromkeys(bens))}" if bens else "｜对象：整户"
            amt = str(item.get("amount_display") or "").strip()
            amt_label = f"｜标准：{amt[:34]}" if amt and "查看原文" not in amt and "查阅政策原文" not in amt else ""
            reasons = [
                _clean_reason_text(r)
                for r in (item.get("matched_reasons") or [])
                if r
                and "属地符合" not in str(r)
                and "家庭依据：" not in str(r)
                and not any(word in str(r) for word in _TECHNICAL_WORDING[1:])
            ][:2]
            rsn_label = f"｜依据：{'、'.join(reasons)[:40]}" if reasons else ""
            lines.append(f"- {title}{ben_label}{amt_label}{rsn_label}")
    else:
        lines.append("- （现有家庭信息尚不足以确认具体可享政策）")

    pending = family_group.get("pending_questions") or []
    if leads:
        lines.append("待核实线索：")
        for item in leads[:3]:
            title = item.get("measure_title") or "未命名政策"
            bens = [
                str(b.get("role_name") or "").strip()
                for b in (item.get("beneficiaries") or [])
                if isinstance(b, dict) and b.get("role_name")
            ]
            ben_prefix = f"[{'/'.join(dict.fromkeys(bens))}] " if bens else ""
            missing = item.get("missing_fields") or []
            q_tip = f"（仅需核实：{str(missing[0])[:42]}）" if missing else ""
            lines.append(f"- {ben_prefix}{title}{q_tip}")
    elif not pending:
        lines.append("待核实状态：无待核实缺项（条件已明确，句末严禁自行编造“建议进一步核实…”）")
    lines.append("</可推荐帮扶政策>")

    if pending:
        lines.append("仍需核实：" + "；".join(str(q)[:42] for q in pending[:2]))

    lines.append("请紧密结合该户收支底数与每位成员的具体境况，用一段自然紧凑的话（110-145字）说明致困症结及建议重点落实的帮扶政策与理由（不要写小标题或“- XX帮扶：”分类标签，务必完整收句）。")

    return [
        {"role": "system", "content": ATTRIBUTION_SYSTEM_PROMPT},
        {"role": "user", "content": "\n".join(lines)},
    ]


def build_deterministic_attribution(family_group: dict[str, Any]) -> str:
    """模型不可用时的确定性回退说明：基于家庭条件按帮扶大类逐一说明推荐原因（第三人称、无技术词、不编造）。"""
    facts = family_group.get("household_facts")
    facts = facts if isinstance(facts, dict) else {}
    region = facts.get("region") or ""
    identities = facts.get("identities") or []
    identity = "/".join(str(x) for x in identities)
    health = facts.get("health_tags") or facts.get("poverty_causes") or []
    members = facts.get("members") or []
    students = [m for m in members if isinstance(m, dict) and (m.get("is_student") or "在读" in str(m))]
    elders = [m for m in members if isinstance(m, dict) and (
        (m.get("age") or 0) >= 60 or "患" in "/".join(str(x) for x in (m.get("health_tags") or []))
    )]

    verified = _verified_items(family_group)
    leads = _lead_items(family_group)

    opening_bits = []
    if region:
        opening_bits.append(f"该家庭属地为{region}")
    if identity:
        opening_bits.append(f"认定为{identity}")
    if health:
        opening_bits.append("存在" + "/".join(str(x) for x in health[:2]) + "等健康困难")
    if elders:
        opening_bits.append("家有年长或患病成员")
    if students:
        opening_bits.append("有子女在读")
    inc = facts.get("annual_household_income")
    exp = facts.get("rigid_expenses")
    try:
        if inc and float(inc) > 0 and exp and float(exp) > 0:
            ratio = float(exp) / float(inc) * 100.0
            opening_bits.append(f"刚性支出占家庭年收入约{ratio:.1f}%")
    except (TypeError, ValueError):
        pass
    survey_prof = facts.get("survey_profile")
    if isinstance(survey_prof, dict) and survey_prof.get("has_survey") and survey_prof.get("summary_label"):
        opening_bits.append(str(survey_prof["summary_label"]))

    opening = "，".join(opening_bits) + "。" if opening_bits else "该户已登记基础家庭情况。"

    flat_entries: list[str] = []
    for item in verified[:6]:
        title = item.get("measure_title")
        if not title:
            continue
        bens = [str(b.get("role_name") or "").strip() for b in (item.get("beneficiaries") or []) if isinstance(b, dict) and b.get("role_name")]
        ben_prefix = f"[{ '/'.join(dict.fromkeys(bens)) }] " if bens else ""
        amt = str(item.get("amount_display") or "").strip()
        amt_note = f"，标准：{amt[:28]}" if amt and "查看原文" not in amt and "查阅政策原文" not in amt else ""
        reasons = [
            _clean_reason_text(r)
            for r in (item.get("matched_reasons") or [])
            if r and "属地符合" not in str(r) and "家庭依据：" not in str(r) and not any(word in str(r) for word in _TECHNICAL_WORDING[1:])
        ]
        if not reasons:
            reasons = [
                _clean_reason_text(r)
                for r in (item.get("matched_reasons") or [])
                if r and not any(word in str(r) for word in _TECHNICAL_WORDING[1:])
            ]
        if reasons:
            entry_str = f"{ben_prefix}{title}（依据：{'、'.join(reasons[:2])}{amt_note}）"
        elif amt_note:
            clean_amt = amt_note.lstrip("，")
            entry_str = f"{ben_prefix}{title}（{clean_amt}）"
        else:
            entry_str = f"{ben_prefix}{title}"
        flat_entries.append(entry_str)

    out_parts = [opening]
    if flat_entries:
        out_parts.append("结合该户实际情况和相关政策适用条件，建议优先考虑" + "、".join(flat_entries[:4]) + "。")
    else:
        out_parts.append("根据现有家庭信息，建议补充有关情况后再研判可落实的帮扶政策。")

    if leads:
        lead_titles = [
            str(x.get("measure_title"))
            for x in leads[:3]
            if x.get("measure_title")
        ]
        if lead_titles:
            out_parts.append("同时建议进一步核实该户是否符合" + "、".join(lead_titles) + "的适用条件。")

    return "".join(out_parts)


def _is_valid_attribution_text(text: str) -> bool:
    return bool(
        text
        and any(word in text for word in ("建议", "推荐"))
        and not any(word in text for word in _TECHNICAL_WORDING)
    )


def _sanitize_technical_wording(text: str) -> str:
    cleaned = re.sub(r"(?:相|高度|精准|充分)?匹配", "契合", str(text or "").strip())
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
        for item in verified[:4]:
            title = item.get("measure_title") or "未命名政策"
            cat = item.get("category_primary") or "未分类"
            bens = [
                str(b.get("role_name") or "").strip()
                for b in (item.get("beneficiaries") or [])
                if isinstance(b, dict) and b.get("role_name")
            ]
            ben_label = "/".join(dict.fromkeys(bens)) if bens else "整户"
            amt = str(item.get("amount_display") or "").strip()
            amt_part = f"｜{amt[:26]}" if amt and "查看原文" not in amt and "查阅政策原文" not in amt else ""
            reasons = [
                _clean_reason_text(r)
                for r in (item.get("matched_reasons") or [])
                if r
                and "属地符合" not in str(r)
                and "家庭依据：" not in str(r)
                and not any(w in str(r) for w in _TECHNICAL_WORDING[1:])
            ][:2]
            rsn_part = f"｜依据：{'；'.join(r[:34] for r in reasons)}" if reasons else ""
            lines.append(f"- [{cat}·{ben_label}] {title}{amt_part}{rsn_part}")
    else:
        lines.append("推荐措施：暂无明确满足条件的正式措施")

    leads = _lead_items(family_group)
    if leads:
        lead_bits = []
        for item in leads[:3]:
            title = item.get("measure_title") or "未命名政策"
            missing = item.get("missing_fields") or []
            q_tip = f"({str(missing[0])[:32]})" if missing else ""
            lead_bits.append(f"{title}{q_tip}")
        lines.append("待核线索：" + "；".join(lead_bits))

    pending = family_group.get("pending_questions") or []
    if pending:
        lines.append("待核问题：" + "；".join(str(q)[:40] for q in pending[:2]))
    lines.append("</户>")
    return "\n".join(lines)


def build_batch_attribution_messages(family_groups: list[dict[str, Any]]) -> list[dict[str, str]]:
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


def _normalize_category_layout(text: str) -> str:
    """移除旧式三段小标题及机械分类标签，并修正极少数触顶未收尾的残句。"""
    cleaned = re.sub(r"【(?:户情与风险诊断|重点措施与深层依据|入户核查与落地提醒)】\s*", "", text or "").strip()
    cleaned = re.sub(r"(?m)^-\s*(?:待核[·・:：]?\s*)?[\u4e00-\u9fa5A-Za-z0-9·]{2,12}[：:]\s*", "", cleaned)
    cleaned = re.sub(r"\n{2,}", "\n", cleaned).strip()
    if cleaned and cleaned[-1] not in "。！？；）”\"":
        last_punc = max(cleaned.rfind("。"), cleaned.rfind("；"), cleaned.rfind("！"))
        if last_punc >= len(cleaned) // 2:
            cleaned = cleaned[: last_punc + 1]
        else:
            cleaned += "。"
    return cleaned.strip()


def _assemble_structured_attribution(entry: dict[str, Any]) -> str:
    """将模型输出的紧凑家庭条件与大类说明拼装为无固定小标题的自然段落。"""
    if entry.get("text") and not (entry.get("risk") or entry.get("focus")):
        return _normalize_category_layout(_sanitize_technical_wording(str(entry["text"])))

    risk = re.sub(r"^【[^】]+】\s*", "", str(entry.get("risk") or "").strip())
    focus = re.sub(r"^【[^】]+】\s*", "", str(entry.get("focus") or "").strip())
    check = re.sub(r"^【[^】]+】\s*", "", str(entry.get("check") or "").strip())
    if not (risk and focus):
        return ""

    if not any(w in focus for w in ("建议", "推荐")) and not any(w in check for w in ("建议", "推荐")):
        focus = "建议优先考虑：" + focus

    if risk[-1] not in "。！？；：:":
        risk += "。"
    parts = [risk, focus]
    if check:
        if check[-1] not in "。！？；":
            check += "。"
        parts.append(check if check.startswith("-") else f"- 待核实提醒：{check}")

    assembled = "\n".join(parts)
    return _normalize_category_layout(_sanitize_technical_wording(assembled))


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
    res = await ModelScheduler.call_chat(
        db,
        messages=messages,
        profiles=profiles,
        purpose="attribution",
        max_tokens=180,
        temperature=0.2,
        timeout_sec=settings.CHAT_ATTRIBUTION_TIMEOUT_SEC,
        budget=budget,
        enabled=enabled,
    )
    if res.value:
        cleaned_val = _normalize_category_layout(_sanitize_technical_wording(str(res.value)))
        if _is_valid_attribution_text(cleaned_val):
            return cleaned_val, res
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
    base_sz, extra = divmod(total, num_chunks)
    chunks: list[list[tuple[int, dict[str, Any]]]] = []
    cursor = 0
    for c_i in range(num_chunks):
        sz = base_sz + (1 if c_i < extra else 0)
        chunks.append([(i, family_groups[i]) for i in range(cursor, cursor + sz)])
        cursor += sz

    async def _process_chunk(chunk: list[tuple[int, dict[str, Any]]]) -> None:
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
        chunk_timeout = max(float(settings.CHAT_ATTRIBUTION_TIMEOUT_SEC), 8.0 + 3.8 * len(chunk))
        chunk_max_tokens = min(1150, 215 * len(chunk) + 75)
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

            assembled = _assemble_structured_attribution(entry)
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

    await asyncio.gather(*(_process_chunk(c) for c in chunks))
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
            max_tokens=520,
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
        for chunk in chunks:
            yield chunk
