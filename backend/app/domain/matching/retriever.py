"""政策候选检索模块：先做属地与有效期硬过滤，再融合向量、关键词与规则直通三路召回并去重合并。"""

import asyncio
import json
import logging
import math
from time import perf_counter
from typing import Any, Optional
from weakref import WeakKeyDictionary
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore[assignment]

from app.config import settings
from app.infrastructure.db.models import (
    PolicyDocument,
    PolicyMeasure,
    PolicyMeasureVersion,
    PolicyRuleVersion,
    PolicyMeasureSource,
    PolicyChunk,
    PolicySearchVector,
)
from app.infrastructure.models.gateway import ModelGateway, embedding_index_key
from app.infrastructure.models.scheduler import ExecutionBudget, ModelScheduler
from app.domain.policy.parser import fast_chinese_tokens, compute_local_feature_vector
from app.domain.matching.heuristics import (
    VECTOR_FALLBACK_MIN_FAMILIES_LOCAL,
    VECTOR_FALLBACK_MIN_FAMILIES_ONLINE,
    VECTOR_WEAK_SCORE,
)
from app.domain.matching.policy_categories import (
    extract_policy_category_path,
    normalize_category,
    score_category_path_match,
)
from app.domain.matching.policy_taxonomy import classify_policy_role, compute_benefit_family_key
from app.domain.matching.recommendations import has_substantive_evidence
from app.domain.matching.rule_engine import DeterministicRuleEngine
from app.domain.policy.qualification_rules import effective_matching_rule
from app.domain.policy.validity import policy_is_effective, policy_reference_date
from app.domain.matching.regions import (
    SCOPE_SEPARATOR,
    is_hierarchy_related,
    is_province_scope,
    is_town_scope,
    normalize_scope,
    region_verdict,
)
from app.domain.survey.optimizer import SurveyOptimizer

logger = logging.getLogger(__name__)

# 江西省帮扶领域核心同义词与诉求扩展词典（用于关键词召回与离线语义对齐）
DOMAIN_SYNONYM_GROUPS: list[tuple[set[str], list[str], str]] = [
    (
        {"医", "病", "住院", "看病", "手术", "药费", "医疗", "报销", "慢病", "大病", "透析", "癌", "瘫痪", "患病"},
        ["健康帮扶", "大病保险", "医疗救助", "基本医疗保险", "先诊疗后付费", "倾斜救助", "住院"],
        "健康帮扶",
    ),
    (
        {"残疾", "智力残疾", "肢体残疾", "精神残疾", "重度残疾", "失能", "轮椅", "持证"},
        ["综合保障", "残疾", "重度残疾人", "城乡居民养老保险", "代缴", "低保", "护理补贴"],
        "综合保障",
    ),
    (
        {"老人", "高龄", "养老", "社保", "代缴", "特困", "五保", "低保", "生活困难", "无劳动", "丧失劳动"},
        ["综合保障", "城乡居民养老保险", "最低生活保障", "特困", "政府代缴", "养老保险"],
        "综合保障",
    ),
    (
        {"务工", "打工", "就业", "工作", "车费", "路费", "省外", "外出", "车间", "公益岗", "护林员", "保洁员", "失业"},
        ["就业帮扶", "公益岗位帮扶", "省外务工", "交通补贴", "外出务工补贴", "帮扶车间", "一次性交通补贴"],
        "就业帮扶",
    ),
    (
        {"上学", "读书", "学生", "学费", "学校", "小学", "初中", "高中", "中职", "高职", "大学", "本科", "专科", "大专", "雨露计划", "孤儿"},
        ["义务教育保障", "其他教育帮扶", "助学金", "助学贷款", "雨露计划", "营养改善", "学生资助"],
        "义务教育保障",
    ),
    (
        {"种植", "种地", "稻谷", "水稻", "粮油", "油茶", "蜜柚", "脐橙", "蔬菜", "茶叶", "中药材", "果树", "烟叶", "食用菌"},
        ["产业帮扶", "种植业", "种植补助", "奖补", "以奖代补"],
        "产业帮扶",
    ),
    (
        {"养殖", "家禽", "家畜", "畜禽", "生猪", "肉牛", "养牛", "养羊", "养猪", "养鸡", "养鸭", "养鹅", "鸡", "鸭", "鹅", "牛", "羊", "猪", "水产", "养鱼", "蜜蜂", "养蜂"},
        ["产业帮扶", "养殖业", "养殖补助", "奖补", "以奖代补"],
        "产业帮扶",
    ),
    (
        {"农机", "拖拉机", "收割机", "旋耕机", "微耕机", "耕地", "农田", "合作社"},
        ["生产生活条件改善", "农机购置补贴", "耕地地力保护补贴", "产业帮扶"],
        "生产生活条件改善",
    ),
    (
        {"贷款", "信贷", "借钱", "贴息", "资金", "创业资金", "防贫保", "保险"},
        ["金融帮扶", "小额信贷", "贴息", "防贫保险"],
        "金融帮扶",
    ),
    (
        {"危房", "住房", "修房", "盖房", "漏雨", "倒塌", "房屋", "安居"},
        ["住房安全保障", "危房改造", "农村危房"],
        "住房安全保障",
    ),
    (
        {"饮水", "吃水", "自来水", "水井", "水质", "干旱"},
        ["饮水安全保障", "饮水", "供水"],
        "饮水安全保障",
    ),
]


def cosine_sim(a: list[float], b: list[float]) -> float:
    """计算两个等长向量的余弦相似度；任一向为空、长度不一致或模长近零时返回 0.0。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na < 1e-8 or nb < 1e-8:
        return 0.0
    return dot / (na * nb)


class HybridPolicyRetriever:
    """
    统一三路召回检索器（先属地+有效期过滤，再三路并行合并去重，最后仅对通过核验政策做重排）：
    - 路径A（VECTOR）：在线向量主召回（单次查询向量 + 预建 PolicySearchVector 批量余弦检索；索引未就绪时自动降级本地向量并记因）
    - 路径B（KEYWORD）：中文分词关键词 + 同义词 + 证件/称谓/歧义身份线索精确补充
    - 路径C（RULE_DIRECT）：结构化属地/分类/问卷得分 + 核心已审核规则确定性直通兜底
    """

    @staticmethod
    def build_query_text(family_facts: dict[str, Any], raw_query_text: str) -> str:
        """拼接原始诉求、家庭摘要与检索线索，生成统一的整户查询文本（去除空片段后返回）。"""
        clues = family_facts.get("retrieval_clues") or {}
        clue_parts = [
            " ".join(clues.get("ambiguous_identities") or []),
            " ".join(clues.get("uncertain_needs") or []),
            " ".join(clues.get("query_terms") or []),
        ]
        summary = family_facts.get("summary_text", "")
        combined = " ".join(p for p in (raw_query_text, summary, *clue_parts) if p)
        return combined.strip()

    @classmethod
    def build_need_queries(cls, family_facts: dict[str, Any], raw_query_text: str, max_queries: int = 4) -> list[str]:
        """
        按家庭具体解决的问题/帮扶需求拆分多条语义查询，供向量检索按需求分别召回并取最大余弦相似度（Max-Sim），
        避免多成员/多诉求家庭合并成单条长向量后相互稀释。
        """
        primary = cls.build_query_text(family_facts, raw_query_text)[:400]
        clues = family_facts.get("retrieval_clues") or {}
        resolved_needs = clues.get("resolved_needs") or []
        region_str = str(family_facts.get("region") or "").strip()
        ident_str = " ".join(family_facts.get("identities") or [])

        queries: list[str] = []
        if primary:
            queries.append(primary)

        survey_prof = family_facts.get("survey_profile")
        if isinstance(survey_prof, dict) and survey_prof.get("has_survey"):
            s_kws = [str(k).strip() for k in (survey_prof.get("retrieval_keywords") or []) if str(k).strip()]
            if s_kws:
                sub_s = " ".join(p for p in (region_str, ident_str, " ".join(s_kws[:10])) if p).strip()[:320]
                if sub_s and sub_s not in queries and len(queries) < max_queries:
                    queries.append(sub_s)

        for rn in resolved_needs:
            if not isinstance(rn, dict):
                continue
            q_part = str(rn.get("query") or rn.get("problem") or "").strip()
            cat_part = str(rn.get("need_category") or "").strip()
            ev_part = str(rn.get("evidence") or "").strip()
            if not q_part:
                continue
            sub_q = " ".join(p for p in (region_str, ident_str, cat_part, q_part, ev_part) if p).strip()[:320]
            if sub_q and sub_q not in queries:
                queries.append(sub_q)
            if len(queries) >= max_queries:
                break

        return queries or ([raw_query_text[:400]] if raw_query_text else ["江西省帮扶政策"])

    _SNAPSHOT_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}
    _SNAPSHOT_CACHE_MAX = 4

    @classmethod
    def invalidate_cache(cls) -> None:
        """Clear in-memory policy catalog and vector snapshot cache.

        清空进程内政策目录与向量快照缓存，供政策数据变更后强制重新加载。
        """
        cls._SNAPSHOT_CACHE.clear()

    @classmethod
    async def load_snapshot(cls, db: AsyncSession) -> dict[str, Any]:
        """加载政策目录快照，命中指纹缓存时直接复用，否则加锁重建并返回快照字典。"""
        profiles = await ModelGateway.get_profiles(db)
        emb_profile = profiles.get("embedding")
        idx_key = embedding_index_key(emb_profile) if emb_profile else ""

        raw_sess = getattr(db, "_session", db)
        bind = raw_sess.get_bind() if hasattr(raw_sess, "get_bind") else getattr(raw_sess, "bind", None)
        bind_key = (id(bind), str(getattr(bind, "url", ""))) if bind is not None else (id(raw_sess), "")
        ref_date_str = str(policy_reference_date())

        # 仅做极轻量指纹聚合查询（<1.5ms），未变更则直接复用进程内存快照与 NumPy 向量矩阵
        pub_stats = (
            await db.execute(
                select(
                    func.count(PolicyMeasureVersion.version_id),
                    func.max(PolicyMeasureVersion.catalog_revision),
                    func.max(PolicyMeasureVersion.created_at),
                ).where(PolicyMeasureVersion.status == "PUBLISHED")
            )
        ).first()
        pub_count = int((pub_stats[0] if pub_stats else 0) or 0)
        catalog_revision = int((pub_stats[1] if pub_stats else 1) or 1)
        max_ver_created = str(pub_stats[2] or "") if pub_stats else ""

        rule_stats = (
            await db.execute(
                select(
                    func.count(PolicyRuleVersion.rule_version_id),
                    func.max(PolicyRuleVersion.approved_at),
                ).where(PolicyRuleVersion.status == "APPROVED")
            )
        ).first()
        approved_rules_count = int((rule_stats[0] if rule_stats else 0) or 0)
        max_approved_at = str(rule_stats[1] or "") if rule_stats else ""

        vec_count = 0
        if idx_key:
            vec_count = int(
                (
                    await db.execute(
                        select(func.count(PolicySearchVector.chunk_id)).where(
                            PolicySearchVector.index_key == idx_key
                        )
                    )
                ).scalar()
                or 0
            )

        cache_key = (
            bind_key,
            pub_count,
            catalog_revision,
            max_ver_created,
            approved_rules_count,
            max_approved_at,
            idx_key,
            vec_count,
            ref_date_str,
        )
        cached = cls._SNAPSHOT_CACHE.get(cache_key)
        if cached is not None:
            return {
                **cached,
                "profiles": profiles,
                "embedding_profile": emb_profile,
            }

        loop = asyncio.get_running_loop()
        if not hasattr(cls, "_SNAPSHOT_LOAD_LOCKS"):
            cls._SNAPSHOT_LOAD_LOCKS = WeakKeyDictionary()
        # 每个事件循环独立持锁：锁绑定 loop，跨 loop 复用会抛异常，故用弱引用字典按 loop 隔离
        snap_lock = cls._SNAPSHOT_LOAD_LOCKS.get(loop)
        if snap_lock is None:
            snap_lock = asyncio.Lock()
            cls._SNAPSHOT_LOAD_LOCKS[loop] = snap_lock

        async with snap_lock:
            cached = cls._SNAPSHOT_CACHE.get(cache_key)
            if cached is not None:
                return {
                    **cached,
                    "profiles": profiles,
                    "embedding_profile": emb_profile,
                }
            return await cls._load_snapshot_unlocked(
                db=db,
                cache_key=cache_key,
                idx_key=idx_key,
                profiles=profiles,
                emb_profile=emb_profile,
            )

    @classmethod
    async def _load_snapshot_unlocked(
        cls,
        *,
        db: AsyncSession,
        cache_key: tuple[Any, ...],
        idx_key: str,
        profiles: dict[str, Any],
        emb_profile: Any,
    ) -> dict[str, Any]:
        """在已加锁的前提下重建全量政策快照：加载版本、规则、来源与向量，并预计算检索所需元数据。"""
        raw_sess = getattr(db, "_session", db)
        stmt = (
            select(PolicyMeasureVersion, PolicyMeasure, PolicyRuleVersion)
            .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
            .outerjoin(PolicyRuleVersion, PolicyRuleVersion.version_id == PolicyMeasureVersion.version_id)
            .where(PolicyMeasureVersion.status == "PUBLISHED")
        )
        rows = (await db.execute(stmt)).all()
        version_ids = [r[0].version_id for r in rows]
        chunk_by_ver: dict[str, PolicyChunk] = {}
        src_by_ver: dict[str, list[str]] = {}
        issue_reg_by_ver: dict[str, str] = {}
        doc_ids_by_ver: dict[str, list[str]] = {}
        catalog_revision = max((int(getattr(r[0], "catalog_revision", 1) or 1) for r in rows), default=1)

        for offset in range(0, len(version_ids), 500):
            batch = version_ids[offset:offset + 500]
            # 分批 IN 查询，避免 SQLite/SQL Server 参数个数上限导致整条 SQL 失败
            chunks = await db.execute(select(PolicyChunk).where(PolicyChunk.version_id.in_(batch)))
            chunk_by_ver.update((chunk.version_id, chunk) for chunk in chunks.scalars())
            sources = await db.execute(
                select(PolicyMeasureSource).where(PolicyMeasureSource.version_id.in_(batch))
            )
            for source in sources.scalars():
                src_by_ver.setdefault(source.version_id, []).append(source.source_ref_id)
                if source.document_id:
                    doc_ids_by_ver.setdefault(source.version_id, [])
                    if source.document_id not in doc_ids_by_ver[source.version_id]:
                        doc_ids_by_ver[source.version_id].append(source.document_id)

        all_doc_ids = list({did for dids in doc_ids_by_ver.values() for did in dids})
        doc_map: dict[str, dict[str, str]] = {}
        for offset in range(0, len(all_doc_ids), 500):
            batch_docs = all_doc_ids[offset:offset + 500]
            docs_res = await db.execute(
                select(
                    PolicyDocument.document_id,
                    PolicyDocument.title,
                    PolicyDocument.doc_no,
                    PolicyDocument.issue_region,
                ).where(PolicyDocument.document_id.in_(batch_docs))
            )
            for doc_id, title, doc_no, issue_reg in docs_res.all():
                doc_map[doc_id] = {
                    "document_id": doc_id,
                    "title": title or "",
                    "doc_no": doc_no or "",
                    "issue_region": issue_reg or "",
                }

        doc_info_by_ver: dict[str, list[dict[str, str]]] = {}
        for ver_id, dids in doc_ids_by_ver.items():
            infos = [doc_map[did] for did in dids if did in doc_map]
            if infos:
                doc_info_by_ver[ver_id] = infos
                for info in infos:
                    if info["issue_region"]:
                        issue_reg_by_ver[ver_id] = info["issue_region"]
                        break

        vectors_by_chunk_id: dict[str, list[float]] = {}
        if idx_key and chunk_by_ver:
            chunk_ids = [chk.chunk_id for chk in chunk_by_ver.values()]
            for offset in range(0, len(chunk_ids), 500):
                batch_cids = chunk_ids[offset:offset + 500]
                vec_rows = (
                    await db.execute(
                        select(PolicySearchVector).where(
                            PolicySearchVector.index_key == idx_key,
                            PolicySearchVector.chunk_id.in_(batch_cids),
                        )
                    )
                ).scalars().all()
                for vr in vec_rows:
                    if vr.embedding:
                        vectors_by_chunk_id[vr.chunk_id] = vr.embedding

        # 一次性预加载全库政策语义画像（避免逐户并发查询数据库引发 N+1 与 AsyncSession 争抢）
        profile_by_ver: dict[str, dict[str, Any]] = {}
        if version_ids:
            try:
                from app.domain.matching.policy_semantics import load_profile_map

                for offset in range(0, len(version_ids), 500):
                    batch_vids = version_ids[offset:offset + 500]
                    profile_by_ver.update(await load_profile_map(db, version_ids=batch_vids))
            except Exception:
                # 极简测试库可能未建 policy_cause_profile 表，优雅降级为空映射
                profile_by_ver = {}

        # 预先脱离 ORM session 绑定并一次性计算不可变元数据、指纹与 NumPy 单位化矩阵
        reference_date = policy_reference_date()
        precomputed: dict[str, dict[str, Any]] = {}
        effective_rows: list[tuple[Any, Any, Any]] = []
        online_vecs_list: list[list[float]] = []
        online_pos_by_ver: dict[str, int] = {}
        local_vecs_list: list[list[float]] = []
        local_pos_by_ver: dict[str, int] = {}

        for pmv, pm, prv in rows:
            ver_id = pmv.version_id
            chunk = chunk_by_ver.get(ver_id)
            rule = effective_matching_rule(prv.rule_json if prv else {}, pm.canonical_name, pmv)
            doc_text = (
                chunk.content
                if chunk
                else f"{pm.canonical_name} {pm.category_1} {pmv.target_groups_text or ''} {pmv.conditions_text or ''} {pmv.content_text or ''}"
            )
            kw_field = (chunk.keyword_terms if chunk else pmv.keyword_terms) or ""
            doc_tokens = frozenset(kw_field.split()) if kw_field else frozenset(fast_chinese_tokens(doc_text))
            cat_path = extract_policy_category_path(pm, pmv)
            benefit_key = compute_benefit_family_key(
                pm.category_1, pm.category_2, pm.category_3, pm.canonical_name,
                category_path=cat_path,
            )
            if pm.canonical_name.strip() in {"民生实事", "民生实事政策"}:
                benefit_key = (*benefit_key, pmv.conditions_text or "", pmv.content_text or "")
            fingerprint = (
                benefit_key, pm.canonical_name, pmv.region_text,
                pmv.target_groups_text, pmv.conditions_text, pmv.content_text,
                getattr(pmv, "valid_from", None), getattr(pmv, "valid_to", None),
                getattr(prv, "status", None),
                json.dumps({key: rule.get(key) for key in ("scope", "eligibility", "exclusions", "combination")},
                           ensure_ascii=False, sort_keys=True, default=str),
                json.dumps(getattr(pmv, "amount_spec", None), ensure_ascii=False, sort_keys=True, default=str),
            )
            scopes = [pmv.region_text] if pmv.region_text else (pmv.applicable_regions or [])
            has_town_restriction = any(
                is_town_scope(p)
                for s in scopes
                for p in SCOPE_SEPARATOR.split(s or "")
                if p.strip()
            )
            source_documents = [
                f"{d['title']}({d['doc_no']})" if d.get("doc_no") else d["title"]
                for d in doc_info_by_ver.get(ver_id, [])
                if d.get("title")
            ]
            pol_role = classify_policy_role(
                pm.canonical_name,
                pmv.target_groups_text or "",
                pmv.content_text or "",
            )
            if pol_role == "ACTIONABLE_HOUSEHOLD":
                pol_role = rule.get("policy_role") or pol_role
            precomputed[ver_id] = {
                "qualification_rule": rule,
                "doc_text": doc_text,
                "doc_tokens": doc_tokens,
                "benefit_key": benefit_key,
                "fingerprint": fingerprint,
                "scopes": scopes,
                "is_province": is_province_scope(scopes),
                "has_town_restriction": has_town_restriction,
                "norm_region": normalize_scope(str(pmv.region_text or "")),
                "source_ref_ids": list(src_by_ver.get(ver_id, [])),
                "source_documents": source_documents,
                "issue_region": issue_reg_by_ver.get(ver_id),
                "policy_role": pol_role,
                "norm_category": normalize_category(pm.category_1),
                "category_path": cat_path,
            }
            if policy_is_effective(getattr(pmv, "valid_from", None), getattr(pmv, "valid_to", None), reference_date):
                effective_rows.append((pmv, pm, prv))
            if chunk:
                saved_vec = vectors_by_chunk_id.get(chunk.chunk_id)
                if saved_vec:
                    online_pos_by_ver[ver_id] = len(online_vecs_list)
                    online_vecs_list.append(saved_vec)
                if chunk.embedding_json:
                    local_pos_by_ver[ver_id] = len(local_vecs_list)
                    local_vecs_list.append(chunk.embedding_json)

            expunge_fn = getattr(raw_sess, "expunge", None)
            if callable(expunge_fn):
                # 逐个对象尝试脱管：个别对象可能已不在 session 中，忽略异常继续处理其余对象
                for obj in (pmv, pm, prv, chunk):
                    if obj is not None:
                        try:
                            expunge_fn(obj)
                        except Exception:
                            pass

        def _build_norm_matrix(vecs: list[list[float]]):
            """把向量列表堆成二维 float32 矩阵并按行 L2 单位化；无 numpy、空列表或维度不齐时返回 None。"""
            if np is None or not vecs:
                return None
            dim = len(vecs[0])
            if dim == 0 or any(len(v) != dim for v in vecs):
                return None
            mat = np.asarray(vecs, dtype=np.float32)
            norms = np.maximum(np.linalg.norm(mat, axis=1, keepdims=True), 1e-8)
            return mat / norms

        online_vec_matrix = _build_norm_matrix(online_vecs_list)
        local_vec_matrix = _build_norm_matrix(local_vecs_list)

        snapshot_base = {
            "rows": rows,
            "effective_rows": effective_rows,
            "chunk_by_ver": chunk_by_ver,
            "src_by_ver": src_by_ver,
            "issue_reg_by_ver": issue_reg_by_ver,
            "doc_info_by_ver": doc_info_by_ver,
            "embedding_index_key": idx_key,
            "vectors_by_chunk_id": vectors_by_chunk_id,
            "total_chunks": len(chunk_by_ver),
            "indexed_chunks": len(vectors_by_chunk_id),
            "catalog_revision": catalog_revision,
            "precomputed": precomputed,
            "profile_by_ver": profile_by_ver,
            "online_vec_matrix": online_vec_matrix,
            "online_pos_by_ver": online_pos_by_ver,
            "local_vec_matrix": local_vec_matrix,
            "local_pos_by_ver": local_pos_by_ver,
            "region_filter_cache": {},
        }
        # 仅保留最近几个 DB 引擎快照，避免测试套件反复建库引发内存增长
        bind_key = cache_key[0]
        stale_same_bind = [k for k in cls._SNAPSHOT_CACHE if k[0] == bind_key]
        for k in stale_same_bind:
            cls._SNAPSHOT_CACHE.pop(k, None)
        while len(cls._SNAPSHOT_CACHE) >= cls._SNAPSHOT_CACHE_MAX:
            cls._SNAPSHOT_CACHE.pop(next(iter(cls._SNAPSHOT_CACHE)))
        cls._SNAPSHOT_CACHE[cache_key] = snapshot_base

        return {
            **snapshot_base,
            "profiles": profiles,
            "embedding_profile": emb_profile,
        }

    @classmethod
    async def retrieve_candidates(
        cls,
        db: Optional[AsyncSession],
        *,
        family_facts: dict[str, Any],
        raw_query_text: str,
        focus_measure_id: Optional[str] = None,
        progress=None,
        snapshot: Optional[dict[str, Any]] = None,
        allow_online_rerank: bool = True,
        allow_online_embedding: Optional[bool] = None,
        query_embedding: Optional[list[float]] = None,
        query_embeddings: Optional[list[list[float]]] = None,
        precomputed_embedding_status: Optional[str] = None,
        qualification_facts: Optional[dict[str, Any]] = None,
        retrieval_mode: str = "hybrid",
        budget: Optional[ExecutionBudget] = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """执行三路混合召回：属地与有效期过滤后融合向量、关键词、规则直通候选，返回按待遇族去重的候选列表与检索元信息。"""
        started = perf_counter()
        if progress:
            progress("按家庭属地检索政策候选")

        snap = snapshot if snapshot is not None else (await cls.load_snapshot(db) if db is not None else {"rows": []})
        rows = snap.get("rows") or []
        if not rows:
            return [], {
                "embedding_status": "EMPTY_CATALOG",
                "stats": {"pool_size": 0, "vector_hits": 0, "keyword_hits": 0, "rule_direct_hits": 0, "merged_candidates": 0},
                "catalog_revision": snap.get("catalog_revision", 1),
            }

        chunk_by_ver: dict[str, PolicyChunk] = snap.get("chunk_by_ver") or {}
        src_by_ver: dict[str, list[str]] = snap.get("src_by_ver") or {}
        issue_reg_by_ver: dict[str, str] = snap.get("issue_reg_by_ver") or {}
        doc_info_by_ver: dict[str, list[dict[str, str]]] = snap.get("doc_info_by_ver") or {}
        vectors_by_chunk_id: dict[str, list[float]] = snap.get("vectors_by_chunk_id") or {}
        idx_key: str = snap.get("embedding_index_key") or ""
        total_chunks: int = int(snap.get("total_chunks") or len(chunk_by_ver))
        indexed_chunks: int = int(snap.get("indexed_chunks") or len(vectors_by_chunk_id))
        profiles = snap.get("profiles")

        qualification_facts = qualification_facts if qualification_facts is not None else family_facts
        family_region = str(qualification_facts.get("region") or "江西省").strip()
        family_town = str(qualification_facts.get("town") or "").strip() or None
        clues = family_facts.get("retrieval_clues") or {}

        inferred_categories: set[str] = set(family_facts.get("need_categories") or [])
        inferred_categories.update(clues.get("uncertain_needs") or [])
        expanded_terms: list[str] = list(clues.get("query_terms") or [])
        for ident in clues.get("ambiguous_identities") or []:
            expanded_terms.extend([ident, ident.split("(")[0].split("/")[0]])

        survey_profile = family_facts.get("survey_profile")
        survey_dirs = (survey_profile.get("directives") or {}) if SurveyOptimizer.is_active(survey_profile) else {}
        if SurveyOptimizer.is_active(survey_profile):
            expanded_terms.extend(survey_profile.get("retrieval_keywords") or [])

        combined_query = cls.build_query_text(family_facts, raw_query_text)
        fam_archive_crops = set(qualification_facts.get("industry_crops") or [])
        for trigger_words, expansion_list, cat_name in DOMAIN_SYNONYM_GROUPS:
            if any(tw in combined_query for tw in trigger_words):
                # 问卷明确仅愿养殖（无种植意向）且档案无实际在种作物时，禁止扩展种植类同义词，避免污染召回池
                if "种植业" in expansion_list and survey_dirs.get("suppress_unrelated_planting") and not (
                    fam_archive_crops - {"牛", "猪", "羊", "家禽", "水产", "蜜蜂"}
                ):
                    continue
                if "养殖业" in expansion_list and survey_dirs.get("suppress_unrelated_breeding") and not (
                    fam_archive_crops & {"牛", "猪", "羊", "家禽", "水产", "蜜蜂"}
                ):
                    continue
                expanded_terms.extend(expansion_list)
                inferred_categories.add(cat_name)

        if (
            SurveyOptimizer.is_active(survey_profile)
            and (survey_profile.get("directives") or {}).get("suppress_planting")
            and not (survey_profile.get("directives") or {}).get("supplement_breeding")
        ):
            # 调研显示发展意愿弱化种植且无养殖补充需求时，撤销产业帮扶类目，避免硬推种植政策
            inferred_categories.discard("产业帮扶")

        enriched_query = (combined_query + " " + " ".join(expanded_terms)).strip()
        query_tokens = set(fast_chinese_tokens(enriched_query))
        survey_active = SurveyOptimizer.is_active(survey_profile)

        precomputed: dict[str, dict[str, Any]] = snap.get("precomputed") or {}
        effective_rows: list[tuple[Any, Any, Any]] = snap.get("effective_rows") or rows
        issue_reg_by_ver = snap.get("issue_reg_by_ver") or {}

        # 1. 共享前置硬约束：有效期 + 行政属地（跨县/跨乡直接拦截，并按属地复用缓存）
        norm_family_region = normalize_scope(family_region) if family_region else ""
        region_cache = snap.get("region_filter_cache")
        cache_reg_key = (family_region, family_town or "")
        cached_reg = region_cache.get(cache_reg_key) if isinstance(region_cache, dict) else None
        if cached_reg is not None:
            filtered_rows, scope_by_version = cached_reg
        else:
            filtered_rows = []
            scope_by_version = {}
            reference_date = policy_reference_date()
            source_rows = effective_rows if "effective_rows" in snap else rows
            for pmv, pm, prv in source_rows:
                if "effective_rows" not in snap and not policy_is_effective(
                    getattr(pmv, "valid_from", None), getattr(pmv, "valid_to", None), reference_date
                ):
                    continue
                pre = precomputed.get(pmv.version_id)
                if pre is not None:
                    scopes = pre["scopes"]
                    issue_reg = pre["issue_region"]
                    province = pre["is_province"]
                    has_town_restriction = pre["has_town_restriction"]
                else:
                    scopes = [pmv.region_text] if pmv.region_text else (pmv.applicable_regions or [])
                    issue_reg = issue_reg_by_ver.get(pmv.version_id)
                    province = is_province_scope(scopes)
                    has_town_restriction = any(
                        is_town_scope(p)
                        for s in scopes
                        for p in SCOPE_SEPARATOR.split(s or "")
                        if p.strip()
                    )
                scope = region_verdict(
                    family_region,
                    scopes,
                    family_town=family_town,
                    issue_region=issue_reg,
                )
                same_county_town_pending = (
                    scope == "UNKNOWN"
                    and has_town_restriction
                    and not family_town
                    and bool(norm_family_region)
                    and bool(issue_reg)
                    and normalize_scope(issue_reg) == norm_family_region
                )
                # 同县但家庭未填乡镇、政策又带乡镇级限制时先放行（记为待核验），避免误杀本县可享政策
                if scope == "TRUE" or (scope == "UNKNOWN" and province) or same_county_town_pending:
                    filtered_rows.append((pmv, pm, prv))
                    scope_by_version[pmv.version_id] = scope
            if isinstance(region_cache, dict) and len(region_cache) < 256:
                # 缓存上限 256 组属地，防止长驻进程里按户无限累积
                region_cache[cache_reg_key] = (filtered_rows, scope_by_version)

        # 2. 在线向量主召回前移：在属地+有效期内，按家庭整体及分项帮扶需求计算向量相似度（取 Max-Sim）
        use_online_emb = (
            allow_online_embedding
            if allow_online_embedding is not None
            else (bool(allow_online_rerank) and getattr(settings, "ENABLE_ONLINE_VECTOR_PRIMARY", True))
        )
        active_query_vecs: list[list[float]] = []
        if query_embeddings:
            active_query_vecs = [v for v in query_embeddings if isinstance(v, list) and v]
        elif query_embedding:
            active_query_vecs = [query_embedding]

        embedding_status = precomputed_embedding_status or "DISABLED"
        need_queries = cls.build_need_queries(family_facts, raw_query_text)
        if not active_query_vecs and precomputed_embedding_status is None and use_online_emb and filtered_rows:
            if not vectors_by_chunk_id:
                embedding_status = "INDEX_NOT_READY"
            else:
                emb_res = await ModelScheduler.embed_queries_batch(
                    db,
                    texts=need_queries,
                    profiles=profiles,
                    budget=budget,
                    enabled=True,
                )
                embedding_status = emb_res.status
                if emb_res.value:
                    active_query_vecs = [v for v in emb_res.value if isinstance(v, list) and v]
        elif active_query_vecs and not precomputed_embedding_status:
            embedding_status = "CALLED"

        if embedding_status == "CALLED" and total_chunks > 0 and indexed_chunks < total_chunks:
            embedding_status = "CALLED_PARTIAL_INDEX"

        if progress:
            progress("并行执行向量主召回、关键词与规则筛选")

        # 2.5 若进程快照已预构建 NumPy 单位化矩阵，一次性批量算出全目录 Max-Sim 余弦分（~1.5ms，消除纯 Python 循环瓶颈）
        online_vec_matrix = snap.get("online_vec_matrix")
        online_pos_by_ver: dict[str, int] = snap.get("online_pos_by_ver") or {}
        online_sims_arr = None
        if (
            np is not None
            and online_vec_matrix is not None
            and active_query_vecs
            and all(len(qv) == online_vec_matrix.shape[1] for qv in active_query_vecs)
        ):
            q_mat = np.asarray(active_query_vecs, dtype=np.float32)
            q_norms = np.maximum(np.linalg.norm(q_mat, axis=1, keepdims=True), 1e-8)
            q_normed = q_mat / q_norms
            online_sims_arr = (online_vec_matrix @ q_normed.T).max(axis=1)

        online_full_coverage = (
            online_sims_arr is not None
            and total_chunks > 0
            and indexed_chunks >= total_chunks
        )
        local_query_vec = None if online_full_coverage else compute_local_feature_vector(enriched_query)
        local_vec_matrix = snap.get("local_vec_matrix")
        local_pos_by_ver: dict[str, int] = snap.get("local_pos_by_ver") or {}
        local_sims_arr = None
        if (
            not online_full_coverage
            and np is not None
            and local_vec_matrix is not None
            and local_query_vec
            and len(local_query_vec) == local_vec_matrix.shape[1]
        ):
            lq_arr = np.asarray(local_query_vec, dtype=np.float32)
            lq_norm = float(np.linalg.norm(lq_arr))
            if lq_norm >= 1e-8:
                local_sims_arr = local_vec_matrix @ (lq_arr / lq_norm)

        # 3. 计算有效候选池中各条政策的三路特征分
        scored_pool: list[dict[str, Any]] = []
        enable_keyword = retrieval_mode in ("vector_keyword", "hybrid")
        enable_rule_direct = retrieval_mode == "hybrid"

        from app.domain.matching.policy_semantics import causes_profiled_for, load_profile_map
        from app.domain.matching.poverty_causes import normalize_poverty_cause_list

        fam_causes = set(normalize_poverty_cause_list(family_facts.get("poverty_causes") or []))
        fam_health = set(family_facts.get("health_tags") or [])
        long_query_tokens = [t for t in query_tokens if len(t) >= 2] if enable_keyword else []

        # 优先直接复用进程快照中的政策语义画像，消除每户重复查库与并发 session 竞争
        _ret_profile_map: dict[str, dict[str, Any]] = {}
        if "profile_by_ver" in snap:
            _ret_profile_map = snap.get("profile_by_ver") or {}
        elif db is not None and fam_causes and filtered_rows:
            _ret_vids = [pmv.version_id for pmv, _, _ in filtered_rows if getattr(pmv, "version_id", None)]
            if _ret_vids:
                try:
                    _ret_profile_map = await load_profile_map(db, version_ids=_ret_vids)
                except Exception:
                    _ret_profile_map = {}

        for pmv, pm, prv in filtered_rows:
            ver_id = pmv.version_id
            pre = precomputed.get(ver_id)
            chunk = chunk_by_ver.get(ver_id) if pre is None else None
            if pre is not None:
                doc_text = pre["doc_text"]
                doc_tokens = pre["doc_tokens"]
                qual_rule = pre["qualification_rule"]
                norm_pmv_reg = pre["norm_region"]
                src_refs = pre["source_ref_ids"]
                src_docs = pre["source_documents"]
            else:
                doc_text = (
                    chunk.content
                    if chunk
                    else f"{pm.canonical_name} {pm.category_1} {pmv.target_groups_text or ''} {pmv.conditions_text or ''} {pmv.content_text or ''}"
                )
                kw_field = (chunk.keyword_terms if chunk else pmv.keyword_terms) or ""
                doc_tokens = set(kw_field.split()) if kw_field else set(fast_chinese_tokens(doc_text))
                qual_rule = effective_matching_rule(prv.rule_json if prv else {}, pm.canonical_name, pmv)
                norm_pmv_reg = normalize_scope(str(pmv.region_text or ""))
                src_refs = list(src_by_ver.get(ver_id, []))
                src_docs = [
                    f"{d['title']}({d['doc_no']})" if d.get("doc_no") else d["title"]
                    for d in doc_info_by_ver.get(ver_id, [])
                    if d.get("title")
                ]

            struct_score = 0.0
            reg_txt = str(pmv.region_text or "")
            if norm_family_region and norm_family_region == norm_pmv_reg:
                struct_score += 3.5
            elif "全省" in reg_txt:
                struct_score += 2.0

            # 逐级多级分类匹配（一级严格归一精确匹配 → 二级 → 三级 → 未来四级/五级…逐级递进加权）
            norm_cat1 = pre["norm_category"] if pre is not None else normalize_category(pm.category_1)
            cat_path = pre["category_path"] if (pre is not None and pre.get("category_path")) else extract_policy_category_path(pm, pmv)
            l1_hit = normalize_category(pm.category_1) in inferred_categories
            cat_score, _ = score_category_path_match(cat_path, expanded_terms, inferred_categories)
            if l1_hit and cat_score < 3.2:
                cat_score += 3.2
            struct_score += cat_score
            # 语义画像命中家庭致贫原因时加分（画像缺失则不加分，不影响原有逻辑）
            _profile = _ret_profile_map.get(ver_id) or getattr(pm, "_cause_profile", None)
            if _profile and fam_causes:
                if any(causes_profiled_for(_profile, c) for c in fam_causes):
                    struct_score += 2.5

            dim_tags = pmv.dimension_tags or {}
            pol_causes = str(dim_tags.get("poverty_cause_type") or "")
            if fam_causes and any(fc in pol_causes for fc in fam_causes):
                struct_score += 2.2

            pol_health = str(dim_tags.get("health_status") or "")
            if fam_health and any(fh in pol_health for fh in fam_health):
                struct_score += 2.2

            if focus_measure_id and pm.measure_id == focus_measure_id:
                struct_score += 10.0

            if survey_active:
                survey_delta, survey_tag = SurveyOptimizer.adjust_retrieval_score(
                    pm=pm,
                    pmv=pmv,
                    survey_profile=survey_profile,
                    family_facts=family_facts,
                )
                struct_score += survey_delta
            else:
                survey_delta, survey_tag = 0.0, None

            if enable_keyword:
                overlap = len(query_tokens & doc_tokens)
                cat_path_blob = " ".join(cat_path[1:]) if len(cat_path) > 1 else ""
                # 只统计长度≥2 的查询词命中标题及二/三/四/五级逐级分类路径，避免单字词噪声
                title_hits = sum(
                    1
                    for t in long_query_tokens
                    if (t in pm.canonical_name or t in cat_path_blob)
                )
                kw_score = overlap * 0.45 + title_hits * 1.8
            else:
                kw_score = 0.0

            online_pos = online_pos_by_ver.get(ver_id) if online_sims_arr is not None else None
            if online_pos is not None:
                online_vec_score = float(online_sims_arr[online_pos])
            elif active_query_vecs:
                chk_obj = chunk if chunk is not None else chunk_by_ver.get(ver_id)
                saved_vec = vectors_by_chunk_id.get(chk_obj.chunk_id) if chk_obj else None
                online_vec_score = (
                    max(cosine_sim(qv, saved_vec) for qv in active_query_vecs)
                    if saved_vec
                    else None
                )
            else:
                online_vec_score = None

            if online_vec_score is not None and online_full_coverage:
                # 在线索引已全覆盖时无需再算本地向量分，直接置 0 以节省逐条余弦计算
                local_vec_score = 0.0
            else:
                if local_query_vec is None:
                    local_query_vec = compute_local_feature_vector(enriched_query)
                local_pos = local_pos_by_ver.get(ver_id) if local_sims_arr is not None else None
                if local_pos is not None:
                    local_vec_score = float(local_sims_arr[local_pos])
                else:
                    chk_obj = chunk if chunk is not None else chunk_by_ver.get(ver_id)
                    chunk_vec = chk_obj.embedding_json if (chk_obj and chk_obj.embedding_json) else None
                    local_vec_score = cosine_sim(local_query_vec, chunk_vec) if chunk_vec else 0.0
            effective_vec_score = online_vec_score if online_vec_score is not None else local_vec_score

            scored_pool.append(
                {
                    "pmv": pmv,
                    "pm": pm,
                    "prv": prv,
                    "qualification_rule": qual_rule,
                    "doc_text": doc_text,
                    "source_ref_ids": list(src_refs),
                    "source_documents": list(src_docs),
                    "policy_role": pre["policy_role"] if pre is not None else None,
                    "norm_category": norm_cat1,
                    "category_path": list(cat_path),
                    "region_verdict": scope_by_version[ver_id],
                    "struct_score": struct_score if enable_rule_direct else 0.0,
                    "kw_score": kw_score,
                    "vec_score": effective_vec_score,
                    "online_vec_score": online_vec_score,
                    "local_vec_score": local_vec_score,
                    "survey_tag": survey_tag,
                    "survey_delta": survey_delta,
                    "retrieval_sources": [],
                    "related": pm.category_1 in inferred_categories
                    or bool(survey_tag and survey_tag.startswith("SUPPLEMENT_")),
                }
            )

        # 4. 合并完全重复条目并分配待遇族键（优先使用快照预计算指纹，避免每户重复 json.dumps）
        scored_pool.sort(
            key=lambda x: (
                x["online_vec_score"] if x["online_vec_score"] is not None else -1.0,
                x["struct_score"] + x["kw_score"] + x["local_vec_score"],
            ),
            reverse=True,
        )
        identical_policies: dict[tuple, dict[str, Any]] = {}
        versions_by_benefit: dict[tuple[str, ...], list[dict[str, Any]]] = {}
        dedup_pool: list[dict[str, Any]] = []
        for item in scored_pool:
            version = item["pmv"]
            pre = precomputed.get(version.version_id)
            if pre is not None:
                benefit_key = pre["benefit_key"]
                fingerprint = pre["fingerprint"]
            else:
                benefit_key = compute_benefit_family_key(
                    item["pm"].category_1,
                    item["pm"].category_2,
                    item["pm"].category_3,
                    item["pm"].canonical_name,
                    category_path=item.get("category_path"),
                )
                if item["pm"].canonical_name.strip() in {"民生实事", "民生实事政策"}:
                    benefit_key = (*benefit_key, version.conditions_text or "", version.content_text or "")
                rule = item["qualification_rule"]
                fingerprint = (
                    benefit_key, item["pm"].canonical_name, version.region_text,
                    version.target_groups_text, version.conditions_text, version.content_text,
                    getattr(version, "valid_from", None), getattr(version, "valid_to", None),
                    getattr(item["prv"], "status", None),
                    json.dumps({key: rule.get(key) for key in ("scope", "eligibility", "exclusions", "combination")},
                               ensure_ascii=False, sort_keys=True, default=str),
                    json.dumps(getattr(version, "amount_spec", None), ensure_ascii=False, sort_keys=True, default=str),
                )
            duplicate = identical_policies.get(fingerprint)
            if duplicate is not None and item["pm"].measure_id != focus_measure_id:
                # 同指纹视为同一条政策：只合并来源引用，保留已排在前面的代表项；点名政策除外
                duplicate["source_ref_ids"] = list(dict.fromkeys([*duplicate["source_ref_ids"], *item["source_ref_ids"]]))
                duplicate["source_documents"] = list(dict.fromkeys([*duplicate["source_documents"], *item["source_documents"]]))
                continue
            identical_policies[fingerprint] = item
            item["benefit_key"] = benefit_key
            versions_by_benefit.setdefault(benefit_key, []).append(item)
            dedup_pool.append(item)

        # 5. 计算三路排位与 RRF 融合分
        dedup_pool.sort(key=lambda x: x["struct_score"], reverse=True)
        for r_idx, item in enumerate(dedup_pool):
            item["rank_struct"] = r_idx + 1

        dedup_pool.sort(key=lambda x: x["kw_score"], reverse=True)
        for r_idx, item in enumerate(dedup_pool):
            item["rank_kw"] = r_idx + 1

        dedup_pool.sort(key=lambda x: x["vec_score"], reverse=True)
        for r_idx, item in enumerate(dedup_pool):
            item["rank_vec"] = r_idx + 1

        k_rrf = 20.0
        for item in dedup_pool:
            # 权重按召回通道是否可用动态给分：在线向量权重最高，纯本地向量降权，避免三路失效时分数失真
            w_vec = 1.45 if item["online_vec_score"] is not None else 0.90
            w_kw = 1.15 if enable_keyword else 0.0
            w_struct = 1.30 if enable_rule_direct else 0.0
            rrf = (
                w_struct / (k_rrf + item["rank_struct"])
                + w_kw / (k_rrf + item["rank_kw"])
                + w_vec / (k_rrf + item["rank_vec"])
            )
            domain_bonus = (
                (item["struct_score"] * 0.025 if enable_rule_direct else 0.0)
                + (min(item["kw_score"], 8.0) * 0.018 if enable_keyword else 0.0)
                + max(0.0, item["vec_score"]) * (0.25 if item["online_vec_score"] is not None else 0.04)
            )
            item["rrf_hybrid_score"] = rrf + domain_bonus
            item["final_score"] = item["rrf_hybrid_score"]

        # 6. 按三路各自选出受控候选集并标记命中来源（保证三路对比可追踪、同版本只核验一次）
        vector_families: set[tuple[str, ...]] = set()
        keyword_families: set[tuple[str, ...]] = set()
        rule_families: set[tuple[str, ...]] = set()

        # (A) 向量主召回（在线向量优先；若无在线向量则用本地特征向量 Top-30）
        vec_sorted = sorted(dedup_pool, key=lambda x: x["vec_score"], reverse=True)
        vec_limit = 40 if active_query_vecs else 30
        vec_tag = "VECTOR" if active_query_vecs else "VECTOR_LOCAL"
        for item in vec_sorted:
            if len(vector_families) >= vec_limit:
                break
            # 前若干待遇族允许低分兜底，之后仅保留相似度有实质意义的条目，避免尾部噪声挤占名额
            if (
                item["online_vec_score"] is not None
                and item["online_vec_score"] <= VECTOR_WEAK_SCORE
                and len(vector_families) >= VECTOR_FALLBACK_MIN_FAMILIES_ONLINE
            ):
                continue
            if (
                item["online_vec_score"] is None
                and item["local_vec_score"] <= 0.0
                and len(vector_families) >= VECTOR_FALLBACK_MIN_FAMILIES_LOCAL
            ):
                continue
            vector_families.add(item["benefit_key"])
            if vec_tag not in item["retrieval_sources"]:
                item["retrieval_sources"].append(vec_tag)

        # (B) 关键词精确补充
        if enable_keyword:
            kw_sorted = sorted(dedup_pool, key=lambda x: x["kw_score"], reverse=True)
            for item in kw_sorted:
                if len(keyword_families) >= 30:
                    break
                if item["kw_score"] <= 0:
                    break
                keyword_families.add(item["benefit_key"])
                if "KEYWORD" not in item["retrieval_sources"]:
                    item["retrieval_sources"].append("KEYWORD")

        # (C) 结构化条件与规则直通
        if enable_rule_direct:
            struct_sorted = sorted(dedup_pool, key=lambda x: x["struct_score"], reverse=True)
            for item in struct_sorted:
                if len(rule_families) >= 24:
                    break
                # 结构化分降序，一旦出现 0 分即可整体截断，后续条目不可能再入选
                if item["struct_score"] <= 0:
                    break
                rule_families.add(item["benefit_key"])
                if "RULE_DIRECT" not in item["retrieval_sources"]:
                    item["retrieval_sources"].append("RULE_DIRECT")

            for item in dedup_pool:
                bk = item["benefit_key"]
                prv = item["prv"]
                explicit = focus_measure_id and item["pm"].measure_id == focus_measure_id
                is_survey_supp = bool(item.get("survey_tag") and str(item["survey_tag"]).startswith("SUPPLEMENT_"))
                is_direct_core = False
                if item["region_verdict"] == "TRUE" and prv and prv.status == "APPROVED":
                    # 仅属地确认为本县且规则已审核时预跑一次判定，结果缓存给后续资格核验复用
                    verdict = DeterministicRuleEngine.evaluate_measure(
                        rule_json=item["qualification_rule"], approval_state=prv.status, family_facts=qualification_facts,
                    )
                    item["_cached_eval_res"] = verdict
                    is_direct_core = verdict["verdict"] == "TRUE" and has_substantive_evidence(verdict)
                if explicit or is_direct_core or is_survey_supp:
                    rule_families.add(bk)
                    if "RULE_DIRECT" not in item["retrieval_sources"]:
                        item["retrieval_sources"].append("RULE_DIRECT")

        selected_keys = vector_families | keyword_families | rule_families
        merged_by_key: dict[tuple[str, ...], dict[str, Any]] = {}
        sources_by_key: dict[tuple[str, ...], list[str]] = {}

        # Sort merged candidates by hybrid score so primary representative is strongest
        for item in sorted(dedup_pool, key=lambda x: x["rrf_hybrid_score"], reverse=True):
            bk = item["benefit_key"]
            if bk not in selected_keys:
                continue
            for src in item["retrieval_sources"]:
                sources_by_key.setdefault(bk, [])
                if src not in sources_by_key[bk]:
                    sources_by_key[bk].append(src)
            if bk not in merged_by_key:
                # 每个待遇族只保留融合分最高的版本作为主展示项，其余版本转入 regional_versions 对照
                merged_by_key[bk] = item

        results = list(merged_by_key.values())
        if enable_rule_direct:
            results = SurveyOptimizer.ensure_survey_candidates_in_pool(
                results, dedup_pool, survey_profile
            )

        for item in results:
            bk = item["benefit_key"]
            item["retrieval_sources"] = list(sources_by_key.get(bk) or item.get("retrieval_sources") or [])
            # 只保留“本级/上级”的政策版本（本县、所属设区市、江西省）。
            # 政策按省→市→县逐级向下，一户只属于一个县，其他县区版本对本户没有适用性，
            # 既不能作为对照，也不应参与同一待遇族的择优评估。
            item_pmv = item["pmv"]
            item_scopes = [item_pmv.region_text] if item_pmv.region_text else list(item_pmv.applicable_regions or [])
            item["regional_versions"] = [
                version
                for version in versions_by_benefit[bk]
                if version is not item
                and any(
                    is_hierarchy_related(base, other)
                    for base in item_scopes
                    for other in (
                        [version["pmv"].region_text]
                        if version["pmv"].region_text
                        else list(version["pmv"].applicable_regions or [])
                    )
                )
            ]
            for rv in item["regional_versions"]:
                rv["retrieval_sources"] = list(item["retrieval_sources"])

        # 主动让出事件循环，避免大批量并发时多户同步 CPU 计算饿死已发出的异步模型套接字与超时计时器
        await asyncio.sleep(0)

        stats = {
            "retrieval_mode": retrieval_mode,
            "catalog_size": len(rows),
            "pool_size": len(filtered_rows),
            "need_queries_count": len(need_queries),
            "vector_hits": len(vector_families),
            "keyword_hits": len(keyword_families),
            "rule_direct_hits": len(rule_families),
            "merged_candidates": len(results),
            "index_coverage": f"{indexed_chunks}/{total_chunks}" if total_chunks else "0/0",
        }
        logger.info(
            "matching.retrieval mode=%s catalog=%d pool=%d vec=%d kw=%d rule=%d merged=%d emb=%s duration_ms=%.0f",
            retrieval_mode, len(rows), len(filtered_rows), len(vector_families), len(keyword_families),
            len(rule_families), len(results), embedding_status, (perf_counter() - started) * 1000,
        )
        return results, {
            "embedding_status": embedding_status,
            "index_key": idx_key,
            "catalog_revision": snap.get("catalog_revision", 1),
            "stats": stats,
        }
