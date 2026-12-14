"""在线对症判断测试。"""

import asyncio
import inspect
import json
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def test_fit_judge_config_defaults():
    """对症判断配置项必须有合理默认值。"""
    from app.config import settings

    assert settings.ENABLE_LLM_FIT_JUDGE is True
    assert 5.0 <= settings.CHAT_FIT_JUDGE_TIMEOUT_SEC <= 60.0
    assert 1 <= settings.CHAT_FIT_JUDGE_MAX_CANDIDATES <= 30
    assert 1 <= settings.CHAT_FIT_JUDGE_BATCH_SIZE <= 20


def _sample_household():
    return {
        "poverty_causes": ["因病"],
        "members": [{"role_name": "户主", "age": 74, "health_tags": ["长期慢性病"], "labor_capacity": "无劳动力"}],
        "annual_per_capita_income": 11020,
        "wage_income": 0,
        "identities": ["监测对象(防止返贫致贫对象)"],
        "employment_status": "NO_LABOR",
    }


def _sample_candidates(n=3):
    return [
        {
            "measure_id": f"M{i}", "measure_title": f"政策{i}",
            "category_primary": "综合保障", "category_secondary": "养老",
            "amount_display": "100元/年",
            "eligibility_status": "MATCHED_CONDITIONS",
            "matched_reasons": ["年龄符合"],
            "_cause_profile": {
                "ok": True, "causes": ["因病"], "problem_solved": "减轻负担",
                "effect": "REDUCE_BURDEN", "audience_hint": ["困难群体"], "confidence": "HIGH",
            },
        }
        for i in range(n)
    ]


def test_build_fit_payload_includes_household_and_candidates():
    """载荷必须含家庭事实与候选政策画像。"""
    from app.domain.matching.policy_fit_judge import build_fit_payload

    payload = build_fit_payload(eligibility_facts=_sample_household(), candidates=_sample_candidates())
    assert payload["household"]["poverty_causes"] == ["因病"]
    assert len(payload["candidates"]) == 3
    assert payload["candidates"][0]["profile"]["problem_solved"] == "减轻负担"


def test_build_fit_payload_carries_rich_member_and_portrait_details():
    """对症判断载荷必须透传模型画像、成员学段、病种诊断、务工地点与住房/饮水需求。"""
    from app.domain.matching.policy_fit_judge import build_fit_payload

    rich = {
        **_sample_household(),
        "region": "安义县",
        "household_portrait": "5人户，户主患口腔癌，两女在读中职",
        "has_housing_need": True,
        "has_water_need": True,
        "members": [
            {
                "role_name": "袁志伟（户主）", "age": 41, "health_tags": ["患有大病"],
                "diagnosis": "口腔癌", "labor_capacity": "弱劳动力或半劳动力",
                "resident_medicare": True,
            },
            {
                "role_name": "袁梦晨（之女）", "age": 15, "is_student": True,
                "education_stages": ["中职"], "boarding": False,
                "labor_capacity": "丧失劳动力,无劳动力",
            },
            {
                "role_name": "张芳芳（配偶）", "age": 38, "labor_capacity": "普通劳动力",
                "employment_status": "EMPLOYED", "work_location": "省内县外", "work_months": 12,
            },
        ],
    }
    payload = build_fit_payload(eligibility_facts=rich, candidates=_sample_candidates())
    hh = payload["household"]
    assert hh["portrait"] == "5人户，户主患口腔癌，两女在读中职"
    assert hh["region"] == "安义县"
    assert hh["has_housing_need"] is True
    assert hh["has_water_need"] is True
    assert "口腔癌" in hh["members"][0]["health"]
    assert hh["members"][0]["medicare"] == "居民医保"
    assert hh["members"][1]["edu_stages"] == ["中职"]
    assert hh["members"][1]["boarding"] is False
    assert hh["members"][2]["work_loc"] == "省内县外"
    assert hh["members"][2]["work_months"] == 12


def test_build_fit_payload_caps_candidates():
    """候选超过上限时必须截断。"""
    from app.domain.matching.policy_fit_judge import build_fit_payload

    payload = build_fit_payload(
        eligibility_facts=_sample_household(), candidates=_sample_candidates(30), max_candidates=12,
    )
    assert len(payload["candidates"]) == 12


def test_parse_fit_response_valid():
    """合法响应必须完整解析。"""
    from app.domain.matching.policy_fit_judge import parse_fit_response

    raw = json.dumps({"judgements": [
        {"measure_id": "M0", "fit": "FIT", "reason": "可减轻负担", "matched_members": ["户主"], "evidence_need": ""},
        {"measure_id": "M1", "fit": "MISFIT", "reason": "与本户无关", "matched_members": [], "evidence_need": ""},
    ]}, ensure_ascii=False)
    got = parse_fit_response(raw, {"M0", "M1"})
    assert got["M0"]["fit"] == "FIT"
    assert got["M1"]["fit"] == "MISFIT"


def test_parse_fit_response_rejects_unknown_measure_id():
    """模型虚构的 measure_id 必须被过滤。"""
    from app.domain.matching.policy_fit_judge import parse_fit_response

    raw = json.dumps({"judgements": [
        {"measure_id": "M_FAKE", "fit": "FIT", "reason": "虚构", "matched_members": [], "evidence_need": ""},
    ]}, ensure_ascii=False)
    got = parse_fit_response(raw, {"M0"})
    assert "M_FAKE" not in got


def test_parse_fit_response_rejects_invalid_fit_value():
    """非法 fit 值按 PARTIAL 兜底，不丢弃。"""
    from app.domain.matching.policy_fit_judge import parse_fit_response

    raw = json.dumps({"judgements": [
        {"measure_id": "M0", "fit": "MAYBE", "reason": "不确定", "matched_members": [], "evidence_need": ""},
    ]}, ensure_ascii=False)
    got = parse_fit_response(raw, {"M0"})
    assert got["M0"]["fit"] == "PARTIAL"


def test_parse_fit_response_handles_fence():
    """带代码块包裹的响应仍可解析。"""
    from app.domain.matching.policy_fit_judge import parse_fit_response

    raw = '```json\n{"judgements": [{"measure_id": "M0", "fit": "FIT", "reason": "r", "matched_members": [], "evidence_need": ""}]}\n```'
    got = parse_fit_response(raw, {"M0"})
    assert got["M0"]["fit"] == "FIT"


def test_apply_verdicts_misfit_demotes_item_to_lead():
    """MISFIT 的 item 必须移到 policy_leads 并带标注，而不是删除。"""
    from app.domain.matching.policy_fit_judge import apply_fit_verdicts

    items = [{"measure_id": "M0", "eligibility_status": "MATCHED_CONDITIONS", "matched_reasons": ["x"]}]
    leads = []
    stats = apply_fit_verdicts(
        items_dto=items, policy_leads=leads,
        judgements={"M0": {"fit": "MISFIT", "reason": "与本户困难无关", "matched_members": [], "evidence_need": ""}},
    )
    assert stats["demoted_to_leads"] == 1
    assert len(items) == 0
    assert len(leads) == 1
    assert leads[0]["fit_note"] == "语义判定可能不对症，建议人工复核"


def test_apply_verdicts_fit_keeps_item_with_reason():
    """FIT 的 item 必须保留并写入 semantic_reason。"""
    from app.domain.matching.policy_fit_judge import apply_fit_verdicts

    items = [{"measure_id": "M0", "eligibility_status": "MATCHED_CONDITIONS"}]
    leads = []
    stats = apply_fit_verdicts(
        items_dto=items, policy_leads=leads,
        judgements={"M0": {"fit": "FIT", "reason": "可减轻医疗负担", "matched_members": ["户主"], "evidence_need": ""}},
    )
    assert stats["kept"] == 1
    assert items[0]["semantic_reason"] == "可减轻医疗负担"
    assert items[0]["_fit"] == "FIT"


def test_apply_verdicts_partial_unknown_goes_to_lead():
    """PARTIAL + 待核验 的政策必须进 leads。"""
    from app.domain.matching.policy_fit_judge import apply_fit_verdicts

    items = []
    leads = [{"measure_id": "M0", "eligibility_status": "PENDING_FACTS", "missing_fields": []}]
    stats = apply_fit_verdicts(
        items_dto=items, policy_leads=leads,
        judgements={"M0": {"fit": "PARTIAL", "reason": "部分相关", "matched_members": [], "evidence_need": "需核实"}},
    )
    assert stats["kept"] == 1
    assert leads[0]["_fit"] == "PARTIAL"


def test_apply_verdicts_missing_marked_not_deleted():
    """模型漏判的候选必须标记但不删除。"""
    from app.domain.matching.policy_fit_judge import apply_fit_verdicts

    items = [{"measure_id": "M0", "eligibility_status": "MATCHED_CONDITIONS"}]
    leads = []
    stats = apply_fit_verdicts(items_dto=items, policy_leads=leads, judgements={})
    assert stats["missing"] == 1
    assert len(items) == 1
    assert items[0]["_fit_missing"] is True


def test_judge_fit_returns_judgements_and_status():
    """正常调用必须返回 judgement_map / status / elapsed。"""
    from app.domain.matching.policy_fit_judge import judge_fit
    from app.infrastructure.models.scheduler import ModelCallResult

    async def fake_chat(*args, **kwargs):
        return ModelCallResult(json.dumps({"judgements": [
            {"measure_id": "M0", "fit": "FIT", "reason": "对症", "matched_members": ["户主"], "evidence_need": ""},
        ]}, ensure_ascii=False), "CALLED", 120.0)

    async def run():
        with patch("app.domain.matching.policy_fit_judge.ModelScheduler.call_chat", side_effect=fake_chat):
            judgements, status, ms = await judge_fit(
                None, eligibility_facts=_sample_household(), candidates=_sample_candidates(),
            )
        assert status == "CALLED"
        assert judgements["M0"]["fit"] == "FIT"
        assert ms >= 0

    asyncio.run(run())


def test_judge_fit_degrades_when_model_offline():
    """模型不可用必须返回 SKIPPED_NO_ENDPOINT 且不抛异常。"""
    from app.domain.matching.policy_fit_judge import judge_fit
    from app.infrastructure.models.scheduler import ModelCallResult

    async def offline(*args, **kwargs):
        return ModelCallResult(None, "SKIPPED_NO_ENDPOINT")

    async def run():
        with patch("app.domain.matching.policy_fit_judge.ModelScheduler.call_chat", side_effect=offline):
            judgements, status, ms = await judge_fit(
                None, eligibility_facts=_sample_household(), candidates=_sample_candidates(),
            )
        assert status == "SKIPPED_NO_ENDPOINT"
        assert judgements == {}

    asyncio.run(run())


def test_judge_fit_disabled_returns_disabled():
    """开关关闭时直接返回 DISABLED，不调用模型。"""
    from app.domain.matching.policy_fit_judge import judge_fit

    async def run():
        judgements, status, ms = await judge_fit(
            None, eligibility_facts=_sample_household(), candidates=_sample_candidates(), enabled=False,
        )
        assert status == "DISABLED"
        assert judgements == {}

    asyncio.run(run())


def test_judge_fit_batch_splits_by_batch_size():
    """批量必须按 batch_size 分批，结果数量与输入一致。"""
    from app.domain.matching.policy_fit_judge import judge_fit_batch
    from app.infrastructure.models.scheduler import ModelCallResult

    calls = {"n": 0}

    async def fake_chat(*args, **kwargs):
        calls["n"] += 1
        return ModelCallResult(json.dumps({"judgements": [
            {"measure_id": "M0", "fit": "FIT", "reason": "对症", "matched_members": [], "evidence_need": ""},
        ]}, ensure_ascii=False), "CALLED", 50.0)

    async def run():
        households = [(_sample_household(), _sample_candidates()) for _ in range(7)]
        with patch("app.domain.matching.policy_fit_judge.ModelScheduler.call_chat", side_effect=fake_chat):
            results = await judge_fit_batch(None, households=households, batch_size=5)
        assert len(results) == 7

    asyncio.run(run())


def test_evaluate_calls_fit_judge_after_rules():
    """对症判断必须接入评估链路，且在规则判定之后。"""
    from app.domain.matching import recommender_service as rs

    src = inspect.getsource(rs.evaluate_family_recommendations)
    assert "judge_fit" in src
    assert "apply_fit_verdicts" in src
    assert "chat_fit_judge" in src
    # 对症判断必须在条款核验之后（字符串位置）
    assert src.index("verify_candidates_with_llm") < src.index("judge_fit")


def test_batch_trace_includes_fit_judge_status():
    """批量结果的 trace 必须包含对症判断状态。"""
    from app.domain.matching import recommender_service as rs

    src = inspect.getsource(rs.run_batch_recommendations)
    assert "chat_fit_judge" in src or "fit_judge_status" in src


def test_fit_judge_does_not_override_rule_false():
    """规则 FALSE 的政策不能因模型判 FIT 而被恢复（结构性保证：FALSE 不进候选）。"""
    from app.domain.matching.policy_fit_judge import apply_fit_verdicts

    # 模拟：items 中只有规则通过的政策；FALSE 的政策不会出现在 items_dto 里
    items = [{"measure_id": "M_OK", "eligibility_status": "MATCHED_CONDITIONS"}]
    leads = []
    apply_fit_verdicts(
        items_dto=items, policy_leads=leads,
        judgements={"M_OK": {"fit": "FIT", "reason": "r", "matched_members": [], "evidence_need": ""}},
    )
    # 断言：apply_fit_verdicts 不会新增任何 policy 到 items
    assert len(items) == 1
    assert items[0]["measure_id"] == "M_OK"


def test_apply_verdicts_strips_redundant_monitor_identity_evidence_need():
    """系统研判户默认属于监测对象，对症判断不得再把监测对象/脱贫户身份核实写入 missing_fields。"""
    from app.domain.matching.policy_fit_judge import apply_fit_verdicts

    items = []
    leads = [
        {"measure_id": "M1", "eligibility_status": "PENDING_FACTS", "missing_fields": []},
        {"measure_id": "M2", "eligibility_status": "PENDING_FACTS", "missing_fields": []},
    ]
    apply_fit_verdicts(
        items_dto=items,
        policy_leads=leads,
        judgements={
            "M1": {"fit": "FIT", "reason": "对症", "matched_members": ["户主"], "evidence_need": "需核实是否属于监测对象或脱贫人口"},
            "M2": {"fit": "FIT", "reason": "对症", "matched_members": ["户主"], "evidence_need": "需核实房屋危房鉴定等级"},
        },
    )
    assert leads[0]["missing_fields"] == []
    assert leads[1]["missing_fields"] == ["需核实房屋危房鉴定等级"]
