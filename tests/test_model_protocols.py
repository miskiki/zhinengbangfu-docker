import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.infrastructure.models.gateway import ModelGateway
from app.infrastructure.models.protocols import (
    ProbeOutputLimitError, chat_probe_request, chat_request, connection_error, operation_url,
    probe_response_text, request_headers,
)
from app.config import settings


def profile(endpoint, **cap):
    return SimpleNamespace(endpoint_url=endpoint, model_name="spark-x2.6", role="chat",
        profile_id="MP_TEST_CLOUD", capability_json={"_api_key": "test-secret", **cap}, status="STANDBY_FALLBACK")


@pytest.mark.parametrize("base,expected", [
    ("https://example.test", "https://example.test/v1/chat/completions"),
    ("https://example.test/v1/", "https://example.test/v1/chat/completions"),
    ("https://example.test/v2", "https://example.test/v2/chat/completions"),
    ("https://example.test/v2/chat/completions", "https://example.test/v2/chat/completions"),
])
def test_version_and_complete_url(base, expected):
    assert operation_url(base, "chat/completions") == expected


def test_anthropic_body_and_key():
    p = profile("https://example.test/anthropic")
    url, data = chat_request(p, p.model_name, [
        {"role": "system", "content": "政策说明"},
        {"role": "user", "content": "你好"},
    ], 100, 0.1)
    assert url == "https://example.test/anthropic/v1/messages"
    assert data["system"] == "政策说明" and data["messages"] == [{"role": "user", "content": "你好"}]
    assert request_headers(p, "chat", settings)["x-api-key"] == "test-secret"
    assert "chat_template_kwargs" not in data


@pytest.mark.parametrize("mapped_host", ["", "host.docker.internal"])
def test_loopback_route_for_probe_and_chat(monkeypatch, mapped_host):
    monkeypatch.setattr(settings, "MODEL_LOOPBACK_HOST", mapped_host)
    endpoint = "http://127.0.0.1:8686/v1"
    p = profile(endpoint)
    p.model_name = "auto"
    model_id = "Qwen3.5-4B-Q5_K_M.gguf"
    calls = []
    chat_payloads = []

    def handle(request):
        host = mapped_host or "127.0.0.1"
        assert request.url.host == host
        assert request.headers["Host"] == f"{host}:8686"
        calls.append(request.url.path)
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": model_id}]})
        payload = json.loads(request.content)
        chat_payloads.append(payload)
        assert payload["model"] == model_id
        if payload.get("stream"):
            event = json.dumps({"choices": [{"delta": {"content": "OK"}}]})
            return httpx.Response(200, text=f"data: {event}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})

    client_class = httpx.AsyncClient

    def make_client(**kwargs):
        return client_class(transport=httpx.MockTransport(handle), **kwargs)

    async def run():
        db = SimpleNamespace(commit=AsyncMock())
        messages = [{"role": "user", "content": "你好"}]
        with patch.object(ModelGateway, "get_profiles", AsyncMock(return_value={"chat": p})), \
             patch("app.infrastructure.models.gateway.httpx.AsyncClient", side_effect=make_client):
            result = await ModelGateway.test_profile_connection(db, "chat", p)
            assert result["ok"] and result["endpoint_url"] == endpoint
            assert await ModelGateway.chat_messages(db, messages=messages) == "OK"
            assert [chunk async for chunk in ModelGateway.chat_messages_stream(
                db, messages=messages
            )] == ["OK"]

    asyncio.run(run())
    assert p.endpoint_url == endpoint
    assert calls == ["/v1/models"] + ["/v1/chat/completions"] * 3
    assert chat_payloads[0]["max_tokens"] == 128
    assert chat_payloads[0]["chat_template_kwargs"] == {"enable_thinking": False}
    assert all("chat_template_kwargs" not in payload for payload in chat_payloads[1:])


@pytest.mark.parametrize("host, model_name, expected", [
    ("127.0.0.1", r".\qwen3.5-4b\Qwen3.5-4B-Q5_K_M.gguf", True),
    ("host.docker.internal", "qwen3.5-4b", True),
    ("192.168.10.131", "qwen3.6-35b-a3b", True),
    ("192.168.10.131", "unrelated-model", False),
    ("example.test", "qwen3.5-4b", False),
    ("8.8.8.8", "qwen3.6-35b-a3b", False),
])
def test_qwen_probe_thinking_override_is_local_and_probe_only(host, model_name, expected):
    p = profile(f"http://{host}:8081/v1")
    p.model_name = model_name
    url, probe = chat_probe_request(p, p.model_name)
    assert url == f"http://{host}:8081/v1/chat/completions"
    assert probe["max_tokens"] == 128
    assert probe.get("chat_template_kwargs") == (
        {"enable_thinking": False} if expected else None
    )
    _, regular = chat_request(p, p.model_name, [], 512, 0.1, stream=True)
    assert "chat_template_kwargs" not in regular
    assert "disable_thinking" not in p.capability_json


@pytest.mark.parametrize("protocol, response", [
    ("openai", {"choices": [{
        "finish_reason": "length",
        "message": {"content": None, "reasoning_content": "思考中"},
    }]}),
    ("anthropic", {"stop_reason": "max_tokens", "content": [
        {"type": "thinking", "thinking": "思考中"},
    ]}),
])
def test_probe_reports_generation_limit_separately(protocol, response):
    with pytest.raises(ProbeOutputLimitError) as error:
        probe_response_text(response, protocol)
    assert "已连接模型服务" in connection_error(error.value)
    with pytest.raises(ValueError) as malformed:
        probe_response_text({}, protocol)
    assert not isinstance(malformed.value, ProbeOutputLimitError)


@pytest.mark.parametrize("protocol", ["openai", "anthropic"])
def test_real_wire_shapes_nonstream_and_stream(protocol):
    async def run():
        endpoint = "https://example.test/v2/chat/completions" if protocol == "openai" else "https://example.test/anthropic/v1/messages"
        p = profile(endpoint)
        calls = []
        def handle(req):
            calls.append(req)
            data = json.loads(req.content)
            assert data["model"] == "spark-x2.6"
            assert "chat_template_kwargs" not in data
            assert req.url.path == ("/v2/chat/completions" if protocol == "openai" else "/anthropic/v1/messages")
            if protocol == "anthropic":
                assert req.headers["x-api-key"] == "test-secret"
                assert data["system"] == "简短回答"
                if data["stream"]:
                    event = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "OK"}}
                else:
                    return httpx.Response(200, json={"content": [{"type": "text", "text": "OK"}]})
            else:
                assert req.headers["Authorization"] == "Bearer test-secret"
                if data["stream"]:
                    event = {"choices": [{"delta": {"content": "OK"}}]}
                else:
                    return httpx.Response(200, json={"choices": [{"message": {"content": "OK"}}]})
            return httpx.Response(200, text="data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n")
        client_class = httpx.AsyncClient
        def make_client(**kwargs):
            return client_class(transport=httpx.MockTransport(handle), **kwargs)
        messages = [{"role": "system", "content": "简短回答"}, {"role": "user", "content": "你好"}]
        with patch.object(ModelGateway, "get_profiles", AsyncMock(return_value={"chat": p})), \
             patch("app.infrastructure.models.gateway.httpx.AsyncClient", side_effect=make_client):
            assert await ModelGateway.chat_messages(None, messages=messages) == "OK"
            assert [chunk async for chunk in ModelGateway.chat_messages_stream(None, messages=messages)] == ["OK"]
        assert len(calls) == 2  # An explicit model must never be replaced by a model-list result.
        assert p.status == "READY"
    asyncio.run(run())


@pytest.mark.parametrize("status,expected", [(401, "API Key"), (404, "接口路径"), (429, "额度")])
def test_connectivity_preserves_safe_http_error(status, expected):
    async def run():
        p = profile("https://example.test/v2/chat/completions")
        client_class = httpx.AsyncClient
        def make_client(**kwargs):
            return client_class(transport=httpx.MockTransport(
                lambda req: httpx.Response(status, json={"error": {"message": "test-secret"}})), **kwargs)
        db = SimpleNamespace(commit=AsyncMock())
        with patch.object(ModelGateway, "get_profiles", AsyncMock(return_value={"chat": p})), \
             patch("app.infrastructure.models.gateway.httpx.AsyncClient", side_effect=make_client):
            result = await ModelGateway.test_profile_connection(db, "chat", p)
        assert not result["ok"] and str(status) in result["message"] and expected in result["message"]
        assert "test-secret" not in result["message"]
    asyncio.run(run())

def test_spark_parameters_match_provider_contract():
    p = profile("https://maas-api.cn-huabei-1.xf-yun.com/v2", disable_thinking=True)
    _, payload = chat_request(p, "spark-x2.6", [{"role": "user", "content": "hi"}], 100, 0.2)
    assert payload["max_completion_tokens"] == 100
    assert "max_tokens" not in payload and "temperature" not in payload and "chat_template_kwargs" not in payload
    assert payload["thinking"] == {"type": "disabled"}


def test_auto_model_failure_is_actionable_and_authenticated():
    async def run():
        p = profile("https://example.test/v2/chat/completions")
        p.model_name = "auto"
        urls = []
        def handle(req):
            urls.append(req.url.path)
            assert req.headers["Authorization"] == "Bearer test-secret"
            return httpx.Response(404, json={})
        client_class = httpx.AsyncClient
        def make_client(**kwargs):
            return client_class(transport=httpx.MockTransport(handle), **kwargs)
        db = SimpleNamespace(commit=AsyncMock())
        with patch.object(ModelGateway, "get_profiles", AsyncMock(return_value={"chat": p})), \
             patch("app.infrastructure.models.gateway.httpx.AsyncClient", side_effect=make_client):
            result = await ModelGateway.test_profile_connection(db, "chat", p)
        assert "模型 ID" in result["message"] and not result["ok"]
        assert urls[0] == "/v2/models"
        assert p.model_name == "auto"
    asyncio.run(run())
