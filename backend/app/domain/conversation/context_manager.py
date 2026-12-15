"""会话上下文预算管理：Token 估算、历史压缩淘汰、过期会话清理与提示词历史组装。"""

from datetime import datetime, timedelta, timezone
import json
import uuid
from typing import Any
from sqlalchemy import delete, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.infrastructure.db.models import (
    Conversation,
    ConversationMessage,
    ConversationSummary,
    MatchTask,
    ModelProfile,
    SessionFamilyState,
)


class ContextBudgetManager:
    """
    统一Token上下文预算、过期记忆淘汰与增量滚动历史压缩管理器：
    - 单次总预算公式：actual_prompt_tokens + reserved_generation_tokens + safety_margin <= effective_context_limit
    - 达到阈值或手动整理时：提炼精简滚动摘要，物理淘汰久未使用的历史消息、过期非当前家庭快照与冗余匹配任务，真正释放存储与Token空间；
    - 压缩与清理绝不覆盖或删除当前有效的 session_family_state（is_current=True）。
    """

    RETAIN_RECENT_MESSAGES = 12
    RETAIN_RECENT_ON_FORCE = 4
    RETAIN_MAX_MATCH_TASKS = 3
    RETAIN_MAX_SUMMARIES = 2
    MAX_SUMMARY_CHARS = 600
    MAX_STALE_SESSIONS = 200

    @staticmethod
    def estimate_tokens(text: str) -> int:
        """粗略估算文本 Token 数：按字符数乘系数并加固定开销，空串返回 0。"""
        if not text:
            return 0
        return int(len(text) * 1.15) + 16

    @classmethod
    def _build_compact_summary(
        cls,
        conversation_title: str,
        evicted_messages: list[ConversationMessage],
        previous_summary: str = "",
    ) -> str:
        """把旧摘要与最近被淘汰的几条消息压缩成一条短摘要，长度受 MAX_SUMMARY_CHARS 限制。"""
        snippets: list[str] = []
        if previous_summary:
            snippets.append(previous_summary[:220])
        for msg in evicted_messages[-6:]:
            role_tag = "问" if msg.role == "user" else "答"
            compact = " ".join((msg.text or "").split())[:72]
            if compact:
                snippets.append(f"{role_tag}:{compact}")
        joined = " | ".join(snippets)
        if not joined:
            joined = f"主题:{conversation_title}"
        return joined[: cls.MAX_SUMMARY_CHARS]

    @classmethod
    async def _recalculate_active_tokens(
        cls,
        db: AsyncSession,
        session_id: str,
        latest_summary_text: str = "",
    ) -> int:
        """重新统计会话当前占用的 Token：含摘要、消息正文、结构化引用与当前家庭快照。"""
        msgs = (
            await db.execute(
                select(ConversationMessage).where(ConversationMessage.session_id == session_id)
            )
        ).scalars().all()
        snaps = (
            await db.execute(
                select(SessionFamilyState).where(
                    SessionFamilyState.session_id == session_id,
                    SessionFamilyState.is_current == True,  # noqa: E712
                )
            )
        ).scalars().all()

        total = 320  # 基础系统提示与预算底座
        if latest_summary_text:
            total += cls.estimate_tokens(latest_summary_text)
        for msg in msgs:
            total += cls.estimate_tokens(msg.text or "")
            if msg.structured_payload:
                # 仅计入保留在上下文中的关键摘要引用，不把全量表格当长文本计入
                refs = msg.structured_payload.get("cited_policies") or []
                groups = msg.structured_payload.get("family_groups") or []
                total += min(240, len(refs) * 24 + len(groups) * 48)
        for snap in snaps:
            summary_txt = (snap.facts_json or {}).get("summary_text") or json.dumps(
                snap.facts_json or {}, ensure_ascii=False
            )[:300]
            total += cls.estimate_tokens(summary_txt)
        return max(320, total)

    @classmethod
    async def compute_and_maybe_compress(
        cls,
        db: AsyncSession,
        conversation: Conversation,
        incoming_text: str = "",
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """计算上下文占用，达到阈值或强制整理时执行压缩淘汰，返回预算与压缩结果字典。"""
        # 读取当前配置的上下文窗口参数
        res = await db.execute(select(ModelProfile).where(ModelProfile.role == "memory"))
        mem_profile = res.scalar_one_or_none()
        cap = (mem_profile.capability_json if mem_profile else {}) or {}

        limit = int(cap.get("context_limit", 32768))
        max_output = int(cap.get("max_output_tokens", 2048))
        safety = int(cap.get("safety_margin", 1024))
        threshold_pct = int(cap.get("compression_threshold", 75))

        incoming_tokens = cls.estimate_tokens(incoming_text)
        projected_used = conversation.token_used + incoming_tokens
        summary_status = "NORMAL"
        evicted_messages = 0
        evicted_snapshots = 0
        evicted_tasks = 0

        should_prune = force or projected_used >= int(limit * (threshold_pct / 100.0))
        if should_prune:
            # 强制整理时保留更少消息，尽量释放空间
            retain_msgs = cls.RETAIN_RECENT_ON_FORCE if force else cls.RETAIN_RECENT_MESSAGES
            messages = (
                await db.execute(
                    select(ConversationMessage)
                    .where(ConversationMessage.session_id == conversation.session_id)
                    .order_by(ConversationMessage.created_at.asc())
                )
            ).scalars().all()

            prev_sum_row = (
                await db.execute(
                    select(ConversationSummary)
                    .where(ConversationSummary.session_id == conversation.session_id)
                    .order_by(desc(ConversationSummary.summary_version))
                )
            ).scalars().first()
            prev_summary_note = (
                (prev_sum_row.summary_json or {}).get("digest", "") if prev_sum_row else ""
            )

            evict_msgs: list[ConversationMessage] = []
            if len(messages) > retain_msgs:
                # 只淘汰超出保留窗口的旧消息，保留最近若干轮保证对话连贯
                evict_msgs = messages[:-retain_msgs]
                evict_ids = [m.message_id for m in evict_msgs]
                await db.execute(
                    delete(ConversationMessage).where(
                        ConversationMessage.message_id.in_(evict_ids)
                    )
                )
                evicted_messages = len(evict_ids)

            # 物理清理同一会话下已失效的非当前家庭快照（is_current=False）
            stale_snaps = (
                await db.execute(
                    select(SessionFamilyState.snapshot_id).where(
                        SessionFamilyState.session_id == conversation.session_id,
                        SessionFamilyState.is_current == False,  # noqa: E712
                    )
                )
            ).scalars().all()
            if stale_snaps:
                await db.execute(
                    delete(SessionFamilyState).where(
                        SessionFamilyState.snapshot_id.in_(stale_snaps)
                    )
                )
                evicted_snapshots = len(stale_snaps)

            # 物理清理超出保留数量的历史匹配任务快照
            task_ids = (
                await db.execute(
                    select(MatchTask.task_id)
                    .where(MatchTask.session_id == conversation.session_id)
                    .order_by(desc(MatchTask.created_at))
                )
            ).scalars().all()
            if len(task_ids) > cls.RETAIN_MAX_MATCH_TASKS:
                # 仅保留最近若干次匹配任务，其余按创建时间倒序截断后物理删除
                drop_task_ids = task_ids[cls.RETAIN_MAX_MATCH_TASKS :]
                await db.execute(
                    delete(MatchTask).where(MatchTask.task_id.in_(drop_task_ids))
                )
                evicted_tasks = len(drop_task_ids)

            # 生成精简滚动摘要并清理旧摘要版本
            digest = cls._build_compact_summary(
                conversation.title, evict_msgs, prev_summary_note
            )
            through_msg_id = evict_msgs[-1].message_id if evict_msgs else (
                messages[-1].message_id if messages else None
            )
            new_version = conversation.compress_count + 1
            summary_payload = {
                "summary_version": new_version,
                "session_topic": conversation.title,
                "evicted_message_count": evicted_messages,
                "evicted_snapshot_count": evicted_snapshots,
                "evicted_task_count": evicted_tasks,
                "digest": digest,
                "note": "已彻底淘汰过期历史消息与失效快照并释放空间，仅保留最新滚动摘要与当前有效家庭事实。",
            }
            db.add(
                ConversationSummary(
                    summary_id=f"SUM_{uuid.uuid4().hex[:10].upper()}",
                    session_id=conversation.session_id,
                    summary_version=new_version,
                    through_message_id=through_msg_id,
                    summary_json=summary_payload,
                )
            )
            await db.flush()

            old_summary_ids = (
                await db.execute(
                    select(ConversationSummary.summary_id)
                    .where(ConversationSummary.session_id == conversation.session_id)
                    .order_by(desc(ConversationSummary.summary_version))
                )
            ).scalars().all()
            if len(old_summary_ids) > cls.RETAIN_MAX_SUMMARIES:
                await db.execute(
                    delete(ConversationSummary).where(
                        ConversationSummary.summary_id.in_(
                            old_summary_ids[cls.RETAIN_MAX_SUMMARIES :]
                        )
                    )
                )

            recalculated = await cls._recalculate_active_tokens(
                db, conversation.session_id, digest
            )
            conversation.compress_count = new_version
            # 压缩后按重算值与压缩前占用的一定比例取较小值，避免估算偏高导致持续触发压缩
            conversation.token_used = min(recalculated, max(420, int(projected_used * 0.52)))
            projected_used = conversation.token_used
            summary_status = "COMPRESSED"

        reserved_total = max_output + safety
        input_available = max(0, limit - projected_used - reserved_total)

        return {
            "limit": limit,
            "used": projected_used,
            "max_output_tokens": max_output,
            "safety_reserved": safety,
            "output_reserved": reserved_total,
            "input_available": input_available,
            "compression_threshold": threshold_pct,
            "compress_count": conversation.compress_count,
            "summary_status": summary_status,
            "evicted_messages": evicted_messages,
            "evicted_snapshots": evicted_snapshots,
            "evicted_tasks": evicted_tasks,
        }

    @classmethod
    async def evict_stale_sessions(
        cls,
        db: AsyncSession,
        *,
        ttl_hours: int | None = None,
        max_sessions: int | None = None,
        exclude_session_id: str | None = None,
    ) -> int:
        """彻底清理过期或超限的陈旧会话记忆，防止长期运行或批量请求后空间膨胀。"""
        ttl = ttl_hours if ttl_hours is not None else settings.SESSION_TTL_HOURS
        cap = max_sessions if max_sessions is not None else cls.MAX_STALE_SESSIONS
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=ttl)

        all_convs = (
            await db.execute(
                select(Conversation).order_by(desc(Conversation.updated_at))
            )
        ).scalars().all()

        stale_ids: list[str] = []
        for idx, conv in enumerate(all_convs):
            if exclude_session_id and conv.session_id == exclude_session_id:
                # 当前活跃会话不参与清理，防止正在使用的上下文被删除
                continue
            updated = conv.updated_at
            if updated and updated.tzinfo is None:
                # 数据库可能返回不带时区的时间，统一按 UTC 补齐后再比较，避免时区错误
                updated = updated.replace(tzinfo=timezone.utc)
            expires = conv.expires_at
            if expires and expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            is_expired = (expires is not None and expires <= now) or (
                updated is not None and updated < cutoff
            )
            if is_expired or idx >= cap:
                stale_ids.append(conv.session_id)

        if not stale_ids:
            return 0

        for model in (
            ConversationMessage,
            SessionFamilyState,
            ConversationSummary,
            MatchTask,
            Conversation,
        ):
            await db.execute(delete(model).where(model.session_id.in_(stale_ids)))
        return len(stale_ids)

    @classmethod
    async def get_prompt_history(
        cls,
        db: AsyncSession,
        session_id: str,
        *,
        max_tokens: int = 6500,
    ) -> tuple[str, list[dict[str, str]], list[dict[str, Any]]]:
        """提取压缩摘要 + 最近受控窗口内的多轮消息与引用政策缓存。"""
        sum_row = (
            await db.execute(
                select(ConversationSummary)
                .where(ConversationSummary.session_id == session_id)
                .order_by(desc(ConversationSummary.summary_version))
            )
        ).scalars().first()
        summary_digest = ((sum_row.summary_json or {}).get("digest") or "") if sum_row else ""

        msgs = (
            await db.execute(
                select(ConversationMessage)
                .where(ConversationMessage.session_id == session_id)
                .order_by(desc(ConversationMessage.created_at))
                .limit(cls.RETAIN_RECENT_MESSAGES)
            )
        ).scalars().all()
        msgs = list(reversed(msgs))

        history_turns: list[dict[str, str]] = []
        used = cls.estimate_tokens(summary_digest)
        recent_cited: list[dict[str, Any]] = []
        for m in msgs:
            t = cls.estimate_tokens(m.text or "")
            if used + t > max_tokens and history_turns:
                # 超出预算即停止向前追溯，但至少保留一条消息保证上下文非空
                break
            used += t
            history_turns.append({
                "role": "assistant" if m.role == "assistant" else "user",
                "content": (m.text or "")[:2200],
            })
            if m.role == "assistant" and m.structured_payload:
                cited = m.structured_payload.get("cited_policies") or []
                if cited:
                    recent_cited = cited
        return summary_digest, history_turns, recent_cited
