"""Policy & Aid Advisory Agent for full-database intelligent conversation.

中文说明：智能体对外只读政策库与家庭匹配能力——先做指代/家庭上下文识别，再规划工具调用，
模型不可用时回落到离线检索拼装的回答，保证任何情况下都有可追溯答案。
"""

import json
import logging
import re
import uuid
from datetime import datetime, timezone
from time import perf_counter
from typing import Any, Callable, Optional

from sqlalchemy import desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.conversation.context_manager import ContextBudgetManager
from app.domain.conversation.extractor import FACT_EXTRACTION_REVISION, HouseholdFactExtractor
from app.domain.conversation.fact_admission import admit_household_facts
from app.domain.conversation.household_validator import _has_substantive_household_signal
from app.domain.conversation.llm_extractor import format_auxiliary_and_survey_context
from app.domain.matching.policy_categories import extract_policy_category_path
from app.domain.matching.recommendations import (
    assess_household_difficulty,
    explicit_policy_reference,
    is_explicitly_excluded_from_aid,
)
from app.domain.matching.recommender_service import (
    _derive_categories_from_facts,
    _pension_advisories_from_clues,
    apply_llm_fact_enrichment,
    evaluate_family_recommendations,
)
from app.domain.matching.regions import extract_region
from app.domain.matching.retriever import DOMAIN_SYNONYM_GROUPS, HybridPolicyRetriever
from app.domain.policy.parser import fast_chinese_tokens
from app.infrastructure.db.models import (
    Conversation,
    ConversationMessage,
    MatchTask,
    PolicyDocument,
    PolicyFile,
    PolicyMeasure,
    PolicyMeasureSource,
    PolicyMeasureVersion,
    PolicyRuleVersion,
    PolicySourceRef,
    SessionFamilyState,
)
from app.infrastructure.models.gateway import ModelGateway

logger = logging.getLogger(__name__)

AGENT_IDENTITY = {
    "agent_id": "AGENT_ZHICE_ADVISOR_V1",
    "name": "知策政策顾问智能体",
    "role": "江西省智能帮扶全库政策问答、资格核验与办事指南顾问",
    "capabilities": [
        "查询系统政策库全量数据统计、分类、地区分布与文件来源",
        "检索全库所有帮扶政策、文号、补贴标准、适用对象与条件",
        "解答具体政策的申领流程、所需材料、经办部门及联系电话",
        "结合用户或家庭情况执行确定性资格匹配，提供追问与建议",
    ],
}

AGENT_SYSTEM_PROMPT = """你是江西省智能帮扶系统的政策与帮扶研判助手。
工作要求：
1. **严禁每次回复都做自我介绍或寒暄开场**（严禁以“您好，我是知策政策顾问智能体…”“作为您的政策顾问…”等开头；仅当用户明确询问“你是谁/介绍你自己/你能做什么”时才简要说明职责），每轮直接切入正题作答。
2. **严格基于全库真实数据完整作答**：必须严格依据 <database_evidence> 中的真实数据库统计与政策记录回答，严禁编造任何政策名称、文号、补贴金额、经办部门、电话号码或办理时限；回答必须完整收尾，不得中途截断。
3. **强化多轮上下文连贯性**：充分结合历史对话、上一轮引用的政策清单以及当前会话已记录的家庭画像来理解追问（如“第1条怎么申请”“它需要什么材料”“还有哪些种植补助”“补充一下孩子读高职”等），给出连贯、前后一致的答复。
4. **务实清晰的结构与排版规范**：
   - 查询政策时，先结合库内范围统计说明该地区/分类的真实覆盖情况，再逐条标明政策名称、分类路径、适用区域、补助标准与核心条件；
   - 咨询申请方式/流程时，清晰列出适用条件、办理流程、实施/经办部门与联系电话（若原表未列明则如实告知“原表未列明”）；
   - 当 <database_evidence> 中包含 `[家庭资格研判结果]` 时，这是系统统一资格匹配引擎的正式研判结果，且界面下方会同步展示完整的「智能帮扶计划推荐表」：请严格基于该户真实输入事实、成员结构、辅助信息及农户意愿/意向调查信息，按大类与子类做精炼归因总结（先总述推荐表总项数与覆盖大类，再逐类完整覆盖所有直接符合条件政策与意向辅助推荐政策，标明受益对象——全员符合统一称“整户”；若有待核验政策，必须写明具体核验对象姓名及称谓、单人符合即可享受原则、已具备前提与待核实具体条件，严禁对个人级政策笼统要求核验整户；确保回答中提及的政策数量和清单与下方推荐表严格一致，不得遗漏政策，不得把意向辅助或直享政策说成“参考”；系统内部默认按帮扶监测口径评估资格，若输入原文未提及或未隐含监测对象身份，严禁在回答中说明或写出“监测对象/防止返贫致贫对象”等默认身份描述，也勿要求核实监测身份；严禁臆测未提及的家庭特征或推荐户内无对应受益人的政策，严禁使用“命中/召回/筛中”等技术词，严禁编造未在清单中的政策）；
   - **序号排版要求**：列举多条政策时，请使用单一连续编号（如 `1.`、`2.`、`3.`），每条下方的细节使用缩进无序列表（`   - `），**严禁出现 `1. 1、`、`1. (1)` 等序号重叠，严禁在同一回答中把连续条目反复重置为 `1.`**；避免滥用分割线（如 `***` / `---`）。"""

CN_ORDINAL_MAP = {
    "1": 1, "一": 1, "首": 1, "第一": 1,
    "2": 2, "二": 2, "两": 2, "第二": 2,
    "3": 3, "三": 3, "第三": 3,
    "4": 4, "四": 4, "第四": 4,
    "5": 5, "五": 5, "第五": 5,
    "6": 6, "六": 6, "第六": 6,
    "7": 7, "七": 7, "第七": 7,
    "8": 8, "八": 8, "第八": 8,
    "9": 9, "九": 9, "第九": 9,
    "10": 10, "十": 10, "第十": 10,
}


def _clean_search_keywords(text: str) -> list[str]:
    """清洗用户问句为检索关键词：去掉寒暄、疑问词与停用词，保留政策/事项实体词（直接词优先于同义扩展词）。"""
    direct, expanded = _split_direct_and_expanded_keywords(text)
    return list(dict.fromkeys([*direct, *expanded]))[:12]


def _split_direct_and_expanded_keywords(text: str) -> tuple[list[str], list[str]]:
    """把用户问句拆分为字面直接关键词与领域同义扩展词，避免扩展词权重反超用户原词。"""
    stop = {
        "请问", "一下", "帮我", "查询", "查一下", "看看", "有哪些", "有什么", "是什么",
        "怎么", "如何", "需要", "什么", "材料", "流程", "申请", "办理", "政策", "帮扶",
        "措施", "标准", "多少", "可以", "能否", "能不能", "符合", "条件", "告诉我",
        "目前", "现在", "系统", "数据库", "里面", "当前", "这个", "那个", "这条", "那条",
        "第一条", "第二条", "第三条", "第四条", "第五条", "介绍", "详细", "说明",
        "补助", "补贴", "奖励", "奖补",
    }
    raw_tokens = fast_chinese_tokens(text)
    direct = [t for t in raw_tokens if len(t) >= 2 and t not in stop]
    # 补充 2 字中文子词（如从“油茶种植”中抽出“油茶”“种植”），确保三级分类与政策名精准命中
    for tok in list(direct):
        if len(tok) >= 4 and re.fullmatch(r"[\u4e00-\u9fa5]+", tok):
            for pos in range(0, len(tok) - 1, 2):
                sub = tok[pos : pos + 2]
                if len(sub) == 2 and sub not in stop and sub not in direct:
                    direct.append(sub)
    expanded: list[str] = []
    for trigger_words, expansions, cat in DOMAIN_SYNONYM_GROUPS:
        if any(tw in text for tw in trigger_words):
            if cat not in direct:
                expanded.append(cat)
            for exp in expansions[:3]:
                if exp not in direct and exp not in expanded:
                    expanded.append(exp)
    return list(dict.fromkeys(direct))[:10], list(dict.fromkeys(expanded))[:6]


def _serialize_policy_card(
    pm: PolicyMeasure,
    pmv: PolicyMeasureVersion,
    prv: Optional[PolicyRuleVersion],
    doc: Optional[PolicyDocument] = None,
    src_ref: Optional[PolicySourceRef] = None,
) -> dict[str, Any]:
    """把政策版本及其规则、原文、来源序列化为智能体引用的政策卡片结构。"""
    wf = pmv.workflow_spec or {}
    amt = pmv.amount_spec or {}
    amt_display = str(amt.get("display_text") or amt.get("standard_value") or "按政策规定核定")
    cat_path = list(extract_policy_category_path(pm, pmv))
    return {
        "measure_id": pm.measure_id,
        "version_id": pmv.version_id,
        "measure_title": pm.canonical_name,
        "category_1": pm.category_1,
        "category_2": pm.category_2 or "",
        "category_3": getattr(pm, "category_3", None) or "",
        "category_path": cat_path,
        "policy_attribute": pm.policy_attribute,
        "region_text": pmv.region_text or "江西省",
        "year": pmv.year or "2026",
        "amount_display": amt_display,
        "target_groups_text": pmv.target_groups_text or "详见政策原文",
        "conditions_text": pmv.conditions_text or "详见政策原文",
        "content_text": (pmv.content_text or "")[:360],
        "implement_department": wf.get("implement_department") or "资料未列明",
        "application_workflow": wf.get("application_workflow") or "资料未列明",
        "contact_org_person": wf.get("contact_org_person") or "",
        "contact_phone": wf.get("contact_phone") or "",
        "doc_title": doc.title if doc else "",
        "doc_no": doc.doc_no if doc else "",
        "issuer": doc.issuer if doc else "",
        "rule_approval_state": prv.status if prv else "PENDING_REVIEW",
        "locator": src_ref.locator_json if src_ref else {},
        "natural_summary": (src_ref.natural_summary[:320] if src_ref else ""),
    }


async def _hydrate_policy_cards(
    db: AsyncSession,
    rows: list[tuple[PolicyMeasureVersion, PolicyMeasure, Optional[PolicyRuleVersion]]],
) -> list[dict[str, Any]]:
    """批量补全政策卡片所需的来源与原文信息（避免逐条查询造成 N+1）。"""
    if not rows:
        return []
    ver_ids = [pmv.version_id for pmv, _, _ in rows]
    pms_rows = (
        await db.execute(
            select(PolicyMeasureSource).where(PolicyMeasureSource.version_id.in_(ver_ids))
        )
    ).scalars().all()
    pms_by_ver: dict[str, PolicyMeasureSource] = {}
    for pms in pms_rows:
        pms_by_ver.setdefault(pms.version_id, pms)

    src_ids = [p.source_ref_id for p in pms_by_ver.values() if p.source_ref_id]
    doc_ids = [p.document_id for p in pms_by_ver.values() if p.document_id]
    src_map: dict[str, PolicySourceRef] = {}
    doc_map: dict[str, PolicyDocument] = {}
    if src_ids:
        src_objs = (
            await db.execute(select(PolicySourceRef).where(PolicySourceRef.source_ref_id.in_(src_ids)))
        ).scalars().all()
        src_map = {s.source_ref_id: s for s in src_objs}
    if doc_ids:
        doc_objs = (
            await db.execute(select(PolicyDocument).where(PolicyDocument.document_id.in_(doc_ids)))
        ).scalars().all()
        doc_map = {d.document_id: d for d in doc_objs}

    cards: list[dict[str, Any]] = []
    for pmv, pm, prv in rows:
        pms = pms_by_ver.get(pmv.version_id)
        doc = doc_map.get(pms.document_id) if (pms and pms.document_id) else None
        src_ref = src_map.get(pms.source_ref_id) if (pms and pms.source_ref_id) else None
        cards.append(_serialize_policy_card(pm, pmv, prv, doc, src_ref))
    return cards


class PolicyKnowledgeTools:
    """Deterministic database tools used by the PolicyAdvisorAgent.
    智能体使用的确定性数据库工具集：政策总览、全文检索、详情查询，全部只读。"""

    @staticmethod
    async def get_catalog_overview(
        db: AsyncSession,
        region_hint: Optional[str] = None,
        category_hint: Optional[str] = None,
    ) -> dict[str, Any]:
        """统计政策库总量、分类与地区覆盖，并按需下钻地区/分类子项分布，返回给智能体做总览式回答。"""
        total_measures = (
            await db.execute(select(func.count(PolicyMeasure.measure_id)))
        ).scalar() or 0
        approved_rules = (
            await db.execute(
                select(func.count(PolicyRuleVersion.rule_version_id)).where(
                    PolicyRuleVersion.status == "APPROVED"
                )
            )
        ).scalar() or 0
        pending_rules = max(0, total_measures - approved_rules)

        files = (
            await db.execute(
                select(PolicyFile.name)
                .where(PolicyFile.file_role == "PRIMARY")
                .order_by(desc(PolicyFile.uploaded_at))
            )
        ).scalars().all()

        cat_rows = (
            await db.execute(
                select(PolicyMeasure.category_1, func.count(PolicyMeasure.measure_id))
                .group_by(PolicyMeasure.category_1)
                .order_by(desc(func.count(PolicyMeasure.measure_id)))
            )
        ).all()
        categories = [{"category": c, "count": int(cnt)} for c, cnt in cat_rows if c]

        reg_rows = (
            await db.execute(
                select(PolicyMeasureVersion.region_text, func.count(PolicyMeasureVersion.version_id))
                .group_by(PolicyMeasureVersion.region_text)
                .order_by(desc(func.count(PolicyMeasureVersion.version_id)))
                .limit(12)
            )
        ).all()
        top_regions = [{"region": r or "未标明", "count": int(cnt)} for r, cnt in reg_rows]

        region_detail: Optional[dict[str, Any]] = None
        if region_hint:
            r_rows = (
                await db.execute(
                    select(PolicyMeasureVersion, PolicyMeasure, PolicyRuleVersion)
                    .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
                    .outerjoin(PolicyRuleVersion, PolicyRuleVersion.version_id == PolicyMeasureVersion.version_id)
                    .where(PolicyMeasureVersion.region_text.ilike(f"%{region_hint}%"))
                    .limit(6)
                )
            ).all()
            r_count = (
                await db.execute(
                    select(func.count(PolicyMeasureVersion.version_id)).where(
                        PolicyMeasureVersion.region_text.ilike(f"%{region_hint}%")
                    )
                )
            ).scalar() or 0
            r_cats = (
                await db.execute(
                    select(PolicyMeasure.category_1, func.count(PolicyMeasureVersion.version_id))
                    .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
                    .where(PolicyMeasureVersion.region_text.ilike(f"%{region_hint}%"))
                    .group_by(PolicyMeasure.category_1)
                    .order_by(desc(func.count(PolicyMeasureVersion.version_id)))
                    .limit(10)
                )
            ).all()
            region_detail = {
                "region": region_hint,
                "direct_count": int(r_count),
                "categories": [{"category": c, "count": int(cnt)} for c, cnt in r_cats if c],
                "sample_policies": await _hydrate_policy_cards(db, r_rows),
            }

        category_detail: Optional[dict[str, Any]] = None
        if category_hint:
            c_count = (
                await db.execute(
                    select(func.count(PolicyMeasure.measure_id)).where(
                        PolicyMeasure.category_1 == category_hint
                    )
                )
            ).scalar() or 0
            sub_rows = (
                await db.execute(
                    select(
                        PolicyMeasure.category_2,
                        PolicyMeasure.category_3,
                        func.count(PolicyMeasure.measure_id),
                    )
                    .where(PolicyMeasure.category_1 == category_hint)
                    .group_by(PolicyMeasure.category_2, PolicyMeasure.category_3)
                    .order_by(desc(func.count(PolicyMeasure.measure_id)))
                    .limit(12)
                )
            ).all()
            category_detail = {
                "category": category_hint,
                "total_count": int(c_count),
                "subcategories": [
                    {
                        "path": " > ".join(p for p in (c2, c3) if p),
                        "count": int(cnt),
                    }
                    for c2, c3, cnt in sub_rows
                    if c2 or c3
                ],
            }

        return {
            "total_measures": int(total_measures),
            "total_files": len(files),
            "file_names": list(files),
            "approved_rules": int(approved_rules),
            "pending_rules": int(pending_rules),
            "categories": categories,
            "top_regions": top_regions,
            "region_detail": region_detail,
            "category_detail": category_detail,
        }

    @staticmethod
    async def get_query_scope_stats(
        db: AsyncSession,
        *,
        region: Optional[str] = None,
        category: Optional[str] = None,
    ) -> dict[str, Any]:
        """快速统计当前问题对应的全库政策总量、地区/分类命中数及二三级子类分布。"""
        total_published = (
            await db.execute(
                select(func.count(PolicyMeasureVersion.version_id)).where(
                    PolicyMeasureVersion.status == "PUBLISHED"
                )
            )
        ).scalar() or 0

        stmt_base = (
            select(PolicyMeasureVersion.version_id)
            .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
            .where(PolicyMeasureVersion.status == "PUBLISHED")
        )
        filters = []
        if region:
            filters.append(
                or_(
                    PolicyMeasureVersion.region_text.ilike(f"%{region}%"),
                    PolicyMeasureVersion.region_text.ilike("%全省%"),
                    PolicyMeasureVersion.region_text.ilike("%江西省%"),
                )
            )
        if category:
            filters.append(PolicyMeasure.category_1 == category)

        scope_count = int(total_published)
        if filters:
            scope_stmt = (
                select(func.count(PolicyMeasureVersion.version_id))
                .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
                .where(PolicyMeasureVersion.status == "PUBLISHED", *filters)
            )
            scope_count = int((await db.execute(scope_stmt)).scalar() or 0)

        region_direct_count: Optional[int] = None
        if region:
            direct_filters = [
                PolicyMeasureVersion.status == "PUBLISHED",
                PolicyMeasureVersion.region_text.ilike(f"%{region}%"),
            ]
            if category:
                direct_filters.append(PolicyMeasure.category_1 == category)
            region_direct_count = int(
                (
                    await db.execute(
                        select(func.count(PolicyMeasureVersion.version_id))
                        .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
                        .where(*direct_filters)
                    )
                ).scalar()
                or 0
            )

        sub_stmt = (
            select(
                PolicyMeasure.category_1,
                PolicyMeasure.category_2,
                PolicyMeasure.category_3,
                func.count(PolicyMeasureVersion.version_id),
            )
            .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
            .where(PolicyMeasureVersion.status == "PUBLISHED", *filters)
            .group_by(PolicyMeasure.category_1, PolicyMeasure.category_2, PolicyMeasure.category_3)
            .order_by(desc(func.count(PolicyMeasureVersion.version_id)))
            .limit(12)
        )
        sub_rows = (await db.execute(sub_stmt)).all()
        sub_breakdown = [
            {
                "path": " > ".join(p for p in (c1, c2, c3) if p),
                "count": int(cnt),
            }
            for c1, c2, c3, cnt in sub_rows
            if c1 or c2 or c3
        ]

        return {
            "total_published": int(total_published),
            "region": region,
            "category": category,
            "scope_count": scope_count,
            "region_direct_count": region_direct_count,
            "subcategories": sub_breakdown,
        }

    @staticmethod
    async def search_all_policies(
        db: AsyncSession,
        query: str,
        *,
        region: Optional[str] = None,
        category: Optional[str] = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """全库融合检索（SQL 精确/文号/三级分类检索 + 全库三路混合向量与逐级分类检索），返回政策卡片列表。"""
        direct_keywords, expanded_keywords = _split_direct_and_expanded_keywords(query)
        keywords = list(dict.fromkeys([*direct_keywords, *expanded_keywords]))[:12]
        candidate_scores: dict[str, tuple[float, tuple[PolicyMeasureVersion, PolicyMeasure, Optional[PolicyRuleVersion]]]] = {}

        def _upsert_candidate(
            row: tuple[PolicyMeasureVersion, PolicyMeasure, Optional[PolicyRuleVersion]],
            add_score: float,
        ) -> None:
            """累加融合同一政策版本来自 SQL 与混合检索的相关度得分。"""
            ver_id = row[0].version_id
            prev = candidate_scores.get(ver_id)
            if prev is None:
                candidate_scores[ver_id] = (add_score, row)
            else:
                candidate_scores[ver_id] = (prev[0] + add_score, prev[1])

        # 1. SQL 检索：覆盖政策名称、一/二/三级分类、对象、条件、内容、地区以及文号/发文单位
        stmt = (
            select(PolicyMeasureVersion, PolicyMeasure, PolicyRuleVersion)
            .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
            .outerjoin(PolicyRuleVersion, PolicyRuleVersion.version_id == PolicyMeasureVersion.version_id)
            .where(PolicyMeasureVersion.status == "PUBLISHED")
        )
        if region:
            stmt = stmt.where(
                or_(
                    PolicyMeasureVersion.region_text.ilike(f"%{region}%"),
                    PolicyMeasureVersion.region_text.ilike("%全省%"),
                    PolicyMeasureVersion.region_text.ilike("%江西省%"),
                )
            )
        if category:
            stmt = stmt.where(PolicyMeasure.category_1 == category)

        if keywords:
            or_clauses = []
            for kw in keywords[:8]:
                like = f"%{kw}%"
                or_clauses.extend([
                    PolicyMeasure.canonical_name.ilike(like),
                    PolicyMeasure.category_1.ilike(like),
                    PolicyMeasure.category_2.ilike(like),
                    PolicyMeasure.category_3.ilike(like),
                    PolicyMeasureVersion.target_groups_text.ilike(like),
                    PolicyMeasureVersion.conditions_text.ilike(like),
                    PolicyMeasureVersion.content_text.ilike(like),
                    PolicyMeasureVersion.region_text.ilike(like),
                ])
            stmt = stmt.where(or_(*or_clauses))

        sql_rows = list((await db.execute(stmt.limit(200))).all())

        # 同时补充检索文号、发文单位与文件标题（不再因 SQL 命中数已满而跳过）
        if keywords:
            doc_like_clauses = []
            for kw in keywords[:5]:
                like = f"%{kw}%"
                doc_like_clauses.extend([
                    PolicyDocument.doc_no.ilike(like),
                    PolicyDocument.issuer.ilike(like),
                    PolicyDocument.title.ilike(like),
                ])
            doc_rows = (
                await db.execute(
                    select(PolicyMeasureVersion, PolicyMeasure, PolicyRuleVersion)
                    .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
                    .outerjoin(PolicyRuleVersion, PolicyRuleVersion.version_id == PolicyMeasureVersion.version_id)
                    .join(PolicyMeasureSource, PolicyMeasureSource.version_id == PolicyMeasureVersion.version_id)
                    .join(PolicyDocument, PolicyDocument.document_id == PolicyMeasureSource.document_id)
                    .where(PolicyMeasureVersion.status == "PUBLISHED", or_(*doc_like_clauses))
                    .limit(20)
                )
            ).all()
            sql_rows.extend(doc_rows)

        for pmv, pm, prv in sql_rows:
            cat3 = getattr(pm, "category_3", None) or ""
            cat_path_str = " ".join(extract_policy_category_path(pm, pmv))
            haystack = " ".join([
                pm.canonical_name or "",
                pm.category_1 or "",
                pm.category_2 or "",
                cat3,
                cat_path_str,
                pmv.region_text or "",
                pmv.target_groups_text or "",
                pmv.conditions_text or "",
                pmv.content_text or "",
            ])
            score = 0.0
            for kw in direct_keywords:
                if region and kw in region:
                    continue
                if kw in (pm.canonical_name or ""):
                    score += 6.0
                if kw in cat3 or kw in (pm.category_2 or ""):
                    score += 5.0
                if kw in haystack:
                    score += 2.0
            for kw in expanded_keywords:
                if kw in (pm.canonical_name or "") or kw in cat3 or kw in (pm.category_2 or ""):
                    score += 0.8
                elif kw in haystack:
                    score += 0.3
            if region and region in (pmv.region_text or ""):
                score += 4.0
            elif "全省" in (pmv.region_text or "") or (pmv.region_text or "") == "江西省":
                score += 1.0
            if category and pm.category_1 == category:
                score += 2.0
            if prv and prv.status == "APPROVED":
                score += 0.5
            _upsert_candidate((pmv, pm, prv), score)

        # 2. 始终结合全库三路混合检索（覆盖全量 9,483+ 条发布政策、在线向量与 N 级分类路径打分）
        sem_facts = {
            "region": region,
            "need_categories": [category] if category else [],
            "poverty_causes": [],
            "health_tags": [],
            "summary_text": query,
        }
        try:
            candidates, _ = await HybridPolicyRetriever.retrieve_candidates(
                db,
                family_facts=sem_facts,
                raw_query_text=query,
            )
        except Exception as exc:
            logger.warning("agent.hybrid_search_fallback error_type=%s", type(exc).__name__)
            candidates = []

        for rank, cand in enumerate(candidates[: max(limit * 3, 24)]):
            pmv, pm, prv = cand["pmv"], cand["pm"], cand["prv"]
            if category and pm.category_1 != category:
                # 用户已明确指定一级分类时，跨分类候选仅给予低权重，避免压过精准分类结果
                rank_bonus = max(0.2, 1.5 - rank * 0.08)
            else:
                rank_bonus = max(1.0, 6.0 - rank * 0.22)
            if region and region in (pmv.region_text or ""):
                rank_bonus += 2.5
            _upsert_candidate((pmv, pm, prv), rank_bonus)

        ranked = sorted(candidate_scores.values(), key=lambda pair: pair[0], reverse=True)
        matched_rows = [row for _, row in ranked[:limit]]
        return await _hydrate_policy_cards(db, matched_rows)

    @staticmethod
    async def get_policy_detail_by_ref(
        db: AsyncSession,
        *,
        measure_id: Optional[str] = None,
        title_text: Optional[str] = None,
        region_hint: Optional[str] = None,
    ) -> dict[str, Any]:
        """按 measure_id 或标题文本在全库范围定位单条政策详情（无 1000 行截断），找不到时返回空结构。"""
        target_row = None
        if measure_id:
            target_row = (
                await db.execute(
                    select(PolicyMeasureVersion, PolicyMeasure, PolicyRuleVersion)
                    .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
                    .outerjoin(PolicyRuleVersion, PolicyRuleVersion.version_id == PolicyMeasureVersion.version_id)
                    .where(PolicyMeasure.measure_id == measure_id)
                )
            ).first()
        elif title_text:
            # 优先通过全库内存快照（覆盖全部已发布政策）进行显式标题匹配，避免旧版 limit(1000) 盲区
            snapshot = await HybridPolicyRetriever.load_snapshot(db)
            all_rows = snapshot.get("rows") or []
            matched_candidates: list[tuple[int, tuple[PolicyMeasureVersion, PolicyMeasure, Optional[PolicyRuleVersion]]]] = []
            for pmv, pm, prv in all_rows:
                if explicit_policy_reference(pm.canonical_name, title_text):
                    priority = 2 if (region_hint and region_hint in (pmv.region_text or "")) else (
                        1 if ("全省" in (pmv.region_text or "") or (pmv.region_text or "") == "江西省") else 0
                    )
                    matched_candidates.append((priority, (pmv, pm, prv)))
            if matched_candidates:
                matched_candidates.sort(key=lambda pair: pair[0], reverse=True)
                target_row = matched_candidates[0][1]
            elif not all_rows:
                # 兜底：快照为空时直接查库（兼容极简测试库）
                fallback_rows = (
                    await db.execute(
                        select(PolicyMeasureVersion, PolicyMeasure, PolicyRuleVersion)
                        .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
                        .outerjoin(PolicyRuleVersion, PolicyRuleVersion.version_id == PolicyMeasureVersion.version_id)
                    )
                ).all()
                for pmv, pm, prv in fallback_rows:
                    if explicit_policy_reference(pm.canonical_name, title_text):
                        target_row = (pmv, pm, prv)
                        break

        if not target_row:
            return {}

        pmv, pm, prv = target_row
        main_card = (await _hydrate_policy_cards(db, [(pmv, pm, prv)]))[0]

        # 查找同名措施在其他地区是否存在对照版本
        sibling_rows = (
            await db.execute(
                select(PolicyMeasureVersion, PolicyMeasure, PolicyRuleVersion)
                .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
                .outerjoin(PolicyRuleVersion, PolicyRuleVersion.version_id == PolicyMeasureVersion.version_id)
                .where(
                    PolicyMeasure.canonical_name == pm.canonical_name,
                    PolicyMeasure.measure_id != pm.measure_id,
                )
                .limit(5)
            )
        ).all()
        sibling_cards = await _hydrate_policy_cards(db, sibling_rows)
        return {
            "primary": main_card,
            "regional_siblings": sibling_cards,
        }


class PolicyAdvisorAgent:
    """专门负责「智能对话」的智能体：支持全库问答、连续追问、家庭推荐与建议。"""

    @staticmethod
    def _resolve_ordinal_reference(text: str, recent_cited: list[dict[str, Any]]) -> Optional[str]:
        """解析“第2条/刚才那条/这项政策/它”等序数与代词指代，映射到上一轮引用过的政策。"""
        if not recent_cited:
            return None
        m = re.search(
            r"(?:第\s*(10|[1-9一二三四五六七八九十])\s*(?:条|项|个)|"
            r"(?:刚刚|刚才|上面|上一条|这项|这条|这个|该项|上述)(?:说的|提到的|政策|措施|那个|这项)?|"
            r"(?:^|[，,。？！?\s])它(?:怎么|如何|需要|标准|补多少|条件|找哪|电话))",
            text,
        )
        if not m:
            return None
        if m.group(1):
            idx = CN_ORDINAL_MAP.get(m.group(1), 1) - 1
        else:
            idx = 0
        if 0 <= idx < len(recent_cited):
            return recent_cited[idx].get("measure_id")
        return None

    _CONTEXTUAL_FOLLOWUP_CUE = re.compile(
        r"^(?:那|那么|另外|此外|顺便|还有)|"
        r"它|这个|那个|这项|那项|这条|那条|这些|那些|上述|前面|刚才|刚刚|"
        r"还有吗|还有哪些|还有别的|还有其他|还有[^？?]{0,12}(?:吗|呢|没有|政策|补助|补贴)|除此之外|另外呢|那呢|"
        r"怎么申请|如何申请|需要什么材料|办理流程|找哪个部门|电话多少|联系方式|"
        r"标准是多少|补多少|发多少|能叠加吗|一起领|同时享受|区别|对比|详细说说|具体说说|展开说说"
    )

    @classmethod
    def _extract_context_from_history(
        cls,
        prior_turns: list[dict[str, str]],
        recent_cited: list[dict[str, Any]],
        prev_snap: Optional[SessionFamilyState],
    ) -> dict[str, Any]:
        """从最近多轮历史、上轮引用政策与当前家庭快照中提取可继承的地区、分类与主题上下文。"""
        last_region: Optional[str] = None
        last_category: Optional[str] = None
        last_user_query = ""
        for turn in reversed(prior_turns[-6:]):
            content = (turn.get("content") or "").strip()
            if not content:
                continue
            if turn.get("role") == "user" and not last_user_query:
                last_user_query = content[:180]
            if not last_region:
                reg = extract_region(content)
                if reg:
                    last_region = reg
            if not last_category:
                cat = cls._detect_category_hint(content)
                if cat:
                    last_category = cat
            if last_region and last_category and last_user_query:
                break

        if not last_region and recent_cited:
            reg0 = str(recent_cited[0].get("region_text") or "")
            if reg0 and reg0 not in ("江西省", "全省"):
                last_region = extract_region(reg0) or reg0
        if not last_region and prev_snap and isinstance(prev_snap.facts_json, dict):
            last_region = prev_snap.facts_json.get("region")
        if not last_category and recent_cited:
            last_category = recent_cited[0].get("category_1") or None

        last_cited_titles = [
            str(c.get("measure_title") or "")
            for c in (recent_cited or [])[:5]
            if c.get("measure_title")
        ]
        return {
            "last_region": last_region,
            "last_category": last_category,
            "last_user_query": last_user_query,
            "last_cited_titles": last_cited_titles,
        }

    @classmethod
    def _is_contextual_followup(cls, text: str, *, has_prior_turns: bool) -> bool:
        """判断当前输入是否为依赖上轮语境的追问（代词指代、省略主语/地区或简短追问）。"""
        if not has_prior_turns:
            return False
        clean = (text or "").strip()
        if not clean or cls._SELF_INTRO_OR_META.search(clean) or cls._CASUAL_OR_META_CHAT.search(clean):
            return False
        if cls._CONTEXTUAL_FOLLOWUP_CUE.search(clean):
            return True
        if len(clean) <= 18 and len(_clean_search_keywords(clean)) <= 1:
            return True
        return False

    @staticmethod
    def _detect_category_hint(text: str) -> Optional[str]:
        """从问句中识别用户关心的帮扶政策类别（健康、就业、教育等）。"""
        from app.domain.matching.policy_categories import POLICY_CATEGORIES

        categories = POLICY_CATEGORIES
        for cat in categories:
            if cat in text:
                return cat
        for trigger_words, _, cat in DOMAIN_SYNONYM_GROUPS:
            if any(tw in text for tw in trigger_words):
                return cat
        return None

    # 仅当用户明确要求为具体家庭做帮扶匹配/推荐，或粘贴了真实待研判家庭情况时才生成「智能帮扶计划推荐表」。
    # 日常寒暄、自我介绍、元问题以及纯政策咨询（即使提及县区、低保、老人、孩子、户主等词）一律不推送推荐表。
    _SELF_INTRO_OR_META = re.compile(
        r"你是谁|介绍(?:一下)?你(?:自己)?|自我介绍|你叫什么|你能做什么|你有什么(?:功能|能力|作用)|你的职责"
    )
    _CASUAL_OR_META_CHAT = re.compile(
        r"^(?:你好|您好|hi|hello|hey|在吗|早上好|下午好|晚上好|谢谢|多谢|感谢|辛苦了|"
        r"好的|好滴|明白了|知道了|懂了|收到|嗯+|哦+|再见|拜拜)[，,。！!？?～~\s]*$|"
        r"^(?:这(?:个|项|些)?是(?:什么|啥)(?:东西|意思)?|什么意思|"
        r"(?:帮我)?(?:总结|概括|精简|翻译|解释)(?:一下)?(?:上面|刚才|刚刚)?.*)[。！!？?\s]*$",
        re.IGNORECASE,
    )
    _STRICT_HOUSEHOLD_ANCHOR = re.compile(
        r"我家|我们家|我们户|家在|家住|家里有|家中(?:有|有人)|家里有人|"
        r"这户|该户|本户|一、家庭基本情况|二、家庭成员|"
        r"户主\s*[：:]\s*[\u4e00-\u9fa5]{2,4}|"
        r"家庭人口\s*[：:]?\s*\d|人均纯收入|主要致贫(?:返贫)?原因|风险类型\s*[：:]|户类型\s*[：:]|"
        r"农户发展意愿调研问卷|农户意向调查登记|农户意向调查|意向调查登记|农户意见\s*[：:]|意愿等级\s*[：:]|为了增加家庭收入[，,]?\s*(?:农户)?[\u4e00-\u9fa5]{2,4}更倾向于|家庭编号|第[1-9一二三四五]户\s*[：:]|"
        r"村民\s*[，,]\s*\d+\s*人|"
        r"[\u4e00-\u9fa5]{2,4}\s*[,，]\s*户主\s*[,，]?\s*\d+\s*岁|"
        r"户主[\u4e00-\u9fa5]{1,4}\s*\d+\s*岁|"
        r"(?:脱贫户|监测户|监测对象|低保户|特困户|突发严重困难户|边缘易致贫户)[^？?]{0,18}(?:\d+\s*岁|男|女|人|就读|在读|残疾|患|病|务工|种植|养殖|收入)"
    )
    _EXPLICIT_RECOMMEND_INTENT = re.compile(
        r"帮(?:我|我们|这户|该户|他家|她家)?(?:匹配|推荐|算一下|评估|研判)|"
        r"(?:能|可以)(?:享受|申请|领|申领)(?:到)?(?:什么|哪些)(?:帮扶|政策|补贴|补助|措施|待遇)?|"
        r"(?:能推荐|推荐)(?:什么|哪些)?(?:帮扶|政策|补贴|措施)|推荐帮扶|帮扶建议|"
        r"(?:有什么|给点|给出)(?:帮扶)?(?:政策)?建议|"
        r"符合(?:什么|哪些)(?:政策|条件|帮扶|补贴|措施)|适合(?:申请|办理|享受)(?:什么|哪些)"
    )
    _POLICY_CONSULT_QUESTION = re.compile(
        r"什么是|啥是|有什么区别|怎么区分|如何界定|怎么界定|如何认定|认定标准|"
        r"怎么申请|如何申请|申请方式|申请条件|办理流程|所需材料|需要什么材料|找哪个部门|去哪(?:里|个部门)?办|联系方式|电话多少|"
        r"补助标准是多少|补贴标准是多少|标准是多少|补多少钱|发多少钱|报销比例|"
        r"有哪些(?:帮扶)?政策|有什么(?:帮扶)?政策|政策有哪些|包括哪些(?:内容|政策)?"
    )
    _CONTINUATION_PATCH_CUE = re.compile(
        r"补充|更正|其实|漏说了|还有一|另外还|假如|假设|要是没有|如果(?:这户|该户|我家|家里|他|她|没有|不|加上|增加)|"
        r"重新匹配|重新评估|还能(?:享受|申请|领)(?:什么|哪些)|还符合(?:什么|哪些)"
    )
    _PREV_HOUSEHOLD_REF = re.compile(
        r"这户|该户|本户|刚才那户|上一户|我家|我们家|家里|户主|他家|她家|他们家|他们|老伴|孩子|儿子|女儿|父亲|母亲"
    )

    @classmethod
    def _has_substantive_aid_facts(
        cls,
        extracted_facts: dict[str, Any],
        eligibility_facts: dict[str, Any],
    ) -> bool:
        """检查是否包含实质性家庭帮扶/困难事实（排除仅命中孤立角色词如'老人/孩子'或泛化分类词的情况）。"""
        for source in (extracted_facts or {}, eligibility_facts or {}):
            if source.get("identities") or source.get("poverty_causes") or source.get("health_tags"):
                return True
            if source.get("labor_capacity"):
                return True
            if isinstance(source.get("survey_profile"), dict) and source["survey_profile"].get("has_survey"):
                return True
            for bool_key in ("has_medical_need", "has_housing_need", "has_industry_need", "has_student"):
                if source.get(bool_key) is True:
                    return True
            for tri_key in ("pension_insurance_enrolled", "confirmed_out_of_province_work", "migrant_worker"):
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
            for mem in source.get("members") or []:
                if not isinstance(mem, dict):
                    continue
                if (
                    mem.get("age") is not None
                    or mem.get("disability_level")
                    or mem.get("disability_type")
                    or (mem.get("health_status") and mem.get("health_status") not in ("健康",))
                    or mem.get("illness")
                    or mem.get("education_stage")
                    or mem.get("is_student")
                    or mem.get("employment_status")
                    or mem.get("work_location")
                    or mem.get("out_of_province_work_months")
                    or mem.get("identities")
                    or mem.get("special_tags")
                ):
                    return True
        return False

    @classmethod
    def _has_personal_household_context(cls, text: str) -> bool:
        """Whether the query describes a concrete household case rather than a general topic.
        判断问句是否在描述具体家庭个案（而非泛化政策咨询）。"""
        clean = (text or "").strip()
        if not clean:
            return False
        if cls._SELF_INTRO_OR_META.search(clean) or cls._CASUAL_OR_META_CHAT.search(clean):
            return False
        return bool(cls._STRICT_HOUSEHOLD_ANCHOR.search(clean))

    @classmethod
    def _is_new_standalone_household(cls, text: str, prev_snap: Optional[SessionFamilyState]) -> bool:
        """判断本条输入是否为一户全新的独立家庭描述（需要重建家庭快照）。"""
        clean = (text or "").strip()
        if re.search(r"一、家庭基本情况|[\u4e00-\u9fa5]{2,4}\s*[,，]\s*户主\s*[,，]?\s*\d+\s*岁|村民\s*[，,]\s*\d+\s*人", clean):
            return True
        if prev_snap and prev_snap.facts_json:
            old_reg = prev_snap.facts_json.get("region")
            new_reg = extract_region(clean)
            if old_reg and new_reg and old_reg != new_reg and not re.search(r"搬到|迁入|迁到|务工", clean):
                return True
        return False

    @classmethod
    def _is_household_continuation(
        cls,
        *,
        user_text: str,
        focus_measure_id: Optional[str],
        recent_cited: list[dict[str, Any]],
        prev_snap: Optional[SessionFamilyState],
        turn_extracted: dict[str, Any],
        turn_admitted: dict[str, Any],
    ) -> bool:
        """严格判定当前轮次是否是对上一轮已研判家庭的事实补充/更正/假设重评，杜绝短句误触发。"""
        if prev_snap is None:
            return False
        clean = (user_text or "").strip()
        if not clean:
            return False
        if cls._SELF_INTRO_OR_META.search(clean) or cls._CASUAL_OR_META_CHAT.search(clean):
            return False
        if cls._is_new_standalone_household(clean, prev_snap):
            return False

        ref_measure_id = focus_measure_id or cls._resolve_ordinal_reference(clean, recent_cited)
        explicit_rematch = bool(cls._EXPLICIT_RECOMMEND_INTENT.search(clean))
        has_patch_cue = bool(cls._CONTINUATION_PATCH_CUE.search(clean))

        if ref_measure_id and not (has_patch_cue or explicit_rematch):
            return False
        if cls._POLICY_CONSULT_QUESTION.search(clean) and not (has_patch_cue or explicit_rematch):
            return False

        turn_has_aid_facts = cls._has_substantive_aid_facts(turn_extracted, turn_admitted)
        if has_patch_cue and (turn_has_aid_facts or explicit_rematch or cls._PREV_HOUSEHOLD_REF.search(clean)):
            return True
        if turn_has_aid_facts and (explicit_rematch or cls._PREV_HOUSEHOLD_REF.search(clean)):
            return True
        return False

    @classmethod
    def _references_prev_household(cls, text: str) -> bool:
        """判断问句是否指代上一轮已描述过的家庭（补充信息而非新家庭）。"""
        clean = (text or "").strip()
        if not clean or cls._SELF_INTRO_OR_META.search(clean) or cls._CASUAL_OR_META_CHAT.search(clean):
            return False
        return bool(cls._PREV_HOUSEHOLD_REF.search(clean))

    @classmethod
    def _plan_actions(
        cls,
        *,
        user_text: str,
        focus_measure_id: Optional[str],
        recent_cited: list[dict[str, Any]],
        has_prev_household: bool,
        extracted_facts: dict[str, Any],
        eligibility_facts: dict[str, Any],
        has_structured_extras: bool = False,
        history_context: Optional[dict[str, Any]] = None,
        has_prior_turns: bool = False,
    ) -> dict[str, Any]:
        """规划本轮智能体动作：查总览/查详情/检索政策/家庭评估，并自动继承多轮对话中的地区与分类语境。"""
        clean = user_text.strip()
        region_hint = extract_region(clean)
        category_hint = cls._detect_category_hint(clean)
        ref_measure_id = focus_measure_id or cls._resolve_ordinal_reference(clean, recent_cited)

        is_self_intro = bool(cls._SELF_INTRO_OR_META.search(clean))
        asks_chitchat = bool(not is_self_intro and cls._CASUAL_OR_META_CHAT.search(clean))
        is_followup = cls._is_contextual_followup(clean, has_prior_turns=has_prior_turns)

        if is_followup and history_context:
            if not region_hint and history_context.get("last_region"):
                region_hint = history_context["last_region"]
            if not category_hint and history_context.get("last_category"):
                category_hint = history_context["last_category"]

        asks_overview = bool(
            is_self_intro
            or re.search(
                r"多少(?:条|项|份)|一共有|总共有|全部政策|全库|哪些分类|哪几类|覆盖哪些|数据库.*?(?:有|存了|包括)|导入了哪些",
                clean,
            )
        )
        asks_detail = bool(
            not is_self_intro
            and not asks_chitchat
            and (
                ref_measure_id
                or re.search(r"怎么申请|如何申请|申请方式|办理流程|所需材料|找哪个部门|联系方式|电话|怎么领|详细说说|具体标准|资格条件", clean)
            )
        )
        asks_search = bool(
            not is_self_intro
            and not asks_chitchat
            and (
                re.search(
                    r"查(?:一)?下|查询|搜索|有哪些|有什么|包括哪些|政策|补贴|补助|标准|文号|待遇|救助|贷款|雨露计划|低保|特困|种植|养殖|务工|医保|危房",
                    clean,
                )
                or (is_followup and not ref_measure_id)
            )
        )

        has_aid_facts = cls._has_substantive_aid_facts(extracted_facts, eligibility_facts)
        has_strict_anchor = cls._has_personal_household_context(clean) or has_structured_extras
        explicit_recommend = bool(cls._EXPLICIT_RECOMMEND_INTENT.search(clean))
        is_pure_policy_consult = bool(cls._POLICY_CONSULT_QUESTION.search(clean) and not explicit_recommend)

        asks_recommend = False
        if not is_self_intro and not asks_chitchat and not (ref_measure_id and not explicit_recommend):
            if has_prev_household:
                asks_recommend = True
            elif explicit_recommend and has_aid_facts:
                asks_recommend = True
            elif has_strict_anchor and has_aid_facts and not is_pure_policy_consult:
                asks_recommend = True

        # 当已触发家庭推荐时，不再同时做泛化关键词检索，避免无关政策结果干扰统一推荐策略
        if asks_recommend and not asks_detail and not asks_overview:
            asks_search = False

        # 若非闲聊/元对话，且未触发任何特定分支，默认做全库政策检索以回答政策问题
        if not asks_chitchat and not (asks_overview or asks_detail or asks_search or asks_recommend):
            asks_search = True

        return {
            "asks_overview": asks_overview,
            "asks_detail": asks_detail,
            "asks_search": asks_search,
            "asks_recommend": asks_recommend,
            "asks_chitchat": asks_chitchat,
            "is_followup": is_followup,
            "region_hint": region_hint,
            "category_hint": category_hint,
            "ref_measure_id": ref_measure_id,
        }

    @staticmethod
    def _format_evidence_for_prompt(
        *,
        overview: Optional[dict[str, Any]],
        scope_stats: Optional[dict[str, Any]],
        detail_bundle: Optional[dict[str, Any]],
        cited_policies: list[dict[str, Any]],
        family_groups: list[dict[str, Any]],
        session_household_memory: str = "",
        max_chars: int = 8000,
    ) -> str:
        """把全库统计、检索政策与家庭研判结果编排为紧凑且永不断裂的结构化证据文本，避免 JSON 截断。"""
        blocks: list[str] = []

        if overview:
            cat_str = "、".join(f"{c['category']}({c['count']})" for c in overview.get("categories", [])[:12])
            reg_str = "、".join(f"{r['region']}({r['count']})" for r in overview.get("top_regions", [])[:10])
            lines = [
                "[政策库全貌统计]",
                f"- 全库已收录政策措施共 {overview.get('total_measures', 0)} 条（来自 {overview.get('total_files', 0)} 份政策文件），"
                f"已签发规则 {overview.get('approved_rules', 0)} 条、待校核 {overview.get('pending_rules', 0)} 条。",
                f"- 一级分类分布：{cat_str or '无'}",
                f"- 主要适用地区：{reg_str or '无'}",
            ]
            rd = overview.get("region_detail")
            if rd:
                rd_cats = "、".join(f"{c['category']}({c['count']})" for c in rd.get("categories", [])[:8])
                lines.append(
                    f"- 「{rd['region']}」地方专项政策共 {rd['direct_count']} 条（另可叠加江西省全省政策）；分类分布：{rd_cats or '详见具体政策'}"
                )
            cd = overview.get("category_detail")
            if cd:
                sub_str = "、".join(f"{s['path']}({s['count']})" for s in cd.get("subcategories", [])[:10])
                lines.append(f"- 「{cd['category']}」全库共 {cd['total_count']} 条，主要二三级子类：{sub_str or '无'}")
            blocks.append("\n".join(lines))

        if scope_stats:
            lines = [
                "[当前问题对应的政策库范围统计]",
                f"- 全库已发布政策总计 {scope_stats.get('total_published', 0)} 条。",
            ]
            reg = scope_stats.get("region")
            cat = scope_stats.get("category")
            if reg or cat:
                scope_label = " / ".join(p for p in (reg, cat) if p)
                direct_note = (
                    f"（其中直接标注「{reg}」的地方条款 {scope_stats['region_direct_count']} 条，其余为全省通用政策）"
                    if reg and scope_stats.get("region_direct_count") is not None
                    else ""
                )
                lines.append(f"- 符合「{scope_label}」范围的库内政策共 {scope_stats.get('scope_count', 0)} 条{direct_note}。")
            subs = scope_stats.get("subcategories") or []
            if subs:
                sub_str = "；".join(f"{s['path']}({s['count']}条)" for s in subs[:10])
                lines.append(f"- 该范围下主要分类路径分布：{sub_str}")
            blocks.append("\n".join(lines))

        if detail_bundle and detail_bundle.get("primary"):
            p = detail_bundle["primary"]
            path_str = " > ".join(p.get("category_path") or [x for x in (p.get("category_1"), p.get("category_2"), p.get("category_3")) if x])
            contact = " ".join(x for x in (p.get("contact_org_person"), p.get("contact_phone")) if x).strip() or "资料未列明"
            lines = [
                "[重点政策原文详情]",
                f"- 政策名称：{p.get('measure_title')} | 分类路径：{path_str} | 属性：{p.get('policy_attribute')} | 地区：{p.get('region_text')} | 年份：{p.get('year')}",
                f"- 补助/支持标准：{p.get('amount_display')}",
                f"- 适用对象：{p.get('target_groups_text')}",
                f"- 适用条件：{p.get('conditions_text')}",
                f"- 申领流程：{p.get('application_workflow')}",
                f"- 实施部门：{p.get('implement_department')} | 联系方式：{contact} | 文号：{p.get('doc_no') or '原表未列明'}",
            ]
            sibs = detail_bundle.get("regional_siblings") or []
            if sibs:
                sib_str = "；".join(f"{s.get('region_text')}({s.get('amount_display')})" for s in sibs[:5])
                lines.append(f"- 其他地区对照版本：{sib_str}")
            blocks.append("\n".join(lines))

        if family_groups:
            lines = ["[家庭资格研判结果（系统统一匹配引擎正式输出）]"]
            for fg in family_groups:
                lines.append(f"## 家庭：{fg.get('family_display_name', '当前咨询家庭')}")
                lines.append(f"- 家庭概况：{fg.get('extracted_facts_summary', '')}")
                _fg_hf = fg.get("household_facts") if isinstance(fg.get("household_facts"), dict) else {}
                if _fg_hf.get("_default_monitor_injected"):
                    lines.append("- 身份表述约束：输入原文未提及监测对象身份，回答中禁止写出「监测对象」「防止返贫致贫对象」等系统默认身份字样（仅描述输入明确或推断出的特征）。")
                if fg.get("auxiliary_insights"):
                    lines.append(f"- 辅助信息研判：{'；'.join(str(x) for x in fg['auxiliary_insights'][:6])}")
                sp = fg.get("survey_profile")
                if isinstance(sp, dict) and sp.get("has_survey"):
                    summary_parts = []
                    for key in ("summary_label", "other_willingness", "willingness_summary", "development_intent", "industry_intent", "employment_intent"):
                        val = sp.get(key)
                        if val and str(val).strip() not in summary_parts:
                            summary_parts.append(str(val).strip())
                    dirs = sp.get("directives") or {}
                    dir_bits: list[str] = []
                    if dirs.get("target_breed_subtypes"):
                        dir_bits.append("意向养殖:" + "、".join(dirs["target_breed_subtypes"]))
                    elif dirs.get("supplement_breeding"):
                        dir_bits.append("意向养殖")
                    if dirs.get("target_plant_subtypes"):
                        dir_bits.append("意向种植:" + "、".join(dirs["target_plant_subtypes"]))
                    elif dirs.get("supplement_planting"):
                        dir_bits.append("意向种植")
                    if dirs.get("target_skill_types"):
                        dir_bits.append("意向技能:" + "、".join(dirs["target_skill_types"]))
                    if dirs.get("supplement_public_job"):
                        dir_bits.append("意向公益岗")
                    if dirs.get("prefer_micro_loan"):
                        dir_bits.append("意向小额信贷")
                    if dirs.get("target_other_topics"):
                        dir_bits.append("其他方向:" + "、".join(dirs["target_other_topics"]))
                    if dir_bits:
                        summary_parts.append("；".join(dir_bits))
                    if summary_parts:
                        lines.append(f"- 农户意向调查与意愿：{'；'.join(summary_parts[:4])}")
                items = fg.get("items") or []
                leads = fg.get("policy_leads") or []
                direct_items = [x for x in items if not x.get("willingness_assisted")]
                will_items = [x for x in items if x.get("willingness_assisted")]
                pending_leads = [
                    ld for ld in leads
                    if (ld.get("fit_verdict") or ld.get("_fit")) != "MISFIT"
                    and ld.get("eligibility_status") not in ("SEMANTIC_MISFIT", "POLICY_UNVERIFIED")
                ]
                total_table = len(items) + len(pending_leads)
                count_bits = [f"符合条件 {len(direct_items)} 项"]
                if will_items:
                    count_bits.append(f"意向辅助 {len(will_items)} 项")
                if pending_leads:
                    count_bits.append(f"待核验 {len(pending_leads)} 项")
                lines.append(
                    f"- 下方推荐表共 {total_table} 项（{'、'.join(count_bits)}），其中已匹配帮扶政策共 {len(items)} 项："
                )
                for idx, it in enumerate(items, start=1):
                    cpath = " > ".join(
                        str(x) for x in (
                            it.get("category_path")
                            or [x for x in (it.get("category_primary") or it.get("category_1"), it.get("category_secondary") or it.get("category_2"), it.get("category_tertiary") or it.get("category_3")) if x]
                        )
                        if x
                    )
                    raw_bens = it.get("beneficiaries") or []
                    ben_labels: list[str] = []
                    for b in raw_bens:
                        if isinstance(b, dict):
                            lbl = b.get("role_name") or b.get("display_label") or b.get("label") or b.get("name") or ""
                            if lbl and str(lbl) not in ben_labels:
                                ben_labels.append(str(lbl))
                        elif b and str(b) not in ben_labels:
                            ben_labels.append(str(b))
                    bens = "、".join(ben_labels) or "整户"
                    will_tag = " [意愿辅助/未来倾向]" if it.get("willingness_assisted") else ""
                    reasons = "；".join(str(r) for r in (it.get("matched_reasons") or [])[:3] if r)
                    lines.append(
                        f"  {idx}. {it.get('measure_title')} | 分类:{cpath} | 地区:{it.get('region_text')} | "
                        f"对象:{bens}{will_tag} | 标准:{it.get('amount_display')} | 依据:{reasons}"
                    )
                if pending_leads:
                    lead_parts = []
                    for ld in pending_leads:
                        ver_sum = str(ld.get("verification_summary") or "").strip()
                        if ver_sum:
                            lead_parts.append(f"{ld.get('measure_title')}({ld.get('region_text')}｜{ver_sum})")
                        else:
                            mf_str = "、".join(str(mf) for mf in (ld.get("missing_fields") or [])[:2])
                            lead_parts.append(
                                f"{ld.get('measure_title')}({ld.get('region_text')}，待核验"
                                + (f"：{mf_str}" if mf_str else "")
                                + ")"
                            )
                    lines.append(f"- 待核验政策（{len(pending_leads)}项）：" + "；".join(lead_parts))
                if fg.get("coverage_gaps"):
                    lines.append(f"- 覆盖缺口提示：{'；'.join(str(x) for x in fg['coverage_gaps'][:4])}")
                if fg.get("pending_questions"):
                    lines.append(f"- 建议补充核实：{'；'.join(str(x) for x in fg['pending_questions'][:5])}")
            blocks.append("\n".join(lines))

        if cited_policies and not family_groups:
            lines = [f"[全库检索命中代表性政策（共展示 {min(len(cited_policies), 10)} 条）]"]
            for idx, c in enumerate(cited_policies[:10], start=1):
                cpath = " > ".join(c.get("category_path") or [x for x in (c.get("category_1"), c.get("category_2"), c.get("category_3")) if x])
                contact = " ".join(x for x in (c.get("contact_org_person"), c.get("contact_phone")) if x).strip()
                doc_part = f" | 文号:{c['doc_no']}" if c.get("doc_no") else ""
                contact_part = f" | 联系:{contact}" if contact else ""
                lines.append(
                    f"[{idx}] {c.get('measure_title')} | 分类:{cpath} | 地区:{c.get('region_text')} | "
                    f"标准:{c.get('amount_display')} | 对象:{str(c.get('target_groups_text', ''))[:90]} | "
                    f"条件:{str(c.get('conditions_text', ''))[:120]} | 部门:{c.get('implement_department')} | "
                    f"流程:{str(c.get('application_workflow', ''))[:110]}{contact_part}{doc_part}"
                )
            blocks.append("\n".join(lines))

        if session_household_memory and not family_groups:
            blocks.append(f"[当前会话已记录家庭记忆]\n{session_household_memory}")

        out = "\n\n".join(b for b in blocks if b)
        if len(out) <= max_chars:
            return out
        # 按行边界安全收束，绝不在句子或条目中间截断
        kept: list[str] = []
        used = 0
        for line in out.splitlines():
            if used + len(line) + 1 > max_chars:
                break
            kept.append(line)
            used += len(line) + 1
        return "\n".join(kept)

    @staticmethod
    def _build_offline_grounded_reply(
        *,
        user_text: str,
        overview: Optional[dict[str, Any]],
        detail_bundle: Optional[dict[str, Any]],
        cited_policies: list[dict[str, Any]],
        family_groups: list[dict[str, Any]],
        plan: dict[str, Any],
    ) -> str:
        """模型不可用时的离线兜底回答：基于库内检索结果拼装可追溯的中文说明。"""
        sections: list[str] = []

        if overview and plan["asks_overview"]:
            cat_str = "、".join(f"{c['category']}（{c['count']}条）" for c in overview["categories"][:8])
            file_str = "、".join(overview["file_names"]) if overview["file_names"] else "暂无已导入文件"
            sections.append(
                f"当前政策库共收录 **{overview['total_measures']}** 条帮扶措施（来自 {overview['total_files']} 份政策文件：{file_str}），"
                f"其中已签发激活规则 **{overview['approved_rules']}** 条、待校核 **{overview['pending_rules']}** 条。\n"
                f"主要帮扶分类包括：{cat_str}。"
            )
            if overview.get("region_detail"):
                rd = overview["region_detail"]
                sections.append(
                    f"其中直接标注适用「{rd['region']}」的地方专项政策有 **{rd['direct_count']}** 条（另可叠加享受江西省全省通用政策）。"
                )

        if detail_bundle and detail_bundle.get("primary"):
            p = detail_bundle["primary"]
            contact = " ".join(x for x in (p["contact_org_person"], p["contact_phone"]) if x).strip() or "资料未列明"
            sections.append(
                f"关于「**{p['measure_title']}**」（适用区域：{p['region_text']}｜分类：{p['category_1']}｜属性：{p['policy_attribute']}）：\n"
                f"1. **补贴/支持标准**：{p['amount_display']}\n"
                f"2. **适用对象与条件**：{p['target_groups_text']}；{p['conditions_text']}\n"
                f"3. **申领流程与经办部门**：{p['application_workflow']}（实施部门：{p['implement_department']}；联系方式：{contact}）"
            )
            if detail_bundle.get("regional_siblings"):
                sibs = "、".join(
                    f"{s['region_text']}（{s['amount_display']}）"
                    for s in detail_bundle["regional_siblings"][:4]
                )
                sections.append(f"对照其他地区版本：{sibs}。")

        if family_groups:
            fg = family_groups[0]
            verified = [x for x in fg["items"] if x["eligibility_status"] == "MATCHED_CONDITIONS"]
            direct_cnt = sum(1 for x in verified if not x.get("willingness_assisted"))
            will_cnt = sum(1 for x in verified if x.get("willingness_assisted"))
            leads = fg.get("policy_leads") or []
            pending_cnt = sum(
                1 for ld in leads
                if (ld.get("fit_verdict") or ld.get("_fit")) != "MISFIT"
                and ld.get("eligibility_status") not in ("SEMANTIC_MISFIT", "POLICY_UNVERIFIED")
            )
            total_cnt = len(verified) + pending_cnt
            breakdown = [f"符合已知条件 **{direct_cnt}** 项"]
            if will_cnt:
                breakdown.append(f"意向辅助推荐 **{will_cnt}** 项")
            if pending_cnt:
                breakdown.append(f"待核验 **{pending_cnt}** 项")
            sections.append(
                f"结合您提供的家庭情况（{fg['extracted_facts_summary']}），已完成确定性规则研判，"
                f"下方推荐表共 **{total_cnt}** 项（{'、'.join(breakdown)}；点击任意一行可查看政策分类、原件溯源与申领流程）。"
            )
            if pending_cnt:
                ver_lines = []
                for ld in leads:
                    if (ld.get("fit_verdict") or ld.get("_fit")) == "MISFIT" or ld.get("eligibility_status") in ("SEMANTIC_MISFIT", "POLICY_UNVERIFIED"):
                        continue
                    vs = str(ld.get("verification_summary") or "").strip()
                    if vs:
                        ver_lines.append(f"- **{ld.get('measure_title')}**：{vs}")
                    elif ld.get("missing_fields"):
                        ver_lines.append(f"- **{ld.get('measure_title')}**：需核验{'；'.join(str(x) for x in ld['missing_fields'][:2])}")
                if ver_lines:
                    sections.append("待核验事项明细：\n" + "\n".join(ver_lines))
            elif fg.get("pending_questions"):
                sections.append(f"建议进一步补充核实：{'；'.join(fg['pending_questions'])}。")

        if cited_policies and not detail_bundle:
            lines = []
            for idx, item in enumerate(cited_policies[:5], start=1):
                lines.append(
                    f"{idx}. **{item['measure_title']}**（{item['region_text']}｜{item['category_1']}｜标准：{item['amount_display']}）："
                    f"{item['conditions_text'][:80]}"
                )
            sections.append("为您从当前数据库中检索到以下相关政策：\n" + "\n".join(lines))
            sections.append("您可以继续追问其中任意一项（例如“第1条怎么申请？”），或补充您的所在县区和家庭成员情况做精确资格评估。")

        if not sections:
            sections.append(
                "暂未在政策库中匹配到与该问题直接对应的条款，您可以尝试更换关键词（如“雨露计划”“农村危房改造”“产业奖补”“小额信贷”），"
                "或提供所在县区及家庭具体成员、困难情况，以便直接为您评估可享政策。"
            )

        return "\n\n".join(sections)

    @classmethod
    async def respond(
        cls,
        db: AsyncSession,
        *,
        conv: Conversation,
        user_text: str,
        request_id: Optional[str] = None,
        focus_measure_id: Optional[str] = None,
        surveys: Optional[list[dict[str, Any]]] = None,
        family_resources: Optional[dict[str, Any]] = None,
        auxiliary_data: Optional[dict[str, Any]] = None,
        data_tables: Optional[list[dict[str, Any]]] = None,
        progress: Optional[Callable[[str], None]] = None,
        emit_text: Optional[Callable[[str], None]] = None,
    ) -> dict[str, Any]:
        """智能体单轮主流程：解析多轮指代与家庭上下文、全库检索或对齐智能帮扶推荐管线、生成完整回答与结构化引用。"""
        started = perf_counter()
        session_id = conv.session_id
        clean = user_text.strip()
        has_structured_extras = bool(surveys or family_resources or auxiliary_data or data_tables)

        if progress:
            progress("正在理解问题并加载对话记忆")

        # 1. 保存用户消息
        user_msg_id = f"MSG_U_{uuid.uuid4().hex[:10].upper()}"
        db.add(
            ConversationMessage(
                message_id=user_msg_id,
                session_id=session_id,
                role="user",
                message_type="TEXT",
                text=clean,
                request_id=request_id,
                created_at=datetime.now(timezone.utc),
            )
        )
        await db.flush()

        # 覆盖新建会话的默认占位标题（含“新建智能政策对话”），确保历史列表清晰可辨
        if conv.title in ("新建智能政策对话", "新建智能对话咨询", "新建家庭帮扶政策咨询"):
            compact_title = " ".join(clean.split())
            conv.title = compact_title[:26] + ("..." if len(compact_title) > 26 else "")

        # 2. 读取历史摘要、近期对话窗口与前序引用政策
        summary_digest, history_turns, recent_cited = await ContextBudgetManager.get_prompt_history(
            db, session_id
        )
        # 剔除刚写入的本轮 user_msg 自身，保留先前对话用于构造多轮 messages
        prior_turns = history_turns[:-1] if history_turns else []

        prev_snap = (
            await db.execute(
                select(SessionFamilyState).where(
                    SessionFamilyState.session_id == session_id,
                    SessionFamilyState.is_current == True,  # noqa: E712
                )
            )
        ).scalars().first()
        history_context = cls._extract_context_from_history(prior_turns, recent_cited, prev_snap)

        # 3. 先单独抽取当前轮次事实，再严格判定是否为上一轮已研判家庭的补充/假设续接（严禁把短句寒暄或政策咨询误并入旧家庭快照）
        turn_extracted = HouseholdFactExtractor.extract_facts_from_segment(
            clean,
            base_facts=None,
            structured_surveys=surveys,
            structured_resources=family_resources,
        )
        turn_admitted, _, _ = admit_household_facts(turn_extracted["raw_history"])
        is_continuation = cls._is_household_continuation(
            user_text=clean,
            focus_measure_id=focus_measure_id,
            recent_cited=recent_cited,
            prev_snap=prev_snap,
            turn_extracted=turn_extracted,
            turn_admitted=turn_admitted,
        )
        if is_continuation and prev_snap is not None:
            temp_extracted = HouseholdFactExtractor.extract_facts_from_segment(
                clean,
                base_facts=prev_snap.facts_json,
                structured_surveys=surveys,
                structured_resources=family_resources,
            )
            temp_admitted, _, _ = admit_household_facts(temp_extracted["raw_history"])
        else:
            temp_extracted = turn_extracted
            temp_admitted = turn_admitted

        plan = cls._plan_actions(
            user_text=clean,
            focus_measure_id=focus_measure_id,
            recent_cited=recent_cited,
            has_prev_household=is_continuation,
            extracted_facts=temp_extracted,
            eligibility_facts=temp_admitted,
            has_structured_extras=has_structured_extras,
            history_context=history_context,
            has_prior_turns=bool(prior_turns),
        )

        # 检查当前库是否为空
        total_measures = (
            await db.execute(select(func.count(PolicyMeasure.measure_id)))
        ).scalar() or 0

        overview: Optional[dict[str, Any]] = None
        scope_stats: Optional[dict[str, Any]] = None
        detail_bundle: Optional[dict[str, Any]] = None
        cited_policies: list[dict[str, Any]] = []
        family_groups: list[dict[str, Any]] = []
        evaluated_group: Optional[dict[str, Any]] = None
        tools_used: list[str] = []
        reranker_mode_used = "HYBRID_RRF_FALLBACK"
        match_task_id: Optional[str] = None

        if total_measures == 0:
            overview = await PolicyKnowledgeTools.get_catalog_overview(db)
            tools_used.append("get_catalog_overview")
        else:
            if plan["asks_overview"]:
                if progress:
                    progress("查询政策数据库全貌统计")
                overview = await PolicyKnowledgeTools.get_catalog_overview(
                    db,
                    region_hint=plan["region_hint"],
                    category_hint=plan["category_hint"],
                )
                tools_used.append("get_catalog_overview")

            if plan["asks_detail"]:
                if progress:
                    progress("查阅政策原文详情与申领流程")
                detail_title_query = None if plan["ref_measure_id"] else clean
                detail_bundle = await PolicyKnowledgeTools.get_policy_detail_by_ref(
                    db,
                    measure_id=plan["ref_measure_id"],
                    title_text=detail_title_query,
                    region_hint=plan["region_hint"],
                )
                if detail_bundle.get("primary"):
                    tools_used.append("get_policy_detail_by_ref")
                    cited_policies.append(detail_bundle["primary"])

            if plan["asks_recommend"]:
                if progress:
                    progress("结合家庭情况匹配政策与核验资格（对齐智能帮扶推荐引擎）")
                is_hypothetical = any(kw in clean for kw in ("假设", "如果", "假如", "要是没有"))
                segments = (
                    [{"family_ref_id": prev_snap.family_ref_id if prev_snap else "F01",
                      "family_display_name": prev_snap.family_display_name if prev_snap else "当前咨询家庭",
                      "raw_segment": clean}]
                    if is_continuation
                    else (
                        HouseholdFactExtractor.classify_intent_and_split(
                            clean, has_existing_families=False
                        ).get("segments")
                        or []
                    )
                )
                if not segments:
                    segments = [{"family_ref_id": "F01", "family_display_name": "当前咨询家庭", "raw_segment": clean}]

                for seg_idx, seg in enumerate(segments):
                    f_ref = seg.get("family_ref_id") or f"F{seg_idx + 1:02d}"
                    f_name = seg.get("family_display_name") or "当前咨询家庭"
                    seg_raw = seg.get("raw_segment") or clean
                    base_facts = None
                    if is_continuation and prev_snap and seg_idx == 0:
                        base_facts = prev_snap.facts_json
                        f_name = prev_snap.family_display_name or f_name
                        if base_facts.get("extraction_revision") != FACT_EXTRACTION_REVISION and base_facts.get("raw_history"):
                            replayed = None
                            for previous_text in base_facts["raw_history"]:
                                replayed = HouseholdFactExtractor.extract_facts_from_segment(previous_text, replayed)
                            base_facts = replayed

                    # 与「智能帮扶推荐」完全一致：data_tables 交由大模型跨表融合，规则底座仅解析主档与常规辅助项
                    single_seg = len(segments) == 1
                    chat_rule_aux = ""
                    if single_seg and not data_tables:
                        chat_rule_aux, _ = format_auxiliary_and_survey_context(
                            raw_text=seg_raw,
                            structured_fam=None,
                            auxiliary_data=auxiliary_data,
                            data_tables=None,
                            surveys=surveys,
                            family_resources=family_resources,
                        )
                    chat_aux_text, _ = format_auxiliary_and_survey_context(
                        raw_text=seg_raw,
                        structured_fam=None,
                        auxiliary_data=auxiliary_data if single_seg else None,
                        data_tables=data_tables if single_seg else None,
                        surveys=surveys if single_seg else None,
                        family_resources=family_resources if single_seg else None,
                    )
                    effective_seg_text = "\n".join(p for p in (seg_raw, chat_rule_aux) if p).strip()
                    updated_facts = HouseholdFactExtractor.extract_facts_from_segment(
                        effective_seg_text,
                        base_facts=base_facts,
                        structured_surveys=surveys if single_seg else None,
                        structured_resources=family_resources if single_seg else None,
                    )
                    eligibility_facts, fact_evidence, fact_questions = admit_household_facts(
                        updated_facts["raw_history"]
                    )
                    if updated_facts.get("survey_profile"):
                        eligibility_facts["survey_profile"] = updated_facts["survey_profile"]
                    if updated_facts.get("labor_capacity") and not eligibility_facts.get("labor_capacity"):
                        eligibility_facts["labor_capacity"] = updated_facts["labor_capacity"]
                    if updated_facts.get("pension_insurance_enrolled") is not None and eligibility_facts.get("pension_insurance_enrolled") is None:
                        eligibility_facts["pension_insurance_enrolled"] = updated_facts["pension_insurance_enrolled"]
                    if updated_facts.get("confirmed_out_of_province_work") is not None and eligibility_facts.get("confirmed_out_of_province_work") is None:
                        eligibility_facts["confirmed_out_of_province_work"] = updated_facts["confirmed_out_of_province_work"]

                    updated_facts["need_categories"] = list(dict.fromkeys([
                        *updated_facts["need_categories"],
                        *_derive_categories_from_facts(eligibility_facts),
                    ]))
                    updated_facts["qualification_facts"] = eligibility_facts
                    updated_facts["qualification_evidence"] = fact_evidence
                    updated_facts["summary_text"] = HouseholdFactExtractor.format_facts_summary({
                        **eligibility_facts,
                        "need_categories": updated_facts["need_categories"],
                        "survey_profile": updated_facts.get("survey_profile"),
                    })
                    full_raw_text = "\n".join(updated_facts.get("raw_history") or [seg_raw])
                    updated_facts, eligibility_facts, fact_questions, search_text, extract_trace = await apply_llm_fact_enrichment(
                        db,
                        fam=None,
                        raw_text=full_raw_text,
                        extracted_facts=updated_facts,
                        eligibility_facts=eligibility_facts,
                        fact_questions=fact_questions,
                        auxiliary_text=chat_aux_text,
                        data_tables=data_tables if single_seg else None,
                        surveys=surveys if single_seg else None,
                        family_resources=family_resources if single_seg else None,
                        is_chat=True,
                    )

                    # 与「智能帮扶推荐」保持一致：非明确排除的困难家庭内部默认按监测口径参与资格匹配，
                    # 但通过 display_identities / _default_monitor_injected 控制回答中不暴露未提及的系统默认监测身份
                    _, _sf_normal = assess_household_difficulty(eligibility_facts, full_raw_text)
                    _sf_is_aid = not _sf_normal and not is_explicitly_excluded_from_aid(full_raw_text)
                    _sf_explicit_identities = list(dict.fromkeys(eligibility_facts.get("identities") or []))
                    _sf_default_monitor = bool(
                        _sf_is_aid and "监测对象(防止返贫致贫对象)" not in _sf_explicit_identities
                    )
                    _sf_identities = list(dict.fromkeys([
                        *_sf_explicit_identities,
                        *(("监测对象(防止返贫致贫对象)",) if _sf_is_aid else ()),
                    ]))
                    search_facts = {
                        **updated_facts,
                        **eligibility_facts,
                        "identities": _sf_identities,
                        "display_identities": _sf_explicit_identities,
                        **({"_default_monitor_injected": True} if _sf_default_monitor else {}),
                        "need_categories": updated_facts["need_categories"],
                        "summary_text": updated_facts["summary_text"],
                    }
                    if eligibility_facts.get("region"):
                        search_facts["region"] = eligibility_facts["region"]
                    elif plan["region_hint"]:
                        search_facts["region"] = plan["region_hint"]

                    if seg_idx == 0:
                        if not is_hypothetical and prev_snap:
                            prev_snap.is_current = False
                        db.add(
                            SessionFamilyState(
                                snapshot_id=f"FS_{uuid.uuid4().hex[:10].upper()}",
                                session_id=session_id,
                                family_ref_id=f_ref,
                                family_display_name=f_name,
                                scenario_id=f"SCEN_{uuid.uuid4().hex[:6].upper()}" if is_hypothetical else None,
                                facts_json=updated_facts,
                                version=(prev_snap.version + 1) if prev_snap else 1,
                                is_current=(not is_hypothetical),
                            )
                        )

                    eval_out = await evaluate_family_recommendations(
                        db,
                        search_facts=search_facts,
                        eligibility_facts=eligibility_facts,
                        raw_query_text=search_text,
                        raw_segment=full_raw_text,
                        fact_questions=fact_questions,
                        focus_measure_id=focus_measure_id,
                        progress=progress,
                        explicit_matcher=explicit_policy_reference,
                        extract_status=str(extract_trace.get("chat_extract_status") or ""),
                    )
                    reranker_mode_used = eval_out["reranker_mode"]
                    eval_trace = eval_out.get("pipeline_trace") or {}
                    eval_trace["chat_extract_status"] = extract_trace.get("chat_extract_status")
                    _fg_facts = search_facts if not is_hypothetical else updated_facts
                    _fg_survey = _fg_facts.get("survey_profile") if isinstance(_fg_facts.get("survey_profile"), dict) else None
                    _fg_aux_insights = list(
                        _fg_facts.get("auxiliary_insights")
                        or ((updated_facts.get("retrieval_clues") or {}).get("auxiliary_insights") if isinstance(updated_facts.get("retrieval_clues"), dict) else [])
                        or []
                    )
                    grp = {
                        "family_ref_id": f_ref,
                        "family_display_name": f_name,
                        "extracted_facts_summary": updated_facts.get("summary_text", ""),
                        "household_facts": _fg_facts,
                        "survey_profile": _fg_survey,
                        "auxiliary_insights": _fg_aux_insights,
                        "advisories": _pension_advisories_from_clues(updated_facts.get("retrieval_clues")),
                        "policy_count": len(eval_out["items"]),
                        "items": eval_out["items"],
                        "policy_leads": eval_out["policy_leads"],
                        "pending_questions": eval_out["pending_questions"],
                        "coverage_gaps": eval_out.get("coverage_gaps") or [],
                        "pipeline_trace": eval_trace,
                    }
                    if evaluated_group is None:
                        evaluated_group = grp
                    if eval_out["items"] or eval_out["policy_leads"]:
                        family_groups.append(grp)

                tools_used.append("evaluate_household_aid")
                if family_groups:
                    match_task_id = f"MATCH_{uuid.uuid4().hex[:10].upper()}"
                    db.add(
                        MatchTask(
                            task_id=match_task_id,
                            session_id=session_id,
                            request_id=request_id,
                            assessment_date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                            catalog_revision=1,
                            reranker_mode=reranker_mode_used,
                            state="COMPLETED",
                            result_json={
                                "match_task_id": match_task_id,
                                "reranker_mode": reranker_mode_used,
                                "family_groups": family_groups,
                            },
                        )
                    )

                # 将推荐结果前几项也纳入引用政策，以便下轮追问“第1条怎么申请”
                combined_rec = [
                    item
                    for fg in family_groups
                    for item in [*fg["items"], *fg["policy_leads"]]
                ][:8]
                if combined_rec and not detail_bundle:
                    rec_ids = list(dict.fromkeys(r["measure_id"] for r in combined_rec))
                    rec_rows = (
                        await db.execute(
                            select(PolicyMeasureVersion, PolicyMeasure, PolicyRuleVersion)
                            .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
                            .outerjoin(PolicyRuleVersion, PolicyRuleVersion.version_id == PolicyMeasureVersion.version_id)
                            .where(PolicyMeasure.measure_id.in_(rec_ids))
                        )
                    ).all()
                    cards_by_id = {c["measure_id"]: c for c in await _hydrate_policy_cards(db, rec_rows)}
                    for mid in rec_ids:
                        if mid in cards_by_id and all(c["measure_id"] != mid for c in cited_policies):
                            cited_policies.append(cards_by_id[mid])

            if plan["asks_search"] or (
                not plan.get("asks_chitchat") and not detail_bundle and not evaluated_group and not overview
            ):
                if progress:
                    progress("检索政策全库与原件知识")
                # 追问场景下把上轮核心主题并入检索语句，避免“还有吗/条件是什么”检索失焦
                effective_query = clean
                if plan.get("is_followup") and len(_clean_search_keywords(clean)) <= 2:
                    topic_parts = [
                        plan.get("region_hint") or "",
                        plan.get("category_hint") or "",
                        (history_context.get("last_cited_titles") or [""])[0],
                        history_context.get("last_user_query", "")[:60],
                        clean,
                    ]
                    effective_query = " ".join(p for p in topic_parts if p).strip() or clean

                scope_stats = await PolicyKnowledgeTools.get_query_scope_stats(
                    db,
                    region=plan["region_hint"],
                    category=plan["category_hint"],
                )
                search_results = await PolicyKnowledgeTools.search_all_policies(
                    db,
                    effective_query,
                    region=plan["region_hint"],
                    category=plan["category_hint"],
                    limit=10,
                )
                if search_results:
                    tools_used.append("search_all_policies")
                    for card in search_results:
                        if all(c["measure_id"] != card["measure_id"] for c in cited_policies):
                            cited_policies.append(card)

        # 4. 组装永不断裂的结构化全库证据并调用智能体对话模型（大幅放宽输出上限避免截断）
        if progress:
            progress("结合全库证据生成智能解答与建议")

        session_household_memory = ""
        if prev_snap and not family_groups:
            snap_summary = (prev_snap.facts_json or {}).get("summary_text", "")
            if snap_summary:
                session_household_memory = f"{prev_snap.family_display_name or '当前咨询家庭'}：{snap_summary}"

        evidence_text = cls._format_evidence_for_prompt(
            overview=overview,
            scope_stats=scope_stats,
            detail_bundle=detail_bundle,
            cited_policies=cited_policies,
            family_groups=family_groups,
            session_household_memory=session_household_memory,
            max_chars=8000,
        )

        system_msg = AGENT_SYSTEM_PROMPT
        if summary_digest:
            system_msg += f"\n\n【前序长历史滚动摘要】：{summary_digest}"
        if recent_cited:
            prev_list = "；".join(
                f"第{i}条:{c.get('measure_title')}({c.get('region_text')})"
                for i, c in enumerate(recent_cited[:10], start=1)
            )
            system_msg += f"\n【上一轮提到的政策序号映射】：{prev_list}"

        llm_messages: list[dict[str, str]] = [{"role": "system", "content": system_msg}]
        if prior_turns:
            # 独立全新多户/整户建档输入仅保留最近 2 条上下文防止旧家庭干扰；其余对话保留最近 10 条（5 轮）完整连贯记忆
            if plan["asks_recommend"] and not is_continuation:
                llm_messages.extend(prior_turns[-2:])
            else:
                llm_messages.extend(prior_turns[-10:])

        if plan.get("asks_chitchat") and not evidence_text:
            user_prompt_content = clean
        else:
            user_prompt_content = (
                f"用户问题：{clean}\n\n"
                f"<database_evidence>\n{evidence_text}\n</database_evidence>\n\n"
                "请严格基于以上数据库证据完整作答，条理清晰、序号连续无重叠，不要中途截断。"
            )
        llm_messages.append({"role": "user", "content": user_prompt_content})

        if emit_text:
            # 真流式：模型每生成一个片段就推送到页面，同时缓存用于落库。
            streamed: list[str] = []
            stream_interrupted = False
            stream_offline = False
            try:
                async for chunk in ModelGateway.chat_messages_stream(
                    db, messages=llm_messages, max_tokens=3072,
                    temperature=0.25, timeout_sec=60.0,
                ):
                    if chunk is None:
                        stream_offline = True
                        continue
                    if chunk:
                        streamed.append(chunk)
                        emit_text(chunk)
            except Exception as exc:
                logger.warning("agent.stream_error error_type=%s", type(exc).__name__)
                stream_interrupted = True
            reply_text = "".join(streamed)
            llm_mode = "ONLINE_AGENT_LLM"
            if stream_interrupted and reply_text.strip():
                notice = "\n\n（回答不完整：模型输出中断，以上为已生成部分，请以政策原件核实。）"
                reply_text += notice
                emit_text(notice)
                llm_mode = "STREAM_INTERRUPTED"
            elif not reply_text.strip():
                if not stream_offline:
                    reply_text = await ModelGateway.chat_messages(
                        db, messages=llm_messages, max_tokens=3072,
                        temperature=0.25, timeout_sec=60.0,
                    )
                if not reply_text or not reply_text.strip():
                    if family_groups:
                        llm_mode = "DETERMINISTIC_EVIDENCE_FALLBACK"
                        reply_text = cls._build_offline_grounded_reply(
                            user_text=clean,
                            overview=overview,
                            detail_bundle=detail_bundle,
                            cited_policies=cited_policies,
                            family_groups=family_groups,
                            plan=plan,
                        )
                    else:
                        llm_mode = "CHAT_MODEL_UNAVAILABLE"
                        reply_text = "主模型对话服务暂时不可用，请稍后重试。您的输入已保留，若需进行家庭帮扶政策匹配，请补充所在县区及家庭成员、困难情况。"
                emit_text(reply_text)
        else:
            reply_text = await ModelGateway.chat_messages(
                db, messages=llm_messages, max_tokens=3072, temperature=0.25, timeout_sec=60.0
            )
            llm_mode = "ONLINE_AGENT_LLM"
            if not reply_text or not reply_text.strip():
                if family_groups:
                    llm_mode = "DETERMINISTIC_EVIDENCE_FALLBACK"
                    reply_text = cls._build_offline_grounded_reply(
                        user_text=clean,
                        overview=overview,
                        detail_bundle=detail_bundle,
                        cited_policies=cited_policies,
                        family_groups=family_groups,
                        plan=plan,
                    )
                else:
                    llm_mode = "CHAT_MODEL_UNAVAILABLE"
                    reply_text = "主模型对话服务暂时不可用，请稍后重试。您的输入已保留，若需进行家庭帮扶政策匹配，请补充所在县区及家庭成员、困难情况。"

        if family_groups and reply_text:
            from app.domain.matching.attribution import _strip_default_monitor_identity_phrase
            _first_hf = family_groups[0].get("household_facts") if isinstance(family_groups[0].get("household_facts"), dict) else {}
            if _first_hf.get("_default_monitor_injected"):
                reply_text = _strip_default_monitor_identity_phrase(reply_text, _first_hf)

        assistant_msg_id = f"MSG_A_{uuid.uuid4().hex[:10].upper()}"
        payload = {
            "agent_identity": AGENT_IDENTITY,
            "llm_mode": llm_mode,
            "preserved_input": clean if llm_mode == "CHAT_MODEL_UNAVAILABLE" else None,
            "tools_used": list(dict.fromkeys(tools_used)),
            "cited_policies": cited_policies[:10],
            "catalog_overview": overview,
            "scope_stats": scope_stats,
            "match_task_id": match_task_id,
            "reranker_mode": reranker_mode_used if family_groups else None,
            "family_groups": family_groups,
        }
        msg_type = (
            "MULTI_FAMILY_RECOMMENDATIONS"
            if len(family_groups) > 1
            else ("POLICY_RECOMMENDATIONS" if family_groups else "TEXT")
        )
        db.add(
            ConversationMessage(
                message_id=assistant_msg_id,
                session_id=session_id,
                role="assistant",
                message_type=msg_type,
                text=reply_text.strip(),
                structured_payload=payload,
                request_id=request_id,
            )
        )

        conv.summary_text = (
            family_groups[0]["extracted_facts_summary"][:120]
            if family_groups
            else f"智能对话 · {clean[:80]}"
        )
        conv.token_used += ContextBudgetManager.estimate_tokens(clean + reply_text) + 180
        conv.updated_at = datetime.now(timezone.utc)
        ctx = await ContextBudgetManager.compute_and_maybe_compress(db, conv, "")
        await db.commit()

        logger.info(
            "agent.completed session_id=%s tools=%s mode=%s cited=%d families=%d duration_ms=%.0f",
            session_id,
            ",".join(payload["tools_used"]),
            llm_mode,
            len(cited_policies),
            len(family_groups),
            (perf_counter() - started) * 1000,
        )

        return {
            "message_id": assistant_msg_id,
            "session_id": session_id,
            "role": "assistant",
            "message_type": msg_type,
            "text": reply_text.strip(),
            "match_task_id": match_task_id,
            "reranker_mode": reranker_mode_used if family_groups else None,
            "family_groups": family_groups,
            "structured_payload": payload,
            "context_usage": ctx,
            "created_at": datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S"),
        }

