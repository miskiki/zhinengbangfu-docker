import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.main import app
from app.api.v1 import endpoints
from app.infrastructure.db import session as db_session
from app.infrastructure.db.session import SyncToAsyncSessionAdapter, get_db
from test_agent_and_batch import _make_test_db, _seed_sample_catalog


def test_agent_stream_emits_model_chunks():
    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as db:
            await _seed_sample_catalog(db)

        async def override():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        app.dependency_overrides[get_db] = override
        original_local = db_session.AsyncSessionLocal
        db_session.AsyncSessionLocal = lambda: SyncToAsyncSessionAdapter(factory())

        async def stream(*args, **kwargs):
            for c in ["政策库", "共有", "2条"]:
                yield c

        try:
            with (
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages_stream",
                      new=stream),
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages",
                      new=AsyncMock(return_value=None)),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    conv = (await client.post(
                        "/api/v1/conversations", json={"mode": "agent"}
                    )).json()
                    async with client.stream(
                        "POST",
                        f"/api/v1/agent/conversations/{conv['session_id']}/messages/stream",
                        json={"text": "数据库里一共有多少条政策？"},
                    ) as resp:
                        body = (await resp.aread()).decode("utf-8")
        finally:
            db_session.AsyncSessionLocal = original_local
            app.dependency_overrides.clear()
            engine.dispose()

        lines = [json.loads(l) for l in body.splitlines() if l.strip()]
        texts = [e["data"] for e in lines if e["type"] == "text"]
        assert texts == ["政策库", "共有", "2条"], texts
        done = [e for e in lines if e["type"] == "done"][0]
        assert done["data"]["text"] == "政策库共有2条", done["data"]["text"]

    asyncio.run(scenario())


def test_agent_stream_falls_back_on_midstream_exception():
    """流中途异常：不得把截断的回答当作完整在线回答落库/展示。"""
    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as db:
            await _seed_sample_catalog(db)

        async def override():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        app.dependency_overrides[get_db] = override
        original_local = db_session.AsyncSessionLocal
        db_session.AsyncSessionLocal = lambda: SyncToAsyncSessionAdapter(factory())

        async def broken(*args, **kwargs):
            yield "半句"
            raise RuntimeError("connection reset")

        try:
            with (
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages_stream",
                      new=broken),
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages",
                      new=AsyncMock(return_value=None)),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    conv = (await client.post(
                        "/api/v1/conversations", json={"mode": "agent"}
                    )).json()
                    async with client.stream(
                        "POST",
                        f"/api/v1/agent/conversations/{conv['session_id']}/messages/stream",
                        json={"text": "数据库里一共有多少条政策？"},
                    ) as resp:
                        body = (await resp.aread()).decode("utf-8")
        finally:
            db_session.AsyncSessionLocal = original_local
            app.dependency_overrides.clear()
            engine.dispose()

        lines = [json.loads(l) for l in body.splitlines() if l.strip()]
        done = [e for e in lines if e["type"] == "done"][0]
        joined = "".join(e["data"] for e in lines if e["type"] == "text")
        # 截断后必须显式告知用户回答不完整，并标记非完整在线回答。
        assert "半句" in joined
        assert "回答不完整" in joined
        assert done["data"]["structured_payload"]["llm_mode"] == "STREAM_INTERRUPTED"

    asyncio.run(scenario())


def test_agent_stream_falls_back_to_deterministic_when_model_offline():
    """普通对话在主模型离线时应明确提示暂时不可用并保留用户输入；含家庭情况时仍保留规则兜底推荐。"""
    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as db:
            await _seed_sample_catalog(db)

        async def override():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        app.dependency_overrides[get_db] = override
        original_local = db_session.AsyncSessionLocal
        db_session.AsyncSessionLocal = lambda: SyncToAsyncSessionAdapter(factory())

        async def offline(*args, **kwargs):
            yield None

        try:
            with (
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages_stream",
                      new=offline),
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages",
                      new=AsyncMock(return_value=None)),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    conv = (await client.post(
                        "/api/v1/conversations", json={"mode": "agent"}
                    )).json()
                    async with client.stream(
                        "POST",
                        f"/api/v1/agent/conversations/{conv['session_id']}/messages/stream",
                        json={"text": "数据库里一共有多少条政策？"},
                    ) as resp:
                        body = (await resp.aread()).decode("utf-8")

                    async with client.stream(
                        "POST",
                        f"/api/v1/agent/conversations/{conv['session_id']}/messages/stream",
                        json={"text": "家在莲花县，是低保户，患有慢性病长期看病"},
                    ) as resp_rec:
                        rec_body = (await resp_rec.aread()).decode("utf-8")
        finally:
            db_session.AsyncSessionLocal = original_local
            app.dependency_overrides.clear()
            engine.dispose()

        lines = [json.loads(l) for l in body.splitlines() if l.strip()]
        done = [e for e in lines if e["type"] == "done"][0]
        joined = "".join(e["data"] for e in lines if e["type"] == "text")
        assert "暂时不可用" in joined and "输入已保留" in joined, joined
        assert done["data"]["structured_payload"]["llm_mode"] == "CHAT_MODEL_UNAVAILABLE"
        assert done["data"]["structured_payload"]["preserved_input"] == "数据库里一共有多少条政策？"

        rec_lines = [json.loads(l) for l in rec_body.splitlines() if l.strip()]
        rec_done = [e for e in rec_lines if e["type"] == "done"][0]
        assert rec_done["data"]["family_groups"][0]["items"]
        assert rec_done["data"]["structured_payload"]["llm_mode"] == "DETERMINISTIC_EVIDENCE_FALLBACK"

    asyncio.run(scenario())
