import os
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    APP_NAME: str = "知策 · 江西省智能帮扶工作台 API"
    APP_VERSION: str = "1.2.0"

    # 数据库与存储配置
    BASE_DIR: Path = Path(__file__).resolve().parent.parent
    POLICY_SAMPLE_DIR: Path = BASE_DIR.parent / "政策文件"
    STORAGE_ROOT: Path = Path(os.getenv("STORAGE_ROOT", str(Path(__file__).resolve().parent.parent / "storage")))
    DATABASE_URL: str = os.getenv(
        "DATABASE_URL",
        f"sqlite+aiosqlite:///{(Path(__file__).resolve().parent.parent / 'storage' / 'aid_match.db').as_posix()}",
    )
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
    CHAT_CONCURRENCY: int = int(os.getenv("CHAT_CONCURRENCY", "3"))
    EMBEDDING_CONCURRENCY: int = int(os.getenv("EMBEDDING_CONCURRENCY", "4"))
    RERANKER_CONCURRENCY: int = int(os.getenv("RERANKER_CONCURRENCY", "2"))
    CHAT_ATTRIBUTION_BATCH_SIZE: int = int(os.getenv("CHAT_ATTRIBUTION_BATCH_SIZE", "5"))
    CHAT_EXTRACT_TIMEOUT_SEC: float = float(os.getenv("CHAT_EXTRACT_TIMEOUT_SEC", "10.0"))
    CHAT_HARD_CASE_TIMEOUT_SEC: float = float(os.getenv("CHAT_HARD_CASE_TIMEOUT_SEC", "14.0"))
    CHAT_HARD_CASE_MIN_CHARS: int = int(os.getenv("CHAT_HARD_CASE_MIN_CHARS", "380"))
    CHAT_CLAUSE_VERIFY_TIMEOUT_SEC: float = float(os.getenv("CHAT_CLAUSE_VERIFY_TIMEOUT_SEC", "18.0"))
    CHAT_ATTRIBUTION_TIMEOUT_SEC: float = float(os.getenv("CHAT_ATTRIBUTION_TIMEOUT_SEC", "15.0"))
    EMBEDDING_TIMEOUT_SEC: float = float(os.getenv("EMBEDDING_TIMEOUT_SEC", "8.0"))
    EMBEDDING_QUERY_BATCH_SIZE: int = int(os.getenv("EMBEDDING_QUERY_BATCH_SIZE", "32"))
    RERANKER_MAX_DOCS_PER_FAMILY: int = int(os.getenv("RERANKER_MAX_DOCS_PER_FAMILY", "4"))
    BATCH_REQUEST_BUDGET_SEC: float = float(os.getenv("BATCH_REQUEST_BUDGET_SEC", "45.0"))
    ENABLE_LLM_FACT_EXTRACTION: bool = os.getenv("ENABLE_LLM_FACT_EXTRACTION", "true").lower() not in ("false", "0", "no")
    STRICT_LLM_EXTRACT_ALL: bool = os.getenv("STRICT_LLM_EXTRACT_ALL", "false").lower() not in ("false", "0", "no")
    ENABLE_LLM_CLAUSE_VERIFICATION: bool = os.getenv("ENABLE_LLM_CLAUSE_VERIFICATION", "true").lower() not in ("false", "0", "no")
    ENABLE_BATCH_CHAT_ATTRIBUTION: bool = os.getenv("ENABLE_BATCH_CHAT_ATTRIBUTION", "true").lower() not in ("false", "0", "no")
    BATCH_ATTRIBUTION_PRIORITY_ONLY: bool = os.getenv("BATCH_ATTRIBUTION_PRIORITY_ONLY", "false").lower() not in ("false", "0", "no")
    ENABLE_ONLINE_VECTOR_PRIMARY: bool = os.getenv("ENABLE_ONLINE_VECTOR_PRIMARY", "true").lower() not in ("false", "0", "no")
    ENABLE_POST_QUALIFICATION_RERANK: bool = os.getenv("ENABLE_POST_QUALIFICATION_RERANK", "true").lower() not in ("false", "0", "no")

    # 上下文与智能压缩预算
    DEFAULT_CONTEXT_LIMIT: int = 32768
    DEFAULT_MAX_OUTPUT_TOKENS: int = 2048
    DEFAULT_SAFETY_MARGIN: int = 1024
    DEFAULT_COMPRESSION_THRESHOLD_PCT: int = 75
    SESSION_TTL_HOURS: int = 72

    # 农户发展意愿调研问卷辅助匹配开关（支持一键回退为纯家庭档案匹配模式）
    ENABLE_SURVEY_MATCHING: bool = os.getenv("ENABLE_SURVEY_MATCHING", "true").lower() not in ("false", "0", "no")


settings = Settings()
settings.STORAGE_ROOT.mkdir(parents=True, exist_ok=True)
(settings.STORAGE_ROOT / "originals").mkdir(parents=True, exist_ok=True)
(settings.STORAGE_ROOT / "attachments").mkdir(parents=True, exist_ok=True)
