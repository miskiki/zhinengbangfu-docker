"""致贫原因常量与归一化测试。"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.domain.matching import poverty_causes as pz


def test_poverty_causes_exactly_10():
    """官方口径必须恰好 10 项且顺序固定。"""
    assert pz.POVERTY_CAUSES == (
        "因病", "因学", "因残", "因缺劳动力", "因务工就业不稳",
        "因自然灾害", "因意外事故", "因安全住房", "因产业失败项目", "其他",
    )
    assert len(pz.CAUSE_SET) == 10


def test_normalize_cause_aliases():
    """方言值必须归一到官方 10 项。"""
    assert pz.normalize_poverty_cause("因缺劳力") == "因缺劳动力"
    assert pz.normalize_poverty_cause("缺劳动力") == "因缺劳动力"
    assert pz.normalize_poverty_cause("因灾") == "因自然灾害"
    assert pz.normalize_poverty_cause("因产业项目失败") == "因产业失败项目"
    assert pz.normalize_poverty_cause("因病") == "因病"


def test_normalize_cause_rejects_unknown():
    """不在官方 10 项内的值返回 None（如因安全饮水）。"""
    assert pz.normalize_poverty_cause("因安全饮水") is None
    assert pz.normalize_poverty_cause("因缺资金") is None
    assert pz.normalize_poverty_cause("") is None
    assert pz.normalize_poverty_cause(None) is None


def test_normalize_cause_list_dedup_and_order():
    """列表归一必须去重且保持首次出现顺序。"""
    got = pz.normalize_poverty_cause_list(["因病", "因缺劳力", "因病", "因安全饮水"])
    assert got == ["因病", "因缺劳动力"]


def test_category_cause_prior_covers_all_causes():
    """先验表必须为每个原因给出至少一个大类，且大类都在 15 类内。"""
    from app.domain.matching.policy_categories import CATEGORY_SET

    assert set(pz.CATEGORY_CAUSE_PRIOR) == pz.CAUSE_SET
    for cause, cats in pz.CATEGORY_CAUSE_PRIOR.items():
        assert cats, f"{cause} 没有先验大类"
        assert set(cats) <= CATEGORY_SET, f"{cause} 含非法大类"


def test_all_10_causes_extracted_from_text():
    """10 项致贫原因必须都能从"家庭突出困难为X"中抽出来。"""
    from app.domain.conversation.fact_admission import admit_household_facts

    for cause in pz.POVERTY_CAUSES:
        text = f"家庭突出困难为{cause}，有自主应对能力。"
        facts, _, _ = admit_household_facts([text])
        assert cause in (facts.get("poverty_causes") or []), f"{cause} 未被抽取：{facts.get('poverty_causes')}"


def test_cause_alias_extracted_and_normalized():
    """方言写法必须抽出来并归一。"""
    from app.domain.conversation.fact_admission import admit_household_facts

    facts, _, _ = admit_household_facts(["家庭突出困难为因病、因缺劳力，有自主应对能力。"])
    assert facts.get("poverty_causes") == ["因病", "因缺劳动力"]


def test_unmapped_cause_not_forced_into_other():
    """不在官方口径内的值不得被塞进"其他"。"""
    from app.domain.conversation.fact_admission import admit_household_facts

    facts, _, _ = admit_household_facts(["家庭突出困难为因安全饮水，有自主应对能力。"])
    assert "其他" not in (facts.get("poverty_causes") or [])


def test_rule_engine_cause_equivalence():
    """规则值与家庭值经归一后必须能互相匹配。"""
    from app.domain.matching.rule_engine import DeterministicRuleEngine

    def evaluate(cond_value, family_causes):
        rule = {
            "scope": "FAMILY",
            "eligibility": {"all": [
                {"field": "family.poverty_causes", "op": "IN", "value": cond_value, "label": "致贫原因"}
            ]},
        }
        res = DeterministicRuleEngine.evaluate_measure(
            rule_json=rule, approval_state="APPROVED",
            family_facts={"poverty_causes": family_causes, "household_size": 3},
        )
        return res["verdict"]

    assert evaluate(["因自然灾害"], ["因灾"]) == "TRUE"
    assert evaluate(["因灾"], ["因自然灾害"]) == "TRUE"
    assert evaluate(["因缺劳动力"], ["因缺劳力"]) == "TRUE"
    assert evaluate(["因产业失败项目"], ["因产业项目失败"]) == "TRUE"
    assert evaluate(["因病"], ["因残"]) == "FALSE"


def test_wage_and_business_income_extraction():
    """工资性收入与生产经营性收入必须能抽出来，供规则 2/3 使用。"""
    from app.domain.conversation.fact_admission import admit_household_facts

    text = (
        "三、家庭收入和刚性支出：家庭年收入11820.00元，家庭人均收入11020.00元。具体组成："
        "1.工资性收入：总收入0.00元。"
        "2.生产经营性收入：总收入0元，总支出0元，净收入0元。"
    )
    facts, _, _ = admit_household_facts([text])
    assert facts.get("wage_income") == 0.0
    assert facts.get("business_income") == 0.0


def test_wage_income_non_zero():
    """有工资收入时也必须抽对。"""
    from app.domain.conversation.fact_admission import admit_household_facts

    text = "1.工资性收入：总收入125000.00元，其中：张三务工11月，务工收入48000元。"
    facts, _, _ = admit_household_facts([text])
    assert facts.get("wage_income") == 125000.0


def test_derive_categories_covers_all_10_causes():
    """每个致贫原因都必须能推导出至少一个大类。"""
    from app.domain.matching.recommender_service import _derive_categories_from_facts

    for cause in pz.POVERTY_CAUSES:
        cats = _derive_categories_from_facts({"poverty_causes": [cause]})
        assert cats, f"{cause} 推导不出任何大类"
        assert all(c in __import__(
            "app.domain.matching.policy_categories", fromlist=["CATEGORY_SET"]
        ).CATEGORY_SET for c in cats)


def test_extractor_other_cause_not_polluted_by_unrelated_text():
    """其他转移性收入等无关表述不得污染 poverty_causes 为「其他」。"""
    from app.domain.conversation.extractor import HouseholdFactExtractor

    text = (
        "三、家庭收入：其他转移性收入 500 元。\n"
        "四、突出困难和自主应对能力：家庭突出困难为因病，无自主应对能力。"
    )
    facts = HouseholdFactExtractor.extract_facts_from_segment(text)
    assert facts.get("poverty_causes") == ["因病"]


