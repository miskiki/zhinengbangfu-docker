import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.infrastructure.models import gateway as g


def _profile():
    return type("P", (), {
        "endpoint_url": "http://x/v1", "model_name": "m",
        "capability_json": {}, "profile_id": "MP_CHAT_DEFAULT",
        "status": "STANDBY_FALLBACK",
    })()


def test_chat_messages_stream_yields_delta_chunks():
    async def scenario():
        class FakeResp:
            is_success = True

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                for chunk in [
                    'data: {"choices":[{"delta":{"content":"结合"}}]}\n\n',
                    'data: {"choices":[{"delta":{"content":"您家情况"}}]}\n\n',
                    'data: {"choices":[{"delta":{"content":"，推荐如下。"}}]}\n\n',
                    'data: [DONE]\n\n',
                ]:
                    yield chunk

        class FakeStreamCM:
            async def __aenter__(self):
                return FakeResp()

            async def __aexit__(self, *args):
                pass

        fake_client = MagicMock()
        fake_client.__aenter__ = AsyncMock(return_value=fake_client)
        fake_client.__aexit__ = AsyncMock(return_value=None)
        fake_client.stream.side_effect = lambda *a, **kw: FakeStreamCM()
        fake_client.post.side_effect = AssertionError("post() buffers the body; use stream()")

        with (
            patch.object(g.ModelGateway, "get_profiles", new=AsyncMock(return_value={"chat": _profile()})),
            patch.object(g.httpx, "AsyncClient", return_value=fake_client),
        ):
            chunks = [
                c async for c in g.ModelGateway.chat_messages_stream(
                    None, messages=[{"role": "user", "content": "hi"}]
                )
            ]
        assert chunks == ["结合", "您家情况", "，推荐如下。"]

    asyncio.run(scenario())


def test_chat_messages_stream_delivers_first_chunk_before_body_closes():
    """真流式：消费端拿到第一个 chunk 时，响应体尚未生成完毕。

    用可控的假响应模拟 SSE 源：先 yield 第一段，然后等待消费端确认
    （chunk_seen），只有消费者在 body 写完前收到文本才会放行。若实现
    先整体缓冲（post().aread()），则该确认永远不会发生而超时失败。
    """
    async def scenario():
        chunk_seen = asyncio.Event()
        body_done = asyncio.Event()

        class FakeResp:
            is_success = True

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield 'data: ' + json.dumps({"choices": [{"delta": {"content": "第一段"}}]}) + '\n\n'
                await asyncio.wait_for(chunk_seen.wait(), 3)
                body_done.set()
                yield 'data: ' + json.dumps({"choices": [{"delta": {"content": "第二段"}}]}) + '\n\n'
                yield "data: [DONE]\n\n"

        class FakeStreamCM:
            async def __aenter__(self):
                return FakeResp()

            async def __aexit__(self, *args):
                pass

        fake_client = MagicMock()
        fake_client.__aenter__ = AsyncMock(return_value=fake_client)
        fake_client.__aexit__ = AsyncMock(return_value=None)
        fake_client.stream.side_effect = lambda *a, **kw: FakeStreamCM()
        fake_client.post.side_effect = AssertionError("post() buffers the body; use stream()")

        with (
            patch.object(g.ModelGateway, "get_profiles", new=AsyncMock(return_value={"chat": _profile()})),
            patch.object(g.httpx, "AsyncClient", return_value=fake_client),
        ):
            gen = g.ModelGateway.chat_messages_stream(
                None, messages=[{"role": "user", "content": "hi"}]
            )
            first = await asyncio.wait_for(gen.__anext__(), 3)
            assert first == "第一段"
            chunk_seen.set()
            rest = [c async for c in gen]
            assert body_done.is_set()
            assert rest == ["第二段"]

    asyncio.run(scenario())


def test_chat_messages_stream_yields_none_when_offline():
    async def scenario():
        with patch.object(g.ModelGateway, "get_profiles", new=AsyncMock(return_value={})):
            chunks = [
                c async for c in g.ModelGateway.chat_messages_stream(
                    None, messages=[{"role": "user", "content": "hi"}]
                )
            ]
        assert chunks == [None]

    asyncio.run(scenario())


def test_chat_messages_stream_ignores_non_string_delta_content():
    async def scenario():
        class FakeResp:
            is_success = True

            def raise_for_status(self):
                pass

            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"content":["非法","数组"]}}]}\n\n'
                yield 'data: {"choices":[{"delta":{"content":"正常文本"}}]}\n\n'
                yield "data: [DONE]\n\n"

        class FakeStreamCM:
            async def __aenter__(self):
                return FakeResp()

            async def __aexit__(self, *args):
                pass

        fake_client = MagicMock()
        fake_client.__aenter__ = AsyncMock(return_value=fake_client)
        fake_client.__aexit__ = AsyncMock(return_value=None)
        fake_client.stream.side_effect = lambda *a, **kw: FakeStreamCM()
        with (
            patch.object(g.ModelGateway, "get_profiles", new=AsyncMock(return_value={"chat": _profile()})),
            patch.object(g.httpx, "AsyncClient", return_value=fake_client),
        ):
            chunks = [
                c async for c in g.ModelGateway.chat_messages_stream(
                    None, messages=[{"role": "user", "content": "hi"}]
                )
            ]
        assert chunks == ["正常文本"], chunks

    asyncio.run(scenario())
