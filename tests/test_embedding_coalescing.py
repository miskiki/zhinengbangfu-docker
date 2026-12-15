"""跨户合并嵌入器（EmbeddingCoalescer）单元测试。"""

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def test_embedding_coalescer_merges_concurrent_families_and_preserves_slices():
    """短时间窗内到达的多户查询必须合并为一次批量调用，并按原户顺序精确切片回填。"""
    from app.domain.matching.embedding_coalescer import EmbeddingCoalescer
    from app.infrastructure.models.scheduler import ModelCallResult

    batch_sizes: list[int] = []

    async def fake_embed_batch(db, *, texts, profiles=None, budget=None, enabled=True):
        batch_sizes.append(len(texts))
        vecs = [[float(idx + 1), float(len(t))] for idx, t in enumerate(texts)]
        return ModelCallResult(vecs, "CALLED", 12.0)

    async def run():
        coalescer = EmbeddingCoalescer(None, enabled=True, window_ms=30, max_families=8)
        with patch("app.domain.matching.embedding_coalescer.ModelScheduler.embed_queries_batch", side_effect=fake_embed_batch):
            r1, r2, r3 = await asyncio.gather(
                coalescer.embed(["查询A1", "查询A2"]),
                coalescer.embed(["查询B1"]),
                coalescer.embed(["查询C1", "查询C2", "查询C3"]),
            )
            await coalescer.close()
        assert batch_sizes == [6]
        assert len(r1[0]) == 2 and r1[1] == "CALLED"
        assert len(r2[0]) == 1 and r2[1] == "CALLED"
        assert len(r3[0]) == 3 and r3[1] == "CALLED"
        # 校验切片与原始位置严格对应
        assert r1[0][0][0] == 1.0 and r1[0][1][0] == 2.0
        assert r2[0][0][0] == 3.0
        assert r3[0][0][0] == 4.0 and r3[0][2][0] == 6.0

    asyncio.run(run())


def test_embedding_coalescer_disabled_and_failure_fallback():
    """禁用或底层异常时必须安全降级返回空向量，绝不抛异常或挂起。"""
    from app.domain.matching.embedding_coalescer import EmbeddingCoalescer

    async def boom(*args, **kwargs):
        raise RuntimeError("embed down")

    async def run():
        c_off = EmbeddingCoalescer(None, enabled=False, disabled_status="DISABLED")
        vecs, st = await c_off.embed(["测试查询"])
        assert vecs == [] and st == "DISABLED"

        c_err = EmbeddingCoalescer(None, enabled=True, window_ms=10, max_families=4)
        with patch("app.domain.matching.embedding_coalescer.ModelScheduler.embed_queries_batch", side_effect=boom):
            vecs_e, st_e = await c_err.embed(["测试查询"])
            await c_err.close()
        assert vecs_e == [] and st_e == "FALLBACK_ERROR"

    asyncio.run(run())


def test_chat_priority_semaphore_finishes_inflight_stages_first():
    """阶段优先级信号量必须按 attribution(0) > fit_judge(1) > extract(2) 顺序唤醒，消除批量车队效应。"""
    from app.infrastructure.models.scheduler import _PrioritySemaphore

    async def run():
        sem = _PrioritySemaphore(1)
        order: list[str] = []

        async def worker(label: str, prio: int) -> None:
            async with sem.slot(prio):
                order.append(label)
                await asyncio.sleep(0.01)

        # 先占满唯一槽位，然后依次排队 extract(2)、fit_judge(1)、attribution(0)
        await sem.acquire(2)
        t_ext = asyncio.create_task(worker("extract", 2))
        t_fit = asyncio.create_task(worker("fit_judge", 1))
        t_att = asyncio.create_task(worker("attribution", 0))
        await asyncio.sleep(0.01)
        sem.release()
        await asyncio.gather(t_ext, t_fit, t_att)
        assert order == ["attribution", "fit_judge", "extract"]

    asyncio.run(run())
