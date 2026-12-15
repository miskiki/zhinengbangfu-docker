"""Independent scheduling, concurrency limits, timeouts, and budget guards for Chat, Embedding, and Reranker models.

中文说明：本模块为对话/嵌入/重排三类模型提供统一的调度层，负责按角色限流、超时控制、预算护栏与失败兜底，向上层只返回结构化结果而不抛异常。
"""

from __future__ import annotations

import asyncio
import heapq
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any, AsyncIterator, Optional
from weakref import WeakKeyDictionary

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.infrastructure.models import capacity
from app.infrastructure.models.gateway import ModelGateway, PRELOADED_PROFILES

logger = logging.getLogger(__name__)


# 对话模型不同阶段的调度优先级（数值越小越优先）：
# 优先完成已在途家庭的归因与对症判断，消除批量并发时的 FIFO 车队效应，把首户产出延迟再砍一半，
# 同时仍保持全部 GPU 槽位满载且绝不饥饿新户抽取（受上层 pipeline_sem 有界控制）。
_CHAT_PURPOSE_PRIORITY: dict[str, int] = {
    "attribution": 0,
    "fit_judge": 1,
    "clause_verify": 1,
    "extract": 2,
}


class _PrioritySemaphore:
    """支持按阶段优先级唤醒的异步信号量，同优先级内严格保持 FIFO 顺序。"""

    def __init__(self, limit: int) -> None:
        """初始化容量上限与等待优先队列。"""
        self._value = max(1, int(limit))
        self._waiters: list[tuple[int, int, asyncio.Future]] = []
        self._seq = 0

    async def acquire(self, priority: int = 2) -> None:
        """按指定优先级申请一个并发槽位；有空闲槽位时立刻返回，否则挂入最小堆等待唤醒。"""
        if self._value > 0:
            self._value -= 1
            return
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._seq += 1
        heapq.heappush(self._waiters, (priority, self._seq, fut))
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                # 唤醒瞬间被取消时立即归还槽位，避免槽位泄漏
                self.release()
            raise

    def release(self) -> None:
        """释放一个槽位，并优先唤醒堆顶最高优先级（未取消）的等待协程。"""
        while self._waiters:
            _, _, fut = heapq.heappop(self._waiters)
            if not fut.done():
                fut.set_result(None)
                return
        self._value += 1

    @asynccontextmanager
    async def slot(self, priority: int = 2) -> AsyncIterator[None]:
        """异步上下文管理器：按优先级占用一个槽位并在退出时自动归还。"""
        await self.acquire(priority)
        try:
            yield
        finally:
            self.release()


class _LoopSemaphorePool:
    """Maintain per-event-loop semaphores so asyncio.run() in tests never hits cross-loop errors.

    中文说明：按事件循环隔离信号量，避免测试中多次 asyncio.run() 触发跨循环错误。
    """

    def __init__(self) -> None:
        """初始化按事件循环索引的信号量表（弱引用，事件循环回收后自动释放）。"""
        self._by_loop: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, int], Any]] = WeakKeyDictionary()

    def get(self, role: str, limit: int) -> Any:
        """取（必要时创建）指定角色与并发上限对应的信号量，保证同一事件循环内复用。"""
        loop = asyncio.get_running_loop()
        cap = max(1, int(limit))
        role_map = self._by_loop.setdefault(loop, {})  # 同一事件循环内按角色缓存信号量表，首次访问时创建。
        key = (role, cap)
        sem = role_map.get(key)
        if sem is None:
            sem = _PrioritySemaphore(cap) if role == "chat" else asyncio.Semaphore(cap)  # 对话角色启用阶段优先级信号量，其余角色保持标准信号量。
            role_map[key] = sem
        return sem


_SEMAPHORES = _LoopSemaphorePool()


async def _role_semaphore(role: str, profiles: Optional[dict[str, Any]], configured: int) -> asyncio.Semaphore:
    """按服务端真实槽位取信号量：单槽位服务端自动收敛为串行，多槽位用满配置上限。

    探测失败（非 llama.cpp / 公网服务）时回退到配置值，行为与改造前一致。
    """
    profile = (profiles or {}).get(role)
    endpoint = (getattr(profile, "endpoint_url", "") or "").strip() if profile else ""
    limit = await capacity.effective_concurrency(role, endpoint, configured)
    return _SEMAPHORES.get(role, limit)


@dataclass
class ExecutionBudget:
    """Tracks elapsed wall time and remaining budget for a single recommendation request or batch.

    中文说明：记录单次请求/批次的墙钟起点与总预算，用于后续判断是否还值得发起模型调用。
    """

    total_budget_sec: float = field(default_factory=lambda: float(settings.BATCH_REQUEST_BUDGET_SEC))
    started_at: float = field(default_factory=perf_counter)

    def remaining_sec(self) -> float:
        """返回当前请求/批次剩余的预算秒数（可能为负）。"""
        return self.total_budget_sec - (perf_counter() - self.started_at)

    def has_budget(self, reserve_sec: float = 0.0) -> bool:
        """判断剩余预算是否大于保留值，用于决定是否还能继续调用模型。"""
        return self.remaining_sec() > reserve_sec


@dataclass
class ModelCallResult:
    """Structured outcome for a single scheduled model call.

    中文说明：统一封装一次模型调用的返回值、状态码、耗时与失败细节。
    """

    value: Any
    status: str  # CALLED | DISABLED | SKIPPED_NOT_NEEDED | SKIPPED_NO_ENDPOINT | BUDGET_SKIPPED | FALLBACK_TIMEOUT | FALLBACK_OFFLINE | FALLBACK_ERROR
    latency_ms: float = 0.0
    detail: str = ""


class ModelScheduler:
    """Decoupled scheduler for Chat, Embedding, and Reranker with per-role concurrency and timeouts.

    中文说明：三类模型的统一入口，内部按角色取信号量并做超时/预算控制。
    """

    @staticmethod
    def _has_active_endpoint(profiles: dict[str, Any], role: str) -> bool:
        """判断某角色是否配置了启用且非空的端点。"""
        profile = profiles.get(role)
        if not profile:
            return False
        if not (profile.capability_json or {}).get("active", True):  # capability_json 里 active 默认为 True，显式关闭的配置不参与调用。
            return False
        return bool((profile.endpoint_url or "").strip())

    @classmethod
    async def call_chat(
        cls,
        db: Optional[AsyncSession],
        *,
        messages: list[dict[str, str]],
        profiles: Optional[dict[str, Any]] = None,
        purpose: str = "attribution",
        max_tokens: int = 520,
        temperature: float = 0.25,
        timeout_sec: Optional[float] = None,
        budget: Optional[ExecutionBudget] = None,
        enabled: bool = True,
    ) -> ModelCallResult:
        """调度一次对话模型调用：受角色并发、超时与预算约束，失败时返回兜底结果而不抛异常。"""
        if not enabled:  # 功能开关关闭时直接返回，连端点都不读取。
            return ModelCallResult(None, "DISABLED")
        if profiles is None and db is not None:
            profiles = await ModelGateway.get_profiles(db)
        if profiles is not None and not cls._has_active_endpoint(profiles, "chat"):  # 配置了 profiles 但没有可用 chat 端点时，跳过调用而不是等待超时。
            return ModelCallResult(None, "SKIPPED_NO_ENDPOINT")

        eff_timeout = timeout_sec or (
            settings.CHAT_EXTRACT_TIMEOUT_SEC if purpose == "extract" else settings.CHAT_ATTRIBUTION_TIMEOUT_SEC
        )
        if budget is not None:
            rem = budget.remaining_sec()
            if rem <= 1.2:  # 剩余预算不足 1.2 秒时不再发起请求，留出收尾时间。
                return ModelCallResult(None, "BUDGET_SKIPPED", detail=f"remaining={rem:.2f}s")
            eff_timeout = min(eff_timeout, max(1.0, rem - 0.5))  # 把单次超时压缩到剩余预算之内，避免整批请求被一个慢调用拖垮。

        sem = await _role_semaphore("chat", profiles, settings.CHAT_CONCURRENCY)
        priority = _CHAT_PURPOSE_PRIORITY.get(purpose, 2)
        started = perf_counter()
        token = PRELOADED_PROFILES.set(profiles) if profiles is not None else None  # 把 profiles 放进上下文变量，供 ModelGateway 内部复用，避免重复查库。
        try:
            sem_ctx = sem.slot(priority) if isinstance(sem, _PrioritySemaphore) else sem
            async with sem_ctx:
                call_timeout = eff_timeout
                if budget is not None:
                    rem_after = budget.remaining_sec()  # 排队等待信号量期间预算可能已被消耗，拿到锁后需再次检查。
                    if rem_after <= 1.2:
                        return ModelCallResult(None, "BUDGET_SKIPPED", detail=f"remaining={rem_after:.2f}s")
                    call_timeout = min(eff_timeout, max(1.0, rem_after - 0.3))
                text = await asyncio.wait_for(
                    ModelGateway.chat_messages(
                        db,
                        messages=messages,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        timeout_sec=call_timeout,
                    ),
                    timeout=call_timeout + 0.5,  # 外层 wait_for 比内层超时多留 0.5 秒，让内层先抛自己的超时异常。
                )
            elapsed = (perf_counter() - started) * 1000
            if text and str(text).strip():  # 模型返回空文本按离线兜底处理，避免把空串当成有效回答。
                return ModelCallResult(str(text).strip(), "CALLED", elapsed)
            return ModelCallResult(None, "FALLBACK_OFFLINE", elapsed)
        except asyncio.TimeoutError:
            elapsed = (perf_counter() - started) * 1000
            logger.warning("scheduler.chat_timeout purpose=%s timeout=%.1fs", purpose, eff_timeout)
            return ModelCallResult(None, "FALLBACK_TIMEOUT", elapsed, f"timeout>{eff_timeout:.1f}s")
        except Exception as exc:
            elapsed = (perf_counter() - started) * 1000
            logger.warning("scheduler.chat_error purpose=%s err=%s", purpose, type(exc).__name__)
            return ModelCallResult(None, "FALLBACK_ERROR", elapsed, type(exc).__name__)
        finally:
            if token is not None:  # 无论成功失败都恢复上下文变量，防止污染同一任务的后续调用。
                PRELOADED_PROFILES.reset(token)

    @classmethod
    async def embed_queries_batch(
        cls,
        db: Optional[AsyncSession],
        *,
        texts: list[str],
        profiles: Optional[dict[str, Any]] = None,
        timeout_sec: Optional[float] = None,
        budget: Optional[ExecutionBudget] = None,
        enabled: bool = True,
    ) -> ModelCallResult:
        """批量生成查询向量：按配置分批、受并发与预算约束，返回向量列表或兜底状态。"""
        if not enabled:
            return ModelCallResult(None, "DISABLED")
        if not texts:  # 空输入无需调用模型，直接返回空结果。
            return ModelCallResult([], "SKIPPED_NOT_NEEDED")
        if profiles is None and db is not None:
            profiles = await ModelGateway.get_profiles(db)
        emb_profile = (profiles or {}).get("embedding")
        if profiles is not None and not cls._has_active_endpoint(profiles, "embedding"):  # 只有 profiles 明确给出时才判断端点可用性；未传时交给下游自行发现。
            return ModelCallResult(None, "SKIPPED_NO_ENDPOINT")

        eff_timeout = timeout_sec or settings.EMBEDDING_TIMEOUT_SEC
        if budget is not None:
            rem = budget.remaining_sec()
            if rem <= 0.8:  # 嵌入预算阈值略低于对话，因为单次嵌入耗时更短。
                return ModelCallResult(None, "BUDGET_SKIPPED", detail=f"remaining={rem:.2f}s")
            eff_timeout = min(eff_timeout, max(0.8, rem - 0.3))

        sem = await _role_semaphore("embedding", profiles, settings.EMBEDDING_CONCURRENCY)
        batch_size = max(1, int(settings.EMBEDDING_QUERY_BATCH_SIZE))
        started = perf_counter()
        all_vecs: list[list[float]] = []
        try:
            async with sem:
                for offset in range(0, len(texts), batch_size):
                    chunk = [t[:400] for t in texts[offset:offset + batch_size]]  # 单条文本截断到 400 字符，控制请求体大小与服务端耗时。
                    vecs = await asyncio.wait_for(
                        ModelGateway.embed_candidates(db, chunk, emb_profile),
                        timeout=eff_timeout + 0.5,
                    )
                    if not vecs or len(vecs) != len(chunk):  # 返回条数不匹配说明服务端截断或丢批，整批按失败处理。
                        elapsed = (perf_counter() - started) * 1000
                        return ModelCallResult(None, "FALLBACK_OFFLINE", elapsed, "incomplete_embedding_batch")
                    all_vecs.extend(vecs)
            return ModelCallResult(all_vecs, "CALLED", (perf_counter() - started) * 1000)
        except asyncio.TimeoutError:
            elapsed = (perf_counter() - started) * 1000
            logger.warning("scheduler.embedding_timeout count=%d timeout=%.1fs", len(texts), eff_timeout)
            return ModelCallResult(None, "FALLBACK_TIMEOUT", elapsed, f"timeout>{eff_timeout:.1f}s")
        except Exception as exc:
            elapsed = (perf_counter() - started) * 1000
            logger.warning("scheduler.embedding_error err=%s", type(exc).__name__)
            return ModelCallResult(None, "FALLBACK_ERROR", elapsed, type(exc).__name__)

    @classmethod
    async def rerank_docs(
        cls,
        db: Optional[AsyncSession],
        *,
        query: str,
        documents: list[str],
        profiles: Optional[dict[str, Any]] = None,
        timeout_sec: Optional[float] = None,
        budget: Optional[ExecutionBudget] = None,
        enabled: bool = True,
    ) -> ModelCallResult:
        """对单户候选文档重排：优先在线 reranker，失败时返回 scores=None 由调用方走 RRF 兜底。"""
        if not enabled:
            return ModelCallResult(None, "DISABLED")
        if len(documents) < 2:  # 少于两条文档时重排没有意义，直接跳过。
            return ModelCallResult(None, "SKIPPED_NOT_NEEDED")
        if profiles is None and db is not None:
            profiles = await ModelGateway.get_profiles(db)
        rr_profile = (profiles or {}).get("reranker")
        # Allow mocked ModelGateway.rerank_candidates even when profile endpoint is empty in unit tests
        has_endpoint = cls._has_active_endpoint(profiles or {}, "reranker")
        eff_timeout = timeout_sec or float(
            ((rr_profile.capability_json if rr_profile else {}) or {}).get("timeout_sec", settings.RERANKER_TIMEOUT_SEC)
        )
        if rr_profile and "qwen" in f"{getattr(rr_profile, 'model_name', '')} {((getattr(rr_profile, 'capability_json', None) or {}).get('nickname', ''))}".lower():  # Qwen reranker 走 completions 打分较慢，超时下限抬高到配置值。
            eff_timeout = max(eff_timeout, float(settings.RERANKER_TIMEOUT_SEC))
        if budget is not None:
            rem = budget.remaining_sec()
            if rem <= 0.8:
                return ModelCallResult(None, "BUDGET_SKIPPED", detail=f"remaining={rem:.2f}s")
            eff_timeout = min(eff_timeout, max(0.8, rem - 0.3))

        sem = await _role_semaphore("reranker", profiles, settings.RERANKER_CONCURRENCY)
        started = perf_counter()
        token = PRELOADED_PROFILES.set(profiles) if profiles is not None else None
        try:
            async with sem:
                call_timeout = eff_timeout
                if budget is not None:
                    rem_after = budget.remaining_sec()
                    if rem_after <= 0.8:
                        return ModelCallResult(None, "BUDGET_SKIPPED", detail=f"remaining={rem_after:.2f}s")
                    call_timeout = min(eff_timeout, max(0.8, rem_after - 0.3))
                scores, mode = await asyncio.wait_for(  # 外层 wait_for 同样比内层超时多 0.5 秒。
                    ModelGateway.rerank_candidates(db, query, documents),
                    timeout=call_timeout + 0.5,
                )
            elapsed = (perf_counter() - started) * 1000
            if scores is not None and len(scores) == len(documents):  # 分数条数与文档数不一致时不能直接使用，交给兜底逻辑。
                return ModelCallResult({"scores": scores, "mode": mode}, "CALLED", elapsed)
            status = "SKIPPED_NO_ENDPOINT" if (profiles is not None and not has_endpoint) else "FALLBACK_OFFLINE"  # 有端点但返回空分数按离线兜底；未配置端点则标记为跳过。
            return ModelCallResult({"scores": None, "mode": mode}, status, elapsed)
        except asyncio.TimeoutError:
            elapsed = (perf_counter() - started) * 1000
            logger.warning("scheduler.rerank_timeout docs=%d timeout=%.1fs", len(documents), eff_timeout)
            return ModelCallResult({"scores": None, "mode": "HYBRID_RRF_FALLBACK"}, "FALLBACK_TIMEOUT", elapsed, f"timeout>{eff_timeout:.1f}s")
        except Exception as exc:
            elapsed = (perf_counter() - started) * 1000
            logger.warning("scheduler.rerank_error err=%s", type(exc).__name__)
            return ModelCallResult({"scores": None, "mode": "HYBRID_RRF_FALLBACK"}, "FALLBACK_ERROR", elapsed, type(exc).__name__)
        finally:
            if token is not None:
                PRELOADED_PROFILES.reset(token)

    @classmethod
    async def rerank_docs_batch(
        cls,
        db: Optional[AsyncSession],
        *,
        batch_inputs: list[tuple[str, list[str]]],
        profiles: Optional[dict[str, Any]] = None,
        timeout_sec: Optional[float] = None,
        budget: Optional[ExecutionBudget] = None,
        enabled: bool = True,
    ) -> ModelCallResult:
        """跨户合并重排：把多户的 (query, docs) 一次性交给 ModelGateway.rerank_batches。

        与 rerank_docs 共用 reranker 信号量、超时与预算护栏；失败时统一返回
        scores=None，由调用方逐户回退，绝不向上抛异常。
        """
        if not enabled:
            return ModelCallResult(None, "DISABLED")
        if not batch_inputs:
            return ModelCallResult([], "SKIPPED_NOT_NEEDED")
        if profiles is None and db is not None:
            profiles = await ModelGateway.get_profiles(db)
        rr_profile = (profiles or {}).get("reranker")
        has_endpoint = cls._has_active_endpoint(profiles or {}, "reranker")
        if profiles is not None and not has_endpoint:  # 没有可用 reranker 端点时整批跳过，由调用方逐户回退。
            return ModelCallResult({"scores": None, "mode": "HYBRID_RRF_FALLBACK"}, "SKIPPED_NO_ENDPOINT")

        eff_timeout = timeout_sec or float(
            ((rr_profile.capability_json if rr_profile else {}) or {}).get("timeout_sec", settings.RERANKER_TIMEOUT_SEC)
        )
        if rr_profile and "qwen" in f"{getattr(rr_profile, 'model_name', '')} {((getattr(rr_profile, 'capability_json', None) or {}).get('nickname', ''))}".lower():
            eff_timeout = max(eff_timeout, float(settings.RERANKER_TIMEOUT_SEC))
        if budget is not None:
            rem = budget.remaining_sec()
            if rem <= 0.8:
                return ModelCallResult({"scores": None, "mode": "HYBRID_RRF_FALLBACK"},
                                       "BUDGET_SKIPPED", detail=f"remaining={rem:.2f}s")
            eff_timeout = min(eff_timeout, max(0.8, rem - 0.3))

        sem = await _role_semaphore("reranker", profiles, settings.RERANKER_CONCURRENCY)
        started = perf_counter()
        token = PRELOADED_PROFILES.set(profiles) if profiles is not None else None
        try:
            async with sem:
                call_timeout = eff_timeout
                if budget is not None:
                    rem_after = budget.remaining_sec()
                    if rem_after <= 0.8:
                        return ModelCallResult({"scores": None, "mode": "HYBRID_RRF_FALLBACK"},
                                               "BUDGET_SKIPPED", detail=f"remaining={rem_after:.2f}s")
                    call_timeout = min(eff_timeout, max(0.8, rem_after - 0.3))
                scores, mode = await asyncio.wait_for(
                    ModelGateway.rerank_batches(db, batch_inputs),
                    timeout=call_timeout + 0.5,
                )
            elapsed = (perf_counter() - started) * 1000
            if scores and len(scores) == len(batch_inputs) and any(s is not None for s in scores):  # 至少有一个非 None 分数才认为批量重排成功。
                return ModelCallResult({"scores": scores, "mode": mode}, "CALLED", elapsed)
            return ModelCallResult({"scores": None, "mode": mode or "HYBRID_RRF_FALLBACK"},
                                   "FALLBACK_OFFLINE", elapsed)
        except asyncio.TimeoutError:
            elapsed = (perf_counter() - started) * 1000
            logger.warning("scheduler.rerank_batch_timeout families=%d timeout=%.1fs", len(batch_inputs), eff_timeout)
            return ModelCallResult({"scores": None, "mode": "HYBRID_RRF_FALLBACK"},
                                   "FALLBACK_TIMEOUT", elapsed, f"timeout>{eff_timeout:.1f}s")
        except Exception as exc:
            elapsed = (perf_counter() - started) * 1000
            logger.warning("scheduler.rerank_batch_error err=%s", type(exc).__name__)
            return ModelCallResult({"scores": None, "mode": "HYBRID_RRF_FALLBACK"},
                                   "FALLBACK_ERROR", elapsed, type(exc).__name__)
        finally:
            if token is not None:
                PRELOADED_PROFILES.reset(token)
