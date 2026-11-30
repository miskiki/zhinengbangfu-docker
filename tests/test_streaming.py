import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.api.v1 import endpoints
from app.infrastructure.db import session as db_session
from app.infrastructure.db.session import SyncToAsyncSessionAdapter
from app.main import app
from test_agent_and_batch import _make_test_db, _seed_sample_catalog
from app.infrastructure.db.session import get_db


def test_messages_stream_emits_text_chunks_in_order():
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

        async def fake_attribution(db, fg, **kwargs):
            for part in ["结合", "您家情况", "推荐如下。"]:
                yield part

        try:
            with (
                patch("app.api.v1.endpoints.stream_attribution", new=fake_attribution),
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages_stream",
                      new=AsyncMock(return_value=None)),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    conv = (await client.post(
                        "/api/v1/conversations", json={"mode": "recommend"}
                    )).json()
                    async with client.stream(
                        "POST",
                        f"/api/v1/conversations/{conv['session_id']}/messages/stream",
                        json={"text": "家在莲花县，是低保户，患有慢性病长期看病"},
                    ) as resp:
                        body = (await resp.aread()).decode("utf-8")
            lines = [json.loads(l) for l in body.splitlines() if l.strip()]
            texts = [e["data"] for e in lines if e["type"] == "text"]
            assert texts == ["结合", "您家情况", "推荐如下。"], texts
            done = [e for e in lines if e["type"] == "done"][0]
            assert done["data"]["family_groups"][0]["items"]
        finally:
            db_session.AsyncSessionLocal = original_local
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_messages_stream_done_carries_attribution_text():
    """done 事件的 text 应为归因话术（落库一致），而非旧固定导语。"""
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

        async def fake_attribution(db, fg, **kwargs):
            yield "归因一"
            yield "归因二"

        try:
            with (
                patch("app.api.v1.endpoints.stream_attribution", new=fake_attribution),
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages_stream",
                      new=AsyncMock(return_value=None)),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    conv = (await client.post(
                        "/api/v1/conversations", json={"mode": "recommend"}
                    )).json()
                    async with client.stream(
                        "POST",
                        f"/api/v1/conversations/{conv['session_id']}/messages/stream",
                        json={"text": "家在莲花县，是低保户，患有慢性病长期看病"},
                    ) as resp:
                        body = (await resp.aread()).decode("utf-8")
            lines = [json.loads(l) for l in body.splitlines() if l.strip()]
            done = [e for e in lines if e["type"] == "done"][0]
            assert done["data"]["text"] == "归因一归因二", done["data"]["text"]
        finally:
            db_session.AsyncSessionLocal = original_local
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_messages_stream_records_chat_attribution_trace():
    """流式推荐结束后 done.family_groups[].pipeline_trace 应包含归因调用状态与耗时。"""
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

        async def online_attr_stream(db, *, messages, **kwargs):
            yield "该户为莲花县低保家庭，建议优先跟进医疗救助政策。"

        try:
            with patch(
                "app.domain.matching.attribution.ModelGateway.chat_messages_stream",
                new=online_attr_stream,
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    conv = (await client.post(
                        "/api/v1/conversations", json={"mode": "recommend"}
                    )).json()
                    async with client.stream(
                        "POST",
                        f"/api/v1/conversations/{conv['session_id']}/messages/stream",
                        json={"text": "家在莲花县，是低保户，患有慢性病长期看病"},
                    ) as resp:
                        body = (await resp.aread()).decode("utf-8")
            lines = [json.loads(l) for l in body.splitlines() if l.strip()]
            done = [e for e in lines if e["type"] == "done"][0]
            trace = done["data"]["family_groups"][0]["pipeline_trace"]
            assert trace["chat_attribution_status"] == "CALLED"
            assert trace["models_used"]["chat_attribution"] == "CALLED"
            assert isinstance(trace["stage_timings_ms"]["attribution"], float)
        finally:
            db_session.AsyncSessionLocal = original_local
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())
