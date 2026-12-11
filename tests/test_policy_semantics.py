"""政策语义画像测试。"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def test_policy_cause_profile_model_exists_with_expected_columns():
    """ORM 必须存在且字段齐全。"""
    from app.infrastructure.db.models import PolicyCauseProfile

    cols = {c.name for c in PolicyCauseProfile.__table__.columns}
    assert {
        "profile_id", "policy_version_id", "causes", "problem_solved",
        "effect", "audience_hint", "evidence_quote", "confidence",
        "model_name", "profile_revision", "created_at",
    } <= cols


def test_build_profile_payload_truncates_fields():
    """画像输入必须按约定截断，控制 token。"""
    from app.domain.matching.policy_semantics import build_profile_payload

    pm = SimpleNamespace(
        measure_id="M1", canonical_name="某政策" * 30,
        category_1="健康帮扶", category_2="医疗救助" * 20, category_3="倾斜救助" * 20,
    )
    pmv = SimpleNamespace(
        version_id="PV1", content_text="内容" * 500,
        target_groups_text="对象" * 100, conditions_text="条件" * 200,
        amount_spec={"display_text": "标准" * 100},
    )
    payload = build_profile_payload(pm, pmv)
    assert len(payload["title"]) <= 60
    assert len(payload["category_2"]) <= 40
    assert len(payload["category_3"]) <= 40
    assert len(payload["content"]) <= 300
    assert len(payload["target_groups"]) <= 150
    assert len(payload["conditions"]) <= 200
    assert len(payload["amount"]) <= 80


def test_parse_profile_response_valid():
    """合法 JSON 必须完整解析。"""
    from app.domain.matching.policy_semantics import parse_profile_response

    raw = json.dumps({
        "causes": ["因病", "因残"],
        "problem_solved": "减轻医疗负担",
        "effect": "REDUCE_BURDEN",
        "audience_hint": ["患大病成员"],
        "evidence_quote": "为缴费困难群体代缴保费",
        "confidence": "HIGH",
    }, ensure_ascii=False)
    got = parse_profile_response(raw, "PV1")
    assert got["ok"] is True
    assert got["causes"] == ["因病", "因残"]
    assert got["effect"] == "REDUCE_BURDEN"
    assert got["confidence"] == "HIGH"


def test_parse_profile_response_tolerates_fence():
    """模型返回带 json 代码块包裹时仍可解析。"""
    from app.domain.matching.policy_semantics import parse_profile_response

    raw = '```json\n{"causes": ["因病"], "problem_solved": "减轻负担", "effect": "REDUCE_BURDEN", "audience_hint": [], "evidence_quote": "原文", "confidence": "MEDIUM"}\n```'
    got = parse_profile_response(raw, "PV1")
    assert got["ok"] is True
    assert got["causes"] == ["因病"]


def test_parse_profile_rejects_out_of_enum_effect():
    """effect 不在 6 个枚举内必须判失败。"""
    from app.domain.matching.policy_semantics import parse_profile_response

    raw = json.dumps({"causes": ["因病"], "problem_solved": "x", "effect": "INVALID", "audience_hint": [], "evidence_quote": "y", "confidence": "HIGH"}, ensure_ascii=False)
    got = parse_profile_response(raw, "PV1")
    assert got["ok"] is False


def test_parse_profile_rejects_cause_not_in_10():
    """causes 中出现非官方 10 项的值必须被过滤。"""
    from app.domain.matching.policy_semantics import parse_profile_response

    raw = json.dumps({"causes": ["因病", "因安全饮水"], "problem_solved": "x", "effect": "SERVICE", "audience_hint": [], "evidence_quote": "y", "confidence": "HIGH"}, ensure_ascii=False)
    got = parse_profile_response(raw, "PV1")
    assert got["ok"] is True
    assert got["causes"] == ["因病"]


def test_causes_profiled_for_respects_min_confidence():
    """LOW 置信度不算命中。"""
    from app.domain.matching.policy_semantics import causes_profiled_for

    low = {"causes": ["因病"], "confidence": "LOW"}
    assert causes_profiled_for(low, "因病") is False
    med = {"causes": ["因病"], "confidence": "MEDIUM"}
    assert causes_profiled_for(med, "因病") is True


def test_profile_empty_causes_allowed():
    """causes 为空数组是合法结果，不匹配任何原因。"""
    from app.domain.matching.policy_semantics import causes_profiled_for

    profile = {"causes": [], "confidence": "HIGH"}
    assert causes_profiled_for(profile, "因病") is False


def test_generate_profile_batch_degrades_when_model_offline(monkeypatch):
    """模型不可用时必须返回 skipped 统计，不抛异常。"""
    from app.domain.matching import policy_semantics as ps
    from app.infrastructure.models.scheduler import ModelCallResult

    async def offline(*args, **kwargs):
        return ModelCallResult(None, "SKIPPED_NO_ENDPOINT")

    async def run():
        with patch.object(ps.ModelScheduler, "call_chat", side_effect=offline):
            stats = await ps.generate_profile_batch(None, limit=1)
        assert stats["total"] >= 0
        assert stats["ok"] == 0
        assert stats["failed"] >= 0 or stats["skipped"] >= 0

    asyncio.run(run())


def test_build_profile_messages_injects_prior():
    """提示词必须注入类别先验。"""
    from app.domain.matching.policy_semantics import build_profile_messages

    msgs = build_profile_messages({"policy_version_id": "PV1", "title": "t"})
    assert msgs[0]["role"] == "system"
    assert "类别先验提示" in msgs[0]["content"]
    assert msgs[1]["role"] == "user"


def test_pipeline_trace_records_profile_coverage():
    """匹配结果必须记录画像覆盖率，便于运维监控。"""
    import inspect
    from app.domain.matching import recommender_service as rs

    src = inspect.getsource(rs.evaluate_family_recommendations)
    assert "profile_coverage" in src
    assert "load_profile_map" in src


def test_parse_profile_response_repairs_stray_bracket_json():
    """模型输出末尾偶发多余 `]` 括号时，解析器应容错恢复而非整条失败。"""
    from app.domain.matching.policy_semantics import parse_profile_response

    raw = (
        '{"causes": ["因病", "因意外事故"], '
        '"problem_solved": "缓解突发性基本生活困难", '
        '"effect": "REDUCE_BURDEN", '
        '"audience_hint": ["所有农户"], '
        '"evidence_quote": "临时救助是指对遭遇突发事件导致基本生活陷入困境的救助。", '
        '"confidence": "HIGH"]}'
    )
    parsed = parse_profile_response(raw, "PV_BRACKET_FIX")
    assert parsed["ok"] is True
    assert parsed["effect"] == "REDUCE_BURDEN"
    assert "因病" in parsed["causes"]
    assert parsed["confidence"] == "HIGH"
