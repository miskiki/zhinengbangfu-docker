"""Policy & Aid Advisory Agent for full-database intelligent conversation."""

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
from app.domain.matching.recommendations import explicit_policy_reference
from app.domain.matching.recommender_service import apply_llm_fact_enrichment, evaluate_family_recommendations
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
1. **严禁每次回复都做自我介绍或寒暄开场**（严禁以“您好，我是知策政策顾问智能体…”“作为您的政策顾问…”等开头；仅当用户明确询问“你是谁/你能做什么”时才简要说明职责），每轮直接切入正题作答。
2. 必须严格依据本次提供的 <database_evidence> 中的真实数据库记录作答，严禁编造任何政策名称、文号、补贴金额、经办部门、电话号码或办理时限。
3. 回答应当务实、自然、直击重点：
   - 查询政策时，标明政策名称、适用区域、标准与核心条件；
   - 咨询申请方式/流程时，清晰列出适用条件、办理流程、实施/经办部门与联系电话（若原表未列明则如实告知“原表未列明”）；
   - 当 <database_evidence> 中包含 `household_evaluation` 时，这是系统统一资格匹配引擎的正式研判结果：请直接结合该户和成员的真实情况，自然说明建议落实的政策、适用成员与依据，并区分“已符合条件（matched_items）”与“待核实线索（policy_leads/pending_questions）”，严禁偏离或编造未在清单中的推荐；
   - 支持连续追问与上下文指代，结合前序对话给出连贯建议；排版自然清晰，避免滥用分割线（如 *** / ---）。"""

CN_ORDINAL_MAP = {
    "1": 1, "一": 1, "首": 1, "第一": 1,
    "2": 2, "二": 2, "两": 2, "第二": 2,
    "3": 3, "三": 3, "第三": 3,
    "4": 4, "四": 4, "第四": 4,
    "5": 5, "五": 5, "第五": 5,
    "6": 6, "六": 6, "第六": 6,
    "7": 7, "七": 7, "第七": 7,
    "8": 8, "八": 8, "第八": 8,
}


def _clean_search_keywords(text: str) -> list[str]:
    stop = {
        "请问", "一下", "帮我", "查询", "查一下", "看看", "有哪些", "有什么", "是什么",
        "怎么", "如何", "需要", "什么", "材料", "流程", "申请", "办理", "政策", "帮扶",
        "措施", "标准", "多少", "可以", "能否", "能不能", "符合", "条件", "告诉我",
        "目前", "现在", "系统", "数据库", "里面", "当前", "这个", "那个", "这条", "那条",
        "第一条", "第二条", "第三条", "第四条", "第五条", "介绍", "详细", "说明",
    }
    raw_tokens = fast_chinese_tokens(text)
    keywords = [t for t in raw_tokens if len(t) >= 2 and t not in stop]
    for trigger_words, expansions, cat in DOMAIN_SYNONYM_GROUPS:
        if any(tw in text for tw in trigger_words):
            keywords.append(cat)
            keywords.extend(expansions[:3])
    return list(dict.fromkeys(keywords))[:10]


def _serialize_policy_card(
    pm: PolicyMeasure,
    pmv: PolicyMeasureVersion,
    prv: Optional[PolicyRuleVersion],
    doc: Optional[PolicyDocument] = None,
    src_ref: Optional[PolicySourceRef] = None,
) -> dict[str, Any]:
    wf = pmv.workflow_spec or {}
    amt = pmv.amount_spec or {}
    amt_display = str(amt.get("display_text") or amt.get("standard_value") or "按政策规定核定")
    return {
        "measure_id": pm.measure_id,
        "version_id": pmv.version_id,
        "measure_title": pm.canonical_name,
        "category_1": pm.category_1,
        "category_2": pm.category_2 or "",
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
    """Deterministic database tools used by the PolicyAdvisorAgent."""

    @staticmethod
    async def get_catalog_overview(
        db: AsyncSession,
        region_hint: Optional[str] = None,
    ) -> dict[str, Any]:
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
            region_detail = {
                "region": region_hint,
                "direct_count": int(r_count),
                "sample_policies": await _hydrate_policy_cards(db, r_rows),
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
        }

    @staticmethod
    async def search_all_policies(
        db: AsyncSession,
        query: str,
        *,
        region: Optional[str] = None,
        category: Optional[str] = None,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        keywords = _clean_search_keywords(query)
        matched_rows: list[tuple[PolicyMeasureVersion, PolicyMeasure, Optional[PolicyRuleVersion]]] = []
        seen_versions: set[str] = set()

        # 1. 精确条件 + 关键词/文号/实施部门 SQL 检索（覆盖全部 9,483+ 条库内记录）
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
            for kw in keywords[:6]:
                like = f"%{kw}%"
                or_clauses.extend([
                    PolicyMeasure.canonical_name.ilike(like),
                    PolicyMeasure.category_1.ilike(like),
                    PolicyMeasure.category_2.ilike(like),
                    PolicyMeasureVersion.target_groups_text.ilike(like),
                    PolicyMeasureVersion.conditions_text.ilike(like),
                    PolicyMeasureVersion.content_text.ilike(like),
                    PolicyMeasureVersion.region_text.ilike(like),
                ])
            stmt = stmt.where(or_(*or_clauses))

        sql_rows = (await db.execute(stmt.limit(60))).all()

        # 若带关键词检索还同时命中了文档文号/发文单位或原始全字段，则补充检索 PolicySourceRef / PolicyDocument
        if keywords and len(sql_rows) < limit:
            doc_like_clauses = []
            for kw in keywords[:4]:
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
                    .where(or_(*doc_like_clauses))
                    .limit(12)
                )
            ).all()
            sql_rows.extend(doc_rows)

        # 按关键词命中度与地区精确匹配度排序
        scored_sql: list[tuple[float, tuple[PolicyMeasureVersion, PolicyMeasure, Optional[PolicyRuleVersion]]]] = []
        for pmv, pm, prv in sql_rows:
            if pmv.version_id in seen_versions:
                continue
            seen_versions.add(pmv.version_id)
            haystack = " ".join([
                pm.canonical_name or "",
                pm.category_1 or "",
                pm.category_2 or "",
                pmv.region_text or "",
                pmv.target_groups_text or "",
                pmv.conditions_text or "",
                pmv.content_text or "",
            ])
            score = 0.0
            for kw in keywords:
                if kw in (pm.canonical_name or ""):
                    score += 4.0
                if kw in haystack:
                    score += 1.5
            if region and region in (pmv.region_text or ""):
                score += 3.5
            elif "全省" in (pmv.region_text or "") or (pmv.region_text or "") == "江西省":
                score += 1.0
            if prv and prv.status == "APPROVED":
                score += 0.5
            scored_sql.append((score, (pmv, pm, prv)))

        scored_sql.sort(key=lambda pair: pair[0], reverse=True)
        matched_rows = [row for _, row in scored_sql[:limit]]

        # 2. 若 SQL 匹配不足或属于语义型问题，补充三路混合向量检索
        if len(matched_rows) < limit:
            sem_facts = {
                "region": region,
                "need_categories": [category] if category else [],
                "poverty_causes": [],
                "health_tags": [],
                "summary_text": query,
            }
            candidates, _ = await HybridPolicyRetriever.retrieve_candidates(
                db,
                family_facts=sem_facts,
                raw_query_text=query,
            )
            for cand in candidates:
                pmv, pm, prv = cand["pmv"], cand["pm"], cand["prv"]
                if pmv.version_id in seen_versions:
                    continue
                seen_versions.add(pmv.version_id)
                matched_rows.append((pmv, pm, prv))
                if len(matched_rows) >= limit:
                    break

        return await _hydrate_policy_cards(db, matched_rows[:limit])

    @staticmethod
    async def get_policy_detail_by_ref(
        db: AsyncSession,
        *,
        measure_id: Optional[str] = None,
        title_text: Optional[str] = None,
    ) -> dict[str, Any]:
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
            # 优先全名匹配，其次包含匹配
            all_rows = (
                await db.execute(
                    select(PolicyMeasureVersion, PolicyMeasure, PolicyRuleVersion)
                    .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
                    .outerjoin(PolicyRuleVersion, PolicyRuleVersion.version_id == PolicyMeasureVersion.version_id)
                    .limit(1000)
                )
            ).all()
            for pmv, pm, prv in all_rows:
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
        if not recent_cited:
            return None
        m = re.search(r"(?:第\s*([1-8一二三四五六七八])\s*(?:条|项|个)|(?:刚刚|刚才|上面|上一条)(?:说的|提到的|那个|这项)?)", text)
        if not m:
            return None
        if m.group(1):
            idx = CN_ORDINAL_MAP.get(m.group(1), 1) - 1
        else:
            idx = 0
        if 0 <= idx < len(recent_cited):
            return recent_cited[idx].get("measure_id")
        return None

    @staticmethod
    def _detect_category_hint(text: str) -> Optional[str]:
        categories = (
            "健康帮扶", "就业帮扶", "义务教育保障", "其他教育帮扶",
            "综合保障", "产业帮扶", "金融帮扶", "住房安全保障",
            "饮水安全保障", "公益岗位帮扶", "因灾救助", "社会帮扶",
        )
        for cat in categories:
            if cat in text:
                return cat
        for trigger_words, _, cat in DOMAIN_SYNONYM_GROUPS:
            if any(tw in text for tw in trigger_words):
                return cat
        return None

    # 仅当用户描述的是“自己/某户具体家庭”的情况时才允许触发帮扶计划推荐。
    # 单纯提及“低保/特困/脱贫户”等政策类别词（如“什么是低保”“低保怎么申请”）
    # 属于政策咨询，不应被误判为家庭匹配请求而渲染「智能帮扶计划推荐表」。
    _PERSONAL_HOUSEHOLD_ANCHOR = re.compile(
        r"我家|我们家|我们户|我今年|我是|本人|户主|家里|家中|家庭成员|"
        r"这户|该户|一户|老人|孩子|儿子|女儿|之子|之女|配偶|妻子|丈夫|我妈|我爸|我父亲|我母亲|"
        r"户内|整户|全家|一、家庭基本情况|三保障|家庭年收入|家庭人均收入|刚性支出"
    )
    _EXPLICIT_RECOMMEND_INTENT = re.compile(
        r"帮我匹配|帮我推荐|能享受(?:什么|哪些|哪些政策)?|可以申请什么|推荐帮扶|帮扶建议|"
        r"符合什么(?:政策|条件|帮扶)|适合(?:申请|办理|享受)|推荐(?:哪些|什么)?(?:政策|帮扶|措施)"
    )

    @classmethod
    def _has_personal_household_context(cls, text: str) -> bool:
        """Whether the query describes a concrete household rather than just
        naming a policy topic. Prevents generic policy questions from falsely
        generating a household recommendation table."""
        clean = (text or "").strip()
        if not clean:
            return False
        if cls._EXPLICIT_RECOMMEND_INTENT.search(clean):
            return True
        if cls._PERSONAL_HOUSEHOLD_ANCHOR.search(clean):
            return True
        # 具体地区 + 身份/成员事实，例如“上犹县脱贫户，户主72岁…”。
        if extract_region(clean) and re.search(
            r"脱贫户|脱贫人口|监测对象|监测户|低保户|低保对象|特困|残疾|"
            r"\d+\s*岁|在读|在校|患病|患大病|住院|透析",
            clean,
        ):
            return True
        return False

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
    ) -> dict[str, Any]:
        clean = user_text.strip()
        region_hint = extract_region(clean)
        category_hint = cls._detect_category_hint(clean)
        ref_measure_id = focus_measure_id or cls._resolve_ordinal_reference(clean, recent_cited)

        asks_overview = bool(
            re.search(
                r"多少(?:条|项|份)|一共有|总共有|全部政策|全库|哪些分类|哪几类|覆盖哪些|数据库.*?(?:有|存了|包括)|导入了哪些|你能做什么|你是谁",
                clean,
            )
        )
        asks_detail = bool(
            ref_measure_id
            or re.search(r"怎么申请|如何申请|申请方式|办理流程|所需材料|找哪个部门|联系方式|电话|怎么领|详细说说|具体标准|资格条件", clean)
        )
        asks_search = bool(
            re.search(
                r"查(?:一)?下|查询|搜索|有哪些|有什么|包括哪些|政策|补贴|补助|标准|文号|待遇|救助|贷款|雨露计划|低保|特困",
                clean,
            )
        )
        has_household_signal = _has_substantive_household_signal(extracted_facts, eligibility_facts)
        has_personal_context = cls._has_personal_household_context(clean)
        asks_recommend = bool(
            has_household_signal
            and (
                has_personal_context
                or len(extracted_facts.get("members") or []) > 0
                or (len(extracted_facts.get("identities") or []) > 0 and bool(region_hint or has_prev_household))
            )
        )
        if has_prev_household and (
            has_household_signal
            or re.search(r"补充|更正|如果|假设|那我家|我妈|我爸|孩子|儿子|女儿|配偶|还在|另外", clean)
        ):
            asks_recommend = True

        # 当已触发家庭推荐时，不再同时做泛化关键词检索，避免无关政策结果干扰统一推荐策略
        if asks_recommend and not asks_detail and not asks_overview:
            asks_search = False

        # 若未触发任何特定分支，默认做全库政策检索以尽量回答用户
        if not (asks_overview or asks_detail or asks_search or asks_recommend):
            asks_search = True

        return {
            "asks_overview": asks_overview,
            "asks_detail": asks_detail,
            "asks_search": asks_search,
            "asks_recommend": asks_recommend,
            "region_hint": region_hint,
            "category_hint": category_hint,
            "ref_measure_id": ref_measure_id,
        }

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
            leads = fg.get("policy_leads") or []
            sections.append(
                f"结合您描述的家庭情况（{fg['extracted_facts_summary']}），已为您执行规则核验："
                f"命中已知条件 **{len(verified)}** 项，可对照核验政策线索 **{len(leads)}** 项（详见下方推荐清单，点击任意一行可查看原件与申领流程）。"
            )
            if fg.get("pending_questions"):
                sections.append(f"建议进一步补充确认：{'；'.join(fg['pending_questions'])}。")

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
        progress: Optional[Callable[[str], None]] = None,
        emit_text: Optional[Callable[[str], None]] = None,
    ) -> dict[str, Any]:
        started = perf_counter()
        session_id = conv.session_id
        clean = user_text.strip()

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
            )
        )
        await db.flush()

        if conv.title in ("新建智能对话咨询", "新建家庭帮扶政策咨询"):
            conv.title = clean[:26] + ("..." if len(clean) > 26 else "")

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

        # 3. 先做意图路由与新旧家庭边界切分（若用户粘贴了新家庭档案，绝不混用上一轮旧家庭快照）
        routing = HouseholdFactExtractor.classify_intent_and_split(
            clean, has_existing_families=bool(prev_snap)
        )
        route_intent = routing["intent"]
        is_continuation = route_intent in ("UPDATE_FACTS", "HYPOTHETICAL") and prev_snap is not None
        temp_base = prev_snap.facts_json if is_continuation else None
        temp_extracted = HouseholdFactExtractor.extract_facts_from_segment(
            clean, base_facts=temp_base
        )
        temp_admitted, _, _ = admit_household_facts(temp_extracted["raw_history"])
        plan = cls._plan_actions(
            user_text=clean,
            focus_measure_id=focus_measure_id,
            recent_cited=recent_cited,
            has_prev_household=is_continuation,
            extracted_facts=temp_extracted,
            eligibility_facts=temp_admitted,
        )

        # 检查当前库是否为空
        total_measures = (
            await db.execute(select(func.count(PolicyMeasure.measure_id)))
        ).scalar() or 0

        overview: Optional[dict[str, Any]] = None
        detail_bundle: Optional[dict[str, Any]] = None
        cited_policies: list[dict[str, Any]] = []
        family_groups: list[dict[str, Any]] = []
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
                    db, region_hint=plan["region_hint"]
                )
                tools_used.append("get_catalog_overview")

            if plan["asks_detail"]:
                if progress:
                    progress("查阅政策原文详情与申领流程")
                detail_bundle = await PolicyKnowledgeTools.get_policy_detail_by_ref(
                    db,
                    measure_id=plan["ref_measure_id"],
                    title_text=None if plan["ref_measure_id"] else clean,
                )
                if detail_bundle.get("primary"):
                    tools_used.append("get_policy_detail_by_ref")
                    cited_policies.append(detail_bundle["primary"])

            if plan["asks_recommend"]:
                if progress:
                    progress("结合家庭情况匹配政策与核验资格")
                is_hypothetical = route_intent == "HYPOTHETICAL" or any(kw in clean for kw in ("假设", "如果", "假如", "要是没有"))
                base_facts = None
                if is_continuation and prev_snap:
                    base_facts = prev_snap.facts_json
                    if base_facts.get("extraction_revision") != FACT_EXTRACTION_REVISION and base_facts.get("raw_history"):
                        replayed = None
                        for previous_text in base_facts["raw_history"]:
                            replayed = HouseholdFactExtractor.extract_facts_from_segment(previous_text, replayed)
                        base_facts = replayed
                updated_facts = HouseholdFactExtractor.extract_facts_from_segment(
                    clean, base_facts=base_facts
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
                    *(["健康帮扶"] if eligibility_facts.get("has_medical_need") or "因病" in (eligibility_facts.get("poverty_causes") or []) else []),
                    *(["住房安全保障"] if eligibility_facts.get("has_housing_need") else []),
                    *(["产业帮扶"] if eligibility_facts.get("has_industry_need") else []),
                    *(["义务教育保障", "其他教育帮扶"] if eligibility_facts.get("has_student") or "因学" in (eligibility_facts.get("poverty_causes") or []) else []),
                    *(["就业帮扶"] if eligibility_facts.get("confirmed_out_of_province_work") is True else []),
                    *(["综合保障"] if eligibility_facts.get("identities") or "因残" in (eligibility_facts.get("poverty_causes") or []) else []),
                ]))
                updated_facts["qualification_facts"] = eligibility_facts
                updated_facts["qualification_evidence"] = fact_evidence
                updated_facts["summary_text"] = HouseholdFactExtractor.format_facts_summary({
                    **eligibility_facts,
                    "need_categories": updated_facts["need_categories"],
                    "survey_profile": updated_facts.get("survey_profile"),
                })
                full_raw_text = "\n".join(updated_facts.get("raw_history") or [clean])
                updated_facts, eligibility_facts, fact_questions, search_text, extract_trace = await apply_llm_fact_enrichment(
                    db,
                    fam=None,
                    raw_text=full_raw_text,
                    extracted_facts=updated_facts,
                    eligibility_facts=eligibility_facts,
                    fact_questions=fact_questions,
                )
                search_facts = {
                    **updated_facts,
                    **eligibility_facts,
                    "need_categories": updated_facts["need_categories"],
                    "summary_text": updated_facts["summary_text"],
                }
                if eligibility_facts.get("region"):
                    search_facts["region"] = eligibility_facts["region"]
                elif plan["region_hint"]:
                    search_facts["region"] = plan["region_hint"]

                if not is_hypothetical and prev_snap:
                    prev_snap.is_current = False
                db.add(
                    SessionFamilyState(
                        snapshot_id=f"FS_{uuid.uuid4().hex[:10].upper()}",
                        session_id=session_id,
                        family_ref_id="F01",
                        family_display_name="当前咨询家庭",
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
                )
                reranker_mode_used = eval_out["reranker_mode"]
                eval_trace = eval_out.get("pipeline_trace") or {}
                eval_trace["chat_extract_status"] = extract_trace.get("chat_extract_status")
                tools_used.append("evaluate_household_aid")
                family_groups.append(
                    {
                        "family_ref_id": "F01",
                        "family_display_name": "当前咨询家庭",
                        "extracted_facts_summary": updated_facts.get("summary_text", ""),
                        "household_facts": search_facts if not is_hypothetical else updated_facts,
                        "policy_count": len(eval_out["items"]),
                        "items": eval_out["items"],
                        "policy_leads": eval_out["policy_leads"],
                        "pending_questions": eval_out["pending_questions"],
                        "pipeline_trace": eval_trace,
                    }
                )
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

                # 将推荐结果前几项也纳入引用政策，以便下轮追问“第一条怎么申请”
                combined_rec = [*eval_out["items"], *eval_out["policy_leads"]][:6]
                if combined_rec and not detail_bundle:
                    rec_ids = [r["measure_id"] for r in combined_rec]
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

            if plan["asks_search"] or (not detail_bundle and not family_groups and not overview):
                if progress:
                    progress("检索政策全库与原件知识")
                search_results = await PolicyKnowledgeTools.search_all_policies(
                    db,
                    clean,
                    region=plan["region_hint"],
                    category=plan["category_hint"],
                    limit=6,
                )
                if search_results:
                    tools_used.append("search_all_policies")
                    for card in search_results:
                        if all(c["measure_id"] != card["measure_id"] for c in cited_policies):
                            cited_policies.append(card)

        # 4. 组装精简证据并调用智能体对话模型（失败时自动回退至真实证据确定性回答）
        if progress:
            progress("结合全库证据生成智能解答与建议")

        evidence_bundle: dict[str, Any] = {}
        if overview:
            evidence_bundle["catalog_overview"] = overview
        if detail_bundle:
            evidence_bundle["policy_detail"] = detail_bundle
        if cited_policies:
            evidence_bundle["matched_policies"] = [
                {
                    "index": idx,
                    "measure_id": c["measure_id"],
                    "title": c["measure_title"],
                    "region": c["region_text"],
                    "category": c["category_1"],
                    "attribute": c["policy_attribute"],
                    "amount": c["amount_display"],
                    "target": c["target_groups_text"],
                    "conditions": c["conditions_text"],
                    "content": c["content_text"][:220],
                    "department": c["implement_department"],
                    "workflow": c["application_workflow"],
                    "contact": f"{c['contact_org_person']} {c['contact_phone']}".strip(),
                    "doc_no": c["doc_no"],
                    "rule_status": c["rule_approval_state"],
                }
                for idx, c in enumerate(cited_policies[:6], start=1)
            ]
        if family_groups:
            fg = family_groups[0]
            evidence_bundle["household_evaluation"] = {
                "facts_summary": fg["extracted_facts_summary"],
                "matched_items": [
                    {
                        "title": i["measure_title"],
                        "region": i["region_text"],
                        "status": i["eligibility_label"],
                        "reasons": i["matched_reasons"],
                        "missing": i["missing_fields"],
                        "amount": i["amount_display"],
                    }
                    for i in fg["items"][:6]
                ],
                "policy_leads": [
                    {
                        "title": i["measure_title"],
                        "region": i["region_text"],
                        "status": i["eligibility_label"],
                        "summary": i["short_summary"],
                    }
                    for i in fg["policy_leads"][:5]
                ],
                "pending_questions": fg["pending_questions"],
            }
        if prev_snap and not family_groups:
            evidence_bundle["session_household_memory"] = (prev_snap.facts_json or {}).get("summary_text", "")

        system_msg = AGENT_SYSTEM_PROMPT
        if summary_digest:
            system_msg += f"\n\n【前序长历史滚动摘要】：{summary_digest}"
        if recent_cited:
            prev_list = "；".join(
                f"第{i}条:{c.get('measure_title')}({c.get('region_text')})"
                for i, c in enumerate(recent_cited[:6], start=1)
            )
            system_msg += f"\n【上一轮提到的政策序号映射】：{prev_list}"

        evidence_json = json.dumps(evidence_bundle, ensure_ascii=False)[:4200]
        llm_messages: list[dict[str, str]] = [{"role": "system", "content": system_msg}]
        if not (plan["asks_recommend"] and not is_continuation):
            llm_messages.extend(prior_turns[-6:])
        llm_messages.append(
            {
                "role": "user",
                "content": (
                    f"用户问题：{clean}\n\n"
                    f"<database_evidence>\n{evidence_json}\n</database_evidence>\n\n"
                    "请严格基于以上数据库证据作答，简明列出核心要点与实用建议。"
                ),
            }
        )

        if emit_text:
            # 真流式：模型每生成一个片段就推送到页面，同时缓存用于落库。
            streamed: list[str] = []
            stream_interrupted = False
            stream_offline = False
            try:
                async for chunk in ModelGateway.chat_messages_stream(
                    db, messages=llm_messages, max_tokens=720,
                    temperature=0.25, timeout_sec=28.0,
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
                # 流中途失败：已推送文本无法撤回，显式标注不完整，避免
                # 把截断回答当作完整在线回答展示/落库。
                notice = "\n\n（回答不完整：模型输出中断，以上为已生成部分，请以政策原件核实。）"
                reply_text += notice
                emit_text(notice)
                llm_mode = "STREAM_INTERRUPTED"
            elif not reply_text.strip():
                # 流式无结果：模型明确离线时直接用确定性回答，避免无谓的
                # 二次非流式连接超时；其余情况尝试非流式兼容旧部署。
                if not stream_offline:
                    reply_text = await ModelGateway.chat_messages(
                        db, messages=llm_messages, max_tokens=720,
                        temperature=0.25, timeout_sec=28.0,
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
                db, messages=llm_messages, max_tokens=720, temperature=0.25, timeout_sec=28.0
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

        assistant_msg_id = f"MSG_A_{uuid.uuid4().hex[:10].upper()}"
        payload = {
            "agent_identity": AGENT_IDENTITY,
            "llm_mode": llm_mode,
            "preserved_input": clean if llm_mode == "CHAT_MODEL_UNAVAILABLE" else None,
            "tools_used": list(dict.fromkeys(tools_used)),
            "cited_policies": cited_policies[:8],
            "catalog_overview": overview,
            "match_task_id": match_task_id,
            "reranker_mode": reranker_mode_used if family_groups else None,
            "family_groups": family_groups,
        }
        msg_type = (
            "POLICY_RECOMMENDATIONS"
            if family_groups
            else "TEXT"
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
            "agent.completed session_id=%s tools=%s mode=%s cited=%d duration_ms=%.0f",
            session_id,
            ",".join(payload["tools_used"]),
            llm_mode,
            len(cited_policies),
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

