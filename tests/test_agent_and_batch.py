import asyncio
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.api.v1 import endpoints
from app.domain.conversation.context_manager import ContextBudgetManager
from app.domain.conversation.extractor import HouseholdFactExtractor
from app.domain.conversation.fact_admission import admit_household_facts
from app.domain.conversation.household_validator import (
    RESULT_CODE_INVALID_BATCH,
    RESULT_CODE_INVALID_HOUSEHOLD,
    RESULT_CODE_OK,
    validate_recommendation_input,
)
from app.infrastructure.db.models import (
    Base,
    Conversation,
    ConversationMessage,
    MatchTask,
    ModelProfile,
    PolicyDocument,
    PolicyFile,
    PolicyMeasure,
    PolicyMeasureSource,
    PolicyMeasureVersion,
    PolicyRuleVersion,
    PolicySourceRef,
    SessionFamilyState,
)
from app.infrastructure.db.session import SyncToAsyncSessionAdapter, get_db
from app.main import app


def _make_test_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    return engine, factory


async def _seed_sample_catalog(db):
    for obj in [
        ModelProfile(
            profile_id="MP_CHAT_TEST",
            role="chat",
            model_name="offline-test",
            endpoint_url="",
            api_key_masked="",
            capability_json={"context_limit": 32768, "max_output_tokens": 2048, "compression_threshold": 75, "active": True},
            status="STANDBY_FALLBACK",
        ),
        ModelProfile(
            profile_id="MP_EMB_TEST",
            role="embedding",
            model_name="offline-emb",
            endpoint_url="",
            api_key_masked="",
            capability_json={"dimensions": 2560, "active": True},
            status="STANDBY_FALLBACK",
        ),
        ModelProfile(
            profile_id="MP_RERANK_TEST",
            role="reranker",
            model_name="offline-rerank",
            endpoint_url="",
            api_key_masked="",
            capability_json={"max_batch": 10, "timeout_sec": 3, "active": True},
            status="STANDBY_FALLBACK",
        ),
        ModelProfile(
            profile_id="MP_MEM_TEST",
            role="memory",
            model_name="ContextBudgetManager-V1",
            endpoint_url="",
            api_key_masked="",
            capability_json={"context_limit": 32768, "max_output_tokens": 2048, "safety_margin": 1024, "compression_threshold": 75},
            status="READY",
        ),
    ]:
        db.add(obj)

    pf = PolicyFile(
        file_id="PF_TEST_01",
        sha256="hash_test_01",
        name="测试帮扶政策库.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        object_key="/tmp/test.xlsx",
        size=1024,
        file_role="PRIMARY",
    )
    pd_doc = PolicyDocument(
        document_id="DOC_TEST_01",
        file_id="PF_TEST_01",
        title="江西省帮扶政策汇总",
        doc_no="赣扶字〔2025〕18号",
        issuer="江西省农业农村厅",
    )
    db.add(pf)
    db.add(pd_doc)

    measures = [
        {
            "measure_id": "PM_TEST_EDU",
            "version_id": "PMV_TEST_EDU",
            "rule_id": "PRV_TEST_EDU",
            "src_id": "SRC_TEST_EDU",
            "title": "雨露计划高等教育阶段职业教育补助",
            "cat1": "义务教育保障",
            "cat2": "高等教育资助",
            "region": "江西省",
            "attr": "倾斜性政策",
            "target": "脱贫户、防止返贫监测对象家庭中就读中等职业教育或高等职业教育子女",
            "cond": "属于脱贫户/脱贫人口或监测对象，且家庭中有在校高职/中职学生",
            "amount": "每生每年补助3000元",
            "workflow": "学生本人通过全国防返贫监测信息系统或向村委会提交学籍证明与身份证复印件，经乡镇初审、县农业农村部门复核后直补到户。",
            "dept": "县农业农村局、县教体局",
            "phone": "0799-7221000",
            "rule": {
                "eligibility": {
                    "all": [
                        {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                        {"field": "person.is_student", "op": "EQ", "value": True},
                    ]
                }
            },
        },
        {
            "measure_id": "PM_TEST_MED",
            "version_id": "PMV_TEST_MED",
            "rule_id": "PRV_TEST_MED",
            "src_id": "SRC_TEST_MED",
            "title": "农村低保对象慢性病门诊医疗救助",
            "cat1": "健康帮扶",
            "cat2": "医疗救助",
            "region": "莲花县",
            "attr": "倾斜性政策",
            "target": "莲花县农村低保对象中患慢性病人员",
            "cond": "家庭成员属于低保对象且患有需长期治疗的慢性病",
            "amount": "政策范围内个人自付部分按70%比例救助",
            "workflow": "持定点医院诊断证明、低保证和医保结算单到户籍所在地乡镇便民服务中心窗口登记。",
            "dept": "莲花县医保局",
            "phone": "0799-7218899",
            "rule": {
                "eligibility": {
                    "all": [
                        {"field": "family.region", "op": "REGION_APPLIES", "value": ["莲花县"]},
                        {"field": "family.identities", "op": "IN", "value": ["低保对象"]},
                    ]
                }
            },
        },
    ]

    for row_idx, item in enumerate(measures, start=2):
        db.add(
            PolicyMeasure(
                measure_id=item["measure_id"],
                canonical_name=item["title"],
                category_1=item["cat1"],
                category_2=item["cat2"],
                policy_attribute=item["attr"],
            )
        )
        db.add(
            PolicyMeasureVersion(
                version_id=item["version_id"],
                measure_id=item["measure_id"],
                applicable_regions=[item["region"]],
                region_text=item["region"],
                target_groups_text=item["target"],
                conditions_text=item["cond"],
                content_text=f"{item['title']}：{item['cond']}，{item['amount']}",
                amount_spec={"standard_value": item["amount"], "display_text": item["amount"]},
                workflow_spec={
                    "application_workflow": item["workflow"],
                    "implement_department": item["dept"],
                    "contact_phone": item["phone"],
                },
                status="PUBLISHED",
            )
        )
        db.add(
            PolicyRuleVersion(
                rule_version_id=item["rule_id"],
                version_id=item["version_id"],
                rule_json=item["rule"],
                status="APPROVED",
                review_note="test approved",
            )
        )
        db.add(
            PolicySourceRef(
                source_ref_id=item["src_id"],
                file_id="PF_TEST_01",
                locator_json={"sheet": "Sheet1", "row_index": row_idx},
                natural_summary=f"工作表 Sheet1 第 {row_idx} 行：{item['title']}",
                business_fields_json={"政策名称": item["title"], "地区": item["region"]},
                raw_all_fields_json={"政策名称": item["title"], "地区": item["region"]},
            )
        )
        db.add(
            PolicyMeasureSource(
                version_id=item["version_id"],
                document_id="DOC_TEST_01",
                source_ref_id=item["src_id"],
            )
        )
    await db.commit()


def test_household_validator_rejects_unstructured_and_accepts_household():
    bad = "今天天气真好，想顺便随便聊聊天"
    bad_facts = HouseholdFactExtractor.extract_facts_from_segment(bad)
    bad_elig, _, _ = admit_household_facts(bad_facts["raw_history"])
    res_bad = validate_recommendation_input(
        raw_text=bad,
        extracted_facts=bad_facts,
        eligibility_facts=bad_elig,
        intent="NEW_SINGLE_FAMILY",
        has_existing_families=False,
    )
    assert res_bad["valid"] is False
    assert res_bad["code"] == RESULT_CODE_INVALID_HOUSEHOLD
    assert res_bad["error_code"] == "INVALID_HOUSEHOLD_INPUT"

    good = "莲花县脱贫户，家里有人生病住院，还有一名高职在读学生"
    good_facts = HouseholdFactExtractor.extract_facts_from_segment(good)
    good_elig, _, _ = admit_household_facts(good_facts["raw_history"])
    res_good = validate_recommendation_input(
        raw_text=good,
        extracted_facts=good_facts,
        eligibility_facts=good_elig,
        intent="NEW_SINGLE_FAMILY",
        has_existing_families=False,
    )
    assert res_good["valid"] is True
    assert res_good["code"] == RESULT_CODE_OK


def test_recommend_invalid_input_returns_4001_empty_table_and_valid_succeeds():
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
                patch("app.infrastructure.models.gateway.ModelGateway.chat_complete", new=AsyncMock(return_value=None)),
                patch("app.infrastructure.models.gateway.ModelGateway.embed_query", new=AsyncMock(return_value=None)),
                patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", new=AsyncMock(return_value=(None, "HYBRID_RRF_FALLBACK"))),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    conv = (await client.post("/api/v1/conversations", json={"mode": "recommend"})).json()
                    assert conv["session_id"].startswith("SES_")

                    bad_resp = (
                        await client.post(
                            f"/api/v1/conversations/{conv['session_id']}/messages",
                            json={"text": "帮我讲个笑话或者推荐一部电影"},
                        )
                    ).json()
                    assert bad_resp["result_code"] == RESULT_CODE_INVALID_HOUSEHOLD
                    assert bad_resp["error_code"] == "INVALID_HOUSEHOLD_INPUT"
                    assert bad_resp["message_type"] == "REQUEST_MISSING_FACTS"
                    assert bad_resp["family_groups"] == []
                    assert "家庭用户信息" in bad_resp["text"]

                    good_resp = (
                        await client.post(
                            f"/api/v1/conversations/{conv['session_id']}/messages",
                            json={"text": "家在莲花县，是低保户，患有慢性病长期看病"},
                        )
                    ).json()
                    assert good_resp["result_code"] == RESULT_CODE_OK
                    assert good_resp["message_type"] == "POLICY_RECOMMENDATIONS"
                    assert len(good_resp["family_groups"]) == 1
                    group = good_resp["family_groups"][0]
                    assert any(item["measure_id"] == "PM_TEST_MED" for item in group["items"])
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_batch_recommendations_endpoint_stateless_and_returns_empty_for_invalid():
    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_sample_catalog(seed_db)

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        app.dependency_overrides[get_db] = override_get_db
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                empty_batch = (
                    await client.post("/api/v1/recommendations/batch", json={"families": []})
                ).json()
                assert empty_batch["code"] == RESULT_CODE_INVALID_BATCH
                assert empty_batch["results"] == []

                batch_resp = (
                    await client.post(
                        "/api/v1/recommendations/batch",
                        json={
                            "request_id": "BATCH_UNIT_01",
                            "families": [
                                {
                                    "family_id": "FAM_001",
                                    "family_name": "张三户",
                                    "region": "莲花县",
                                    "identities": ["脱贫户/脱贫人口"],
                                    "has_student": True,
                                    "need_categories": ["义务教育保障"],
                                },
                                {
                                    "family_id": "FAM_002",
                                    "family_name": "噪音数据户",
                                    "raw_text": "你好，请问今天周几",
                                },
                                {
                                    "family_id": "FAM_003",
                                    "raw_text": "家在莲花县，是低保户，家中患有慢性病",
                                },
                            ],
                        },
                    )
                ).json()

                assert batch_resp["code"] == RESULT_CODE_OK
                assert batch_resp["total_families"] == 3
                assert batch_resp["matched_families"] == 2
                assert batch_resp["invalid_families"] == 1
                assert batch_resp["memory_released"] is True

                by_id = {row["family_id"]: row for row in batch_resp["results"]}
                assert by_id["FAM_001"]["status_code"] == RESULT_CODE_OK
                assert any(i["measure_id"] == "PM_TEST_EDU" for i in by_id["FAM_001"]["items"])
                assert by_id["FAM_002"]["status_code"] == RESULT_CODE_INVALID_HOUSEHOLD
                assert by_id["FAM_002"]["items"] == []
                assert by_id["FAM_002"]["policy_leads"] == []
                assert by_id["FAM_003"]["status_code"] == RESULT_CODE_OK
                assert any(i["measure_id"] == "PM_TEST_MED" for i in by_id["FAM_003"]["items"])

            async with SyncToAsyncSessionAdapter(factory()) as check_db:
                conv_cnt = (await check_db.execute(select(func.count(Conversation.session_id)))).scalar()
                snap_cnt = (await check_db.execute(select(func.count(SessionFamilyState.snapshot_id)))).scalar()
                assert conv_cnt == 0
                assert snap_cnt == 0
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_context_manager_physically_evicts_old_memory_and_expired_sessions():
    async def scenario():
        engine, factory = _make_test_db()
        try:
            async with SyncToAsyncSessionAdapter(factory()) as db:
                await _seed_sample_catalog(db)

                active_conv = Conversation(
                    session_id="SES_ACTIVE_MEM",
                    title="高压会话记忆淘汰测试",
                    summary_text="testing",
                    token_used=28500,
                    compress_count=0,
                    updated_at=datetime.now(timezone.utc),
                )
                expired_conv = Conversation(
                    session_id="SES_EXPIRED_OLD",
                    title="很久以前未使用的会话",
                    summary_text="stale",
                    token_used=12000,
                    compress_count=0,
                    updated_at=datetime.now(timezone.utc) - timedelta(hours=120),
                )
                db.add(active_conv)
                db.add(expired_conv)

                base_time = datetime.now(timezone.utc) - timedelta(minutes=20)
                for idx in range(14):
                    db.add(
                        ConversationMessage(
                            message_id=f"MSG_ACTIVE_{idx}",
                            session_id="SES_ACTIVE_MEM",
                            role="user" if idx % 2 == 0 else "assistant",
                            message_type="TEXT",
                            text=f"第 {idx} 轮历史测试消息内容，包含大量冗长的对话记忆数据" * 8,
                            created_at=base_time + timedelta(seconds=idx),
                        )
                    )
                for idx in range(3):
                    db.add(
                        SessionFamilyState(
                            snapshot_id=f"FS_OLD_{idx}",
                            session_id="SES_ACTIVE_MEM",
                            family_ref_id="F01",
                            family_display_name="当前家庭",
                            facts_json={"summary_text": f"历史版本{idx}"},
                            version=idx + 1,
                            is_current=False,
                        )
                    )
                db.add(
                    SessionFamilyState(
                        snapshot_id="FS_CUR_1",
                        session_id="SES_ACTIVE_MEM",
                        family_ref_id="F01",
                        family_display_name="当前家庭",
                        facts_json={"summary_text": "当前生效家庭事实：莲花县低保户"},
                        version=4,
                        is_current=True,
                    )
                )
                for idx in range(5):
                    db.add(
                        MatchTask(
                            task_id=f"MT_{idx}",
                            session_id="SES_ACTIVE_MEM",
                            request_id=f"R_{idx}",
                            assessment_date="2026-11-13",
                            catalog_revision=1,
                            reranker_mode="HYBRID_RRF_FALLBACK",
                            state="COMPLETED",
                            result_json={"ok": True, "idx": idx},
                            created_at=base_time + timedelta(seconds=idx),
                        )
                    )
                db.add(
                    ConversationMessage(
                        message_id="MSG_EXP_1",
                        session_id="SES_EXPIRED_OLD",
                        role="user",
                        message_type="TEXT",
                        text="过期消息",
                    )
                )
                await db.commit()

                ctx = await ContextBudgetManager.compute_and_maybe_compress(
                    db, active_conv, "", force=True
                )
                evicted_sess = await ContextBudgetManager.evict_stale_sessions(db)
                await db.commit()

                assert ctx["summary_status"] == "COMPRESSED"
                assert ctx["evicted_messages"] == 14 - ContextBudgetManager.RETAIN_RECENT_ON_FORCE
                assert ctx["evicted_snapshots"] == 3
                assert ctx["evicted_tasks"] == 5 - ContextBudgetManager.RETAIN_MAX_MATCH_TASKS
                assert active_conv.token_used < 28500
                assert evicted_sess == 1

                msg_rem = (
                    await db.execute(
                        select(func.count(ConversationMessage.message_id)).where(
                            ConversationMessage.session_id == "SES_ACTIVE_MEM"
                        )
                    )
                ).scalar()
                cur_snaps = (
                    await db.execute(
                        select(SessionFamilyState).where(
                            SessionFamilyState.session_id == "SES_ACTIVE_MEM"
                        )
                    )
                ).scalars().all()
                task_rem = (
                    await db.execute(
                        select(func.count(MatchTask.task_id)).where(
                            MatchTask.session_id == "SES_ACTIVE_MEM"
                        )
                    )
                ).scalar()
                exp_rem = (
                    await db.execute(
                        select(func.count(Conversation.session_id)).where(
                            Conversation.session_id == "SES_EXPIRED_OLD"
                        )
                    )
                ).scalar()

                assert msg_rem == ContextBudgetManager.RETAIN_RECENT_ON_FORCE
                assert len(cur_snaps) == 1 and cur_snaps[0].is_current is True
                assert task_rem == ContextBudgetManager.RETAIN_MAX_MATCH_TASKS
                assert exp_rem == 0
        finally:
            engine.dispose()

    asyncio.run(scenario())


def test_agent_full_db_query_ordinal_followup_and_household_advice():
    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_sample_catalog(seed_db)

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        async def grounded_chat(db, *, messages, **kwargs):
            prompt = messages[-1]["content"]
            user_q = prompt.split("<database_evidence>", 1)[0]
            if "一共" in user_q or "多少条" in user_q:
                return "当前政策库共收录2条帮扶措施。"
            if "第一条" in user_q:
                return "请向县农业农村局咨询办理，联系电话 0799-7221000。"
            if "雨露计划" in user_q:
                return "雨露计划高等教育阶段职业教育补助标准为每生每年补助3000元。"
            return None

        app.dependency_overrides[get_db] = override_get_db
        try:
            with (
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages", side_effect=grounded_chat),
                patch("app.infrastructure.models.gateway.ModelGateway.chat_complete", new=AsyncMock(return_value=None)),
                patch("app.infrastructure.models.gateway.ModelGateway.embed_query", new=AsyncMock(return_value=None)),
                patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", new=AsyncMock(return_value=(None, "HYBRID_RRF_FALLBACK"))),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    conv = (await client.post("/api/v1/conversations", json={"mode": "agent"})).json()
                    session_id = conv["session_id"]
                    assert session_id.startswith("AGT_")
                    assert conv["mode"] == "agent"
                    assert conv["agent_identity"]["name"] == "知策政策顾问智能体"

                    # 1. 全库知识概览查询
                    t1 = (
                        await client.post(
                            f"/api/v1/agent/conversations/{session_id}/messages",
                            json={"text": "目前数据库里一共有多少条政策？覆盖哪些类别和地区？"},
                        )
                    ).json()
                    assert "get_catalog_overview" in t1["structured_payload"]["tools_used"]
                    assert "2" in t1["text"]

                    # 2. 按主题全库检索
                    t2 = (
                        await client.post(
                            f"/api/v1/agent/conversations/{session_id}/messages",
                            json={"text": "帮我查一下雨露计划高等教育补助政策，标准是多少？"},
                        )
                    ).json()
                    assert "search_all_policies" in t2["structured_payload"]["tools_used"]
                    assert any(c["measure_id"] == "PM_TEST_EDU" for c in t2["structured_payload"]["cited_policies"])
                    assert "3000" in t2["text"] or "雨露计划" in t2["text"]

                    # 3. 连续追问（上下文序数指代解析）
                    t3 = (
                        await client.post(
                            f"/api/v1/agent/conversations/{session_id}/messages",
                            json={"text": "第一条怎么申请？要找哪个部门、电话多少？"},
                        )
                    ).json()
                    assert "get_policy_detail_by_ref" in t3["structured_payload"]["tools_used"]
                    assert "0799-7221000" in t3["text"]
                    assert "县农业农村局" in t3["text"]

                    # 4. 结合自身家庭情况询问建议 + 帮扶推荐联动
                    t4 = (
                        await client.post(
                            f"/api/v1/agent/conversations/{session_id}/messages",
                            json={"text": "家在莲花县，是低保户，老人患有慢性病常看病，能享受到什么帮扶政策、给点建议？"},
                        )
                    ).json()
                    assert "evaluate_household_aid" in t4["structured_payload"]["tools_used"]
                    assert len(t4["family_groups"]) == 1
                    assert any(
                        item["measure_id"] == "PM_TEST_MED"
                        for item in t4["family_groups"][0]["items"]
                    )
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_agent_policy_topic_questions_do_not_emit_recommendation_table():
    """General policy questions that merely mention aid categories must not
    produce a household recommendation table (智能帮扶计划推荐表)."""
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
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages", new=AsyncMock(return_value=None)),
                patch("app.infrastructure.models.gateway.ModelGateway.chat_complete", new=AsyncMock(return_value=None)),
                patch("app.infrastructure.models.gateway.ModelGateway.embed_query", new=AsyncMock(return_value=None)),
                patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", new=AsyncMock(return_value=(None, "HYBRID_RRF_FALLBACK"))),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    conv = (await client.post("/api/v1/conversations", json={"mode": "agent"})).json()
                    session_id = conv["session_id"]

                    general_questions = [
                        "低保和特困人员救助供养怎么申请，需要什么材料、找哪个部门办理？",
                        "什么是低保？",
                        "残疾人补贴政策有哪些？",
                        "脱贫户和监测对象有什么区别？",
                    ]
                    for question in general_questions:
                        res = (
                            await client.post(
                                f"/api/v1/agent/conversations/{session_id}/messages",
                                json={"text": question},
                            )
                        ).json()
                        assert res["message_type"] == "TEXT", question
                        assert res["family_groups"] == [], question
                        assert res["structured_payload"]["family_groups"] == [], question
                        assert "evaluate_household_aid" not in res["structured_payload"]["tools_used"], question
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_purge_stale_agent_recommendations_keeps_genuine_and_clears_false():
    from app.infrastructure.db.session import _purge_stale_agent_recommendations

    async def scenario():
        engine, factory = _make_test_db()
        try:
            async with SyncToAsyncSessionAdapter(factory()) as db:
                # 历史误报：纯政策提问却落库为推荐表
                db.add(Conversation(
                    session_id="AGT_OLD_FALSE", title="旧会话",
                    model_profile_version="AGENT_V1", updated_at=datetime.now(timezone.utc),
                ))
                db.add(ConversationMessage(
                    message_id="MSG_OLD_FALSE_U", session_id="AGT_OLD_FALSE", role="user",
                    message_type="TEXT", text="什么是低保？",
                ))
                db.add(ConversationMessage(
                    message_id="MSG_OLD_FALSE_A", session_id="AGT_OLD_FALSE", role="assistant",
                    message_type="POLICY_RECOMMENDATIONS", text="低保政策介绍",
                    structured_payload={"family_groups": [{"family_ref_id": "F01", "items": []}],
                                        "match_task_id": "MT_FALSE"},
                ))
                db.add(MatchTask(
                    task_id="MT_FALSE", session_id="AGT_OLD_FALSE", request_id="R1",
                    assessment_date="2026-01-01", catalog_revision=1,
                    reranker_mode="HYBRID_RRF_FALLBACK", state="COMPLETED", result_json={},
                ))
                # 真实推荐：确实带家庭描述的提问
                db.add(Conversation(
                    session_id="AGT_GENUINE", title="真实会话",
                    model_profile_version="AGENT_V1", updated_at=datetime.now(timezone.utc),
                ))
                db.add(ConversationMessage(
                    message_id="MSG_GEN_U", session_id="AGT_GENUINE", role="user",
                    message_type="TEXT", text="家在莲花县，是低保户，老人患有慢性病常看病，能享受到什么帮扶政策？",
                ))
                db.add(ConversationMessage(
                    message_id="MSG_GEN_A", session_id="AGT_GENUINE", role="assistant",
                    message_type="POLICY_RECOMMENDATIONS", text="已为您匹配",
                    structured_payload={"family_groups": [{"family_ref_id": "F01", "items": []}],
                                        "match_task_id": "MT_GENUINE"},
                ))
                db.add(MatchTask(
                    task_id="MT_GENUINE", session_id="AGT_GENUINE", request_id="R2",
                    assessment_date="2026-01-01", catalog_revision=1,
                    reranker_mode="HYBRID_RRF_FALLBACK", state="COMPLETED", result_json={},
                ))
                await db.commit()

            # 让清理函数使用同一个测试库
            from app.infrastructure.db import session as db_session
            original = db_session.AsyncSessionLocal
            db_session.AsyncSessionLocal = lambda: SyncToAsyncSessionAdapter(factory())
            try:
                await _purge_stale_agent_recommendations()
            finally:
                db_session.AsyncSessionLocal = original

            async with SyncToAsyncSessionAdapter(factory()) as check:
                false_msg = (await check.execute(
                    select(ConversationMessage).where(ConversationMessage.message_id == "MSG_OLD_FALSE_A")
                )).scalar_one()
                assert false_msg.message_type == "TEXT"
                assert false_msg.structured_payload.get("family_groups") is None

                genuine_msg = (await check.execute(
                    select(ConversationMessage).where(ConversationMessage.message_id == "MSG_GEN_A")
                )).scalar_one()
                assert genuine_msg.message_type == "POLICY_RECOMMENDATIONS"
                assert len(genuine_msg.structured_payload["family_groups"]) == 1

                task_ids = {t.task_id for t in (await check.execute(select(MatchTask))).scalars().all()}
                assert "MT_FALSE" not in task_ids
                assert "MT_GENUINE" in task_ids
        finally:
            engine.dispose()

    asyncio.run(scenario())


def test_batch_external_lianhua_report_returns_clean_recommendation_table():
    real_report = """一、家庭基本情况：
萍乡市莲花县荷塘乡双岭村村民，1 人。
刘某，户主，60 岁，患慢性肾衰竭，每周要往返医院透析 2-3 次，身体极度虚弱，完全无法劳作，行动不便，身边无直系亲属照料，日常起居、就医都依靠邻里临时帮扶，年度后续医疗费用 7100 元 / 年，无劳动力，未就业。
二、“三保障” 和饮水安全：
1. 义务教育：不存在义务教育阶段失学或辍学学生。
2. 住房保障：住房类型为自建房，房屋狭小简陋，采光差，屋内设施破旧。
3. 基本医疗：整户共 1 人，其中 1 人已参加城乡居民医疗保险（含职工医保），0 人未参加城乡居民医疗保险（含职工医保）。
4. 安全饮水：饮水取水方式为：山泉水，水质达标，不存在饮水安全问题。
三、家庭收入和刚性支出：
家庭年收入 14853.62 元，家庭人均收入 14853.62 元。具体组成：
1. 工资性收入：总收入 0.00 元。
2. 生产经营性收入：总收入 3600 元，总支出 2000 元，净收入 1600 元。
3. 转移性收入：总收入 13253.62 元，其中：养老金或离退休金 4843.62 元；其他转移性收入 210 元；其他转移性收入 290 元；其他转移性收入 330 元；低保金 7580 元。
4. 财产性收入：总收入 0 元。
5. 刚性支出：总金额 7100.00 元，其中：医疗 7100 元。
四、突出困难和自主应对能力：
家庭突出困难为因病，孤身一人无亲人照看，收入来源单一微薄，透析治疗费用高，病情随时可能加重，一旦突发状况无人照料，没有兜底依靠；有自主应对能力，家庭成员中无公职人员，无商品房或门面，未持有汽车，存款金额范围为 0-5（含）万元，非共同生活法定赡养义务人有赡养能力，其他自主应对能力相关情况为无。"""

    admitted, _, _ = admit_household_facts([real_report])
    assert admitted["region"] == "莲花县"
    assert admitted["identities"] == ["低保对象"]
    assert admitted["poverty_causes"] == ["因病"]
    assert admitted["annual_household_income"] == "14853.62"
    assert admitted["rigid_expenses"] == "7100.00"

    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_sample_catalog(seed_db)

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        app.dependency_overrides[get_db] = override_get_db
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = (
                    await client.post(
                        "/api/v1/recommendations/batch",
                        json={
                            "request_id": "EXT_LIANHUA_01",
                            "include_unverified_leads": False,
                            "families": [
                                {
                                    "family_id": "EXT_LH_LIU_001",
                                    "family_name": "莲花县刘某户",
                                    "household_info": real_report,
                                },
                                {
                                    "family_id": "EXT_INVALID_002",
                                    "household_info": "测试无家庭特征占位文本",
                                },
                            ],
                        },
                    )
                ).json()

                assert resp["code"] == RESULT_CODE_OK
                assert resp["matched_families"] == 1
                assert resp["invalid_families"] == 1
                assert resp["memory_released"] is True

                by_id = {row["family_id"]: row for row in resp["results"]}
                valid_row = by_id["EXT_LH_LIU_001"]
                assert valid_row["status_code"] == RESULT_CODE_OK
                assert "14853.62" in valid_row["extracted_facts_summary"]
                assert "7100.00" in valid_row["extracted_facts_summary"]
                assert valid_row["attribution"] and "莲花县" in valid_row["attribution"]
                assert len(valid_row["recommendation_table"]) >= 1
                med_rows = [
                    r for r in valid_row["recommendation_table"] if r["measure_id"] == "PM_TEST_MED"
                ]
                assert med_rows and med_rows[0]["implement_department"] == "莲花县医保局"
                assert med_rows[0]["seq"] >= 1

                bad_row = by_id["EXT_INVALID_002"]
                assert bad_row["status_code"] == RESULT_CODE_INVALID_HOUSEHOLD
                assert bad_row["recommendation_table"] == []
                assert bad_row["items"] == []
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_batch_multi_household_text_auto_splits_and_assigns_family_ids():
    mixed_text = """家庭编号：CUSTOM_LH_001
一、家庭基本情况：
萍乡市莲花县荷塘乡双岭村村民，1 人。
刘某，户主，60 岁，患慢性肾衰竭，年度后续医疗费用 7100 元 / 年，无劳动力。
二、“三保障” 和饮水安全：
1. 义务教育：不存在义务教育阶段失学或辍学学生。
2. 住房保障：住房类型为自建房。
3. 基本医疗：整户共 1 人，1 人已参保。
4. 安全饮水：水质达标。
三、家庭收入和刚性支出：
家庭年收入 14853.62 元，低保金 7580 元。刚性支出 7100.00 元。
四、突出困难和自主应对能力：
家庭突出困难为因病。

---
家在莲花县，是脱贫户，家里一名孩子在读高中。

---
家庭编号：CUSTOM_NOISE_003
今天天气真好，给我讲个笑话吧。"""

    two_reports_without_dividers = """一、家庭基本情况：
家在莲花县，是低保户，患有慢性病需要长期住院治疗。
二、“三保障” 和饮水安全：
无失学儿童。

一、家庭基本情况：
家在莲花县，是脱贫户，家里一名孩子在读高中。
二、“三保障” 和饮水安全：
基本医疗已参保。"""

    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_sample_catalog(seed_db)

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        app.dependency_overrides[get_db] = override_get_db
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = (
                    await client.post(
                        "/api/v1/recommendations/batch",
                        json={
                            "request_id": "EXT_MULTI_TEXT_01",
                            "include_unverified_leads": True,
                            "household_info": mixed_text,
                        },
                    )
                ).json()
                assert resp["code"] == RESULT_CODE_OK
                assert resp["total_families"] == 3
                assert resp["matched_families"] == 2
                assert resp["invalid_families"] == 1

                by_id = {r["family_id"]: r for r in resp["results"]}
                assert "CUSTOM_LH_001" in by_id
                assert by_id["CUSTOM_LH_001"]["status_code"] == RESULT_CODE_OK
                assert any(r["measure_id"] == "PM_TEST_MED" for r in by_id["CUSTOM_LH_001"]["items"])

                assert "FAM_AUTO_001" in by_id
                assert by_id["FAM_AUTO_001"]["status_code"] == RESULT_CODE_OK
                assert any(r["measure_id"] == "PM_TEST_EDU" for r in by_id["FAM_AUTO_001"]["items"])

                assert "CUSTOM_NOISE_003" in by_id
                assert by_id["CUSTOM_NOISE_003"]["status_code"] == RESULT_CODE_INVALID_HOUSEHOLD
                assert by_id["CUSTOM_NOISE_003"]["items"] == []
                assert by_id["CUSTOM_NOISE_003"]["recommendation_table"] == []

                # Verify consecutive 4-section style reports without '---' split into 2 auto-IDs
                resp2 = (
                    await client.post(
                        "/api/v1/recommendations/batch",
                        json={"household_info": two_reports_without_dividers},
                    )
                ).json()
                assert resp2["total_families"] == 2
                assert resp2["matched_families"] == 2
                assert [r["family_id"] for r in resp2["results"]] == ["FAM_AUTO_001", "FAM_AUTO_002"]

                # Verify structured families item with omitted family_id gets auto-assigned ID
                resp3 = (
                    await client.post(
                        "/api/v1/recommendations/batch",
                        json={
                            "families": [
                                {
                                    "region": "莲花县",
                                    "identities": ["脱贫户/脱贫人口"],
                                    "has_student": True,
                                    "need_categories": ["义务教育保障"],
                                }
                            ]
                        },
                    )
                ).json()
                assert resp3["total_families"] == 1
                assert resp3["matched_families"] == 1
                assert resp3["results"][0]["family_id"] == "FAM_AUTO_001"
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_agent_ui_cleans_noisy_badges_and_renders_markdown():
    import json
    import shutil
    import subprocess

    repo_root = Path(__file__).resolve().parents[1]
    app_vue = (repo_root / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")
    agent_start = app_vue.index('<section v-if="currentPage === \'agent\'"')
    agent_end = app_vue.index("</section>", agent_start)
    agent_section = app_vue[agent_start:agent_end]

    for forbidden in (
        "知策政策顾问智能体",
        "大模型 + 全库证据对话",
        "全库统计检索",
        "全库政策查询",
    ):
        assert forbidden not in agent_section
    assert 'v-html="renderMarkdown(msg.text)"' in agent_section

    node_bin = shutil.which("node")
    assert node_bin, "Node runtime is required to test frontend/src/utils/markdown.ts"
    md_url = (repo_root / "frontend" / "src" / "utils" / "markdown.ts").as_uri()
    sample_md = """## 政策查询结果
***
###**重点补贴**
- **雨露计划**：每生每年 `3000` 元
* ** 医保救助 **：按规定比例报销

| 政策 | 标准 |
| --- | --- |
| 雨露计划 | 3000元 |

<script>alert(1)</script>"""

    script = f"""
import {{ renderMarkdown }} from {json.dumps(md_url)};
const html = renderMarkdown({json.dumps(sample_md, ensure_ascii=False)});
console.log(html);
"""
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    html = proc.stdout
    assert '<h3 class="md-h md-h2">政策查询结果</h3>' in html
    assert '<hr class="md-hr" />' in html
    assert '<h4 class="md-h md-h3"><strong>重点补贴</strong></h4>' in html
    assert "<strong>雨露计划</strong>" in html
    assert "<strong>医保救助</strong>" in html
    assert '<code class="md-inline-code">3000</code>' in html
    assert '<table class="md-table">' in html
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "##" not in html and "***" not in html


def test_jiangxi_archive_member_extraction_parity_and_no_false_entrepreneurship():
    from app.domain.matching.recommender_service import (
        BatchFamilyInput,
        _build_batch_family_facts,
        _split_external_batch_text,
    )

    archive_text = """南昌市-新建区-象山镇-永丰村
一、家庭基本情况：
永丰村村民，7人。
熊焕银,户主，68岁，健康，弱劳动力或半劳动力，未就业。
李茶香,配偶，65岁，患长期慢性病，弱劳动力或半劳动力，未就业。
熊国华,之子，43岁，患大病，患病名称 恶性肿瘤，弱劳动力或半劳动力，已就业，务工就业渠道为自行外出务工，务工就业地点为省外，已连续务工3个月以上。
陈敏,之儿媳，40岁，健康，普通劳动力，已就业，务工就业渠道为自行外出务工，务工就业地点为省外，已连续务工3个月以上。
熊逸凡,之孙子，13岁，健康，无劳动力，就读公办学校，在读七年级，教育阶段为义务教育阶段，寄宿生，享受教育资助政策，资助金额 1250 元。
熊谟聪,之孙子，10岁，健康，无劳动力，就读公办学校，在读小学四年级，教育阶段为义务教育阶段，非寄宿生。
乐金花,之母，88岁，患长期慢性病，无劳动力，未就业。
二、“三保障”和饮水安全：
1.义务教育：不存在义务教育阶段失学或辍学学生。
2.住房保障：住房类型为自建房，稳固安全。
3.基本医疗：整户共7人，其中7人已参加城乡居民医疗保险（含职工医保），0人未参加城乡居民医疗保险（含职工医保）。
4.安全饮水：自来水，水质达标，不存在饮水安全问题。
三、家庭收入和刚性支出：
家庭总收入：56000元，家庭人均纯收入：8000元。
教育、医疗等刚性支出总金额：24000元。
四、其它需要说明的情况：
户主熊焕银年迈，儿子熊国华患恶性肿瘤治疗支出大。
五、纳入建议：
拟纳入监测户，风险类型为突发严重困难户，纳入原因因病、因学。"""

    # 1. Free-mode splitter must not split region line away from '一、家庭基本情况：'
    segments = _split_external_batch_text(archive_text)
    assert len(segments) == 1

    # 2. Dialogue and batch raw-text extraction must recognize all 7 named members without collision
    admitted, _, questions = admit_household_facts([archive_text])
    assert not questions
    assert admitted["region"] == "新建区" and admitted["town"] == "象山镇"
    assert admitted["household_size"] == 7
    assert admitted["household_jiangxi_hukou"] is True
    assert "监测对象(防止返贫致贫对象)" in admitted["identities"]
    assert set(admitted["poverty_causes"]) >= {"因病", "因学"}
    assert admitted["annual_household_income"] == "56000"
    assert admitted["annual_per_capita_income"] == "8000"
    assert admitted["rigid_expenses"] == "24000"
    assert len(admitted["members"]) == 7

    by_name = {m["role_name"]: m for m in admitted["members"]}
    assert set(by_name) == {
        "熊焕银（户主）",
        "李茶香（配偶）",
        "熊国华（之子）",
        "陈敏（之儿媳）",
        "熊逸凡（之孙子）",
        "熊谟聪（之孙子）",
        "乐金花（之母）",
    }
    assert by_name["熊国华（之子）"]["diagnosis"] == "恶性肿瘤"
    assert by_name["熊国华（之子）"]["out_of_province_work_months"] == 3
    assert by_name["熊国华（之子）"]["confirmed_out_of_province_work"] is True
    assert "劳动能力受限" not in (by_name["熊国华（之子）"].get("medicare_scheme_hint") or "")
    assert by_name["熊逸凡（之孙子）"]["education_stages"] == ["初中"]
    assert by_name["熊逸凡（之孙子）"]["boarding"] is True
    assert by_name["熊谟聪（之孙子）"]["education_stages"] == ["小学"]
    assert by_name["熊谟聪（之孙子）"]["boarding"] is False
    assert all(m.get("medicare_enrolled") is True for m in admitted["members"])

    # 3. Parity between raw-text BatchFamilyInput and structured BatchFamilyInput
    extracted_raw, elig_raw, q_raw, query_raw = _build_batch_family_facts(
        BatchFamilyInput(raw_text=archive_text)
    )
    assert not q_raw
    assert [m["role_name"] for m in elig_raw["members"]] == [m["role_name"] for m in admitted["members"]]
    # 阶段 2 引入 CATEGORY_CAUSE_PRIOR 后，因病/因学还会推导社会帮扶等先验大类，核心五类必须全部包含
    assert set(extracted_raw["need_categories"]) >= {"健康帮扶", "义务教育保障", "其他教育帮扶", "就业帮扶", "综合保障"}
    assert query_raw



