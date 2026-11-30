"""Independent scheduling, concurrency limits, timeouts, and budget guards for Chat, Embedding, and Reranker models."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any, Optional
from weakref import WeakKeyDictionary

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.infrastructure.models.gateway import ModelGateway, PRELOADED_PROFILES

logger = logging.getLogger(__name__)


class _LoopSemaphorePool:
    """Maintain per-event-loop semaphores so asyncio.run() in tests never hits cross-loop errors."""

    def __init__(self) -> None:
        self._by_loop: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, int], asyncio.Semaphore]] = WeakKeyDictionary()

    def get(self, role: str, limit: int) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        cap = max(1, int(limit))
        role_map = self._by_loop.setdefault(loop, {})
        key = (role, cap)
        sem = role_map.get(key)
        if sem is None:
            sem = asyncio.Semaphore(cap)
            role_map[key] = sem
        return sem


_SEMAPHORES = _LoopSemaphorePool()


@dataclass
class ExecutionBudget:
    """Tracks elapsed wall time and remaining budget for a single recommendation request or batch."""

    total_budget_sec: float = field(default_factory=lambda: float(settings.BATCH_REQUEST_BUDGET_SEC))
    started_at: float = field(default_factory=perf_counter)

    def remaining_sec(self) -> float:
        return self.total_budget_sec - (perf_counter() - self.started_at)

    def has_budget(self, reserve_sec: float = 0.0) -> bool:
        return self.remaining_sec() > reserve_sec


@dataclass
class ModelCallResult:
    """Structured outcome for a single scheduled model call."""

    value: Any
    status: str  # CALLED | DISABLED | SKIPPED_NOT_NEEDED | SKIPPED_NO_ENDPOINT | BUDGET_SKIPPED | FALLBACK_TIMEOUT | FALLBACK_OFFLINE | FALLBACK_ERROR
    latency_ms: float = 0.0
    detail: str = ""


class ModelScheduler:
    """Decoupled scheduler for Chat, Embedding, and Reranker with per-role concurrency and timeouts."""

    @staticmethod
    def _has_active_endpoint(profiles: dict[str, Any], role: str) -> bool:
        profile = profiles.get(role)
        if not profile:
            return False
        if not (profile.capability_json or {}).get("active", True):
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
        if not enabled:
            return ModelCallResult(None, "DISABLED")
        if profiles is None and db is not None:
            profiles = await ModelGateway.get_profiles(db)
        if profiles is not None and not cls._has_active_endpoint(profiles, "chat"):
            return ModelCallResult(None, "SKIPPED_NO_ENDPOINT")

        eff_timeout = timeout_sec or (
            settings.CHAT_EXTRACT_TIMEOUT_SEC if purpose == "extract" else settings.CHAT_ATTRIBUTION_TIMEOUT_SEC
        )
        if budget is not None:
            rem = budget.remaining_sec()
            if rem <= 1.2:
                return ModelCallResult(None, "BUDGET_SKIPPED", detail=f"remaining={rem:.2f}s")
            eff_timeout = min(eff_timeout, max(1.0, rem - 0.5))

        sem = _SEMAPHORES.get("chat", settings.CHAT_CONCURRENCY)
        started = perf_counter()
        token = PRELOADED_PROFILES.set(profiles) if profiles is not None else None
        try:
            async with sem:
                call_timeout = eff_timeout
                if budget is not None:
                    rem_after = budget.remaining_sec()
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
                    timeout=call_timeout + 0.5,
                )
            elapsed = (perf_counter() - started) * 1000
            if text and str(text).strip():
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
            if token is not None:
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
        if not enabled:
            return ModelCallResult(None, "DISABLED")
        if not texts:
            return ModelCallResult([], "SKIPPED_NOT_NEEDED")
        if profiles is None and db is not None:
            profiles = await ModelGateway.get_profiles(db)
        emb_profile = (profiles or {}).get("embedding")
        if profiles is not None and not cls._has_active_endpoint(profiles, "embedding"):
            return ModelCallResult(None, "SKIPPED_NO_ENDPOINT")

        eff_timeout = timeout_sec or settings.EMBEDDING_TIMEOUT_SEC
        if budget is not None:
            rem = budget.remaining_sec()
            if rem <= 0.8:
                return ModelCallResult(None, "BUDGET_SKIPPED", detail=f"remaining={rem:.2f}s")
            eff_timeout = min(eff_timeout, max(0.8, rem - 0.3))

        sem = _SEMAPHORES.get("embedding", settings.EMBEDDING_CONCURRENCY)
        batch_size = max(1, int(settings.EMBEDDING_QUERY_BATCH_SIZE))
        started = perf_counter()
        all_vecs: list[list[float]] = []
        try:
            async with sem:
                for offset in range(0, len(texts), batch_size):
                    chunk = [t[:400] for t in texts[offset:offset + batch_size]]
                    vecs = await asyncio.wait_for(
                        ModelGateway.embed_candidates(db, chunk, emb_profile),
                        timeout=eff_timeout + 0.5,
                    )
                    if not vecs or len(vecs) != len(chunk):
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
        if not enabled:
            return ModelCallResult(None, "DISABLED")
        if len(documents) < 2:
            return ModelCallResult(None, "SKIPPED_NOT_NEEDED")
        if profiles is None and db is not None:
            profiles = await ModelGateway.get_profiles(db)
        rr_profile = (profiles or {}).get("reranker")
        # Allow mocked ModelGateway.rerank_candidates even when profile endpoint is empty in unit tests
        has_endpoint = cls._has_active_endpoint(profiles or {}, "reranker")
        eff_timeout = timeout_sec or float(
            ((rr_profile.capability_json if rr_profile else {}) or {}).get("timeout_sec", settings.RERANKER_TIMEOUT_SEC)
        )
        if rr_profile and "qwen" in f"{getattr(rr_profile, 'model_name', '')} {((getattr(rr_profile, 'capability_json', None) or {}).get('nickname', ''))}".lower():
            eff_timeout = max(eff_timeout, float(settings.RERANKER_TIMEOUT_SEC))
        if budget is not None:
            rem = budget.remaining_sec()
            if rem <= 0.8:
                return ModelCallResult(None, "BUDGET_SKIPPED", detail=f"remaining={rem:.2f}s")
            eff_timeout = min(eff_timeout, max(0.8, rem - 0.3))

        sem = _SEMAPHORES.get("reranker", settings.RERANKER_CONCURRENCY)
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
                scores, mode = await asyncio.wait_for(
                    ModelGateway.rerank_candidates(db, query, documents),
                    timeout=call_timeout + 0.5,
                )
            elapsed = (perf_counter() - started) * 1000
            if scores is not None and len(scores) == len(documents):
                return ModelCallResult({"scores": scores, "mode": mode}, "CALLED", elapsed)
            status = "SKIPPED_NO_ENDPOINT" if (profiles is not None and not has_endpoint) else "FALLBACK_OFFLINE"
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
