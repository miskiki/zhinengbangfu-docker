from contextlib import asynccontextmanager
import logging
from time import perf_counter
import traceback
import uuid
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.config import settings
from app.infrastructure.db.session import dispose_db, init_db
from app.api.v1.endpoints import router as v1_router
from app.observability import close_logging, configure_logging, request_id


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    import asyncio

    configure_logging()
    logger.info("backend.starting")
    warmup_task = None
    try:
        await init_db()
        if "sqlite" not in settings.DATABASE_URL.lower():
            async def _warmup_snapshot() -> None:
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
                    raise
                except Exception as exc:
                    logger.warning("backend.snapshot_warmup_skipped error_type=%s", type(exc).__name__)

            warmup_task = asyncio.create_task(_warmup_snapshot())
        logger.info("backend.ready")
        yield
    finally:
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

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID"],
)


@app.middleware("http")
async def monitor_request(request: Request, call_next):
    req_id = f"REQ_{uuid.uuid4().hex}"
    token = request_id.set(req_id)
    started = perf_counter()
    logger.info("request.started method=%s", request.method)
    try:
        try:
            response = await call_next(request)
        except Exception as exc:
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
        route = getattr(request.scope.get("route"), "path", "-")
        logger.log(
            logging.ERROR if response.status_code >= 500 else logging.INFO,
            "request.completed method=%s route=%s status=%d duration_ms=%.0f",
            request.method, route, response.status_code, (perf_counter() - started) * 1000,
        )
        return response
    finally:
        request_id.reset(token)


@app.get("/health")
async def health_check():
    return {
        "status": "ok",
        "service": settings.APP_NAME,
        "version": settings.APP_VERSION,
    }


app.include_router(v1_router)

