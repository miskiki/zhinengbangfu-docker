"""Unit tests for P0-P2 matching precision optimizations."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.domain.matching.policy_taxonomy import (
    assess_household_farming_facts,
    classify_policy_intent_gate,
    classify_policy_role,
    compute_benefit_family_key,
    detect_mutex_group,
    extract_industry_crops,
    infer_member_education_stages,
)
from app.domain.matching.rule_engine import DeterministicRuleEngine
from app.domain.policy.rule_builder import AutoRuleBuilder


def test_negated_student_pension_policy_not_inverted():
    """'年满16周岁（不含在校学生）' must compile NOT_EQ is_student, never EQ is_student=True."""
    rule = AutoRuleBuilder.build_rule_dsl(
        business_data={
            "policy_name": "城乡居民基本养老保险代缴（补100元基数）",
            "policy_attribute": "倾斜",
            "category_1": "综合保障",
            "applicable_region": "江西省全省",
            "target_group": "低保对象、特困人员、返贫致贫人口、重度残疾人",
            "eligibility_condition": "年满16周岁（不含在校学生）、具有江西省户籍、未参加城镇职工基本养老保险",
        },
        source_ref_id="SRC_TEST_1",
    )
    conds = rule["eligibility"]["all"]
    stu_conds = [c for c in conds if c.get("field") == "person.is_student"]
    assert stu_conds, "Expected NOT_EQ student exclusion condition"
    assert all(c["op"] == "NOT_EQ" for c in stu_conds)

    # A 59yo eligible adult with explicit non-receipt can still be in the contribution phase.
    # （代缴属缴费端，地方经办口径 16-59 周岁；60 岁及以上应走待遇，不在此政策范围。）
    adult_facts = {
        "region": "莲花县",
        "identities": ["低保对象"],
        "pension_insurance_enrolled": True,
        "members": [{"role_name": "户主", "age": 59, "is_student": False, "pension_insurance_enrolled": True,
                     "receives_dibao": True, "jiangxi_hukou": True, "employee_pension_enrolled": False,
                     "receives_pension": False, "health_tags": []}],
    }
    res_adult = DeterministicRuleEngine.evaluate_measure(
        rule_json=rule, approval_state="APPROVED", family_facts=adult_facts
    )
    assert res_adult["eligibility_status"] == "MATCHED_CONDITIONS"
    unknown_student = {**adult_facts, "members": [
        {key: value for key, value in adult_facts["members"][0].items() if key != "is_student"}
    ]}
    pending = DeterministicRuleEngine.evaluate_measure(
        rule_json=rule, approval_state="APPROVED", family_facts=unknown_student,
    )
    assert pending["eligibility_status"] == "PENDING_FACTS"
    assert any("是否在校就读" in label for label in pending["missing_fields"])

    # 12yo primary school student MUST NOT match
    child_only_facts = {
        "region": "莲花县",
        "identities": ["低保对象"],
        "members": [{"role_name": "长子", "age": 12, "is_student": True, "pension_insurance_enrolled": True}],
    }
    res_child = DeterministicRuleEngine.evaluate_measure(
        rule_json=rule, approval_state="APPROVED", family_facts=child_only_facts
    )
    assert res_child["eligibility_status"] == "NOT_MATCHED"


def test_narrow_audience_guards_block_false_positives():
    """Orphan / HIV / reservoir migrant policies must require explicit special_tags."""
    for title, cond in [
        ("艾滋病病毒感染儿童基本生活费", "0-18周岁"),
        ("孤儿基本生活费", "0-18周岁"),
        ("水库移民直补标准", "脱贫户"),
    ]:
        rule = AutoRuleBuilder.build_rule_dsl(
            business_data={
                "policy_name": title,
                "policy_attribute": "普惠",
                "category_1": "综合保障",
                "applicable_region": "德兴市",
                "target_group": title,
                "eligibility_condition": cond,
                "labor_age_range": "0-18" if "儿童" in title or "孤儿" in title else "",
            },
            source_ref_id="SRC_TEST_2",
        )
        non_matching_family = {
            "region": "德兴市",
            "identities": ["特困人员", "脱贫户/脱贫人口"],
            "members": [{"role_name": "长子", "age": 17, "health_tags": ["残疾"]}],
        }
        res = DeterministicRuleEngine.evaluate_measure(
            rule_json=rule, approval_state="APPROVED", family_facts=non_matching_family
        )
        assert res["eligibility_status"] == "NOT_MATCHED", f"{title} should not match non-eligible family"


def test_dirty_age_range_sanitization():
    """Weird ranges like 1-111 / 16-100 are dropped; elderly 6-120 is sanitized to >=60."""
    rule_generic = AutoRuleBuilder.build_rule_dsl(
        business_data={
            "policy_name": "一次性求职创业补贴",
            "category_1": "就业帮扶",
            "applicable_region": "安义县",
            "labor_age_range": "16-100",
        },
        source_ref_id="SRC_AGE_1",
    )
    assert not any(c["field"] == "person.age" for c in rule_generic["eligibility"]["all"])

    rule_elderly = AutoRuleBuilder.build_rule_dsl(
        business_data={
            "policy_name": "经济困难老年人失能护理补贴",
            "category_1": "综合保障",
            "applicable_region": "德兴市",
            "labor_age_range": "6-120",
        },
        source_ref_id="SRC_AGE_2",
    )
    age_cond = next(c for c in rule_elderly["eligibility"]["all"] if c["field"] == "person.age")
    assert age_cond["min"] == 60
    # 46yo householder must NOT match elderly subsidy
    res_46 = DeterministicRuleEngine.evaluate_measure(
        rule_json=rule_elderly,
        approval_state="APPROVED",
        family_facts={"region": "德兴市", "members": [{"role_name": "户主", "age": 46}]},
    )
    assert res_46["eligibility_status"] == "NOT_MATCHED"


def test_education_stage_prevents_cross_stage_overflow():
    """Primary school student (age 10) matches 义务教育, NOT 研究生 or 高中 or 学前."""
    rule_grad = AutoRuleBuilder.build_rule_dsl(
        business_data={
            "policy_name": "高等教育—研究生国家助学金",
            "category_1": "其他教育帮扶",
            "applicable_region": "江西省全省",
            "target_group": "家庭经济困难全日制研究生",
        },
        source_ref_id="SRC_EDU_1",
    )
    rule_primary = AutoRuleBuilder.build_rule_dsl(
        business_data={
            "policy_name": "义务教育阶段家庭经济困难学生生活补助",
            "category_1": "义务教育保障",
            "applicable_region": "广丰区",
            "target_group": "脱贫户在校学生",
        },
        source_ref_id="SRC_EDU_2",
    )
    fam_primary = {
        "region": "广丰区",
        "identities": ["脱贫户/脱贫人口"],
        "has_student": True,
        "members": [{"role_name": "长子", "age": 10, "is_student": True, "education_stages": ["小学"]}],
    }
    assert infer_member_education_stages(age=10, is_student=True) == ["小学"]
    res_grad = DeterministicRuleEngine.evaluate_measure(
        rule_json=rule_grad, approval_state="APPROVED", family_facts=fam_primary
    )
    assert res_grad["eligibility_status"] == "NOT_MATCHED"

    res_primary = DeterministicRuleEngine.evaluate_measure(
        rule_json=rule_primary, approval_state="APPROVED", family_facts=fam_primary
    )
    assert res_primary["eligibility_status"] == "MATCHED_CONDITIONS"


def test_industry_crop_and_policy_role_and_benefit_family_folding():
    """Verify crop matching, reference/employer role filtering, benefit family folding, and mutex groups."""
    assert classify_policy_role("重特大疾病医疗保险和救助制度（省级母文件）") == "REFERENCE_POLICY"
    assert classify_policy_role("防止返贫动态监测帮扶工作指南（程序性规则）") == "REFERENCE_POLICY"
    assert classify_policy_role("帮扶车间吸纳就业补助（省级口径）") == "EMPLOYER_SIDE"
    assert classify_policy_role("最低生活保障标准") == "ACTIONABLE_HOUSEHOLD"

    # County & Provincial low-income policies map to the exact same benefit family key
    k1 = compute_benefit_family_key("综合保障", "", "", "最低生活保障标准")
    k2 = compute_benefit_family_key("综合保障", "", "", "农村低保保障标准")
    k3 = compute_benefit_family_key("综合保障", "", "", "2026年城乡低保省定标准")
    assert k1 == k2 == k3 == ("BENEFIT_FAMILY", "低保标准")

    # County & Provincial Yulu Plan map to same family key
    y1 = compute_benefit_family_key("其他教育帮扶", "", "", "雨露计划")
    y2 = compute_benefit_family_key("其他教育帮扶", "", "", "雨露计划补助操作细则（赣农字〔2025〕71号）")
    assert y1 == y2 == ("BENEFIT_FAMILY", "雨露计划")

    # Different industry crops keep distinct keys
    c1 = compute_benefit_family_key("产业帮扶", "养殖业", "鸡", "重点帮扶人口产业差异化奖补")
    c2 = compute_benefit_family_key("产业帮扶", "种植业", "茶叶", "重点帮扶人口产业差异化奖补")
    assert c1 != c2

    # Mutex group detection
    assert detect_mutex_group("特困人员照料护理补贴—一类区域")[0] == "特困照料护理区域档"
    assert detect_mutex_group("特困人员照料护理补贴—三类区域")[0] == "特困照料护理区域档"
    assert extract_industry_crops(title="肉牛新增存栏奖补标准") == ["牛"]


def test_strict_student_stage_isolation_and_non_boarding_rule():
    """High school and college students must never match preschool/primary/junior boarding subsidies."""
    rule_non_boarding = AutoRuleBuilder.build_rule_dsl(
        business_data={
            "policy_name": "非寄宿生义务教育家庭经济困难学生生活补助",
            "category_1": "义务教育保障",
            "applicable_region": "井冈山市",
            "target_group": "非寄宿生义务教育家庭经济困难学生",
            "eligibility_condition": "义务教育阶段非寄宿困难学生",
        },
        source_ref_id="SRC_EDU_NB",
    )
    conds = rule_non_boarding["eligibility"]["all"]
    assert any(c["field"] == "person.is_student" and c["op"] == "EQ" for c in conds)
    assert any(c["field"] == "person.education_stage" and set(c["value"]) == {"小学", "初中"} for c in conds)

    rule_preschool = AutoRuleBuilder.build_rule_dsl(
        business_data={
            "policy_name": "学前教育资助",
            "category_1": "其他教育帮扶",
            "applicable_region": "井冈山市",
            "target_group": "在园家庭经济困难儿童",
        },
        source_ref_id="SRC_EDU_PRE",
    )
    rule_highschool = AutoRuleBuilder.build_rule_dsl(
        business_data={
            "policy_name": "普通高中国家助学金",
            "category_1": "其他教育帮扶",
            "applicable_region": "井冈山市",
            "target_group": "普通高中家庭经济困难学生",
        },
        source_ref_id="SRC_EDU_HS",
    )

    high_school_fam = {
        "region": "井冈山市",
        "identities": ["低保对象"],
        "has_student": True,
        "members": [{"role_name": "长子", "age": 17, "is_student": True, "education_stages": ["高中"]}],
    }
    college_fam = {
        "region": "井冈山市",
        "identities": ["低保对象"],
        "has_student": True,
        "members": [{"role_name": "长女", "age": 20, "is_student": True, "education_stages": ["本专科"]}],
    }
    # High schooler cannot match compulsory non-boarding or preschool
    assert DeterministicRuleEngine.evaluate_measure(rule_json=rule_non_boarding, approval_state="APPROVED", family_facts=high_school_fam)["eligibility_status"] == "NOT_MATCHED"
    assert DeterministicRuleEngine.evaluate_measure(rule_json=rule_preschool, approval_state="APPROVED", family_facts=high_school_fam)["eligibility_status"] == "NOT_MATCHED"
    assert DeterministicRuleEngine.evaluate_measure(rule_json=rule_highschool, approval_state="APPROVED", family_facts=high_school_fam)["eligibility_status"] == "MATCHED_CONDITIONS"

    # College student cannot match high school, compulsory, or preschool
    assert DeterministicRuleEngine.evaluate_measure(rule_json=rule_highschool, approval_state="APPROVED", family_facts=college_fam)["eligibility_status"] == "NOT_MATCHED"
    assert DeterministicRuleEngine.evaluate_measure(rule_json=rule_non_boarding, approval_state="APPROVED", family_facts=college_fam)["eligibility_status"] == "NOT_MATCHED"
    assert DeterministicRuleEngine.evaluate_measure(rule_json=rule_preschool, approval_state="APPROVED", family_facts=college_fam)["eligibility_status"] == "NOT_MATCHED"


def test_non_substantive_admin_and_farming_and_willingness_gates():
    """Verify non-substantive policies (劝返/控辍保学), farming facts, and willingness intent gates."""
    assert classify_policy_role("劝返") == "NON_SUBSTANTIVE_ADMIN"
    assert classify_policy_role("控辍保学标准") == "NON_SUBSTANTIVE_ADMIN"
    assert classify_policy_role('返乡就业帮扶"1131"服务') == "NON_SUBSTANTIVE_ADMIN"
    assert classify_policy_role("5+2就业之家一站式就业服务") == "NON_SUBSTANTIVE_ADMIN"

    # Non-farming vs farming household
    assert assess_household_farming_facts({"has_industry_need": False}, "户主在城里务工，无耕地，不务农") is False
    assert assess_household_farming_facts({"has_industry_need": False}, "户内耕地 3.00 亩，种植水稻") is True

    # Intent gates
    assert classify_policy_intent_gate("农机购置补贴", "生产生活条件改善") == "AGRI_EQUIPMENT"
    assert classify_policy_intent_gate("帮扶小额信贷贴息", "金融帮扶") == "FINANCE_LOAN"
    assert classify_policy_intent_gate("创业培训补贴标准", "就业帮扶") == "ENTREPRENEURSHIP"
    assert classify_policy_intent_gate("就业技能培训补贴标准", "就业帮扶") == "SKILL_TRAINING"
    assert classify_policy_intent_gate("公益性岗位安置", "公益岗位帮扶") == "PUBLIC_JOB"
    assert classify_policy_intent_gate("省外务工交通补贴", "就业帮扶") == "MIGRANT_TRANSPORT"
    assert classify_policy_intent_gate("一次性求职补贴", "就业帮扶") == "JOB_SEEKING"
    assert classify_policy_intent_gate("结直肠癌筛查（40-65岁）", "健康帮扶") == "HEALTH_SCREENING"
    assert classify_policy_intent_gate("倾斜救助", "健康帮扶") == "TILTED_MEDICAL_AID"


def test_maternal_newborn_screening_water_and_disaster_guards():
    """Maternal, newborn, cancer screening, water, and disaster policies must enforce strict guards."""
    rule_ms = AutoRuleBuilder.build_rule_dsl(
        business_data={
            "policy_name": "民生实事",
            "category_1": "健康帮扶",
            "applicable_region": "新建区",
            "target_group": "所有农户",
            "eligibility_condition": "1.妊娠11-14周的孕妇。2.妊娠16-24周及30-34周的孕妇。",
        },
        source_ref_id="SRC_MS_1",
    )
    rule_nb = AutoRuleBuilder.build_rule_dsl(
        business_data={
            "policy_name": "免费新生儿听力筛查",
            "category_1": "健康帮扶",
            "applicable_region": "安远县",
            "target_group": "所有农户",
            "eligibility_condition": "新生儿",
        },
        source_ref_id="SRC_NB_1",
    )
    rule_crc = AutoRuleBuilder.build_rule_dsl(
        business_data={
            "policy_name": "结直肠癌筛查（40-65岁）",
            "category_1": "健康帮扶",
            "applicable_region": "江西省全省",
            "target_group": "经认定符合条件的困难患者",
        },
        source_ref_id="SRC_CRC_1",
    )
    assert any(c["field"] == "person.age" and c["min"] == 40 and c["max"] == 65 for c in rule_crc["eligibility"]["all"])

    ordinary_adult_fam = {
        "region": "新建区",
        "identities": ["低保对象"],
        "has_medical_need": True,
        "members": [{"role_name": "户主", "age": 72, "health_tags": ["患有大病"]}],
    }
    assert DeterministicRuleEngine.evaluate_measure(rule_json=rule_ms, approval_state="APPROVED", family_facts=ordinary_adult_fam)["eligibility_status"] == "NOT_MATCHED"
    assert DeterministicRuleEngine.evaluate_measure(rule_json=rule_nb, approval_state="APPROVED", family_facts=ordinary_adult_fam)["eligibility_status"] == "NOT_MATCHED"
    # 72yo is outside 40-65 range for colorectal cancer screening
    assert DeterministicRuleEngine.evaluate_measure(rule_json=rule_crc, approval_state="APPROVED", family_facts=ordinary_adult_fam)["eligibility_status"] == "NOT_MATCHED"

    # Family with a 0yo newborn (48h, before discharge) DOES match newborn screening
    newborn_fam = {
        "region": "安远县",
        "has_medical_need": True,
        "members": [{"role_name": "次女", "age": 0, "newborn": True, "birth_age_hours": 48, "discharged": False, "health_tags": []}],
    }
    assert DeterministicRuleEngine.evaluate_measure(rule_json=rule_nb, approval_state="APPROVED", family_facts=newborn_fam)["eligibility_status"] == "MATCHED_CONDITIONS"

    # Water & disaster policies do not match families with no water/disaster need
    rule_water = AutoRuleBuilder.build_rule_dsl(
        business_data={"policy_name": "进贤县农村饮水", "category_1": "饮水安全保障", "applicable_region": "进贤县"},
        source_ref_id="SRC_W_1",
    )
    assert DeterministicRuleEngine.evaluate_measure(
        rule_json=rule_water,
        approval_state="APPROVED",
        family_facts={"region": "进贤县", "has_water_need": False, "household_size": 3},
    )["eligibility_status"] == "NOT_MATCHED"


def test_leping_archive_student_recognition_and_dialogue_batch_parity():
    """Verify JX-SIM-017 (乐平市李金林家庭) never treats employed 18yo son as pending student, matches 20yo college daughter, and keeps dialogue/batch 100% identical."""
    from types import SimpleNamespace
    from app.domain.conversation.extractor import HouseholdFactExtractor
    from app.domain.conversation.fact_admission import admit_household_facts
    from app.domain.matching.recommender_service import BatchFamilyInput, _build_batch_family_facts
    from app.domain.policy.qualification_rules import effective_matching_rule

    raw_017 = """景德镇市-乐平市-双田镇-耆德村
一、家庭基本情况：
耆德村村民，4 人。
李豪爵,之子，18岁，健康，普通劳动力，已就业，务工就业渠道为自行外出务工，务工就业地点为省外，已连续务工3个月以上。
余爱菊,配偶，41岁，健康，普通劳动力，未就业。
李金林,户主，44岁，患大病，患病名称肝癌，已住院，存在后续医疗费用（100000元/年），是家庭主要劳动力，弱劳动力或半劳动力，未就业。
李玉荣,之女，20岁，健康，无劳动力，就读民办学校，在读本科三年级，学费和住宿费开支26900元/年。
二、“三保障”和饮水安全：
1.义务教育：不存在义务教育阶段失学或辍学学生。
2.住房保障：住房类型为自建房，属于安全住房。
3.基本医疗：整户共4人，其中4人已参加城乡居民医疗保险（含职工医保），0人未参加城乡居民医疗保险（含职工医保）。
4.安全饮水：饮水取水方式为：井水，不存在饮水安全问题。
三、家庭收入和刚性支出：
家庭年收入33999.76元，家庭人均收入-23225.06元。具体组成：
1.工资性收入：总收入7000.00元，其中：李豪爵务工2月，务工收入7000元；。
2.生产经营性收入：总收入0元，总支出0元，净收入0元。
3.转移性收入：总收入26999.76元，其中：低保金18000元；其他转移性收入8999.76元；。
4.财产性收入：总收入0元。
5.刚性支出：总金额126900.00元，其中：教育26900.00元；医疗100000元；。
四、突出困难和自主应对能力：
家庭突出困难为因病、因学，有自主应对能力，家庭成员中无公职人员，无商品房或门面，未持有汽车，存款金额范围为0-5（含）万元，非共同生活法定赡养义务人无赡养能力。"""

    seg_facts = HouseholdFactExtractor.extract_facts_from_segment(raw_017)
    dialogue_elig, _, _ = admit_household_facts(seg_facts["raw_history"])
    batch_free_ext, batch_free_elig, _, _ = _build_batch_family_facts(
        BatchFamilyInput(family_id="JX-SIM-017", raw_text=raw_017)
    )
    batch_roster_ext, batch_roster_elig, _, _ = _build_batch_family_facts(
        BatchFamilyInput(
            family_id="JX-SIM-017",
            region="江西省-景德镇市-乐平市-双田镇-耆德村",
            raw_text=raw_017,
            members=[
                {"role_name": "李豪爵（之子）", "age": 18, "is_student": False},
                {"role_name": "余爱菊（配偶）", "age": 41, "is_student": False},
                {"role_name": "李金林（户主）", "age": 44, "is_student": False},
                {"role_name": "李玉荣（之女）", "age": 20, "is_student": True, "education_stage": "本专科"},
            ],
        )
    )
    assert batch_free_elig == batch_roster_elig
    assert batch_free_ext["summary_text"] == batch_roster_ext["summary_text"]

    by_name = {m["role_name"]: m for m in dialogue_elig["members"]}
    assert by_name["李豪爵（之子）"]["is_student"] is False
    assert by_name["李豪爵（之子）"]["confirmed_out_of_province_work"] is True
    assert by_name["李豪爵（之子）"]["out_of_province_work_months"] == 3
    assert by_name["余爱菊（配偶）"]["is_student"] is False
    assert by_name["李金林（户主）"]["is_student"] is False
    assert by_name["李玉荣（之女）"]["is_student"] is True
    assert by_name["李玉荣（之女）"]["education_stages"] == ["本专科"]

    # 高考入学补助 with dirty 16-19 Excel age range must match 20yo college student 李玉荣, not 18yo employed 李豪爵
    gaokao_stored = {
        "schema_version": "1.2",
        "scope": "PERSON",
        "eligibility": {
            "all": [
                {"op": "REGION_APPLIES", "field": "family.region", "value": ["乐平市"]},
                {"op": "IN", "field": "family.identities", "value": ["低保对象", "脱贫户/脱贫人口"]},
                {"op": "BETWEEN", "field": "person.age", "min": 16, "max": 19},
                {"op": "EQ", "field": "person.is_student", "value": True},
                {"op": "IN", "field": "person.education_stage", "value": ["本专科"]},
            ]
        },
    }
    gaokao_ver = SimpleNamespace(
        target_groups_text="低保对象、脱贫户家庭大学新生",
        conditions_text="考入全日制普通高等院校本专科在读学生",
        content_text="给予高考入学补助",
    )
    gaokao_rule = effective_matching_rule(gaokao_stored, "高考入学补助", gaokao_ver)
    gaokao_res = DeterministicRuleEngine.evaluate_measure(
        rule_json=gaokao_rule, approval_state="APPROVED", family_facts=batch_free_elig
    )
    assert gaokao_res["eligibility_status"] == "MATCHED_CONDITIONS"
    assert [b["role_name"] for b in gaokao_res["beneficiaries"]] == ["李玉荣（之女）"]

    # 国家助学金 (中职) must be NOT_MATCHED (not pending on 18yo employed 李豪爵)
    zhongzhi_rule = {
        "schema_version": "1.2",
        "scope": "PERSON",
        "eligibility": {
            "all": [
                {"op": "REGION_APPLIES", "field": "family.region", "value": ["乐平市"]},
                {"op": "EQ", "field": "person.is_student", "value": True},
                {"op": "IN", "field": "person.education_stage", "value": ["中职"]},
            ]
        },
    }
    zhongzhi_res = DeterministicRuleEngine.evaluate_measure(
        rule_json=zhongzhi_rule, approval_state="APPROVED", family_facts=batch_free_elig
    )
    assert zhongzhi_res["eligibility_status"] == "NOT_MATCHED"

    # 城乡居民基本养老保险代缴政策 must not ask '是否在校就读' and must attribute all 3 non-student adults
    pension_rule = {
        "schema_version": "1.2",
        "scope": "PERSON",
        "eligibility": {
            "all": [
                {"op": "REGION_APPLIES", "field": "family.region", "value": ["乐平市"]},
                {"op": "IN", "field": "family.identities", "value": ["低保对象"]},
                {"op": "BETWEEN", "field": "person.age", "min": 16, "max": 60},
                {"op": "EQ", "field": "person.pension_insurance_enrolled", "value": True},
                {"op": "NOT_EQ", "field": "person.is_student", "value": True},
            ]
        },
    }
    pension_res = DeterministicRuleEngine.evaluate_measure(
        rule_json=pension_rule, approval_state="APPROVED", family_facts=batch_free_elig
    )
    assert pension_res["eligibility_status"] == "PENDING_FACTS"
    assert pension_res["missing_fields"] == ["城乡居民养老保险参保状态"]
    assert [b["role_name"] for b in pension_res["beneficiaries"]] == [
        "李豪爵（之子）",
        "余爱菊（配偶）",
        "李金林（户主）",
    ]


