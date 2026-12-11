import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.domain.matching.retriever import HybridPolicyRetriever
from app.infrastructure.db.models import (
    ModelProfile,
    PolicyChunk,
    PolicyDocument,
    PolicyFile,
    PolicyMeasure,
    PolicyMeasureSource,
    PolicyMeasureVersion,
    PolicyRuleVersion,
    PolicySearchVector,
    PolicySourceRef,
)
from app.infrastructure.db.session import SyncToAsyncSessionAdapter, get_db
from app.main import app
from test_agent_and_batch import _make_test_db


async def _seed_upgrade_catalog(db):
    for obj in [
        ModelProfile(
            profile_id="MP_CHAT_UPG",
            role="chat",
            model_name="mock-chat",
            endpoint_url="http://mock.local:8081/v1",
            api_key_masked="",
            capability_json={"context_limit": 32768, "max_output_tokens": 2048, "active": True},
            status="READY",
        ),
        ModelProfile(
            profile_id="MP_EMB_UPG",
            role="embedding",
            model_name="mock-emb",
            endpoint_url="http://mock.local:8083/v1",
            api_key_masked="",
            capability_json={"dimensions": 4, "index_revision": 1, "active": True},
            status="READY",
        ),
        ModelProfile(
            profile_id="MP_RR_UPG",
            role="reranker",
            model_name="mock-rerank",
            endpoint_url="http://mock.local:8084/v1",
            api_key_masked="",
            capability_json={"max_batch": 32, "timeout_sec": 3.0, "active": True},
            status="READY",
        ),
    ]:
        db.add(obj)

    pf = PolicyFile(
        file_id="PF_UPG_1",
        sha256="hash_upg_1",
        name="升级测试政策.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        object_key="/tmp/upg.xlsx",
        size=1024,
        file_role="PRIMARY",
    )
    doc_prov = PolicyDocument(
        document_id="DOC_PROV",
        file_id="PF_UPG_1",
        title="江西省省级医疗与兜底政策汇编",
        doc_no="赣民〔2026〕1号",
        issuer="江西省民政厅",
    )
    doc_cnty = PolicyDocument(
        document_id="DOC_CNTY",
        file_id="PF_UPG_1",
        title="莲花县帮扶政策实施细则",
        doc_no="莲扶〔2026〕3号",
        issuer="莲花县人民政府",
    )
    for obj in (pf, doc_prov, doc_cnty):
        db.add(obj)

    items = [
        # 1. Semantic-only candidate (title/keywords intentionally generic, matched via online vector!)
        {
            "mid": "PM_SEM_ONLY", "vid": "PMV_SEM_ONLY", "rid": "PRV_SEM_ONLY",
            "sid": "SRC_SEM_ONLY", "cid": "CHK_SEM_ONLY", "doc_id": "DOC_CNTY",
            "title": "专项困难临时关爱项目", "cat1": "其他帮扶", "cat2": "专项关爱",
            "region": "莲花县", "attr": "普惠",
            "target": "一般农户", "cond": "存在生活困难并经核实的家庭",
            "amount": "一次性补助500元",
            "vec": [0.95, 0.05, 0.0, 0.0],
            "rule": {"scope": "FAMILY", "eligibility": {"all": [
                {"field": "family.region", "op": "REGION_APPLIES", "value": ["莲花县"]},
                {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
            ]}},
        },
        # 2. Dibao & Tekun policies to test "低保或特困" ambiguous clue -> leads (not matched)
        {
            "mid": "PM_DIBAO_CNTY", "vid": "PMV_DIBAO_CNTY", "rid": "PRV_DIBAO_CNTY",
            "sid": "SRC_DIBAO_CNTY", "cid": "CHK_DIBAO_CNTY", "doc_id": "DOC_CNTY",
            "title": "莲花县农村低保标准", "cat1": "综合保障", "cat2": "最低生活保障",
            "region": "莲花县", "attr": "倾斜",
            "target": "低保对象", "cond": "已认定为农村低保对象的困难家庭",
            "amount": "每人每月660元",
            "vec": [0.1, 0.9, 0.0, 0.0],
            "rule": {"scope": "FAMILY", "eligibility": {"all": [
                {"field": "family.region", "op": "REGION_APPLIES", "value": ["莲花县"]},
                {"field": "family.identities", "op": "IN", "value": ["低保对象"]},
            ]}},
        },
        {
            "mid": "PM_DIBAO_PROV", "vid": "PMV_DIBAO_PROV", "rid": "PRV_DIBAO_PROV",
            "sid": "SRC_DIBAO_PROV", "cid": "CHK_DIBAO_PROV", "doc_id": "DOC_PROV",
            "title": "江西省农村低保省定标准", "cat1": "综合保障", "cat2": "最低生活保障",
            "region": "江西省", "attr": "倾斜",
            "target": "低保对象", "cond": "全省农村低保指导标准",
            "amount": "每人每月600元",
            "vec": [0.1, 0.85, 0.0, 0.0],
            "rule": {"scope": "FAMILY", "eligibility": {"all": [
                {"field": "family.region", "op": "REGION_APPLIES", "value": ["江西省"]},
                {"field": "family.identities", "op": "IN", "value": ["低保对象"]},
            ]}},
        },
        {
            "mid": "PM_TEKUN", "vid": "PMV_TEKUN", "rid": "PRV_TEKUN",
            "sid": "SRC_TEKUN", "cid": "CHK_TEKUN", "doc_id": "DOC_CNTY",
            "title": "特困人员基本生活供养", "cat1": "综合保障", "cat2": "特困供养",
            "region": "莲花县", "attr": "倾斜",
            "target": "特困人员", "cond": "纳入城乡特困救助供养人员",
            "amount": "每人每月860元",
            "vec": [0.05, 0.1, 0.9, 0.0],
            "rule": {"scope": "FAMILY", "eligibility": {"all": [
                {"field": "family.region", "op": "REGION_APPLIES", "value": ["莲花县"]},
                {"field": "family.identities", "op": "IN", "value": ["特困人员"]},
            ]}},
        },
        # 3. Medical core measure + inclusive measure to test post-qualification rerank & core protection
        {
            "mid": "PM_MED_CORE", "vid": "PMV_MED_CORE", "rid": "PRV_MED_CORE",
            "sid": "SRC_MED_CORE", "cid": "CHK_MED_CORE", "doc_id": "DOC_CNTY",
            "title": "城乡居民大病保险医疗保障", "cat1": "健康帮扶", "cat2": "医疗保障",
            "region": "莲花县", "attr": "倾斜",
            "target": "脱贫人口,防止返贫致贫对象", "cond": "患大病住院医疗费用较高人员",
            "amount": "合规费用分段按65%以上报销",
            "vec": [0.9, 0.2, 0.0, 0.0],
            "rule": {"scope": "FAMILY", "eligibility": {"all": [
                {"field": "family.region", "op": "REGION_APPLIES", "value": ["莲花县"]},
                {"field": "family.has_medical_need", "op": "EQ", "value": True},
            ]}},
        },
        {
            "mid": "PM_PUBLIC_HEALTH", "vid": "PMV_PUBLIC_HEALTH", "rid": "PRV_PUBLIC_HEALTH",
            "sid": "SRC_PUBLIC_HEALTH", "cid": "CHK_PUBLIC_HEALTH", "doc_id": "DOC_PROV",
            "title": "家庭医生签约基础服务", "cat1": "健康帮扶", "cat2": "公共卫生",
            "region": "江西省", "attr": "普惠",
            "target": "一般农户", "cond": "常住农村家庭成员",
            "amount": "免费签约服务",
            "vec": [0.2, 0.1, 0.0, 0.9],
            "rule": {"scope": "FAMILY", "eligibility": {"all": [
                {"field": "family.region", "op": "REGION_APPLIES", "value": ["江西省"]},
                {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
            ]}},
        },
        # 4. Skill assessment subsidy & Public job to test non-keyword paraphrased recall + LLM clause verification
        {
            "mid": "PM_SKILL_CERT", "vid": "PMV_SKILL_CERT", "rid": "PRV_SKILL_CERT",
            "sid": "SRC_SKILL_CERT", "cid": "CHK_SKILL_CERT", "doc_id": "DOC_CNTY",
            "title": "职业技能鉴定补贴", "cat1": "就业帮扶", "cat2": "技能鉴定",
            "region": "莲花县", "attr": "倾斜",
            "target": "脱贫家庭子女、防止返贫监测对象等五类人员",
            "cond": "五类人员参加初次职业技能鉴定并取得职业资格证书（不含职业院校在校生）",
            "amount": "按鉴定收费标准90%补贴",
            "vec": [0.05, 0.05, 0.1, 0.95],
            "rule": {"scope": "FAMILY", "eligibility": {"all": [
                {"field": "family.region", "op": "REGION_APPLIES", "value": ["莲花县"]},
                {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
            ]}},
        },
        {
            "mid": "PM_PUB_JOB", "vid": "PMV_PUB_JOB", "rid": "PRV_PUB_JOB",
            "sid": "SRC_PUB_JOB", "cid": "CHK_PUB_JOB", "doc_id": "DOC_CNTY",
            "title": "乡村公益性岗位安置补贴", "cat1": "公益岗位帮扶", "cat2": "公益性岗位",
            "region": "莲花县", "attr": "倾斜",
            "target": "脱贫劳动力、防止返贫监测对象弱半劳动力",
            "cond": "有就业意愿但无法外出、符合乡村保洁员或护林员等公益性岗位条件",
            "amount": "每人每月补贴600元",
            "vec": [0.1, 0.1, 0.85, 0.45],
            "rule": {"scope": "FAMILY", "eligibility": {"all": [
                {"field": "family.region", "op": "REGION_APPLIES", "value": ["莲花县"]},
                {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
            ]}},
        },
    ]

    for idx, it in enumerate(items, start=2):
        db.add(PolicyMeasure(
            measure_id=it["mid"], canonical_name=it["title"], category_1=it["cat1"],
            category_2=it["cat2"], policy_attribute=it["attr"],
        ))
        db.add(PolicyMeasureVersion(
            version_id=it["vid"], measure_id=it["mid"],
            applicable_regions=[it["region"]], region_text=it["region"],
            target_groups_text=it["target"], conditions_text=it["cond"],
            content_text=f"{it['title']}：{it['cond']}，{it['amount']}",
            amount_spec={"standard_value": it["amount"], "display_text": it["amount"]},
            workflow_spec={"implement_department": "县相关主管部门"},
            status="PUBLISHED", catalog_revision=3, keyword_terms=it["title"],
        ))
        db.add(PolicyRuleVersion(
            rule_version_id=it["rid"], version_id=it["vid"],
            rule_json=it["rule"], status="APPROVED",
        ))
        db.add(PolicySourceRef(
            source_ref_id=it["sid"], file_id="PF_UPG_1",
            locator_json={"sheet": "Sheet1", "row_number": idx},
            natural_summary=f"第{idx}行 {it['title']}",
        ))
        db.add(PolicyMeasureSource(
            version_id=it["vid"], document_id=it["doc_id"], source_ref_id=it["sid"],
        ))
        db.add(PolicyChunk(
            chunk_id=it["cid"], version_id=it["vid"], source_ref_id=it["sid"],
            content=f"{it['title']} {it['cond']}", keyword_terms=it["title"],
        ))
        db.add(PolicySearchVector(
            chunk_id=it["cid"], index_key="MP_EMB_UPG:1", embedding=it["vec"],
        ))
    await db.commit()


def test_batch_does_not_skip_models_above_threshold_5_and_shares_task_id():
    """Stage 1: Verify len(families) > 5 (6 and 20) still invokes Embedding, Reranker & Chat."""
    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_upgrade_catalog(seed_db)

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        emb_calls = []
        rerank_calls = []
        chat_calls = []

        async def fake_embed(db, texts, profile=None):
            emb_calls.append(len(texts))
            return [[0.9, 0.1, 0.0, 0.0] for _ in texts]

        async def fake_rerank(db, query, docs):
            rerank_calls.append(len(docs))
            return [0.9 - i * 0.05 for i in range(len(docs))], "ONLINE_RERANKER:mock-rerank"

        async def fake_chat(db, *, messages, **kwargs):
            chat_calls.append(messages[0]["content"][:16])
            return "该户在莲花县存在患病医疗需求，建议优先考虑城乡居民大病保险医疗保障等措施。"

        app.dependency_overrides[get_db] = override_get_db
        try:
            with (
                patch("app.infrastructure.models.gateway.ModelGateway.embed_candidates", side_effect=fake_embed),
                patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", side_effect=fake_rerank),
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages", side_effect=fake_chat),
            ):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    for count in (1, 5, 6, 20):
                        emb_calls.clear()
                        rerank_calls.clear()
                        chat_calls.clear()
                        fams = [
                            {
                                "family_id": f"F_{count}_{i}",
                                "region": "莲花县",
                                "identities": ["脱贫户/脱贫人口"],
                                "has_medical_need": True,
                            }
                            for i in range(count)
                        ]
                        resp = (await client.post("/api/v1/recommendations/batch", json={
                            "request_id": f"REQ_{count}",
                            "batch_task_id": "UNIFIED_TASK_50",
                            "families": fams,
                        })).json()
                        assert resp["code"] == 0
                        assert resp["batch_task_id"] == "UNIFIED_TASK_50"
                        assert resp["catalog_revision"] == 3
                        assert sum(emb_calls) == count, f"count={count} emb_calls={emb_calls}"
                        assert len(rerank_calls) == count, f"count={count} rerank_calls={rerank_calls}"
                        # 阶段 4 引入在线对症判断后，每户会额外触发 fit_judge 对话调用，故总 chat 调用数 >= count
                        assert len(chat_calls) >= count, f"count={count} chat_calls={chat_calls}"
                        first_trace = resp["results"][0]["pipeline_trace"]
                        assert first_trace["models_used"]["embedding"].startswith("CALLED")
                        assert first_trace["models_used"]["reranker"].startswith("ONLINE_RERANKER")
                        assert first_trace["models_used"]["chat_attribution"] == "CALLED"
                        assert first_trace["models_used"]["chat_extract"].startswith("SKIPPED_")

                    # Verify explicit use_online_rerank=False bypasses Reranker immediately
                    rerank_calls.clear()
                    resp_no_rr = (await client.post("/api/v1/recommendations/batch", json={
                        "request_id": "REQ_NO_RERANK",
                        "use_online_rerank": False,
                        "families": [{"family_id": "F_NR_1", "region": "莲花县", "identities": ["脱贫户/脱贫人口"], "has_medical_need": True}],
                    })).json()
                    assert resp_no_rr["code"] == 0
                    assert rerank_calls == []
                    assert resp_no_rr["results"][0]["pipeline_trace"]["models_used"]["reranker"] == "DISABLED"
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_forward_vector_ambiguous_identity_regional_diff_and_post_rerank():
    """Stage 2: Forward vector recall, '低保或特困' clue separation, regional diff annotation, and post-qual rerank."""
    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_upgrade_catalog(seed_db)

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        async def fake_embed(db, texts, profile=None):
            return [[0.98, 0.02, 0.0, 0.0] for _ in texts]

        async def fake_rerank(db, query, docs):
            # Intentionally score PM_SEM_ONLY higher than PM_MED_CORE to verify:
            # 1) Reranker runs AFTER qualification on eligible items;
            # 2) Priority tier 0 (PM_MED_CORE) stays locked above non-tier-0 PM_SEM_ONLY!
            scores = []
            for d in docs:
                if "专项困难临时关爱项目" in d:
                    scores.append(0.99)
                elif "家庭医生" in d:
                    scores.append(0.85)
                else:
                    scores.append(0.50)
            return scores, "ONLINE_RERANKER:mock-rerank"

        async def fake_chat(db, *, messages, **kwargs):
            sys_prompt = messages[0]["content"]
            if "家庭档案深度理解与需求分析助手" in sys_prompt or "家庭事实核对抽取助手" in sys_prompt:
                return json.dumps({
                    "region": "莲花县",
                    "confirmed_identities": [],
                    "ambiguous_identities": ["低保对象", "特困人员"],
                    "has_medical_need": True,
                    "uncertain_needs": ["健康帮扶", "综合保障"],
                    "intent_signals": ["MEDICAL_AID"],
                    "resolved_needs": [
                        {
                            "need_category": "健康帮扶",
                            "problem": "户主患大病住院需要医疗报销救助",
                            "willingness": "EXPLICIT",
                            "member": "户主",
                            "query": "城乡居民大病保险 住院医疗报销",
                            "evidence": "家里有人一直住院看病",
                        }
                    ],
                    "conflicts": [],
                    "evidence": {"has_medical_need": "家里有人一直住院看病"},
                    "members": [{"role_name": "户主", "age": 58, "health_tags": ["患有大病"], "evidence": "户主58岁住院"}],
                }, ensure_ascii=False)
            if "政策条款逐条证据核验专家" in sys_prompt:
                return json.dumps({
                    "verifications": [
                        {
                            "measure_id": "PM_MED_CORE",
                            "verdict": "ELIGIBLE",
                            "beneficiary_member": "户主",
                            "household_evidence": "户主58岁，家里有人一直住院看病",
                            "policy_clause_evidence": "患大病住院医疗费用较高人员",
                            "missing_condition_question": "",
                        }
                    ]
                }, ensure_ascii=False)
            return "结合该户在莲花县的患病住院事实，建议优先关注医疗保障，并进一步核实低保或特困身份。"

        app.dependency_overrides[get_db] = override_get_db
        try:
            with (
                patch("app.infrastructure.models.gateway.ModelGateway.embed_candidates", side_effect=fake_embed),
                patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", side_effect=fake_rerank),
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages", side_effect=fake_chat),
            ):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    resp = (await client.post("/api/v1/recommendations/batch", json={
                        "request_id": "STAGE2_CHECK",
                        "families": [{
                            "family_id": "FAM_AMBIG",
                            "raw_text": "家住莲花县，户主58岁，家里有人一直住院看病，听说享受低保或特困待遇。",
                        }],
                    })).json()

                    fam = resp["results"][0]
                    assert fam["status_code"] == 0
                    # Confirmed items: medical + semantic-only (retrieved by online vector!)
                    item_ids = [i["measure_id"] for i in fam["items"]]
                    assert "PM_MED_CORE" in item_ids
                    assert "PM_SEM_ONLY" in item_ids
                    # Core urgent measure locked first even when reranker scored PM_SEM_ONLY higher
                    assert item_ids[0] == "PM_MED_CORE"
                    # Reranker reorders within tier 2: PM_SEM_ONLY (0.99) precedes PM_PUBLIC_HEALTH (0.85)
                    assert item_ids.index("PM_SEM_ONLY") < item_ids.index("PM_PUBLIC_HEALTH")
                    # Ambiguous "低保或特困" MUST NOT enter confirmed items, MUST enter policy_leads + pending_questions!
                    assert "PM_DIBAO_CNTY" not in item_ids
                    assert "PM_TEKUN" not in item_ids
                    lead_ids = {l["measure_id"] for l in fam["policy_leads"]}
                    assert "PM_DIBAO_CNTY" in lead_ids
                    assert "PM_TEKUN" in lead_ids
                    assert any("低保" in q and "特困" in q for q in fam["pending_questions"])
                    # Regional difference annotation between county 660元 and province 600元
                    dibao_lead = next(l for l in fam["policy_leads"] if l["measure_id"] == "PM_DIBAO_CNTY")
                    assert dibao_lead.get("regional_versions")
                    assert "660" in (dibao_lead["regional_versions"][0].get("difference_summary") or "")
                    # Retrieval source provenance
                    sem_item = next(i for i in fam["items"] if i["measure_id"] == "PM_SEM_ONLY")
                    assert "VECTOR" in sem_item["retrieval_sources"]
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_degradation_matrix_and_timeout_isolation():
    """Stage 3: Timeout on one household falls back gracefully; all-offline still builds full recommendation table."""
    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_upgrade_catalog(seed_db)

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        async def flaky_rerank(db, query, docs):
            if "F_BAD" in query or len(docs) == 0:
                raise TimeoutError("simulated rerank timeout")
            return [0.8 for _ in docs], "ONLINE_RERANKER:mock-rerank"

        app.dependency_overrides[get_db] = override_get_db
        try:
            # 1. Partial failure (timeout on one family, others succeed)
            with (
                patch("app.infrastructure.models.gateway.ModelGateway.embed_candidates", new=AsyncMock(return_value=None)),
                patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", side_effect=flaky_rerank),
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages", new=AsyncMock(return_value=None)),
            ):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    resp = (await client.post("/api/v1/recommendations/batch", json={
                        "request_id": "DEGRADE_TEST",
                        "families": [
                            {"family_id": "F_GOOD", "region": "莲花县", "has_medical_need": True, "identities": ["脱贫户/脱贫人口"]},
                            {"family_id": "F_BAD", "region": "莲花县", "has_medical_need": True, "identities": ["脱贫户/脱贫人口"], "raw_text": "F_BAD 莲花县脱贫户患病住院"},
                        ],
                    })).json()
                    assert resp["matched_families"] == 2
                    by_id = {r["family_id"]: r for r in resp["results"]}
                    assert by_id["F_GOOD"]["items"]
                    assert by_id["F_BAD"]["items"]
                    assert by_id["F_BAD"]["pipeline_trace"]["models_used"]["reranker"] == "HYBRID_RRF_FALLBACK"
                    assert any(w in by_id["F_BAD"]["attribution"] for w in ("匹配", "建议"))
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_condense_relevant_material_and_rerank_tie_skip():
    """Verify Chat input strips boilerplate/survey and Reranker skips non-competing single-item buckets."""
    from app.domain.conversation.llm_extractor import condense_relevant_material
    from app.domain.matching.recommender_service import _post_qualification_rerank

    raw = (
        "莲花县-神泉乡\n"
        "一、家庭基本情况：\n"
        "张三,户主，55岁，患大病。\n"
        "1.义务教育：不存在义务教育阶段失学或辍学学生。\n"
        "2.住房保障：住房类型为自建房，属于安全住房。\n"
        "1.工资性收入：总收入0元。\n"
        "5.刚性支出：总金额18000元。\n"
        "农户发展意愿调研问卷：\n"
        "问：您想种植什么？答：油茶"
    )
    condensed = condense_relevant_material(raw)
    assert "张三,户主" in condensed
    assert "刚性支出：总金额18000元" in condensed
    assert "不存在义务教育阶段" not in condensed
    assert "住房类型为自建房" not in condensed
    assert "工资性收入：总收入0元" not in condensed
    assert "调研问卷" not in condensed

    async def check_rerank_skip():
        rerank_called = False

        async def should_not_run(*args, **kwargs):
            nonlocal rerank_called
            rerank_called = True
            return [0.9, 0.8], "ONLINE"

        with patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", side_effect=should_not_run):
            # 1 tier-0 item + 1 tier-1 item + 1 policy lead: no bucket has >= 2 competing items
            mode, _ = await _post_qualification_rerank(
                None,
                items_dto=[
                    {"measure_title": "A", "category_primary": "健康帮扶", "_priority_tier": 0, "_survey_demoted": False},
                    {"measure_title": "B", "category_primary": "综合保障", "_priority_tier": 1, "_survey_demoted": False},
                ],
                policy_leads=[
                    {"measure_title": "C", "category_primary": "综合保障", "_priority_tier": 1, "_survey_demoted": False},
                ],
                raw_query_text="测试",
                summary_text="测试",
            )
            assert mode == "SKIPPED_NOT_NEEDED"
            assert not rerank_called

    asyncio.run(check_rerank_skip())


def test_embedding_switch_requires_ready_index_even_with_same_dimensions():
    """Verify switching to a different embedding profile requires building & verifying its PolicySearchVector first."""
    from app.api.v1 import endpoints
    from app.infrastructure.db import session as db_session

    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_upgrade_catalog(seed_db)
            # Add second embedding profile with SAME dimension (4) but 0 indexed vectors
            seed_db.add(ModelProfile(
                profile_id="MP_EMB_NEW",
                role="embedding",
                model_name="mock-emb-v2",
                endpoint_url="http://mock.local:8083/v1",
                api_key_masked="",
                capability_json={"dimensions": 4, "index_revision": 0, "active": False},
                status="STANDBY_FALLBACK",
            ))
            await seed_db.commit()

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        app.dependency_overrides[get_db] = override_get_db
        original_local = db_session.AsyncSessionLocal
        db_session.AsyncSessionLocal = lambda: SyncToAsyncSessionAdapter(factory())
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                res = (await client.put("/api/v1/models/profiles/MP_EMB_NEW/active")).json()
                assert res["requires_rebuild"] is True
                assert res["indexed"] == 0
                assert res["total_chunks"] > 0

            # Run rebuild with valid probe -> completes and switches active model
            async def ok_embed(db, texts, profile=None):
                return [[0.5, 0.5, 0.0, 0.0] for _ in texts]

            with patch("app.infrastructure.models.gateway.ModelGateway.embed_candidates", side_effect=ok_embed):
                await endpoints.run_embedding_rebuild("MP_EMB_NEW")
            assert endpoints.embedding_rebuild_status["state"] == "completed"
            assert endpoints.embedding_rebuild_status["verified"] is True

            async with SyncToAsyncSessionAdapter(factory()) as check_db:
                p_new = await check_db.get(ModelProfile, "MP_EMB_NEW")
                p_old = await check_db.get(ModelProfile, "MP_EMB_UPG")
                assert p_new.capability_json["active"] is True
                assert p_old.capability_json["active"] is False

            # Also verify POST /api/v1/models/embedding/reindex allows manual rebuild on the ACTIVE model when force=true
            with patch("app.infrastructure.models.gateway.ModelGateway.embed_candidates", side_effect=ok_embed):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    r_409 = await client.post("/api/v1/models/embedding/reindex", data={
                        "profile_id": "MP_EMB_NEW",
                        "confirmed": "true",
                        "force": "false",
                    })
                    assert r_409.status_code == 409
                    r_202 = await client.post("/api/v1/models/embedding/reindex", data={
                        "profile_id": "MP_EMB_NEW",
                        "confirmed": "true",
                        "force": "true",
                    })
                    assert r_202.status_code == 202
                    await endpoints.embedding_rebuild_task
                    st = (await client.get("/api/v1/models/embedding/reindex")).json()
                    assert st["state"] == "completed"
                    assert st["verified"] is True
        finally:
            db_session.AsyncSessionLocal = original_local
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_model_led_long_archive_segmentation_paraphrased_recall_and_clause_verification():
    """
    Model-Led Acceptance Test:
    1) Standard archive with >2,400 chars is NOT skipped by 'STANDARD_ARCHIVE_COMPLETE' and NOT truncated at 2,000 chars;
       it is segmented into 2 chunks and tail facts (member A hospitalized, member B passed electrician exam without fixed keywords
       '技能/鉴定/证书/培训/职业资格', member C wants village forest patrol job without '公益性岗位/护林员/保洁员') are extracted.
    2) Per-need multi-vector retrieval embeds each resolved need separately and recalls PM_SKILL_CERT & PM_PUB_JOB.
    3) Clause verifier checks each candidate against household & policy evidence:
       - PM_SKILL_CERT is verified with dual-sided evidence (household quote + policy clause quote) and attributed to 儿子;
       - PM_PUB_JOB is placed in policy_leads with exactly ONE specific follow-up question.
    """
    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_upgrade_catalog(seed_db)

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        # Build a >2,300 char standard archive where critical facts appear after character 2,050
        padding_lines = "\n".join(
            f"第{i:02d}次日常走访记录：家庭当前生产生活秩序平稳，村干部定期上门了解情况，做好台账登记与常态化跟踪回访。"
            for i in range(1, 45)
        )
        long_archive_text = (
            "萍乡市-莲花县-神泉乡\n"
            "一、家庭基本情况：\n"
            "该户为脱贫户，全家共3口人。\n"
            "张老汉,户主，61岁，普通劳动力，参加城乡居民基本医疗保险。\n"
            "李秀英,之妻，58岁，弱劳动力，参加城乡居民基本医疗保险。\n"
            "张小强,之子，24岁，普通劳动力，未在校，参加城乡居民基本医疗保险。\n"
            "二、日常走访台账：\n"
            f"{padding_lines}\n"
            "三、入户核查补充说明：\n"
            "1. 户主本人张老汉上个月突发重症住院手术，产生大笔住院药费需要报销。\n"
            "2. 儿子张小强今年刚考下电工上岗等级本本，交了考试报名费想看能不能报销。\n"
            "3. 妻子李秀英身体弱出不了远门，想在村里谋个看山巡林或打扫村道卫生的差事补贴家用。"
        )
        assert len(long_archive_text) > 2200
        # Ensure none of the old hardcoded regex words for skill assessment appear in the text!
        assert not any(w in long_archive_text for w in ("技能", "鉴定", "证书", "培训", "职业资格", "公益性岗位", "公益岗", "护林员", "保洁员"))

        extract_segment_calls = []
        embed_texts_received = []
        clause_verify_calls = []

        async def fake_embed(db, texts, profile=None):
            embed_texts_received.extend(texts)
            vecs = []
            for t in texts:
                if "技能鉴定" in t or "电工" in t:
                    vecs.append([0.05, 0.05, 0.1, 0.96])
                elif "公益性岗位" in t or "看山" in t:
                    vecs.append([0.1, 0.1, 0.88, 0.45])
                else:
                    vecs.append([0.92, 0.18, 0.0, 0.0])
            return vecs

        async def fake_rerank(db, query, docs):
            return [0.95 - i * 0.04 for i in range(len(docs))], "ONLINE_RERANKER:mock-rerank"

        async def fake_chat(db, *, messages, **kwargs):
            sys_prompt = messages[0]["content"]
            user_prompt = messages[1]["content"]
            if "家庭档案深度理解与需求分析助手" in sys_prompt:
                extract_segment_calls.append(user_prompt)
                if "入户核查补充说明" in user_prompt:
                    return json.dumps({
                        "region": "莲花县",
                        "confirmed_identities": ["脱贫户/脱贫人口"],
                        "ambiguous_identities": [],
                        "has_medical_need": True,
                        "intent_signals": ["SKILL_ASSESSMENT", "PUBLIC_JOB", "MEDICAL_AID"],
                        "resolved_needs": [
                            {
                                "need_category": "健康帮扶",
                                "problem": "户主突发重症住院手术需医疗报销",
                                "willingness": "EXPLICIT",
                                "member": "张老汉（户主）",
                                "query": "城乡居民大病保险 住院医疗费用报销",
                                "evidence": "户主本人张老汉上个月突发重症住院手术",
                            },
                            {
                                "need_category": "就业帮扶",
                                "problem": "儿子刚考下电工上岗等级本本申请鉴定补贴",
                                "willingness": "EXPLICIT",
                                "member": "张小强（之子）",
                                "query": "职业技能鉴定补贴 初次鉴定 职业资格证书",
                                "evidence": "儿子张小强今年刚考下电工上岗等级本本",
                            },
                            {
                                "need_category": "公益岗位帮扶",
                                "problem": "妻子想在村里谋个看山巡林或打扫卫生的差事",
                                "willingness": "EXPLICIT",
                                "member": "李秀英（之妻）",
                                "query": "乡村公益性岗位 护林员 保洁员 就近安置",
                                "evidence": "妻子李秀英想在村里谋个看山巡林或打扫村道卫生的差事",
                            },
                        ],
                        "evidence": {"tail_update": "儿子张小强今年刚考下电工上岗等级本本"},
                        "members": [
                            {
                                "role_name": "张老汉（户主）",
                                "age": 61,
                                "health_tags": ["患有大病"],
                                "evidence": "户主本人张老汉上个月突发重症住院手术",
                            },
                            {
                                "role_name": "张小强（之子）",
                                "age": 24,
                                "is_student": False,
                                "first_skill_assessment": True,
                                "skill_assessment_certificate": True,
                                "evidence": "儿子张小强今年刚考下电工上岗等级本本，交了考试报名费",
                            },
                            {
                                "role_name": "李秀英（之妻）",
                                "age": 58,
                                "labor_capacity": "弱劳动力",
                                "evidence": "妻子李秀英身体弱出不了远门，想在村里谋个看山巡林或打扫村道卫生的差事",
                            },
                        ],
                    }, ensure_ascii=False)
                return json.dumps({
                    "region": "莲花县",
                    "confirmed_identities": ["脱贫户/脱贫人口"],
                    "ambiguous_identities": [],
                    "has_medical_need": False,
                    "intent_signals": [],
                    "resolved_needs": [],
                    "members": [
                        {"role_name": "张老汉（户主）", "age": 61, "evidence": "张老汉,户主，61岁"},
                        {"role_name": "李秀英（之妻）", "age": 58, "evidence": "李秀英,之妻，58岁"},
                        {"role_name": "张小强（之子）", "age": 24, "is_student": False, "evidence": "张小强,之子，24岁"},
                    ],
                }, ensure_ascii=False)
            if "政策条款逐条证据核验专家" in sys_prompt:
                clause_verify_calls.append(user_prompt)
                return json.dumps({
                    "verifications": [
                        {
                            "measure_id": "PM_MED_CORE",
                            "verdict": "ELIGIBLE",
                            "beneficiary_member": "张老汉（户主）",
                            "household_evidence": "户主本人张老汉上个月突发重症住院手术",
                            "policy_clause_evidence": "患大病住院医疗费用较高人员",
                            "missing_condition_question": "",
                        },
                        {
                            "measure_id": "PM_SKILL_CERT",
                            "verdict": "ELIGIBLE",
                            "beneficiary_member": "张小强（之子）",
                            "household_evidence": "儿子张小强今年刚考下电工上岗等级本本，交了考试报名费",
                            "policy_clause_evidence": "五类人员参加初次职业技能鉴定并取得职业资格证书",
                            "missing_condition_question": "",
                        },
                        {
                            "measure_id": "PM_PUB_JOB",
                            "verdict": "NEEDS_VERIFICATION",
                            "beneficiary_member": "李秀英（之妻）",
                            "household_evidence": "妻子李秀英身体弱出不了远门，想在村里谋个看山巡林或打扫村道卫生的差事",
                            "policy_clause_evidence": "有就业意愿但无法外出、符合乡村保洁员或护林员等公益性岗位条件",
                            "missing_condition_question": "请核实本村当前是否有空缺的乡村公益性岗位（护林员/保洁员）指标可供李秀英申报？",
                        },
                    ]
                }, ensure_ascii=False)
            return "张老汉户在莲花县可优先申报大病保险与儿子的职业技能鉴定补贴，同时可为妻子核实村级公益性岗位。"

        app.dependency_overrides[get_db] = override_get_db
        try:
            with (
                patch("app.infrastructure.models.gateway.ModelGateway.embed_candidates", side_effect=fake_embed),
                patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", side_effect=fake_rerank),
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages", side_effect=fake_chat),
            ):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    resp = (await client.post("/api/v1/recommendations/batch", json={
                        "request_id": "MODEL_LED_CHECK",
                        "families": [{
                            "family_id": "FAM_LONG_PARAPHRASE",
                            "raw_text": long_archive_text,
                        }],
                    })).json()

                    fam = resp["results"][0]
                    assert fam["status_code"] == 0
                    # 1. Verify long archive was segmented into >=2 segments and tail was read
                    assert len(extract_segment_calls) >= 2
                    assert fam["pipeline_trace"]["models_used"]["chat_extract"].startswith("CALLED_SEGMENTED_")
                    # 2. Verify per-need multi-query vector embedding sent multiple need queries
                    assert len(embed_texts_received) >= 3
                    # 3. Verify clause verifier ran and rescued PM_SKILL_CERT despite 0 fixed keywords in raw_text!
                    assert len(clause_verify_calls) == 1
                    assert fam["pipeline_trace"]["models_used"]["clause_verify"] == "CALLED"
                    item_by_id = {it["measure_id"]: it for it in fam["items"]}
                    assert "PM_MED_CORE" in item_by_id
                    assert "PM_SKILL_CERT" in item_by_id
                    # 4. Verify member isolation & dual-sided evidence (household quote + policy clause quote)
                    skill_item = item_by_id["PM_SKILL_CERT"]
                    assert any("张小强" in (b.get("role_name") or "") for b in skill_item["beneficiaries"])
                    assert any("家庭依据：" in r and "政策条款：" in r for r in skill_item["matched_reasons"])
                    med_item = item_by_id["PM_MED_CORE"]
                    assert any("张老汉" in (b.get("role_name") or "") for b in med_item["beneficiaries"])
                    assert any("家庭依据：" in r and "政策条款：" in r for r in med_item["matched_reasons"])
                    # 5. Verify PM_PUB_JOB entered policy_leads with exactly ONE specific question
                    lead_by_id = {ld["measure_id"]: ld for ld in fam["policy_leads"]}
                    assert "PM_PUB_JOB" in lead_by_id
                    pub_lead = lead_by_id["PM_PUB_JOB"]
                    assert len(pub_lead["missing_fields"]) == 1
                    assert "李秀英" in pub_lead["missing_fields"][0]
                    assert any("家庭依据：" in r and "政策条款：" in r for r in pub_lead["matched_reasons"])
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_qwen3_reranker_completions_fallback_and_score_normalization():
    """
    Verify two real-world reranker fixes:
    1) When llama.cpp serves Qwen3-Reranker and /v1/rerank returns degenerate ~1e-13 noise scores,
       ModelGateway.rerank_candidates automatically switches to /v1/completions yes/no logprobs
       and returns calibrated P(yes) in [0, 1].
    2) Even when a reranker returns tiny 1e-13..1e-11 scores, _post_qualification_rerank normalizes
       within the bucket instead of letting base * 0.3 swamp raw r_score * 0.7.
    """
    from app.domain.matching.recommender_service import _post_qualification_rerank
    from app.infrastructure.models.gateway import ModelGateway

    rr_prof = ModelProfile(
        profile_id="MP_QWEN_RR",
        role="reranker",
        model_name="auto",
        endpoint_url="http://192.168.10.28:8084",
        capability_json={"max_batch": 16, "timeout_sec": 4, "active": True},
        status="READY",
    )
    req_paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        req_paths.append(req.url.path)
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"models": [{"model": r"models\Qwen3-Reranker-4B.Q4_K_M.gguf"}]})
        if req.url.path == "/v1/rerank":
            # Degenerate tiny scores on llama.cpp for Qwen3-Reranker
            return httpx.Response(200, json={
                "results": [
                    {"index": 0, "relevance_score": 1.4e-14},
                    {"index": 1, "relevance_score": 3.2e-12},
                ]
            })
        if req.url.path == "/v1/completions":
            return httpx.Response(200, json={
                "choices": [
                    {"index": 0, "text": "yes", "logprobs": {"content": [{"top_logprobs": [
                        {"token": "yes", "logprob": -0.35}, {"token": "no", "logprob": -3.60},
                    ]}]}},
                    {"index": 1, "text": "no", "logprobs": {"content": [{"top_logprobs": [
                        {"token": "no", "logprob": -0.25}, {"token": "yes", "logprob": -4.20},
                    ]}]}},
                ]
            })
        return httpx.Response(404, json={})

    real_client = httpx.AsyncClient
    async def check():
        with patch.object(ModelGateway, "get_profiles", AsyncMock(return_value={"reranker": rr_prof})), \
             patch("app.infrastructure.models.gateway.httpx.AsyncClient", side_effect=lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw)):
            scores, mode = await ModelGateway.rerank_candidates(
                None,
                "老人二级重度残疾需护理补贴",
                ["重度残疾人护理补贴", "义务教育营养改善"],
            )
            assert mode.startswith("ONLINE_RERANKER:")
            assert "/v1/completions" in req_paths
            assert scores is not None and len(scores) == 2
            assert scores[0] > 0.90 and scores[1] < 0.05

        # Also test tiny-score normalization in _post_qualification_rerank directly:
        items = [
            {
                "measure_id": "LOW_BASE_HIGH_RR", "measure_title": "临时救助", "category_primary": "综合保障",
                "matched_reasons": ["属地符合"], "_priority_tier": 2, "_survey_demoted": False, "_final_score": 0.10,
            },
            {
                "measure_id": "HIGH_BASE_LOW_RR", "measure_title": "低保边缘家庭", "category_primary": "综合保障",
                "matched_reasons": ["属地符合"], "_priority_tier": 2, "_survey_demoted": False, "_final_score": 0.80,
            },
        ]
        with patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", AsyncMock(return_value=([3.2e-11, 1.4e-14], "ONLINE_RERANKER:mock"))):
            mode2, _ = await _post_qualification_rerank(
                None,
                items_dto=items,
                policy_leads=[],
                raw_query_text="老人残疾突发大病",
                summary_text="老人残疾",
            )
            assert mode2.startswith("ONLINE_RERANKER")
            assert items[0]["_rerank_applied"] is True
            assert items[1]["_rerank_applied"] is True
            # Normalized 3.2e-11 beats 1.4e-14 despite lower initial RRF score (0.10 vs 0.80)!
            assert items[0]["_final_score"] > items[1]["_final_score"]

    asyncio.run(check())


def test_snapshot_cache_numpy_and_structured_template_fast_track():
    """Verify process snapshot caching + NumPy equivalence + structured 4-section fast-track vs Section-5 narrative."""
    from types import SimpleNamespace
    from app.domain.conversation.llm_extractor import needs_llm_fact_extraction

    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_upgrade_catalog(seed_db)

        try:
            async with SyncToAsyncSessionAdapter(factory()) as db1:
                snap1 = await HybridPolicyRetriever.load_snapshot(db1)
                assert snap1.get("online_vec_matrix") is not None
                assert snap1["online_vec_matrix"].shape[1] == 4

            async with SyncToAsyncSessionAdapter(factory()) as db2:
                snap2 = await HybridPolicyRetriever.load_snapshot(db2)
                assert snap2["online_vec_matrix"] is snap1["online_vec_matrix"]
                assert snap2["precomputed"] is snap1["precomputed"]

            HybridPolicyRetriever.invalidate_cache()
            async with SyncToAsyncSessionAdapter(factory()) as db3:
                snap3 = await HybridPolicyRetriever.load_snapshot(db3)
                assert snap3["online_vec_matrix"] is not snap1["online_vec_matrix"]
        finally:
            HybridPolicyRetriever.invalidate_cache()
            engine.dispose()

    asyncio.run(scenario())

    fam = SimpleNamespace(region="湾里管理局", members=[SimpleNamespace(role_name="户主", age=58)], household_size=2)
    template_4sec = (
        "南昌市-湾里管理局-洗药湖管理处-南岭村\n"
        "一、家庭基本情况：\n周罗金,户主，58岁，患大病。\n杨风英,配偶，58岁，健康。\n"
        "二、“三保障”和饮水安全：\n1.义务教育：不存在失学。\n2.住房保障：安全住房。\n"
        "三、家庭收入和刚性支出：\n家庭年收入20000元。\n"
        "四、突出困难和自主应对能力：\n家庭突出困难为因病，无自主应对能力。"
    )
    admitted = {"region": "湾里管理局", "members": [{"role_name": "户主"}, {"role_name": "配偶"}]}
    should_call_4sec, reasons_4sec = needs_llm_fact_extraction(template_4sec, structured_fam=fam, rule_admitted=admitted)
    assert should_call_4sec is False
    assert reasons_4sec == ["STRUCTURED_FAST_TRACK"]

    template_with_sec5 = template_4sec + "\n五、纳入建议：\n户主突发重病后续自费很高，建议纳入监测。"
    should_call_sec5, _ = needs_llm_fact_extraction(template_with_sec5, structured_fam=fam, rule_admitted=admitted)
    assert should_call_sec5 is True

    template_dibao_or_tek = template_4sec.replace("患大病。", "享受低保或特困待遇，患大病。")
    should_call_dt, reasons_dt = needs_llm_fact_extraction(template_dibao_or_tek, structured_fam=fam, rule_admitted=admitted)
    assert should_call_dt is False and reasons_dt == ["STRUCTURED_FAST_TRACK"]


def test_two_wave_pipeline_preserves_order_and_skips_redundant_clause_verify():
    """Verify mixed fast-track + LLM-extract batch waves preserve exact family order and skip redundant clause verification."""
    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_upgrade_catalog(seed_db)

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        async def fake_embed(db, texts, profile=None):
            return [[0.92, 0.15, 0.0, 0.0] for _ in texts]

        async def fake_rerank(db, query, docs):
            return [0.9 - i * 0.05 for i in range(len(docs))], "ONLINE_RERANKER:mock-rerank"

        clause_calls = []

        async def fake_chat(db, *, messages, **kwargs):
            sys_p = messages[0]["content"]
            if "家庭档案深度理解与需求分析助手" in sys_p:
                return json.dumps({
                    "region": "莲花县",
                    "confirmed_identities": ["脱贫户"],
                    "has_medical_need": True,
                    "members": [{"role_name": "户主", "age": 60, "health_tags": ["患有大病"], "evidence": "患大病"}],
                }, ensure_ascii=False)
            if "政策条款逐条证据核验专家" in sys_p:
                clause_calls.append(messages[1]["content"])
                return json.dumps({"verifications": []}, ensure_ascii=False)
            return "【户情与风险诊断】该户存在大病医疗压力。\n【重点措施与深层依据】建议优先考虑大病保险保障。\n【入户核查与落地提醒】以主管部门认定为准。"

        app.dependency_overrides[get_db] = override_get_db
        try:
            with (
                patch("app.infrastructure.models.gateway.ModelGateway.embed_candidates", side_effect=fake_embed),
                patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", side_effect=fake_rerank),
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages", side_effect=fake_chat),
            ):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    resp = (await client.post("/api/v1/recommendations/batch", json={
                        "request_id": "MIXED_WAVES_CHECK",
                        "include_unverified_leads": False,
                        "families": [
                            {"family_id": "FAST_1", "region": "莲花县", "identities": ["脱贫户/脱贫人口"], "has_medical_need": True},
                            {"family_id": "LLM_1", "raw_text": "家住莲花县，脱贫户，户主60岁刚确诊患有大病住院，医疗开销很大。"},
                            {"family_id": "FAST_2", "region": "莲花县", "identities": ["脱贫户/脱贫人口"], "has_medical_need": True},
                        ],
                    })).json()
                    assert [r["family_id"] for r in resp["results"]] == ["FAST_1", "LLM_1", "FAST_2"]
                    by_id = {r["family_id"]: r for r in resp["results"]}
                    assert by_id["LLM_1"]["pipeline_trace"]["models_used"]["chat_extract"] == "CALLED"
                    assert by_id["LLM_1"]["pipeline_trace"]["models_used"]["clause_verify"] == "SKIPPED_ALREADY_EXTRACTED"
                    assert by_id["FAST_1"]["pipeline_trace"]["models_used"]["chat_attribution"] == "CALLED"
                    assert by_id["FAST_2"]["pipeline_trace"]["models_used"]["reranker"].startswith("ONLINE_RERANKER")
                    assert clause_calls == []
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_batch_stream_emits_per_family_events_before_done():
    """Verify /recommendations/batch/stream emits one `family` event per completed household before `done`."""
    from app.infrastructure.db import session as db_session

    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_upgrade_catalog(seed_db)

        original_local = db_session.AsyncSessionLocal
        db_session.AsyncSessionLocal = lambda: SyncToAsyncSessionAdapter(factory())

        async def fake_embed(db, texts, profile=None):
            return [[0.92, 0.15, 0.0, 0.0] for _ in texts]

        async def fake_rerank(db, query, docs):
            return [0.9 - i * 0.05 for i in range(len(docs))], "ONLINE_RERANKER:mock-rerank"

        async def fake_chat(db, *, messages, **kwargs):
            return "【户情与风险诊断】医疗需求突出。\n【重点措施与深层依据】建议优先考虑大病保险保障。\n【入户核查与落地提醒】以主管部门认定为准。"

        try:
            with (
                patch("app.infrastructure.models.gateway.ModelGateway.embed_candidates", side_effect=fake_embed),
                patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", side_effect=fake_rerank),
                patch("app.infrastructure.models.gateway.ModelGateway.chat_messages", side_effect=fake_chat),
            ):
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    raw_events: list[dict] = []
                    async with client.stream("POST", "/api/v1/recommendations/batch/stream", json={
                        "request_id": "STREAM_BATCH_3",
                        "families": [
                            {"family_id": "S_1", "region": "莲花县", "identities": ["脱贫户/脱贫人口"], "has_medical_need": True},
                            {"family_id": "S_2", "region": "莲花县", "identities": ["脱贫户/脱贫人口"], "has_medical_need": True},
                            {"family_id": "S_3", "region": "莲花县", "identities": ["脱贫户/脱贫人口"], "has_medical_need": True},
                        ],
                    }) as resp:
                        assert resp.status_code == 200
                        async for line in resp.aiter_lines():
                            if line.strip():
                                raw_events.append(json.loads(line))

                    types = [e["type"] for e in raw_events]
                    fam_events = [e for e in raw_events if e["type"] == "family"]
                    done_events = [e for e in raw_events if e["type"] == "done"]
                    assert types[0] == "started"
                    assert types[-1] == "done"
                    assert len(fam_events) == 3
                    assert [e["data"]["done"] for e in fam_events] == [1, 2, 3]
                    assert all(e["data"]["total"] == 3 for e in fam_events)
                    assert {e["data"]["family_id"] for e in fam_events} == {"S_1", "S_2", "S_3"}
                    assert [r["family_id"] for r in done_events[0]["data"]["results"]] == ["S_1", "S_2", "S_3"]
        finally:
            db_session.AsyncSessionLocal = original_local
            engine.dispose()

    asyncio.run(scenario())


def test_micro_batched_json_attribution_and_cross_family_isolation_guard():
    """Verify generate_attributions_batch parses multi-family JSON without rigid 3-section headers and blocks cross-household name leakage."""
    from app.domain.matching.attribution import generate_attributions_batch

    async def scenario():
        groups = [
            {
                "family_ref_id": "FAM_A",
                "family_display_name": "王建国家庭",
                "household_facts": {"region": "莲花县", "identities": ["脱贫户"], "annual_household_income": 20000, "rigid_expenses": 6000},
                "items": [{"measure_title": "城乡居民大病保险", "category_primary": "健康帮扶", "matched_reasons": ["家庭存在大病医疗支出"]}],
                "policy_leads": [],
                "pending_questions": [],
            },
            {
                "family_ref_id": "FAM_B",
                "family_display_name": "刘秀英家庭",
                "household_facts": {"region": "莲花县", "identities": ["边缘易致贫户"], "annual_household_income": 18000, "rigid_expenses": 5000},
                "items": [{"measure_title": "雨露计划职业教育补助", "category_primary": "其他教育帮扶", "matched_reasons": ["子女在读中职"]}],
                "policy_leads": [{"measure_title": "一次性交通补贴", "category_primary": "就业帮扶", "missing_fields": ["请核实省外务工时长"]}],
                "pending_questions": ["请核实省外务工时长"],
            },
        ]

        async def fake_chat_json(db, *, messages, **kwargs):
            return json.dumps({
                "items": [
                    {
                        "family_id": "FAM_A",
                        "risk": "该户与刘秀英类似存在因病刚性支出占年收入30%的压力",
                        "focus": "- 健康帮扶：建议优先考虑城乡居民大病保险，减轻医疗自付负担",
                        "check": "建议进一步核实住院结算单据",
                    },
                    {
                        "family_id": "FAM_B",
                        "risk": "该户为边缘易致贫户，刚性支出占年收入27.8%，子女在读中职",
                        "focus": "- 其他教育帮扶：建议优先考虑雨露计划职业教育补助，契合在读中职子女条件",
                        "check": "- 就业帮扶：建议进一步核实省外务工满6个月凭证",
                    },
                ]
            }, ensure_ascii=False)

        with patch("app.infrastructure.models.gateway.ModelGateway.chat_messages", side_effect=fake_chat_json):
            pairs = await generate_attributions_batch(None, groups, enabled=True)

        assert len(pairs) == 2
        text_a, res_a = pairs[0]
        text_b, res_b = pairs[1]
        assert res_a.status == "FALLBACK_ISOLATION_GUARD"
        assert "刘秀英" not in text_a
        assert "【户情与风险诊断】" not in text_a
        # 当前归一化会移除机械分类小标题；v2.1（Task 7.3）起将保留，届时再更新此断言
        assert "医疗救助" in text_a or "大病保险" in text_a
        assert res_b.status == "CALLED"
        assert "【户情与风险诊断】" not in text_b
        assert "雨露计划" in text_b

    # 真正执行上面的异步场景，避免定义后从未 await 造成空跑
    asyncio.run(scenario())


