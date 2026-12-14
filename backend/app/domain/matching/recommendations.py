"""Separate qualification from policy discovery.

中文说明：把“资格核验”与“政策线索发现”分开处理，并提供家庭困难程度研判、政策结果分类等辅助函数。
"""

import re
import unicodedata
from typing import Any

from app.domain.matching.heuristics import (
    HIGH_INCOME_PER_CAPITA_YUAN,
    LOW_INCOME_PER_CAPITA_YUAN,
    RIGID_EXPENSE_DIFFICULTY_YUAN,
)


IDENTITY_TERMS = {
    "低保对象": r"低保对象|低保户|最低生活保障对象",
    "脱贫户/脱贫人口": r"脱贫户|脱贫人口",
    "监测对象(防止返贫致贫对象)": r"防止返贫.{0,5}(?:对象|监测)|监测对象|监测户",
    "特困人员": r"特困人员|特困供养人员",
}

DEFAULT_AID_IDENTITIES = (
    "监测对象(防止返贫致贫对象)",
    "脱贫户/脱贫人口",
    "农村低收入群体",
)

_EXPLICIT_NON_AID_RE = re.compile(
    r"不纳入监测|暂不(?:建议)?纳入监测|无需纳入[“\"']?(?:防贫|监测)|不符合纳入|"
    r"(?:不是|并非|不属于)(?:脱贫户|脱贫人口|监测对象|监测户|帮扶对象)"
)


def is_explicitly_excluded_from_aid(raw_text: str = "") -> bool:
    """Return True when archive/input explicitly concludes the household is excluded from aid/monitoring.

    中文说明：判断原始档案文本是否明确写明该家庭“不纳入监测/不属于帮扶对象”等排除结论；无文本时返回 False。
    """
    return bool(raw_text and _EXPLICIT_NON_AID_RE.search(raw_text))

_NON_DIFFICULTY_TEXT_RE = re.compile(r"无突出困难|无特殊困难|收入稳定|具备较强的自主应对能力")
_DIFFICULTY_TEXT_RE = re.compile(
    r"生活困难|突发困难|突发严重困难|因病|因残|因学|因灾|因自然灾害|因意外事故|因安全住房|"
    r"因产业失败项目|因产业项目失败|因务工就业不稳|缺劳动力|缺资金|无依靠|无人照料|"
    r"饮水困难|水质不达标|危房|漏雨|丧失劳动|无劳动|弱劳动|半劳动|失业|下岗|透析|瘫痪|大病|重病"
)


def _to_float(val: Any) -> float | None:
    """把任意输入尽量转换为 float。

    空值或无法解析的文本返回 None，便于调用方区分“没有数据”和“数值为 0”。
    """
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def assess_household_difficulty(
    facts: dict[str, Any], raw_text: str = ""
) -> tuple[bool, bool]:
    """
    综合研判家庭是否存在困难信号，以及是否为明确的非困难普通家庭。
    返回 (has_difficulty, is_confirmed_normal):
    - has_difficulty: 存在任何帮扶身份、致贫原因、健康/住房/医疗/产业需求、成年人丧失或弱/半劳动能力、
      低收入、高刚性支出、高龄老人或文本困难特征（注意：普通家庭子女正常在校就读、未成年人“无劳动力”不视为困难）；
    - is_confirmed_normal: 仅当无任何困难信号，且文本明确声明无突出困难或结构化收入/劳动力画像显示稳定非困难时为 True。
    """
    if (
        (facts.get("identities") or [])
        or (facts.get("poverty_causes") or [])
        or (facts.get("health_tags") or [])
        or facts.get("has_medical_need")
        or facts.get("has_housing_need")
    ):
        return True, False

    members = facts.get("members") or []
    for m in members:
        if m.get("health_tags") or []:
            return True, False
        m_age = m.get("age")
        m_is_minor_or_student = bool(m.get("is_student") is True or (m_age is not None and m_age < 16))
        m_labor = str(m.get("labor_capacity") or "")
        if not m_is_minor_or_student and any(
            k in m_labor for k in ("丧失", "无劳动", "弱劳动", "半劳动")
        ):
            return True, False
        if (m_age or 0) >= 75:
            return True, False

    fam_labor = str(facts.get("labor_capacity") or "")
    if any(k in fam_labor for k in ("丧失", "无劳动", "弱劳动", "半劳动")):
        return True, False

    rigid = _to_float(facts.get("rigid_expenses"))
    # 刚性支出达到阈值即视为困难信号（教育/医疗等刚性负担重，即便收入尚可也可能致困）
    if rigid is not None and rigid >= RIGID_EXPENSE_DIFFICULTY_YUAN:
        return True, False

    per_capita = _to_float(facts.get("annual_per_capita_income"))
    hh_income = _to_float(facts.get("annual_household_income"))
    hh_size = _to_float(facts.get("household_size")) or (len(members) if members else None)
    # 缺少人均收入时用家庭总收入除以人口数推算，避免因字段缺失而漏判低收入家庭
    if per_capita is None and hh_income is not None and hh_size and hh_size > 0:
        per_capita = hh_income / hh_size
    if per_capita is not None and per_capita <= LOW_INCOME_PER_CAPITA_YUAN:
        return True, False

    clean_text = (raw_text or "").strip()
    # 文本出现困难特征且没有“无突出困难/收入稳定”等反向表述时，判为存在困难
    if clean_text and _DIFFICULTY_TEXT_RE.search(clean_text) and not _NON_DIFFICULTY_TEXT_RE.search(clean_text):
        return True, False

    if clean_text and _NON_DIFFICULTY_TEXT_RE.search(clean_text):
        return False, True
    # 人均收入较高且无刚性支出时，才可确认为非困难普通家庭
    if per_capita is not None and per_capita >= HIGH_INCOME_PER_CAPITA_YUAN and (rigid or 0.0) == 0.0:
        return False, True

    return False, False


def explicit_policy_reference(title: str, query: str) -> bool:
    """判断用户查询中是否明确点名了某条政策标题。

    比较前会做 NFKC 归一化并去掉标点空白；标题过短（少于 4 字）时不认为是明确引用，避免误命中。
    """
    def normalize(value):
        """归一化文本：统一全半角并移除标点、空白，便于做包含匹配。"""
        return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", value))

    name = normalize(title)
    return len(name) >= 4 and name in normalize(query)


def has_substantive_evidence(verdict: dict) -> bool:
    """判断核验结果中是否存在实质性匹配理由。

    仅“属地符合”“适用范围覆盖一般农户”等泛化理由不算实质证据，用于避免把泛匹配当成政策线索。
    """
    return any(
        not any(prefix in reason for prefix in (
            "属地符合", "适用范围覆盖一般农户", "存在农业种植",
        ))
        for reason in verdict["matched_reasons"]
    )


def source_mentions_identity(conditions: str, identities: list[str]) -> bool:
    """判断政策条件文本是否提及家庭具备的某个身份。

    仅对 IDENTITY_TERMS 中登记的身份做正则匹配，未登记的身份忽略，避免误报。
    """
    return any(identity in IDENTITY_TERMS and re.search(IDENTITY_TERMS[identity], conditions)
               for identity in identities)


def restricted_lead_audience(
    title: str,
    identities: list[str],
    *,
    conditions: str = "",
    target_groups: str = "",
    health_tags: list[str] | None = None,
    has_difficulty: bool | None = None,
    is_confirmed_normal: bool = False,
) -> bool:
    """Keep audience-specific policies out when the corresponding status is absent/unproven.

    中文说明：当家庭不具备某项身份或困难状态时，过滤掉只面向特定受众的政策，返回 True 表示应排除。
    """
    t_compact = re.sub(r"\s+", "", title or "")
    if ("特困人员" in t_compact or "特困供养" in t_compact or ("特困" in t_compact and "低保" not in t_compact)) and "特困人员" not in identities:
        return True
    if ("低保" in t_compact or "最低生活保障" in t_compact) and "低保边缘" not in t_compact and "低保对象" not in identities:
        return True
    if ("残疾" in t_compact or "重度残疾" in t_compact) and "残疾" not in " ".join(health_tags or []) and "残疾人" not in identities:
        return True
    if is_confirmed_normal:
        # 仅当明确判定为非困难普通家庭时，屏蔽标题/条件明确面向脱贫/监测/防贫/困难群体/经济困难学生/就业困难人员的政策
        restricted_title_kw = (
            "脱贫", "防止返贫", "防贫", "监测对象", "雨露计划",
            "困难群体", "缴费困难", "就业困难", "零就业", "孤儿", "困境儿童",
            "经济困难", "助学金", "助学贷款", "寄宿生补助", "非寄宿生补助",
            "困难学生", "营养改善",
        )
        if any(k in title for k in restricted_title_kw):
            return True
        if any(
            k in target_groups
            for k in ("脱贫", "防止返贫", "监测对象", "低保", "特困")
        ) and "一般农户" not in target_groups and "所有农户" not in target_groups:
            return True
        if conditions and any(
            k in conditions
            for k in ("属于低保家庭", "就业困难人员", "零就业家庭", "防贫保险对象")
        ):
            return True
    return False


def classify_policy_result(verdict: dict, *, related: bool, explicit: bool,
                           has_source: bool, preliminary: dict | None = None,
                           identity_in_source: bool = False,
                           ambiguous_lead: bool = False) -> str | None:
    """把政策核验结果归类为 items（正式匹配）、policy_leads（政策线索）或 None（不展示）。

    无政策来源或明确条件不符时不展示；已匹配已知条件归入正式匹配；
    其余仅在用户明确点名或存在实质证据（或身份线索）时作为线索输出，避免泛泛推荐。
    """
    if not has_source or verdict["eligibility_status"] == "NOT_MATCHED":
        # 没有政策原文可溯源，或条件已明确不符，都不对外展示
        return None
    if verdict["eligibility_status"] == "MATCHED_CONDITIONS":
        return "items"
    if explicit or (
        preliminary
        and preliminary["verdict"] != "FALSE"
        and (
            ambiguous_lead
            or (related and (has_substantive_evidence(preliminary) or identity_in_source))
        )
    ):
        return "policy_leads"
    return None
