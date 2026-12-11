import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.domain.matching.regions import extract_town, region_verdict
from app.domain.matching.rule_engine import DeterministicRuleEngine
from app.domain.matching.recommendations import (
    assess_household_difficulty,
    classify_policy_result,
    explicit_policy_reference,
    restricted_lead_audience,
)


def test_category_and_geography_do_not_admit_unverified_policy():
    verdict = {"eligibility_status": "POLICY_UNVERIFIED"}
    preliminary = {"verdict": "UNKNOWN", "matched_reasons": ["属地符合（修水县）"]}
    args = {"related": True, "explicit": False, "has_source": True, "preliminary": preliminary}
    assert classify_policy_result(verdict, **args) is None
    preliminary["matched_reasons"].append("身份符合（低保对象）")
    assert classify_policy_result(verdict, **args) == "policy_leads"
    assert classify_policy_result(verdict, **{**args, "has_source": False}) is None
    assert not explicit_policy_reference("城市特困人员救助供养标准", "我想了解医疗救助标准")
    assert explicit_policy_reference("医疗救助标准", "请查阅《医疗救助标准》")
    assert restricted_lead_audience("城市特困人员救助供养标准", ["低保对象"])
    assert not restricted_lead_audience("城市特困人员救助供养标准", ["特困人员"])


def test_unsupported_exclusion_cannot_be_ignored():
    result = DeterministicRuleEngine.evaluate_measure(
        rule_json={"eligibility": {"all": [{"field": "family.identities", "value": ["低保对象"]}]},
                   "exclusions": {"all": [{"field": "person.age", "op": "GTE", "min": 60}]}},
        approval_state="APPROVED", family_facts={"identities": ["低保对象"]},
    )
    assert result["eligibility_status"] == "POLICY_UNVERIFIED"


def evaluate(facts, *conditions, scope="FAMILY"):
    return DeterministicRuleEngine.evaluate_measure(
        rule_json={"scope": scope, "eligibility": {"all": conditions}},
        approval_state="APPROVED",
        family_facts=facts,
    )["verdict"]


def test_county_inherits_city_scope_but_province_does_not_confirm_county():
    rule = {"op": "REGION_APPLIES", "value": ["上饶市"], "field": "family.region"}
    assert evaluate({"region": "广丰区"}, rule) == "TRUE"
    assert evaluate({"region": "江西省"}, rule) == "UNKNOWN"
    assert evaluate({"region": "莲花县"}, rule) == "FALSE"
    assert evaluate({"region": "上饶市"}, {**rule, "value": ["上饶市广丰区"]}) == "UNKNOWN"
    assert evaluate({"region": "广丰区"}, {**rule, "value": ["上饶市广丰区"]}) == "TRUE"


def test_conditions_must_be_satisfied_by_same_member():
    age = {"op": "GTE", "field": "person.age", "min": 60}
    health = {"op": "IN", "field": "person.health_status", "value": ["残疾"]}
    facts = {"health_tags": ["残疾"], "members": [{"age": 70}, {"age": 25, "health_tags": ["残疾"]}]}
    assert evaluate(facts, age, health, scope="PERSON") == "UNKNOWN"
    assert evaluate({"members": [{"age": 70, "health_tags": ["残疾"]}]}, age, health, scope="PERSON") == "TRUE"


def test_township_scoped_policies_never_leak_across_towns_or_counties():
    """限定某些乡镇/街道的政策（如会昌县仅限洞头乡/清溪乡/永隆乡、贵溪市仅限耳口乡等），绝不能串到同县其他乡镇或外县。"""
    assert extract_town("萍乡市莲花县荷塘乡双岭村村民") == "荷塘乡"
    assert extract_town("家在会昌县洞头乡，是脱贫户") == "洞头乡"
    assert extract_town("红谷滩区厚田镇居民") == "厚田镇"

    huichang_towns = ["洞头乡,清溪乡,永隆乡"]
    # 1. 同县且在白名单乡镇内 -> TRUE
    assert region_verdict("会昌县", huichang_towns, family_town="洞头乡", issue_region="会昌县") == "TRUE"
    # 2. 同县但不在白名单乡镇内（如麻州镇）-> FALSE，严防同县串乡
    assert region_verdict("会昌县", huichang_towns, family_town="麻州镇", issue_region="会昌县") == "FALSE"
    # 3. 仅提供会昌县未提供具体乡镇 -> UNKNOWN（待核实乡镇，不可直接判为全县符合）
    assert region_verdict("会昌县", huichang_towns, family_town=None, issue_region="会昌县") == "UNKNOWN"
    # 4. 外县（莲花县）-> FALSE，严防跨县串用
    assert region_verdict("莲花县", huichang_towns, family_town=None, issue_region="会昌县") == "FALSE"

    # 规则引擎层面验证：未明确乡镇时给出明确乡镇白名单核实提示
    rule = {"op": "REGION_APPLIES", "field": "family.region", "value": ["洞头乡", "清溪乡", "永隆乡"]}
    res_unknown = DeterministicRuleEngine.evaluate_measure(
        rule_json={"scope": "FAMILY", "eligibility": {"all": [rule]}},
        approval_state="APPROVED",
        family_facts={"region": "会昌县"},
    )
    assert res_unknown["eligibility_status"] == "PENDING_FACTS"
    assert any("乡镇" in m and "洞头乡" in m for m in res_unknown["missing_fields"])

    res_wrong_town = DeterministicRuleEngine.evaluate_measure(
        rule_json={"scope": "FAMILY", "eligibility": {"all": [rule]}},
        approval_state="APPROVED",
        family_facts={"region": "会昌县", "town": "麻州镇"},
    )
    assert res_wrong_town["eligibility_status"] == "NOT_MATCHED"

    res_right_town = DeterministicRuleEngine.evaluate_measure(
        rule_json={"scope": "FAMILY", "eligibility": {"all": [rule]}},
        approval_state="APPROVED",
        family_facts={"region": "会昌县", "town": "洞头乡"},
    )
    assert res_right_town["eligibility_status"] == "MATCHED_CONDITIONS"


def test_normal_non_disabled_family_never_triggers_disability_or_poverty_pending_facts():
    """正常非困难、无残疾家庭不应被要求“待核实：健康状况要求：残疾”或匹配特困/困难群体政策。"""
    normal_facts = {
        "region": "南昌县",
        "identities": [],
        "poverty_causes": [],
        "health_tags": [],
        "labor_capacity": "普通劳动力",
        "household_size": 3,
        "annual_household_income": 46000,
        "has_student": False,
        "has_medical_need": False,
        "has_housing_need": False,
        "has_industry_need": False,
        "members": [
            {"role_name": "户主", "age": 32, "health_tags": [], "labor_capacity": "普通劳动力"},
        ],
    }

    disability_rule = {
        "scope": "PERSON",
        "eligibility": {
            "all": [
                {"field": "family.region", "op": "REGION_APPLIES", "value": ["南昌县"]},
                {"field": "person.health_status", "op": "IN", "value": ["残疾"], "label": "健康状况要求：残疾"},
            ]
        },
    }
    res_dis = DeterministicRuleEngine.evaluate_measure(
        rule_json=disability_rule, approval_state="APPROVED", family_facts=normal_facts
    )
    assert res_dis["eligibility_status"] == "NOT_MATCHED"
    assert res_dis["missing_fields"] == []

    poverty_rule = {
        "scope": "FAMILY",
        "eligibility": {
            "all": [
                {"field": "family.region", "op": "REGION_APPLIES", "value": ["南昌县"]},
                {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "低保对象"]},
            ]
        },
    }
    res_pov = DeterministicRuleEngine.evaluate_measure(
        rule_json=poverty_rule,
        approval_state="APPROVED",
        family_facts={**normal_facts, "_is_confirmed_normal": True},
    )
    assert res_pov["eligibility_status"] == "NOT_MATCHED"

    # 未标注脱贫/低保身份但存在真实困难信号（低收入/高刚性支出/生活困难文本）时，绝不能误判为普通家庭
    unlabeled_hardship = {
        "region": "南昌县",
        "identities": [],
        "poverty_causes": [],
        "health_tags": [],
        "household_size": 3,
        "annual_per_capita_income": 5200,
        "rigid_expenses": 4000,
    }
    has_diff, is_norm = assess_household_difficulty(unlabeled_hardship, "收入微薄，生活困难")
    assert has_diff is True and is_norm is False
    res_unlabeled = DeterministicRuleEngine.evaluate_measure(
        rule_json=poverty_rule, approval_state="APPROVED", family_facts=unlabeled_hardship
    )
    assert res_unlabeled["eligibility_status"] == "PENDING_FACTS"
    assert not restricted_lead_audience("困难群体代缴城乡居民基本养老保险", [], is_confirmed_normal=False)

    has_diff_norm, is_norm_ok = assess_household_difficulty(normal_facts, "家庭无突出困难，收入稳定")
    assert has_diff_norm is False and is_norm_ok is True

    # 普通家庭即使有未成年在校子女（is_student=True, 未成年人无劳动力），也不得误判为困难家庭
    normal_with_students = {
        **normal_facts,
        "has_student": True,
        "annual_household_income": 62273,
        "annual_per_capita_income": 15568.25,
        "members": [
            {"role_name": "户主", "age": 45, "health_tags": [], "labor_capacity": "普通劳动力"},
            {"role_name": "长子", "age": 12, "health_tags": [], "labor_capacity": "无劳动力", "is_student": True},
        ],
    }
    has_diff_stu, is_norm_stu = assess_household_difficulty(
        normal_with_students, "家庭无突出困难，收入稳定，具备较强的自主应对能力"
    )
    assert has_diff_stu is False and is_norm_stu is True
    assert restricted_lead_audience("家庭经济困难学生补助", [], is_confirmed_normal=True)
    assert restricted_lead_audience("国家助学金", [], is_confirmed_normal=True)
    assert restricted_lead_audience("助学贷款", [], is_confirmed_normal=True)

    student_rule = {
        "scope": "PERSON",
        "eligibility": {
            "all": [
                {"field": "family.region", "op": "REGION_APPLIES", "value": ["南昌县"]},
                {"field": "person.is_student", "op": "EQ", "value": True},
            ]
        },
    }
    res_stu = DeterministicRuleEngine.evaluate_measure(
        rule_json=student_rule, approval_state="APPROVED", family_facts=normal_facts
    )
    assert res_stu["eligibility_status"] == "NOT_MATCHED"

    assert restricted_lead_audience("特困人员基本生活费", [], is_confirmed_normal=True)
    assert restricted_lead_audience("困难群体代缴城乡居民基本养老保险", [], is_confirmed_normal=True)
    assert restricted_lead_audience("吉安县防贫保险工作方案", [], is_confirmed_normal=True)
    assert restricted_lead_audience("重度残疾人护理补贴", [], health_tags=[], is_confirmed_normal=True)

    # Normal rural family with farmland (has_industry_need=True) and extracted topic need_categories
    normal_with_farmland = {
        **normal_with_students,
        "has_industry_need": True,
        "confirmed_out_of_province_work": True,
        "need_categories": ["义务教育保障", "其他教育帮扶", "产业帮扶", "综合保障"],
    }
    has_diff_farm, is_norm_farm = assess_household_difficulty(
        normal_with_farmland,
        "户内耕地 3.00 亩。家庭无突出困难，收入稳定，具备较强的自主应对能力",
    )
    assert has_diff_farm is False and is_norm_farm is True

    # Unlabeled difficulty family (no explicit identities/tags, but low income / high rigid expense)
    unlabeled_diff = {
        "identities": [],
        "poverty_causes": [],
        "health_tags": [],
        "annual_per_capita_income": 7500.0,
        "rigid_expenses": 3500.0,
        "members": [{"role_name": "户主", "age": 52, "health_tags": [], "labor_capacity": "普通劳动力"}],
    }
    has_diff_unl, is_norm_unl = assess_household_difficulty(unlabeled_diff, "")
    assert has_diff_unl is True and is_norm_unl is False


def test_category_match_is_exact_after_normalization():
    """分类匹配必须走归一后精确匹配，不能靠子串模糊命中。"""
    import inspect
    from app.domain.matching import retriever

    src = inspect.getsource(retriever)
    assert "any(c in pm.category_1 for c in inferred_categories)" not in src, \
        "仍存在子串模糊匹配"
    assert "normalize_category(pm.category_1) in inferred_categories" in src or \
           "normalize_category(version[\"pm\"].category_1) in inferred_categories" in src




