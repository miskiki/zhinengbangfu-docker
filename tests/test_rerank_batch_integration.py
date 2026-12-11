"""批量链路确实使用跨户合并重排（而不是逐户 rerank_candidates）。

这是 `rerank_batches` 从「死代码」变为「生产链路」的回归护栏：
- 批量入口必须创建 RerankCoalescer 并逐户传入；
- 合并器关闭时必须被调用，不能泄漏定时器；
- 单户链路（evaluate_family_recommendations 不带 coalescer）行为保持不变。
"""
import asyncio
import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.domain.matching import recommender_service as rs


def test_batch_creates_and_closes_coalescer():
    src = inspect.getsource(rs.run_batch_recommendations)
    assert "RerankCoalescer(" in src, "batch must instantiate the coalescer"
    assert "rerank_coalescer.close()" in src, "batch must close the coalescer"
    assert "rerank_coalescer=rerank_coalescer" in src, "coalescer must be passed per family"


def test_evaluate_accepts_coalescer_parameter():
    params = inspect.signature(rs.evaluate_family_recommendations).parameters
    assert "rerank_coalescer" in params


def test_evaluate_uses_coalesced_path_when_provided():
    src = inspect.getsource(rs.evaluate_family_recommendations)
    assert "_coalesced_rerank(" in src
    assert "rerank_coalescer is not None and eff_use_rerank" in src


def test_coalesced_rerank_falls_back_when_too_few_candidates():
    async def run():
        items = [{"measure_title": "A", "_priority_tier": 2, "_final_score": 1.0}]
        mode, ms = await rs._coalesced_rerank(
            _ExplodingCoalescer(),
            items_dto=items,
            policy_leads=[],
            raw_query_text="q",
            summary_text="s",
        )
        assert mode == "SKIPPED_NOT_NEEDED"
        assert ms == 0.0

    asyncio.run(run())


def test_coalesced_rerank_applies_scores_to_buckets():
    async def run():
        items = [
            {"measure_title": "A", "category_primary": "健康帮扶", "_priority_tier": 0,
             "_final_score": 0.5, "matched_reasons": [], "short_summary": "x"},
            {"measure_title": "B", "category_primary": "健康帮扶", "_priority_tier": 0,
             "_final_score": 0.4, "matched_reasons": [], "short_summary": "y"},
        ]
        coalescer = _FixedCoalescer([0.1, 0.9], "ONLINE_RERANKER:test")
        mode, _ms = await rs._coalesced_rerank(
            coalescer,
            items_dto=items,
            policy_leads=[],
            raw_query_text="q",
            summary_text="s",
        )
        assert mode == "ONLINE_RERANKER:test"
        assert all(it.get("_rerank_applied") for it in items)
        # 分数更高的 B 应拿到更大的 _final_score
        assert items[1]["_final_score"] > items[0]["_final_score"]

    asyncio.run(run())


class _ExplodingCoalescer:
    async def rerank(self, query, documents):  # pragma: no cover - must not be called
        raise AssertionError("coalescer must not be called when candidates < 2")


class _FixedCoalescer:
    def __init__(self, scores, mode):
        self._scores = scores
        self._mode = mode

    async def rerank(self, query, documents):
        assert len(documents) == len(self._scores)
        return self._scores, self._mode


def test_rerank_coalesce_defaults_are_sane():
    from app.config import settings
    assert settings.RERANK_COALESCE_ENABLED is True
    assert 0 <= settings.RERANK_COALESCE_WINDOW_MS <= 500
    assert 1 <= settings.RERANK_COALESCE_MAX_FAMILIES <= 64
