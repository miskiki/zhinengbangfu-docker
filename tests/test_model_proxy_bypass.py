"""模型调用绕过系统代理环境变量回归测试。

故障背景：后端进程环境若残留已失效的 http_proxy / HTTP_PROXY（桌面代理或工具会话代理），
httpx.AsyncClient 默认 trust_env=True 会把本机 / 局域网模型请求发往失效代理，
所有模型调用在数毫秒内抛 ConnectError，前端表现为“无法建立连接”“主模型对话服务暂时不可用”。
模型网关与槽位探测必须固定直连配置端点（trust_env=False）。
"""
import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.infrastructure.models import capacity, gateway


def test_gateway_pooled_client_ignores_system_proxy(monkeypatch):
    """即使环境存在失效代理，网关共享客户端也必须禁用 trust_env 直连模型端点。"""
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(key, "http://127.0.0.1:9")

    async def run():
        client = gateway._HTTP_CLIENT_POOL.get()
        assert client is not None
        assert client._trust_env is False
        # 挂载表不应出现环境代理地址，避免 LAN 请求被转发给失效代理 127.0.0.1:9
        assert all("127.0.0.1:9" not in str(key) for key in client._mounts)

    asyncio.run(run())


def test_gateway_client_branch_uses_trust_env_false(monkeypatch):
    """测试替换 AsyncClient 时走非连接池分支，也必须显式传 trust_env=False。"""
    calls = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            calls.append(kwargs)

    async def run():
        with patch.object(gateway.httpx, "AsyncClient", FakeClient):
            client = gateway.ModelGateway._client(1.0)
        assert isinstance(client, FakeClient)

    asyncio.run(run())
    assert calls and calls[-1].get("trust_env") is False


def test_capacity_probe_client_ignores_system_proxy(monkeypatch):
    """槽位探测同样直连模型端点，不继承系统代理。"""
    seen = {}
    real_client = httpx.AsyncClient

    def make_client(**kwargs):
        seen.update(kwargs)
        return real_client(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"total_slots": 4})),
            **kwargs,
        )

    async def run():
        capacity.clear_cache()
        monkeypatch.setattr(capacity.httpx, "AsyncClient", make_client)
        assert await capacity.detect_server_slots("http://192.168.10.192:8081/v1") == 4

    asyncio.run(run())
    assert seen.get("trust_env") is False
