"""历史对话持久化回归测试：覆盖推荐/智能对话保存、标题更新、消息数统计与不误删历史会话。"""

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.infrastructure.db.models import Conversation, ConversationMessage  # noqa: E402
from app.infrastructure.db.session import AsyncSessionLocal, init_db  # noqa: E402
from app.main import app  # noqa: E402


def test_agent_conversation_persists_and_updates_title():
    """智能对话发送消息后应持久化保存消息，并把默认占位标题“新建智能政策对话”更新为问题摘要。"""
    with TestClient(app) as client:
        created = client.post("/api/v1/conversations", json={"mode": "agent"})
        assert created.status_code == 200
        sid = created.json()["session_id"]
        assert created.json()["title"] == "新建智能政策对话"

        msg_res = client.post(
            f"/api/v1/agent/conversations/{sid}/messages",
            json={"text": "请帮我查一下江西省低保和医疗救助的申请条件"},
        )
        assert msg_res.status_code == 200

        # 会话列表必须包含该会话、已更新标题、且 message_count >= 2
        listed = client.get("/api/v1/conversations")
        assert listed.status_code == 200
        hit = next((item for item in listed.json()["items"] if item["session_id"] == sid), None)
        assert hit is not None
        assert hit["title"] != "新建智能政策对话"
        assert "低保" in hit["title"]
        assert hit["message_count"] >= 2

        # 重新加载详情必须完整还原用户与助手消息，且按 user -> assistant 顺序排列
        detail = client.get(f"/api/v1/conversations/{sid}")
        assert detail.status_code == 200
        msgs = detail.json()["messages"]
        assert len(msgs) >= 2
        assert msgs[0]["role"] == "user"
        assert msgs[1]["role"] == "assistant"
        assert detail.json()["message_count"] == len(msgs)

        # 清理本用例创建的会话
        client.delete(f"/api/v1/conversations/{sid}")


def test_recommend_message_does_not_evict_old_historical_conversations():
    """推荐会话发送新消息后，不得按 72 小时 TTL 静默删除历史会话记录。"""

    async def _seed_old_session() -> str:
        """写入一条超过 72 小时的历史会话及消息，模拟历史对话记录。"""
        import uuid

        await init_db()
        old_sid = f"SES_HIST_KEEP_{uuid.uuid4().hex[:8].upper()}"
        async with AsyncSessionLocal() as db:
            db.add(
                Conversation(
                    session_id=old_sid,
                    title="十天前的历史帮扶咨询",
                    summary_text="莲花县因病困难户历史记录",
                    model_profile_version="RECOMMEND_V1",
                    token_used=900,
                    compress_count=0,
                    updated_at=datetime.now(timezone.utc) - timedelta(hours=240),
                )
            )
            db.add(
                ConversationMessage(
                    message_id=f"MSG_HIST_{uuid.uuid4().hex[:8].upper()}",
                    session_id=old_sid,
                    role="user",
                    message_type="TEXT",
                    text="十天前的历史家庭咨询记录",
                )
            )
            await db.commit()
        return old_sid

    async def _check_and_cleanup(old_sid: str) -> bool:
        """校验历史会话是否仍完好留存，随后清理测试数据。"""
        from sqlalchemy import delete

        async with AsyncSessionLocal() as db:
            row = (
                await db.execute(select(Conversation).where(Conversation.session_id == old_sid))
            ).scalar_one_or_none()
            exists = row is not None
            await db.execute(delete(ConversationMessage).where(ConversationMessage.session_id == old_sid))
            if row is not None:
                await db.delete(row)
            await db.commit()
            return exists

    old_sid = asyncio.run(_seed_old_session())
    try:
        with TestClient(app) as client:
            created = client.post("/api/v1/conversations", json={"mode": "recommend"})
            assert created.status_code == 200
            new_sid = created.json()["session_id"]

            # 发送一条带换行的推荐消息，触发完整落库流程
            res = client.post(
                f"/api/v1/conversations/{new_sid}/messages",
                json={
                    "text": "萍乡市莲花县脱贫户，2人\n户主62岁患大病无劳动力，配偶60岁无劳动力，因病致困。",
                },
            )
            assert res.status_code == 200

            # 新会话标题应为单行且已持久化保存
            detail = client.get(f"/api/v1/conversations/{new_sid}").json()
            assert "\n" not in detail["title"]
            assert len(detail["messages"]) >= 2

            # 10 天前的历史会话仍应完整保留
            listed = client.get("/api/v1/conversations").json()["items"]
            assert any(item["session_id"] == old_sid for item in listed)

            client.delete(f"/api/v1/conversations/{new_sid}")
    finally:
        assert asyncio.run(_check_and_cleanup(old_sid)) is True
