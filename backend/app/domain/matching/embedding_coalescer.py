"""跨户合并嵌入（Embedding Coalescer）。

批量匹配改为逐户端到端流式管线后，不再等待全部 50 户抽完事实才统一生成向量，
从而将首户产出延迟从 ~35 秒降至 ~6 秒。同时为了不把嵌入服务打散成 50 次零散
HTTP 请求，本模块把短时间窗（默认 40ms）内完成事实抽取的多户查询文本自动合并
为一次 `ModelScheduler.embed_queries_batch` 批量调用，再按各户切片原样回填。

设计要点：
- 窗口默认 40ms：既能把并发到齐的多户攒成一次批量嵌入，又不会拖慢单户/首户启动；
- 攒满 `max_families` 或累计文本数达到 `EMBEDDING_QUERY_BATCH_SIZE` 时立即提交；
- 支持多次刷新并发在途（用独立后台任务提交每一批），新到达的户不会阻塞等待上一批返回；
- 任何异常或长度不匹配都只向对应户返回 `([], fallback_status)`，绝不抛异常或挂起。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.infrastructure.models.scheduler import ExecutionBudget, ModelScheduler

logger = logging.getLogger(__name__)


@dataclass
class _PendingEmbed:
    """单个待合并的户级嵌入请求：查询文本列表及等待结果的 future。"""

    texts: list[str]
    future: asyncio.Future = field(default=None)  # type: ignore[assignment]


class EmbeddingCoalescer:
    """将短时间窗内到达的多户查询嵌入请求合并为一次批量调用，兼顾首户极速响应与高吞吐。"""

    def __init__(
        self,
        db: Optional[AsyncSession],
        *,
        profiles: Optional[dict[str, Any]] = None,
        budget: Optional[ExecutionBudget] = None,
        enabled: bool = True,
        disabled_status: str = "DISABLED",
        window_ms: Optional[int] = None,
        max_families: Optional[int] = None,
    ) -> None:
        """初始化嵌入合并器：配置时间窗、最大合并户数与禁用回退状态码。"""
        self._db = db
        self._profiles = profiles
        self._budget = budget
        self._enabled = bool(enabled)
        self._disabled_status = disabled_status
        self._window_ms = max(
            0,
            int(getattr(settings, "EMBED_COALESCE_WINDOW_MS", 40) if window_ms is None else window_ms),
        )
        self._max_families = max(
            1,
            int(getattr(settings, "EMBED_COALESCE_MAX_FAMILIES", 16) if max_families is None else max_families),
        )
        self._max_texts = max(1, int(getattr(settings, "EMBEDDING_QUERY_BATCH_SIZE", 32)))
        self._pending: list[_PendingEmbed] = []
        self._pending_texts_count = 0
        self._timer_task: Optional[asyncio.Task] = None
        self._inflight_tasks: set[asyncio.Task] = set()
        self._closed = False
        self.total_embed_ms: float = 0.0
        self.statuses: list[str] = []

    async def embed(self, texts: list[str]) -> tuple[list[list[float]], str]:
        """提交一户的查询文本列表，返回 (向量列表, 嵌入状态码)；失败时安全返回空列表。"""
        if not self._enabled:
            return [], self._disabled_status
        if not texts:
            return [], "SKIPPED_NOT_NEEDED"
        if self._closed:
            return [], "FALLBACK_OFFLINE"

        loop = asyncio.get_running_loop()
        item = _PendingEmbed(texts=list(texts), future=loop.create_future())
        self._pending.append(item)
        self._pending_texts_count += len(item.texts)

        if len(self._pending) >= self._max_families or self._pending_texts_count >= self._max_texts:
            self._cancel_timer()
            self._dispatch_flush()
        else:
            self._schedule_timer()

        return await item.future

    def _cancel_timer(self) -> None:
        """取消尚未触发的合并窗口定时器。"""
        if self._timer_task is not None and not self._timer_task.done():
            self._timer_task.cancel()
        self._timer_task = None

    def _schedule_timer(self) -> None:
        """启动窗口定时器（若已存在则复用，避免持续重置窗口）。"""
        if self._timer_task is not None and not self._timer_task.done():
            return
        self._timer_task = asyncio.get_running_loop().create_task(self._delayed_flush())

    async def _delayed_flush(self) -> None:
        """等待时间窗结束后触发一次批量刷新。"""
        try:
            await asyncio.sleep(self._window_ms / 1000.0)
        except asyncio.CancelledError:
            return
        self._timer_task = None
        self._dispatch_flush()

    def _dispatch_flush(self) -> None:
        """立即取走当前积压批次并提交为后台嵌入任务，不阻塞后续到达的新户入队。"""
        if not self._pending:
            return
        batch = self._pending
        self._pending = []
        self._pending_texts_count = 0

        task = asyncio.get_running_loop().create_task(self._execute_batch(batch))
        self._inflight_tasks.add(task)
        task.add_done_callback(self._inflight_tasks.discard)

    async def _execute_batch(self, batch: list[_PendingEmbed]) -> None:
        """执行一次合并批量嵌入并把向量按各户切片精确回填。"""
        flat_texts: list[str] = []
        slices: list[tuple[_PendingEmbed, int, int]] = []
        for item in batch:
            s_i = len(flat_texts)
            flat_texts.extend(item.texts)
            slices.append((item, s_i, len(flat_texts)))

        t0 = perf_counter()
        try:
            res = await ModelScheduler.embed_queries_batch(
                self._db,
                texts=flat_texts,
                profiles=self._profiles,
                budget=self._budget,
                enabled=True,
            )
            self.total_embed_ms += (perf_counter() - t0) * 1000
            self.statuses.append(res.status)
            if res.value and len(res.value) == len(flat_texts):
                for item, s_i, e_i in slices:
                    if not item.future.done():
                        item.future.set_result((list(res.value[s_i:e_i]), res.status))
                return
            for item, _, _ in slices:
                if not item.future.done():
                    item.future.set_result(([], res.status))
        except Exception as exc:  # 兜底：任何异常不得冒泡导致批次协程挂死
            self.total_embed_ms += (perf_counter() - t0) * 1000
            logger.warning("embed_coalescer.batch_failed err=%s", type(exc).__name__)
            self.statuses.append("FALLBACK_ERROR")
            for item, _, _ in slices:
                if not item.future.done():
                    item.future.set_result(([], "FALLBACK_ERROR"))

    async def close(self) -> None:
        """关闭合并器：取消定时器、冲刷残留队列并等待在途嵌入任务完成。"""
        self._closed = True
        self._cancel_timer()
        if self._pending:
            self._dispatch_flush()
        if self._inflight_tasks:
            await asyncio.gather(*list(self._inflight_tasks), return_exceptions=True)
