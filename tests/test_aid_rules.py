"""三条硬性规则的判定与覆盖检查测试。"""

import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.domain.matching import aid_rules as ar


def test_whole_household_no_labor_true_for_single_none():
    """单人无劳动力应判为整户无劳动力。"""
    facts = {"members": [{"role_name": "户主", "labor_capacity": "丧失劳动力,无劳动力"}]}
    assert ar.is_whole_household_no_labor(facts) is True


def test_whole_household_no_labor_false_when_weak_labor_exists():
    """有弱劳动力/半劳动力时不得判为整户无劳动力（核心防误判）。"""
    facts = {"members": [
        {"role_name": "户主", "labor_capacity": "丧失劳动力,无劳动力"},
        {"role_name": "配偶", "labor_capacity": "弱劳动力或半劳动力"},
    ]}
    assert ar.is_whole_household_no_labor(facts) is False


def test_whole_household_no_labor_false_when_normal_labor_exists():
    """有普通劳动力时不得判为整户无劳动力。"""
    facts = {"members": [
        {"role_name": "户主", "labor_capacity": "普通劳动力"},
        {"role_name": "配偶", "labor_capacity": "丧失劳动力,无劳动力"},
    ]}
    assert ar.is_whole_household_no_labor(facts) is False


def test_whole_household_no_labor_false_when_members_empty():
    """无成员信息时无法判定，返回 False（不能误判为兜底户）。"""
    assert ar.is_whole_household_no_labor({"members": []}) is False
    assert ar.is_whole_household_no_labor({}) is False


def test_whole_household_no_labor_false_when_labor_unknown():
    """存在劳动能力未知的成员时不得判为整户无劳动力。"""
    facts = {"members": [
        {"role_name": "户主", "labor_capacity": "丧失劳动力,无劳动力"},
        {"role_name": "配偶", "labor_capacity": ""},
    ]}
    assert ar.is_whole_household_no_labor(facts) is False


def test_whole_household_no_labor_does_not_use_household_level_field():
    """即使家庭级 labor_capacity 被污染，也不得影响判定。"""
    facts = {
        "labor_capacity": "丧失劳动力,无劳动力",
        "members": [{"role_name": "户主", "labor_capacity": "普通劳动力"}],
    }
    assert ar.is_whole_household_no_labor(facts) is False


def test_coverage_gap_rule1_no_candidate():
    """某原因下库里没有任何政策 -> NO_CANDIDATE。"""
    gaps = ar.detect_coverage_gaps(
        facts={"poverty_causes": ["因自然灾害"], "members": [{"labor_capacity": "普通劳动力"}]},
        items=[], leads=[],
        candidates_by_category={},
        cause_profiles={},
    )
    rule1 = [g for g in gaps if g.rule == "RULE1"]
    assert rule1 and rule1[0].reason == "NO_CANDIDATE"
    assert rule1[0].cause == "因自然灾害"


def test_coverage_gap_rule1_no_eligible():
    """有政策但全部不符合 -> NO_ELIGIBLE。"""
    gaps = ar.detect_coverage_gaps(
        facts={"poverty_causes": ["因病"], "members": [{"labor_capacity": "普通劳动力"}]},
        items=[], leads=[],
        candidates_by_category={"健康帮扶": 5},
        cause_profiles={"因病": [{"measure_id": "M1", "category_primary": "健康帮扶"}]},
    )
    rule1 = [g for g in gaps if g.rule == "RULE1"]
    assert rule1 and rule1[0].reason == "NO_ELIGIBLE"


def test_coverage_gap_rule1_hit_no_gap():
    """有命中政策时不应报缺口。"""
    gaps = ar.detect_coverage_gaps(
        facts={"poverty_causes": ["因病"], "members": [{"labor_capacity": "普通劳动力"}]},
        items=[{"measure_id": "M1", "category_primary": "健康帮扶"}], leads=[],
        candidates_by_category={"健康帮扶": 5},
        cause_profiles={"因病": [{"measure_id": "M1", "category_primary": "健康帮扶"}]},
    )
    assert not [g for g in gaps if g.rule == "RULE1"]


def test_coverage_gap_rule3_when_no_labor_and_no_comprehensive():
    """整户无劳动力且无综合保障 -> RULE3 缺口。"""
    gaps = ar.detect_coverage_gaps(
        facts={"poverty_causes": ["因缺劳动力"], "members": [{"labor_capacity": "丧失劳动力,无劳动力"}]},
        items=[{"measure_id": "M2", "category_primary": "健康帮扶"}], leads=[],
        candidates_by_category={"健康帮扶": 1, "综合保障": 3},
        cause_profiles={},
    )
    rule3 = [g for g in gaps if g.rule == "RULE3"]
    assert rule3 and "综合保障" in rule3[0].required_categories


def test_no_rule3_gap_when_comprehensive_present():
    """整户无劳动力但有综合保障 -> 无 RULE3 缺口。"""
    gaps = ar.detect_coverage_gaps(
        facts={"poverty_causes": ["因缺劳动力"], "members": [{"labor_capacity": "丧失劳动力,无劳动力"}]},
        items=[{"measure_id": "M3", "category_primary": "综合保障"}], leads=[],
        candidates_by_category={"综合保障": 3},
        cause_profiles={},
    )
    assert not [g for g in gaps if g.rule == "RULE3"]


def test_coverage_gap_rule2_when_labor_unemployed():
    """有劳动力但未就业且无开发式四类 -> RULE2 缺口。"""
    gaps = ar.detect_coverage_gaps(
        facts={
            "poverty_causes": ["因务工就业不稳"],
            "members": [{"role_name": "户主", "labor_capacity": "普通劳动力", "employment_status": "UNEMPLOYED"}],
        },
        items=[{"measure_id": "M4", "category_primary": "健康帮扶"}], leads=[],
        candidates_by_category={"就业帮扶": 2},
        cause_profiles={},
    )
    rule2 = [g for g in gaps if g.rule == "RULE2"]
    assert rule2, "应报规则 2 缺口"


def test_evaluate_has_rule3_hard_filter():
    """评估链路必须包含规则 3 硬过滤与规则 2 提权。"""
    from app.domain.matching import recommender_service as rs

    src = inspect.getsource(rs.evaluate_family_recommendations)
    assert "is_whole_household_no_labor" in src
    assert "RULE3_NO_DEVELOPMENT" in src
    assert "household_is_unemployed" in src
    assert "开发式帮扶优先" in src or "DEVELOPMENT_CATEGORIES" in src


def test_evaluate_returns_coverage_gaps():
    """评估结果必须包含 coverage_gaps 字段。"""
    from app.domain.matching import recommender_service as rs

    src = inspect.getsource(rs.evaluate_family_recommendations)
    assert "coverage_gaps" in src
    assert "detect_coverage_gaps" in src


def test_dto_has_coverage_gaps_field():
    """DTO 必须暴露 coverage_gaps。"""
    from app.schemas.dto import BatchFamilyRecommendationResult, FamilyRecommendationGroupDTO

    assert "coverage_gaps" in BatchFamilyRecommendationResult.model_fields
    assert "coverage_gaps" in FamilyRecommendationGroupDTO.model_fields


def test_partial_labor_safeguard_household_triggers_rule2():
    """非整户无劳动力的兜底保障户必须触发规则 2 开发式覆盖检查。"""
    facts = {
        "identities": ["低保对象"],
        "poverty_causes": ["因缺劳动力"],
        "wage_income": 0.0,
        "members": [
            {"role_name": "户主", "labor_capacity": "丧失劳动力,无劳动力"},
            {"role_name": "之子", "labor_capacity": "弱劳动力或半劳动力"},
        ],
    }
    assert ar.is_whole_household_no_labor(facts) is False
    assert ar.is_partial_labor_safeguard_household(facts) is True
    gaps = ar.detect_coverage_gaps(
        facts=facts,
        items=[{"measure_id": "M1", "category_primary": "综合保障"}],
        leads=[],
        candidates_by_category={"公益岗位帮扶": 2},
        cause_profiles={},
    )
    assert any(g.rule == "RULE2" for g in gaps)

