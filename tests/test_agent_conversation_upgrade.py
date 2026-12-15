"""智能对话（PolicyAdvisorAgent）升级单测：覆盖多轮上下文、全库三级检索、防截断、与智能帮扶推荐对齐。"""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.domain.agent.policy_agent import PolicyAdvisorAgent, PolicyKnowledgeTools
from app.infrastructure.db.models import (
    Base,
    ModelProfile,
    PolicyDocument,
    PolicyFile,
    PolicyMeasure,
    PolicyMeasureSource,
    PolicyMeasureVersion,
    PolicyRuleVersion,
    PolicySourceRef,
)
from app.infrastructure.db.session import SyncToAsyncSessionAdapter, get_db
from app.main import app


def _make_test_db():
    """构建独立内存 SQLite 测试库，隔离测试数据。"""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    return engine, factory


async def _seed_rich_catalog(db):
    """写入包含三级分类路径、县级产业与医疗政策的测试政策库。"""
    for obj in [
        ModelProfile(
            profile_id="MP_CHAT_UPG",
            role="chat",
            model_name="offline-test",
            endpoint_url="",
            api_key_masked="",
            capability_json={"context_limit": 32768, "max_output_tokens": 2048, "compression_threshold": 75, "active": True},
            status="STANDBY_FALLBACK",
        ),
        ModelProfile(
            profile_id="MP_EMB_UPG",
            role="embedding",
            model_name="offline-emb",
            endpoint_url="",
            api_key_masked="",
            capability_json={"dimensions": 2560, "active": True},
            status="STANDBY_FALLBACK",
        ),
        ModelProfile(
            profile_id="MP_RERANK_UPG",
            role="reranker",
            model_name="offline-rerank",
            endpoint_url="",
            api_key_masked="",
            capability_json={"max_batch": 10, "timeout_sec": 3, "active": True},
            status="STANDBY_FALLBACK",
        ),
        ModelProfile(
            profile_id="MP_MEM_UPG",
            role="memory",
            model_name="ContextBudgetManager-V1",
            endpoint_url="",
            api_key_masked="",
            capability_json={"context_limit": 32768, "max_output_tokens": 2048, "safety_margin": 1024, "compression_threshold": 75},
            status="READY",
        ),
    ]:
        db.add(obj)

    db.add(
        PolicyFile(
            file_id="PF_UPG_01",
            sha256="hash_upg_01",
            name="泰和县与全省测试政策库.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            object_key="/tmp/upg.xlsx",
            size=2048,
            file_role="PRIMARY",
        )
    )
    db.add(
        PolicyDocument(
            document_id="DOC_UPG_01",
            file_id="PF_UPG_01",
            title="泰和县产业与健康帮扶政策汇编",
            doc_no="泰扶办发〔2026〕6号",
            issuer="泰和县农业农村局",
        )
    )

    measures = [
        {
            "measure_id": "PM_UPG_CAMELIA",
            "version_id": "PMV_UPG_CAMELIA",
            "rule_id": "PRV_UPG_CAMELIA",
            "src_id": "SRC_UPG_CAMELIA",
            "title": "泰和县新造高产油茶产业奖补",
            "cat1": "产业帮扶",
            "cat2": "种植业",
            "cat3": "油茶种植",
            "cat_path": ["产业帮扶", "种植业", "油茶种植"],
            "region": "泰和县",
            "attr": "倾斜性政策",
            "target": "泰和县脱贫户、监测对象家庭自主发展高产油茶种植",
            "cond": "在泰和县连片或自主新造高产油茶并经验收合格",
            "amount": "每亩奖补1000元，户均最高5000元",
            "workflow": "由农户向所在村委会提出申请并提交种植面积证明，乡镇验收公示后报县农业农村局拨付。",
            "dept": "泰和县农业农村局",
            "phone": "0796-5332100",
            "rule": {
                "eligibility": {
                    "all": [
                        {"field": "family.region", "op": "REGION_APPLIES", "value": ["泰和县"]},
                        {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                    ]
                }
            },
        },
        {
            "measure_id": "PM_UPG_CHICKEN",
            "version_id": "PMV_UPG_CHICKEN",
            "rule_id": "PRV_UPG_CHICKEN",
            "src_id": "SRC_UPG_CHICKEN",
            "title": "泰和乌鸡特色养殖到户奖补",
            "cat1": "产业帮扶",
            "cat2": "养殖业",
            "cat3": "家禽养殖",
            "cat_path": ["产业帮扶", "养殖业", "家禽养殖"],
            "region": "泰和县",
            "attr": "倾斜性政策",
            "target": "泰和县脱贫户、监测对象发展泰和乌鸡养殖",
            "cond": "家庭具备劳动力且养殖泰和乌鸡达到50羽以上",
            "amount": "每羽补助20元，每户每年最高3000元",
            "workflow": "向村委会登记养殖规模，经乡镇核验后由县农业农村局直补到户。",
            "dept": "泰和县农业农村局",
            "phone": "0796-5332101",
            "rule": {
                "eligibility": {
                    "all": [
                        {"field": "family.region", "op": "REGION_APPLIES", "value": ["泰和县"]},
                        {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                    ]
                }
            },
        },
        {
            "measure_id": "PM_UPG_MED",
            "version_id": "PMV_UPG_MED",
            "rule_id": "PRV_UPG_MED",
            "src_id": "SRC_UPG_MED",
            "title": "城乡居民低保对象重特大疾病医疗救助",
            "cat1": "健康帮扶",
            "cat2": "医疗救助",
            "cat3": "住院倾斜救助",
            "cat_path": ["健康帮扶", "医疗救助", "住院倾斜救助"],
            "region": "江西省",
            "attr": "倾斜性政策",
            "target": "江西省低保对象、特困人员、监测对象中患大病住院人员",
            "cond": "属于低保对象或监测对象且经基本医保、大病保险报销后政策范围内自付费用较高",
            "amount": "政策范围内自付部分按75%比例救助",
            "workflow": "出院时通过医保“一站式”结算直接减免，特殊情形携结算单至乡镇便民窗口补办。",
            "dept": "县医疗保障局",
            "phone": "0796-5338800",
            "rule": {
                "eligibility": {
                    "all": [
                        {"field": "family.identities", "op": "IN", "value": ["低保对象", "监测对象(防止返贫致贫对象)"]},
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
                category_3=item["cat3"],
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
                dimension_tags={"category_path": item["cat_path"]},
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
                file_id="PF_UPG_01",
                locator_json={"sheet": "Sheet1", "row_index": row_idx},
                natural_summary=f"工作表 Sheet1 第 {row_idx} 行：{item['title']}",
                business_fields_json={"政策名称": item["title"], "地区": item["region"]},
                raw_all_fields_json={"政策名称": item["title"], "地区": item["region"]},
            )
        )
        db.add(
            PolicyMeasureSource(
                version_id=item["version_id"],
                document_id="DOC_UPG_01",
                source_ref_id=item["src_id"],
            )
        )
    await db.commit()


def test_agent_multiturn_context_full_db_and_no_truncation():
    """验证多轮上下文继承、三级分类全库检索以及高 max_tokens 防截断机制。"""
    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_rich_catalog(seed_db)

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        captured_calls: list[dict] = []

        async def capture_chat(db, *, messages, max_tokens=2048, temperature=0.25, timeout_sec=60.0):
            captured_calls.append({
                "messages": messages,
                "max_tokens": max_tokens,
                "timeout_sec": timeout_sec,
            })
            prompt = messages[-1]["content"]
            if "油茶" in prompt and "它怎么申请" not in prompt:
                return "1. **泰和县新造高产油茶产业奖补**：每亩奖补1000元，户均最高5000元。"
            if "它怎么申请" in prompt:
                return "申请需由农户向所在村委会提交种植面积证明，泰和县农业农村局（0796-5332100）复核拨付。"
            if "养殖" in prompt:
                return "1. **泰和乌鸡特色养殖到户奖补**：每羽补助20元，每户每年最高3000元。"
            return "已为您整理相关政策。"

        app.dependency_overrides[get_db] = override_get_db
        try:
            with (
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages", side_effect=capture_chat),
                patch("app.infrastructure.models.gateway.ModelGateway.chat_complete", new=AsyncMock(return_value=None)),
                patch("app.infrastructure.models.gateway.ModelGateway.embed_query", new=AsyncMock(return_value=None)),
                patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", new=AsyncMock(return_value=(None, "HYBRID_RRF_FALLBACK"))),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    conv = (await client.post("/api/v1/conversations", json={"mode": "agent"})).json()
                    sid = conv["session_id"]

                    # 第 1 轮：按三级分类关键词（油茶种植）+ 地区查全库
                    r1 = (
                        await client.post(
                            f"/api/v1/agent/conversations/{sid}/messages",
                            json={"text": "泰和县油茶种植有什么补助政策？"},
                        )
                    ).json()
                    assert any(c["measure_id"] == "PM_UPG_CAMELIA" for c in r1["structured_payload"]["cited_policies"])
                    assert r1["structured_payload"]["cited_policies"][0]["category_path"] == ["产业帮扶", "种植业", "油茶种植"]
                    assert r1["structured_payload"]["scope_stats"]["total_published"] == 3
                    assert captured_calls[0]["max_tokens"] >= 2048
                    assert captured_calls[0]["timeout_sec"] >= 60.0

                    # 第 2 轮：代词追问（未重复县区或政策名），必须联系上下文解析到“油茶奖补”并携带前序对话
                    r2 = (
                        await client.post(
                            f"/api/v1/agent/conversations/{sid}/messages",
                            json={"text": "它怎么申请？需要什么材料和联系电话？"},
                        )
                    ).json()
                    assert "get_policy_detail_by_ref" in r2["structured_payload"]["tools_used"]
                    assert "0796-5332100" in r2["text"]
                    # 检查确实把前序对话（至少 2 条：上轮 user + assistant）传给了大模型
                    assert len(captured_calls[1]["messages"]) >= 4
                    assert "泰和县新造高产油茶产业奖补" in captured_calls[1]["messages"][-1]["content"]

                    # 第 3 轮：省略县区的连续追问，自动继承“泰和县”范围检索养殖政策
                    r3 = (
                        await client.post(
                            f"/api/v1/agent/conversations/{sid}/messages",
                            json={"text": "那还有养殖类的补助吗？"},
                        )
                    ).json()
                    assert r3["structured_payload"]["scope_stats"]["region"] == "泰和县"
                    assert any(c["measure_id"] == "PM_UPG_CHICKEN" for c in r3["structured_payload"]["cited_policies"])
                    assert len(captured_calls[2]["messages"]) >= 6
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_agent_matches_recommend_mode_parity_for_same_household_input():
    """验证在「智能对话」中输入与「智能帮扶推荐」相同的家庭建档文本时，推荐表结果与智能度完全对齐。"""
    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_rich_catalog(seed_db)

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        household_text = (
            "一、家庭基本情况\n"
            "户主：王建国，家庭地址：江西省吉安市泰和县澄江镇，家庭人口3人，低保户，主要致贫原因：因病。\n"
            "二、家庭成员\n"
            "王建国，户主，52岁，健康，普通劳动力；李梅，配偶，49岁，患大病住院医疗费用高。"
        )

        app.dependency_overrides[get_db] = override_get_db
        try:
            with (
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages", new=AsyncMock(return_value="已结合该户情况整理帮扶政策建议。")),
                patch("app.infrastructure.models.gateway.ModelGateway.chat_complete", new=AsyncMock(return_value=None)),
                patch("app.infrastructure.models.gateway.ModelGateway.embed_query", new=AsyncMock(return_value=None)),
                patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", new=AsyncMock(return_value=(None, "HYBRID_RRF_FALLBACK"))),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    rec_conv = (await client.post("/api/v1/conversations", json={"mode": "recommend"})).json()
                    agt_conv = (await client.post("/api/v1/conversations", json={"mode": "agent"})).json()

                    rec_res = (
                        await client.post(
                            f"/api/v1/conversations/{rec_conv['session_id']}/messages",
                            json={"text": household_text},
                        )
                    ).json()
                    agt_res = (
                        await client.post(
                            f"/api/v1/agent/conversations/{agt_conv['session_id']}/messages",
                            json={"text": household_text},
                        )
                    ).json()

                    assert rec_res["message_type"] == "POLICY_RECOMMENDATIONS"
                    assert agt_res["message_type"] == "POLICY_RECOMMENDATIONS"
                    assert "evaluate_household_aid" in agt_res["structured_payload"]["tools_used"]

                    rec_ids = {item["measure_id"] for item in rec_res["family_groups"][0]["items"]}
                    agt_ids = {item["measure_id"] for item in agt_res["family_groups"][0]["items"]}
                    assert rec_ids == agt_ids
                    assert "PM_UPG_MED" in agt_ids
                    assert agt_res["family_groups"][0]["family_display_name"] == rec_res["family_groups"][0]["family_display_name"]
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_format_evidence_never_cuts_mid_line_and_includes_full_items():
    """验证结构化证据编排按行安全收束且包含完整条目与三级路径，不再粗暴切片 JSON。"""
    items = [
        {
            "measure_title": f"测试政策{i}",
            "category_path": ["产业帮扶", "种植业", f"品种{i}"],
            "region_text": "泰和县",
            "beneficiaries": [{"display_label": "整户"}],
            "amount_display": f"{i * 500}元/户",
            "willingness_assisted": (i == 1),
            "matched_reasons": ["属地符合（泰和县）"],
        }
        for i in range(1, 10)
    ]
    out = PolicyAdvisorAgent._format_evidence_for_prompt(
        overview=None,
        scope_stats={"total_published": 9483, "region": "泰和县", "category": "产业帮扶", "scope_count": 42, "region_direct_count": 18, "subcategories": []},
        detail_bundle=None,
        cited_policies=[],
        family_groups=[{
            "family_display_name": "测试户",
            "extracted_facts_summary": "泰和县脱贫户",
            "items": items,
            "policy_leads": [],
            "pending_questions": [],
            "coverage_gaps": [],
        }],
        max_chars=4000,
    )
    assert "9483" in out
    assert "产业帮扶 > 种植业 > 品种9" in out
    assert "[意愿辅助/未来倾向]" in out
    assert "对象:整户" in out
    # 即使紧预算也只按整行边界截断
    tight = PolicyAdvisorAgent._format_evidence_for_prompt(
        overview=None,
        scope_stats=None,
        detail_bundle=None,
        cited_policies=[],
        family_groups=[{"family_display_name": "测试户", "extracted_facts_summary": "x", "items": items, "policy_leads": [], "pending_questions": [], "coverage_gaps": []}],
        max_chars=320,
    )
    assert len(tight) <= 320
    assert not tight.endswith("|")
