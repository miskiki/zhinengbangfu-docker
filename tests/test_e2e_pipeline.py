"""Run with python -u tests/test_e2e_pipeline.py [--offline]."""
import asyncio
import faulthandler
import io
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import httpx

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "backend"))


async def verify(storage: Path, offline: bool) -> None:
    from app.main import app
    from app.api.v1 import endpoints
    from app.schemas.dto import SendMessageRequest
    from app.domain.conversation.extractor import HouseholdFactExtractor
    from app.domain.matching.rule_engine import DeterministicRuleEngine

    work_rule = {"eligibility": {"all": [{"field": "person.migrant_worker", "op": "EQ", "value": True}]}}
    for text, expected in (
        ("今年准备去省外务工", "PENDING_FACTS"),
        ("目前在省外务工", "MATCHED_CONDITIONS"),
        ("目前尚未在省外务工", "NOT_MATCHED"),
    ):
        facts = HouseholdFactExtractor.extract_facts_from_segment(text)
        verdict = DeterministicRuleEngine.evaluate_measure(
            rule_json=work_rule, approval_state="APPROVED", family_facts=facts
        )
        assert verdict["eligibility_status"] == expected, verdict

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:

            async def request(method, path, **kwargs):
                started = time.perf_counter()
                print(f"START {method} {path}", flush=True)
                response = await asyncio.wait_for(client.request(method, path, **kwargs), 55)
                request_id = response.headers.get("X-Request-ID")
                print(f"DONE {response.status_code} {time.perf_counter()-started:.2f}s {request_id}", flush=True)
                assert request_id
                response.raise_for_status()
                return response.json()

            await request("GET", "/health")
            for role in ("chat", "embedding", "reranker"):
                probe = await request("POST", "/api/v1/models/test", data={"role": role})
                expected = "STANDBY_FALLBACK" if offline else "READY"
                assert probe["status"] == expected, probe

            sample = PROJECT / "政策文件" / "江西省范围内政策.xlsx"
            imported = (await request(
                "POST", "/api/v1/policy-files", files={"files": (sample.name, sample.read_bytes())}
            ))["jobs"][0]
            report = imported["field_mapping_report"]
            assert [report[key] for key in ("total_columns", "recognized_business_count",
                                          "ignored_non_business_count")] == [39, 31, 8]
            assert imported["counts"]["extracted_measures"] == 77
            from openpyxl import load_workbook
            response = await client.get("/api/v1/policy-measures/export")
            response.raise_for_status()
            assert "attachment" in response.headers["content-disposition"]
            workbook = load_workbook(io.BytesIO(response.content), read_only=True)
            try:
                assert workbook.sheetnames == ["说明", "可用政策", "待核政策", "执行条件与出处"]
                rows = list(workbook["待核政策"].values)
                assert any(r[3] == "困难残疾人生活补贴" and r[17] == 40 and "持证条件" in r[20] for r in rows)
            finally:
                workbook.close()

            session = await request("POST", "/api/v1/conversations")
            messages = f"/api/v1/conversations/{session['session_id']}/messages"
            single = await request("POST", messages, json={
                "text": "江西省防止返贫致贫对象，家里有人患大病住院，有劳动力准备去省外务工。想了解省外务工交通补贴。"
            })
            expected_mode = "HYBRID_RRF_FALLBACK" if offline else "ONLINE_RERANKER:"
            assert single["reranker_mode"].startswith(expected_mode), single["reranker_mode"]
            group = single["family_groups"][0]
            assert not group["items"]
            assert group["policy_leads"]
            assert all(item["eligibility_status"] == "POLICY_UNVERIFIED" for item in group["policy_leads"])
            measure = group["policy_leads"][0]["measure_id"]
            detail = await request("GET", f"/api/v1/policy-measures/{measure}", params={
                "match_task_id": single["match_task_id"], "family_ref_id": group["family_ref_id"]
            })
            assert "工作表" in detail["source_preview"]["natural_summary"]
            assert len(detail["source_preview"]["raw_all_fields"]) == 39

            multi = await request("POST", messages, json={
                "text": "家庭一：脱贫户，家里有人患大病住院；家庭二：防止返贫监测对象，今年准备去省外务工。"
            })
            assert multi["message_type"] == "MULTI_FAMILY_RECOMMENDATIONS"
            first, second = multi["family_groups"]
            assert "健康帮扶" in first["extracted_facts_summary"]
            assert "就业帮扶" not in first["extracted_facts_summary"]
            assert "就业帮扶" in second["extracted_facts_summary"]
            assert "健康帮扶" not in second["extracted_facts_summary"]
            # Make every sourced candidate explicitly requested to exercise the
            # response limit independently of which rules happen to be signed.
            wide_session = await request("POST", "/api/v1/conversations")
            with patch("app.api.v1.endpoints.explicit_policy_reference", return_value=True):
                wide = await request("POST", f"/api/v1/conversations/{wide_session['session_id']}/messages",
                                     json={"text": "江西省帮扶政策有哪些？"})
            assert len(wide["family_groups"][0]["policy_leads"]) > 5

            session_ids = {session["session_id"]}
            for _ in range(6):
                created = await request("POST", "/api/v1/conversations")
                session_ids.add(created["session_id"])
            history = await request("GET", "/api/v1/conversations")
            assert session_ids <= {item["session_id"] for item in history["items"]}
            restored = await request("GET", f"/api/v1/conversations/{session['session_id']}")
            assert len(restored["messages"]) == 4
            assert restored["messages"][-1]["structured_payload"]["family_groups"] == multi["family_groups"]

            ambiguous = await request("POST", messages, json={"text": "补充，儿子已在省外务工3个月。"})
            assert ambiguous["error_code"] == "HOUSEHOLD_REFERENCE_REQUIRED", (ambiguous["error_code"], [item["family_ref_id"] for item in restored["family_snapshots"]])
            assert not ambiguous["family_groups"]
            targeted = await request("POST", messages, json={"text": "补充第2户，儿子已在省外务工3个月。"})
            assert [group["family_ref_id"] for group in targeted["family_groups"]] == ["F02"]
            assert targeted["family_groups"][0]["household_facts"]["qualification_facts"]["members"][0][
                "out_of_province_work_months"
            ] == 3

            disconnected = await request("POST", "/api/v1/conversations")
            release_match = asyncio.Event()
            match = endpoints.match_conversation_message

            async def delayed_match(*args, progress, **kwargs):
                progress("已开始匹配")
                await release_match.wait()
                return await match(*args, progress=progress, **kwargs)

            with patch.object(endpoints, "match_conversation_message", delayed_match):
                stream = await endpoints.stream_conversation_message(
                    disconnected["session_id"], SendMessageRequest(text="请介绍江西省帮扶政策")
                )
                assert '"progress"' in await anext(stream.body_iterator)
                await stream.body_iterator.aclose()
                release_match.set()
                await asyncio.wait_for(asyncio.gather(*endpoints.active_match_streams), 10)
            restored = await request("GET", f"/api/v1/conversations/{disconnected['session_id']}")
            assert [message["role"] for message in restored["messages"]] == ["user", "assistant"]

            queue = (await request("GET", "/api/v1/review-queue?limit=1"))["items"]
            reviewed = await request("POST", f"/api/v1/review-queue/{queue[0]['version_id']}", json={
                "rule_version_id": queue[0]["rule_version_id"], "action": "APPROVE_PUBLISH",
            })
            assert reviewed["status"] == "APPROVED"
            approved_queue = await request("GET", "/api/v1/review-queue?status=APPROVED&limit=10")
            assert approved_queue["counts"]["approved"] >= 1
            assert any(item["version_id"] == queue[0]["version_id"] for item in approved_queue["items"])
            all_approved = await request("POST", "/api/v1/review-queue/approve-all")
            assert all_approved["ok"] is True
            pending_after = await request("GET", "/api/v1/review-queue")
            pending = pending_after["items"]
            assert {i["title"] for i in pending} == {"困难残疾人生活补贴", "职业技能鉴定补贴"}
            assert pending_after["counts"]["pending"] == len(pending) == 2
            for blocked in pending:
                assert blocked["rule_json"]["source_blockers"]
                rejected = await client.post(f"/api/v1/review-queue/{blocked['version_id']}", json={
                    "rule_version_id": blocked["rule_version_id"], "action": "APPROVE_PUBLISH",
                })
                assert rejected.status_code == 422
            disability_review = next(i for i in pending if i["title"] == "困难残疾人生活补贴")
            pension_name = "城乡居民基本养老保险代缴（补100元基数）"
            pension_cases = [
                ("eligible", "户主49岁，享受低保，江西户籍，非在校生，未参加职工养老保险，未参加城乡居民养老保险。"),
                ("shared_register", "全家都在一个户口本上。户主49岁，享受低保，非在校生，未参加职工养老保险。"),
                ("employee", "户主49岁，享受低保，江西户籍，非在校生，已参加职工养老保险。"),
                ("retired", "户主68岁，享受低保，江西户籍，非在校生，未参加职工养老保险，正在领取城乡居民养老金。"),
            ]
            pension_result = await request("POST", "/api/v1/recommendations/batch", json={
                "families": [
                    {"family_id": code, "region": "江西省萍乡市莲花县",
                     "raw_text": text, "need_categories": ["综合保障"]}
                    for code, text in pension_cases
                ],
            })
            for result in pension_result["results"]:
                hit = next((x for x in result["items"] if x["measure_title"] == pension_name), None)
                assert bool(hit) == (result["family_id"] in {"eligible", "shared_register"}), result
                if result["family_id"] == "shared_register":
                    assert not any("江西户籍" in question or "残疾" in question
                                   for question in result["pending_questions"]), result
            await request("POST", f"/api/v1/review-queue/{disability_review['version_id']}", json={
                "rule_version_id": disability_review["rule_version_id"], "action": "SAVE_DRAFT",
                "rule_json": {"source_review_evidence": "待补正式来源和适用条件"},
                "review_note": "原始表格定位保留",
            })
            draft_export = await client.get("/api/v1/policy-measures/export")
            draft_export.raise_for_status()
            workbook = load_workbook(io.BytesIO(draft_export.content), read_only=True)
            try:
                row = next(r for r in workbook["待核政策"].values if r[1] == disability_review["version_id"])
                assert row[17] == 40 and row[21:] == ("待补正式来源和适用条件", "原始表格定位保留")
            finally:
                workbook.close()

            city = PROJECT / "政策文件" / "市县政策.xlsx"
            raw = city.read_bytes()
            for limit, count in ((2000, 2000), (None, 9406), (10000, 9406)):
                job = (await request("POST", "/api/v1/policy-files", files={"files": (city.name, raw)},
                                     data={"max_rows_limit": limit} if limit is not None else None))["jobs"][0]
                assert job["counts"]["extracted_measures"] == count
            catalog = await request("GET", "/api/v1/policy-measures?page_size=1")
            assert catalog["total"] == 9483
            full_session = await request("POST", "/api/v1/conversations")
            full_match = await request("POST", f"/api/v1/conversations/{full_session['session_id']}/messages", json={
                "text": "江西省防止返贫致贫对象家庭，想了解就业帮扶。"
            })
            assert all(item["source_ref_ids"] for item in full_match["family_groups"][0]["items"])

            # Verify non-household guardrail (4001 empty recommendation table)
            guard_session = await request("POST", "/api/v1/conversations", json={"mode": "recommend"})
            guard_resp = await request("POST", f"/api/v1/conversations/{guard_session['session_id']}/messages", json={
                "text": "今天天气真好，给我讲个笑话吧"
            })
            assert guard_resp["result_code"] == 4001
            assert guard_resp["message_type"] == "REQUEST_MISSING_FACTS"
            assert guard_resp["family_groups"] == []

            # Verify stateless batch recommendation API
            batch_resp = await request("POST", "/api/v1/recommendations/batch", json={
                "request_id": "E2E_BATCH_01",
                "families": [
                    {
                        "family_id": "FAM_E2E_01",
                        "region": "莲花县",
                        "identities": ["脱贫户/脱贫人口"],
                        "has_medical_need": True,
                        "raw_text": "莲花县脱贫户，家人患大病住院",
                    },
                    {
                        "family_id": "FAM_E2E_02",
                        "raw_text": "随便聊聊今天心情不错",
                    },
                ],
            })
            assert batch_resp["code"] == 0
            assert batch_resp["matched_families"] == 1
            assert batch_resp["invalid_families"] == 1
            assert batch_resp["memory_released"] is True
            batch_map = {item["family_id"]: item for item in batch_resp["results"]}
            assert batch_map["FAM_E2E_01"]["status_code"] == 0 and batch_map["FAM_E2E_01"]["items"]
            assert batch_map["FAM_E2E_02"]["status_code"] == 4001 and not batch_map["FAM_E2E_02"]["items"]

            # Verify intelligent conversation agent (full-DB overview + household consultation)
            agent_session = await request("POST", "/api/v1/conversations", json={"mode": "agent"})
            assert agent_session["mode"] == "agent" and agent_session["session_id"].startswith("AGT_")
            agent_overview = await request("POST", f"/api/v1/agent/conversations/{agent_session['session_id']}/messages", json={
                "text": "当前系统数据库中一共有多少条帮扶政策？覆盖哪些类别和地区？"
            })
            assert "get_catalog_overview" in agent_overview["structured_payload"]["tools_used"]
            assert "9483" in agent_overview["text"] or "9,483" in agent_overview["text"]
            agent_consult = await request("POST", f"/api/v1/agent/conversations/{agent_session['session_id']}/messages", json={
                "text": "家在莲花县，是脱贫户，家里有人患大病住院，有什么帮扶政策建议？"
            })
            assert "evaluate_household_aid" in agent_consult["structured_payload"]["tools_used"]
            assert agent_consult["family_groups"]

            logs = (storage / "logs/backend.log").read_text(encoding="utf-8")
            for event in ("request.completed", "import.completed", "matching.completed", expected_mode):
                assert event in logs, event
            if not offline:
                for role in ("chat", "embedding", "reranker"):
                    assert f"model.inference_completed role={role}" in logs
                assert "embedding=ONLINE" in logs
            assert "家里有人患大病住院" not in logs


if __name__ == "__main__":
    offline = "--offline" in sys.argv
    with tempfile.TemporaryDirectory(prefix="aid-match-e2e-") as temporary:
        storage = Path(temporary) / "storage"
        os.environ["STORAGE_ROOT"] = str(storage)
        os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{(storage / 'test.db').as_posix()}"
        if offline:
            for role in ("CHAT", "EMBEDDING", "RERANKER"):
                os.environ[f"{role}_MODEL_ENDPOINT"] = ""
        faulthandler.dump_traceback_later(150, exit=True)
        try:
            asyncio.run(verify(storage, offline))
        finally:
            faulthandler.cancel_dump_traceback_later()
    print("HTTP 端到端验证通过", flush=True)
