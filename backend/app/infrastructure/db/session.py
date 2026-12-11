"""数据库会话与初始化：按 DATABASE_URL 选择原生 AsyncSession 或 sqlite3 同步适配器，并提供建表、默认模型配置初始化与历史脏数据清理。"""

from typing import Any, AsyncGenerator
from sqlalchemy import create_engine, inspect, select, text, update
from sqlalchemy.orm import sessionmaker, Session
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from app.config import settings
from app.infrastructure.db.models import (
    ApiClientCredential,
    Base,
    Conversation,
    ConversationMessage,
    MatchTask,
    ModelProfile,
    EmbeddingProfile,
    UserAccount,
)


class SyncToAsyncSessionAdapter:
    """
    轻量异步适配器：当本地开发环境使用内置 sqlite3 且未安装 aiosqlite 时，
    提供与 SQLAlchemy 2.0 AsyncSession 完全一致的异步接口；
    在 Docker / PostgreSQL (postgresql+asyncpg) 环境下则直接使用原生 AsyncSession。

    中文说明：仅在本地 sqlite 缺少 aiosqlite 时启用，用同步 Session 模拟 AsyncSession 的常用接口。
    """

    def __init__(self, sync_session: Session):
        """保存底层同步 Session 供各异步方法转发调用。"""
        self._session = sync_session

    async def __aenter__(self) -> "SyncToAsyncSessionAdapter":
        """进入异步上下文时返回适配器自身。"""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """退出上下文时关闭底层同步会话。"""
        self._session.close()

    def add(self, instance: Any) -> None:
        """把 ORM 实例加入当前会话（不立即写库）。"""
        self._session.add(instance)

    async def get(self, model, identity):
        """按主键查询实体，异步包装同步实现。"""
        return self._session.get(model, identity)

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> Any:
        """执行 SQLAlchemy 语句并返回结果对象。"""
        return self._session.execute(statement, *args, **kwargs)

    async def delete(self, instance: Any) -> None:
        """标记删除实例，实际删除在 flush/commit 时执行。"""
        self._session.delete(instance)

    async def commit(self) -> None:
        """提交当前事务。"""
        self._session.commit()

    async def flush(self) -> None:
        """把挂起变更刷入事务但不提交。"""
        self._session.flush()

    async def rollback(self) -> None:
        """回滚当前事务。"""
        self._session.rollback()

    async def close(self) -> None:
        """关闭底层会话。"""
        self._session.close()


_use_sync_adapter = False
_sync_engine = None
_SyncSessionFactory = None
engine = None
AsyncSessionLocal = None

db_url = settings.DATABASE_URL
if db_url.startswith("sqlite+aiosqlite"):  # sqlite 异步驱动优先；驱动缺失时才退回同步适配器。
    try:
        import aiosqlite  # noqa: F401

        engine = create_async_engine(db_url, echo=False, future=True)
        AsyncSessionLocal = async_sessionmaker(
            bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
        )
    except ImportError:  # 没有 aiosqlite 时用同步引擎 + 适配器，保证本地开发无需额外依赖。
        _use_sync_adapter = True
        sync_url = db_url.replace("sqlite+aiosqlite://", "sqlite://")  # 把异步 URL 换成同步驱动 URL，其余参数保持不变。
        _sync_engine = create_engine(
            sync_url, connect_args={"check_same_thread": False}, future=True  # 关闭线程检查，因为 SQLAlchemy 可能在不同线程中复用连接。
        )
        _SyncSessionFactory = sessionmaker(
            bind=_sync_engine, expire_on_commit=False, autoflush=False
        )

        def _make_adapted_session() -> SyncToAsyncSessionAdapter:
            """工厂函数：每次调用创建一个基于同步 Session 的异步适配器实例。"""
            return SyncToAsyncSessionAdapter(_SyncSessionFactory())

        AsyncSessionLocal = _make_adapted_session  # 工厂函数每次调用创建一个新的适配器会话。
else:
    engine = create_async_engine(
        db_url,
        echo=False,
        future=True,
        pool_pre_ping=True,
    )  # 非 sqlite 场景（如 PostgreSQL+asyncpg）开启连接探活，避免容器端口转发空闲断连导致写入挂起。
    AsyncSessionLocal = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )


async def dispose_db() -> None:
    """释放数据库引擎连接池（应用关闭时调用）。"""
    if _use_sync_adapter and _sync_engine is not None:  # 同步适配器没有异步 dispose，需单独释放同步引擎。
        _sync_engine.dispose()
    elif engine is not None:
        await engine.dispose()


async def get_db() -> AsyncGenerator[Any, None]:
    """FastAPI 依赖：每个请求提供一个数据库会话，退出时自动关闭。"""
    async with AsyncSessionLocal() as session:  # 请求结束（含异常）时自动关闭会话。
        yield session



def _ensure_schema_migrations(sync_conn: Any) -> None:
    """为存量数据库补齐增量字段（如 conversation.owner_user_id），兼容 PostgreSQL 与 SQLite。"""
    inspector = inspect(sync_conn)
    if "conversation" in inspector.get_table_names():
        col_names = {col["name"] for col in inspector.get_columns("conversation")}
        if "owner_user_id" not in col_names:
            sync_conn.execute(text("ALTER TABLE conversation ADD COLUMN owner_user_id VARCHAR(64)"))
            sync_conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_conversation_owner_user_id ON conversation (owner_user_id)"
                )
            )


async def _bootstrap_auth_and_api_clients(session: AsyncSession) -> None:
    """初始化局域网外部测试子系统 API 凭证；仅在显式开启 AUTH_SEED_DEFAULT_ACCOUNTS 时预置演示账号，否则由首个新注册账号自动成为默认本地管理员。"""
    from app.infrastructure.security.auth import hash_password

    admin_row: Any = None
    if settings.AUTH_SEED_DEFAULT_ACCOUNTS:
        admin_username = (settings.DEFAULT_ADMIN_USERNAME or "admin@zhice.com").strip().lower()
        admin_row = (
            await session.execute(select(UserAccount).where(UserAccount.user_id == "USR_ADMIN_DEFAULT"))
        ).scalar_one_or_none()
        if admin_row is None:
            admin_row = (
                await session.execute(select(UserAccount).where(UserAccount.username == admin_username))
            ).scalar_one_or_none()
        if admin_row is None:
            admin_row = UserAccount(
                user_id="USR_ADMIN_DEFAULT",
                username=admin_username,
                display_name="系统管理员",
                role="admin",
                password_hash=hash_password(settings.DEFAULT_ADMIN_PASSWORD or "Admin@2026"),
                department="系统管理组",
                is_active=True,
            )
            session.add(admin_row)
        elif admin_row.user_id == "USR_ADMIN_DEFAULT" and (
            "@" not in (admin_row.username or "") or (admin_row.username or "").endswith(".local")
        ):
            # 将旧版非标准后缀默认管理员账号平滑升级为常规邮箱后缀
            admin_row.username = admin_username

        demo_username = (settings.DEFAULT_USER_USERNAME or "demo@zhice.com").strip().lower()
        if demo_username and demo_username != admin_username:
            demo_row = (
                await session.execute(select(UserAccount).where(UserAccount.user_id == "USR_DEMO_DEFAULT"))
            ).scalar_one_or_none()
            if demo_row is None:
                demo_row = (
                    await session.execute(select(UserAccount).where(UserAccount.username == demo_username))
                ).scalar_one_or_none()
            if demo_row is None:
                session.add(
                    UserAccount(
                        user_id="USR_DEMO_DEFAULT",
                        username=demo_username,
                        display_name="业务经办员",
                        role="user",
                        password_hash=hash_password(settings.DEFAULT_USER_PASSWORD or "User@2026"),
                        department="基层帮扶业务组",
                        is_active=True,
                    )
                )
            elif demo_row.user_id == "USR_DEMO_DEFAULT" and (
                "@" not in (demo_row.username or "") or (demo_row.username or "").endswith(".local")
            ):
                # 将旧版非标准后缀默认演示账号平滑升级为常规邮箱后缀
                demo_row.username = demo_username
    else:
        # 存量机器若已有管理员账号，优先定位以便归属未标记历史会话；全新机器此时为空，等待首个注册账号成为本地管理员
        admin_row = (
            await session.execute(
                select(UserAccount)
                .where(UserAccount.role == "admin", UserAccount.is_active == True)  # noqa: E712
                .order_by(UserAccount.created_at.asc())
            )
        ).scalars().first()

    existing_clients = (await session.execute(select(ApiClientCredential))).scalars().all()
    if not existing_clients:
        session.add(
            ApiClientCredential(
                client_id="CLI_BATCH_CONSOLE_DEFAULT",
                name="批量匹配测试子系统 (batch-api-console)",
                api_key=settings.EXTERNAL_API_DEFAULT_KEY,
                api_secret=settings.EXTERNAL_API_DEFAULT_SECRET,
                scopes=["batch:recommend", "policy:read"],
                is_active=True,
                created_by=admin_row.user_id if admin_row is not None else "SYSTEM_BOOTSTRAP",
            )
        )

    await session.flush()
    # 若库中已有管理员，将存量未归属用户的历史会话统一划归管理员；全新空库由首个注册管理员接管
    if admin_row is not None:
        await session.execute(
            update(Conversation)
            .where(Conversation.owner_user_id.is_(None))
            .values(owner_user_id=admin_row.user_id)
        )


async def init_db() -> None:
    """建表并补齐默认模型/嵌入配置、默认账号与外部 API 凭证，然后清理历史误报推荐数据。"""
    if _use_sync_adapter and _sync_engine is not None:  # 同步路径直接 create_all，异步路径交给 run_sync。
        Base.metadata.create_all(bind=_sync_engine)
        with _sync_engine.begin() as sync_conn:
            _ensure_schema_migrations(sync_conn)
    else:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(_ensure_schema_migrations)

    # 初始化默认模型配置与Embedding版本（无硬编码假政策，政策库由用户自主上传）
    async with AsyncSessionLocal() as session:  # 默认配置初始化使用独立会话，避免与建表事务耦合。
        res = await session.execute(select(ModelProfile))
        existing_profiles = {p.role: p for p in res.scalars().all()}

        if "chat" not in existing_profiles:  # 缺少 chat 配置时按全局设置补一条默认配置。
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
                    status="STANDBY_FALLBACK" if not settings.CHAT_MODEL_API_KEY else "READY",  # 没有 API Key 时标记为待命兜底，避免前端误以为可用。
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
                    status="STANDBY_FALLBACK" if not settings.EMBEDDING_MODEL_ENDPOINT else "READY",  # 未配置端点同样标记为待命兜底。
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

        emb_res = await session.execute(  # 检查 EMB_V1 向量版本是否已登记，避免重复插入。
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

        await _bootstrap_auth_and_api_clients(session)
        await session.commit()  # 默认配置、嵌入版本、账号与外部凭证一次性提交。

    # 清理历史遗留的“误报推荐表”：旧版本会把纯政策咨询（如“什么是低保”）
    # 误判为家庭匹配并落库为 POLICY_RECOMMENDATIONS，导致历史会话仍渲染
    # 「智能帮扶计划推荐表」。此处用修复后的规划逻辑重新判定并降级这些消息。
    await _purge_stale_agent_recommendations()


async def _purge_stale_agent_recommendations() -> None:
    """Downgrade false household recommendation messages left by older versions.

    Only agent-conversation messages that the corrected planner would *no longer*
    classify as a recommendation are touched. Genuine household recommendations,
    as well as the dedicated 帮扶推荐 workbench, are preserved.

    中文说明：扫描历史助手消息，把旧版本误判为推荐的政策咨询降级为普通文本，并删除对应的匹配任务。
    """
    # 局部导入，避免与 policy_agent 之间产生模块级循环依赖。
    from app.domain.agent.policy_agent import PolicyAdvisorAgent
    from app.domain.conversation.extractor import HouseholdFactExtractor
    from app.domain.conversation.fact_admission import admit_household_facts

    async with AsyncSessionLocal() as session:
        conv_rows = (
            await session.execute(select(Conversation))
        ).scalars().all()
        agent_sessions = {  # 只处理智能体会话（AGT_ 前缀或 AGENT_V1 版本）。
            c.session_id
            for c in conv_rows
            if c.session_id.startswith("AGT_") or c.model_profile_version == "AGENT_V1"
        }
        if not agent_sessions:  # 没有智能体会话时无需清理，直接返回。
            return

        msgs = (  # 只取助手侧的政策推荐消息作为候选。
            await session.execute(
                select(ConversationMessage).where(
                    ConversationMessage.session_id.in_(agent_sessions),
                    ConversationMessage.role == "assistant",
                    ConversationMessage.message_type == "POLICY_RECOMMENDATIONS",
                )
            )
        ).scalars().all()
        if not msgs:  # 没有候选消息时直接返回。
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

        stale_task_ids: set[str] = set()  # 记录被降级消息关联的匹配任务，稍后一并删除。
        changed = False

        for msg in msgs:
            payload = msg.structured_payload or {}
            if not payload.get("family_groups"):  # 没有 family_groups 的消息不是推荐表，跳过。
                continue
            paired = users_by_request.get((msg.session_id, msg.request_id)) if msg.request_id else None  # 优先按 request_id 精确配对用户提问。
            if paired is None:
                umsgs = user_messages.get(msg.session_id) or []
                preceding = [um for um in umsgs if msg.created_at is None or um.created_at is None or um.created_at <= msg.created_at]  # 没有 request_id 时取该回复之前最近的一条用户提问。
                paired = (preceding[-1].text if preceding else (umsgs[-1].text if umsgs else "")) or ""
            user_text = paired
            try:
                extracted = HouseholdFactExtractor.extract_facts_from_segment(user_text)
                admitted, _, _ = admit_household_facts(extracted["raw_history"])
                plan = PolicyAdvisorAgent._plan_actions(
                    user_text=user_text,
                    focus_measure_id=None,
                    recent_cited=[],
                    has_prev_household=bool(PolicyAdvisorAgent._CONTINUATION_PATCH_CUE.search(user_text)),
                    extracted_facts=extracted,
                    eligibility_facts=admitted,
                )
            except Exception:  # 判定过程异常时保持原记录，宁可漏清理也不误删真实推荐。
                # 判定失败时保持原样，绝不误删真实推荐记录。
                continue

            if plan.get("asks_recommend"):  # 重新判定仍认为需要推荐的消息保留原样。
                continue

            # 旧误报：降级为普通回答并移除推荐表载荷。
            new_payload = dict(payload)  # 复制载荷后移除推荐表相关字段，避免影响其他读取方。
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

        if stale_task_ids:  # 删除与误报消息关联的匹配任务，防止工作台再次展示。
            for task in (
                await session.execute(
                    select(MatchTask).where(MatchTask.task_id.in_(stale_task_ids))
                )
            ).scalars().all():
                await session.delete(task)
            changed = True

        if changed:  # 只有确实发生改动才提交，减少无谓写事务。
            await session.commit()

