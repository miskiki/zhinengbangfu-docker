"""跨户合并重排（Rerank Coalescer）。

批量匹配时每户都要在资格核验后做一次重排。若逐户调用，50 户就是 50 次 HTTP
往返，而重排模型本身支持一次接收多条 prompt。

本模块把「短时间窗内到达的多户重排请求」攒成一个批次，交给
`ModelScheduler.rerank_docs_batch` 一次提交，再把分数按户原样切分回去。

设计要点：
- 窗口默认 80ms：足够把并发流水线里同时到达的户攒到一起，又不会让首户明显变慢；
- 攒满 `max_batch` 立即提交，不等窗口结束；
- 任何异常/长度不匹配都逐户返回 `(None, HYBRID_RRF_FALLBACK)`，由上层按原有
  逐户逻辑回退，绝不抛异常、绝不挂起；
- 每户的分数顺序严格按入队顺序还原。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.infrastructure.models.scheduler import ModelScheduler

logger = logging.getLogger(__name__)

_FALLBACK_MODE = "HYBRID_RRF_FALLBACK"


@dataclass
class _Pending:
    """单个待合并的重排请求：查询词、文档列表以及等待结果的 future。"""
    query: str
    documents: list[str]
    future: asyncio.Future = field(default=None)  # type: ignore[assignment]


class RerankCoalescer:
    """把同一批次内多户的重排请求合并为一次模型调用。"""

    def __init__(
        self,
        db: Optional[AsyncSession],
        *,
        profiles: Optional[dict[str, Any]] = None,
        enabled: Optional[bool] = None,
        window_ms: Optional[int] = None,
        max_batch: Optional[int] = None,
    ) -> None:
        """初始化合并器：读取开关、时间窗与最大批量的默认配置，并登记数据库会话与模型画像。"""
        self._db = db
        self._profiles = profiles
        self._enabled = (
            bool(getattr(settings, "RERANK_COALESCE_ENABLED", True))
            if enabled is None
            else bool(enabled)
        )
        self._window_ms = max(
            0,
            int(getattr(settings, "RERANK_COALESCE_WINDOW_MS", 80) if window_ms is None else window_ms),
        )
        self._max_batch = max(
            1,
            int(getattr(settings, "RERANK_COALESCE_MAX_FAMILIES", 12) if max_batch is None else max_batch),
        )
        self._pending: list[_Pending] = []
        self._timer_task: Optional[asyncio.Task] = None
        self._flush_task: Optional[asyncio.Task] = None
        self._closed = False

    async def rerank(self, query: str, documents: list[str]) -> tuple[Optional[list[float]], str]:
        """提交一次重排请求，返回 (scores, mode)；scores 为 None 表示需要上层回退。"""
        if not self._enabled:
            return None, "DISABLED"
        # 文档少于 2 条时重排没有意义，直接让上层沿用原有顺序，省掉一次模型调用
        if len(documents) < 2:
            return None, "SKIPPED_NOT_NEEDED"
        # 合并器已关闭后不再接收新请求，返回回退标记而不是抛异常
        if self._closed:
            return None, _FALLBACK_MODE

        loop = asyncio.get_running_loop()
        item = _Pending(query=query, documents=documents, future=loop.create_future())
        self._pending.append(item)

        if len(self._pending) >= self._max_batch:
            # 攒满立即提交：取消定时器，后台刷新，调用者只等自己的 future。
            self._cancel_timer()
            self._start_flush()
        else:
            self._schedule_timer()

        return await item.future

    def _cancel_timer(self) -> None:
        """取消尚未触发的窗口定时器，避免批次已提前提交后重复刷新。"""
        if self._timer_task is not None and not self._timer_task.done():
            self._timer_task.cancel()
        self._timer_task = None

    def _schedule_timer(self) -> None:
        """确保窗口定时器已启动；已有未完成的定时器时直接复用，避免每来一户都重置窗口。"""
        if self._timer_task is not None and not self._timer_task.done():
            return
        self._timer_task = asyncio.get_running_loop().create_task(self._delayed_flush())

    def _start_flush(self) -> None:
        """启动一次后台刷新（同一时刻只允许一个在途刷新）。"""
        if self._flush_task is not None and not self._flush_task.done():
            return
        self._flush_task = asyncio.get_running_loop().create_task(self._flush())

    async def _delayed_flush(self) -> None:
        """等待合并窗口结束后触发一次刷新；被取消说明批次已提前提交，直接退出即可。"""
        try:
            await asyncio.sleep(self._window_ms / 1000.0)
        except asyncio.CancelledError:
            return
        self._timer_task = None
        await self._flush()

    async def _flush(self) -> None:
        """取走当前积压请求并批量调用重排模型，再按入队顺序把分数逐一回填给各自的 future。"""
        if not self._pending:
            return
        batch = self._pending
        self._pending = []

        batch_inputs = [(item.query, item.documents) for item in batch]
        try:
            res = await ModelScheduler.rerank_docs_batch(
                self._db,
                batch_inputs=batch_inputs,
                profiles=self._profiles,
                enabled=self._enabled,
            )
        except Exception as exc:  # 兜底：绝不把异常抛给单户
            logger.warning("rerank_coalescer.batch_failed error_type=%s", type(exc).__name__)
            self._resolve_all(batch, None, _FALLBACK_MODE)
            return

        payload = res.value if isinstance(res.value, dict) else {}
        scores = payload.get("scores")
        mode = str(payload.get("mode") or res.status or _FALLBACK_MODE)

        if res.status != "CALLED" or not scores or len(scores) != len(batch):
            # 调用失败或分数组数与批次不符时整批回退，避免把分数错配到别户
            self._resolve_all(batch, None, mode if res.status == "CALLED" else _FALLBACK_MODE)
            return

        for item, group in zip(batch, scores):
            if not group or len(group) != len(item.documents):
                # 单户分数条数与文档数不一致时只回退该户，不影响同批其他家庭
                self._settle(item, None, _FALLBACK_MODE)
                continue
            self._settle(item, [float(x) for x in group], mode)

        logger.info("rerank_coalescer.flushed families=%d mode=%s", len(batch), mode)

    def _resolve_all(self, batch: list[_Pending], scores: Optional[list[float]], mode: str) -> None:
        """把同一批次的所有等待者统一置为同一结果（通常用于失败回退）。"""
        for item in batch:
            self._settle(item, scores, mode)

    @staticmethod
    def _settle(item: _Pending, scores: Optional[list[float]], mode: str) -> None:
        """为单个等待者写入最终结果；future 已完成时跳过，防止重复设置异常。"""
        if item.future.done():
            return
        item.future.set_result((scores, mode))

    async def close(self) -> None:
        """冲刷剩余请求并取消定时器。"""
        self._closed = True
        self._cancel_timer()
        if self._flush_task is not None and not self._flush_task.done():
            try:
                await self._flush_task
            except (asyncio.CancelledError, Exception):
                pass
        self._flush_task = None
        await self._flush()

    async def __aenter__(self) -> "RerankCoalescer":
        """异步上下文进入：返回合并器自身，便于 `async with` 管理生命周期。"""
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        """异步上下文退出：关闭合并器并冲刷剩余请求。"""
        await self.close()
