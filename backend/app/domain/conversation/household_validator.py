"""Validation rules for household recommendation inputs (single & batch)."""

from typing import Any

RESULT_CODE_OK = 0
RESULT_CODE_INVALID_HOUSEHOLD = 4001
RESULT_CODE_INVALID_BATCH = 4002
RESULT_CODE_CATALOG_EMPTY = 4003

HOUSEHOLD_GUIDANCE = (
    "请输入有效的家庭用户信息（建议至少包含：所在地区、帮扶身份如脱贫户/低保户/监测对象、"
    "家庭成员情况或具体帮扶需求）。例如：\n"
    "「上犹县脱贫户，户主老人72岁，家里有1名在校高职学生，想了解教育和医疗帮扶政策。」\n"
    "如果您想自由查询全库政策、咨询申请流程或连续提问，请切换至左侧「智能对话」。"
)


def _has_substantive_household_signal(
    extracted_facts: dict[str, Any],
    eligibility_facts: dict[str, Any],
) -> bool:
    """Return True only when at least one concrete household fact or aid need is present."""
    for source in (extracted_facts or {}, eligibility_facts or {}):
        if source.get("identities"):
            return True
        if source.get("members"):
            return True
        if source.get("poverty_causes"):
            return True
        if source.get("health_tags"):
            return True
        if source.get("labor_capacity"):
            return True
        if source.get("need_categories"):
            return True
        if isinstance(source.get("survey_profile"), dict) and source["survey_profile"].get("has_survey"):
            return True
        for bool_key in (
            "has_medical_need",
            "has_housing_need",
            "has_industry_need",
            "has_student",
        ):
            if source.get(bool_key) is True:
                return True
        for tri_key in ("pension_insurance_enrolled", "confirmed_out_of_province_work"):
            if source.get(tri_key) is not None:
                return True
        for scalar_key in (
            "household_size",
            "annual_household_income",
            "annual_per_capita_income",
            "rigid_expenses",
        ):
            if source.get(scalar_key) is not None:
                return True
    return False


def validate_recommendation_input(
    *,
    raw_text: str,
    extracted_facts: dict[str, Any],
    eligibility_facts: dict[str, Any],
    intent: str,
    has_existing_families: bool,
    has_explicit_policy: bool = False,
    focus_measure_id: str | None = None,
) -> dict[str, Any]:
    """Validate natural-language input before running household policy matching."""
    clean = (raw_text or "").strip()
    if not clean:
        return {
            "valid": False,
            "code": RESULT_CODE_INVALID_HOUSEHOLD,
            "error_code": "INVALID_HOUSEHOLD_INPUT",
            "message": "输入内容为空，请提供有效的家庭用户信息。",
            "guidance": HOUSEHOLD_GUIDANCE,
        }

    if focus_measure_id or has_explicit_policy:
        return {"valid": True, "code": RESULT_CODE_OK, "error_code": "OK", "message": ""}

    if has_existing_families and intent in ("UPDATE_FACTS", "HYPOTHETICAL"):
        return {"valid": True, "code": RESULT_CODE_OK, "error_code": "OK", "message": ""}

    if _has_substantive_household_signal(extracted_facts, eligibility_facts):
        return {"valid": True, "code": RESULT_CODE_OK, "error_code": "OK", "message": ""}

    return {
        "valid": False,
        "code": RESULT_CODE_INVALID_HOUSEHOLD,
        "error_code": "INVALID_HOUSEHOLD_INPUT",
        "message": (
            f"未识别到有效的家庭用户信息（状态代号：{RESULT_CODE_INVALID_HOUSEHOLD}），"
            "无法生成智能帮扶计划推荐表，已返回空推荐表。"
        ),
        "guidance": HOUSEHOLD_GUIDANCE,
    }


def validate_batch_household(
    *,
    family_id: str,
    extracted_facts: dict[str, Any],
    eligibility_facts: dict[str, Any],
) -> dict[str, Any]:
    """Validate one household record inside a batch recommendation request."""
    if not (family_id or "").strip():
        return {
            "valid": False,
            "code": RESULT_CODE_INVALID_HOUSEHOLD,
            "error_code": "INVALID_HOUSEHOLD_INPUT",
            "message": "缺少有效的 family_id，返回空推荐表。",
        }

    if _has_substantive_household_signal(extracted_facts, eligibility_facts):
        return {
            "valid": True,
            "code": RESULT_CODE_OK,
            "error_code": "OK",
            "message": "家庭信息校验通过",
        }

    return {
        "valid": False,
        "code": RESULT_CODE_INVALID_HOUSEHOLD,
        "error_code": "INVALID_HOUSEHOLD_INPUT",
        "message": "该户缺少有效的家庭人员、帮扶身份、收支规模或帮扶需求等核心信息，返回空推荐表。",
    }

