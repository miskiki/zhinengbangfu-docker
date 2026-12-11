"""P3（续）：养老险种提示需出现在批量结果的“提示”字段中，且不影响判定结果。"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.domain.matching.recommender_service import _pension_advisories_from_clues


def test_advisories_extracted_from_clues():
    clues = {
        "pension_scheme_advisories": [
            {"member": "户主", "scheme": "职工养老", "confidence": "MEDIUM",
             "evidence": "原单位为县机械厂，按月领取退休金"},
        ]
    }
    out = _pension_advisories_from_clues(clues)
    assert len(out) == 1
    assert out[0]["scheme"] == "职工养老"
    assert "疑似" in out[0]["message"]
    assert "人工" in out[0]["message"]


def test_advisories_empty_when_absent():
    assert _pension_advisories_from_clues({}) == []
    assert _pension_advisories_from_clues({"pension_scheme_advisories": []}) == []


def test_advisory_message_never_claims_verified_status():
    """措辞必须是“疑似/建议人工核实”，不能写成已确认。"""
    out = _pension_advisories_from_clues({
        "pension_scheme_advisories": [
            {"member": "配偶", "scheme": "职工养老", "confidence": "HIGH", "evidence": "退休职工"},
        ]
    })
    msg = out[0]["message"]
    assert "疑似" in msg
    assert "已确认" not in msg
    assert "已认定" not in msg
