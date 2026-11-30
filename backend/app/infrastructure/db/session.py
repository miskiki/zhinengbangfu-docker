from typing import Any, AsyncGenerator
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker, Session
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from app.config import settings
from app.infrastructure.db.models import (
    Base,
    Conversation,
    ConversationMessage,
    MatchTask,
    ModelProfile,
    EmbeddingProfile,
)


class SyncToAsyncSessionAdapter:
    """
    轻量异步适配器：当本地开发环境使用内置 sqlite3 且未安装 aiosqlite 时，
    提供与 SQLAlchemy 2.0 AsyncSession 完全一致的异步接口；
    在 Docker / PostgreSQL (postgresql+asyncpg) 环境下则直接使用原生 AsyncSession。
    """

    def __init__(self, sync_session: Session):
        self._session = sync_session

    async def __aenter__(self) -> "SyncToAsyncSessionAdapter":
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        self._session.close()

    def add(self, instance: Any) -> None:
        self._session.add(instance)

    async def get(self, model, identity):
        return self._session.get(model, identity)

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        return self._session.execute(statement, *args, **kwargs)

    async def delete(self, instance: Any) -> None:
        self._session.delete(instance)

    async def commit(self) -> None:
        self._session.commit()

    async def flush(self) -> None:
        self._session.flush()

    async def rollback(self) -> None:
        self._session.rollback()

    async def close(self) -> None:
        self._session.close()


_use_sync_adapter = False
_sync_engine = None
_SyncSessionFactory = None
engine = None
AsyncSessionLocal = None

db_url = settings.DATABASE_URL
if db_url.startswith("sqlite+aiosqlite"):
    try:
        import aiosqlite  # noqa: F401

        engine = create_async_engine(db_url, echo=False, future=True)
        AsyncSessionLocal = async_sessionmaker(
            bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
    except ImportError:
        _use_sync_adapter = True
        sync_url = db_url.replace("sqlite+aiosqlite://", "sqlite://")
        _sync_engine = create_engine(
            sync_url, connect_args={"check_same_thread": False}, future=True
        )
        _SyncSessionFactory = sessionmaker(
            bind=_sync_engine, expire_on_commit=False, autoflush=False
        )

        def _make_adapted_session() -> SyncToAsyncSessionAdapter:
            return SyncToAsyncSessionAdapter(_SyncSessionFactory())

        AsyncSessionLocal = _make_adapted_session
else:
    engine = create_async_engine(db_url, echo=False, future=True)
    AsyncSessionLocal = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )


async def dispose_db() -> None:
    if _use_sync_adapter and _sync_engine is not None:
        _sync_engine.dispose()
    elif engine is not None:
        await engine.dispose()


async def get_db() -> AsyncGenerator[Any, None]:
    async with AsyncSessionLocal() as session:
        yield session



async def init_db() -> None:
    if _use_sync_adapter and _sync_engine is not None:
        Base.metadata.create_all(bind=_sync_engine)
    else:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    # 初始化默认模型配置与Embedding版本（无硬编码假政策，政策库由用户自主上传）
    async with AsyncSessionLocal() as session:
        res = await session.execute(select(ModelProfile))
        existing_profiles = {p.role: p for p in res.scalars().all()}

        if "chat" not in existing_profiles:
            session.add(
                ModelProfile(
                    profile_id="MP_CHAT_DEFAULT",
                    role="chat",
                    model_name=settings.CHAT_MODEL_NAME,
                    endpoint_url=settings.CHAT_MODEL_ENDPOINT,
                    api_key_masked="",
                    capability_json={
                        "context_limit": settings.DEFAULT_CONTEXT_LIMIT,
                        "max_output_tokens": settings.DEFAULT_MAX_OUTPUT_TOKENS,
                        "safety_margin": settings.DEFAULT_SAFETY_MARGIN,
                        "compression_threshold": settings.DEFAULT_COMPRESSION_THRESHOLD_PCT,
                        "supports_json_schema": True,
                    },
                    status="STANDBY_FALLBACK" if not settings.CHAT_MODEL_API_KEY else "READY",
                )
            )

        if "embedding" not in existing_profiles:
            session.add(
                ModelProfile(
                    profile_id="MP_EMB_DEFAULT",
                    role="embedding",
                    model_name=settings.EMBEDDING_MODEL_NAME,
                    endpoint_url=settings.EMBEDDING_MODEL_ENDPOINT,
                    api_key_masked="",
                    capability_json={
                        "dimensions": settings.EMBEDDING_DIMENSIONS,
                        "normalize": True,
                        "metric": "cosine",
                        "embedding_profile_version": "EMB_V1",
                    },
                    status="STANDBY_FALLBACK" if not settings.EMBEDDING_MODEL_ENDPOINT else "READY",
                )
            )

        if "reranker" not in existing_profiles:
            session.add(
                ModelProfile(
                    profile_id="MP_RERANK_DEFAULT",
                    role="reranker",
                    model_name=settings.RERANKER_MODEL_NAME,
                    endpoint_url=settings.RERANKER_MODEL_ENDPOINT,
                    api_key_masked="",
                    capability_json={
                        "max_batch": settings.RERANKER_MAX_BATCH,
                        "timeout_sec": settings.RERANKER_TIMEOUT_SEC,
                        "fallback_strategy": "RRF_DOMAIN_HYBRID_V1",
                        "fallback_description": "Reranker掉线或未配置时自动启用RRF倒数秩融合+领域多维特征加权精排兜底",
                    },
                    status="STANDBY_FALLBACK" if not settings.RERANKER_MODEL_ENDPOINT else "READY",
                )
            )

        if "memory" not in existing_profiles:
            session.add(
                ModelProfile(
                    profile_id="MP_MEMORY_DEFAULT",
                    role="memory",
                    model_name="ContextBudgetManager-V1",
                    endpoint_url="",
                    api_key_masked="",
                    capability_json={
                        "context_limit": settings.DEFAULT_CONTEXT_LIMIT,
                        "max_output_tokens": settings.DEFAULT_MAX_OUTPUT_TOKENS,
                        "safety_margin": settings.DEFAULT_SAFETY_MARGIN,
                        "compression_threshold": settings.DEFAULT_COMPRESSION_THRESHOLD_PCT,
                    },
                    status="READY",
                )
            )

        emb_res = await session.execute(
            select(EmbeddingProfile).where(EmbeddingProfile.embedding_profile_version == "EMB_V1")
        )
        if not emb_res.scalar_one_or_none():
            session.add(
                EmbeddingProfile(
                    embedding_profile_version="EMB_V1",
                    model_id=settings.EMBEDDING_MODEL_NAME,
                    dimensions=settings.EMBEDDING_DIMENSIONS,
                    metric="cosine",
                    normalize=True,
                    chunk_strategy="MEASURE_CLAUSE_V1",
                    status="ACTIVE",
                )
            )

        await session.commit()

    # 清理历史遗留的“误报推荐表”：旧版本会把纯政策咨询（如“什么是低保”）
    # 误判为家庭匹配并落库为 POLICY_RECOMMENDATIONS，导致历史会话仍渲染
    # 「智能帮扶计划推荐表」。此处用修复后的规划逻辑重新判定并降级这些消息。
    await _purge_stale_agent_recommendations()


async def _purge_stale_agent_recommendations() -> None:
    """Downgrade false household recommendation messages left by older versions.

    Only agent-conversation messages that the corrected planner would *no longer*
    classify as a recommendation are touched. Genuine household recommendations,
    as well as the dedicated 帮扶推荐 workbench, are preserved.
    """
    # 局部导入，避免与 policy_agent 之间产生模块级循环依赖。
    from app.domain.agent.policy_agent import PolicyAdvisorAgent
    from app.domain.conversation.extractor import HouseholdFactExtractor
    from app.domain.conversation.fact_admission import admit_household_facts

    async with AsyncSessionLocal() as session:
        conv_rows = (
            await session.execute(select(Conversation))
        ).scalars().all()
        agent_sessions = {
            c.session_id
            for c in conv_rows
            if c.session_id.startswith("AGT_") or c.model_profile_version == "AGENT_V1"
        }
        if not agent_sessions:
            return

        msgs = (
            await session.execute(
                select(ConversationMessage).where(
                    ConversationMessage.session_id.in_(agent_sessions),
                    ConversationMessage.role == "assistant",
                    ConversationMessage.message_type == "POLICY_RECOMMENDATIONS",
                )
            )
        ).scalars().all()
        if not msgs:
            return

        # 收集每个会话的用户提问，优先按 request_id 精确配对，
        # 否则按时间取该助手回复之前最近的一条用户提问。
        user_messages: dict[str, list[Any]] = {}
        for sid in agent_sessions:
            user_messages[sid] = (
                await session.execute(
                    select(ConversationMessage).where(
                        ConversationMessage.session_id == sid,
                        ConversationMessage.role == "user",
                    ).order_by(ConversationMessage.created_at.asc())
                )
            ).scalars().all()
        users_by_request: dict[tuple[str, str], str] = {}
        for sid, umsgs in user_messages.items():
            for um in umsgs:
                if um.request_id:
                    users_by_request[(sid, um.request_id)] = um.text or ""

        stale_task_ids: set[str] = set()
        changed = False

        for msg in msgs:
            payload = msg.structured_payload or {}
            if not payload.get("family_groups"):
                continue
            paired = users_by_request.get((msg.session_id, msg.request_id)) if msg.request_id else None
            if paired is None:
                umsgs = user_messages.get(msg.session_id) or []
                preceding = [um for um in umsgs if msg.created_at is None or um.created_at is None or um.created_at <= msg.created_at]
                paired = (preceding[-1].text if preceding else (umsgs[-1].text if umsgs else "")) or ""
            user_text = paired
            try:
                extracted = HouseholdFactExtractor.extract_facts_from_segment(user_text)
                admitted, _, _ = admit_household_facts(extracted["raw_history"])
                plan = PolicyAdvisorAgent._plan_actions(
                    user_text=user_text,
                    focus_measure_id=None,
                    recent_cited=[],
                    has_prev_household=False,
                    extracted_facts=extracted,
                    eligibility_facts=admitted,
                )
            except Exception:
                # 判定失败时保持原样，绝不误删真实推荐记录。
                continue

            if plan.get("asks_recommend"):
                continue

            # 旧误报：降级为普通回答并移除推荐表载荷。
            new_payload = dict(payload)
            new_payload.pop("family_groups", None)
            new_payload.pop("match_task_id", None)
            new_payload.pop("reranker_mode", None)
            new_payload["legacy_false_recommendation_purged"] = True
            msg.structured_payload = new_payload
            msg.message_type = "TEXT"
            changed = True

            task_id = payload.get("match_task_id")
            if task_id:
                stale_task_ids.add(task_id)

        if stale_task_ids:
            for task in (
                await session.execute(
                    select(MatchTask).where(MatchTask.task_id.in_(stale_task_ids))
                )
            ).scalars().all():
                await session.delete(task)
            changed = True

        if changed:
            await session.commit()

