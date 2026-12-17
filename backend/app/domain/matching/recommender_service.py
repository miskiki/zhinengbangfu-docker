"""Shared recommendation evaluation and stateless batch matching service.

单户推荐评估与无状态批量匹配服务：串联事实抽取、候选检索、规则核验、条款复核、重排与归因生成。
"""

import asyncio
import gc
import logging
import math
import re
import uuid
from time import perf_counter
from typing import Any, Callable, Optional, get_args
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.domain.conversation.context_manager import ContextBudgetManager
from app.domain.conversation.extractor import HouseholdFactExtractor
from app.domain.conversation.fact_admission import admit_household_facts
from app.domain.conversation.household_validator import (
    RESULT_CODE_CATALOG_EMPTY,
    RESULT_CODE_ENGINE_ERROR,
    RESULT_CODE_INVALID_BATCH,
    RESULT_CODE_OK,
    validate_batch_household,
)
from app.domain.conversation.llm_extractor import (
    detect_structured_text_conflicts,
    extract_deterministic_clues,
    format_auxiliary_and_survey_context,
    merge_llm_facts_safely,
    needs_llm_fact_extraction,
    run_llm_fact_extraction,
)
from app.domain.matching.attribution import (
    build_deterministic_attribution,
    generate_attribution,
)
from app.domain.matching.clause_verifier import attach_deterministic_dual_evidence, verify_candidates_with_llm
from app.domain.matching.embedding_coalescer import EmbeddingCoalescer
from app.domain.matching.heuristics import LOG_SCALE_MAX_WORK
from app.domain.matching.pending_audit import audit_pending_rule
from app.domain.matching.policy_categories import (
    DEVELOPMENT_CATEGORIES,
    UNCLASSIFIED_LABEL,
    extract_policy_category_path,
    normalize_category,
)
from app.domain.matching.policy_guards import (
    calibrate_pending_verification_leads,
    evaluate_policy_business_guards,
    filter_development_beneficiaries,
    resolve_household_aid_context,
)
from app.infrastructure.models.scheduler import ExecutionBudget, ModelCallResult, ModelScheduler
from app.domain.matching.recommendations import (
    classify_policy_result,
    consolidate_matched_reasons,
    explicit_policy_reference,
    has_substantive_evidence,
    normalize_whole_household_beneficiaries,
    restricted_lead_audience,
    source_mentions_identity,
)
from app.domain.matching.policy_conditions import (
    ADDITIONAL_PERSON_FACTS, FAMILY_POLICY_FACTS, POLICY_FACTS, reconcile_household_hukou,
    apply_household_medicare, extract_policy_member_facts, is_already_known_verification_question,
)
from app.domain.policy.amounts import format_policy_amount
from app.domain.matching.policy_taxonomy import (
    assess_household_farming_facts,
    classify_policy_intent_gate,
    classify_policy_role,
    detect_mutex_group,
    extract_industry_crops,
    extract_member_special_tags,
    infer_member_education_stages,
)
from app.domain.matching.regions import (
    DISTRICT_CITY,
    SCOPE_SEPARATOR,
    extract_region,
    extract_town,
    is_province_scope,
    is_town_scope,
)
from app.domain.matching.rerank_coalescer import RerankCoalescer
from app.domain.matching.retriever import HybridPolicyRetriever
from app.domain.matching.rule_engine import DeterministicRuleEngine
from app.domain.survey.interpreter import SurveyInterpreter
from app.domain.survey.optimizer import SurveyOptimizer
from app.schemas.dto import (
    BatchFamilyInput,
    BatchFamilyRecommendationResult,
    BatchRecommendationRequest,
    BatchRecommendationResponse,
    BatchRecommendationTableRow,
    RecommendationItemDTO,
)

# 允许的资格状态集合直接从 DTO 的 Literal 派生，避免“代码里新增状态、DTO 忘同步”导致整户校验失败。
_ALLOWED_ELIGIBILITY_STATUSES: set[str] = set(
    get_args(RecommendationItemDTO.model_fields["eligibility_status"].annotation)
)


def _coerce_eligibility_statuses(rows: list[dict[str, Any]], *, where: str) -> None:
    """把不在 DTO 白名单内的资格状态降级为 PENDING_FACTS，并记录告警。

    中文说明：历史事故——对症判断新增 SEMANTIC_MISFIT 状态但 DTO 未同步，导致批量构造结果时
    Pydantic 校验失败、整户被判异常并输出空表。这里做一次兜底收敛：状态未知不丢数据，
    只降级为“待核验”，后续即便再漏配枚举也不会让用户拿到空表。
    """
    for row in rows:
        status = row.get("eligibility_status")
        if status in _ALLOWED_ELIGIBILITY_STATUSES:
            continue
        logger.warning(
            "eligibility_status.unknown status=%r measure=%s where=%s -> PENDING_FACTS",
            status, row.get("measure_id"), where,
        )
        row["eligibility_status"] = "PENDING_FACTS"


def _drop_invalid_rows(rows: list[dict[str, Any]], dto_cls: type, *, where: str) -> list[dict[str, Any]]:
    """逐条按 DTO 校验，只丢弃不合规的那一条，绝不因单条脏数据让整户变成空表。

    中文说明：历史事故——批量构造 BatchFamilyRecommendationResult 时，只要 items/policy_leads
    里任意一条字段不合 DTO（例如新增状态未同步白名单、金额字段为 None），Pydantic 会在
    构造整户结果时抛 ValidationError，被 _safe_dispatch 收敛成 ENGINE_ERROR 空表，
    用户看到的是“这一户什么都没有”，而不是“这一户少了一条政策”。
    这里改为逐条校验、坏行单独丢弃并留痕，好行照常输出，准确率不受影响。
    """
    kept: list[dict[str, Any]] = []
    for row in rows:
        try:
            dto_cls.model_validate(row)
        except Exception as exc:  # 单条不合规：记录后丢弃该条，继续保留其余条目
            logger.warning(
                "recommendation.row_dropped where=%s measure=%s err=%s",
                where, row.get("measure_id"), type(exc).__name__,
            )
            continue
        kept.append(row)
    return kept

# 折叠进 regional_versions 的从属版本需要剥离的内部排序/展示用键。
# 集中成常量，避免多处各写一份元组、漏改一处就残留内部字段。
_INTERNAL_ROW_KEYS: tuple[str, ...] = (
    "_survey_demoted", "_is_province", "_priority_tier", "_final_score",
    "_explicit", "_conditions_text", "_target_groups_text", "_amount_text",
)


def _strip_internal_keys(row: dict[str, Any], keys: tuple[str, ...] = _INTERNAL_ROW_KEYS) -> None:
    """就地剥离单行里的内部排序/展示用键，避免它们随 DTO 泄漏到前端或表格。"""
    for k in keys:
        row.pop(k, None)


logger = logging.getLogger(__name__)

# 冗余身份核实提示的识别正则：困难帮扶户已默认认定为监测对象，这类追问应剔除。
# 提升为模块常量，避免在每个家庭评估时重复编译。
_MONITOR_VERIFY_RE = re.compile(
    r"(?:监测对象|防止返贫|监测户|困难/帮扶身份|帮扶身份认定|脱贫人口|脱贫户)"
)


def _derive_categories_from_facts(facts: dict[str, Any]) -> list[str]:
    """依据医疗、住房、产业、就学、务工等结构化标志与致贫原因，推导应重点匹配的帮扶大类列表。"""
    cats = list(facts.get("need_categories") or [])
    has_out_prov = (
        facts.get("confirmed_out_of_province_work") is True
        or any(m.get("confirmed_out_of_province_work") is True for m in (facts.get("members") or []))
    )
    mapping = [
        (bool(facts.get("has_medical_need")), "健康帮扶"),
        (bool(facts.get("has_housing_need")), "住房安全保障"),
        (bool(facts.get("has_industry_need")), "产业帮扶"),
        (bool(facts.get("has_student")), "义务教育保障"),
        (bool(facts.get("has_student")), "其他教育帮扶"),
        (has_out_prov, "就业帮扶"),
    ]
    for flag, cat in mapping:
        if flag and cat not in cats:
            cats.append(cat)
    # 致贫原因 -> 大类先验（仅供召回加分与降级兜底，规则 1 判定以语义画像为准）
    from app.domain.matching.aid_rules import (
        household_has_labor,
        household_is_unemployed,
        is_partial_labor_safeguard_household,
        is_whole_household_no_labor,
    )
    from app.domain.matching.poverty_causes import CATEGORY_CAUSE_PRIOR, normalize_poverty_cause_list

    for cause in normalize_poverty_cause_list(facts.get("poverty_causes") or []):
        for cat in CATEGORY_CAUSE_PRIOR.get(cause, ()):
            if cat not in cats:
                cats.append(cat)
    # 规则 2/3 召回口径对齐：
    # - 整户无劳动力：保证综合保障进入召回，剔除开发式四类先验
    # - 有劳动力未就业/就业不稳或非整户无劳动力兜底户：主动纳入就业帮扶/公益岗位帮扶（有种养/耕地时含产业帮扶）
    if is_whole_household_no_labor(facts):
        cats = [c for c in cats if c not in DEVELOPMENT_CATEGORIES]
        if "综合保障" not in cats:
            cats.append("综合保障")
    elif household_has_labor(facts) and (
        household_is_unemployed(facts) or is_partial_labor_safeguard_household(facts)
    ):
        for dev_cat in ("就业帮扶", "公益岗位帮扶"):
            if dev_cat not in cats:
                cats.append(dev_cat)
    if facts.get("identities") and "综合保障" not in cats:
        cats.append("综合保障")
    return list(dict.fromkeys(cats))


def _pension_advisories_from_clues(clues: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
    """把 LLM 的养老险种判断转成「仅提示」的展示条目。

    重要：该结果**不参与任何资格判定**。P1 已停用按金额推断职工养老，
    此处只是把 LLM 结合原文语境给出的“疑似职工养老”线索提示给经办人员人工留意，
    因此措辞必须是“疑似/建议人工核实”，绝不写成“已确认/已认定”。
    """
    out: list[dict[str, Any]] = []
    for adv in (clues or {}).get("pension_scheme_advisories") or []:
        if not isinstance(adv, dict):
            continue
        member = str(adv.get("member") or "整户").strip() or "整户"
        scheme = str(adv.get("scheme") or "").strip()
        evidence = str(adv.get("evidence") or "").strip()
        confidence = str(adv.get("confidence") or "LOW").strip().upper()
        if not scheme or not evidence:
            continue
        out.append({
            "member": member,
            "scheme": scheme,
            "confidence": confidence,
            "evidence": evidence,
            "message": (
                f"疑似{scheme}：{member}（依据：{evidence}）。"
                "该判断仅作提示，建议人工核实养老险种后再确认相关待遇，不影响本次匹配结果。"
            ),
        })
    return out


_BATCH_DIVIDER_RE = re.compile(r"\r?\n\s*(?:-{3,}|={3,}|—{3,}|#{3,})\s*\r?\n")
_BATCH_ID_LINE_RE = re.compile(
    r"^\s*(?:【\s*)?(?:家庭编号|家庭\s*ID|户编号|family_id)\s*[：:=]\s*([A-Za-z0-9_\u4e00-\u9fa5-]{1,64})(.*)$",
    re.IGNORECASE,
)
_BATCH_TAG_LINE_RE = re.compile(
    r"^\s*(?:【\s*)?(?:家庭\s*[一二三四五六七八九十\d]+|第\s*[一二三四五六七八九十\d]+\s*户)(.*)$"
)
_BATCH_TAG_WITH_ID_RE = re.compile(
    r"^\s*(?:【\s*)?(?:家庭\s*[一二三四五六七八九十\d]+|第\s*[一二三四五六七八九十\d]+\s*户)\s*[（(]\s*([A-Za-z0-9_\u4e00-\u9fa5-]{2,64})\s*[）)]\s*[】]?\s*[：:]?",
)
_BATCH_SEC1_LINE_RE = re.compile(r"^\s*(?:【\s*)?一\s*[、.]\s*家庭基本情况\s*[：:]?(.*)$")


def _resolve_batch_raw_text(fam: BatchFamilyInput) -> str:
    """Resolve free-form household report text from external system payload aliases.

    按 raw_text、household_info、text、content 的优先级取首个非空自由文本并去除首尾空白。
    """
    return (fam.raw_text or fam.household_info or fam.text or fam.content or "").strip()


def _has_structured_batch_fields(fam: BatchFamilyInput) -> bool:
    """判断该户是否携带任一结构化字段；有结构化字段时不再把 raw_text 当作多户拼接文本拆分。"""
    return any(
        [
            bool((fam.region or "").strip()),
            bool(fam.identities),
            bool(fam.poverty_causes),
            bool(fam.health_tags),
            bool((fam.labor_capacity or "").strip()),
            fam.household_size is not None,
            fam.annual_household_income is not None,
            fam.annual_per_capita_income is not None,
            fam.rigid_expenses is not None,
            fam.pension_insurance_enrolled is not None,
            fam.confirmed_out_of_province_work is not None,
            fam.has_student is not None,
            bool(fam.has_medical_need),
            bool(fam.has_housing_need),
            bool(fam.has_industry_need),
            bool(fam.need_categories),
            bool(fam.members),
            bool(fam.surveys),
            fam.family_resources is not None,
            bool(fam.auxiliary_data),
            bool(fam.data_tables),
        ]
    )


def _split_external_batch_text(raw_text: str) -> list[str]:
    """Split pasted multi-household batch text without breaking a 4-section report.

    按分隔线与「家庭N/第N户/家庭编号」等标记切分粘贴的多户文本，返回每户独立文本段；
    仅在检测到新户标题且当前段已有正文时才切分，避免把单户四段式报告拆散。
    """
    text = (raw_text or "").strip()
    if not text:
        return []

    raw_blocks = [blk.strip() for blk in _BATCH_DIVIDER_RE.split(text) if blk.strip()]
    results: list[str] = []

    for blk in raw_blocks:
        cur_lines: list[str] = []
        seen_types: set[str] = set()
        has_body = False

        for line in blk.splitlines():
            stripped = line.strip()
            marker_kind: Optional[str] = None
            marker_has_inline_body = False

            m_id = _BATCH_ID_LINE_RE.match(stripped)
            if m_id:
                marker_kind = "id"
                tail = re.sub(r"^[】\s｜|,，;；:：]+", "", m_id.group(2) or "").strip()
                marker_has_inline_body = bool(tail)
            else:
                m_tag = _BATCH_TAG_LINE_RE.match(stripped)
                if m_tag:
                    marker_kind = "tag"
                    tail = re.sub(
                        r"^(?:\s*[（(][^）)]+[）)])?\s*[】]?\s*[：:]?\s*",
                        "",
                        m_tag.group(1) or "",
                    ).strip()
                    marker_has_inline_body = bool(tail)
                elif _BATCH_SEC1_LINE_RE.match(stripped):
                    marker_kind = "sec1"
                    marker_has_inline_body = True

            if marker_kind is not None:
                should_split = False
                if cur_lines:
                    if marker_kind == "sec1":
                        # 「一、家庭基本情况」重复出现说明进入了下一户的四段式报告，此处必须断开
                        should_split = "sec1" in seen_types
                    else:
                        should_split = has_body or marker_kind in seen_types
                if should_split:
                    joined = "\n".join(cur_lines).strip()
                    if joined:
                        results.append(joined)
                    cur_lines = []
                    seen_types = set()
                    has_body = False
                seen_types.add(marker_kind)
                if marker_has_inline_body:
                    has_body = True
            elif stripped:
                has_body = True

            cur_lines.append(line)

        joined = "\n".join(cur_lines).strip()
        if joined:
            results.append(joined)

    return results


def _extract_embedded_family_id(segment: str) -> tuple[Optional[str], str]:
    """Extract optional user-supplied family_id prefix and return cleaned household text.

    提取文本中「家庭编号：xxx」或「家庭N（xxx）」携带的自定义家庭ID，并返回剔除该标记后的正文。
    """
    lines = segment.splitlines()
    found_id: Optional[str] = None
    cleaned_lines: list[str] = []
    for line in lines:
        if found_id is None:
            m_id = _BATCH_ID_LINE_RE.match(line.strip())
            if m_id:
                found_id = m_id.group(1).strip()
                tail = re.sub(r"^[】\s｜|,，;；:：]+", "", m_id.group(2) or "").strip()
                if tail:
                    cleaned_lines.append(tail)
                continue
            m_tag = _BATCH_TAG_WITH_ID_RE.match(line)
            if m_tag:
                found_id = m_tag.group(1).strip()
        cleaned_lines.append(line)
    return found_id, "\n".join(cleaned_lines).strip()


def _normalize_batch_families(body: BatchRecommendationRequest) -> list[BatchFamilyInput]:
    """Expand top-level multi-household text and auto-assign custom IDs when omitted.

    展开顶层多户文本、补全缺失家庭ID（重名时追加序号），返回可直接逐户处理的家庭输入列表。
    """
    normalized: list[BatchFamilyInput] = []
    used_ids: set[str] = {
        (f.family_id or "").strip()
        for f in (body.families or [])
        if (f.family_id or "").strip()
    }
    auto_seq = 1

    def next_auto_id() -> str:
        """生成未被占用的 FAM_AUTO_序号 编号并登记到已用集合。"""
        nonlocal auto_seq
        while True:
            cand = f"FAM_AUTO_{auto_seq:03d}"
            auto_seq += 1
            if cand not in used_ids:
                used_ids.add(cand)
                return cand

    def unique_id(candidate: str) -> str:
        """对候选家庭ID去重：已存在时依次尝试 _2、_3 后缀，返回最终可用ID。"""
        if candidate not in used_ids:
            used_ids.add(candidate)
            return candidate
        suffix = 2
        while f"{candidate}_{suffix}" in used_ids:
            suffix += 1
        final = f"{candidate}_{suffix}"
        used_ids.add(final)
        return final

    for fam in body.families or []:
        explicit_fid = (fam.family_id or "").strip()
        raw_text = _resolve_batch_raw_text(fam)
        if not explicit_fid and not _has_structured_batch_fields(fam) and raw_text:
            # 仅纯文本且未带任何结构化字段时才按多户拆分，防止把已结构化的一户误拆成多户
            segments = _split_external_batch_text(raw_text)
            for seg in segments:
                emb_id, cleaned = _extract_embedded_family_id(seg)
                fid = unique_id(emb_id) if emb_id else next_auto_id()
                normalized.append(
                    BatchFamilyInput(
                        family_id=fid,
                        family_name=fam.family_name or fid,
                        raw_text=cleaned,
                    )
                )
            continue

        fid = explicit_fid
        cleaned_raw = raw_text
        if not fid:
            emb_id, maybe_cleaned = _extract_embedded_family_id(raw_text) if raw_text else (None, "")
            fid = unique_id(emb_id) if emb_id else next_auto_id()
            if emb_id:
                cleaned_raw = maybe_cleaned
        used_ids.add(fid)
        update_fields: dict[str, Any] = {"family_id": fid}
        if raw_text:
            # 统一收敛到 raw_text 字段并清空其他别名，避免后续重复读取造成文本不一致
            update_fields.update(
                {"raw_text": cleaned_raw, "household_info": None, "text": None, "content": None}
            )
        normalized.append(fam.model_copy(update=update_fields))

    top_raw = (body.raw_text or body.household_info or body.text or body.content or "").strip()
    if top_raw:
        for seg in _split_external_batch_text(top_raw):
            emb_id, cleaned = _extract_embedded_family_id(seg)
            fid = unique_id(emb_id) if emb_id else next_auto_id()
            normalized.append(
                BatchFamilyInput(
                    family_id=fid,
                    family_name=fid,
                    raw_text=cleaned,
                )
            )

    return normalized


def _build_batch_family_facts(fam: BatchFamilyInput) -> tuple[dict[str, Any], dict[str, Any], list[str], str]:
    """Merge structured BatchFamilyInput fields with optional raw_text/household_info extraction.

    合并结构化字段与自由文本抽取结果，产出检索用事实、资格判定用事实、待核实问题及检索查询文本四元组。
    """
    base_extracted: Optional[dict[str, Any]] = None
    admitted: dict[str, Any] = {"members": [], "identities": [], "poverty_causes": []}
    fact_questions: list[str] = []

    raw_text = _resolve_batch_raw_text(fam)
    # 任意多源业务数据表（data_tables）交由大模型统一读取与跨表拼接，不塞入规则正则解析器以免因不同表称谓差异（如“女儿”与“之女”）产生重复成员；
    # 传统简短 auxiliary_data 仍保留离线兜底路径。
    aux_for_rule, _ = format_auxiliary_and_survey_context(
        raw_text=raw_text,
        structured_fam=fam,
        data_tables=None,
    ) if not fam.data_tables else ("", "")
    effective_raw = "\n".join(p for p in (raw_text, aux_for_rule) if p).strip()
    if effective_raw or fam.surveys or fam.family_resources or fam.data_tables:
        base_extracted = HouseholdFactExtractor.extract_facts_from_segment(
            effective_raw,
            structured_surveys=fam.surveys,
            structured_resources=fam.family_resources,
        )
        if effective_raw:
            admitted, _, fact_questions = admit_household_facts(base_extracted["raw_history"])

    region = extract_region(fam.region or "") if fam.region else None
    if not region and fam.region:
        region = fam.region.strip()
    region = region or admitted.get("region")
    town = (
        extract_town(fam.region or "")
        or admitted.get("town")
        or (base_extracted or {}).get("town")
    )

    is_full_archive = bool(
        raw_text
        and "一、家庭基本情况" in raw_text
        and admitted.get("members")
        and all(m.get("person_name") for m in admitted["members"])
    )
    if is_full_archive:
        # 完整档案式文本已含全部成员实名信息，直接以准入事实为主体，避免结构化字段覆盖掉更完整的抽取结果
        eligibility_facts = dict(admitted)
        if region:
            eligibility_facts["region"] = region
        if town:
            eligibility_facts["town"] = town
        survey_profile = (base_extracted or {}).get("survey_profile")
        if survey_profile and survey_profile.get("has_survey"):
            eligibility_facts["survey_profile"] = survey_profile
        if (base_extracted or {}).get("labor_capacity") and not eligibility_facts.get("labor_capacity"):
            eligibility_facts["labor_capacity"] = base_extracted["labor_capacity"]
        if (base_extracted or {}).get("pension_insurance_enrolled") is not None and eligibility_facts.get("pension_insurance_enrolled") is None:
            eligibility_facts["pension_insurance_enrolled"] = base_extracted["pension_insurance_enrolled"]
        if (base_extracted or {}).get("confirmed_out_of_province_work") is not None and eligibility_facts.get("confirmed_out_of_province_work") is None:
            eligibility_facts["confirmed_out_of_province_work"] = base_extracted["confirmed_out_of_province_work"]
        need_categories = list(dict.fromkeys([
            *((base_extracted or {}).get("need_categories") or []),
            *_derive_categories_from_facts(eligibility_facts),
        ]))
        summary_text = HouseholdFactExtractor.format_facts_summary({
            **eligibility_facts,
            "need_categories": need_categories,
            "survey_profile": eligibility_facts.get("survey_profile"),
        })
        extracted_facts = {
            **(base_extracted or {}),
            **eligibility_facts,
            "need_categories": need_categories,
            "summary_text": summary_text,
        }
        archive_only_text = (
            base_extracted["raw_history"][-1]
            if (base_extracted and base_extracted.get("raw_history"))
            else raw_text
        )
        query_parts = [
            archive_only_text,
            summary_text,
            " ".join(need_categories),
            " ".join((survey_profile or {}).get("retrieval_keywords") or []),
        ]
        query_text = " ".join(p for p in query_parts if p).strip()
        return extracted_facts, eligibility_facts, fact_questions, query_text

    identities = list(dict.fromkeys([*(admitted.get("identities") or []), *(fam.identities or [])]))
    poverty_causes = list(dict.fromkeys([*(admitted.get("poverty_causes") or []), *(fam.poverty_causes or [])]))
    health_tags = list(dict.fromkeys([*((base_extracted or {}).get("health_tags") or []), *(fam.health_tags or [])]))

    admitted_members_by_role = {
        m.get("role_name"): m
        for m in (admitted.get("members") or (base_extracted or {}).get("members") or [])
        if m.get("role_name")
    }
    def member_role(name: str) -> str:
        """去掉称谓末尾的括号备注（如「张某（户主）」），返回归一化角色名。"""
        match = re.search(r"[（(]([^（）()]+)[）)]\s*$", name)
        return match[1] if match else name

    structured_roles = [member_role(m.role_name or "") for m in fam.members or []]
    members: list[dict[str, Any]] = []
    for idx, m in enumerate(fam.members or [], start=1):
        role_name = m.role_name or f"成员{idx}"
        adm_m = admitted_members_by_role.get(role_name) or {}
        role = structured_roles[idx - 1]
        if not adm_m and structured_roles.count(role) == 1:
            # 结构化角色名与抽取角色名不完全一致时，仅在角色唯一且年龄不冲突时回填，避免张冠李戴
            candidate = admitted_members_by_role.get(role) or {}
            if candidate.get("age") in (None, m.age) or m.age is None:
                adm_m = candidate
        m_desc = getattr(m, "desc", "") or ""
        m_dict: dict[str, Any] = {
            "member_ref_id": f"P{idx:02d}",
            "role_name": role_name,
            "health_tags": list(dict.fromkeys([*(m.health_tags or []), *(adm_m.get("health_tags") or [])])),
        }
        if adm_m.get("is_student") is not None:
            m_dict["is_student"] = adm_m["is_student"]
        elif m.is_student is not None:
            m_dict["is_student"] = m.is_student
        for key in ("age", "labor_capacity", "pension_insurance_enrolled", "confirmed_out_of_province_work"):
            value = getattr(m, key)
            if value in (None, ""):
                value = adm_m.get(key)
            if value is not None:
                m_dict[key] = value
        # 补充成员学段与特殊受众标签（显式文本/字段学段优先于年龄推断，绝不跨学段串用）
        explicit_stage_text = " ".join(
            p for p in (getattr(m, "education_stage", None), m_desc) if p
        )
        explicit_stages = list(dict.fromkeys([
            *(adm_m.get("education_stages") or []),
            *infer_member_education_stages(explicit_stage_text, age=None, is_student=None),
        ]))
        m_stages = explicit_stages if m_dict.get("is_student") is not False else []
        if m_stages and set(m_stages) & {"高中", "中职", "高职", "本专科", "研究生", "学前"} and not re.search(r"小学|初中|[七八九]年级", explicit_stage_text):
            m_stages = [s for s in m_stages if s not in ("小学", "初中")]
        if m_stages:
            m_dict["education_stages"] = m_stages
        m_stags = list(dict.fromkeys([
            *(adm_m.get("special_tags") or []),
            *extract_member_special_tags(m_desc, m_dict["health_tags"]),
        ]))
        if m_stags:
            m_dict["special_tags"] = m_stags
        m_dict.update({key: adm_m[key] for key in (*POLICY_FACTS, *ADDITIONAL_PERSON_FACTS) if key in adm_m})
        m_dict.update(extract_policy_member_facts(m_desc))
        for key in (*POLICY_FACTS, *ADDITIONAL_PERSON_FACTS):
            value = getattr(m, key, None)
            if value is not None:
                m_dict[key] = value
        if m_dict.get("boarding") is None and (
            (m_dict.get("is_student") is not False and m_dict.get("boarding_fee") == 0)
            or (m_dict.get("education_stages") and set(m_dict["education_stages"]) <= {"小学", "学前"})
        ):
            # 住宿费为 0 或仅小学/学前学段时默认不住校，供寄宿生补贴类规则排除
            m_dict["boarding"] = False
        members.append(m_dict)
    if not members:
        members = list(admitted.get("members") or (base_extracted or {}).get("members") or [])
        for idx, rm in enumerate(members, start=1):
            rm.setdefault("member_ref_id", f"P{idx:02d}")
    health_tags = list(dict.fromkeys([
        *health_tags,
        *(ht for m in members for ht in (m.get("health_tags") or [])),
    ]))
    coverage, coverage_questions = apply_household_medicare(
        members, (base_extracted or {}).get("raw_history") or [], fam.household_size or admitted.get("household_size")
    )
    fact_questions = list(dict.fromkeys([*fact_questions, *coverage_questions]))

    has_student = fam.has_student if fam.has_student is not None else admitted.get("has_student")
    if any(m.get("is_student") is True for m in members):
        has_student = True

    fam_special_tags = list(dict.fromkeys([
        *(admitted.get("special_tags") or []),
        *((base_extracted or {}).get("special_tags") or []),
        *(st for m in members for st in (m.get("special_tags") or [])),
    ]))
    fam_edu_stages = list(dict.fromkeys([
        *((base_extracted or {}).get("education_stages") or []),
        *(es for m in members for es in (m.get("education_stages") or [])),
    ]))
    fam_industry_crops = list(dict.fromkeys([
        *(admitted.get("industry_crops") or []),
        *((base_extracted or {}).get("industry_crops") or []),
    ]))

    eligibility_facts: dict[str, Any] = {
        "identities": identities,
        "member_only_identities": [identity for identity in admitted.get("member_only_identities", [])
                                   if identity not in (fam.identities or [])],
        "poverty_causes": poverty_causes,
        "health_tags": health_tags,
        "special_tags": fam_special_tags,
        "education_stages": fam_edu_stages,
        "industry_crops": fam_industry_crops,
        "members": members,
        # 中文说明：这三个家庭需求字段保持三态。库里/原文都没有证据时为 None（未知），
        # 而不是 False——False 会被下游当成“已确认没有该需求”，导致模型补出的结论无法落位。
        "has_medical_need": True if (fam.has_medical_need or admitted.get("has_medical_need")) else None,
        "has_housing_need": True if (fam.has_housing_need or admitted.get("has_housing_need")) else None,
        "has_industry_need": True if (fam.has_industry_need or admitted.get("has_industry_need")) else None,
    }
    if region:
        eligibility_facts["region"] = region
    if town:
        eligibility_facts["town"] = town
    if fam.labor_capacity or (base_extracted or {}).get("labor_capacity"):
        eligibility_facts["labor_capacity"] = fam.labor_capacity or (base_extracted or {}).get("labor_capacity")
    if fam.household_size is not None or admitted.get("household_size") is not None:
        eligibility_facts["household_size"] = fam.household_size or admitted.get("household_size")
    if coverage:
        eligibility_facts["medicare_count"] = coverage
    for key in FAMILY_POLICY_FACTS:
        value = getattr(fam, key, None)
        if value is not None or key in admitted:
            eligibility_facts[key] = value if value is not None else admitted[key]
    hukou_question = reconcile_household_hukou(eligibility_facts)
    if hukou_question and hukou_question not in fact_questions:
        fact_questions.append(hukou_question)
    if fam.annual_household_income is not None:
        eligibility_facts["annual_household_income"] = fam.annual_household_income
    elif admitted.get("annual_household_income") is not None:
        eligibility_facts["annual_household_income"] = admitted.get("annual_household_income")
    if fam.annual_per_capita_income is not None:
        eligibility_facts["annual_per_capita_income"] = fam.annual_per_capita_income
    elif admitted.get("annual_per_capita_income") is not None:
        eligibility_facts["annual_per_capita_income"] = admitted.get("annual_per_capita_income")
    if fam.rigid_expenses is not None:
        eligibility_facts["rigid_expenses"] = fam.rigid_expenses
    elif admitted.get("rigid_expenses") is not None:
        eligibility_facts["rigid_expenses"] = admitted.get("rigid_expenses")
    if fam.pension_insurance_enrolled is not None:
        eligibility_facts["pension_insurance_enrolled"] = fam.pension_insurance_enrolled
    elif (base_extracted or {}).get("pension_insurance_enrolled") is not None:
        eligibility_facts["pension_insurance_enrolled"] = (base_extracted or {}).get("pension_insurance_enrolled")
    if fam.confirmed_out_of_province_work is not None:
        eligibility_facts["confirmed_out_of_province_work"] = fam.confirmed_out_of_province_work
    elif any(m.get("confirmed_out_of_province_work") is True for m in members):
        eligibility_facts["confirmed_out_of_province_work"] = True
    elif (base_extracted or {}).get("confirmed_out_of_province_work") is not None:
        eligibility_facts["confirmed_out_of_province_work"] = (base_extracted or {}).get("confirmed_out_of_province_work")
    if has_student is not None:
        eligibility_facts["has_student"] = has_student

    need_categories = list(dict.fromkeys([
        *(fam.need_categories or []),
        *((base_extracted or {}).get("need_categories") or []),
        *_derive_categories_from_facts(eligibility_facts),
    ]))
    survey_profile = (base_extracted or {}).get("survey_profile")
    if survey_profile and survey_profile.get("has_survey"):
        if fam.members:
            # 若结构化传入了家庭成员列表，重新对齐成员引用ID
            survey_profile = SurveyInterpreter.parse_and_analyze(
                survey_text="\n".join((base_extracted or {}).get("survey_history") or []),
                structured_surveys=fam.surveys,
                structured_resources=fam.family_resources,
                household_members=members,
            )
        eligibility_facts["survey_profile"] = survey_profile

    extracted_facts = {
        **eligibility_facts,
        "need_categories": need_categories or _derive_categories_from_facts(eligibility_facts),
    }
    if survey_profile and survey_profile.get("has_survey"):
        extracted_facts["survey_profile"] = survey_profile
    extracted_facts["summary_text"] = HouseholdFactExtractor.format_facts_summary(extracted_facts)
    archive_only_text = (
        base_extracted["raw_history"][0]
        if (base_extracted and base_extracted.get("raw_history"))
        else raw_text
    )
    query_parts = [
        archive_only_text,
        extracted_facts["summary_text"],
        " ".join(extracted_facts["need_categories"]),
        " ".join((survey_profile or {}).get("retrieval_keywords") or []),
    ]
    query_text = " ".join(p for p in query_parts if p).strip()
    clues = extract_deterministic_clues(raw_text, eligibility_facts, extracted_facts)
    if clues["ambiguous_identities"]:
        amb_disp = "、".join(i.split("(")[0].split("/")[0] for i in clues["ambiguous_identities"])
        q = f"原文提到待核实身份（{amb_disp}），请核实具体认定情况。"
        if q not in fact_questions:
            fact_questions.append(q)
    if not eligibility_facts.get("region") or eligibility_facts.get("region") == "江西省":
        # 属地仅到省级无法判定市县政策，统一追加一条补充属地的问题，但避免与已有问题重复
        q_reg = "请补充家庭所在的设区市及县（市、区），以便精准核验地方政策。"
        if not any("市或县" in x or "设区市及县" in x or "属地" in x for x in fact_questions):
            fact_questions.append(q_reg)
    extracted_facts["retrieval_clues"] = clues
    return extracted_facts, eligibility_facts, fact_questions, query_text


def _annotate_regional_differences(primary: dict[str, Any], regional_versions: list[dict[str, Any]]) -> Optional[str]:
    """Compare folded provincial/municipal/county versions against primary and annotate concrete differences.

    逐条比对主展示版本与其他地区版本的补贴标准、适用条件、适用对象，写入 difference_summary 并返回汇总提示。
    """
    if not regional_versions:
        return None
    p_amt = (primary.get("_amount_text") or primary.get("amount_display") or "").strip()
    p_cond = (primary.get("_conditions_text") or "").strip()
    p_tgt = (primary.get("_target_groups_text") or "").strip()
    diff_flags: set[str] = set()
    for rv in regional_versions:
        diffs: list[str] = []
        r_amt = (rv.get("_amount_text") or rv.get("amount_display") or "").strip()
        if r_amt and p_amt and r_amt != p_amt and "查看原文" not in r_amt and "查看原文" not in p_amt:
            diffs.append(f"补贴标准差异（主展示：{p_amt} vs {rv.get('region_text') or '对照版'}：{r_amt}）")
            diff_flags.add("标准")
        r_cond = (rv.get("_conditions_text") or "").strip()
        if r_cond and p_cond and r_cond != p_cond:
            diffs.append("适用条件条款存在地区差异")
            diff_flags.add("条件")
        r_tgt = (rv.get("_target_groups_text") or "").strip()
        if r_tgt and p_tgt and r_tgt != p_tgt:
            diffs.append("适用对象范围存在地区差异")
            diff_flags.add("对象")
        if diffs:
            rv["difference_summary"] = "；".join(diffs)
    if diff_flags:
        return (
            f"已优先展示本县区执行标准，其他省/市级或对照版本在{'、'.join(sorted(diff_flags))}上存在差异，"
            "已折叠至多级对照，点开政策详情可查看具体差异及叠加提示。"
        )
    return None


def _normalize_bucket_scores(values: list[float], *, allow_log_scale: bool = False) -> list[float]:
    """Normalize arbitrary score ranges (logits, probabilities, tiny 1e-12 tails, or RRF scores) to [0.0, 1.0].

    组内极差归一化到 [0,1]；允许对数尺度时先把 1e-2 以下的微小正分转成 log 值；全部相等时统一返回 0.5。
    """
    if not values:
        return []
    work = [float(v) for v in values]
    if allow_log_scale and min(work) > 0.0 and max(work) < LOG_SCALE_MAX_WORK:
        work = [math.log(max(v, 1e-30)) for v in work]
    lo = min(work)
    hi = max(work)
    if hi - lo <= 1e-12:
        return [0.5 for _ in work]
    return [(v - lo) / (hi - lo) for v in work]


def _prepare_rerank_selection(
    items_dto: list[dict[str, Any]],
    raw_query_text: str,
    summary_text: str,
) -> tuple[str, list[str], list[dict[str, Any]], list[tuple[int, int, list[dict[str, Any]]]]]:
    """按优先级分桶挑选待重排条目，构造重排查询与文档摘要，返回（查询、文档列表、选中条目、桶切片）。"""
    tier_0 = [r for r in items_dto if not r.get("_survey_demoted") and r.get("_priority_tier", 2) == 0]
    tier_other = [r for r in items_dto if not r.get("_survey_demoted") and r.get("_priority_tier", 2) != 0]
    active_buckets = [bucket for bucket in (tier_0, tier_other) if len(bucket) >= 2]
    if not active_buckets:
        return "", [], [], []

    max_docs = max(2, int(settings.RERANKER_MAX_DOCS_PER_FAMILY))
    selected: list[dict[str, Any]] = []
    bucket_slices: list[tuple[int, int, list[dict[str, Any]]]] = []
    for bucket in active_buckets:
        room = max_docs - len(selected)
        if room < 2:
            # 剩余名额不足 2 条时该桶无法做有意义的相对排序，直接停止选取
            break
        sub = bucket[:room]
        start_idx = len(selected)
        selected.extend(sub)
        bucket_slices.append((start_idx, len(selected), sub))

    if len(selected) < 2:
        return "", [], [], []

    docs = []
    for row in selected:
        # 重排文档只保留一条最具区分度的匹配依据，剔除「属地符合」等通用理由，防止模型被同质描述干扰
        reasons_clean = [
            r for r in (row.get("matched_reasons") or [])
            if "属地符合" not in r and "家庭依据：" not in r
        ][:1]
        cond_txt = (row.get("_conditions_text") or row.get("short_summary") or "").strip()[:42]
        rsn_suffix = f"｜{reasons_clean[0][:24]}" if reasons_clean else ""
        docs.append(
            f"{row['measure_title']}（{row['category_primary']}）：{cond_txt}{rsn_suffix}"[:85]
        )
    compact_summary = re.sub(r"（[^）]{14,}）", "", summary_text or "").strip()
    query = f"{compact_summary[:55]} {(raw_query_text or '').strip()[:40]}".strip()[:95]
    return query, docs, selected, bucket_slices


def _apply_rerank_scores_to_buckets(
    scores: list[float],
    bucket_slices: list[tuple[int, int, list[dict[str, Any]]]],
) -> None:
    """把重排原始分按桶归一化后与原融合分加权（0.75/0.25）写回 _final_score，并标记已重排。"""
    for s_idx, e_idx, sub_rows in bucket_slices:
        sub_raw_scores = [float(scores[i]) for i in range(s_idx, e_idx)]
        sub_base_scores = [float(r.get("_final_score", 0.0)) for r in sub_rows]
        norm_r_list = _normalize_bucket_scores(sub_raw_scores, allow_log_scale=True)
        norm_b_list = _normalize_bucket_scores(sub_base_scores, allow_log_scale=False)
        for row, raw_r, norm_r, norm_b in zip(sub_rows, sub_raw_scores, norm_r_list, norm_b_list):
            row["_rerank_score"] = raw_r
            row["_final_score"] = norm_r * 0.75 + norm_b * 0.25
            row["_rerank_applied"] = True


async def _post_qualification_rerank(
    db: Optional[AsyncSession],
    *,
    items_dto: list[dict[str, Any]],
    policy_leads: list[dict[str, Any]],
    raw_query_text: str,
    summary_text: str,
    profiles: Optional[dict[str, Any]] = None,
    budget: Optional[ExecutionBudget] = None,
    enabled: bool = True,
) -> tuple[str, float]:
    """Run Reranker AFTER qualification & guards, sending only buckets that actually need priority comparison.

    资格核验与业务守卫之后调用重排模型，只对需要比较优先级的候选桶打分；返回（重排模式, 耗时毫秒）。
    """
    t0 = perf_counter()
    if not enabled or not getattr(settings, "ENABLE_POST_QUALIFICATION_RERANK", True):
        return "DISABLED", 0.0

    query, docs, selected, bucket_slices = _prepare_rerank_selection(
        items_dto, raw_query_text, summary_text
    )
    if len(selected) < 2:
        return "SKIPPED_NOT_NEEDED", 0.0

    res = await ModelScheduler.rerank_docs(
        db,
        query=query,
        documents=docs,
        profiles=profiles,
        budget=budget,
        enabled=enabled,
    )
    elapsed_ms = (perf_counter() - t0) * 1000
    payload = res.value if isinstance(res.value, dict) else {}
    scores = payload.get("scores")
    # 分数条数必须与送审条数完全一致才采用，否则保持原融合排序，避免错位把分数安到别的政策上
    if res.status == "CALLED" and scores and len(scores) == len(selected):
        _apply_rerank_scores_to_buckets(scores, bucket_slices)
        mode_str = str(payload.get("mode") or "ONLINE_RERANKER")
        logger.info(
            "matching.rerank_applied mode=%s docs=%d min_raw=%.4g max_raw=%.4g duration_ms=%.1f",
            mode_str, len(selected), min(scores), max(scores), elapsed_ms,
        )
        return mode_str, elapsed_ms
    return str(payload.get("mode") or res.status or "HYBRID_RRF_FALLBACK"), elapsed_ms


async def _coalesced_rerank(
    coalescer: Any,
    *,
    items_dto: list[dict[str, Any]],
    policy_leads: list[dict[str, Any]],
    raw_query_text: str,
    summary_text: str,
) -> tuple[str, float]:
    """把本户重排请求交给批次级合并器，分数回来后按原有分桶逻辑落位。"""
    t0 = perf_counter()
    query, docs, selected, bucket_slices = _prepare_rerank_selection(
        items_dto, raw_query_text, summary_text
    )
    if len(selected) < 2:
        return "SKIPPED_NOT_NEEDED", 0.0

    scores, mode = await coalescer.rerank(query, docs)
    elapsed_ms = (perf_counter() - t0) * 1000
    # 与单户重排一致：仅当返回分数与送审条目数量吻合时才落位，否则回退原融合分
    if scores and len(scores) == len(selected):
        _apply_rerank_scores_to_buckets(scores, bucket_slices)
        logger.info(
            "matching.rerank_coalesced_applied mode=%s docs=%d duration_ms=%.1f",
            mode, len(selected), elapsed_ms,
        )
        return str(mode or "ONLINE_RERANKER"), elapsed_ms
    return str(mode or "HYBRID_RRF_FALLBACK"), elapsed_ms


async def apply_llm_fact_enrichment(
    db: Optional[AsyncSession],
    *,
    fam: Optional[BatchFamilyInput],
    raw_text: str,
    extracted_facts: dict[str, Any],
    eligibility_facts: dict[str, Any],
    fact_questions: list[str],
    profiles: Optional[dict[str, Any]] = None,
    budget: Optional[ExecutionBudget] = None,
    use_chat_extract: bool = True,
    precomputed_conflicts: Optional[list[dict[str, Any]]] = None,
    precomputed_trigger: Optional[tuple[bool, list[str]]] = None,
    auxiliary_text: str = "",
    data_tables: Any = None,
    surveys: Any = None,
    family_resources: Any = None,
    is_chat: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], list[str], str, dict[str, Any]]:
    """Run LLM fact extraction & cross-table fusion with deterministic rules, preserving all auxiliary tables & willingness surveys.

    触发大模型对家庭档案、任意多源数据表与农户发展意愿问卷的联合抽取与跨表拼接，并与确定性规则安全合并。
    """
    aux_auto, survey_auto = format_auxiliary_and_survey_context(
        raw_text=raw_text,
        structured_fam=fam,
        data_tables=data_tables,
        surveys=surveys,
        family_resources=family_resources,
    )
    eff_aux = "\n".join(p for p in ((auxiliary_text or "").strip(), aux_auto) if p).strip()
    eff_survey = survey_auto
    full_clue_text = "\n".join(p for p in (raw_text, eff_aux, eff_survey) if p).strip()

    conflicts = (
        precomputed_conflicts
        if precomputed_conflicts is not None
        else detect_structured_text_conflicts(fam, eligibility_facts)
    )
    clues = extracted_facts.get("retrieval_clues") or extract_deterministic_clues(full_clue_text, eligibility_facts, extracted_facts)
    if conflicts:
        clues["conflicts"] = [*clues.get("conflicts", []), *conflicts]
        for c in conflicts:
            # 结构化字段与原文表述冲突时只提出问题交人工核实，不擅自取舍，避免误判资格
            q = f"信息存在冲突：{c['detail']}，请核实。"
            if q not in fact_questions:
                fact_questions.append(q)

    if precomputed_trigger is not None:
        should_call, trigger_reasons = precomputed_trigger
    else:
        should_call, trigger_reasons = needs_llm_fact_extraction(
            raw_text,
            structured_fam=fam,
            rule_extracted=extracted_facts,
            rule_admitted=eligibility_facts,
            conflicts=conflicts,
            auxiliary_text=eff_aux,
            data_tables=data_tables,
            surveys=surveys,
            family_resources=family_resources,
            is_chat=is_chat,
        )
    evidence_map: dict[str, Any] = {}
    # 未调用模型时也要给出可读状态码，便于批次追踪区分「无需抽取」与「被关闭」
    chat_extract_status = "SKIPPED_" + ("_".join(trigger_reasons) if trigger_reasons else "NOT_NEEDED")
    chat_extract_ms = 0.0
    llm_merged = False

    if should_call and use_chat_extract:
        llm_payload, call_res = await run_llm_fact_extraction(
            db,
            raw_text=raw_text,
            structured_fam=fam,
            profiles=profiles,
            budget=budget,
            trigger_reasons=trigger_reasons,
            auxiliary_text=eff_aux,
            data_tables=data_tables,
            survey_text=eff_survey,
        )
        chat_extract_status = call_res.status
        chat_extract_ms = call_res.latency_ms
        if llm_payload:
            llm_merged = True
            eligibility_facts, extracted_facts, clues, llm_qs = merge_llm_facts_safely(
                raw_text=full_clue_text or raw_text,
                eligibility_facts=eligibility_facts,
                extracted_facts=extracted_facts,
                clues=clues,
                evidence_map=evidence_map,
                llm_payload=llm_payload,
            )
            for q in llm_qs:
                if q not in fact_questions:
                    fact_questions.append(q)
            # Re-run deterministic member/hukou/medicare rules after LLM enrichment
            # LLM 补充事实后重新执行成员学籍、就业状态、户口与医保的确定性规则，保证派生字段与最新事实一致
            for idx, mem in enumerate(eligibility_facts.get("members") or [], start=1):
                mem.setdefault("member_ref_id", f"P{idx:02d}")
                HouseholdFactExtractor._finalize_member_student_status(mem)
                HouseholdFactExtractor._finalize_member_employment_status(mem)
            from app.domain.matching.policy_conditions import apply_household_medicare, reconcile_household_hukou
            hukou_q = reconcile_household_hukou(eligibility_facts)
            if hukou_q and hukou_q not in fact_questions:
                fact_questions.append(hukou_q)
            apply_household_medicare(
                eligibility_facts.get("members") or [],
                extracted_facts.get("raw_history") or ([raw_text] if raw_text else []),
                eligibility_facts.get("household_size"),
            )
    elif should_call and not use_chat_extract:
        chat_extract_status = "DISABLED"

    if clues.get("ambiguous_identities"):
        amb_disp = "、".join(i.split("(")[0].split("/")[0] for i in clues["ambiguous_identities"])
        q = f"原文提到待核实身份（{amb_disp}），请核实具体认定情况。"
        if q not in fact_questions:
            fact_questions.append(q)

    prev_cats = list(extracted_facts.get("need_categories") or [])
    need_categories = list(dict.fromkeys([
        *prev_cats,
        *_derive_categories_from_facts(eligibility_facts),
        *(clues.get("uncertain_needs") or []),
    ]))
    extracted_facts["need_categories"] = need_categories
    extracted_facts["retrieval_clues"] = clues
    extracted_facts["evidence_map"] = evidence_map
    if llm_merged or need_categories != prev_cats or not extracted_facts.get("summary_text"):
        extracted_facts["summary_text"] = HouseholdFactExtractor.format_facts_summary({
            **eligibility_facts,
            "need_categories": need_categories,
            "survey_profile": eligibility_facts.get("survey_profile"),
        })
    survey_prof = eligibility_facts.get("survey_profile")
    archive_only_text = (
        extracted_facts["raw_history"][0]
        if extracted_facts.get("raw_history")
        else raw_text
    )
    query_parts = [
        archive_only_text,
        extracted_facts["summary_text"],
        " ".join(need_categories),
        " ".join(clues.get("query_terms") or []),
        " ".join((survey_prof or {}).get("retrieval_keywords") or []),
    ]
    query_text = " ".join(p for p in query_parts if p).strip()
    trace = {
        "chat_extract_status": chat_extract_status,
        "chat_extract_triggers": trigger_reasons,
        "chat_extract_ms": round(chat_extract_ms, 1),
        "ambiguous_identities": list(clues.get("ambiguous_identities") or []),
        "conflicts_count": len(clues.get("conflicts") or []),
    }
    return extracted_facts, eligibility_facts, fact_questions, query_text, trace


async def evaluate_family_recommendations(
    db: Optional[AsyncSession],
    *,
    search_facts: dict[str, Any],
    eligibility_facts: dict[str, Any],
    raw_query_text: str,
    raw_segment: str,
    fact_questions: Optional[list[str]] = None,
    focus_measure_id: Optional[str] = None,
    progress: Optional[Callable[[str], None]] = None,
    snapshot: Optional[dict[str, Any]] = None,
    allow_online_rerank: bool = True,
    use_online_embedding: Optional[bool] = None,
    use_online_rerank: Optional[bool] = None,
    use_clause_verify: Optional[bool] = None,
    query_embedding: Optional[list[float]] = None,
    query_embeddings: Optional[list[list[float]]] = None,
    precomputed_embedding_status: Optional[str] = None,
    retrieval_mode: str = "hybrid",
    budget: Optional[ExecutionBudget] = None,
    explicit_matcher: Callable[[str, str], bool] = explicit_policy_reference,
    include_unverified_leads: bool = True,
    extract_status: str = "",
    pre_rerank_hook: Optional[Callable[[], Any]] = None,
    defer_rerank_cleanup: bool = False,
    rerank_coalescer: Optional[Any] = None,
) -> dict[str, Any]:
    """Run forward vector + keyword + rule retrieval, deterministic qualification, and post-qualification rerank.

    单户端到端评估：三路召回 → 确定性资格核验与业务守卫 → 条款证据复核 → 后置重排，返回推荐项、政策线索与流水线追踪。
    """
    t_eval_start = perf_counter()
    raw_ambiguous = list((search_facts.get("retrieval_clues") or {}).get("ambiguous_identities") or [])
    aid_ctx = resolve_household_aid_context(eligibility_facts, raw_segment, raw_ambiguous)
    fam_has_difficulty = aid_ctx.has_difficulty
    fam_confirmed_normal = aid_ctx.is_confirmed_normal
    is_aid_target_household = aid_ctx.is_aid_target
    ambiguous_identities = aid_ctx.ambiguous_identities
    eval_facts = aid_ctx.eval_facts
    effective_identities = aid_ctx.effective_identities

    eff_use_emb = (
        use_online_embedding
        if use_online_embedding is not None
        else (bool(allow_online_rerank) and getattr(settings, "ENABLE_ONLINE_VECTOR_PRIMARY", True))
    )
    eff_use_rerank = (
        use_online_rerank
        if use_online_rerank is not None
        else bool(allow_online_rerank)
    )
    eff_use_clause_verify = (
        use_clause_verify
        if use_clause_verify is not None
        else getattr(settings, "ENABLE_LLM_CLAUSE_VERIFICATION", True)
    )

    t_ret_start = perf_counter()
    candidates, retrieval_meta = await HybridPolicyRetriever.retrieve_candidates(
        db,
        family_facts=search_facts,
        raw_query_text=raw_query_text,
        focus_measure_id=focus_measure_id,
        progress=progress,
        snapshot=snapshot,
        allow_online_rerank=eff_use_rerank,
        allow_online_embedding=eff_use_emb,
        query_embedding=query_embedding,
        query_embeddings=query_embeddings,
        precomputed_embedding_status=precomputed_embedding_status,
        qualification_facts=eval_facts,
        retrieval_mode=retrieval_mode,
        budget=budget,
    )
    retrieval_ms = (perf_counter() - t_ret_start) * 1000
    # 优先直接复用快照缓存的政策语义画像（0 次查库）；仅当快照未预加载时按需批量查库
    from app.domain.matching.policy_semantics import PROFILE_REVISION, causes_profiled_for, load_profile_map

    _snap_profiles = (snapshot or {}).get("profile_by_ver") if isinstance(snapshot, dict) else None
    if isinstance(_snap_profiles, dict):
        _profile_map = _snap_profiles
    else:
        _version_ids_set: list[str] = []
        for cand in candidates:
            for _ver in [cand, *(cand.get("regional_versions") or [])]:
                _vid = getattr(_ver.get("pmv"), "version_id", "")
                if _vid:
                    _version_ids_set.append(_vid)
        _version_ids = list(dict.fromkeys(_version_ids_set))
        _profile_map = await load_profile_map(db, version_ids=_version_ids) if db is not None and _version_ids else {}
    for cand in candidates:
        vid = getattr(cand.get("pmv"), "version_id", "")
        cand["_cause_profile"] = _profile_map.get(vid)
        for _rv in cand.get("regional_versions") or []:
            _rv["_cause_profile"] = _profile_map.get(getattr(_rv.get("pmv"), "version_id", ""))
    _profile_coverage = (
        sum(1 for c in candidates if c.get("_cause_profile")) / len(candidates)
        if candidates else 0.0
    )
    if isinstance(retrieval_meta, dict):
        embedding_status_used = retrieval_meta.get("embedding_status", "LOCAL")
        retrieval_stats = retrieval_meta.get("stats", {})
        index_key_used = retrieval_meta.get("index_key", "")
        catalog_rev_used = int(retrieval_meta.get("catalog_revision", 1) or 1)
    else:
        embedding_status_used = str(retrieval_meta or "OFFLINE")
        retrieval_stats = {}
        index_key_used = ""
        catalog_rev_used = 1

    if progress:
        progress("核验政策资格与地区版本")

    t_qual_start = perf_counter()
    exclusion_counts: dict[str, int] = {}
    exclusion_samples: list[dict[str, str]] = []

    def record_exclusion(reason_code: str, measure_id: str, title: str) -> None:
        """累计各排除原因的命中次数，并最多保留 20 条样本用于诊断追踪。"""
        exclusion_counts[reason_code] = exclusion_counts.get(reason_code, 0) + 1
        if len(exclusion_samples) < 20:
            exclusion_samples.append({
                "measure_id": measure_id,
                "title": (title or "")[:60],
                "reason": reason_code,
            })

    items_dto: list[dict[str, Any]] = []
    policy_leads: list[dict[str, Any]] = []
    review_candidates: list[dict[str, Any]] = []
    # 待核验自检缓存：measure_id -> 条件级明细（是否“家庭已有值却判未知”）
    pending_audit_by_measure: dict[str, list[dict[str, Any]]] = {}
    pending_questions_set: list[str] = list(fact_questions or [])
    seen_versions: set[str] = set()
    clues_map = search_facts.get("retrieval_clues") or {}
    intent_signals_set: set[str] = set(clues_map.get("intent_signals") or [])
    resolved_need_cats: set[str] = {
        str(rn.get("need_category") or "")
        for rn in (clues_map.get("resolved_needs") or [])
        if isinstance(rn, dict) and rn.get("need_category")
    }
    survey_profile = search_facts.get("survey_profile") or eligibility_facts.get("survey_profile")
    survey_active = SurveyOptimizer.is_active(survey_profile)
    fam_has_farming = assess_household_farming_facts(
        eligibility_facts, raw_segment, survey_profile=survey_profile
    )
    # 将问卷画像、耕地资源与务农事实同步到 eval_facts，确保下游对症判断与证据守卫能完整看到户情
    if survey_profile and not eval_facts.get("survey_profile"):
        eval_facts = {**eval_facts, "survey_profile": survey_profile}
    if isinstance(survey_profile, dict) and survey_profile.get("family_resources") and not eval_facts.get("family_resources"):
        eval_facts = {**eval_facts, "family_resources": dict(survey_profile["family_resources"])}
    if fam_has_farming:
        eval_facts = {**eval_facts, "_fam_has_farming": True}
    survey_directives = (survey_profile.get("directives") or {}) if survey_active and isinstance(survey_profile, dict) else {}
    willingness_deferred = False
    has_exact_planting = False
    has_exact_breeding = False
    if survey_active:
        # 先看检索阶段是否已有「精准种植/养殖」增补命中，后续通用增补据此让位，避免同类重复推荐
        has_exact_planting = any(
            c.get("survey_tag") == "SUPPLEMENT_PLANTING_EXACT"
            and (c["region_verdict"] == "TRUE" or not eligibility_facts.get("region"))
            for c in candidates
        )
        has_exact_breeding = any(
            c.get("survey_tag") == "SUPPLEMENT_BREEDING_EXACT"
            and (c["region_verdict"] == "TRUE" or not eligibility_facts.get("region"))
            for c in candidates
        )
    # 规则 2/3 硬性判定显式落位在评估主入口（确保审计可见且不可旁路）
    from app.domain.matching.aid_rules import (
        household_has_labor,
        household_is_unemployed,
        is_partial_labor_safeguard_household,
        is_whole_household_no_labor,
    )

    is_whole_no_labor = is_whole_household_no_labor(eligibility_facts)
    can_develop = household_has_labor(eligibility_facts) and (
        household_is_unemployed(eligibility_facts) or is_partial_labor_safeguard_household(eligibility_facts)
    )
    supplement_counts = {"PLANTING": 0, "BREEDING": 0, "SKILL": 0, "PUBLIC_JOB": 0, "OTHER_FUTURE": 0}
    survey_future_crops = list(dict.fromkeys([
        *(survey_directives.get("target_plant_subtypes") or []),
        *(survey_directives.get("expanded_plant_terms") or []),
        *(survey_directives.get("target_breed_subtypes") or []),
        *(survey_directives.get("expanded_breed_terms") or []),
        *(survey_directives.get("target_other_topics") or []),
    ]))
    demoted_count = 0

    for cand in candidates:
        if cand["pmv"].version_id in seen_versions:
            continue
        versions = []
        lead_versions = []
        review_versions = []
        approved_combinations = []
        for version in [cand, *cand["regional_versions"]]:
            pmv = version["pmv"]
            pm = version["pm"]
            prv = version["prv"]
            rule = version.get("qualification_rule", prv.rule_json if prv else {})
            if pmv.version_id in seen_versions:
                # 同一政策版本可能因待遇族合并被多个候选引用，这里按版本号去重确保只核验一次
                continue
            seen_versions.add(pmv.version_id)
            explicit = pm.measure_id == focus_measure_id or explicit_matcher(
                pm.canonical_name, raw_segment
            )
            # 点名咨询时不能复用检索阶段的快速判定结果，需按完整规则重新评估
            cached_eval = version.get("_cached_eval_res") if not explicit else None
            if cached_eval is not None:
                eval_res = {
                    **cached_eval,
                    "matched_reasons": list(cached_eval.get("matched_reasons") or []),
                    "missing_fields": list(cached_eval.get("missing_fields") or []),
                    "beneficiaries": list(cached_eval.get("beneficiaries") or []),
                }
            else:
                eval_res = DeterministicRuleEngine.evaluate_measure(
                    rule_json=rule,
                    approval_state=prv.status if prv else "PENDING_REVIEW",
                    family_facts=eval_facts,
                    ask_unrelated_disability=explicit,
                )
            # 普惠直享农机购置补贴、耕地地力保护补贴等已审核政策：
            # 当属地符合且家庭确有耕地/务农/种养事实时，具备明确业务依据，不得因规则仅含属地/泛化条件而误降为“政策规则待校核/参考”。
            if (
                eval_res["eligibility_status"] == "MATCHED_CONDITIONS"
                and version["region_verdict"] == "TRUE"
                and not has_substantive_evidence(eval_res)
                and prv
                and prv.status == "APPROVED"
            ):
                _direct_title_meta = f"{pm.canonical_name or ''} {pm.category_2 or ''} {pm.category_3 or ''}"
                _direct_gate = classify_policy_intent_gate(
                    pm.canonical_name or "", pm.category_1 or "", pmv.conditions_text or ""
                )
                _is_inclusive_agri = (
                    "普惠" in (pm.policy_attribute or "")
                    or any(w in (pmv.target_groups_text or "") for w in ("所有农户", "一般农户", "种粮农民", "农业生产经营", "农民"))
                )
                if _is_inclusive_agri and _direct_gate == "AGRI_EQUIPMENT" and fam_has_farming:
                    eval_res["matched_reasons"] = [
                        *eval_res["matched_reasons"],
                        "具备农业生产经营条件，符合农机/生产普惠直享范围",
                    ]
                elif _is_inclusive_agri and any(
                    w in _direct_title_meta for w in ("耕地地力", "耕地保护", "承包耕地")
                ) and (fam_has_farming or eval_facts.get("has_farmland")):
                    eval_res["matched_reasons"] = [
                        *eval_res["matched_reasons"],
                        "具备承包耕地及农业生产基础，符合普惠直享条件",
                    ]

            if eval_res["eligibility_status"] == "MATCHED_CONDITIONS" and (
                version["region_verdict"] != "TRUE"
                or not has_substantive_evidence(eval_res)
            ):
                # 规则判定通过但属地未确认或缺实质证据时降级为待核验，绝不直接当作已匹配项展示
                region_pending = version["region_verdict"] != "TRUE"
                # 待核验提示必须精确指向“真正缺的那一层”：
                # 家庭已给出区县、只是政策限定了乡镇时，不能再问“家庭所属的市或县”（已读清，属假核验）。
                scope_texts = [pmv.region_text] if pmv.region_text else (pmv.applicable_regions or [])
                policy_has_town_scope = any(
                    is_town_scope(part)
                    for scope_text in scope_texts
                    for part in SCOPE_SEPARATOR.split(str(scope_text or ""))
                    if part.strip()
                )
                region_missing_label = (
                    "家庭所在乡镇/街道（该政策仅适用指定乡镇）"
                    if policy_has_town_scope
                    else "家庭所属的市或县"
                )
                eval_res.update(
                    verdict="UNKNOWN",
                    eligibility_status="PENDING_FACTS" if region_pending else "POLICY_UNVERIFIED",
                    eligibility_label="待核验" if region_pending else "政策规则待校核",
                    missing_fields=[region_missing_label] if region_pending else ["校核原文中的具体适用条件"],
                    beneficiaries=[],
                )
            preliminary = eval_res
            if prv and prv.status != "APPROVED":
                # 规则未签发时用「假设已审核」再评估一次，仅用于判断候选价值，不能当作正式匹配结果
                preliminary = DeterministicRuleEngine.evaluate_measure(
                    rule_json=rule, approval_state="APPROVED", family_facts=eval_facts,
                    ask_unrelated_disability=explicit,
                )
            if (not explicit and preliminary["eligibility_status"] == "PENDING_FACTS"
                    and not preliminary["missing_fields"]):
                # 既无缺失字段又无法判定，说明规则本身不可执行，直接跳过避免产生无法追问的空线索
                continue
            # 过滤非执行类母文件/程序性办法、面向用人单位/经营主体补贴、无实质性帮扶行政条目及脏编号标题（实时分类与快照取更严）
            if not explicit:
                live_role = classify_policy_role(
                    pm.canonical_name,
                    pmv.target_groups_text or "",
                    pmv.content_text or "",
                )
                policy_role = (
                    live_role
                    if live_role != "ACTIONABLE_HOUSEHOLD"
                    else (version.get("policy_role") or rule.get("policy_role") or live_role)
                )
                if policy_role in ("REFERENCE_POLICY", "EMPLOYER_SIDE", "NON_SUBSTANTIVE_ADMIN"):
                    continue
                if re.match(r"^[\u4e00-\u9fa5]{1,4}\d+$", (pm.canonical_name or "").strip()):
                    continue

            identity_in_source = source_mentions_identity(
                pmv.conditions_text or "", effective_identities
            )
            ambiguous_lead_hit = bool(ambiguous_identities) and source_mentions_identity(
                f"{pm.canonical_name} {pmv.target_groups_text or ''} {pmv.conditions_text or ''}",
                ambiguous_identities,
            )
            lead_audience_ids = list(dict.fromkeys([*effective_identities, *(ambiguous_identities if eval_res["eligibility_status"] != "MATCHED_CONDITIONS" else [])]))
            # 仅在尚未匹配成功时把待核实身份纳入受众判断，避免把不确定身份当成已认定身份使用
            is_audience_restricted = not explicit and restricted_lead_audience(
                pm.canonical_name,
                lead_audience_ids,
                conditions=pmv.conditions_text or "",
                target_groups=pmv.target_groups_text or "",
                health_tags=eligibility_facts.get("health_tags") or [],
                has_difficulty=fam_has_difficulty,
                is_confirmed_normal=fam_confirmed_normal,
            )
            if is_audience_restricted:
                continue

            # 普通非困难家庭：若规则仅靠属地+年龄/普通劳动力匹配（无身份、无困难事实、无问卷增补），不主动推荐专项补贴
            only_generic_reasons = bool(eval_res.get("matched_reasons")) and all(
                any(
                    p in r
                    for p in (
                        "属地符合",
                        "年龄符合",
                        "劳动能力匹配",
                        "适用范围覆盖一般农户",
                        "帮扶对象身份符合",
                        "已参加城乡居民基本养老保险",
                    )
                )
                for r in eval_res["matched_reasons"]
            )

            # 问卷意愿干预：增补推荐项（种植/养殖/技能培训/公益性岗位）与弱化种植业
            is_survey_supplemented = False
            is_survey_demoted = False
            v_survey_tag = version.get("survey_tag")
            if survey_active and v_survey_tag is None:
                _, v_survey_tag = SurveyOptimizer.adjust_retrieval_score(
                    pm=pm,
                    pmv=pmv,
                    survey_profile=survey_profile,
                    family_facts=eligibility_facts,
                )

            if (
                survey_active
                and not explicit
                and v_survey_tag in ("DEMOTE_UNRELATED_PLANTING", "DEMOTE_UNRELATED_BREEDING")
            ):
                # 跨方向冲突抑制：农户意向调查明确仅愿养殖（无种植意向且档案无在种作物）时，不推荐无关农作物种植政策；
                # 反之仅愿种植（无养殖意向且档案无在养畜禽）时，不推荐无关养殖政策。
                record_exclusion(
                    "SURVEY_DIRECTION_CONFLICT",
                    pm.measure_id,
                    pm.canonical_name,
                )
                continue

            _norm_cat_pre = version.get("norm_category") if version.get("norm_category") is not None else normalize_category(pm.category_1)
            if (
                survey_active
                and v_survey_tag
                and v_survey_tag.startswith("SUPPLEMENT_")
                and not (is_whole_no_labor and _norm_cat_pre in DEVELOPMENT_CATEGORIES)
                and bool(version["source_ref_ids"])
                and (version["region_verdict"] == "TRUE" or not eligibility_facts.get("region"))
                # 若家庭无帮扶身份且政策属于倾斜性扶贫政策，不突破身份门槛强行增补
                and (
                    bool(effective_identities)
                    or "倾斜" not in (pm.policy_attribute or "")
                )
            ):
                supp_group = None
                if v_survey_tag == "SUPPLEMENT_PLANTING_EXACT" or (
                    v_survey_tag == "SUPPLEMENT_PLANTING_GENERAL" and not has_exact_planting
                ):
                    supp_group = "PLANTING"
                elif v_survey_tag == "SUPPLEMENT_BREEDING_EXACT" or (
                    v_survey_tag == "SUPPLEMENT_BREEDING_GENERAL" and not has_exact_breeding
                ):
                    supp_group = "BREEDING"
                elif v_survey_tag == "SUPPLEMENT_SKILL":
                    supp_group = "SKILL"
                elif v_survey_tag == "SUPPLEMENT_PUBLIC_JOB":
                    supp_group = "PUBLIC_JOB"
                elif v_survey_tag == "SUPPLEMENT_OTHER_FUTURE":
                    supp_group = "OTHER_FUTURE"

                # 当农户明确列出 3 个及以上具体品类（如鸡、鸭、鹅）时，按品类数放宽单向增补上限至 4 项
                supp_cap = 2
                if supp_group == "PLANTING":
                    supp_cap = min(4, max(2, len(survey_directives.get("target_plant_subtypes") or [])))
                elif supp_group == "BREEDING":
                    supp_cap = min(4, max(2, len(survey_directives.get("target_breed_subtypes") or [])))

                if supp_group and supplement_counts[supp_group] < supp_cap:
                    can_supplement = eval_res["eligibility_status"] == "MATCHED_CONDITIONS"
                    # 面向未来的种植/养殖/开放式产业意愿增补：
                    # 家庭当前档案尚未实际种养该作物/家畜时，规则引擎会在 has_industry_need / industry_crops 上判不符；
                    # 这里仅对未来种养意愿字段做受控探测重评，属地、身份、劳动能力、年龄、排他条款等硬条件依然严格由规则引擎把关！
                    if (
                        not can_supplement
                        and supp_group in ("PLANTING", "BREEDING", "OTHER_FUTURE")
                        and not is_whole_no_labor
                        and prv
                        and prv.status == "APPROVED"
                    ):
                        policy_crop_tags = (
                            extract_industry_crops(
                                pm.canonical_name or "",
                                pm.category_3 or "",
                                pmv.conditions_text or "",
                            )
                            if v_survey_tag in ("SUPPLEMENT_PLANTING_EXACT", "SUPPLEMENT_BREEDING_EXACT", "SUPPLEMENT_OTHER_FUTURE")
                            else []
                        )
                        probe_crops = list(dict.fromkeys([
                            *(eval_facts.get("industry_crops") or []),
                            *survey_future_crops,
                            *policy_crop_tags,
                            *([str(pm.category_3).strip()] if pm.category_3 and v_survey_tag.endswith("_EXACT") else []),
                        ]))
                        future_probe_facts = {
                            **eval_facts,
                            "has_industry_need": True,
                            "industry_crops": probe_crops,
                        }
                        future_eval = DeterministicRuleEngine.evaluate_measure(
                            rule_json=rule,
                            approval_state=prv.status,
                            family_facts=future_probe_facts,
                            ask_unrelated_disability=False,
                        )
                        if future_eval.get("eligibility_status") == "MATCHED_CONDITIONS":
                            # 把探测出的“存在农业种植/养殖”改写为清晰的未来意向表述，避免误导为当前已在种养
                            cleaned_future_reasons = [
                                r.replace("种养品种匹配", "意向三级品种匹配")
                                for r in (future_eval.get("matched_reasons") or [])
                                if "存在农业种植/养殖产业发展意愿或规模" not in r
                            ]
                            eval_res = {
                                **future_eval,
                                "matched_reasons": cleaned_future_reasons,
                            }
                            can_supplement = True

                    if can_supplement:
                        # 每个增补方向最多 2 条，防止问卷意愿把同类政策刷满整个推荐表
                        supp_reason = SurveyOptimizer.build_supplement_reason(
                            v_survey_tag, pm, survey_profile
                        )
                        prior_reasons = [
                            r for r in (eval_res.get("matched_reasons") or []) if r != supp_reason
                        ]
                        eval_res = {
                            **eval_res,
                            "matched_reasons": [supp_reason, *prior_reasons],
                        }
                        is_survey_supplemented = True

            if (
                survey_active
                and v_survey_tag == "DEMOTE_PLANTING"
                and not explicit
            ):
                is_survey_demoted = True

            # 规则待校核（未审批或规则不可执行）的政策不得纳入政策匹配推荐结果，仅保留在政策校核工作台待人工审阅
            if (not prv or prv.status != "APPROVED") or eval_res.get("eligibility_status") == "POLICY_UNVERIFIED":
                record_exclusion("POLICY_UNVERIFIED_EXCLUDED", pm.measure_id, pm.canonical_name)
                continue

            # 待核验自检（自动执行，无需手工跑脚本）：
            # 对判为待核验的政策拆到条件叶子，标记“家庭已有值却仍判未知”的字段，
            # 结果汇总到 pipeline_trace.verification_audit，并在这里按 measure 暂存。
            if eval_res.get("eligibility_status") == "PENDING_FACTS":
                pending_audit_by_measure[pm.measure_id] = audit_pending_rule(rule or {}, eval_facts)

            bucket = classify_policy_result(
                eval_res,
                related=version["related"],
                explicit=explicit,
                has_source=bool(version["source_ref_ids"]),
                preliminary=preliminary,
                identity_in_source=identity_in_source,
                ambiguous_lead=ambiguous_lead_hit,
            )
            guard_outcome = evaluate_policy_business_guards(
                bucket=bucket,
                pm=pm,
                pmv=pmv,
                rule=rule,
                version=version,
                eval_res=eval_res,
                preliminary=preliminary,
                ctx=aid_ctx,
                eligibility_facts=eligibility_facts,
                search_facts=search_facts,
                raw_segment=raw_segment,
                explicit=explicit,
                is_survey_supplemented=is_survey_supplemented,
                only_generic_reasons=only_generic_reasons,
                fam_has_farming=fam_has_farming,
                survey_active=survey_active,
                survey_directives=survey_directives,
                intent_signals_set=intent_signals_set,
                resolved_need_cats=resolved_need_cats,
            )
            bucket = guard_outcome.bucket
            eval_res = guard_outcome.eval_res
            needs_clause_review = guard_outcome.needs_clause_review
            semantic_intent_hit = guard_outcome.semantic_intent_hit
            review_reason = guard_outcome.review_reason
            default_question = guard_outcome.default_question
            if guard_outcome.willingness_deferred:
                willingness_deferred = True
            if not bucket:
                continue
            # 规则 3：整户无劳动力不安排开发式帮扶（硬过滤，先于规则 2 提权）
            _norm_cat = version.get("norm_category") if version.get("norm_category") is not None else normalize_category(pm.category_1)
            if _norm_cat is None:
                record_exclusion("CATEGORY_UNCLASSIFIED", pm.measure_id, pm.canonical_name)
            elif is_whole_no_labor and _norm_cat in DEVELOPMENT_CATEGORIES:
                record_exclusion("RULE3_NO_DEVELOPMENT", pm.measure_id, pm.canonical_name)
                continue
            if bucket == "policy_leads" and not include_unverified_leads:
                # 调用方明确只要已核验措施时，待核实线索整条丢弃，避免污染推荐表
                continue
            if bucket == "items" and prv and prv.status == "APPROVED":
                approved_combinations.append((pm.measure_id, rule.get("combination") or {}))

            if bucket == "items" and is_survey_supplemented:
                if v_survey_tag.startswith("SUPPLEMENT_PLANTING"):
                    supplement_counts["PLANTING"] += 1
                elif v_survey_tag.startswith("SUPPLEMENT_BREEDING"):
                    supplement_counts["BREEDING"] += 1
                elif v_survey_tag == "SUPPLEMENT_SKILL":
                    supplement_counts["SKILL"] += 1
                elif v_survey_tag == "SUPPLEMENT_PUBLIC_JOB":
                    supplement_counts["PUBLIC_JOB"] += 1
                elif v_survey_tag == "SUPPLEMENT_OTHER_FUTURE":
                    supplement_counts["OTHER_FUTURE"] += 1

            if bucket == "items" and is_survey_demoted:
                # 仅对已入正式推荐项的种植类政策降权；待核实线索不加降权说明，避免误导
                demoted_reason = "[发展意愿弱化] 调研意向为创业/外出务工，弱化种植业推荐优先级并后置"
                if demoted_reason not in eval_res["matched_reasons"]:
                    eval_res = {
                        **eval_res,
                        "matched_reasons": [*eval_res["matched_reasons"], demoted_reason],
                    }
                demoted_count += 1

            amount_spec = pmv.amount_spec or {}
            amount = format_policy_amount(amount_spec)

            clean_canonical = re.sub(r"[\r\n]+", "", str(pm.canonical_name or "")).strip()
            cat_path = (
                list(version.get("category_path") or [])
                or extract_policy_category_path(pm, pmv)
            )
            deep_sub_nodes = [
                n for n in cat_path[1:]
                if n and n not in ("无", "其他", "通用") and n not in clean_canonical
            ]
            # 去掉被后续节点包含的冗余中间词（如 其他-公益性岗位补贴 > 公益性岗位补贴），保留精准逐级后缀
            compact_sub_nodes: list[str] = []
            for idx_n, node_n in enumerate(deep_sub_nodes):
                if any(node_n in other_n or other_n in node_n for other_n in deep_sub_nodes[idx_n + 1:]):
                    continue
                compact_sub_nodes.append(node_n)
            display_title = clean_canonical
            if (
                compact_sub_nodes
                and (
                    (survey_active and is_survey_supplemented)
                    or pm.category_1 == "产业帮扶"
                    or len(cat_path) >= 4
                )
            ):
                # 名称过于笼统、产业类或含四/五级细分的政策补上逐级分类路径，直达最细分类层级
                display_title = f"{clean_canonical}（{'·'.join(compact_sub_nodes)}）"

            # 计算多维优先级分层：0=核心刚需/意愿增补直接命中，1=身份倾斜命中，2=其他普惠
            reasons_joined = " ".join(eval_res["matched_reasons"])
            if (
                is_survey_supplemented
                or any(
                    k in reasons_joined
                    for k in ("健康状况匹配", "就读学段匹配", "存在患病就医", "存在农村住房安全", "特定受众符合", "种养品种匹配", "风险类型契合")
                )
            ):
                priority_tier = 0
            elif "身份符合" in reasons_joined or "倾斜" in (pm.policy_attribute or ""):
                priority_tier = 1
            else:
                priority_tier = 2

            # 规则 2：有劳动力未就业时，开发式四类提权，但不改变资格判定
            if can_develop and _norm_cat in DEVELOPMENT_CATEGORIES:
                priority_tier = max(0, priority_tier - 1)

            # 开发式四类受益人收口：剔除无/丧失劳动力、未满16周岁未成年人及未成年在校生；
            # 若过滤后已无合法劳动力受益人，则直接丢弃该政策，绝不挂到儿童/无劳动力老人名下
            if _norm_cat in DEVELOPMENT_CATEGORIES and eval_res.get("beneficiaries"):
                filtered_bens = filter_development_beneficiaries(
                    eval_res["beneficiaries"],
                    eligibility_facts.get("members") or [],
                    pm.canonical_name or "",
                )
                if not filtered_bens:
                    continue
                eval_res = {
                    **eval_res,
                    "beneficiaries": filtered_bens,
                }

            # 推荐表精简摘要：仅保留补助标准与符合对象（系统内部与外部接口统一口径，不使用“福利”等口语词汇）
            # 注：整户归一化放在 3.55（条款核验之后）执行，避免阻断条款核验为户级医疗政策回填具体患病受益人
            _ben_names = list(dict.fromkeys(
                str(b.get("role_name") or "").strip()
                for b in (eval_res.get("beneficiaries") or [])
                if isinstance(b, dict) and str(b.get("role_name") or "").strip()
            ))
            _ben_label = "、".join(_ben_names) if _ben_names else "整户"
            _concise_amt = (amount or "").strip() if bucket == "items" else ""
            _concise_amt = re.sub(r"^(?:原表|补助|补贴|资助|发放|保障)?标准[：:]\s*", "", _concise_amt)
            _concise_amt = re.sub(r"元/元", "元", _concise_amt)
            _concise_amt = re.sub(r"元元+", "元", _concise_amt).strip()
            short_parts: list[str] = []
            if _concise_amt and _concise_amt not in ("查看原文标准", "查阅政策原文"):
                _amt_text = _concise_amt if _concise_amt.startswith("补助") else f"补助{_concise_amt}"
                short_parts.append(_amt_text)
            short_parts.append(f"符合对象：{_ben_label}")

            is_willingness_assisted = bool(
                is_survey_supplemented
                or (
                    survey_active
                    and bucket == "items"
                    and v_survey_tag in (
                        "AUX_MICRO_LOAN",
                        "AUX_ENTREPRENEURSHIP",
                        "AUX_WORK_NEARBY",
                        "AUX_WORK_IN_PROVINCE",
                        "AUX_WORK_OUT_PROVINCE",
                    )
                )
            )
            if is_willingness_assisted and not is_survey_supplemented:
                will_reason = (
                    "[未来发展意愿辅助] 依据农户意向调查登记信息，辅助推荐面向未来发展的帮扶政策"
                )
                if will_reason not in eval_res["matched_reasons"]:
                    eval_res = {
                        **eval_res,
                        "matched_reasons": [will_reason, *eval_res["matched_reasons"]],
                    }
            willingness_tag = (
                "意向辅助"
                if is_willingness_assisted
                else ("意向低优先" if is_survey_demoted else None)
            )

            is_prov = is_province_scope([pmv.region_text] if pmv.region_text else (pmv.applicable_regions or []))
            target_bucket_list = (
                versions if bucket == "items" else (lead_versions if bucket == "policy_leads" else review_versions)
            )
            target_bucket_list.append(
                {
                    "measure_id": pm.measure_id,
                    "policy_version_id": pmv.version_id,
                    "category_primary": _norm_cat or UNCLASSIFIED_LABEL,
                    "category_secondary": pm.category_2,
                    "category_tertiary": pm.category_3,
                    "category_path": cat_path,
                    "measure_title": display_title,
                    "short_summary": " ｜ ".join(short_parts),
                    "region_text": pmv.region_text,
                    "policy_attribute": pm.policy_attribute,
                    "eligibility_status": eval_res["eligibility_status"],
                    "eligibility_label": eval_res["eligibility_label"],
                    "missing_fields": eval_res["missing_fields"],
                    "matched_reasons": eval_res["matched_reasons"] or preliminary.get("matched_reasons") or [f"属地符合（{pmv.region_text}）"],
                    "beneficiaries": eval_res.get("beneficiaries", []),
                    "rule_version_id": prv.rule_version_id if prv else None,
                    "amount_display": amount if bucket == "items" else "查看原文标准",
                    "source_ref_ids": version["source_ref_ids"],
                    "source_documents": list(version.get("source_documents") or []),
                    "retrieval_sources": list(version.get("retrieval_sources") or []),
                    "recommended_action": "点击查看原件溯源与核验条件",
                    "implement_department": str((pmv.workflow_spec or {}).get("implement_department") or ""),
                    "willingness_assisted": is_willingness_assisted,
                    "willingness_tag": willingness_tag,
                    "_conditions_text": pmv.conditions_text or "",
                    "_target_groups_text": pmv.target_groups_text or "",
                    "_amount_text": amount,
                    "_survey_supplemented": is_survey_supplemented,
                    "_survey_demoted": is_survey_demoted,
                    "_is_province": is_prov,
                    "_priority_tier": priority_tier,
                    "_final_score": float(version.get("final_score", version.get("rrf_hybrid_score", 0.0))),
                    "_explicit": explicit,
                    "_needs_clause_review": needs_clause_review,
                    "_semantic_intent_hit": semantic_intent_hit,
                    "_review_reason": review_reason,
                    "_default_question": default_question,
                    "_rule_verdict": eval_res.get("verdict", "UNKNOWN"),
                    "_rule_approved": bool(prv and prv.status == "APPROVED"),
                    "_region_verdict": version.get("region_verdict"),
                    "_cause_profile": _profile_map.get(pmv.version_id),
                }
            )
            if not bucket:
                record_exclusion(eval_res.get("eligibility_status", "NOT_MATCHED"), pm.measure_id, pm.canonical_name)
        confirmed_measures = {version["measure_id"] for version in versions}
        if review_versions:
            review_versions.sort(
                key=lambda v: (
                    v.get("_is_province", False),
                    -v.get("_final_score", 0.0),
                )
            )
            rc_head = review_versions[0]
            if rc_head["measure_id"] not in confirmed_measures:
                review_candidates.append(rc_head)
        if versions:
            lead_versions = [lead for lead in lead_versions if lead.get("_explicit")]
        else:
            lead_versions = [lead for lead in lead_versions if lead["measure_id"] not in confirmed_measures]
        if lead_versions:
            lead_versions.sort(
                key=lambda v: (
                    v["eligibility_status"] != "PENDING_FACTS",
                    v.get("_is_province", False),
                    -v.get("_final_score", 0.0),
                )
            )
            lead = lead_versions[0]
            if len(lead_versions) > 1:
                dedup_lv = []
                seen_lv = {(lead["region_text"], lead["measure_title"])}
                for lv in lead_versions[1:]:
                    sig = (lv["region_text"], lv["measure_title"])
                    if sig not in seen_lv:
                        seen_lv.add(sig)
                        dedup_lv.append(lv)
                if dedup_lv:
                    _annotate_regional_differences(lead, dedup_lv)
                    for lv in dedup_lv:
                        _strip_internal_keys(lv)
                    lead["regional_versions"] = dedup_lv
            policy_leads.append(lead)
        if not versions:
            continue
        # 省县多级归并排序：符合条件优先 -> 县/区级优先于省级 -> 优先级分层 -> 检索综合分
        versions.sort(
            key=lambda v: (
                v["eligibility_status"] != "MATCHED_CONDITIONS",
                v.get("_is_province", False),
                v.get("_priority_tier", 2),
                -v.get("_final_score", 0.0),
            )
        )
        item = versions[0]
        if len(versions) > 1:
            dedup_rv = []
            seen_rv = {(item["region_text"], item["measure_title"])}
            for rv in versions[1:]:
                sig = (rv["region_text"], rv["measure_title"])
                if sig not in seen_rv:
                    seen_rv.add(sig)
                    dedup_rv.append(rv)
            if dedup_rv:
                diff_notice = _annotate_regional_differences(item, dedup_rv)
                for rv in dedup_rv:
                    _strip_internal_keys(rv)
                item["regional_versions"] = dedup_rv
                compared_ids = {version["measure_id"] for version in versions}
                confirmed_limit = any(
                    (compared_ids - {measure_id}).intersection(combination.get("mutex_measure_ids") or [])
                    for measure_id, combination in approved_combinations
                )
                item["combination_notice"] = (
                    "已审核规则标记这些版本存在互斥关系，请按适用对象和补助周期选择。"
                    if confirmed_limit
                    else (diff_notice or "已优先展示本县区执行标准，其他省/市级或分档版本已折叠至多级对照，申报前请核实当地标准及是否可重复享受。")
                )
        items_dto.append(item)

    # 互斥档次裁决（如特困一/二/三类区域、全自理/失能、义务教育寄宿/非寄宿）
    mutex_folded_items: list[dict[str, Any]] = []
    mutex_buckets: dict[str, list[dict[str, Any]]] = {}
    for item in items_dto:
        mg = detect_mutex_group(item["measure_title"])
        if mg:
            mutex_buckets.setdefault(mg[0], []).append(item)
        else:
            mutex_folded_items.append(item)
    for group_name, group_items in mutex_buckets.items():
        group_items.sort(
            key=lambda v: (
                v.get("_is_province", False),
                v.get("_priority_tier", 2),
                -v.get("_final_score", 0.0),
            )
        )
        primary = group_items[0]
        if len(group_items) > 1:
            siblings = list(primary.get("regional_versions") or [])
            for sib in group_items[1:]:
                _annotate_regional_differences(primary, [sib])
                _strip_internal_keys(sib)
                siblings.append(sib)
            primary["regional_versions"] = siblings
            primary["combination_notice"] = f"同属「{group_name}」互斥分档，已折叠其余档次供核对，实际按户情仅享受其中一档。"
        mutex_folded_items.append(primary)
    items_dto = mutex_folded_items
    qualification_ms = (perf_counter() - t_qual_start) * 1000

    # 3.5 主模型政策条款逐条证据核验：核对重点候选与词表待复核措施，对齐家庭原文与政策条款依据，缺条件时只提一个具体问题
    if progress:
        progress("逐条核对家庭事实与政策原文依据")
    clause_verify_status, clause_verify_ms, clause_verify_stats = await verify_candidates_with_llm(
        db,
        search_facts=search_facts,
        eligibility_facts=eligibility_facts,
        raw_segment=raw_segment,
        items_dto=items_dto,
        policy_leads=policy_leads,
        review_candidates=review_candidates,
        profiles=(snapshot or {}).get("profiles"),
        budget=budget,
        enabled=eff_use_clause_verify,
        extract_status=extract_status,
    )
    # 3.55 统一收敛受益对象（全员符合一律归一为「整户」）并去重精简匹配依据（消除重复 [成员名] 前缀堆砌）
    _hh_members_for_norm = eligibility_facts.get("members") or []
    _hh_size_for_norm = eligibility_facts.get("household_size")
    for _row in [*items_dto, *policy_leads]:
        _nb, _is_wh = normalize_whole_household_beneficiaries(
            _row.get("beneficiaries"),
            _hh_members_for_norm,
            household_size=_hh_size_for_norm,
        )
        _row["beneficiaries"] = _nb
        _row["matched_reasons"] = consolidate_matched_reasons(
            _row.get("matched_reasons"),
            _nb,
            is_whole_household=_is_wh,
        )
        _ben_lbl = "整户" if _is_wh else "、".join(
            dict.fromkeys(str(b.get("role_name") or "").strip() for b in _nb if b.get("role_name"))
        ) or "整户"
        _cur_sum = str(_row.get("short_summary") or "")
        if "符合对象：" in _cur_sum:
            _row["short_summary"] = re.sub(r"符合对象：[^｜]+", f"符合对象：{_ben_lbl}", _cur_sum).strip()
        elif _cur_sum:
            _row["short_summary"] = f"{_cur_sum} ｜ 符合对象：{_ben_lbl}"
        else:
            _row["short_summary"] = f"符合对象：{_ben_lbl}"

    # 3.6 在线对症判断：让模型逐条判断"这条政策对本案是否对症"
    from app.domain.matching.policy_fit_judge import apply_fit_verdicts, judge_fit

    _fit_candidates = list(items_dto) + list(policy_leads)
    _fit_judgements: dict[str, dict[str, Any]] = {}
    _fit_status = "SKIPPED_NO_CANDIDATE"
    _fit_ms = 0.0
    if _fit_candidates and getattr(settings, "ENABLE_LLM_FIT_JUDGE", True):
        if progress:
            progress("研判推荐政策与本户困难的对症程度")
        _fit_judgements, _fit_status, _fit_ms = await judge_fit(
            db,
            eligibility_facts=eval_facts,
            candidates=_fit_candidates,
            profiles=(snapshot or {}).get("profiles"),
            budget=budget,
            enabled=True,
        )
        _fit_stats = apply_fit_verdicts(
            items_dto=items_dto,
            policy_leads=policy_leads,
            judgements=_fit_judgements,
            eligibility_facts=eval_facts,
        )
    else:
        _fit_stats = {"promoted": 0, "kept": 0, "demoted_to_leads": 0, "missing": 0}
    # 严格收口推荐表线索：不对症（SEMANTIC_MISFIT）与规则待校核（POLICY_UNVERIFIED）均不进入面向用户的推荐表，
    # 仅保留真正“缺家庭信息待现场核实”的 PENDING_FACTS 条目，并在 exclusion_counts 中留痕审计。
    kept_leads: list[dict[str, Any]] = []
    for _ld in policy_leads:
        _st = _ld.get("eligibility_status")
        if _st == "SEMANTIC_MISFIT" or (_ld.get("fit_verdict") or _ld.get("_fit")) == "MISFIT":
            record_exclusion(
                "SEMANTIC_MISFIT_EXCLUDED",
                str(_ld.get("measure_id") or ""),
                str(_ld.get("measure_title") or ""),
            )
            continue
        if _st == "POLICY_UNVERIFIED":
            record_exclusion(
                "POLICY_UNVERIFIED_EXCLUDED",
                str(_ld.get("measure_id") or ""),
                str(_ld.get("measure_title") or ""),
            )
            continue
        kept_leads.append(_ld)
    policy_leads[:] = kept_leads
    if not include_unverified_leads:
        policy_leads.clear()

    # 4. 重排后置：在核验与业务守卫之后，由重排模型优化通过核验措施的展示优先级（核心刚需锁顶不跌出）
    if pre_rerank_hook is not None:
        maybe_hook = pre_rerank_hook()
        if asyncio.iscoroutine(maybe_hook):
            await maybe_hook
    if progress:
        progress("优化推荐优先级顺序")
    if rerank_coalescer is not None and eff_use_rerank:
        # 跨户合并重排：把本户的重排请求交给批次级合并器，与同期其他户一起提交。
        reranker_mode_used, rerank_ms = await _coalesced_rerank(
            rerank_coalescer,
            items_dto=items_dto,
            policy_leads=policy_leads,
            raw_query_text=raw_query_text,
            summary_text=search_facts.get("summary_text", ""),
        )
    else:
        reranker_mode_used, rerank_ms = await _post_qualification_rerank(
            db,
            items_dto=items_dto,
            policy_leads=policy_leads,
            raw_query_text=raw_query_text,
            summary_text=search_facts.get("summary_text", ""),
            profiles=(snapshot or {}).get("profiles"),
            budget=budget,
            enabled=eff_use_rerank,
        )

    # 规则 1/2/3 覆盖检查（基于对症判断后的最终结果）
    from app.domain.matching.aid_rules import detect_coverage_gaps
    from app.domain.matching.poverty_causes import normalize_poverty_cause_list

    candidates_by_category: dict[str, int] = {}
    _cause_profiles_map: dict[str, list[dict[str, Any]]] = {}
    for _cand in candidates:
        _c_cat = normalize_category(getattr(_cand.get("pm"), "category_1", None))
        if _c_cat:
            candidates_by_category[_c_cat] = candidates_by_category.get(_c_cat, 0) + 1
        _profile = _cand.get("_cause_profile")
        if not _profile:
            continue
        for _cause in normalize_poverty_cause_list(eligibility_facts.get("poverty_causes") or []):
            if causes_profiled_for(_profile, _cause):
                _cause_profiles_map.setdefault(_cause, []).append({
                    "measure_id": getattr(_cand.get("pm"), "measure_id", ""),
                    "category_primary": getattr(_cand.get("pm"), "category_1", ""),
                })
    coverage_gaps = detect_coverage_gaps(
        facts=eligibility_facts,
        items=items_dto,
        leads=policy_leads,
        candidates_by_category=candidates_by_category,
        cause_profiles=_cause_profiles_map,
    )

    items_dto.sort(
        key=lambda item: (
            bool(item.get("_survey_demoted", False)),
            item["eligibility_status"] != "MATCHED_CONDITIONS",
            (item.get("_priority_tier", 2) != 0) if item.get("_rerank_applied") else item.get("_priority_tier", 2),
            False if item.get("_rerank_applied") else bool(item.get("_is_province", False)),
            -float(item.get("_final_score", 0.0)),
        )
    )
    policy_leads.sort(
        key=lambda item: (
            not (
                item["measure_id"] == focus_measure_id
                or explicit_matcher(item["measure_title"], raw_segment)
            ),
            item["eligibility_status"] != "PENDING_FACTS",
            -float(item.get("_final_score", 0.0)),
        )
    )
    if is_aid_target_household:
        # 困难帮扶户内部默认按监测口径参与匹配，清理冗余的监测对象/困难身份核实提示
        for _row in items_dto + policy_leads:
            _mf = [
                f for f in (_row.get("missing_fields") or [])
                if not _MONITOR_VERIFY_RE.search(str(f))
            ]
            _row["missing_fields"] = _mf
        pending_questions_set = [
            q for q in pending_questions_set
            if not _MONITOR_VERIFY_RE.search(str(q))
        ]
    # 二次事实去假核验扫尾：若某条待核验提示在家庭/成员客观事实中已明确证实（如0岁即属新生儿、已明示学段/医保/属地等），一律剔除
    for _row in items_dto + policy_leads:
        if _row.get("missing_fields"):
            _row["missing_fields"] = [
                f for f in _row["missing_fields"]
                if not is_already_known_verification_question(str(f), eval_facts, _row.get("beneficiaries"))
            ]
    pending_questions_set = [
        q for q in pending_questions_set
        if not is_already_known_verification_question(str(q), eval_facts)
    ]
    # 校准待核验对象与核验信息：户内已有成员享受同政策/同待遇族则不再冗余待核验，个人级精确落到具体候选成员并补齐核验口径与标准
    policy_leads = calibrate_pending_verification_leads(
        items_dto=items_dto,
        policy_leads=policy_leads,
        members=eligibility_facts.get("members") or [],
        focus_measure_id=focus_measure_id,
    )
    if not defer_rerank_cleanup:
        # 最终输出清理：除折叠版本用到的排序键外，还要清掉重排/条款核验/规则判定等内部痕迹
        _FINAL_CLEAN_KEYS = _INTERNAL_ROW_KEYS + (
            "_rerank_score", "_rerank_applied", "_survey_supplemented",
            "_needs_clause_review", "_semantic_intent_hit", "_review_reason", "_default_question",
            "_rule_verdict", "_rule_approved", "_region_verdict",
        )
        for item in items_dto + policy_leads:
            _strip_internal_keys(item, _FINAL_CLEAN_KEYS)

    if survey_active and survey_profile:
        surviving_willingness = sum(1 for it in items_dto if it.get("willingness_assisted"))
        logger.info(
            "matching.survey_applied members=%d household_score=%.1f level=%s supplemented=%d demoted=%d",
            len(survey_profile.get("member_surveys") or []),
            float(survey_profile.get("household_total_score") or 0.0),
            survey_profile.get("household_willingness_level") or "-",
            surviving_willingness,
            demoted_count,
        )
    for item in policy_leads:
        if item["eligibility_status"] == "PENDING_FACTS":
            pending_questions_set.extend(item["missing_fields"])
    pending_questions_set = list(dict.fromkeys(pending_questions_set))

    # ---- 待核验自检汇总：只统计最终仍处于 PENDING_FACTS 的条目 ----
    verification_audit: dict[str, Any] = {
        "pending_policies": 0,
        "fake_field_count": 0,
        "fake_samples": [],
    }
    for row in [*items_dto, *policy_leads]:
        if row.get("eligibility_status") != "PENDING_FACTS":
            continue
        audited = pending_audit_by_measure.get(str(row.get("measure_id") or "")) or []
        verification_audit["pending_policies"] += 1
        fake_fields = sorted({str(d.get("field")) for d in audited if d.get("has_value")})
        if fake_fields:
            verification_audit["fake_field_count"] += len(fake_fields)
            if len(verification_audit["fake_samples"]) < 5:
                verification_audit["fake_samples"].append({
                    "measure_id": row.get("measure_id"),
                    "measure_title": row.get("measure_title"),
                    "fake_fields": fake_fields,
                })
    if verification_audit["fake_field_count"]:
        # 出现假核验说明代码没读清家庭信息，属于需要修代码的缺陷，必须留痕
        logger.warning(
            "verification_audit.fake_pending fields=%s samples=%s",
            verification_audit["fake_field_count"],
            verification_audit["fake_samples"][:2],
        )

    pipeline_trace = {
        "policy_profile_revision": PROFILE_REVISION,
        "profile_coverage": round(_profile_coverage, 3),
        "fit_judge_status": _fit_status,
        "fit_judge_stats": {
            **_fit_stats,
            "judged": len(_fit_judgements),
            "latency_ms": round(_fit_ms, 1),
        },
        "models_used": {
            "chat_fit_judge": _fit_status,
        },
        "embedding_status": embedding_status_used,
        "reranker_mode": reranker_mode_used,
        "clause_verify_status": clause_verify_status,
        "clause_verify_stats": clause_verify_stats,
        "embedding_index_key": index_key_used,
        "catalog_revision": catalog_rev_used,
        "retrieval_stats": retrieval_stats,
        "exclusion_counts": exclusion_counts,
        "exclusion_samples": exclusion_samples,
        "verification_audit": verification_audit,
        "stage_timings_ms": {
            "retrieval": round(retrieval_ms, 1),
            "qualification": round(qualification_ms, 1),
            "clause_verify": round(clause_verify_ms, 1),
            # 对症判断（规则 1 语义判定）耗时单独暴露：它是单户耗时最大的一块，
            # 此前被藏在 total_eval 里，导致优化无法量化验证。
            "fit_judge": round(float(_fit_ms or 0.0), 1),
            "rerank": round(rerank_ms, 1),
            "total_eval": round((perf_counter() - t_eval_start) * 1000, 1),
        },
    }
    # 输出前收敛资格状态，防止未知状态导致 DTO 校验失败（批量空表事故的兜底）
    _coerce_eligibility_statuses(items_dto, where="evaluate.items")
    _coerce_eligibility_statuses(policy_leads, where="evaluate.leads")
    # 再逐条按 DTO 校验，坏行单独丢弃：任何单条脏数据都不得让整户退化为空表
    items_dto = _drop_invalid_rows(items_dto, RecommendationItemDTO, where="evaluate.items")
    policy_leads = _drop_invalid_rows(policy_leads, RecommendationItemDTO, where="evaluate.leads")

    return {
        "items": items_dto,
        "policy_leads": policy_leads,
        "pending_questions": pending_questions_set,
        "reranker_mode": reranker_mode_used,
        "pipeline_trace": pipeline_trace,
        "coverage_gaps": [gap.as_dict() for gap in coverage_gaps],
    }


async def run_batch_recommendations(
    db: AsyncSession,
    body: BatchRecommendationRequest,
    *,
    use_chat_extract: Optional[bool] = None,
    use_online_embedding: Optional[bool] = None,
    use_online_rerank: Optional[bool] = None,
    use_chat_attribution: Optional[bool] = None,
    use_clause_verify: Optional[bool] = None,
    retrieval_mode: str = "hybrid",
    on_table_ready: Optional[Callable[[BatchFamilyRecommendationResult, int, int], Any]] = None,
    on_family_done: Optional[Callable[[BatchFamilyRecommendationResult, int, int], Any]] = None,
) -> BatchRecommendationResponse:
    """Unified stateless batch recommendation handler with 4-stage decoupled scheduling, micro-batched attribution & progressive table streaming.
    批量推荐统一入口：无状态、四阶段解耦调度，支持微批归因与逐户表格流式回调；同时负责并发信号量、预算与结果汇总。"""
    t_batch_start = perf_counter()
    req_id = body.request_id or f"BATCH_{uuid.uuid4().hex[:10].upper()}"
    batch_task_id = body.batch_task_id or f"TASK_{req_id}"
    families = _normalize_batch_families(body)
    scaled_budget_sec = max(
        float(settings.BATCH_REQUEST_BUDGET_SEC),
        min(300.0, 25.0 + len(families) * 6.0),
    )
    budget = ExecutionBudget(scaled_budget_sec)
    eff_chat_extract = settings.ENABLE_LLM_FACT_EXTRACTION if use_chat_extract is None else use_chat_extract
    eff_online_emb = settings.ENABLE_ONLINE_VECTOR_PRIMARY if use_online_embedding is None else use_online_embedding
    eff_online_rerank = settings.ENABLE_POST_QUALIFICATION_RERANK if use_online_rerank is None else use_online_rerank
    eff_chat_attr = settings.ENABLE_BATCH_CHAT_ATTRIBUTION if use_chat_attribution is None else use_chat_attribution
    eff_clause_verify = (
        (getattr(settings, "ENABLE_LLM_CLAUSE_VERIFICATION", True) and bool(eff_chat_extract))
        if use_clause_verify is None
        else use_clause_verify
    )

    if not families:
        return BatchRecommendationResponse(
            code=RESULT_CODE_INVALID_BATCH,
            status_label="EMPTY_HOUSEHOLD_BATCH",
            message="批量请求中 families 列表为空，无法生成推荐表。",
            request_id=req_id,
            batch_task_id=batch_task_id,
            total_families=0,
            matched_families=0,
            invalid_families=0,
            results=[],
        )
    if len(families) > body.batch_size_limit:
        return BatchRecommendationResponse(
            code=RESULT_CODE_INVALID_BATCH,
            status_label="BATCH_LIMIT_EXCEEDED",
            message=f"单次批量家庭数 {len(families)} 超出上限 {body.batch_size_limit}，请分批调用。",
            request_id=req_id,
            batch_task_id=batch_task_id,
            total_families=len(families),
            matched_families=0,
            invalid_families=0,
            results=[],
        )

    snapshot = await HybridPolicyRetriever.load_snapshot(db)
    profiles = snapshot.get("profiles") or {}
    catalog_rev = int(snapshot.get("catalog_revision", 1) or 1)
    emb_idx_key = str(snapshot.get("embedding_index_key") or "")
    results: list[BatchFamilyRecommendationResult] = []
    matched_count = 0
    invalid_count = 0

    # 批次级重排与嵌入合并器：把并发流水线里同期到达的多户重排/嵌入请求合并成单次批量模型调用，
    # 消除全局 50 户大栅栏（首户产出 ~35s -> ~6s），同时避免逐户零散 HTTP 往返。
    rerank_coalescer: Optional[RerankCoalescer] = None
    if eff_online_rerank and getattr(settings, "RERANK_COALESCE_ENABLED", True):
        rerank_coalescer = RerankCoalescer(db, profiles=profiles)
    embed_coalescer: Optional[EmbeddingCoalescer] = None

    try:
        if not snapshot["rows"]:
            for fam in families:
                results.append(
                    BatchFamilyRecommendationResult(
                        family_id=fam.family_id,
                        family_display_name=fam.family_name or fam.family_id,
                        status_code=RESULT_CODE_CATALOG_EMPTY,
                        status_label="POLICY_CATALOG_EMPTY",
                        message="当前政策资料库为空，请先导入政策文件。",
                    )
                )
            return BatchRecommendationResponse(
                code=RESULT_CODE_CATALOG_EMPTY,
                status_label="POLICY_CATALOG_EMPTY",
                message="当前政策资料库尚未导入任何政策文件，全部家庭返回空推荐表。",
                request_id=req_id,
                batch_task_id=batch_task_id,
                total_families=len(families),
                matched_families=0,
                invalid_families=len(families),
                catalog_revision=catalog_rev,
                results=results,
            )

        embed_enabled = bool(eff_online_emb and snapshot.get("vectors_by_chunk_id"))
        embed_disabled_st = "DISABLED" if not eff_online_emb else "INDEX_NOT_READY"
        embed_coalescer = EmbeddingCoalescer(
            db,
            profiles=profiles,
            budget=budget,
            enabled=embed_enabled,
            disabled_status=embed_disabled_st,
        )

        # 全流式逐户端到端管线（彻底消除 50 户全局大栅栏）：
        # 每户独立按序执行「规则预解析 → 模型深度理解 → 跨户合并嵌入 → 检索与核验 → 对症判断 → 合并重排 → 归因」，
        # 完结一户即刻推送 `on_family_done`，同时保持 6 个 Chat GPU 槽位满载且与其他阶段充分重叠。
        t_fact_start = perf_counter()
        results_by_idx: list[Optional[BatchFamilyRecommendationResult]] = [None] * len(families)
        tables_ready_count = 0
        completed_families = 0
        fact_stage_ms = 0.0

        async def _notify_table_ready(res_obj: BatchFamilyRecommendationResult) -> None:
            """通知外部“单户推荐表已就绪”，累加计数并回调 on_table_ready。"""
            nonlocal tables_ready_count
            tables_ready_count += 1
            if on_table_ready is not None:
                maybe = on_table_ready(res_obj, tables_ready_count, len(families))
                if asyncio.iscoroutine(maybe):
                    await maybe

        async def _notify_family_done(res_obj: BatchFamilyRecommendationResult) -> BatchFamilyRecommendationResult:
            """通知外部“单户处理完成”，累加计数并回调 on_family_done。"""
            nonlocal completed_families
            completed_families += 1
            if on_family_done is not None:
                maybe = on_family_done(res_obj, completed_families, len(families))
                if asyncio.iscoroutine(maybe):
                    await maybe
            return res_obj

        async def _prepare_single_family(idx: int, fam: BatchFamilyInput) -> dict[str, Any]:
            """在单户协程内完成规则解析与大模型深度理解，避免启动前阻塞等待全批 50 户解析完。"""
            t_prep0 = perf_counter()
            raw_text = _resolve_batch_raw_text(fam)
            extracted_facts, eligibility_facts, fact_questions, query_text = _build_batch_family_facts(fam)
            conflicts = detect_structured_text_conflicts(fam, eligibility_facts)
            trigger = needs_llm_fact_extraction(
                raw_text,
                structured_fam=fam,
                rule_extracted=extracted_facts,
                rule_admitted=eligibility_facts,
                conflicts=conflicts,
                data_tables=fam.data_tables,
            )
            extracted_facts, eligibility_facts, fact_questions, query_text, extract_trace = await apply_llm_fact_enrichment(
                db,
                fam=fam,
                raw_text=raw_text,
                extracted_facts=extracted_facts,
                eligibility_facts=eligibility_facts,
                fact_questions=fact_questions,
                profiles=profiles,
                budget=budget,
                use_chat_extract=eff_chat_extract,
                precomputed_conflicts=conflicts,
                precomputed_trigger=trigger,
                data_tables=fam.data_tables,
            )
            validation = validate_batch_household(
                family_id=fam.family_id,
                extracted_facts=extracted_facts,
                eligibility_facts=eligibility_facts,
            )
            return {
                "idx": idx,
                "fam": fam,
                "raw_text": raw_text,
                "extracted_facts": extracted_facts,
                "eligibility_facts": eligibility_facts,
                "fact_questions": fact_questions,
                "query_text": query_text,
                "extract_trace": extract_trace,
                "validation": validation,
                "fact_ms": (perf_counter() - t_prep0) * 1000,
            }

        # 在途户数上限高于 CHAT_CONCURRENCY（默认 12），使嵌入/检索/规则/重排与 6 槽位 Chat 推理完全重叠，
        # 避免某户做重排或检索时造成 Chat GPU 槽位空转；Chat 并发仍由 ModelScheduler 按真实槽位严格限流。
        pipeline_sem = asyncio.Semaphore(max(1, int(settings.PIPELINE_CONCURRENCY)))

        async def _run_family_core_unlocked(
            prep: dict[str, Any],
            q_vecs: list[list[float]],
            fam_emb_status: str,
        ) -> None:
            """在已拿到向量结果的条件下跑单户完整匹配核心：校验、召回、规则判定、核验与归因，并写入结果槽。"""
            fam: BatchFamilyInput = prep["fam"]
            validation = prep["validation"]
            if not validation["valid"]:
                inv_res = BatchFamilyRecommendationResult(
                    family_id=fam.family_id,
                    family_display_name=fam.family_name or fam.family_id,
                    status_code=validation["code"],
                    status_label=validation["error_code"],
                    message=validation["message"],
                    extracted_facts_summary="",
                    policy_count=0,
                    items=[],
                    policy_leads=[],
                    pending_questions=[],
                    pipeline_trace={
                        "batch_task_id": batch_task_id,
                        "request_id": req_id,
                        "catalog_revision": catalog_rev,
                        "models_used": {
                            "chat_extract": prep["extract_trace"]["chat_extract_status"],
                            "embedding": "SKIPPED_INVALID",
                            "reranker": "SKIPPED_INVALID",
                            "chat_attribution": "SKIPPED_INVALID",
                        },
                    },
                )
                results_by_idx[prep["idx"]] = inv_res
                await _notify_family_done(inv_res)
                return

            extracted_facts = prep["extracted_facts"]
            eval_out = await evaluate_family_recommendations(
                db,
                search_facts=extracted_facts,
                eligibility_facts=prep["eligibility_facts"],
                raw_query_text=prep["query_text"],
                raw_segment=prep["raw_text"],
                fact_questions=prep["fact_questions"],
                snapshot=snapshot,
                allow_online_rerank=eff_online_rerank,
                use_online_embedding=eff_online_emb,
                use_online_rerank=eff_online_rerank,
                use_clause_verify=eff_clause_verify,
                query_embedding=q_vecs[0] if q_vecs else None,
                query_embeddings=q_vecs,
                precomputed_embedding_status=fam_emb_status,
                retrieval_mode=retrieval_mode,
                budget=budget,
                include_unverified_leads=body.include_unverified_leads,
                extract_status=prep["extract_trace"]["chat_extract_status"],
                rerank_coalescer=rerank_coalescer,
            )

            table_source = list(eval_out["items"])
            if body.include_unverified_leads:
                table_source.extend(eval_out["policy_leads"])
            # 逐行构造并隔离异常：单行字段缺失（如缺 measure_title）只丢该行，
            # 不能让整张推荐表构造失败进而把整户降级为空表。
            recommendation_table: list[BatchRecommendationTableRow] = []
            for row in table_source:
                try:
                    recommendation_table.append(BatchRecommendationTableRow(
                        seq=len(recommendation_table) + 1,
                        family_id=fam.family_id,
                        category=row.get("category_primary") or UNCLASSIFIED_LABEL,
                        category_secondary=row.get("category_secondary"),
                        category_tertiary=row.get("category_tertiary"),
                        category_path=list(row.get("category_path") or []),
                        measure_id=row["measure_id"],
                        policy_version_id=row.get("policy_version_id"),
                        rule_version_id=row.get("rule_version_id"),
                        beneficiaries=row.get("beneficiaries", []),
                        measure_title=row["measure_title"],
                        short_summary=row.get("short_summary") or "",
                        region_text=row.get("region_text") or "",
                        amount_display=row.get("amount_display") or "",
                        policy_attribute=row.get("policy_attribute") or "",
                        eligibility_status=row["eligibility_status"],
                        eligibility_label=row["eligibility_label"],
                        reason=next(
                            (reason for reason in (row.get("matched_reasons") or []) if "属地符合" not in reason),
                            (row.get("matched_reasons") or [""])[0],
                        ),
                        matched_reasons=list(row.get("matched_reasons") or []),
                        missing_fields=list(row.get("missing_fields") or []),
                        verification_scope=row.get("verification_scope"),
                        verification_summary=row.get("verification_summary"),
                        implement_department=row.get("implement_department") or "",
                        semantic_reason=row.get("semantic_reason"),
                        fit_verdict=row.get("fit_verdict"),
                        fit_note=row.get("fit_note"),
                        willingness_assisted=bool(row.get("willingness_assisted")),
                        willingness_tag=row.get("willingness_tag"),
                        source_documents=list(row.get("source_documents") or []),
                        source_ref_ids=list(row.get("source_ref_ids") or []),
                    ))
                except Exception as exc:  # 单行构造失败：记录后跳过该行
                    logger.warning(
                        "recommendation.table_row_dropped family_id=%s measure=%s err=%s",
                        fam.family_id, row.get("measure_id"), type(exc).__name__,
                    )

            eval_trace = eval_out.get("pipeline_trace") or {}
            # 复用统一家庭上下文构造归因输入，避免重复执行困难判定与身份合并
            _elig_facts = prep["eligibility_facts"]
            _attr_ctx = resolve_household_aid_context(_elig_facts, prep["raw_text"])
            attr_household_facts = {
                **extracted_facts,
                **_elig_facts,
                "identities": _attr_ctx.admitted_identities,
                "display_identities": _attr_ctx.explicit_identities,
                **({"_default_monitor_injected": True} if _attr_ctx.default_monitor_injected else {}),
                "need_categories": extracted_facts.get("need_categories") or [],
                "summary_text": extracted_facts.get("summary_text") or "",
            }
            if _elig_facts.get("region"):
                attr_household_facts["region"] = _elig_facts["region"]
            attr_group = {
                "family_ref_id": fam.family_id,
                "family_display_name": fam.family_name or fam.family_id,
                "extracted_facts_summary": extracted_facts.get("summary_text", ""),
                "household_facts": attr_household_facts,
                "items": eval_out["items"],
                "policy_leads": eval_out["policy_leads"],
                "pending_questions": eval_out["pending_questions"],
                "coverage_gaps": eval_out.get("coverage_gaps") or [],
            }
            use_attr_here = eff_chat_attr
            if eff_chat_attr and getattr(settings, "BATCH_ATTRIBUTION_PRIORITY_ONLY", False):
                is_fast_ext = str(prep["extract_trace"]["chat_extract_status"]).startswith("SKIPPED_STRUCTURED_FAST_TRACK")
                is_clause_skipped = str(eval_trace.get("clause_verify_status") or "").startswith("SKIPPED_")
                has_complex = bool(eval_out["policy_leads"] or eval_out["pending_questions"] or prep["extract_trace"]["conflicts_count"])
                use_attr_here = not (is_fast_ext and is_clause_skipped and not has_complex)

            if on_table_ready is not None:
                try:
                    await _notify_table_ready(BatchFamilyRecommendationResult(
                        family_id=fam.family_id,
                        family_display_name=fam.family_name or fam.family_id,
                        status_code=RESULT_CODE_OK,
                        status_label="OK",
                        message="政策清单已核验就绪",
                        extracted_facts_summary=extracted_facts.get("summary_text", ""),
                        attribution="",
                        policy_count=len(eval_out["items"]),
                        items=eval_out["items"],
                        policy_leads=eval_out["policy_leads"],
                        recommendation_table=recommendation_table,
                        pending_questions=eval_out["pending_questions"],
                        coverage_gaps=eval_out.get("coverage_gaps") or [],
                    ))
                except Exception as exc:  # 流式表格推送失败不得中断该户后续归因与结果落位
                    logger.warning(
                        "batch.table_ready_notify_failed family_id=%s err=%s",
                        fam.family_id, type(exc).__name__,
                    )

            # 归因仍逐户调用（不用跨户微批）。
            # 实测结论：当前模型在多户微批 JSON 输出时会漏掉部分 family_id
            # （12 户微批仅 5 户解析成功；单户路径 6/6 稳定成功），
            # 跨户微批在现模型上会牺牲准确率，因此不做。
            # 归因只产出说明文字、不参与资格判定，失败一律回退确定性说明，
            # 绝不连带把已算好的推荐表降级成空表。
            try:
                attribution_text, attr_res = await generate_attribution(
                    db,
                    attr_group,
                    profiles=profiles,
                    budget=budget,
                    enabled=use_attr_here,
                )
            except Exception as exc:  # 归因异常：回退确定性说明，保留推荐表
                logger.warning(
                    "batch.attribution_failed family_id=%s err=%s -> deterministic fallback",
                    fam.family_id, type(exc).__name__,
                )
                attribution_text = build_deterministic_attribution(attr_group)
                attr_res = ModelCallResult(None, "FALLBACK_ERROR")

            await _finalize_family({
                "idx": prep["idx"],
                "prep": prep,
                "fam": fam,
                "extracted_facts": extracted_facts,
                "eval_out": eval_out,
                "eval_trace": eval_trace,
                "recommendation_table": recommendation_table,
                "attr_group": attr_group,
                "fam_emb_status": fam_emb_status,
            }, attribution_text, attr_res)

        async def _finalize_family(
            rec: dict[str, Any],
            attribution_text: str,
            attr_res: ModelCallResult,
        ) -> None:
            """用归因结果组装单户最终结果并触发完成回调。

            中文说明：与评估阶段解耦后，归因可能成功、降级或失败，但无论哪种都只影响
            说明文字，绝不能把已算好的推荐表降级成空表。
            """
            fam = rec["fam"]
            prep = rec["prep"]
            eval_out = rec["eval_out"]
            eval_trace = rec["eval_trace"]
            extracted_facts = rec["extracted_facts"]

            stage_timings = {
                "fact_build": round(prep["fact_ms"], 1),
                **(eval_trace.get("stage_timings_ms") or {}),
                "attribution": round(float(attr_res.latency_ms or 0.0), 1),
            }
            models_used = {
                "chat_extract": prep["extract_trace"]["chat_extract_status"],
                "embedding": eval_trace.get("embedding_status", rec["fam_emb_status"]),
                "clause_verify": eval_trace.get("clause_verify_status", "DISABLED"),
                "reranker": eval_trace.get("reranker_mode", "HYBRID_RRF_FALLBACK"),
                "chat_attribution": attr_res.status,
                "chat_fit_judge": eval_trace.get("fit_judge_status", "DISABLED"),
            }
            family_trace = {
                "batch_task_id": batch_task_id,
                "request_id": req_id,
                "catalog_revision": catalog_rev,
                "embedding_index_key": emb_idx_key,
                "models_used": models_used,
                "fit_judge_stats": eval_trace.get("fit_judge_stats") or {},
                "chat_extract_triggers": prep["extract_trace"]["chat_extract_triggers"],
                "ambiguous_identities": prep["extract_trace"]["ambiguous_identities"],
                "conflicts_count": prep["extract_trace"]["conflicts_count"],
                "clause_verify_stats": eval_trace.get("clause_verify_stats") or {},
                "retrieval_stats": eval_trace.get("retrieval_stats") or {},
                "exclusion_counts": eval_trace.get("exclusion_counts") or {},
                "stage_timings_ms": stage_timings,
            }
            _public_household_facts = {
                k: v for k, v in (rec["attr_group"].get("household_facts") or {}).items()
                if not str(k).startswith("_")
            }
            _survey_prof = _public_household_facts.get("survey_profile")
            _aux_insights = list(
                _public_household_facts.get("auxiliary_insights")
                or ((extracted_facts.get("retrieval_clues") or {}).get("auxiliary_insights") if isinstance(extracted_facts.get("retrieval_clues"), dict) else [])
                or []
            )
            res_obj = BatchFamilyRecommendationResult(
                family_id=fam.family_id,
                family_display_name=fam.family_name or fam.family_id,
                status_code=RESULT_CODE_OK,
                status_label="OK",
                message="已完成该户智能帮扶计划匹配",
                extracted_facts_summary=extracted_facts.get("summary_text", ""),
                household_facts=_public_household_facts,
                survey_profile=_survey_prof if isinstance(_survey_prof, dict) else None,
                auxiliary_insights=_aux_insights,
                attribution=attribution_text,
                policy_count=len(eval_out["items"]),
                items=eval_out["items"],
                policy_leads=eval_out["policy_leads"],
                recommendation_table=rec["recommendation_table"],
                pending_questions=eval_out["pending_questions"],
                advisories=_pension_advisories_from_clues(
                    (prep.get("extracted_facts") or {}).get("retrieval_clues")
                ),
                coverage_gaps=eval_out.get("coverage_gaps") or [],
                pipeline_trace=family_trace,
            )
            results_by_idx[rec["idx"]] = res_obj
            logger.info(
                "batch.family_completed batch_task_id=%s family_id=%s items=%d leads=%d models=%s timings_ms=%s",
                batch_task_id, fam.family_id, len(eval_out["items"]), len(eval_out["policy_leads"]),
                models_used, stage_timings,
            )
            await _notify_family_done(res_obj)

        # 端到端并发流水线：每户拿到管线令牌后立即完成「事实理解 → 跨户合并嵌入 → 匹配/对症/重排 → 归因」并实时推送
        async def _run_family_end_to_end(idx: int, fam: BatchFamilyInput) -> None:
            """单户端到端流水线执行，无全批同步栅栏，完结即推送前端。"""
            async with pipeline_sem:
                prep = await _prepare_single_family(idx, fam)
                q_vecs: list[list[float]] = []
                fam_emb_st = "SKIPPED_NOT_NEEDED"
                if prep["validation"]["valid"]:
                    nq = HybridPolicyRetriever.build_need_queries(prep["extracted_facts"], prep["query_text"])
                    q_vecs, fam_emb_st = await embed_coalescer.embed(nq)
                await _run_family_core_unlocked(prep, q_vecs, fam_emb_st)

        async def _safe_dispatch(idx: int, fam: BatchFamilyInput) -> None:
            """单户调度兜底：任何未预期异常只影响该户，不中断同批其他家庭。

            中文说明：批量匹配里一户脏数据（超长文本、异常字段、模型返回畸形）不应让整批失败，
            因此这里捕获异常并写入该户的失败结果占位，同时照常触发完成回调保证进度条正常。
            """
            try:
                await _run_family_end_to_end(idx, fam)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 兜底隔离：记录完整堆栈，返回失败占位
                logger.exception("batch.family_failed idx=%s err=%s", idx, type(exc).__name__)
                failed = BatchFamilyRecommendationResult(
                    family_id=str(getattr(fam, "family_id", "") or f"F{idx}"),
                    family_display_name=str(
                        getattr(fam, "family_name", "") or getattr(fam, "family_id", "") or "未知家庭"
                    ),
                    status_code=RESULT_CODE_ENGINE_ERROR,
                    status_label="ENGINE_ERROR",
                    message="该户处理异常，已跳过；请核对该户数据后重试。",
                )
                results_by_idx[idx] = failed
                try:
                    await _notify_family_done(failed)
                except Exception:  # 通知失败不影响批次收尾
                    logger.warning("batch.notify_failed idx=%s", idx)

        family_tasks: list[asyncio.Task] = [
            asyncio.create_task(_safe_dispatch(idx, fam))
            for idx, fam in enumerate(families)
        ]
        if family_tasks:
            await asyncio.gather(*family_tasks)
        fact_stage_ms = round((perf_counter() - t_fact_start) * 1000, 1)

        batch_emb_ms = embed_coalescer.total_embed_ms if embed_coalescer is not None else 0.0
        emb_statuses = list(embed_coalescer.statuses) if embed_coalescer is not None else []
        if any(s == "CALLED" for s in emb_statuses):
            batch_emb_status = "CALLED"
        elif not eff_online_emb:
            batch_emb_status = "DISABLED"
        else:
            batch_emb_status = emb_statuses[0] if emb_statuses else "SKIPPED_NOT_NEEDED"
        results = [r for r in results_by_idx if r is not None]
        matched_count = sum(1 for r in results if r.status_code == RESULT_CODE_OK)
        invalid_count = len(results) - matched_count

        model_usage_counts: dict[str, dict[str, int]] = {
            "chat_extract": {},
            "embedding": {},
            "clause_verify": {},
            "reranker": {},
            "chat_attribution": {},
        }
        for r in results:
            m_used = (r.pipeline_trace or {}).get("models_used") or {}
            for role_key in model_usage_counts:
                val = str(m_used.get(role_key) or "UNKNOWN")
                model_usage_counts[role_key][val] = model_usage_counts[role_key].get(val, 0) + 1

        total_duration_ms = round((perf_counter() - t_batch_start) * 1000, 1)
        batch_summary = {
            "batch_task_id": batch_task_id,
            "request_id": req_id,
            "chunk_index": body.batch_chunk_index,
            "chunk_total": body.batch_chunk_total,
            "catalog_revision": catalog_rev,
            "embedding_index_key": emb_idx_key,
            "index_coverage": f"{snapshot.get('indexed_chunks', 0)}/{snapshot.get('total_chunks', 0)}",
            "batch_embedding_status": batch_emb_status,
            "models_used_counts": model_usage_counts,
            "stage_timings_ms": {
                "fact_stage": round(fact_stage_ms, 1),
                "batch_embedding": round(batch_emb_ms, 1),
                "total": total_duration_ms,
            },
        }
        logger.info(
            "batch.completed batch_task_id=%s total=%d matched=%d invalid=%d emb=%s duration_ms=%.0f",
            batch_task_id, len(families), matched_count, invalid_count, batch_emb_status, total_duration_ms,
        )
    finally:
        # 冲刷合并器里可能残留的最后一小批嵌入与重排请求，并取消定时器。
        if embed_coalescer is not None:
            try:
                await embed_coalescer.close()
            except Exception:
                pass
        if rerank_coalescer is not None:
            try:
                await rerank_coalescer.close()
            except Exception:
                pass
        # 释放单批引用及过期历史会话记忆；进程级策略/向量缓存由 HybridPolicyRetriever 维护，勿调用 snapshot.clear()
        snapshot = None
        evicted = await ContextBudgetManager.evict_stale_sessions(db)
        if evicted:
            await db.commit()
        if len(families) >= 20:
            gc.collect()

    return BatchRecommendationResponse(
        code=RESULT_CODE_OK,
        status_label="OK",
        message=f"批量匹配完成：共处理 {len(families)} 户，有效匹配 {matched_count} 户，无效返回空表 {invalid_count} 户。",
        request_id=req_id,
        batch_task_id=batch_task_id,
        total_families=len(families),
        matched_families=matched_count,
        invalid_families=invalid_count,
        catalog_revision=catalog_rev,
        batch_summary=batch_summary,
        results=results,
    )

