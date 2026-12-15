"""全局配置模块：集中定义应用信息、数据库与存储、三大模型网关以及并发/超时等运行参数。"""

import os
import sys
from pathlib import Path
from typing import Optional
from urllib.parse import quote_plus
from pydantic_settings import BaseSettings, SettingsConfigDict


def _read_env_file_map(env_path: Path) -> dict[str, str]:
    """读取 .env 文件并解析为键值字典；文件不存在或不是普通文件时返回空字典。"""
    values: dict[str, str] = {}
    # 部署环境可能未挂载 .env，此时静默返回空表，由调用方回落到默认值
    if not env_path.exists() or not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        # 跳过空行、注释行以及不含等号的非法行，避免解析时抛异常
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        # 只剥离成对引号，值内部可能含有需要保留的空白或特殊字符
        val = val.strip().strip('"').strip("'")
        if key:
            values[key] = val
    return values


def resolve_default_database_url(
    base_dir: Path,
    *,
    deploy_env_path: Optional[Path] = None,
    running_under_pytest: Optional[bool] = None,
) -> str:
    """按优先级解析数据库连接串：显式环境变量 > 测试/强制 SQLite > 部署 .env 中的 PostgreSQL > SQLite。

    输入为项目基础目录，可注入部署 .env 路径与 pytest 判定结果以便测试；返回可直接用于 SQLAlchemy 的异步连接串。
    """
    explicit = os.getenv("DATABASE_URL", "").strip()
    # 显式配置优先级最高，便于容器/生产环境覆盖默认推断
    if explicit:
        return explicit

    sqlite_url = f"sqlite+aiosqlite:///{(base_dir / 'storage' / 'aid_match.db').as_posix()}"
    is_pytest = (
        ("pytest" in sys.modules or bool(os.getenv("PYTEST_CURRENT_TEST")))
        if running_under_pytest is None
        else running_under_pytest
    )
    # 测试环境与显式 USE_SQLITE 一律使用本地 SQLite，避免误连生产库
    if is_pytest or os.getenv("USE_SQLITE", "").strip().lower() in ("1", "true", "yes"):
        return sqlite_url

    env_map = _read_env_file_map(deploy_env_path or (base_dir.parent / "deploy" / ".env"))
    pg_password = (os.getenv("POSTGRES_PASSWORD") or env_map.get("POSTGRES_PASSWORD") or "").strip()
    # 占位口令说明部署方尚未真正配置数据库，此时继续使用 SQLite 而不是拼出必然失败的连接串
    if pg_password and pg_password != "replace_with_a_unique_password":
        pg_user = (os.getenv("POSTGRES_USER") or env_map.get("POSTGRES_USER") or "aid_admin").strip()
        pg_db = (os.getenv("POSTGRES_DB") or env_map.get("POSTGRES_DB") or "aid_match_db").strip()
        pg_host = (os.getenv("POSTGRES_HOST") or env_map.get("POSTGRES_HOST") or "127.0.0.1").strip()
        pg_port = (os.getenv("POSTGRES_PORT") or env_map.get("POSTGRES_PORT") or "5432").strip()
        # 用户名/口令可能含 @、: 等连接串保留字符，必须 URL 编码后才能拼进 DSN
        return f"postgresql+asyncpg://{quote_plus(pg_user)}:{quote_plus(pg_password)}@{pg_host}:{pg_port}/{pg_db}"

    # 未配置可用 PostgreSQL 时兜底到 SQLite，保证单机开发开箱即用
    return sqlite_url


class Settings(BaseSettings):
    """应用配置集合，从环境变量与 .env 文件加载，供各模块通过单例 settings 读取。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_NAME: str = "知策 · 江西省智能帮扶工作台 API"
    APP_VERSION: str = "1.2.0"

    # 数据库与存储配置（本机运行默认直连 deploy/.env 中的 PostgreSQL 容器，测试环境自动隔离至 SQLite）
    BASE_DIR: Path = Path(__file__).resolve().parent.parent
    POLICY_SAMPLE_DIR: Path = BASE_DIR.parent / "政策文件"
    STORAGE_ROOT: Path = Path(os.getenv("STORAGE_ROOT", str(Path(__file__).resolve().parent.parent / "storage")))
    DATABASE_URL: str = resolve_default_database_url(Path(__file__).resolve().parent.parent)
    REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")

    # 3大模型网关配置（已默认接入用户本地局域网模型服务地址）
    MODEL_LOOPBACK_HOST: str = ""
    CHAT_MODEL_NAME: str = os.getenv("CHAT_MODEL_NAME", "auto")
    CHAT_MODEL_ENDPOINT: str = os.getenv("CHAT_MODEL_ENDPOINT", "http://192.168.10.131:8081")
    CHAT_MODEL_API_KEY: str = os.getenv("CHAT_MODEL_API_KEY", "EMPTY")

    EMBEDDING_MODEL_NAME: str = os.getenv("EMBEDDING_MODEL_NAME", "auto")
    EMBEDDING_MODEL_ENDPOINT: str = os.getenv("EMBEDDING_MODEL_ENDPOINT", "http://192.168.10.131:8083")
    EMBEDDING_MODEL_API_KEY: str = os.getenv("EMBEDDING_MODEL_API_KEY", "EMPTY")
    EMBEDDING_DIMENSIONS: int = int(os.getenv("EMBEDDING_DIMENSIONS", "2560"))

    RERANKER_MODEL_NAME: str = os.getenv("RERANKER_MODEL_NAME", "auto")
    RERANKER_MODEL_ENDPOINT: str = os.getenv("RERANKER_MODEL_ENDPOINT", "http://192.168.10.131:8084")
    RERANKER_MODEL_API_KEY: str = os.getenv("RERANKER_MODEL_API_KEY", "EMPTY")
    RERANKER_MAX_BATCH: int = int(os.getenv("RERANKER_MAX_BATCH", "32"))
    RERANKER_TIMEOUT_SEC: float = float(os.getenv("RERANKER_TIMEOUT_SEC", "10.0"))

    # 三模型独立并发控制：开启 cache_prompt 后 Chat 3 槽位热前缀并行，单户流式逐一产出
    CHAT_CONCURRENCY: int = int(os.getenv("CHAT_CONCURRENCY", "6"))
    EMBEDDING_CONCURRENCY: int = int(os.getenv("EMBEDDING_CONCURRENCY", "4"))
    RERANKER_CONCURRENCY: int = int(os.getenv("RERANKER_CONCURRENCY", "2"))
    # 批量匹配在途户数：略高于 CHAT_CONCURRENCY（6 槽位 + 2 户重叠缓冲），既让嵌入/检索/重排与对话推理充分重叠，又避免过多在途户引发队列积压
    PIPELINE_CONCURRENCY: int = int(os.getenv("PIPELINE_CONCURRENCY", "8"))
    # 自动探测 llama.cpp /props 的 total_slots，把并发收敛到服务端真实槽位数；
    # 单槽位服务端自动退化为串行，避免排队把请求拖过超时阈值后静默降级。
    MODEL_SLOT_AUTODETECT: bool = os.getenv("MODEL_SLOT_AUTODETECT", "true").lower() not in ("false", "0", "no")
    CHAT_ATTRIBUTION_BATCH_SIZE: int = int(os.getenv("CHAT_ATTRIBUTION_BATCH_SIZE", "5"))
    CHAT_EXTRACT_TIMEOUT_SEC: float = float(os.getenv("CHAT_EXTRACT_TIMEOUT_SEC", "10.0"))
    CHAT_HARD_CASE_TIMEOUT_SEC: float = float(os.getenv("CHAT_HARD_CASE_TIMEOUT_SEC", "14.0"))
    CHAT_HARD_CASE_MIN_CHARS: int = int(os.getenv("CHAT_HARD_CASE_MIN_CHARS", "380"))
    CHAT_CLAUSE_VERIFY_TIMEOUT_SEC: float = float(os.getenv("CHAT_CLAUSE_VERIFY_TIMEOUT_SEC", "18.0"))
    CHAT_ATTRIBUTION_TIMEOUT_SEC: float = float(os.getenv("CHAT_ATTRIBUTION_TIMEOUT_SEC", "15.0"))
    EMBEDDING_TIMEOUT_SEC: float = float(os.getenv("EMBEDDING_TIMEOUT_SEC", "8.0"))
    EMBEDDING_QUERY_BATCH_SIZE: int = int(os.getenv("EMBEDDING_QUERY_BATCH_SIZE", "32"))
    # 跨户合并嵌入：在流式流水线中将短窗内完成抽取的多户合并为一次批量嵌入，消除 50 户全局大栅栏
    EMBED_COALESCE_WINDOW_MS: int = int(os.getenv("EMBED_COALESCE_WINDOW_MS", "40"))
    EMBED_COALESCE_MAX_FAMILIES: int = int(os.getenv("EMBED_COALESCE_MAX_FAMILIES", "16"))
    RERANKER_MAX_DOCS_PER_FAMILY: int = int(os.getenv("RERANKER_MAX_DOCS_PER_FAMILY", "4"))
    # 跨户合并重排：把短时间窗内多户的重排请求合并成一次模型调用，
    # 消除批量场景下逐户 HTTP 往返（50 户约 50 次 -> 个位数）。
    RERANK_COALESCE_ENABLED: bool = os.getenv("RERANK_COALESCE_ENABLED", "true").lower() not in ("false", "0", "no")
    RERANK_COALESCE_WINDOW_MS: int = int(os.getenv("RERANK_COALESCE_WINDOW_MS", "30"))
    RERANK_COALESCE_MAX_FAMILIES: int = int(os.getenv("RERANK_COALESCE_MAX_FAMILIES", "12"))
    BATCH_REQUEST_BUDGET_SEC: float = float(os.getenv("BATCH_REQUEST_BUDGET_SEC", "45.0"))
    ENABLE_LLM_FACT_EXTRACTION: bool = os.getenv("ENABLE_LLM_FACT_EXTRACTION", "true").lower() not in ("false", "0", "no")
    STRICT_LLM_EXTRACT_ALL: bool = os.getenv("STRICT_LLM_EXTRACT_ALL", "false").lower() not in ("false", "0", "no")
    ENABLE_LLM_CLAUSE_VERIFICATION: bool = os.getenv("ENABLE_LLM_CLAUSE_VERIFICATION", "true").lower() not in ("false", "0", "no")
    ENABLE_BATCH_CHAT_ATTRIBUTION: bool = os.getenv("ENABLE_BATCH_CHAT_ATTRIBUTION", "true").lower() not in ("false", "0", "no")
    BATCH_ATTRIBUTION_PRIORITY_ONLY: bool = os.getenv("BATCH_ATTRIBUTION_PRIORITY_ONLY", "false").lower() not in ("false", "0", "no")
    ENABLE_ONLINE_VECTOR_PRIMARY: bool = os.getenv("ENABLE_ONLINE_VECTOR_PRIMARY", "true").lower() not in ("false", "0", "no")
    ENABLE_POST_QUALIFICATION_RERANK: bool = os.getenv("ENABLE_POST_QUALIFICATION_RERANK", "true").lower() not in ("false", "0", "no")
    # 在线对症判断：让大模型逐条判断"这条政策对该户是否对症"（FIT/PARTIAL/MISFIT）
    ENABLE_LLM_FIT_JUDGE: bool = os.getenv("ENABLE_LLM_FIT_JUDGE", "true").lower() not in ("false", "0", "no")
    CHAT_FIT_JUDGE_TIMEOUT_SEC: float = float(os.getenv("CHAT_FIT_JUDGE_TIMEOUT_SEC", "20.0"))
    CHAT_FIT_JUDGE_MAX_CANDIDATES: int = int(os.getenv("CHAT_FIT_JUDGE_MAX_CANDIDATES", "16"))
    CHAT_FIT_JUDGE_BATCH_SIZE: int = int(os.getenv("CHAT_FIT_JUDGE_BATCH_SIZE", "5"))
    # 对症判断分块数：在多户并发（PIPELINE_CONCURRENCY=6）与 6 槽位模型服务下，单户 1 块可与槽位 1:1 对齐，
    # 避免 6×2=12 路自相争抢与双倍系统提示词预填充开销。
    CHAT_FIT_JUDGE_CHUNKS: int = int(os.getenv("CHAT_FIT_JUDGE_CHUNKS", "1"))

    # 上下文与智能压缩预算
    DEFAULT_CONTEXT_LIMIT: int = 32768
    DEFAULT_MAX_OUTPUT_TOKENS: int = 2048
    DEFAULT_SAFETY_MARGIN: int = 1024
    DEFAULT_COMPRESSION_THRESHOLD_PCT: int = 75
    SESSION_TTL_HOURS: int = 72

    # 农户发展意愿调研问卷辅助匹配开关（支持一键回退为纯家庭档案匹配模式）
    ENABLE_SURVEY_MATCHING: bool = os.getenv("ENABLE_SURVEY_MATCHING", "true").lower() not in ("false", "0", "no")

    # CORS 安全白名单：禁止通配符 * 与 credentials 共存；生产可通过 CORS_ALLOW_ORIGINS 显式指定唯一域名列表
    CORS_ALLOW_ORIGINS: str = os.getenv("CORS_ALLOW_ORIGINS", "")
    CORS_ALLOW_LAN_ORIGIN_REGEX: str = os.getenv(
        "CORS_ALLOW_LAN_ORIGIN_REGEX",
        r"^https?://(localhost|127\.0\.0\.1|192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(:\d+)?$",
    )

    # 账号登录、RBAC 权限与外部局域网接口 HMAC 签名配置
    AUTH_SESSION_TTL_HOURS: int = int(os.getenv("AUTH_SESSION_TTL_HOURS", "24"))
    AUTH_LOGIN_MAX_ATTEMPTS: int = int(os.getenv("AUTH_LOGIN_MAX_ATTEMPTS", "10"))
    AUTH_LOGIN_WINDOW_SECONDS: int = int(os.getenv("AUTH_LOGIN_WINDOW_SECONDS", "300"))
    # 新机器部署默认不预置硬编码账号，由系统中第一个新注册的账号自动成为默认本地管理员；
    # 若仅需演示环境预置默认管理员/普通账号，可在环境变量显式设置 AUTH_SEED_DEFAULT_ACCOUNTS=true
    AUTH_SEED_DEFAULT_ACCOUNTS: bool = os.getenv("AUTH_SEED_DEFAULT_ACCOUNTS", "false").lower() in ("true", "1", "yes")
    DEFAULT_ADMIN_USERNAME: str = os.getenv("DEFAULT_ADMIN_USERNAME", "admin@zhice.com")
    DEFAULT_ADMIN_PASSWORD: str = os.getenv("DEFAULT_ADMIN_PASSWORD", "Admin@2026")
    DEFAULT_USER_USERNAME: str = os.getenv("DEFAULT_USER_USERNAME", "demo@zhice.com")
    DEFAULT_USER_PASSWORD: str = os.getenv("DEFAULT_USER_PASSWORD", "User@2026")
    EXTERNAL_API_DEFAULT_KEY: str = os.getenv("EXTERNAL_API_DEFAULT_KEY", "ak_batch_console_lan_v1")
    EXTERNAL_API_DEFAULT_SECRET: str = os.getenv("EXTERNAL_API_DEFAULT_SECRET", "sk_zhice_lan_hmac_2026_secret_v1")
    EXTERNAL_API_MAX_SKEW_SECONDS: int = int(os.getenv("EXTERNAL_API_MAX_SKEW_SECONDS", "300"))


settings = Settings()
# 存储目录在导入期即创建，后续上传/日志写入无需各自判空建目录
settings.STORAGE_ROOT.mkdir(parents=True, exist_ok=True)
(settings.STORAGE_ROOT / "originals").mkdir(parents=True, exist_ok=True)
(settings.STORAGE_ROOT / "attachments").mkdir(parents=True, exist_ok=True)
