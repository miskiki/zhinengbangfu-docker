"""Model-led household fact extraction, long-material segmentation, need/intent analysis, and clue separation.

中文说明：本模块负责调用大模型抽取家庭事实，并对长档案分段、合并多段结果，
同时把模型输出安全地并入准入事实与检索线索，避免污染资格判定字段。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.domain.matching.llm_cache import TTLCache
from app.domain.matching.poverty_causes import normalize_poverty_cause_list
from app.domain.matching.regions import extract_region, extract_town
from app.domain.survey.interpreter import SurveyInterpreter
from app.infrastructure.models.scheduler import ExecutionBudget, ModelCallResult, ModelScheduler

logger = logging.getLogger(__name__)

# 家庭深度理解结果缓存：提示词或契约变更时必须递增版本号使旧缓存自动失效
EXTRACT_PROMPT_VERSION = 13
_EXTRACT_CACHE = TTLCache(max_entries=128, ttl_sec=900.0)

_OTHER_AMBIGUITY_CUES_RE = re.compile(
    r"疑似|大概|好像|不确定|不清楚|记不清|可能(?:是|属于|有|享受)|"
    r"打算申请|拟申请|准备申请|想了解|能否|是否符合"
)
_AMBIGUITY_CUES_RE = re.compile(
    r"(?<!未享受)(?<!不享受)低保\s*或\s*特困|特困\s*或\s*低保|"
    + _OTHER_AMBIGUITY_CUES_RE.pattern
)

_NEGATED_DIBAO_TEK_RE = re.compile(
    r"未享受低保|不享受低保|未纳入低保|不是低保|未享受特困|不享受特困|未纳入特困|不是特困"
)

_VALID_IDENTITIES = {
    "低保对象",
    "特困人员",
    "脱贫户/脱贫人口",
    "监测对象(防止返贫致贫对象)",
    "残疾人",
    "孤儿/困境儿童",
    "高校毕业生",
    "农村低收入群体",
}

_VALID_INTENT_SIGNALS = {
    "SKILL_ASSESSMENT",
    "SKILL_TRAINING",
    "FINANCE_LOAN",
    "ENTREPRENEURSHIP",
    "PUBLIC_JOB",
    "MIGRANT_TRANSPORT",
    "IN_PROV_TRANSPORT",
    "AGRI_EQUIPMENT",
    "JOB_SEEKING",
    "HEALTH_SCREENING",
    "TILTED_MEDICAL_AID",
    "MEDICAL_AID",
    "EDUCATION_AID",
    "HOUSING_REPAIR",
    "PENSION_SUBSIDY",
}

# 养老险种提示的合法枚举（仅用于“疑似职工养老”人工提示，不参与资格判定）
_VALID_PENSION_SCHEMES = {
    "职工养老",
    "城乡居民养老",
}

LLM_EXTRACT_SYSTEM_PROMPT = """你是江西省智能帮扶系统的「家庭档案深度理解与需求分析助手」。精读全部传入信息，严核姓名称谓防张冠李戴，只抽明确事实并输出极简稀疏单行JSON（省略 false/null/""/[]，明确 medicare_enrolled:false 除外；严禁换行与代码块）：
1. 含“或/疑似/打算/想了解”的身份放 ambiguous_identities（勿放 confirmed_identities）；明确未享受低保/特困或转移性收入0元时勿放 ambiguous_identities。
2. 末段突发重病瘫痪/丧失劳动能力时，在 members 更新 labor_capacity("丧失劳动力,无劳动力") 与 health_tags。
3. 明确居民医保/职工医保/未参保的成员填 resident_medicare/employee_medicare/medicare_enrolled（前二者互斥）；仅明确原单位退休/职工养老金时输出 pension_scheme_advisories。
4. household_portrait≤35字（人数+病残学/医保+收支劳动/自主应对）；members 只列患病/残疾/在读/失能/明确医保险种/考证/跨表补充成员（勿列普通健康成员），evidence≤8字。
5. 严禁无依据猜测或脑补户情：未明确提及患病或医疗支出勿设 has_medical_need；confirmed_identities 仅抽原文明确提及或可直接推断的身份（未提及监测对象时严禁自动填入监测对象）；未明确提及二女户/独生子女/退役军人/退捕渔民/失能/中高考等特殊身份或升学节点勿凭空推定，仅按原文真实事实抽取。
示例：{"household_portrait":"3人户，配偶患大病参居民医保，户主参职工医保","poverty_causes":["因病"],"has_medical_need":true,"members":[{"role_name":"李某（配偶）","diagnosis":"恶性肿瘤","health_tags":["患有大病"],"resident_medicare":true,"labor_capacity":"丧失劳动力,无劳动力","evidence":"患大病"}]}"""

_EXTRACT_MULTI_TABLE_ADDON = (
    "\n[多源数据表融合] 按姓名/称谓将<辅助与部门数据>中的任意业务表与主档拼接对齐，同步写入户级字段（region/household_size/annual_household_income/annual_per_capita_income/rigid_expenses/industry_crops/confirmed_identities）及对应 members，并在 auxiliary_insights 简述跨表要点（≤24字/条，未传的表严禁杜撰）。"
)

_EXTRACT_SURVEY_ADDON = (
    '\n[未来发展意愿抽取] 通读全部意愿表述（既含问答问卷、农户意向调查登记表/农户意见，也含“意愿等级:…为了增加家庭收入，农户XXX更倾向于…”等总结性叙述；逐成员提取，勿将未实施的未来意愿混入致贫原因或已种养品种；需要启动资金设 loan_intent:true，不需要启动资金勿设 true），提炼到 intent_signals、future_willingness_hints，并务必输出 survey_intent（仅填非空项；若农户只愿养殖则只填 breeding_items 勿填 planting_items，反之亦然）：'
    '{"has_willingness":true,"planting_items":["稻谷/水果"],"breeding_items":["鸡/鸭/鹅"],"skill_topics":["电焊"],"work_location_hints":["OUT_PROVINCE"],"public_job_intent":true,"loan_intent":true,"entrepreneurship_intent":true,"other_future_topics":["其他方向"],"suppress_planting":false,"member_intents":[{"member":"姓名","income_way":"FARMING|MIGRANT_WORK|ENTREPRENEURSHIP","planting_items":[],"breeding_items":[],"skill_topics":[],"work_location":"NEARBY|IN_PROVINCE|OUT_PROVINCE","loan_intent":true}]}'
)


def _infer_deterministic_intent_signals(raw_text: str) -> list[str]:
    """Extract baseline semantic intent signals from household text so paraphrased expressions also work as clues.

    中文说明：用关键词规则兜底识别帮扶意图代码，输入原文、输出信号列表（去重）。
    """
    # 中文说明：用规则先兜底识别帮扶意图信号，保证模型漏抽或改写表述时仍能命中检索线索。
    text = (raw_text or "").strip()
    if not text:
        return []
    signals: list[str] = []
    if re.search(
        r"技能鉴定|职业资格|技能等级|考证|等级证|等级本本|资格证|(?:电工|焊工|家政|保育员|育婴员|厨师|汽修|叉车)(?:证|等级|本本)|"
        r"(?:考下|拿到|取得)[^。；;\n]{0,14}(?:证|本本)",
        text,
    ):
        signals.append("SKILL_ASSESSMENT")
    if re.search(r"学技能|技能培训|职业培训|培训补贴|学一门技术|学手艺|参加培训|技术培训", text):
        signals.append("SKILL_TRAINING")
    if re.search(
        r"公益性岗位|公益岗|护林员|保洁员|看林子|巡山|看山|扫地|打扫卫生|村里[^。；;\n]{0,10}(?:岗位|差事|活干|看护|保洁)",
        text,
    ):
        signals.append("PUBLIC_JOB")
    if re.search(r"(?:在|赴|去|到)?(?:省外|外省|广东|浙江|福建|江苏|上海)(?:务工|打工|上班)|外出务工|跨省务工|返岗路费|车费补贴|务工交通", text) and not re.search(
        r"(?:未|没|无|尚未).{0,6}(?:省外|外省|外出)(?:务工|打工)", text
    ):
        # 排除“尚未外出务工”这类否定表述，避免误判为跨省交通补贴需求
        signals.append("MIGRANT_TRANSPORT")
    if re.search(r"省内县外|邻县(?:务工|打工)|本省外县", text):
        signals.append("IN_PROV_TRANSPORT")
    if re.search(r"贷款|信贷|启动资金|创业资金|借钱|贴息|周转资金|缺本钱", text):
        signals.append("FINANCE_LOAN")
    if re.search(r"创业|开店|办厂|自主经营|开个小店|做点小生意|个体工商户", text):
        signals.append("ENTREPRENEURSHIP")
    if re.search(r"农机|拖拉机|收割机|耕整机|旋耕机|插秧机|农机具", text):
        signals.append("AGRI_EQUIPMENT")
    if re.search(r"高校毕业生|毕业学年|求职补贴|大学刚毕业|应届毕业", text):
        signals.append("JOB_SEEKING")
    if re.search(r"两癌|宫颈癌|乳腺癌|结直肠癌|产前筛查|地中海贫血|新生儿.{0,6}筛查|听力筛查|免费体检|疾病筛查", text):
        signals.append("HEALTH_SCREENING")
    return list(dict.fromkeys(signals))


def extract_deterministic_clues(
    raw_text: str,
    eligibility_facts: dict[str, Any],
    extracted_facts: dict[str, Any],
) -> dict[str, Any]:
    """Extract wider retrieval clues (ambiguous identities, uncertain needs, intent signals, conflicts) without polluting eligibility_facts.

    中文说明：生成歧义身份、待定需求、意图信号与检索词等线索，仅用于扩大政策召回，不改变准入结论。
    """
    # 中文说明：仅生成检索线索，任何结果都不写入 eligibility_facts，确保不改变资格准入结论。
    text = (raw_text or "").strip()
    confirmed_ids = set(eligibility_facts.get("identities") or [])
    ambiguous_ids: list[str] = []

    if text and not _NEGATED_DIBAO_TEK_RE.search(text):
        if re.search(r"低保\s*或\s*特困|特困\s*或\s*低保", text):
            for ident in ("低保对象", "特困人员"):
                if ident not in confirmed_ids and ident not in ambiguous_ids:
                    ambiguous_ids.append(ident)
        for kw, ident in (
            (r"低保", "低保对象"),
            (r"特困|五保", "特困人员"),
            (r"脱贫户|脱贫人口", "脱贫户/脱贫人口"),
            (r"监测对象|监测户|防止返贫", "监测对象(防止返贫致贫对象)"),
            (r"残疾", "残疾人"),
            (r"孤儿|事实无人抚养", "孤儿/困境儿童"),
        ):
            if (
                ident not in confirmed_ids
                and ident not in ambiguous_ids
                and re.search(rf"(?:拟申请|打算申请|准备申请|可能|疑似|是否符合|能否享受)[^。；;\n]{{0,12}}(?:{kw})", text)
            ):
                ambiguous_ids.append(ident)

    if eligibility_facts.get("household_dibao_absent") is True and "低保对象" in ambiguous_ids:
        # 已确认整户未享受低保时，不再把低保列为待核实身份
        ambiguous_ids.remove("低保对象")
    if eligibility_facts.get("household_tek_absent") is True and "特困人员" in ambiguous_ids:
        ambiguous_ids.remove("特困人员")

    uncertain_needs = [
        cat for cat in (extracted_facts.get("need_categories") or [])
        if cat
    ]
    intent_signals = _infer_deterministic_intent_signals(text)
    query_terms: list[str] = []
    for ident in ambiguous_ids:
        query_terms.append(ident.split("(")[0].split("/")[0])

    intent_expansion_map = {
        "SKILL_ASSESSMENT": ("就业帮扶", ["职业技能鉴定补贴", "初次职业技能鉴定", "职业资格证书"]),
        "SKILL_TRAINING": ("就业帮扶", ["职业技能培训补贴", "培训生活费补贴"]),
        "PUBLIC_JOB": ("公益岗位帮扶", ["乡村公益性岗位", "护林员", "保洁员"]),
        "MIGRANT_TRANSPORT": ("就业帮扶", ["一次性交通补贴", "省外务工交通补贴"]),
        "IN_PROV_TRANSPORT": ("就业帮扶", ["一次性交通补贴（省内）", "省内县外务工"]),
        "FINANCE_LOAN": ("金融帮扶", ["脱贫人口小额信贷", "贴息贷款"]),
        "ENTREPRENEURSHIP": ("就业帮扶", ["一次性创业补贴", "首次创业"]),
        "AGRI_EQUIPMENT": ("产业帮扶", ["农机购置与应用补贴"]),
        "JOB_SEEKING": ("就业帮扶", ["一次性求职补贴", "高校毕业生"]),
        "HEALTH_SCREENING": ("健康帮扶", ["免费基因检测", "健康筛查"]),
    }
    for sig in intent_signals:
        if sig in intent_expansion_map:
            cat, terms = intent_expansion_map[sig]
            if cat not in uncertain_needs:
                uncertain_needs.append(cat)
            query_terms.extend(terms)

    return {
        "ambiguous_identities": ambiguous_ids,
        "uncertain_needs": list(dict.fromkeys(uncertain_needs)),
        "intent_signals": intent_signals,
        "resolved_needs": [],
        "already_received_benefits": [],
        "conflicts": [],
        "query_terms": list(dict.fromkeys(query_terms)),
        "missing_hints": [],
    }


def detect_structured_text_conflicts(
    fam: Any,
    rule_admitted: dict[str, Any],
) -> list[dict[str, str]]:
    """Check whether structured BatchFamilyInput fields conflict with raw_text facts.

    中文说明：逐项比对属地、家庭人数与身份字段，返回冲突描述列表；不修改入参。
    """
    # 中文说明：对比结构化字段与原文抽取结果，仅记录冲突提示，不擅自修改任一侧数据。
    conflicts: list[dict[str, str]] = []
    if fam is None:
        return conflicts

    struct_region = extract_region(getattr(fam, "region", None) or "")
    text_region = rule_admitted.get("region")
    if struct_region and text_region and struct_region != text_region and "江西省" not in (struct_region, text_region):
        # 省级归属一致但市县写法不同不算冲突，只有具体属地不一致才提示
        conflicts.append({
            "field": "region",
            "detail": f"结构化属地({struct_region})与原文属地({text_region})不一致",
        })

    struct_size = getattr(fam, "household_size", None)
    text_size = rule_admitted.get("household_size")
    if struct_size and text_size and int(struct_size) != int(text_size):
        conflicts.append({
            "field": "household_size",
            "detail": f"结构化家庭人数({struct_size})与原文人数({text_size})不一致",
        })

    struct_ids = set(getattr(fam, "identities", None) or [])
    if "低保对象" in struct_ids and rule_admitted.get("household_dibao_absent") is True:
        conflicts.append({
            "field": "identities",
            "detail": "结构化字段标注低保对象，但原文记录未享受低保",
        })
    if "特困人员" in struct_ids and rule_admitted.get("household_tek_absent") is True:
        conflicts.append({
            "field": "identities",
            "detail": "结构化字段标注特困人员，但原文记录未享受特困",
        })
    return conflicts


_EXTRA_NARRATIVE_SECTION_RE = re.compile(
    r"(?:^|\n)\s*(?:[五六七八九十]+、|[^。\n]{0,4}(?:补充说明|入户核查|纳入建议|末尾补充|近况|备注)[：:])"
)
_AUXILIARY_DATA_CUE_RE = re.compile(
    r"(?:医保(?:数据|明细|记录|信息|参保|类型|缴费|报销)|城乡居民(?:基本)?医疗保险|城镇职工(?:基本)?医疗保险|居民医保|职工医保|"
    r"部门(?:推送|共享|辅助|回流)|民政(?:数据|信息)|教育(?:数据|资助)|残联(?:数据|信息)|卫健(?:数据|信息)|人社(?:数据|信息)|农业(?:数据|信息)|辅助信息|扩展数据)"
)
_WILLINGNESS_TEXT_CUE_RE = re.compile(
    r"(?:发展意愿|帮扶意愿|意愿调研|意愿调查|意愿登记|意愿等级|发展意向|帮扶意向|意向调查|意向登记|农户意向调查|农户意见|帮扶意见|问卷|后续打算|"
    r"更倾向于(?:在家务农|外出务工|外出打工|创业)|参与(?:种植|养殖)产业|具体倾向(?:种植|养殖|省外|省内|就近)|(?:不)?需要启动资金|想学点|"
    r"(?:计划|打算|准备|愿意|想要|想)(?:具体)?(?:种植|养殖|种|养|发展|申请|学习|参加|从事))"
)
_TABULAR_DATA_CUE_RE = re.compile(
    r"(?:^|\n)\s*\|[^|\n]+\|[^|\n]+\||"
    r"(?:^|\n)[^\n\t]{1,20}\t[^\n\t]{1,20}\t[^\n\t]{1,20}|"
    r"(?:数据表|明细表|台账表|信息表|清单表)[：:\n]"
)
_SECTION1_MEMBER_COUNT_RE = re.compile(r"一、家庭基本情况[^\n]*\n[^\n]*?[，,]\s*(\d+)\s*人")


def _format_single_table(table_name: str, payload: Any, max_rows: int = 20) -> str:
    """把单张未知结构的数据表（字典列表、二维数组、键值字典或原始文本）转为紧凑易读的管道表文本。"""
    header = f"【数据表：{table_name}】" if table_name else "【附带数据表】"
    if isinstance(payload, list):
        if not payload:
            return ""
        # 1. 对象行列表：[{"姓名": "...", "险种": "..."}, ...]
        if all(isinstance(r, dict) for r in payload[:5]):
            cols: list[str] = []
            for r in payload[:max_rows]:
                if not isinstance(r, dict):
                    continue
                for k in r.keys():
                    ks = str(k).strip()
                    if ks and not ks.startswith("_") and ks not in cols:
                        cols.append(ks)
            if not cols:
                return ""
            lines = [header, "列：" + " | ".join(cols[:16])]
            for r in payload[:max_rows]:
                if not isinstance(r, dict):
                    continue
                vals = []
                for c in cols[:16]:
                    v = r.get(c)
                    if isinstance(v, (dict, list)):
                        vs = json.dumps(v, ensure_ascii=False)[:80]
                    else:
                        vs = str(v if v is not None else "").strip()[:80]
                    vals.append(vs)
                if any(vals):
                    lines.append("- " + " | ".join(vals))
            if len(payload) > max_rows:
                lines.append(f"（共 {len(payload)} 行，以上展示前 {max_rows} 行）")
            return "\n".join(lines)
        # 2. 二维数组：[["列1", "列2"], ["值1", "值2"]]
        if all(isinstance(r, (list, tuple)) for r in payload[:3]):
            lines = [header]
            for idx, r in enumerate(payload[:max_rows + 1]):
                row_txt = " | ".join(str(x if x is not None else "").strip()[:60] for x in r[:16])
                if row_txt.strip(" |"):
                    lines.append(("列：" if idx == 0 else "- ") + row_txt)
            return "\n".join(lines)
        # 3. 纯字符串/标量列表
        flat = [str(x).strip()[:120] for x in payload[:max_rows] if str(x or "").strip()]
        return f"{header}\n" + "\n".join(f"- {x}" for x in flat) if flat else ""

    if isinstance(payload, dict):
        # 兼容 {"table_name": "...", "rows": [...]} / {"name": "...", "data": [...]} 形态
        nested_rows = payload.get("rows") or payload.get("records") or payload.get("data") or payload.get("items")
        if isinstance(nested_rows, list):
            tname = str(payload.get("table_name") or payload.get("name") or payload.get("title") or table_name or "").strip()
            return _format_single_table(tname, nested_rows, max_rows=max_rows)
        kv_lines = [header]
        for k, v in payload.items():
            if str(k).startswith("_") or v in (None, "", [], {}):
                continue
            vs = json.dumps(v, ensure_ascii=False)[:180] if isinstance(v, (dict, list)) else str(v).strip()[:180]
            if vs:
                kv_lines.append(f"- {k}：{vs}")
        return "\n".join(kv_lines) if len(kv_lines) > 1 else ""

    txt = str(payload or "").strip()
    return f"{header}\n{txt[:600]}" if txt else ""


def serialize_arbitrary_data_tables(data_tables: Any, *, max_chars: int = 3200) -> str:
    """将任意格式的多源业务数据表（字典映射、表列表、行列表或原始表格文本）序列化为高信息密度文本。

    中文说明：不写死任何表名或列名，确保未来新增医保、教育、残联、农业、人社、民政等任意扩展数据表
    均可直接送入大模型动态理解并与家庭主档信息拼接融合。
    """
    if not data_tables:
        return ""
    blocks: list[str] = []
    if isinstance(data_tables, dict):
        # 若顶层本身就是 {"table_name": ..., "rows": [...]} 单表对象
        if any(isinstance(data_tables.get(k), list) for k in ("rows", "records", "data")) and any(
            k in data_tables for k in ("table_name", "name", "title")
        ):
            blk = _format_single_table("", data_tables)
            if blk:
                blocks.append(blk)
        else:
            for tname, tval in data_tables.items():
                if str(tname).startswith("_") or tval in (None, "", [], {}):
                    continue
                blk = _format_single_table(str(tname), tval)
                if blk:
                    blocks.append(blk)
    elif isinstance(data_tables, list):
        # 判断是“表对象列表”还是“单张表的行列表”
        if data_tables and all(
            isinstance(x, dict) and any(k in x for k in ("rows", "records", "data", "table_name"))
            for x in data_tables[:3]
        ):
            for idx, tbl in enumerate(data_tables, start=1):
                tname = str(tbl.get("table_name") or tbl.get("name") or tbl.get("title") or f"数据表{idx}")
                blk = _format_single_table(tname, tbl)
                if blk:
                    blocks.append(blk)
        else:
            blk = _format_single_table("附带数据表", data_tables)
            if blk:
                blocks.append(blk)
    else:
        blk = _format_single_table("附带数据表", data_tables)
        if blk:
            blocks.append(blk)

    out = "\n\n".join(b for b in blocks if b).strip()
    return out[:max_chars]


def _extract_model_extra(obj: Any) -> dict[str, Any]:
    """安全提取 Pydantic 模型上通过 extra='allow' 透传的附加辅助字段，避免忽略外部系统补充数据。"""
    if obj is None:
        return {}
    extra = getattr(obj, "model_extra", None)
    if not isinstance(extra, dict) or not extra:
        return {}
    out: dict[str, Any] = {}
    for k, v in extra.items():
        if str(k).startswith("_") or v is None or v == "" or v == [] or v == {}:
            continue
        out[str(k)] = v
    return out


def format_auxiliary_and_survey_context(
    *,
    raw_text: str = "",
    structured_fam: Any = None,
    auxiliary_data: Optional[dict[str, Any]] = None,
    data_tables: Any = None,
    surveys: Any = None,
    family_resources: Any = None,
) -> tuple[str, str]:
    """将结构化辅助数据、任意未来扩展数据表、外部透传字段与农户发展意愿问卷格式化为清晰文本，供大模型统一抽取拼接。"""
    aux_parts: list[str] = []
    # 1. 优先序列化显式传入的多源业务数据表（data_tables）
    fam_tables = getattr(structured_fam, "data_tables", None) if structured_fam is not None else None
    eff_tables = data_tables if data_tables is not None else fam_tables
    if eff_tables:
        tbl_text = serialize_arbitrary_data_tables(eff_tables)
        if tbl_text:
            aux_parts.append(tbl_text)

    # 2. 合并 auxiliary_data 与 extra='allow' 透传的任意未来扩展键（若值为表格结构则同样按表序列化）
    merged_aux: dict[str, Any] = {}
    fam_aux = getattr(structured_fam, "auxiliary_data", None) if structured_fam is not None else None
    if isinstance(fam_aux, dict):
        merged_aux.update({k: v for k, v in fam_aux.items() if v not in (None, "", [], {})})
    if isinstance(auxiliary_data, dict):
        merged_aux.update({k: v for k, v in auxiliary_data.items() if v not in (None, "", [], {})})
    extra_fields = _extract_model_extra(structured_fam)
    for ek, ev in extra_fields.items():
        merged_aux.setdefault(ek, ev)

    if merged_aux:
        for k, v in merged_aux.items():
            if isinstance(v, (list, dict)):
                tbl_blk = _format_single_table(str(k), v)
                if tbl_blk:
                    aux_parts.append(tbl_blk)
                continue
            val_str = str(v).strip()
            if val_str:
                # 将中文分号拆分为独立行，防止不同成员的辅助信息（如各人医保险种）在同一行被误串人
                sub_lines = [s.strip() for s in re.split(r"[；;]+", val_str[:800]) if s.strip()]
                if len(sub_lines) > 1:
                    aux_parts.append(f"{k}：")
                    aux_parts.extend(sub_lines)
                else:
                    aux_parts.append(f"{k}：{val_str[:800]}")

    _, inline_survey = SurveyInterpreter.split_archive_and_survey(raw_text or "")
    survey_parts: list[str] = []
    if inline_survey and inline_survey.strip():
        survey_parts.append(inline_survey.strip())
    elif raw_text and _WILLINGNESS_TEXT_CUE_RE.search(raw_text):
        # 自由文本中夹带非标准表述的发展意愿段落/句子时，也单独摘出喂入问卷槽位，确保模型专注抽取
        will_lines = [
            ln.strip()
            for ln in raw_text.splitlines()
            if ln.strip() and _WILLINGNESS_TEXT_CUE_RE.search(ln)
        ]
        if will_lines:
            survey_parts.append("\n".join(will_lines))

    struct_surveys = surveys if surveys is not None else (getattr(structured_fam, "surveys", None) if structured_fam is not None else None)
    if struct_surveys and not survey_parts:
        for sv in struct_surveys:
            if isinstance(sv, dict):
                m_name = sv.get("member_name") or "家庭成员"
                qa_pairs = sv.get("qa_pairs") or []
                sv_raw = sv.get("raw_text") or ""
                structured_bits = [
                    f"{k}={sv.get(k)}"
                    for k in ("q1_income_way", "q2_farming_type", "q3_plant_types", "q4_breed_types", "q5_loan_intent", "q6_work_location", "q7_skill_intent", "q7_skill_types", "q8_public_job_intent")
                    if sv.get(k) not in (None, "", [])
                ]
            else:
                m_name = getattr(sv, "member_name", None) or "家庭成员"
                qa_pairs = getattr(sv, "qa_pairs", None) or []
                sv_raw = getattr(sv, "raw_text", None) or ""
                structured_bits = [
                    f"{k}={getattr(sv, k, None)}"
                    for k in ("q1_income_way", "q2_farming_type", "q3_plant_types", "q4_breed_types", "q5_loan_intent", "q6_work_location", "q7_skill_intent", "q7_skill_types", "q8_public_job_intent")
                    if getattr(sv, k, None) not in (None, "", [])
                ]
            lines_sv: list[str] = []
            for qa in qa_pairs:
                q_t = qa.get("question") if isinstance(qa, dict) else getattr(qa, "question", "")
                a_t = qa.get("answer") if isinstance(qa, dict) else getattr(qa, "answer", "")
                if q_t or a_t:
                    lines_sv.append(f"问：{q_t} 答：{a_t}")
            if structured_bits and not lines_sv:
                lines_sv.append("；".join(structured_bits))
            if sv_raw:
                lines_sv.append(str(sv_raw).strip())
            if lines_sv:
                survey_parts.append(f"{m_name}：" + " ｜ ".join(lines_sv))

    res_obj = family_resources if family_resources is not None else (getattr(structured_fam, "family_resources", None) if structured_fam is not None else None)
    if res_obj:
        res_dict = res_obj.model_dump(exclude_none=True) if hasattr(res_obj, "model_dump") else (res_obj if isinstance(res_obj, dict) else {})
        res_clean = {k: v for k, v in res_dict.items() if v not in (None, "", [], {})}
        if res_clean:
            survey_parts.append("家庭资源情况：" + json.dumps(res_clean, ensure_ascii=False))

    return "\n".join(aux_parts).strip(), "\n".join(survey_parts).strip()


def _is_standard_structured_export(
    raw_text: str,
    structured_fam: Any,
    rule_admitted: Optional[dict[str, Any]],
) -> bool:
    """
    判定是否为“极简纯模板结构化导出”（短模板、无补充段落、无自由评述、无复杂家庭叙述）。
    真实业务档案（含详述成员/收入支出/自主应对能力附注/因灾损失无突出困难栏/超 360 字）一律交由大模型深度理解，
    仅对极简结构化模板走快速通道（STRUCTURED_FAST_TRACK）。

    返回 True 表示可跳过模型抽取；任一特征表明存在实质语义理解价值即返回 False。
    """
    has_struct_reg = bool(
        (structured_fam and (getattr(structured_fam, "region", None) or "").strip())
        or (rule_admitted and rule_admitted.get("region"))
    )
    if not has_struct_reg or not (rule_admitted and rule_admitted.get("region")):
        return False
    text = (raw_text or "").strip()
    if (
        len(text) > 360
        or _EXTRA_NARRATIVE_SECTION_RE.search(text)
        or "其他自主应对能力相关情况" in text
        or "四、因灾损失" in text
    ):
        # 具备详尽档案叙述、自主应对附注、补充段落或无突出困难栏时，必须让大模型深度参与理解
        return False
    has_4sec = (
        "一、家庭基本情况" in text
        and "三保障" in text
        and ("家庭收入" in text or "家庭收支" in text)
        and "突出困难" in text
    )
    if not has_4sec:
        return False
    parsed_members = (rule_admitted or {}).get("members") or []
    if not parsed_members:
        return False
    struct_members = getattr(structured_fam, "members", None) or [] if structured_fam is not None else []
    # 原文解析出的成员少于结构化名单时，说明有成员只存在于结构化字段，需模型补齐
    if struct_members and len(parsed_members) < len(struct_members):
        return False
    return True


def needs_llm_fact_extraction(
    raw_text: str,
    *,
    structured_fam: Any = None,
    rule_extracted: Optional[dict[str, Any]] = None,
    rule_admitted: Optional[dict[str, Any]] = None,
    conflicts: Optional[list[dict[str, str]]] = None,
    auxiliary_text: str = "",
    data_tables: Any = None,
    surveys: Any = None,
    family_resources: Any = None,
    is_chat: bool = False,
) -> tuple[bool, list[str]]:
    """
    模型主导的家庭信息与多源数据表联合抽取调度判断：
    - 对话模式（is_chat）、含辅助/多源数据表（医保/教育/残联/农业等任意未来表）、含农户发展意愿问卷、
      含粘贴表格文本或存在实质自由叙述时，一律进入大模型抽取、理解与跨表拼接；
    - 仅当严格属于纯结构化短模板且无数据表、无问卷、无辅助数据、无冲突歧义时，保留快速通道兼容。

    返回 (是否需要调用模型, 触发原因列表)。
    """
    if not getattr(settings, "ENABLE_LLM_FACT_EXTRACTION", True):
        return False, ["LLM_EXTRACT_DISABLED"]

    text = (raw_text or "").strip()
    aux_inline, survey_inline = format_auxiliary_and_survey_context(
        raw_text=text,
        structured_fam=structured_fam,
        data_tables=data_tables,
        surveys=surveys,
        family_resources=family_resources,
    )
    eff_aux = "\n".join(p for p in ((auxiliary_text or "").strip(), aux_inline) if p).strip()
    reasons: list[str] = []
    if conflicts:
        reasons.append("STRUCTURED_TEXT_CONFLICT")
    if is_chat and (len(re.findall(r"[\u4e00-\u9fff]", text)) >= 4 or eff_aux or survey_inline):
        reasons.append("CONVERSATION_MODE")
    has_data_tables = bool(
        data_tables
        or (structured_fam is not None and getattr(structured_fam, "data_tables", None))
        or (text and _TABULAR_DATA_CUE_RE.search(text))
    )
    if has_data_tables:
        reasons.append("MULTI_TABLE_DATA_PRESENT")
    if eff_aux or _AUXILIARY_DATA_CUE_RE.search(text):
        reasons.append("AUXILIARY_DATA_PRESENT")
    if survey_inline or _WILLINGNESS_TEXT_CUE_RE.search(text):
        reasons.append("SURVEY_WILLINGNESS_PRESENT")

    if not text:
        # 无原文时若带辅助数据、问卷或冲突，依然交给模型统一抽取与甄别
        return (bool(reasons), reasons or ["STRUCTURED_FAST_TRACK"])

    # 无实质中文内容且无辅助/问卷数据时不必调用模型：
    # 这类输入无法抽出任何家庭事实，调用只会白等一次超时。
    if len(re.findall(r"[\u4e00-\u9fff]", text)) < 4 and not eff_aux and not survey_inline:
        return False, ["NO_MEANINGFUL_TEXT"]

    if _OTHER_AMBIGUITY_CUES_RE.search(text):
        reasons.append("AMBIGUITY_IN_TEXT")

    archive_part, _ = SurveyInterpreter.split_archive_and_survey(text)
    narrative_text = (archive_part or text).strip()
    if not reasons and not getattr(settings, "STRICT_LLM_EXTRACT_ALL", False):
        if _is_standard_structured_export(narrative_text, structured_fam, rule_admitted):
            return False, ["STRUCTURED_FAST_TRACK"]

    if _AMBIGUITY_CUES_RE.search(text) and "AMBIGUITY_IN_TEXT" not in reasons:
        reasons.append("AMBIGUITY_IN_TEXT")

    if len(narrative_text) >= 12:
        # 叙述达到一定长度即视为实质自由文本，规则难以覆盖其语义
        reasons.append("SUBSTANTIVE_NARRATIVE")
    if len(narrative_text) > 1800:
        reasons.append("LONG_ARCHIVE_SEGMENTED")

    if reasons:
        return True, reasons

    has_structured_region = bool(
        (structured_fam and (getattr(structured_fam, "region", None) or "").strip())
        or (rule_admitted and rule_admitted.get("region"))
    )
    has_structured_core = bool(
        structured_fam
        and (
            getattr(structured_fam, "members", None)
            or getattr(structured_fam, "identities", None)
            or getattr(structured_fam, "has_medical_need", None)
            or getattr(structured_fam, "has_housing_need", None)
            or getattr(structured_fam, "has_industry_need", None)
        )
    )
    if has_structured_region and has_structured_core:
        return False, ["STRUCTURED_FAST_TRACK"]

    return True, ["INCOMPLETE_STRUCTURED_FIELDS"]


def _safe_parse_json(raw: str) -> Optional[dict[str, Any]]:
    """尽力把模型输出解析为字典：兼容 Markdown 代码块包裹与前后夹带说明文字。"""
    if not raw:
        return None
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        obj = json.loads(cleaned)
        return obj if isinstance(obj, dict) else None
    except Exception:
        # 首次解析失败时退回正则截取最外层花括号，容忍模型附带解释性文字
        m = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if not m:
            return None
        try:
            obj = json.loads(m.group(0))
            return obj if isinstance(obj, dict) else None
        except Exception:
            return None


_BOILERPLATE_ARCHIVE_LINE_RE = re.compile(
    r"^(?:"
    r"\d+\.\s*义务教育[：:]\s*不存在.*?(?:失学|辍学)|"
    r"\d+\.\s*住房保障[：:]\s*住房类型为.*?(?:安全住房|稳固安全)|"
    r"\d+\.\s*安全饮水[：:]\s*饮水取水方式为.*?不存在饮水安全问题|"
    r"\d+\.\s*(?:工资性收入|生产经营性收入|财产性收入)[：:]\s*总收入\s*0(?:\.0+)?\s*元.*?(?:净收入\s*0(?:\.0+)?\s*元)?|"
    r"[二三四五]、[“\"].*?[”\"].*?[：:]?$"
    r")"
)


def condense_relevant_material(raw_text: str) -> str:
    """
    剥离问卷问答与完全无信号的空白套话，但绝不对长档案做 2,000 字符硬截断，
    确保长材料末尾交代的成员近况、已享待遇、补充说明或前后矛盾完整保留。

    输入原始档案文本，返回去除模板行后的压缩文本；若全部被过滤则退回原文。
    """
    archive_part, _ = SurveyInterpreter.split_archive_and_survey(raw_text or "")
    source = archive_part if archive_part else (raw_text or "")
    kept: list[str] = []
    for line in source.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if _BOILERPLATE_ARCHIVE_LINE_RE.match(stripped):
            continue
        kept.append(stripped)
    condensed = "\n".join(kept).strip()
    return condensed or source.strip()


_SECTION_SPLIT_RE = re.compile(
    r"(?m)^(?=(?:[一二三四五六七八九十]+、|(?:补充说明|家庭近况|末尾补充|入户核查补充|备注|已享受待遇)[：:]))"
)


def split_material_into_segments(condensed_text: str, max_segment_chars: int = 1600) -> list[str]:
    """
    将长家庭档案按章节、成员或自然段落分段，避免单次上下文过长或丢失末尾事实。
    若总长度 <= max_segment_chars，返回单段 `[condensed_text]`；
    若超过阈值，按章节/行边界切分，且每段自动携带首部属地与家庭概况头信息以防成员串户。
    """
    text = (condensed_text or "").strip()
    if not text:
        return []
    if len(text) <= max_segment_chars:
        return [text]

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    header_lines: list[str] = []
    # 仅取前几行中的短行作为户级头信息，长叙述行不当作头信息复用
    for ln in lines[:4]:
        if len(ln) <= 160:
            header_lines.append(ln)
    header_prefix = "\n".join(header_lines[:2]).strip()

    raw_blocks = [b.strip() for b in _SECTION_SPLIT_RE.split(text) if b.strip()]
    if len(raw_blocks) <= 1:
        # 未识别到章节标题时退化为按行切分，保证仍能分段
        raw_blocks = lines

    segments: list[str] = []
    current_buf: list[str] = []
    current_len = 0

    for block in raw_blocks:
        if len(block) > max_segment_chars:
            # 单章节超长时再按句末标点切块，避免一段仍超出模型上下文
            sub_chunks = [part.strip() for part in re.split(r"(?<=[。；;\n])", block) if part.strip()]
        else:
            sub_chunks = [block]

        for chunk in sub_chunks:
            if current_buf and current_len + len(chunk) + 1 > max_segment_chars:
                seg_body = "\n".join(current_buf).strip()
                if segments and header_prefix and not seg_body.startswith(header_prefix[:15]):
                    seg_body = f"【本户基本头信息】{header_prefix}\n{seg_body}"
                segments.append(seg_body)
                current_buf = [chunk]
                current_len = len(chunk)
            else:
                current_buf.append(chunk)
                current_len += len(chunk) + 1

    if current_buf:
        seg_body = "\n".join(current_buf).strip()
        if segments and header_prefix and not seg_body.startswith(header_prefix[:15]):
            seg_body = f"【本户基本头信息】{header_prefix}\n{seg_body}"
        segments.append(seg_body)

    return segments


def _build_extract_messages(
    segment_text: str,
    structured_fam: Any = None,
    *,
    segment_index: int = 1,
    segment_total: int = 1,
    auxiliary_text: str = "",
    survey_text: str = "",
) -> list[dict[str, str]]:
    """构造抽取用的 system+user 消息；保留家庭原文、辅助/部门数据与农户发展意愿问卷三段完整上下文。"""
    seg_tag = (
        f"<家庭原文 第{segment_index}/{segment_total}段>"
        if segment_total > 1
        else "<家庭原文>"
    )
    end_tag = "</家庭原文>"
    parts = [seg_tag, segment_text, end_tag]
    if auxiliary_text and segment_index == 1:
        parts.extend([
            "",
            "<辅助与部门数据>",
            auxiliary_text[:3400],
            "</辅助与部门数据>",
            "提示：请将上方各数据表及辅助信息与家庭原文按成员/户级自动拼接融合，并把跨表关键发现写入 auxiliary_insights 与对应 members/户级字段。",
        ])
    if survey_text and segment_index == 1:
        parts.extend([
            "",
            "<农户发展意愿问卷（未来发展辅助）>",
            survey_text[:1800],
            "</农户发展意愿问卷（未来发展辅助）>",
            "提示：请通读上方发展意愿并务必输出 survey_intent（提取具体种植作物 planting_items、养殖品种 breeding_items、技能 skill_topics、贷款 loan_intent、公益岗 public_job_intent、创业 entrepreneurship_intent 及其他未来方向 other_future_topics）。",
        ])
    if structured_fam is not None:
        summary = {
            k: v for k, v in {
                "region": getattr(structured_fam, "region", None),
                "identities": getattr(structured_fam, "identities", None),
                "household_size": getattr(structured_fam, "household_size", None),
                "members": [
                    {"role_name": m.role_name, "age": m.age, "is_student": m.is_student}
                    for m in (getattr(structured_fam, "members", None) or [])
                ],
            }.items() if v
        }
        if summary:
            parts.extend(["", "<结构化字段>", json.dumps(summary, ensure_ascii=False), "</结构化字段>"])
    sys_prompt = LLM_EXTRACT_SYSTEM_PROMPT
    if auxiliary_text and segment_index == 1:
        sys_prompt += _EXTRACT_MULTI_TABLE_ADDON
    if survey_text and segment_index == 1:
        sys_prompt += _EXTRACT_SURVEY_ADDON
    return [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": "\n".join(parts)},
    ]


def _merge_segment_llm_payloads(payloads: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge extracted JSON payloads across multiple segments of a long household archive.

    中文说明：把多段抽取结果合并为一份事实字典，列表去重累加、布尔取或、成员按称谓归并。
    """
    # 中文说明：跨段合并时列表字段去重累加、布尔字段取或、成员按称谓合并，后段取值覆盖前段以保留末尾更正。
    if not payloads:
        return {}
    if len(payloads) == 1:
        return payloads[0]

    merged: dict[str, Any] = {
        "household_portrait": "",
        "region": None,
        "town": None,
        "household_size": None,
        "annual_household_income": None,
        "annual_per_capita_income": None,
        "rigid_expenses": None,
        "confirmed_identities": [],
        "ambiguous_identities": [],
        "poverty_causes": [],
        "health_tags": [],
        "industry_crops": [],
        "has_medical_need": False,
        "has_housing_need": False,
        "has_water_need": False,
        "has_industry_need": False,
        "auxiliary_insights": [],
        "future_willingness_hints": [],
        "survey_intent": {},
        "uncertain_needs": [],
        "intent_signals": [],
        "resolved_needs": [],
        "already_received_benefits": [],
        "pension_scheme_advisories": [],
        "conflicts": [],
        "missing_hints": [],
        "evidence": {},
        "members": [],
    }
    members_by_role: dict[str, dict[str, Any]] = {}

    for p in payloads:
        if not isinstance(p, dict):
            continue
        if isinstance(p.get("household_portrait"), str) and p["household_portrait"].strip():
            merged["household_portrait"] = p["household_portrait"].strip()
        if not merged["region"] and isinstance(p.get("region"), str) and p["region"].strip():
            merged["region"] = p["region"].strip()
        if not merged["town"] and isinstance(p.get("town"), str) and p["town"].strip():
            merged["town"] = p["town"].strip()
        for num_key in ("household_size", "annual_household_income", "annual_per_capita_income", "rigid_expenses"):
            if merged.get(num_key) is None and p.get(num_key) is not None and not isinstance(p.get(num_key), bool):
                merged[num_key] = p[num_key]

        for list_key in (
            "confirmed_identities",
            "ambiguous_identities",
            "poverty_causes",
            "health_tags",
            "industry_crops",
            "auxiliary_insights",
            "future_willingness_hints",
            "uncertain_needs",
            "intent_signals",
            "already_received_benefits",
            "missing_hints",
        ):
            for item in p.get(list_key) or []:
                if isinstance(item, str) and item.strip() and item.strip() not in merged[list_key]:
                    merged[list_key].append(item.strip())

        for bool_key in ("has_medical_need", "has_housing_need", "has_water_need", "has_industry_need"):
            if p.get(bool_key) is True:
                merged[bool_key] = True

        for rn in p.get("resolved_needs") or []:
            if isinstance(rn, dict) and (rn.get("problem") or rn.get("query")):
                merged["resolved_needs"].append(rn)

        for adv in p.get("pension_scheme_advisories") or []:
            if isinstance(adv, dict) and adv not in merged["pension_scheme_advisories"]:
                merged["pension_scheme_advisories"].append(adv)

        for conf in p.get("conflicts") or []:
            if isinstance(conf, dict) and conf.get("detail"):
                merged["conflicts"].append(conf)

        if isinstance(p.get("evidence"), dict):
            for k, v in p["evidence"].items():
                if isinstance(v, str) and v.strip():
                    merged["evidence"][k] = v.strip()

        if isinstance(p.get("survey_intent"), dict) and p["survey_intent"]:
            si_dst = merged.setdefault("survey_intent", {})
            si_src = p["survey_intent"]
            for s_list_k in ("planting_items", "breeding_items", "skill_topics", "other_future_topics", "work_location_hints"):
                for v in si_src.get(s_list_k) or []:
                    vs = str(v or "").strip()
                    if vs and vs not in si_dst.setdefault(s_list_k, []):
                        si_dst[s_list_k].append(vs)
            for s_bool_k in ("has_willingness", "public_job_intent", "loan_intent", "entrepreneurship_intent", "suppress_planting"):
                if si_src.get(s_bool_k) is True:
                    si_dst[s_bool_k] = True
            for mi in si_src.get("member_intents") or []:
                if isinstance(mi, dict):
                    si_dst.setdefault("member_intents", []).append(mi)

        for lm in p.get("members") or []:
            if not isinstance(lm, dict):
                continue
            rname = str(lm.get("role_name") or "").strip()
            if not rname:
                # 无称谓的成员无法与其他段对齐，直接跳过防止产生重复成员
                continue
            existing = members_by_role.get(rname)
            if existing is None:
                existing = dict(lm)
                members_by_role[rname] = existing
                merged["members"].append(existing)
            else:
                for k, v in lm.items():
                    if v is None or v == "" or v == []:
                        continue
                    if k in ("health_tags", "education_stages") and isinstance(v, list):
                        cur = existing.setdefault(k, [])
                        for x in v:
                            if x and x not in cur:
                                cur.append(x)
                    elif k == "evidence" and isinstance(v, str):
                        prev_ev = existing.get("evidence") or ""
                        if v not in prev_ev:
                            existing["evidence"] = f"{prev_ev}；{v}".strip("；")
                    else:
                        # Later segments (tail updates/corrections) override or fill earlier values
                        existing[k] = v

    return merged


async def run_llm_fact_extraction(
    db: Optional[AsyncSession],
    *,
    raw_text: str,
    structured_fam: Any = None,
    profiles: Optional[dict[str, Any]] = None,
    budget: Optional[ExecutionBudget] = None,
    trigger_reasons: Optional[list[str]] = None,
    auxiliary_text: str = "",
    data_tables: Any = None,
    survey_text: str = "",
) -> tuple[Optional[dict[str, Any]], ModelCallResult]:
    """Call Chat model to extract household/member facts, arbitrary data tables, and future willingness clues.

    中文说明：先压缩家庭档案并完整附带多源数据表与农户发展意愿问卷，交由模型联合抽取与跨表拼接，返回 (合并后的事实字典或 None, 模型调用结果)。
    """
    # 中文说明：长材料先压缩再分段，并完整附带多源业务数据表与发展意愿问卷，保证不丢弃任何传入信息。
    relevant = condense_relevant_material(raw_text)
    aux_auto, survey_auto = format_auxiliary_and_survey_context(
        raw_text=raw_text,
        structured_fam=structured_fam,
        data_tables=data_tables,
    )
    eff_aux = "\n".join(p for p in ((auxiliary_text or "").strip(), aux_auto) if p).strip()
    eff_survey = (survey_text or "").strip() or survey_auto
    segments = split_material_into_segments(relevant, max_segment_chars=1600)
    if not segments and (eff_aux or eff_survey):
        # 即使未传传统家庭档案正文，仅传了辅助数据或意愿问卷也必须交由大模型甄别理解
        segments = ["（以附带的辅助数据与农户发展意愿问卷为准）"]
    if not segments:
        return None, ModelCallResult(None, "SKIPPED_EMPTY", 0.0)

    # 查进程内抽取缓存：同户同一份压缩原文+辅助数据+问卷不重复调用大模型
    struct_sig = (
        f"{getattr(structured_fam, 'region', '')}|{getattr(structured_fam, 'household_size', '')}|"
        f"{len(getattr(structured_fam, 'members', None) or [])}"
        if structured_fam is not None else ""
    )
    cache_key = hashlib.md5(
        f"{EXTRACT_PROMPT_VERSION}|{relevant}|{eff_aux}|{eff_survey}|{struct_sig}".encode("utf-8")
    ).hexdigest()
    cached_payload = _EXTRACT_CACHE.get(cache_key)
    if cached_payload is not None:
        return dict(cached_payload), ModelCallResult(dict(cached_payload), "CACHE_HIT", 0.0)

    is_hard_case = bool(
        len(segments) > 1
        or (trigger_reasons and any(r in ("STRUCTURED_TEXT_CONFLICT", "AMBIGUITY_IN_TEXT", "LONG_ARCHIVE_SEGMENTED", "AUXILIARY_DATA_PRESENT") for r in trigger_reasons))
        or (len(relevant) + len(eff_aux) + len(eff_survey)) >= int(settings.CHAT_HARD_CASE_MIN_CHARS)
    )
    # 疑难档案或附带辅助/问卷数据时放宽超时，避免被过早中断
    timeout_sec = float(
        settings.CHAT_HARD_CASE_TIMEOUT_SEC if is_hard_case else settings.CHAT_EXTRACT_TIMEOUT_SEC
    )

    parsed_segments: list[dict[str, Any]] = []
    total_latency_ms = 0.0
    last_res: Optional[ModelCallResult] = None

    # 常规单段档案控制输出 token 上限（360），含多源数据表/问卷或长段时放宽到 720，减少冗余生成并杜绝截断
    seg_max_tokens = 360 if (len(segments) == 1 and len(relevant) < 1400 and not eff_aux and not eff_survey) else 720

    for idx, seg_text in enumerate(segments, start=1):
        messages = _build_extract_messages(
            seg_text,
            structured_fam,
            segment_index=idx,
            segment_total=len(segments),
            auxiliary_text=eff_aux,
            survey_text=eff_survey,
        )
        res = await ModelScheduler.call_chat(
            db,
            messages=messages,
            profiles=profiles,
            purpose="extract",
            max_tokens=seg_max_tokens,
            temperature=0.0,
            timeout_sec=timeout_sec,
            budget=budget,
            enabled=getattr(settings, "ENABLE_LLM_FACT_EXTRACTION", True),
        )
        total_latency_ms += res.latency_ms
        last_res = res
        if not res.value:
            continue
        parsed = _safe_parse_json(str(res.value))
        if parsed:
            parsed_segments.append(parsed)

    if not parsed_segments:
        # 全部段解析失败时区分“有输出但格式错误”与“完全无输出”，便于上层定位原因
        if last_res and last_res.value:
            return None, ModelCallResult(None, "FALLBACK_PARSE_ERROR", total_latency_ms, "invalid_json")
        return None, last_res or ModelCallResult(None, "FALLBACK_EMPTY", total_latency_ms)

    merged_payload = _merge_segment_llm_payloads(parsed_segments)
    _EXTRACT_CACHE.put(cache_key, merged_payload)
    status = "CALLED" if len(segments) == 1 else f"CALLED_SEGMENTED_{len(segments)}"
    return merged_payload, ModelCallResult(merged_payload, status, total_latency_ms)


_IDENTITY_ALIAS_MAP = {
    "脱贫户": "脱贫户/脱贫人口",
    "脱贫人口": "脱贫户/脱贫人口",
    "低保户": "低保对象",
    "低保": "低保对象",
    "特困户": "特困人员",
    "五保户": "特困人员",
    "监测户": "监测对象(防止返贫致贫对象)",
    "监测对象": "监测对象(防止返贫致贫对象)",
}


_KIN_ALIAS_MAP: dict[str, str] = {
    "户主": "户主",
    "本人": "户主",
    "配偶": "配偶",
    "妻子": "配偶",
    "之妻": "配偶",
    "妻": "配偶",
    "丈夫": "配偶",
    "之夫": "配偶",
    "夫": "配偶",
    "爱人": "配偶",
    "女儿": "之女",
    "之女": "之女",
    "儿子": "之子",
    "之子": "之子",
    "孙女": "之孙女",
    "之孙女": "之孙女",
    "孙子": "之孙子",
    "之孙子": "之孙子",
    "父亲": "之父",
    "之父": "之父",
    "母亲": "之母",
    "之母": "之母",
}


def _canonical_kin_role(role_text: str) -> str:
    """把跨表不一致的亲属称谓（如「女儿」与「之女」、「妻子」与「配偶」）归一到统一标准称谓，供跨表成员拼接对齐。"""
    s = str(role_text or "").strip()
    if not s:
        return ""
    m_paren = re.search(r"[（(]([^）)]+)[）)]", s)
    inner = m_paren.group(1).strip() if m_paren else s
    return _KIN_ALIAS_MAP.get(inner, _KIN_ALIAS_MAP.get(s, ""))


def _extract_bare_person_name(role_text: str) -> str:
    """从「陈小芳（之女）」提取姓名部分「陈小芳」；若本身只是称谓则返回空串。"""
    s = str(role_text or "").strip()
    bare = re.split(r"[（(]", s, maxsplit=1)[0].strip()
    if not bare or bare in _KIN_ALIAS_MAP or bare in ("家庭成员", "成员", "本户", "整户"):
        return ""
    return bare


def merge_llm_facts_safely(
    *,
    raw_text: str,
    eligibility_facts: dict[str, Any],
    extracted_facts: dict[str, Any],
    clues: dict[str, Any],
    evidence_map: dict[str, Any],
    llm_payload: Optional[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[str]]:
    """Merge LLM-extracted facts, member attributes, and problem/intent analysis into eligibility_facts and retrieval_clues.

    中文说明：按字段分级落位模型结果——强证据事实并入准入事实，歧义与意向只进检索线索，并返回需追问的问题列表。
    """
    # 中文说明：模型结果按字段分级落位——身份/健康等强证据事实进 eligibility_facts，歧义与意向只进检索线索。
    extra_questions: list[str] = []
    if not llm_payload:
        return eligibility_facts, extracted_facts, clues, extra_questions

    # 1. Region / town supplement only when deterministic extraction missed it (never override conflict)
    # 只在规则未抽到属地时用模型结果补位，绝不覆盖已有结论，避免模型改写属地
    if not eligibility_facts.get("region") and isinstance(llm_payload.get("region"), str):
        reg = extract_region(llm_payload["region"])
        if reg and reg != "江西省":
            eligibility_facts["region"] = reg
            extracted_facts["region"] = reg
            if not eligibility_facts.get("town") and isinstance(llm_payload.get("town"), str):
                tw = extract_town(llm_payload["town"])
                if tw:
                    eligibility_facts["town"] = tw
                    extracted_facts["town"] = tw

    # 1b. 户级数值与产业品种跨表融合（大模型从自由文本或任意外部数据表提取后，在规则未赋值时补位）
    if eligibility_facts.get("household_size") is None and llm_payload.get("household_size") is not None and not isinstance(llm_payload.get("household_size"), bool):
        try:
            hs_val = int(str(llm_payload["household_size"]).strip())
            if 1 <= hs_val <= 50:
                eligibility_facts["household_size"] = hs_val
                extracted_facts["household_size"] = hs_val
        except (TypeError, ValueError):
            pass
    for fin_key in ("annual_household_income", "annual_per_capita_income", "rigid_expenses"):
        if eligibility_facts.get(fin_key) is None and llm_payload.get(fin_key) is not None and not isinstance(llm_payload.get(fin_key), bool):
            try:
                fval = float(str(llm_payload[fin_key]).strip().replace("元", "").replace(",", ""))
                if fval >= 0:
                    eligibility_facts[fin_key] = fval
                    extracted_facts[fin_key] = fval
            except (TypeError, ValueError):
                pass
    for crop_item in llm_payload.get("industry_crops") or []:
        cs = str(crop_item or "").strip()
        if cs and cs not in eligibility_facts.setdefault("industry_crops", []):
            eligibility_facts["industry_crops"].append(cs)
            if cs not in extracted_facts.setdefault("industry_crops", []):
                extracted_facts["industry_crops"].append(cs)
            if eligibility_facts.get("has_industry_need") is None:
                eligibility_facts["has_industry_need"] = True
                extracted_facts["has_industry_need"] = True

    # 2. Ambiguous identities -> ONLY retrieval_clues (never eligibility_facts!)
    # 歧义身份只用于扩大政策检索范围，写入准入事实会直接影响资格判定
    for raw_ident in llm_payload.get("ambiguous_identities") or []:
        ident = _IDENTITY_ALIAS_MAP.get(str(raw_ident or "").strip(), str(raw_ident or "").strip())
        if ident in _VALID_IDENTITIES and ident not in (eligibility_facts.get("identities") or []):
            if ident not in clues["ambiguous_identities"]:
                clues["ambiguous_identities"].append(ident)
            short = ident.split("(")[0].split("/")[0]
            if short not in clues["query_terms"]:
                clues["query_terms"].append(short)

    # 3. Confirmed identities: accept only if not explicitly negated by deterministic rules or ambiguous in text
    ambiguous_text_guard = bool(re.search(r"低保\s*或\s*特困|特困\s*或\s*低保", raw_text or ""))
    for raw_ident in llm_payload.get("confirmed_identities") or []:
        ident = _IDENTITY_ALIAS_MAP.get(str(raw_ident or "").strip(), str(raw_ident or "").strip())
        if ident not in _VALID_IDENTITIES:
            # 模型可能输出枚举外名称，直接丢弃以免污染身份集合
            continue
        if ident == "低保对象" and (eligibility_facts.get("household_dibao_absent") or ambiguous_text_guard):
            continue
        if ident == "特困人员" and (eligibility_facts.get("household_tek_absent") or ambiguous_text_guard):
            continue
        if ident not in eligibility_facts.setdefault("identities", []):
            anchor_map = {
                "低保对象": ("低保",),
                "特困人员": ("特困", "五保"),
                "脱贫户/脱贫人口": ("脱贫", "建档立卡"),
                "监测对象(防止返贫致贫对象)": ("监测", "返贫", "突发严重", "边缘易致贫"),
                "残疾人": ("残疾",),
                "孤儿/困境儿童": ("孤儿", "事实无人抚养", "困境儿童"),
                "高校毕业生": ("高校毕业生", "毕业"),
            }
            anchors = anchor_map.get(ident, ())
            # 必须能在原文找到对应关键词锚点才采纳，防止模型凭常识臆造身份
            if not anchors or any(a in (raw_text or "") for a in anchors):
                eligibility_facts["identities"].append(ident)
                if ident not in extracted_facts.setdefault("identities", []):
                    extracted_facts["identities"].append(ident)

    # 0. 保存模型生成的精炼家庭核心画像与辅助数据甄别结论（透传给对症判断、归因与完整响应）
    portrait = str(llm_payload.get("household_portrait") or "").strip()
    if portrait:
        eligibility_facts["household_portrait"] = portrait[:100]
        extracted_facts["household_portrait"] = portrait[:100]

    has_real_survey = bool(
        (isinstance(eligibility_facts.get("survey_profile"), dict) and eligibility_facts["survey_profile"].get("has_survey"))
        or re.search(r"发展意愿(?:调研)?问卷|农户发展意愿", raw_text or "")
    )
    raw_aux_ins = [
        str(ins or "").strip()
        for ins in (llm_payload.get("auxiliary_insights") or [])
        if str(ins or "").strip()
        and (has_real_survey or not str(ins or "").strip().startswith(("发展意愿问卷", "意愿问卷")))
    ]
    if raw_aux_ins:
        aux_insights_out = eligibility_facts.setdefault("auxiliary_insights", [])
        clue_aux_out = clues.setdefault("auxiliary_insights", [])
        for ins_s in raw_aux_ins:
            if ins_s[:80] not in aux_insights_out:
                aux_insights_out.append(ins_s[:80])
            if ins_s[:80] not in clue_aux_out:
                clue_aux_out.append(ins_s[:80])
        extracted_facts["auxiliary_insights"] = list(aux_insights_out)

    raw_future_hints = [str(fh or "").strip() for fh in (llm_payload.get("future_willingness_hints") or []) if str(fh or "").strip()]
    if raw_future_hints:
        future_hints = clues.setdefault("future_willingness_hints", [])
        for fh_s in raw_future_hints:
            if fh_s[:60] not in future_hints:
                future_hints.append(fh_s[:60])
                if fh_s[:40] not in clues["query_terms"]:
                    clues["query_terms"].append(fh_s[:40])

    # 将大模型动态抽取的开放式发展意愿（不依赖固定问答模板）融合进 survey_profile，驱动三级分类政策召回与未来辅助推荐
    llm_survey_intent = llm_payload.get("survey_intent")
    if isinstance(llm_survey_intent, dict) and llm_survey_intent:
        merged_survey = SurveyInterpreter.merge_llm_survey_intent(
            eligibility_facts.get("survey_profile") or extracted_facts.get("survey_profile"),
            llm_survey_intent,
            household_members=eligibility_facts.get("members") or [],
            extra_future_hints=raw_future_hints,
        )
        if merged_survey and merged_survey.get("has_survey"):
            eligibility_facts["survey_profile"] = merged_survey
            extracted_facts["survey_profile"] = merged_survey
            for kw in merged_survey.get("retrieval_keywords") or []:
                if kw and kw not in clues["query_terms"]:
                    clues["query_terms"].append(kw)
            s_dirs = merged_survey.get("directives") or {}
            if (s_dirs.get("supplement_planting") or s_dirs.get("supplement_breeding")) and "产业帮扶" not in clues["uncertain_needs"]:
                clues["uncertain_needs"].append("产业帮扶")
            if (s_dirs.get("supplement_skill") or s_dirs.get("prefer_entrepreneurship")) and "就业帮扶" not in clues["uncertain_needs"]:
                clues["uncertain_needs"].append("就业帮扶")
            if s_dirs.get("supplement_public_job") and "公益岗位帮扶" not in clues["uncertain_needs"]:
                clues["uncertain_needs"].append("公益岗位帮扶")
            if s_dirs.get("prefer_micro_loan") and "金融帮扶" not in clues["uncertain_needs"]:
                clues["uncertain_needs"].append("金融帮扶")

    # 4. Poverty causes / health / needs / resolved_needs / intent_signals
    # 模型产出的致贫原因先按官方 10 项口径归一，原文直接出现或有客观事实锚点即采纳
    _cause_anchor_map = {
        "因病": ("因病", "大病", "慢性病", "住院", "癌", "脑出血", "医疗", "医药"),
        "因残": ("因残", "残疾"),
        "因学": ("因学", "在读", "学费", "就读"),
        "因缺劳动力": ("缺劳动", "无劳动", "丧失劳动", "瘫痪"),
        "因安全住房": ("危房", "非安全住房", "简易房", "漏雨"),
        "因务工就业不稳": ("就业不稳", "工作不稳定", "未就业", "失业", "打零工"),
        "因自然灾害": ("受灾", "洪涝", "台风", "火灾"),
        "因意外事故": ("意外", "车祸", "交通事故", "工伤"),
        "因产业失败项目": ("产业失败", "产业项目失败", "亏本"),
    }
    raw_blob = raw_text or ""
    for cause in normalize_poverty_cause_list(llm_payload.get("poverty_causes") or []):
        if cause == "其他" and "其他" not in raw_blob:
            continue
        if cause not in eligibility_facts.setdefault("poverty_causes", []):
            anchors = _cause_anchor_map.get(cause, (cause,))
            if any(a in raw_blob for a in anchors):
                eligibility_facts["poverty_causes"].append(cause)

    for htag in llm_payload.get("health_tags") or []:
        if isinstance(htag, str) and htag and htag not in eligibility_facts.setdefault("health_tags", []):
            eligibility_facts["health_tags"].append(htag)

    # 中文说明：模型 true 只在“尚未确认为真”时采纳；原文有明确否定表述时一律不采纳，
    # 防止模型凭常识臆造需求。不能要求字段严格为 None——调用方历史实现会传 False（未知态），
    # 那会把模型的有效结论全部丢弃。
    denial_patterns = {
        "has_medical_need": r"(?:无|没有|不存在|未发生|未产生|未出现)[^，。；]{0,8}(?:医疗|医药|看病|住院|就医)",
        "has_housing_need": r"(?:无|没有|不存在|不属于)[^，。；]{0,8}(?:危房|住房安全)|住房安全(?:稳固|有保障)|属于安全住房",
        "has_water_need": r"不存在饮水安全问题|饮水无问题|水质达标",
        "has_industry_need": r"(?:无|没有|未发展|未开展|不发展)[^，。；]{0,8}(?:种植|养殖)",
    }
    for bool_key in ("has_medical_need", "has_housing_need", "has_water_need", "has_industry_need"):
        if eligibility_facts.get(bool_key) is True:
            # 确定性规则已确认为真，无需模型补位
            continue
        if bool_key == "has_housing_need" and eligibility_facts.get("housing_safe") is True:
            # 已确认住房安全时不再接受模型的住房需求判定，避免与档案结论冲突
            continue
        if re.search(denial_patterns.get(bool_key, r"(?!x)x"), raw_blob):
            # 原文明确否定（如“无医疗支出”“住房安全稳固”）时不采纳模型结论
            continue
        if llm_payload.get(bool_key) is True:
            eligibility_facts[bool_key] = True
            extracted_facts[bool_key] = True

    if eligibility_facts.get("household_dibao_absent") is True and clues.get("ambiguous_identities"):
        clues["ambiguous_identities"] = [i for i in clues["ambiguous_identities"] if i != "低保对象"]
    if eligibility_facts.get("household_tek_absent") is True and clues.get("ambiguous_identities"):
        clues["ambiguous_identities"] = [i for i in clues["ambiguous_identities"] if i != "特困人员"]

    for u_need in llm_payload.get("uncertain_needs") or []:
        if isinstance(u_need, str) and u_need.strip() and u_need.strip() not in clues["uncertain_needs"]:
            clues["uncertain_needs"].append(u_need.strip())

    intent_signals = clues.setdefault("intent_signals", [])
    for sig in llm_payload.get("intent_signals") or []:
        if isinstance(sig, str) and sig.strip() in _VALID_INTENT_SIGNALS and sig.strip() not in intent_signals:
            intent_signals.append(sig.strip())

    resolved_needs = clues.setdefault("resolved_needs", [])
    for rn in llm_payload.get("resolved_needs") or []:
        if not isinstance(rn, dict):
            continue
        cat = str(rn.get("need_category") or "").strip()
        prob = str(rn.get("problem") or "").strip()
        q_str = str(rn.get("query") or prob).strip()
        willingness = str(rn.get("willingness") or "EXPLICIT").strip().upper()
        if not (prob or q_str):
            # 既无问题描述也无检索词的需求项无法使用，跳过
            continue
        resolved_needs.append({
            "need_category": cat,
            "problem": prob,
            "willingness": willingness if willingness in ("EXPLICIT", "IMPLICIT", "UNCERTAIN", "FUTURE") else "EXPLICIT",
            "member": str(rn.get("member") or "整户").strip(),
            "query": q_str,
            "evidence": str(rn.get("evidence") or "").strip(),
        })
        if cat and cat not in clues["uncertain_needs"]:
            clues["uncertain_needs"].append(cat)
        if q_str and q_str not in clues["query_terms"]:
            clues["query_terms"].append(q_str)

    already_received = clues.setdefault("already_received_benefits", [])
    for arb in llm_payload.get("already_received_benefits") or []:
        if isinstance(arb, str) and arb.strip() and arb.strip() not in already_received:
            already_received.append(arb.strip())

    # 4b. 养老险种「疑似职工养老」提示（仅提示，绝不进入 eligibility_facts / 待核验）
    #
    # 背景：`high_retirement_pension` 按金额阈值推断职工养老已停用（口径错误、无制度依据）。
    # 但档案中确实可能出现“原单位为某厂、按月领取退休金”这类语义线索，纯规则无法可靠判断，
    # 适合交给 LLM。该判断只作为经办人员的人工留意提示，不参与任何资格判定，
    # 因此结果只写入 retrieval_clues，且不生成 pending_questions。
    advisories = clues.setdefault("pension_scheme_advisories", [])
    for adv in llm_payload.get("pension_scheme_advisories") or []:
        if not isinstance(adv, dict):
            continue
        scheme = str(adv.get("scheme") or "").strip()
        evidence = str(adv.get("evidence") or "").strip()
        # 只接受明确枚举，且必须有原文依据，防止模型臆测
        if scheme not in _VALID_PENSION_SCHEMES or not evidence:
            continue
        member = str(adv.get("member") or "整户").strip() or "整户"
        confidence = str(adv.get("confidence") or "LOW").strip().upper()
        if confidence not in ("HIGH", "MEDIUM", "LOW"):
            confidence = "LOW"
        item = {
            "member": member,
            "scheme": scheme,
            "confidence": confidence,
            "evidence": evidence,
        }
        if item not in advisories:
            advisories.append(item)

    # 5. Conflicts & evidence preservation
    llm_ev = llm_payload.get("evidence")
    if isinstance(llm_ev, dict):
        for k, v in llm_ev.items():
            if isinstance(v, str) and v.strip() and k not in evidence_map:
                evidence_map[k] = {"text": v.strip(), "source": "LLM"}

    for conf in llm_payload.get("conflicts") or []:
        if isinstance(conf, dict) and conf.get("detail"):
            # 冲突需转化为向用户追问的问题，不能静默吞掉
            clues["conflicts"].append({"field": str(conf.get("field") or "unknown"), "detail": str(conf["detail"])})
            extra_questions.append(f"信息存在冲突：{conf['detail']}，请核实。")

    for hint in llm_payload.get("missing_hints") or []:
        if isinstance(hint, str) and hint.strip():
            clues["missing_hints"].append(hint.strip())

    # 6. Member enrichment: match existing members or append new ones with explicit per-member isolation
    # 跨表融合完成后，同时把成员层面的在读学段、健康标签与特殊标签汇总回户级字段，确保规则引擎直接使用模型拼接结果
    llm_members = llm_payload.get("members") or []
    if isinstance(llm_members, list) and llm_members:
        existing_members = eligibility_facts.setdefault("members", [])
        by_role = {m.get("role_name"): m for m in existing_members if m.get("role_name")}
        for lm in llm_members:
            if not isinstance(lm, dict):
                continue
            rname = str(lm.get("role_name") or "").strip()
            if not rname:
                continue
            target = by_role.get(rname)
            if target is None:
                lm_pname = _extract_bare_person_name(rname)
                lm_kin = _canonical_kin_role(rname)
                # 1. 按姓名或包含关系对齐
                target = next(
                    (
                        m for m in existing_members
                        if (m.get("base_role") and m["base_role"] == rname)
                        or (m.get("role_name") and (rname in m["role_name"] or m["role_name"] in rname))
                        or (lm_pname and (lm_pname == str(m.get("person_name") or "").strip() or lm_pname in str(m.get("role_name") or "")))
                    ),
                    None,
                )
                # 2. 跨表称谓同义对齐（如主档写“女儿”、医保/教育表写“之女”，且户内该亲属称谓唯一时自动合并）
                if target is None and lm_kin:
                    kin_matches = [
                        m for m in existing_members
                        if _canonical_kin_role(str(m.get("base_role") or m.get("role_name") or "")) == lm_kin
                    ]
                    if len(kin_matches) == 1:
                        target = kin_matches[0]
            # 称谓不完全一致时按基础称谓或包含关系兜底匹配，避免同一成员被重复建档
            if target is None:
                # 若档案已完整解析出全部具名户籍成员（如 7 人户已齐 7 名具名成员），
                # 禁止再把模型输出的合称/未匹配称谓（如“孙子孙女”“儿媳”）追加为幽灵成员，
                # 否则缺少 is_student/age 的幽灵成员会引发大量“学段待核验”假核验。
                hh_size = eligibility_facts.get("household_size")
                if (
                    hh_size is not None
                    and len(existing_members) >= int(hh_size)
                    and all(m.get("person_name") for m in existing_members)
                ):
                    continue
                target = {
                    "member_ref_id": f"P{len(existing_members) + 1:02d}",
                    "role_name": rname,
                    "health_tags": [],
                }
                existing_members.append(target)
                by_role[rname] = target

            raw_age = lm.get("age")
            if target.get("age") is None and raw_age is not None and not isinstance(raw_age, bool):
                try:
                    parsed_age = int(str(raw_age).strip())
                    if 0 <= parsed_age <= 120:
                        target["age"] = parsed_age
                except (TypeError, ValueError):
                    pass
            # 防张冠李戴守卫：若确定性解析已明确该具名成员为“健康”且原文其所在句不含患病/残疾词，
            # 禁止模型把其他成员的病种或健康标签错误挂到该健康成员身上。
            member_has_illness_in_raw = True
            if target.get("explicit_healthy") is True and target.get("person_name"):
                pname = str(target["person_name"])
                member_has_illness_in_raw = any(
                    pname in para and bool(re.search(r"患|大病|慢病|慢性病|癌|肿瘤|住院|手术|残疾|瘫痪|脑出血", para))
                    for para in re.split(r"[\n。；;]+", raw_blob)
                )
            if (
                member_has_illness_in_raw
                and not target.get("diagnosis")
                and isinstance(lm.get("diagnosis"), str)
                and lm["diagnosis"].strip()
                and lm["diagnosis"].strip() != "健康"
            ):
                target["diagnosis"] = lm["diagnosis"].strip()[:40]
            lm_labor = str(lm.get("labor_capacity") or "").strip()
            if lm_labor:
                if target.get("labor_capacity") is None:
                    target["labor_capacity"] = lm_labor
                elif (
                    ("无劳动" in lm_labor or "丧失劳动" in lm_labor)
                    and re.search(r"瘫痪|卧床|丧失劳动", raw_blob)
                ):
                    # 末段近况明确丧失劳动能力时允许模型覆盖旧档弱劳动力，防止误推开发式帮扶
                    target["labor_capacity"] = "丧失劳动力,无劳动力"
                    target["employment_status"] = "NO_LABOR"
            if target.get("is_student") is None and isinstance(lm.get("is_student"), bool):
                target["is_student"] = lm["is_student"]
            if isinstance(lm.get("education_stages"), list) and target.get("is_student") is not False:
                cur_stages = target.setdefault("education_stages", [])
                for st in lm["education_stages"]:
                    if isinstance(st, str) and st and st not in cur_stages:
                        cur_stages.append(st)
            if target.get("boarding") is None and isinstance(lm.get("boarding"), bool):
                target["boarding"] = lm["boarding"]
            if member_has_illness_in_raw:
                for htag in lm.get("health_tags") or []:
                    if (
                        isinstance(htag, str)
                        and htag
                        and htag != "健康"
                        and htag not in target.setdefault("health_tags", [])
                    ):
                        target["health_tags"].append(htag)
                        if any(k in htag for k in ("大病", "重病", "慢性病")) and not eligibility_facts.get("has_medical_need"):
                            eligibility_facts["has_medical_need"] = True
                            extracted_facts["has_medical_need"] = True
            for bkey in (
                "disability_certified",
                "medicare_enrolled",
                "resident_medicare",
                "employee_medicare",
                "pension_insurance_enrolled",
                "confirmed_out_of_province_work",
                "first_skill_assessment",
                "skill_assessment_certificate",
                "vocational_student",
            ):
                if target.get(bkey) is None and isinstance(lm.get(bkey), bool):
                    target[bkey] = lm[bkey]
            # 兼容模型以字符串形式返回医保险种（如 medicare_type="居民医保" / "职工医保"）
            lm_med_type = str(lm.get("medicare_type") or lm.get("medicare") or "").strip()
            if lm_med_type:
                if "职工" in lm_med_type and target.get("employee_medicare") is None:
                    target["employee_medicare"] = True
                    target.setdefault("medicare_enrolled", True)
                elif "居民" in lm_med_type and target.get("resident_medicare") is None:
                    target["resident_medicare"] = True
                    target.setdefault("medicare_enrolled", True)
                elif any(k in lm_med_type for k in ("未参保", "无医保")) and target.get("medicare_enrolled") is None:
                    target["medicare_enrolled"] = False
            if target.get("resident_medicare") is True or target.get("employee_medicare") is True:
                target.setdefault("medicare_enrolled", True)
            # 居民医保与职工医保通常互斥：若模型明确仅指出其一且另一项被误标，按模型明确结论纠偏
            if lm.get("resident_medicare") is True and lm.get("employee_medicare") is not True:
                target["resident_medicare"] = True
                target["employee_medicare"] = False
            elif lm.get("employee_medicare") is True and lm.get("resident_medicare") is not True:
                target["employee_medicare"] = True
                target["resident_medicare"] = False
            if target.get("disability_level") is None and isinstance(lm.get("disability_level"), (int, str)) and str(lm["disability_level"]).strip():
                target["disability_level"] = lm["disability_level"]
            if target.get("disability_type") is None and isinstance(lm.get("disability_type"), str) and lm["disability_type"].strip():
                target["disability_type"] = lm["disability_type"].strip()[:24]
            if target.get("out_of_province_work_months") is None and isinstance(lm.get("out_of_province_work_months"), (int, float)):
                target["out_of_province_work_months"] = int(lm["out_of_province_work_months"])
            if target.get("work_months") is None and isinstance(lm.get("work_months"), (int, float)):
                target["work_months"] = int(lm["work_months"])
            if target.get("work_location") is None and isinstance(lm.get("work_location"), str) and lm["work_location"].strip():
                target["work_location"] = lm["work_location"].strip()
            # 跨表成员在读学段/健康/残疾同步回户级汇总，确保后续检索与规则核验直接消费大模型拼接结果
            if target.get("is_student") is True or target.get("education_stages"):
                eligibility_facts["has_student"] = True
                extracted_facts["has_student"] = True
                for est in target.get("education_stages") or []:
                    if est and est not in eligibility_facts.setdefault("education_stages", []):
                        eligibility_facts["education_stages"].append(est)
                    if est and est not in extracted_facts.setdefault("education_stages", []):
                        extracted_facts["education_stages"].append(est)
            if target.get("disability_certified") is True or target.get("disability_level"):
                if "残疾" not in target.setdefault("health_tags", []):
                    target["health_tags"].append("残疾")
                if "残疾" not in eligibility_facts.setdefault("health_tags", []):
                    eligibility_facts["health_tags"].append("残疾")
                if "残疾人" not in eligibility_facts.setdefault("identities", []):
                    eligibility_facts["identities"].append("残疾人")
                    if "残疾人" not in extracted_facts.setdefault("identities", []):
                        extracted_facts["identities"].append("残疾人")
            if (
                (target.get("first_skill_assessment") is True or target.get("skill_assessment_certificate") is True)
                and target.get("skill_subsidy_audience") is None
                and (eligibility_facts.get("identities") or eligibility_facts.get("poverty_causes"))
            ):
                target["skill_subsidy_audience"] = True
                if target.get("is_student") is False and target.get("vocational_student") is None:
                    target["vocational_student"] = False
            if not ambiguous_text_guard:
                for ikey in ("receives_dibao", "receives_tek"):
                    if target.get(ikey) is None and isinstance(lm.get(ikey), bool):
                        target[ikey] = lm[ikey]
            if isinstance(lm.get("evidence"), str) and lm["evidence"].strip():
                evidence_map[f"member:{target['role_name']}"] = {"text": lm["evidence"].strip(), "source": "LLM"}

    return eligibility_facts, extracted_facts, clues, extra_questions
