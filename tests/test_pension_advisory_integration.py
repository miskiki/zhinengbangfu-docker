"""P3 集成：提示写入 prep.extracted_facts.retrieval_clues，且不改变匹配结果。"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.domain.conversation.llm_extractor import merge_llm_facts_safely
from app.domain.matching.recommender_service import _pension_advisories_from_clues


def test_advisory_flows_from_llm_payload_to_result_without_touching_eligibility():
    eligibility = {
        "identities": ["低保对象"],
        "members": [{"role_name": "户主", "age": 68, "receives_pension": True,
                     "pension_insurance_enrolled": True}],
        "household_size": 1,
    }
    extracted = {"retrieval_clues": {}, "raw_history": []}
    import copy
    before = copy.deepcopy(eligibility)

    new_elig, new_extracted, clues, questions = merge_llm_facts_safely(
        raw_text="户主68岁，养老金或离退休金42000元。",
        eligibility_facts=eligibility,
        extracted_facts=extracted,
        clues={"ambiguous_identities": [], "uncertain_needs": [], "intent_signals": [],
               "resolved_needs": [], "already_received_benefits": [], "conflicts": [],
               "missing_hints": [], "query_terms": []},
        evidence_map={},
        llm_payload={"pension_scheme_advisories": [
            {"member": "户主", "scheme": "职工养老", "confidence": "MEDIUM",
             "evidence": "原单位为县机械厂，按月领取退休金"}
        ]},
    )

    # 资格事实完全不变（这是“仅提示”的核心保证）
    assert new_elig == before

    # 提示可从 clues 取出并生成展示文案
    advisories = _pension_advisories_from_clues(clues)
    assert len(advisories) == 1
    assert "疑似职工养老" in advisories[0]["message"]
    assert "不影响本次匹配结果" in advisories[0]["message"]

    # 不产生待核验问题
    assert questions == []
