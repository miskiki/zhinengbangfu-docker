"""并发自适应回归测试。

覆盖两类部署形态：
1. 模型服务端开启多槽位（llama.cpp `--parallel N` / `total_slots=N`）：
   后台并发不得超过配置上限，且应尽量用满槽位。
2. 模型服务端只有单槽位：后台必须自动收敛为串行，
   请求在信号量处排队（不进入模型超时计时），所有调用仍应成功返回，
   不得退化为 FALLBACK_TIMEOUT。
"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.config import settings
from app.infrastructure.models import capacity
from app.infrastructure.models.gateway import ModelGateway
from app.infrastructure.models.scheduler import ModelScheduler


def chat_profile(endpoint="http://192.168.10.192:8081/v1"):
    return SimpleNamespace(
        profile_id="MP_TEST_CHAT",
        role="chat",
        model_name="qwen3.6-35b-a3b",
        endpoint_url=endpoint,
        capability_json={"active": True},
        status="READY",
    )


# --------------------------------------------------------------------------
# capacity：槽位探测本身
# --------------------------------------------------------------------------

def test_parse_total_slots_accepts_only_positive_integers():
    assert capacity.parse_total_slots({"total_slots": 6}) == 6
    assert capacity.parse_total_slots({"total_slots": 1}) == 1
    assert capacity.parse_total_slots({"total_slots": 0}) is None
    assert capacity.parse_total_slots({"total_slots": "6"}) is None
    assert capacity.parse_total_slots({"total_slots": True}) is None
    assert capacity.parse_total_slots({}) is None
    assert capacity.parse_total_slots(None) is None


@pytest.mark.parametrize("endpoint,expected", [
    ("http://192.168.10.192:8081/v1", "http://192.168.10.192:8081/props"),
    ("http://192.168.10.192:8081/v1/chat/completions", "http://192.168.10.192:8081/props"),
    ("http://192.168.10.192:8083/v1/embeddings", "http://192.168.10.192:8083/props"),
    ("http://192.168.10.192:8084/v1/rerank", "http://192.168.10.192:8084/props"),
])
def test_props_url_strips_openai_suffix(endpoint, expected):
    assert capacity.props_url(endpoint) == expected


def test_probe_reads_total_slots_from_llamacpp_props(monkeypatch):
    async def run():
        capacity.clear_cache()
        real_client = httpx.AsyncClient

        def make_client(**kwargs):
            return real_client(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(200, json={"total_slots": 6, "n_ctx": 32768})
                ),
                **kwargs,
            )

        monkeypatch.setattr(capacity.httpx, "AsyncClient", make_client)
        assert await capacity.detect_server_slots("http://192.168.10.192:8081/v1") == 6
    asyncio.run(run())


def test_cloud_endpoint_never_probed(monkeypatch):
    """公网模型服务没有 llama.cpp /props，不应为此付出任何网络代价。"""
    async def run():
        capacity.clear_cache()
        touched = []

        class Boom:
            def __init__(self, *args, **kwargs):
                touched.append(1)
                raise AssertionError("cloud host must not be probed")

        monkeypatch.setattr(capacity.httpx, "AsyncClient", Boom)
        assert await capacity.detect_server_slots("https://maas-api.cn-huabei-1.xf-yun.com/v2") is None
        assert touched == []
    asyncio.run(run())


def test_probe_failure_is_cached_as_unknown(monkeypatch):
    """探测失败（服务未开 /props）应返回 None 并回退到配置值，不得抛异常。"""
    async def run():
        capacity.clear_cache()
        real_client = httpx.AsyncClient

        def make_client(**kwargs):
            return real_client(
                transport=httpx.MockTransport(lambda req: httpx.Response(404, json={})), **kwargs
            )

        monkeypatch.setattr(capacity.httpx, "AsyncClient", make_client)
        assert await capacity.detect_server_slots("http://192.168.10.192:8081/v1") is None
    asyncio.run(run())


# --------------------------------------------------------------------------
# ModelScheduler：并发上限必须服从服务端槽位
# --------------------------------------------------------------------------

def _run_peak_scenario(monkeypatch, slots, configured, calls=6):
    """并发发起 calls 次 call_chat，返回 (峰值并发, 全部状态)。"""
    async def run():
        in_flight = 0
        peak = 0

        async def fake_chat_messages(*args, **kwargs):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.02)
            in_flight -= 1
            return "OK"

        monkeypatch.setattr(settings, "CHAT_CONCURRENCY", configured)
        monkeypatch.setattr(settings, "MODEL_SLOT_AUTODETECT", True)
        with patch.object(ModelGateway, "chat_messages", fake_chat_messages), \
             patch.object(capacity, "detect_server_slots", AsyncMock(return_value=slots)):
            results = await asyncio.gather(*[
                ModelScheduler.call_chat(
                    None,
                    messages=[{"role": "user", "content": "x"}],
                    profiles={"chat": chat_profile()},
                )
                for _ in range(calls)
            ])
        return peak, [r.status for r in results]

    return asyncio.run(run())


def test_single_slot_server_forces_serial_calls(monkeypatch):
    """服务端只有 1 个槽位时，6 路并发必须收敛为 1 路串行，且全部成功。"""
    peak, statuses = _run_peak_scenario(monkeypatch, slots=1, configured=6)
    assert peak == 1
    assert statuses == ["CALLED"] * 6


def test_two_slot_server_caps_at_two(monkeypatch):
    peak, statuses = _run_peak_scenario(monkeypatch, slots=2, configured=6)
    assert peak == 2
    assert statuses == ["CALLED"] * 6


def test_six_slot_server_uses_full_configured_six(monkeypatch):
    peak, statuses = _run_peak_scenario(monkeypatch, slots=6, configured=6)
    assert peak == 6
    assert statuses == ["CALLED"] * 6


def test_unknown_slots_falls_back_to_configured_limit(monkeypatch):
    peak, statuses = _run_peak_scenario(monkeypatch, slots=None, configured=6)
    assert peak == 6
    assert statuses == ["CALLED"] * 6


def test_autodetect_disabled_keeps_configured_limit(monkeypatch):
    async def run():
        in_flight = 0
        peak = 0

        async def fake_chat_messages(*args, **kwargs):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.02)
            in_flight -= 1
            return "OK"

        monkeypatch.setattr(settings, "CHAT_CONCURRENCY", 4)
        monkeypatch.setattr(settings, "MODEL_SLOT_AUTODETECT", False)
        with patch.object(ModelGateway, "chat_messages", fake_chat_messages), \
             patch.object(capacity, "detect_server_slots", AsyncMock(return_value=1)) as probe:
            await asyncio.gather(*[
                ModelScheduler.call_chat(
                    None,
                    messages=[{"role": "user", "content": "x"}],
                    profiles={"chat": chat_profile()},
                )
                for _ in range(4)
            ])
        assert peak == 4
        probe.assert_not_awaited()

    asyncio.run(run())


# --------------------------------------------------------------------------
# 配置项与批量流水线
# --------------------------------------------------------------------------

def test_config_defaults_expose_six_way_chat_concurrency():
    src = (ROOT / "backend/app/config.py").read_text(encoding="utf-8")
    assert 'CHAT_CONCURRENCY: int = int(os.getenv("CHAT_CONCURRENCY", "6"))' in src
    assert "PIPELINE_CONCURRENCY" in src
    assert "MODEL_SLOT_AUTODETECT" in src


def test_pipeline_concurrency_setting_is_positive():
    assert settings.PIPELINE_CONCURRENCY >= 1


def test_batch_pipeline_uses_configurable_semaphore():
    src = (ROOT / "backend/app/domain/matching/recommender_service.py").read_text(encoding="utf-8")
    assert "asyncio.Semaphore(8)" not in src
    assert "settings.PIPELINE_CONCURRENCY" in src


def test_deploy_env_example_documents_concurrency():
    example = (ROOT / "deploy/.env.example").read_text(encoding="utf-8")
    assert "CHAT_CONCURRENCY=6" in example
    assert "PIPELINE_CONCURRENCY" in example
