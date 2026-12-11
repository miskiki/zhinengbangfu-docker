"""P3：养老险种「疑似职工养老」提示（仅提示，不影响任何资格判定）。

背景：
  - P1 已停用 `high_retirement_pension` 金额阈值推断（口径错误、无制度依据）。
  - 但档案文本里确实可能存在“职工/单位退休”这类线索，纯规则无法可靠判断，
    适合交给 LLM 做语义判断，且**只作为提示**，不得进入 eligibility_facts 影响匹配结果。

设计约束（务必逐条满足）：
  1. LLM 判断结果只写入 `extracted_facts["retrieval_clues"]["pension_scheme_advisories"]`，
     绝不写入 `eligibility_facts`。
  2. 该提示不产生 pending_questions（不是“待核验”，是“建议人工留意”）。
  3. 无 LLM 结果 / LLM 未给出该字段时，不产生任何提示（不能凭空造）。
  4. 提示需带依据（evidence），便于经办人员判断。
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.domain.conversation.llm_extractor import merge_llm_facts_safely


def _base_facts():
    return {
        "identities": ["低保对象"],
        "members": [{"role_name": "户主", "age": 68, "receives_pension": True}],
        "household_size": 1,
    }


def _base_extracted():
    return {"retrieval_clues": {}, "raw_history": []}


def _merge(llm_payload):
    return merge_llm_facts_safely(
        raw_text="户主68岁，养老金或离退休金 42000 元。",
        eligibility_facts=_base_facts(),
        extracted_facts=_base_extracted(),
        clues={"ambiguous_identities": [], "uncertain_needs": [], "intent_signals": [],
               "resolved_needs": [], "already_received_benefits": [], "conflicts": [],
               "missing_hints": [], "query_terms": []},
        evidence_map={},
        llm_payload=llm_payload,
    )


def test_advisory_recorded_in_clues_not_eligibility():
    """LLM 提示必须落在 retrieval_clues，且不得污染 eligibility_facts。"""
    eligibility, extracted, clues, _ = _merge({
        "pension_scheme_advisories": [
            {"member": "户主", "scheme": "职工养老", "confidence": "MEDIUM",
             "evidence": "原单位为县机械厂，按月领取退休金"}
        ]
    })
    advisories = clues.get("pension_scheme_advisories") or []
    assert len(advisories) == 1
    assert advisories[0]["scheme"] == "职工养老"
    assert advisories[0]["evidence"] == "原单位为县机械厂，按月领取退休金"
    # 关键：绝不影响资格判定字段
    assert "pension_scheme_type" not in eligibility
    assert "employee_pension_enrolled" not in eligibility
    assert eligibility["members"][0].get("employee_pension_enrolled") is None


def test_advisory_does_not_become_pending_question():
    """提示不是待核验，不得生成 pending_questions。"""
    _, _, _, extra_questions = _merge({
        "pension_scheme_advisories": [
            {"member": "户主", "scheme": "职工养老", "confidence": "LOW", "evidence": "退休"}
        ]
    })
    assert extra_questions == []


def test_no_advisory_when_llm_returns_none():
    eligibility, extracted, clues, _ = _merge({})
    assert not (clues.get("pension_scheme_advisories") or [])
    assert "pension_scheme_type" not in eligibility


def test_advisory_requires_evidence():
    """无依据的提示应被丢弃（防止模型臆测）。"""
    _, _, clues, _ = _merge({
        "pension_scheme_advisories": [
            {"member": "户主", "scheme": "职工养老", "confidence": "HIGH", "evidence": ""},
        ]
    })
    assert not (clues.get("pension_scheme_advisories") or [])


def test_advisory_rejects_unknown_scheme():
    """只接受明确的险种枚举，防止模型自由发挥。"""
    _, _, clues, _ = _merge({
        "pension_scheme_advisories": [
            {"member": "户主", "scheme": "未知险种XYZ", "confidence": "HIGH", "evidence": "退休金"},
        ]
    })
    assert not (clues.get("pension_scheme_advisories") or [])
