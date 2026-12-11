import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "backend"))

from app.main import app
from app.infrastructure.db.session import SyncToAsyncSessionAdapter, get_db
from test_agent_and_batch import _make_test_db, _seed_sample_catalog


def test_agent_never_pushes_recommendation_table_for_non_recommend_or_policy_qa():
    """在「智能对话」中：
    1. 即使同会话前序轮次已评估过某户家庭（存在 SessionFamilyState），后续用户发送自我介绍、寒暄、元问题、纯政策咨询或条文追问时，严禁附带「智能帮扶计划推荐表」；
    2. 单轮提及县区+低保/脱贫户、老人/孩子/户主/本人/三保障/家庭人均收入的政策咨询或日常对话，严禁误判为家庭推荐；
    3. 当用户明确补充该户事实并请求重新研判时，正常更新并返回推荐表。
    """

    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_sample_catalog(seed_db)

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        app.dependency_overrides[get_db] = override_get_db
        try:
            with (
                patch(
                    "app.infrastructure.models.gateway.ModelGateway.chat_messages",
                    new=AsyncMock(return_value="这是智能体的自然语言解答。"),
                ),
                patch(
                    "app.infrastructure.models.gateway.ModelGateway.chat_complete",
                    new=AsyncMock(return_value=None),
                ),
                patch(
                    "app.infrastructure.models.gateway.ModelGateway.embed_query",
                    new=AsyncMock(return_value=None),
                ),
                patch(
                    "app.infrastructure.models.gateway.ModelGateway.rerank_candidates",
                    new=AsyncMock(return_value=(None, "HYBRID_RRF_FALLBACK")),
                ),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    # --- 场景 A：单轮易混淆政策咨询与日常对话（均不得推送推荐表） ---
                    conv_single = (
                        await client.post("/api/v1/conversations", json={"mode": "agent"})
                    ).json()
                    sid_single = conv_single["session_id"]

                    non_recommend_inputs = [
                        "简单的介绍你自己",
                        "hello，你是谁呢？",
                        "你好",
                        "莲花县低保政策有哪些？",
                        "上犹县脱贫户外出务工交通补贴标准是多少？",
                        "高龄老人津贴怎么申请？需要什么材料？",
                        "农村孩子读中职有什么雨露计划补助？",
                        "申请低保必须由户主本人办理吗？",
                        "三保障和饮水安全标准是什么？",
                        "监测对象家庭人均收入认定标准是多少？",
                        "我是基层驻村干部，平时在村里走访老人和孩子",
                        "我家在南昌，今天天气真不错",
                    ]
                    for text in non_recommend_inputs:
                        resp = (
                            await client.post(
                                f"/api/v1/agent/conversations/{sid_single}/messages",
                                json={"text": text},
                            )
                        ).json()
                        assert resp["message_type"] == "TEXT", text
                        assert resp["family_groups"] == [], text
                        assert resp["structured_payload"]["family_groups"] == [], text
                        assert "evaluate_household_aid" not in resp["structured_payload"]["tools_used"], text

                    # --- 场景 B：多轮对话（已有家庭快照后继续闲聊、问自己、问政策详情、再真实补充事实） ---
                    conv_multi = (
                        await client.post("/api/v1/conversations", json={"mode": "agent"})
                    ).json()
                    sid_multi = conv_multi["session_id"]

                    # 第 1 轮：真实家庭推荐请求 -> 应当返回推荐表
                    r1 = (
                        await client.post(
                            f"/api/v1/agent/conversations/{sid_multi}/messages",
                            json={"text": "家在莲花县，是低保户，老人患有慢性病常看病，能享受到什么帮扶政策？"},
                        )
                    ).json()
                    assert r1["message_type"] == "POLICY_RECOMMENDATIONS"
                    assert len(r1["family_groups"]) == 1
                    assert "evaluate_household_aid" in r1["structured_payload"]["tools_used"]

                    # 第 2~7 轮：已有 prev_snap 后发送短句自我介绍、元问题、致谢、政策咨询、序号详情追问 -> 均不得附带推荐表！
                    follow_ups_without_table = [
                        "简单的介绍你自己",
                        "hello，你是谁呢？",
                        "这是一个什么东西呢？",
                        "谢谢，好的明白了",
                        "莲花县低保政策有哪些？",
                        "第一条怎么申请？要找哪个部门？",
                    ]
                    for text in follow_ups_without_table:
                        r_follow = (
                            await client.post(
                                f"/api/v1/agent/conversations/{sid_multi}/messages",
                                json={"text": text},
                            )
                        ).json()
                        assert r_follow["message_type"] == "TEXT", text
                        assert r_follow["family_groups"] == [], text
                        assert r_follow["structured_payload"]["family_groups"] == [], text
                        assert "evaluate_household_aid" not in r_follow["structured_payload"]["tools_used"], text

                    # 第 8 轮：真实补充该户脱贫户身份与成员就学事实并询问还能享受什么 -> 正常与第 1 轮快照合并并返回推荐表
                    r_patch = (
                        await client.post(
                            f"/api/v1/agent/conversations/{sid_multi}/messages",
                            json={"text": "补充一下，这户同时也是脱贫户，女儿正在读高职，还能享受什么政策？"},
                        )
                    ).json()
                    assert r_patch["message_type"] == "POLICY_RECOMMENDATIONS"
                    assert len(r_patch["family_groups"]) == 1
                    assert "evaluate_household_aid" in r_patch["structured_payload"]["tools_used"]
                    matched_ids = {i["measure_id"] for i in r_patch["family_groups"][0]["items"]}
                    assert {"PM_TEST_MED", "PM_TEST_EDU"} <= matched_ids
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_agent_suppresses_empty_recommendation_table_when_zero_matches_and_leads():
    """当家庭情况评估结果为 0 项符合且 0 项线索时，仅通过文字解释原因，不在对话末尾附带空的推荐表组件。"""

    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_sample_catalog(seed_db)

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        app.dependency_overrides[get_db] = override_get_db
        try:
            empty_eval = {
                "items": [],
                "policy_leads": [],
                "pending_questions": [],
                "reranker_mode": "SKIPPED_NOT_NEEDED",
                "pipeline_trace": {},
            }
            with (
                patch(
                    "app.infrastructure.models.gateway.ModelGateway.chat_messages",
                    new=AsyncMock(return_value="经核对，该户目前不符合专项救助条件。"),
                ),
                patch(
                    "app.domain.agent.policy_agent.evaluate_family_recommendations",
                    new=AsyncMock(return_value=empty_eval),
                ),
                patch(
                    "app.infrastructure.models.gateway.ModelGateway.chat_complete",
                    new=AsyncMock(return_value=None),
                ),
                patch(
                    "app.infrastructure.models.gateway.ModelGateway.embed_query",
                    new=AsyncMock(return_value=None),
                ),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    conv = (
                        await client.post("/api/v1/conversations", json={"mode": "agent"})
                    ).json()
                    res = (
                        await client.post(
                            f"/api/v1/agent/conversations/{conv['session_id']}/messages",
                            json={"text": "家在莲花县，是低保户，患有慢性病长期看病，帮我匹配一下政策"},
                        )
                    ).json()
                    assert "evaluate_household_aid" in res["structured_payload"]["tools_used"]
                    assert res["message_type"] == "TEXT"
                    assert res["family_groups"] == []
                    assert res["structured_payload"]["family_groups"] == []
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())
