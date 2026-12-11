"""跨户合并重排（rerank_batches）接回批量链路。

背景：`ModelGateway.rerank_batches` 早已实现「把全批所有 (query, doc) 展平后
合并提交」，但全项目没有任何调用方，批量匹配仍走逐户 `rerank_candidates`，
50 户会产生 50 次 HTTP 往返。

本测试锁定三件事：
1. `ModelScheduler.rerank_docs_batch` 把合并调用纳入 reranker 信号量与预算控制；
2. `RerankCoalescer` 把短时间窗内到达的多户重排请求合并成一次调用，
   并把分数按户正确还原（顺序不能错，长度必须匹配）；
3. 合并失败时逐户回退，不得抛异常、不得让请求永久挂起。
"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.config import settings
from app.domain.matching.rerank_coalescer import RerankCoalescer
from app.infrastructure.models.gateway import ModelGateway
from app.infrastructure.models.scheduler import ExecutionBudget, ModelCallResult, ModelScheduler


def rr_profile(endpoint="http://192.168.10.192:8084/v1"):
    return SimpleNamespace(
        profile_id="MP_TEST_RERANK",
        role="reranker",
        model_name="qwen3-reranker-4b",
        endpoint_url=endpoint,
        capability_json={"active": True},
        status="READY",
    )


# --------------------------------------------------------------------------
# ModelScheduler.rerank_docs_batch
# --------------------------------------------------------------------------

def test_rerank_docs_batch_returns_grouped_scores():
    async def run():
        grouped = [[0.9, 0.1], [0.3, 0.7]]
        with patch.object(ModelGateway, "rerank_batches",
                          AsyncMock(return_value=(grouped, "ONLINE_RERANKER:qwen3-reranker-4b"))):
            res = await ModelScheduler.rerank_docs_batch(
                None,
                batch_inputs=[("q1", ["a", "b"]), ("q2", ["c", "d"])],
                profiles={"reranker": rr_profile()},
            )
        assert res.status == "CALLED"
        assert res.value["scores"] == grouped
        assert res.value["mode"] == "ONLINE_RERANKER:qwen3-reranker-4b"

    asyncio.run(run())


def test_rerank_docs_batch_skips_when_disabled():
    async def run():
        with patch.object(ModelGateway, "rerank_batches", AsyncMock()) as called:
            res = await ModelScheduler.rerank_docs_batch(
                None, batch_inputs=[("q", ["a", "b"])], profiles={"reranker": rr_profile()}, enabled=False
            )
        assert res.status == "DISABLED"
        called.assert_not_awaited()

    asyncio.run(run())


def test_rerank_docs_batch_empty_inputs():
    async def run():
        res = await ModelScheduler.rerank_docs_batch(
            None, batch_inputs=[], profiles={"reranker": rr_profile()}
        )
        assert res.status == "SKIPPED_NOT_NEEDED"

    asyncio.run(run())


def test_rerank_docs_batch_survives_exception():
    async def run():
        with patch.object(ModelGateway, "rerank_batches", AsyncMock(side_effect=RuntimeError("boom"))):
            res = await ModelScheduler.rerank_docs_batch(
                None, batch_inputs=[("q", ["a", "b"])], profiles={"reranker": rr_profile()}
            )
        assert res.status == "FALLBACK_ERROR"
        assert res.value["scores"] is None

    asyncio.run(run())


def test_rerank_docs_batch_respects_budget():
    async def run():
        budget = ExecutionBudget(0.5)  # already almost exhausted
        await asyncio.sleep(0.6)
        with patch.object(ModelGateway, "rerank_batches", AsyncMock()) as called:
            res = await ModelScheduler.rerank_docs_batch(
                None, batch_inputs=[("q", ["a", "b"])], profiles={"reranker": rr_profile()}, budget=budget
            )
        assert res.status == "BUDGET_SKIPPED"
        called.assert_not_awaited()

    asyncio.run(run())


# --------------------------------------------------------------------------
# RerankCoalescer：合并 + 分数还原
# --------------------------------------------------------------------------

def test_coalescer_merges_concurrent_families_into_one_call():
    async def run():
        calls = []

        async def fake_batch(db, *, batch_inputs, **kw):
            calls.append(list(batch_inputs))
            return ModelCallResult(
                {"scores": [[float(i) for _ in docs] for i, (_q, docs) in enumerate(batch_inputs)],
                 "mode": "ONLINE"},
                "CALLED",
            )

        coalescer = RerankCoalescer(None, profiles={"reranker": rr_profile()}, window_ms=80)
        with patch.object(ModelScheduler, "rerank_docs_batch", fake_batch):
            results = await asyncio.gather(*[
                coalescer.rerank(f"query{i}", [f"doc{i}a", f"doc{i}b"]) for i in range(4)
            ])
        await coalescer.close()

        assert len(calls) == 1, f"expected 1 merged call, got {len(calls)}"
        assert len(calls[0]) == 4
        for i, (scores, mode) in enumerate(results):
            assert scores == [float(i), float(i)]
            assert mode == "ONLINE"

    asyncio.run(run())


def test_coalescer_preserves_per_family_order():
    async def run():
        async def fake_batch(db, *, batch_inputs, **kw):
            return ModelCallResult(
                {"scores": [[float(i)] * len(docs) for i, (_q, docs) in enumerate(batch_inputs)],
                 "mode": "ONLINE"},
                "CALLED",
            )

        coalescer = RerankCoalescer(None, profiles={"reranker": rr_profile()}, window_ms=60)
        with patch.object(ModelScheduler, "rerank_docs_batch", fake_batch):
            results = await asyncio.gather(*[coalescer.rerank(f"q{i}", [f"d{i}a", f"d{i}b"]) for i in range(5)])
        await coalescer.close()
        assert [r[0][0] for r in results] == [0.0, 1.0, 2.0, 3.0, 4.0]

    asyncio.run(run())


def test_coalescer_flushes_immediately_when_max_batch_reached():
    async def run():
        calls = []

        async def fake_batch(db, *, batch_inputs, **kw):
            calls.append(len(batch_inputs))
            return ModelCallResult(
                {"scores": [[1.0] * len(docs) for _q, docs in batch_inputs], "mode": "ONLINE"},
                "CALLED",
            )

        coalescer = RerankCoalescer(None, profiles={"reranker": rr_profile()}, window_ms=5000, max_batch=3)
        with patch.object(ModelScheduler, "rerank_docs_batch", fake_batch):
            t0 = asyncio.get_running_loop().time()
            await asyncio.gather(*[coalescer.rerank(f"q{i}", [f"d{i}a", f"d{i}b"]) for i in range(3)])
            elapsed = asyncio.get_running_loop().time() - t0
        await coalescer.close()
        assert calls == [3]
        assert elapsed < 1.0, "max_batch must not wait for the full window"

    asyncio.run(run())


def test_coalescer_falls_back_when_batch_returns_none():
    async def run():
        async def fake_batch(db, *, batch_inputs, **kw):
            return ModelCallResult(
                {"scores": [None for _ in batch_inputs], "mode": "HYBRID_RRF_FALLBACK"},
                "FALLBACK_OFFLINE",
            )

        coalescer = RerankCoalescer(None, profiles={"reranker": rr_profile()}, window_ms=60)
        with patch.object(ModelScheduler, "rerank_docs_batch", fake_batch):
            results = await asyncio.gather(*[coalescer.rerank(f"q{i}", [f"d{i}a", f"d{i}b"]) for i in range(2)])
        await coalescer.close()
        assert all(scores is None for scores, _ in results)
        assert all(mode == "HYBRID_RRF_FALLBACK" for _, mode in results)

    asyncio.run(run())


def test_coalescer_does_not_hang_when_batch_raises():
    async def run():
        async def boom(db, **kw):
            raise RuntimeError("boom")

        coalescer = RerankCoalescer(None, profiles={"reranker": rr_profile()}, window_ms=60)
        with patch.object(ModelScheduler, "rerank_docs_batch", boom):
            results = await asyncio.wait_for(
                asyncio.gather(*[coalescer.rerank(f"q{i}", [f"d{i}a", f"d{i}b"]) for i in range(3)]),
                timeout=5.0,
            )
        await coalescer.close()
        assert len(results) == 3
        assert all(scores is None for scores, _ in results)

    asyncio.run(run())


def test_coalescer_rejects_length_mismatch():
    async def run():
        async def fake_batch(db, *, batch_inputs, **kw):
            # wrong length on purpose
            return ModelCallResult({"scores": [[0.5] for _ in batch_inputs], "mode": "ONLINE"}, "CALLED")

        coalescer = RerankCoalescer(None, profiles={"reranker": rr_profile()}, window_ms=60)
        with patch.object(ModelScheduler, "rerank_docs_batch", fake_batch):
            results = await asyncio.gather(*[coalescer.rerank(f"q{i}", [f"d{i}a", f"d{i}b"]) for i in range(2)])
        await coalescer.close()
        assert all(scores is None for scores, _ in results)

    asyncio.run(run())


def test_coalescer_max_batch_flush_is_async_not_blocking():
    """攒满时不能在调用者协程里同步等待整批，否则首户要替全批背耗时。"""
    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_batch(db, *, batch_inputs, **kw):
            started.set()
            await release.wait()  # 卡住，模拟慢速模型
            return ModelCallResult(
                {"scores": [[1.0] * len(docs) for _q, docs in batch_inputs], "mode": "ONLINE"},
                "CALLED",
            )

        coalescer = RerankCoalescer(None, profiles={"reranker": rr_profile()}, window_ms=5000, max_batch=3)
        with patch.object(ModelScheduler, "rerank_docs_batch", slow_batch):
            tasks = [asyncio.create_task(coalescer.rerank(f"q{i}", [f"d{i}a", f"d{i}b"])) for i in range(3)]
            await asyncio.wait_for(started.wait(), timeout=3.0)
            # 批次已开始，但 release 未放行 -> 3 个 future 都不应完成
            await asyncio.sleep(0.05)
            assert not any(t.done() for t in tasks), "futures must not resolve before model returns"
            release.set()
            results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=5.0)
        await coalescer.close()
        assert len(results) == 3
        assert all(scores is not None for scores, _ in results)

    asyncio.run(run())


def test_coalescer_does_not_double_flush_same_batch():
    async def run():
        calls = []

        async def fake_batch(db, *, batch_inputs, **kw):
            calls.append(len(batch_inputs))
            await asyncio.sleep(0.01)
            return ModelCallResult(
                {"scores": [[1.0] * len(docs) for _q, docs in batch_inputs], "mode": "ONLINE"},
                "CALLED",
            )

        coalescer = RerankCoalescer(None, profiles={"reranker": rr_profile()}, window_ms=60, max_batch=4)
        with patch.object(ModelScheduler, "rerank_docs_batch", fake_batch):
            await asyncio.gather(*[coalescer.rerank(f"q{i}", [f"d{i}a", f"d{i}b"]) for i in range(4)])
        await coalescer.close()
        assert sum(calls) == 4, f"each family must be reranked exactly once, got {calls}"

    asyncio.run(run())


def test_coalescer_disabled_returns_none_without_calling():
    async def run():
        coalescer = RerankCoalescer(None, profiles={"reranker": rr_profile()}, enabled=False)
        with patch.object(ModelScheduler, "rerank_docs_batch", AsyncMock()) as called:
            scores, mode = await coalescer.rerank("q", ["a", "b"])
        await coalescer.close()
        assert scores is None and mode == "DISABLED"
        called.assert_not_awaited()

    asyncio.run(run())


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------

def test_coalesce_settings_exist():
    assert isinstance(settings.RERANK_COALESCE_ENABLED, bool)
    assert settings.RERANK_COALESCE_WINDOW_MS >= 0
    assert settings.RERANK_COALESCE_MAX_FAMILIES >= 1
