"""政策校核与签发功能回归测试：验证标题校正清除阻塞、陈旧阻塞自动重编译清除及分块正文同步刷新。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.api.v1.endpoints import update_review_item  # noqa: E402
from app.infrastructure.db.models import (  # noqa: E402
    Base,
    PolicyChunk,
    PolicyFile,
    PolicyMeasure,
    PolicyMeasureSource,
    PolicyMeasureVersion,
    PolicyRuleVersion,
    PolicySourceRef,
)
from app.infrastructure.db.session import SyncToAsyncSessionAdapter  # noqa: E402
from app.schemas.dto import ReviewUpdateRequest  # noqa: E402


def test_review_signoff_fixes_mismatched_title_and_stale_blocker():
    """签发功能支持校正措施名称以解除标题正文错配阻塞，并自动清除已满足条款的陈旧阻塞。"""
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    async def _run():
        async with SyncToAsyncSessionAdapter(factory()) as db:
            db.add(
                PolicyFile(
                    file_id="F1",
                    sha256="abc",
                    name="市县政策.xlsx",
                    mime="text/plain",
                    object_key="市县政策.xlsx",
                    size=1,
                    file_role="PRIMARY",
                )
            )
            # 用例1：标题误填为职业技能鉴定补贴标准，正文实为就业技能培训补贴
            db.add(
                PolicyMeasure(
                    measure_id="M_TRAIN",
                    canonical_name="职业技能鉴定补贴标准",
                    category_1="就业帮扶",
                    category_2="技能培训",
                    category_3="技能培训（第三产业）",
                    policy_attribute="倾斜性政策",
                )
            )
            db.add(
                PolicyMeasureVersion(
                    version_id="V_TRAIN",
                    measure_id="M_TRAIN",
                    region_text="万安县",
                    target_groups_text="防止返贫致贫对象,脱贫人口",
                    conditions_text="五类人员",
                    content_text="五类人员通过参加标准职业（工种）就业技能培训后取得相应证书的，按照等级补贴1200元-5000元不等给予就业技能培训补贴。",
                    status="PUBLISHED",
                )
            )
            db.add(PolicyChunk(chunk_id="C_TRAIN", version_id="V_TRAIN", content="旧标题正文"))
            db.add(
                PolicyRuleVersion(
                    rule_version_id="R_TRAIN",
                    version_id="V_TRAIN",
                    status="PENDING_REVIEW",
                    rule_json={"approval_state": "PENDING_REVIEW"},
                )
            )

            # 用例2：条件已完整但 rule_json 残留陈旧 source_blockers
            db.add(
                PolicyMeasure(
                    measure_id="M_DIS",
                    canonical_name="困难残疾人生活补贴",
                    category_1="综合保障",
                    policy_attribute="普惠",
                )
            )
            db.add(
                PolicyMeasureVersion(
                    version_id="V_DIS",
                    measure_id="M_DIS",
                    region_text="江西省全省",
                    target_groups_text="城乡困难残疾人",
                    conditions_text="第5条：对象为具有江西户籍、持有残疾人证且享受低保的残疾人。",
                    content_text="110元/人/月",
                    status="PUBLISHED",
                )
            )
            db.add(
                PolicySourceRef(
                    source_ref_id="S_DIS",
                    file_id="F1",
                    locator_json={},
                    natural_summary="困难残疾人生活补贴",
                )
            )
            db.add(PolicyMeasureSource(version_id="V_DIS", source_ref_id="S_DIS"))
            db.add(
                PolicyRuleVersion(
                    rule_version_id="R_DIS",
                    version_id="V_DIS",
                    status="PENDING_REVIEW",
                    rule_json={
                        "approval_state": "PENDING_REVIEW",
                        "source_blockers": ["陈旧阻塞提示"],
                    },
                )
            )
            await db.commit()

            # 1) 校正标题并签发
            res1 = await update_review_item(
                "V_TRAIN",
                ReviewUpdateRequest(
                    rule_version_id="R_TRAIN",
                    title="就业技能培训补贴标准",
                    action="APPROVE_PUBLISH",
                ),
                db,
            )
            assert res1["ok"] is True and res1["status"] == "APPROVED"
            m_train = await db.get(PolicyMeasure, "M_TRAIN")
            ch_train = await db.get(PolicyChunk, "C_TRAIN")
            r_train = await db.get(PolicyRuleVersion, "R_TRAIN")
            assert m_train.canonical_name == "就业技能培训补贴标准"
            assert "就业技能培训补贴标准" in ch_train.content
            assert r_train.status == "APPROVED"
            assert "source_blockers" not in (r_train.rule_json or {})

            # 2) 清除陈旧阻塞直接签发
            res2 = await update_review_item(
                "V_DIS",
                ReviewUpdateRequest(rule_version_id="R_DIS", action="APPROVE_PUBLISH"),
                db,
            )
            assert res2["ok"] is True and res2["status"] == "APPROVED"
            r_dis = await db.get(PolicyRuleVersion, "R_DIS")
            assert r_dis.status == "APPROVED"
            assert "source_blockers" not in (r_dis.rule_json or {})

    asyncio.run(_run())
