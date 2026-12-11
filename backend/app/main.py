"""FastAPI 应用入口：装配生命周期、CORS、请求日志中间件与健康检查路由。"""

from contextlib import asynccontextmanager
import logging
import re
from time import perf_counter
import traceback
from urllib.parse import unquote
import uuid
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import settings
from app.infrastructure.db.session import dispose_db, init_db
from app.api.v1.auth_endpoints import auth_router
from app.api.v1.endpoints import router as v1_router
from app.observability import close_logging, configure_logging, request_id


logger = logging.getLogger(__name__)

# 安全响应头默认值（覆盖安全测试报告 C-5 ③）：API 与前端共用纵深防御基线
_DEFAULT_SECURITY_HEADERS: dict[str, str] = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; "
        "object-src 'none'; frame-ancestors 'none'; base-uri 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}
_CONTROL_PERCENT_RE = re.compile(r"%(?:0[0-9a-fA-F]|1[0-9a-fA-F]|7[fF])")


def _resolve_cors_config() -> tuple[list[str], str | None]:
    """解析 CORS 白名单配置：显式环境变量优先；未指定时仅放行本机与内网私网段，绝不使用通配符 *。"""
    explicit = [o.strip() for o in (settings.CORS_ALLOW_ORIGINS or "").split(",") if o.strip() and o.strip() != "*"]
    if explicit:
        return explicit, None
    default_origins = [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:5180",
        "http://127.0.0.1:5180",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:8010",
        "http://127.0.0.1:8010",
    ]
    lan_regex = (settings.CORS_ALLOW_LAN_ORIGIN_REGEX or "").strip() or None
    return default_origins, lan_regex


def _contains_control_bytes(request: Request) -> bool:
    """检查请求原始路径、解码路径与查询参数是否包含 NUL（%00）等非法控制字符。"""
    raw_path_bytes = request.scope.get("raw_path") or b""
    raw_path_str = raw_path_bytes.decode("latin-1", errors="ignore") if isinstance(raw_path_bytes, (bytes, bytearray)) else str(raw_path_bytes)
    if _CONTROL_PERCENT_RE.search(raw_path_str):
        return True
    for text_val in (raw_path_str, request.url.path, unquote(raw_path_str)):
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text_val):
            return True
    raw_qs = request.scope.get("query_string") or b""
    raw_qs_str = raw_qs.decode("latin-1", errors="ignore") if isinstance(raw_qs, (bytes, bytearray)) else str(raw_qs)
    if "%00" in raw_qs_str.lower() or "\x00" in raw_qs_str:
        return True
    return False


def _apply_security_headers(request: Request, response) -> None:
    """向响应注入统一安全头，并移除服务指纹头；HTTPS 场景下自动补齐 HSTS。"""
    for header_name, header_val in _DEFAULT_SECURITY_HEADERS.items():
        if header_name not in response.headers:
            response.headers[header_name] = header_val
    is_https = (
        request.url.scheme == "https"
        or (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower() == "https"
    )
    if is_https and "Strict-Transport-Security" not in response.headers:
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if "server" in response.headers:
        del response.headers["server"]


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期管理：启动时初始化日志与数据库并预热检索快照，关闭时取消预热任务、释放连接与日志句柄。"""
    import asyncio

    configure_logging()
    logger.info("backend.starting")
    warmup_task = None
    try:
        await init_db()
        # SQLite 场景数据量小且无跨进程连接，跳过预热；仅对 PostgreSQL 等生产库预热
        if "sqlite" not in settings.DATABASE_URL.lower():
            async def _warmup_snapshot() -> None:
                """后台预热政策检索快照，失败只告警不影响服务启动。"""
                try:
                    from app.infrastructure.db.session import AsyncSessionLocal
                    from app.domain.matching.retriever import HybridPolicyRetriever

                    async with AsyncSessionLocal() as db:
                        snap = await HybridPolicyRetriever.load_snapshot(db)
                        logger.info(
                            "backend.snapshot_warmed rows=%d indexed=%d/%d",
                            len(snap.get("rows") or []),
                            snap.get("indexed_chunks", 0),
                            snap.get("total_chunks", 0),
                        )
                except asyncio.CancelledError:
                    # 取消属于正常关闭流程，必须原样抛出以结束任务
                    raise
                except Exception as exc:
                    # 预热是可选优化，任何异常都降级为告警，不阻断应用就绪
                    logger.warning("backend.snapshot_warmup_skipped error_type=%s", type(exc).__name__)

            warmup_task = asyncio.create_task(_warmup_snapshot())
        logger.info("backend.ready")
        yield
    finally:
        # 先取消并等待预热任务，避免关闭数据库连接后后台任务仍在使用连接
        if warmup_task is not None and not warmup_task.done():
            warmup_task.cancel()
            try:
                await warmup_task
            except BaseException:
                pass
        await dispose_db()
        logger.info("backend.stopped")
        close_logging()


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="江西省智能帮扶系统核心 API，支持政策导入、规则校核和政策匹配。",
    lifespan=lifespan,
)

_cors_origins, _cors_origin_regex = _resolve_cors_config()
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_origin_regex=_cors_origin_regex,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Content-Type",
        "Authorization",
        "X-API-Key",
        "X-Timestamp",
        "X-Nonce",
        "X-Signature",
        "X-CSRF-Token",
        "X-Request-ID",
    ],
    expose_headers=["X-Request-ID"],
    max_age=600,
)


@app.middleware("http")
async def monitor_request(request: Request, call_next):
    """HTTP 请求监控与安全基线中间件：拦截控制字符、注入安全头、生成 request_id 并记录耗时。"""
    req_id = f"REQ_{uuid.uuid4().hex}"
    token = request_id.set(req_id)
    started = perf_counter()
    logger.info("request.started method=%s", request.method)
    try:
        if _contains_control_bytes(request):
            response = JSONResponse(
                status_code=400,
                content={"error": {
                    "code": "INVALID_PATH_CHARACTER",
                    "message": "请求路径或参数包含非法控制字符。",
                    "request_id": req_id,
                    "retryable": False,
                    "details": {},
                }},
            )
        else:
            try:
                response = await call_next(request)
            except Exception as exc:
                # 记录调用栈便于定位，但对客户端只返回统一错误结构与请求编号
                frames = traceback.extract_tb(exc.__traceback__)
                logger.error(
                    "request.failed error_type=%s frames=%s",
                    type(exc).__name__,
                    " > ".join(f"{frame.filename}:{frame.lineno}:{frame.name}" for frame in frames),
                )
                response = JSONResponse(
                    status_code=500,
                    content={"error": {
                        "code": "INTERNAL_PROCESSING_ERROR",
                        "message": "后端处理失败，请使用请求编号查询日志。",
                        "request_id": req_id,
                        "retryable": True,
                        "details": {},
                    }},
                )
        response.headers["X-Request-ID"] = req_id
        _apply_security_headers(request, response)
        route = getattr(request.scope.get("route"), "path", "-")
        # 5xx 用 ERROR 级别，其余用 INFO，便于日志平台按级别筛选故障
        logger.log(
            logging.ERROR if response.status_code >= 500 else logging.INFO,
            "request.completed method=%s route=%s status=%d duration_ms=%.0f",
            request.method, route, response.status_code, (perf_counter() - started) * 1000,
        )
        return response
    finally:
        # 无论成功失败都恢复上下文变量，防止 request_id 泄漏到后续请求
        request_id.reset(token)


@app.get("/health")
async def health_check():
    """健康检查端点：返回服务状态、名称与版本，供探活与负载均衡使用。"""
    return {
        "status": "ok",
        "service": settings.APP_NAME,
        "version": settings.APP_VERSION,
    }


app.include_router(auth_router)
app.include_router(v1_router)

