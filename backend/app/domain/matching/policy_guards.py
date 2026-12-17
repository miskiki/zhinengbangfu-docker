"""政策匹配统一业务守卫：去重合并分散的意图门槛、交通/技能/低保互斥与受益人收口逻辑。

中文说明：
本模块把原先散落在 recommender_service.py 中的多段重叠业务过滤收口为单一职责纯函数，
既消除重复判断带来的维护臃肿，也确保三条系统硬性规则（规则 1/2/3）清晰可控：
1. resolve_household_aid_context：统一计算家庭困难画像、默认监测身份与规则 2/3 劳动力状态；
2. evaluate_policy_business_guards：单次遍历执行普通家庭拦截、技能/交通/收入/低保互斥、意图闸门；
3. filter_development_beneficiaries：开发式四类政策剔除无劳动力与未成年在校生受益人。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

from app.domain.matching.aid_rules import (
    household_has_labor,
    household_is_unemployed,
    is_partial_labor_safeguard_household,
    is_whole_household_no_labor,
)
from app.domain.matching.heuristics import HIGH_INCOME_MEDICAL_EXCLUSION_YUAN, VECTOR_HIT_MIN_SCORE
from app.domain.matching.policy_taxonomy import classify_policy_intent_gate, compute_benefit_family_key
from app.domain.matching.recommendations import (
    DEFAULT_AID_IDENTITIES,
    assess_household_difficulty,
    is_explicitly_excluded_from_aid,
)

# 预编译常用正则，避免在逐条政策评估循环内反复编译
_SKILL_TEXT_RE = re.compile(r"技能|鉴定|证书|培训|职业资格")
_IN_PROV_TEXT_RE = re.compile(r"省内县外|邻县(?:务工|打工)|本省外县")
_OUT_PROV_TEXT_RE = re.compile(r"(?:在|赴|去)?省外(?:务工|打工)|外出务工|务工交通补贴")
_OUT_PROV_NEG_RE = re.compile(r"(?:未|没|无|尚未).{0,6}(?:省外|外出)(?:务工|打工)")
_DIBAO_ONLY_COND_RE = re.compile(r"低保老人|城乡低保对象|农村低保对象|享受低保")
_BROAD_AID_COND_RE = re.compile(r"脱贫|监测|防止返贫|特困|孤儿|重度残疾|一般农户")
_LOAN_TEXT_RE = re.compile(r"贷款|信贷|启动资金|创业资金|借钱")
_ENT_TEXT_RE = re.compile(r"创业|开店|办厂|自主经营")
_SKILL_TRAIN_TEXT_RE = re.compile(r"学技能|技能培训|职业培训|培训补贴|学一门技术")
_PUBLIC_JOB_TEXT_RE = re.compile(r"公益性岗位|公益岗|护林员|保洁员")
_GRAD_TEXT_RE = re.compile(r"高校毕业生|毕业学年|求职补贴")
_EXCL_MONITOR_TEXT_RE = re.compile(r"不纳入监测|暂无返贫致贫风险|无需纳入.{0,4}防贫")

_NORMAL_SUPPRESSED_CATEGORIES = frozenset({
    "义务教育保障",
    "其他教育帮扶",
    "就业帮扶",
    "金融帮扶",
    "综合保障",
    "健康帮扶",
    "住房安全保障",
})


@dataclass(frozen=True)
class HouseholdAidContext:
    """家庭帮扶上下文：一次性计算并复用于规则评估、业务守卫、对症判断与归因。"""

    has_difficulty: bool
    is_confirmed_normal: bool
    is_explicitly_excluded: bool
    is_aid_target: bool
    ambiguous_identities: list[str]
    admitted_identities: list[str]
    effective_identities: list[str]
    eval_facts: dict[str, Any]
    is_whole_no_labor: bool
    can_develop: bool
    per_capita_income: Optional[float]
    rigid_expenses: Optional[float]
    explicit_identities: list[str] = field(default_factory=list)
    default_monitor_injected: bool = False


@dataclass
class PolicyGuardOutcome:
    """单条候选政策经业务守卫后的裁决结果。"""

    bucket: Optional[str]
    eval_res: dict[str, Any]
    needs_clause_review: bool = False
    semantic_intent_hit: bool = False
    review_reason: str = ""
    default_question: str = ""
    willingness_deferred: bool = False


def _safe_float(val: Any) -> Optional[float]:
    """安全将数值或数字字符串转为浮点；无法转换时返回 None。"""
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def resolve_household_aid_context(
    eligibility_facts: dict[str, Any],
    raw_segment: str,
    raw_ambiguous: Optional[list[str]] = None,
) -> HouseholdAidContext:
    """统一计算家庭困难程度、默认监测对象身份及规则 2/3 劳动力状态，避免在评估与归因中重复计算。"""
    has_difficulty, is_confirmed_normal = assess_household_difficulty(eligibility_facts, raw_segment)
    explicitly_excluded = is_explicitly_excluded_from_aid(raw_segment)
    is_aid_target = not is_confirmed_normal and not explicitly_excluded

    amb_src = list(raw_ambiguous or [])
    ambiguous_identities = (
        [i for i in amb_src if i not in DEFAULT_AID_IDENTITIES]
        if is_aid_target
        else amb_src
    )
    # 系统中待匹配困难家庭内部默认按「监测对象(防止返贫致贫对象)」口径参与资格匹配，不再重复要求核实监测对象身份；
    # 同时记录 explicit_identities 与 _default_monitor_injected，仅在输入原文明确提及或推断出时才在回答中展示该身份。
    explicit_identities = list(dict.fromkeys(eligibility_facts.get("identities") or []))
    default_monitor_injected = bool(
        is_aid_target and "监测对象(防止返贫致贫对象)" not in explicit_identities
    )
    admitted_identities = list(dict.fromkeys([
        *explicit_identities,
        *(("监测对象(防止返贫致贫对象)",) if is_aid_target else ()),
    ]))
    eval_facts = {
        **eligibility_facts,
        "identities": admitted_identities,
        "_explicit_identities": explicit_identities,
        **({"_default_monitor_injected": True} if default_monitor_injected else {}),
        **({"_is_confirmed_normal": True} if is_confirmed_normal else {}),
        **({"_is_aid_target_household": True} if is_aid_target else {}),
        **({"_is_excluded_from_monitoring": True} if explicitly_excluded else {}),
        **({"_ambiguous_identities": ambiguous_identities} if ambiguous_identities else {}),
    }
    effective_identities = list(dict.fromkeys([
        *admitted_identities,
        *(DEFAULT_AID_IDENTITIES if is_aid_target else ()),
    ]))
    # 规则 2/3 的劳动力判定只依赖家庭成员事实，单户仅算一次
    whole_no_labor = is_whole_household_no_labor(eligibility_facts)
    can_develop = household_has_labor(eligibility_facts) and (
        household_is_unemployed(eligibility_facts) or is_partial_labor_safeguard_household(eligibility_facts)
    )
    return HouseholdAidContext(
        has_difficulty=has_difficulty,
        is_confirmed_normal=is_confirmed_normal,
        is_explicitly_excluded=explicitly_excluded,
        is_aid_target=is_aid_target,
        ambiguous_identities=ambiguous_identities,
        admitted_identities=admitted_identities,
        effective_identities=effective_identities,
        eval_facts=eval_facts,
        is_whole_no_labor=whole_no_labor,
        can_develop=can_develop,
        per_capita_income=_safe_float(eligibility_facts.get("annual_per_capita_income")),
        rigid_expenses=_safe_float(eligibility_facts.get("rigid_expenses")),
        explicit_identities=explicit_identities,
        default_monitor_injected=default_monitor_injected,
    )


def evaluate_policy_business_guards(
    *,
    bucket: Optional[str],
    pm: Any,
    pmv: Any,
    rule: dict[str, Any],
    version: dict[str, Any],
    eval_res: dict[str, Any],
    preliminary: dict[str, Any],
    ctx: HouseholdAidContext,
    eligibility_facts: dict[str, Any],
    search_facts: dict[str, Any],
    raw_segment: str,
    explicit: bool,
    is_survey_supplemented: bool,
    only_generic_reasons: bool,
    fam_has_farming: bool,
    survey_active: bool,
    survey_directives: dict[str, Any],
    intent_signals_set: set[str],
    resolved_need_cats: set[str],
) -> PolicyGuardOutcome:
    """单次执行去重后的业务守卫与意图闸门，返回最终归桶、修正后的受益人及复核标记。"""
    outcome = PolicyGuardOutcome(bucket=bucket, eval_res=eval_res)
    if explicit or is_survey_supplemented:
        return outcome

    title_norm = pm.canonical_name or ""
    cond_compact = (pmv.conditions_text or "").strip()
    raw_txt = raw_segment or ""

    # A. 规则因缺条件未直接入桶，但主模型识别出明确帮扶意图时送入条款复核
    if not bucket:
        if (
            not ctx.is_confirmed_normal
            and bool(version.get("source_ref_ids"))
            and eval_res.get("verdict") != "FALSE"
            and preliminary.get("verdict") != "FALSE"
        ):
            if (
                ("技能鉴定" in title_norm and "SKILL_ASSESSMENT" in intent_signals_set)
                or (("公益性岗位" in title_norm or "公益岗" in title_norm) and "PUBLIC_JOB" in intent_signals_set)
                or (("小额信贷" in title_norm or "贴息" in title_norm) and "FINANCE_LOAN" in intent_signals_set)
                or ("创业补贴" in title_norm and "ENTREPRENEURSHIP" in intent_signals_set)
            ):
                outcome.bucket = "review"
                outcome.needs_clause_review = True
                outcome.semantic_intent_hit = True
                outcome.review_reason = "SEMANTIC_INTENT_UNCONFIRMED_CLAUSE"
                outcome.default_question = (
                    (preliminary.get("missing_fields") or eval_res.get("missing_fields")
                     or [f"请核实是否满足「{title_norm}」的具体申报条件"])[0]
                )
        return outcome

    if bucket not in ("items", "policy_leads"):
        return outcome

    # 1. 明确非困难普通家庭拦截（非点名且非问卷增补）
    if ctx.is_confirmed_normal and not rule.get("screening_measure"):
        if (
            only_generic_reasons
            or "倾斜" in (pm.policy_attribute or "")
            or pm.category_1 in _NORMAL_SUPPRESSED_CATEGORIES
        ):
            outcome.bucket = None
            return outcome

    # 2. 社会救助梯次互斥 + 收入与非低保门槛守卫（合并为单一检查，消除重叠判断）
    fam_ids_cur = set(eligibility_facts.get("identities") or [])
    if (fam_ids_cur & {"低保对象", "特困人员"}) and any(
        k in title_norm for k in ("低保边缘", "刚性支出型困难")
    ):
        outcome.bucket = None
        return outcome
    if "低保边缘" in title_norm and ctx.per_capita_income is not None and ctx.per_capita_income >= 22000.0:
        outcome.bucket = None
        return outcome
    if (
        "刚性支出型困难" in title_norm
        and ctx.per_capita_income is not None
        and ctx.per_capita_income >= 20000.0
        and ctx.rigid_expenses is not None
        and ctx.rigid_expenses < 5000.0
    ):
        outcome.bucket = None
        return outcome
    if (
        eligibility_facts.get("household_dibao_absent") is True
        and "低保对象" not in fam_ids_cur
        and _DIBAO_ONLY_COND_RE.search(cond_compact)
        and not _BROAD_AID_COND_RE.search(cond_compact)
    ):
        outcome.bucket = None
        return outcome
    if bucket == "policy_leads" and "养老保险" in title_norm and "代缴" in title_norm:
        fam_ids_check = set(ctx.effective_identities)
        fam_stags_check = set(eligibility_facts.get("special_tags") or [])
        if (
            not (fam_ids_check & {"低保对象", "特困人员", "脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)", "残疾人"})
            and "重度残疾" not in fam_stags_check
        ):
            outcome.bucket = None
            return outcome

    # 3. 技能鉴定类专项线索守卫（防被普通「培训」泛词误触发）
    vec_hit = (
        "VECTOR" in (version.get("retrieval_sources") or [])
        and (version.get("online_vec_score") or 0.0) >= VECTOR_HIT_MIN_SCORE
    )
    is_skill_assess_policy = (
        "技能鉴定" in title_norm
        or (pm.category_1 == "就业帮扶" and "生活费补贴" in title_norm)
    )
    if is_skill_assess_policy and not _SKILL_TEXT_RE.search(raw_txt):
        if "SKILL_ASSESSMENT" in intent_signals_set or "SKILL_TRAINING" in intent_signals_set:
            outcome.needs_clause_review = True
            outcome.semantic_intent_hit = True
            outcome.review_reason = "SKILL_ASSESSMENT_SEMANTIC_CLUE"
            outcome.default_question = "请核实该家庭成员是否已通过初次职业技能鉴定并取得职业资格/技能等级证书？"
        elif vec_hit and "就业帮扶" in resolved_need_cats:
            outcome.bucket = "review"
            outcome.needs_clause_review = True
            outcome.review_reason = "VECTOR_SKILL_CLUE"
            outcome.default_question = "请核实该家庭成员是否参加职业技能培训或初次技能鉴定？"
        else:
            outcome.bucket = None
            return outcome

    # 4. 统一务工交通补贴守卫（省内县外 vs 省外跨省一次性判定，消除原先三处重叠校验）
    members = eligibility_facts.get("members") or []
    is_in_prov_transport = (
        any(k in title_norm for k in ("一次性交通补贴（省内）", "区外省内", "县外省内", "省内县外"))
        or ("交通补贴" in title_norm and "省内" in title_norm and "省外" not in title_norm)
    )
    if is_in_prov_transport:
        in_prov_refs = {
            m.get("member_ref_id") or m.get("role_name")
            for m in members
            if m.get("work_location") == "省内县外"
        }
        out_prov_refs = {
            m.get("member_ref_id") or m.get("role_name")
            for m in members
            if (
                m.get("confirmed_out_of_province_work") is True
                or (m.get("out_of_province_work_months") or 0) >= 3
                or m.get("work_location") == "省外"
            )
        }
        bens = outcome.eval_res.get("beneficiaries") or []
        if in_prov_refs and bens:
            filtered_bens = [b for b in bens if (b.get("member_ref_id") or b.get("role_name")) in in_prov_refs]
            if filtered_bens:
                outcome.eval_res = {**outcome.eval_res, "beneficiaries": filtered_bens}
                bens = filtered_bens
        has_in_prov = bool(in_prov_refs) and (
            not bens or any((b.get("member_ref_id") or b.get("role_name")) in in_prov_refs for b in bens)
        )
        if not has_in_prov:
            if not in_prov_refs and "IN_PROV_TRANSPORT" in intent_signals_set and (
                bool(_IN_PROV_TEXT_RE.search(raw_txt)) or not out_prov_refs
            ):
                outcome.bucket = "review"
                outcome.needs_clause_review = True
                outcome.semantic_intent_hit = True
                outcome.review_reason = "IN_PROV_TRANSPORT_SEMANTIC_CLUE"
                outcome.default_question = "请核实外出务工成员是否在江西省内跨县（市、区）稳定务工满3个月？"
            else:
                outcome.bucket = None
                return outcome
    elif (
        ("交通补贴" in title_norm or "外出务工补贴" in title_norm)
        and ("省外" in f"{title_norm} {cond_compact}" or "跨省" in f"{title_norm} {cond_compact}")
    ):
        valid_out_refs = {
            m.get("member_ref_id") or m.get("role_name")
            for m in members
            if m.get("confirmed_out_of_province_work") is True
            and not m.get("uncontinuous_migrant_work")
            and (m.get("out_of_province_work_months") is None or m.get("out_of_province_work_months") >= 3)
        }
        if outcome.bucket == "items":
            if not valid_out_refs:
                outcome.bucket = None
                return outcome
            if outcome.eval_res.get("beneficiaries"):
                filtered_out = [
                    b for b in outcome.eval_res["beneficiaries"]
                    if (b.get("member_ref_id") or b.get("role_name")) in valid_out_refs
                ]
                if not filtered_out:
                    outcome.bucket = None
                    return outcome
                outcome.eval_res = {**outcome.eval_res, "beneficiaries": filtered_out}

    # 5. 意图与业务场景闸门（严格保留规则 2 对开发式四类的通道放行）
    intent_gate = classify_policy_intent_gate(title_norm, pm.category_1, cond_compact)
    if intent_gate:
        fam_causes_set = set(eligibility_facts.get("poverty_causes") or [])
        fam_ids_set = set(ctx.effective_identities)
        fam_stags_set = set(eligibility_facts.get("special_tags") or [])
        any_out_prov = (
            eligibility_facts.get("confirmed_out_of_province_work") is True
            or any(m.get("confirmed_out_of_province_work") is True for m in members)
        )
        if intent_gate == "AGRI_EQUIPMENT":
            if not fam_has_farming and "AGRI_EQUIPMENT" not in intent_signals_set:
                outcome.bucket = None
                return outcome
            if not fam_has_farming:
                outcome.needs_clause_review = True
                outcome.semantic_intent_hit = True
                outcome.review_reason = "AGRI_EQUIPMENT_SEMANTIC_CLUE"
                outcome.default_question = "请核实本户是否有农业种养经营及购置农机具的实际需求？"
        elif intent_gate == "FINANCE_LOAN":
            has_loan_text = bool(_LOAN_TEXT_RE.search(raw_txt)) and not bool(
                re.search(r"不需要(?:启动资金|贷款|借贷)|无贷款需求|不申请贷款|不贷款", raw_txt)
            )
            has_loan_survey = bool(
                survey_directives.get("prefer_micro_loan") or survey_directives.get("prefer_entrepreneurship")
            )
            has_farming_capital_need = fam_has_farming and ("缺资金" in fam_causes_set or has_loan_text)
            # 若农户明确表示不需要启动资金且无贷款意向，不再因泛化耕地/产业背景推送小额信贷
            explicit_no_loan = bool(
                re.search(r"不需要(?:启动资金|贷款|借贷)|无贷款需求|不申请贷款", raw_txt)
            ) and not has_loan_survey
            rule2_loan_open = (
                not explicit_no_loan
                and ctx.can_develop
                and not ctx.is_confirmed_normal
                and ("因产业失败项目" in fam_causes_set or has_farming_capital_need)
            )
            if not (has_loan_survey or has_loan_text or has_farming_capital_need or rule2_loan_open):
                if (
                    not explicit_no_loan
                    and ("FINANCE_LOAN" in intent_signals_set or (vec_hit and "金融帮扶" in resolved_need_cats))
                ):
                    outcome.bucket = "review"
                    outcome.needs_clause_review = True
                    outcome.semantic_intent_hit = "FINANCE_LOAN" in intent_signals_set
                    outcome.review_reason = "FINANCE_LOAN_SEMANTIC_CLUE"
                    outcome.default_question = "请核实本户是否需要申请小额信贷用于发展生产或创业周转？"
                else:
                    if ctx.has_difficulty and fam_has_farming and not survey_active and not explicit_no_loan:
                        outcome.willingness_deferred = True
                    outcome.bucket = None
                    return outcome
        elif intent_gate == "ENTREPRENEURSHIP":
            has_ent = bool(survey_directives.get("prefer_entrepreneurship")) or bool(_ENT_TEXT_RE.search(raw_txt))
            if not has_ent:
                if "ENTREPRENEURSHIP" in intent_signals_set:
                    outcome.bucket = "review"
                    outcome.needs_clause_review = True
                    outcome.semantic_intent_hit = True
                    outcome.review_reason = "ENTREPRENEURSHIP_SEMANTIC_CLUE"
                    outcome.default_question = "请核实家庭成员是否在省内首次创办小微企业或个体工商户并正常经营满1年？"
                else:
                    if ctx.has_difficulty and not survey_active:
                        outcome.willingness_deferred = True
                    outcome.bucket = None
                    return outcome
        elif intent_gate == "SKILL_TRAINING":
            has_skill = bool(survey_directives.get("supplement_skill")) or bool(_SKILL_TRAIN_TEXT_RE.search(raw_txt))
            # 规则 2：有劳动力未就业/就业不稳或非整户无劳动力兜底户，放行免费技能培训类开发式政策
            rule2_skill_open = ctx.can_develop and not ctx.is_confirmed_normal
            if not (has_skill or rule2_skill_open):
                if "SKILL_TRAINING" in intent_signals_set or "SKILL_ASSESSMENT" in intent_signals_set:
                    outcome.bucket = "review"
                    outcome.needs_clause_review = True
                    outcome.semantic_intent_hit = True
                    outcome.review_reason = "SKILL_TRAINING_SEMANTIC_CLUE"
                    outcome.default_question = "请核实该家庭成员是否计划参加或已参加政府补贴性职业技能培训？"
                else:
                    if ctx.has_difficulty and not survey_active:
                        outcome.willingness_deferred = True
                    outcome.bucket = None
                    return outcome
        elif intent_gate == "PUBLIC_JOB":
            has_pub = bool(survey_directives.get("supplement_public_job")) or bool(_PUBLIC_JOB_TEXT_RE.search(raw_txt))
            # 规则 2（含补充说明）：有劳动力未就业或非整户无劳动力兜底户，放行公益性岗位通道
            rule2_pub_open = ctx.can_develop and not ctx.is_confirmed_normal
            if not (has_pub or rule2_pub_open):
                if "PUBLIC_JOB" in intent_signals_set or (vec_hit and "公益岗位帮扶" in resolved_need_cats):
                    outcome.bucket = "review"
                    outcome.needs_clause_review = True
                    outcome.semantic_intent_hit = "PUBLIC_JOB" in intent_signals_set
                    outcome.review_reason = "PUBLIC_JOB_SEMANTIC_CLUE"
                    outcome.default_question = "请核实家庭弱/半劳动力成员是否有就近安置乡村公益性岗位（如护林员、保洁员）的意愿？"
                else:
                    if ctx.has_difficulty and not survey_active:
                        outcome.willingness_deferred = True
                    outcome.bucket = None
                    return outcome
        elif intent_gate == "MIGRANT_TRANSPORT":
            has_mig = any_out_prov or bool(
                _OUT_PROV_TEXT_RE.search(raw_txt) and not _OUT_PROV_NEG_RE.search(raw_txt)
            )
            if not has_mig:
                if "MIGRANT_TRANSPORT" in intent_signals_set:
                    outcome.bucket = "review"
                    outcome.needs_clause_review = True
                    outcome.semantic_intent_hit = True
                    outcome.review_reason = "MIGRANT_TRANSPORT_SEMANTIC_CLUE"
                    outcome.default_question = "请核实外出务工成员是否在省外稳定务工满规定月数？"
                else:
                    outcome.bucket = None
                    return outcome
        elif intent_gate == "JOB_SEEKING":
            has_grad = (
                "高校毕业生" in fam_ids_set
                or "高校毕业生" in fam_stags_set
                or bool(_GRAD_TEXT_RE.search(raw_txt))
            )
            if not has_grad:
                if "JOB_SEEKING" in intent_signals_set:
                    outcome.bucket = "review"
                    outcome.needs_clause_review = True
                    outcome.semantic_intent_hit = True
                    outcome.review_reason = "JOB_SEEKING_SEMANTIC_CLUE"
                    outcome.default_question = "请核实该成员是否为毕业学年内有就业创业意愿的困难高校毕业生？"
                else:
                    outcome.bucket = None
                    return outcome
        elif intent_gate == "HEALTH_SCREENING":
            fam_health_set = set(eligibility_facts.get("health_tags") or []) | {
                tag for m in members for tag in (m.get("health_tags") or [])
            }
            if "结直肠癌" in title_norm:
                has_screening_basis = (
                    "HEALTH_SCREENING" in intent_signals_set
                    or bool(re.search(r"结肠|直肠|肠癌|胃肠|消化道|癌前|结直肠|免费筛查|癌症筛查", raw_txt))
                )
            else:
                has_screening_basis = (
                    "因病" in fam_causes_set
                    or bool(fam_health_set & {"患有大病", "慢性病", "大病", "重病"})
                    or "HEALTH_SCREENING" in intent_signals_set
                )
            if not has_screening_basis:
                outcome.bucket = None
                return outcome
        elif intent_gate == "TILTED_MEDICAL_AID":
            if (
                not (fam_ids_set & {"低保对象", "特困人员", "脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"})
                and (
                    _EXCL_MONITOR_TEXT_RE.search(raw_txt)
                    or (ctx.per_capita_income is not None and ctx.per_capita_income >= HIGH_INCOME_MEDICAL_EXCLUSION_YUAN)
                )
            ):
                outcome.bucket = None
                return outcome

    # 5b. 重特大疾病/因病支出型医疗救助守卫：仅存在轻微慢病且明确“未住院 + 不存在后续医疗费用”且无因病致贫/大病证据时，
    # 不推送大病保险、重大疾病救治、因病支出型困难患者医疗救助、倾斜救助等重病支出型政策
    if pm.category_1 == "健康帮扶" and re.search(
        r"大病保险|重大疾病|因病支出型|倾斜救助|重特大疾病|先诊疗后付费|大病专项救治|免费救治|专项救治",
        title_norm,
    ):
        fam_health_all = set(eligibility_facts.get("health_tags") or []) | {
            tag for m in members for tag in (m.get("health_tags") or [])
        }
        fam_causes_all = set(eligibility_facts.get("poverty_causes") or [])
        has_severe_or_spending = (
            "因病" in fam_causes_all
            or bool(fam_health_all & {"患有大病", "大病", "重病"})
            or bool(re.search(r"已住院|住院治疗|住院费用|大病|癌症|肿瘤|尿毒症|透析|脑出血|脑梗|手术", raw_txt))
            or bool(re.search(r"(?:医疗|医药|看病|就医|因病)[^，。；\n]{0,10}?(?:[1-9]\d*(?:\.\d+)?)\s*(?:万元|元)", raw_txt))
        )
        explicit_no_med_expense = bool(re.search(r"未住院", raw_txt)) and bool(
            re.search(r"不存在后续医疗费用|无后续医疗费用|医疗费用(?:为)?0", raw_txt)
        )
        if explicit_no_med_expense and not has_severe_or_spending:
            outcome.bucket = None
            return outcome

    # 6. 泛理由兜底拦截：就业/金融/公益岗仅凭属地/年龄等泛化理由命中时，须存在对应方向需求或规则 2 触发
    if not ctx.is_confirmed_normal and only_generic_reasons and pm.category_1 in ("就业帮扶", "金融帮扶", "公益岗位帮扶"):
        fam_causes_set = set(eligibility_facts.get("poverty_causes") or [])
        fam_needs_set = set(search_facts.get("need_categories") or []) | resolved_need_cats
        has_matching_intent = (
            (pm.category_1 == "金融帮扶" and (
                "缺资金" in fam_causes_set
                or "金融帮扶" in fam_needs_set
                or "FINANCE_LOAN" in intent_signals_set
                or bool(survey_directives.get("prefer_micro_loan"))
                or "因产业失败项目" in fam_causes_set
            ))
            or (pm.category_1 in ("就业帮扶", "公益岗位帮扶") and (
                ctx.can_develop
                or eligibility_facts.get("confirmed_out_of_province_work") is True
                or "就业帮扶" in fam_needs_set
                or "公益岗位帮扶" in fam_needs_set
                or bool(intent_signals_set & {
                    "SKILL_ASSESSMENT", "SKILL_TRAINING", "PUBLIC_JOB",
                    "MIGRANT_TRANSPORT", "IN_PROV_TRANSPORT", "ENTREPRENEURSHIP", "JOB_SEEKING",
                })
            ))
        )
        if not has_matching_intent:
            outcome.bucket = None
            return outcome

    return outcome


def filter_development_beneficiaries(
    beneficiaries: list[dict[str, Any]],
    members: list[dict[str, Any]],
    canonical_name: str,
) -> list[dict[str, Any]]:
    """开发式四类政策受益人收口：剔除无/丧失劳动力、未满16周岁未成年人、未成年在校生及无务工事实的高龄老人。

    若全部初筛受益人均不具备劳动能力（返回空列表），调用方必须丢弃该政策，严禁回退保留未成年学生或无劳动力成员。
    """
    if not beneficiaries:
        return beneficiaries
    mem_by_key: dict[str, dict[str, Any]] = {}
    for m in members or []:
        if m.get("member_ref_id"):
            mem_by_key[str(m["member_ref_id"])] = m
        if m.get("role_name"):
            mem_by_key[str(m["role_name"])] = m
    is_grad_policy = "高校毕业生" in (canonical_name or "") or "求职补贴" in (canonical_name or "")
    labor_bens: list[dict[str, Any]] = []
    for b in beneficiaries:
        m = mem_by_key.get(str(b.get("member_ref_id") or "")) or mem_by_key.get(str(b.get("role_name") or ""))
        if not m:
            labor_bens.append(b)
            continue
        lab_txt = str(m.get("labor_capacity") or "")
        age_val = m.get("age")
        if "无劳动" in lab_txt or "丧失劳动" in lab_txt:
            continue
        if age_val is not None and age_val < 16:
            continue
        if not is_grad_policy and m.get("is_student") is True and (age_val is None or age_val < 18):
            continue
        if (
            age_val is not None
            and age_val >= 65
            and m.get("employment_status") != "EMPLOYED"
            and "普通劳动" not in lab_txt
        ):
            continue
        labor_bens.append(b)
    return labor_bens


_HOUSEHOLD_ONLY_PENDING_FIELD_RE = re.compile(
    r"^(?:困难/帮扶身份认定|是否具备「|家庭所|房屋危险等级|现有住房套数|正式危房鉴定|"
    r"住房是否因灾|是否已核实属于该措施规定的农村低收入住房保障对象|具体医疗费用支出|"
    r"具体种植/养殖品种|整户|是否属于无房户|唯一住房|耕地|种养|小额信贷|是否需要申请小额信贷|"
    r"请核实本户|本户是否)"
)
_PERSON_SCOPED_CATEGORY_SET = frozenset({
    "就业帮扶", "公益岗位帮扶", "义务教育保障", "其他教育帮扶",
})
_PERSON_SCOPED_TITLE_RE = re.compile(
    r"务工|交通补贴|技能|培训|鉴定|创业|求职|公益|护林|寄宿|助学|免学|雨露|残疾|"
    r"高龄|养老|筛查|新生儿|孕产|大病|慢病|住院|毕业生|中考|高考"
)
_PERSON_SCOPED_FIELD_RE = re.compile(
    r"本人|该成员|学生|寄宿|学段|务工|劳动|残疾|参保|缴费|年龄|孕|新生儿|毕业|鉴定|证书|创业"
)
_GENERIC_REASON_SKIP_RE = re.compile(
    r"属地符合|家庭依据：|符合帮扶政策适用范围|监测对象|防止返贫致贫对象"
)


def _member_to_ben(member: dict[str, Any]) -> dict[str, Optional[str]]:
    """将成员事实字典转换为受益人引用对象。"""
    return {
        "member_ref_id": member.get("member_ref_id"),
        "role_name": member.get("role_name"),
    }


def _infer_candidate_members_for_pending(
    title: str,
    cat: str,
    missing_fields: list[str],
    members: list[dict[str, Any]],
) -> tuple[list[dict[str, Optional[str]]], bool]:
    """为个人级待核验政策精准定位候选成员，返回 (候选成员列表, 是否强角色约束)。

    强角色约束政策（就业/公益岗/技能/务工/教育/残疾/养老代缴）若户内无任何合理候选成员，
    返回空列表并标记 strict=True，调用方应舍弃该待核验条目而不是退回“整户”。
    """
    if not members:
        return [], False
    mf_blob = " ".join(str(x) for x in missing_fields)
    title_cat = f"{title} {cat}"

    # 1. 教育/就学类：仅限在校学生
    if cat in ("义务教育保障", "其他教育帮扶") or re.search(r"寄宿|助学|免学|雨露|学段|中考|高考", title):
        cands = [m for m in members if m.get("is_student") is True or bool(m.get("education_stages"))]
        return [_member_to_ben(m) for m in cands], True

    # 2. 残疾类：仅当政策标题明确面向残疾人时，才强制限定为残疾成员
    if "残疾" in title:
        cands = [
            m for m in members
            if m.get("disability_level") is not None
            or any("残疾" in str(t) for t in (m.get("health_tags") or []))
            or any("残疾" in str(t) for t in (m.get("special_tags") or []))
        ]
        return [_member_to_ben(m) for m in cands], True

    # 3. 省外/跨省务工类：优先有省外务工线索的成员，次选在业/有劳动力成员
    if re.search(r"省外.*务工|跨省.*务工|务工.*交通|交通.*务工", title) or "省外" in mf_blob:
        out_cands = [
            m for m in members
            if m.get("work_location") == "省外" or m.get("confirmed_out_of_province_work") is True
        ]
        if out_cands:
            return [_member_to_ben(m) for m in out_cands], True
        labor_cands = [
            m for m in members
            if not any(k in str(m.get("labor_capacity") or "") for k in ("无劳动", "丧失劳动"))
            and (m.get("age") is None or 16 <= m["age"] < 65)
            and not (m.get("is_student") is True and (m.get("age") is None or m["age"] < 18))
        ]
        return [_member_to_ben(m) for m in labor_cands], True

    # 4. 就业/公益岗/技能培训/创业/求职类：仅限劳动年龄段有劳动力成员
    if cat in ("就业帮扶", "公益岗位帮扶") or re.search(r"技能|培训|鉴定|创业|求职|公益性岗位|护林员", title):
        is_grad = "高校毕业生" in title or "求职补贴" in title
        cands = []
        for m in members:
            lab_txt = str(m.get("labor_capacity") or "")
            age_val = m.get("age")
            if "无劳动" in lab_txt or "丧失劳动" in lab_txt:
                continue
            if age_val is not None and age_val < 16:
                continue
            if not is_grad and m.get("is_student") is True and (age_val is None or age_val < 18):
                continue
            if age_val is not None and age_val >= 65 and m.get("employment_status") != "EMPLOYED" and "普通劳动" not in lab_txt:
                continue
            cands.append(m)
        return [_member_to_ben(m) for m in cands], True

    # 5. 养老保险代缴/缴费阶段：仅限16-59岁非在校生
    if re.search(r"养老.*代缴|缴费阶段|城乡居民.*养老保险", title) or "缴费阶段" in mf_blob:
        cands = [
            m for m in members
            if m.get("is_student") is not True
            and (m.get("age") is None or 16 <= m["age"] <= 59)
        ]
        return [_member_to_ben(m) for m in cands], True

    # 6. 医疗/慢病/大病/筛查类：优先已患病成员
    if cat == "健康帮扶" or re.search(r"大病|慢病|住院|医疗|筛查", title_cat):
        sick_cands = [
            m for m in members
            if bool(m.get("health_tags")) or bool(m.get("diagnosis"))
        ]
        if sick_cands:
            return [_member_to_ben(m) for m in sick_cands], False
    return [], False


def build_pending_verification_summary(
    row: dict[str, Any],
    scope: str,
) -> str:
    """生成高信息量、对象校准后的待核验说明：明确核验对象、单人符合即可享受原则、已具备前提、待核实条件与参考标准。"""
    raw_fields = [str(f or "").strip() for f in (row.get("missing_fields") or []) if str(f or "").strip()]
    cleaned_fields: list[str] = []
    for f in raw_fields:
        s = re.sub(r"^[^：:]{2,16}[（(][^）)]+[）)]\s*[：:]\s*", "", f)
        s = re.sub(r"^满足任一条件[：:]\s*", "是否符合以下任一条件（", s)
        s = re.sub(r"^待核实", "", s).strip()
        if s.startswith("是否符合以下任一条件（") and not s.endswith("）"):
            s += "）"
        if s and s not in cleaned_fields:
            cleaned_fields.append(s)
    if not cleaned_fields:
        return ""

    ben_names = list(dict.fromkeys(
        str(b.get("role_name") or "").strip()
        for b in (row.get("beneficiaries") or [])
        if isinstance(b, dict) and str(b.get("role_name") or "").strip() and str(b.get("role_name") or "").strip() != "整户"
    ))
    if scope == "PERSON" and ben_names:
        if len(ben_names) == 1:
            target_part = f"核验对象：{ben_names[0]}（该成员核验符合即可享受，无需核验整户）"
        else:
            shown = "、".join(ben_names[:4]) + (f"等{len(ben_names)}人" if len(ben_names) > 4 else "")
            target_part = f"核验对象：{shown}（户内任一成员符合即可享受，无需整户逐一核验）"
    else:
        target_part = "核验对象：整户（户级统一条件）"

    # 提炼已满足的客观前提（过滤泛化/默认身份/长双边依据）
    basis_bits: list[str] = []
    for r in (row.get("matched_reasons") or []):
        rs = str(r or "").strip()
        if not rs or _GENERIC_REASON_SKIP_RE.search(rs):
            continue
        rs = re.sub(r"^\[[^\]]+\]\s*", "", rs).strip()
        rs = rs.replace("匹配", "符合")
        if rs and len(rs) <= 28 and rs not in basis_bits:
            basis_bits.append(rs)
        if len(basis_bits) >= 2:
            break

    missing_part = "待核实：" + "；".join(cleaned_fields[:3])

    cond_txt = re.sub(r"\s+", " ", str(row.get("_conditions_text") or "")).strip()
    cond_part = ""
    if cond_txt and len(cond_txt) >= 6:
        cond_snippet = cond_txt[:56].rstrip("，,；;、")
        if len(cond_txt) > 56:
            cond_snippet += "…"
        # 避免与待核实字段完全重复
        if not any(cond_snippet[:12] in cf for cf in cleaned_fields):
            cond_part = f"政策口径：{cond_snippet}"

    amt = str(row.get("amount_display") or "").strip()
    amt_part = ""
    if amt and amt not in ("按政策规定核定", "查看原文标准", "查阅政策原文"):
        amt_part = f"参考标准：{amt}"

    parts = [target_part]
    if basis_bits:
        parts.append("已具备前提：" + "、".join(basis_bits))
    parts.append(missing_part)
    if cond_part:
        parts.append(cond_part)
    if amt_part:
        parts.append(amt_part)
    return "｜".join(parts)


def calibrate_pending_verification_leads(
    *,
    items_dto: list[dict[str, Any]],
    policy_leads: list[dict[str, Any]],
    members: list[dict[str, Any]],
    focus_measure_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """统一校准待核验条目：
    1. 若同政策或同待遇族已在正式推荐表中命中（户内已有至少1人符合并享受），剔除冗余待核验；
    2. 个人级待核验严格绑定具体候选成员，不再泛化为“整户”，无合理候选成员时直接舍弃；
    3. 生成包含核验对象、单人符合即可享受原则、已具备前提、待核实要点与政策口径的高信息量 verification_summary。
    """
    matched_ids: set[str] = set()
    matched_titles: set[str] = set()
    matched_families: set[str] = set()
    for it in items_dto:
        if it.get("eligibility_status") != "MATCHED_CONDITIONS":
            continue
        mid = str(it.get("measure_id") or "").strip()
        title = str(it.get("measure_title") or "").strip()
        cat = str(it.get("category_primary") or "").strip()
        if mid:
            matched_ids.add(mid)
        if title:
            matched_titles.add(title.split("（")[0].strip())
        fam_key = compute_benefit_family_key(
            cat,
            str(it.get("category_secondary") or ""),
            str(it.get("category_tertiary") or ""),
            title,
        )
        if fam_key:
            matched_families.add(fam_key)

    calibrated: list[dict[str, Any]] = []
    for row in policy_leads:
        if row.get("eligibility_status") != "PENDING_FACTS":
            calibrated.append(row)
            continue
        mid = str(row.get("measure_id") or "").strip()
        title = str(row.get("measure_title") or "").strip()
        base_title = title.split("（")[0].strip()
        cat = str(row.get("category_primary") or "").strip()
        fam_key = compute_benefit_family_key(
            cat,
            str(row.get("category_secondary") or ""),
            str(row.get("category_tertiary") or ""),
            title,
        )
        # 户内已有成员满足该政策或同待遇族政策时，不再重复展示待核验
        if (
            (mid and mid in matched_ids)
            or (base_title and base_title in matched_titles)
            or (fam_key and fam_key in matched_families)
        ):
            continue

        missing_fields = [str(x) for x in (row.get("missing_fields") or []) if str(x).strip()]
        existing_bens = [
            b for b in (row.get("beneficiaries") or [])
            if isinstance(b, dict) and str(b.get("role_name") or "").strip() not in ("", "整户")
        ]
        all_household_fields = bool(missing_fields) and all(
            _HOUSEHOLD_ONLY_PENDING_FIELD_RE.match(
                re.sub(r"^[^：:]{2,16}[（(][^）)]+[）)]\s*[：:]\s*", "", f).strip()
            )
            for f in missing_fields
        )
        is_person_scoped = (
            not all_household_fields
            and (
                bool(existing_bens)
                or cat in _PERSON_SCOPED_CATEGORY_SET
                or bool(_PERSON_SCOPED_TITLE_RE.search(title))
                or any(_PERSON_SCOPED_FIELD_RE.search(f) for f in missing_fields)
            )
        )
        scope = "PERSON" if is_person_scoped else "FAMILY"

        if scope == "PERSON":
            if existing_bens and cat in ("就业帮扶", "公益岗位帮扶"):
                existing_bens = filter_development_beneficiaries(existing_bens, members, title)
            if not existing_bens and members:
                inferred_bens, is_strict_role = _infer_candidate_members_for_pending(
                    title, cat, missing_fields, members
                )
                if inferred_bens:
                    existing_bens = inferred_bens
                elif is_strict_role and not (focus_measure_id and mid == focus_measure_id):
                    # 强个人角色政策但户内无任何合理候选成员（如无劳动力/无学生/无残疾人），直接舍弃
                    continue
            row["beneficiaries"] = existing_bens
        else:
            row["beneficiaries"] = []

        row["verification_scope"] = scope
        row["verification_summary"] = build_pending_verification_summary(row, scope)
        calibrated.append(row)
    return calibrated
