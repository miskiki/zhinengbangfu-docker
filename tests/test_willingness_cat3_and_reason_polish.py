"""针对四大精准化改进的单元测试：
1. 模型主导动态抽取农户发展意愿（不写死固定问卷问答）；
2. 政策三级分类（category_3）独立成键与未来发展意愿精准推荐（同时守住规则 3 整户无劳动力红线）；
3. 全户成员均符合时的「符合对象：整户」口径统一；
4. 匹配依据去重合并，消除重复 [成员名] 前缀堆砌。
"""

from __future__ import annotations

from types import SimpleNamespace

from app.domain.conversation.llm_extractor import merge_llm_facts_safely, needs_llm_fact_extraction
from app.domain.matching.policy_taxonomy import compute_benefit_family_key
from app.domain.matching.recommendations import (
    consolidate_matched_reasons,
    normalize_whole_household_beneficiaries,
)
from app.domain.survey.interpreter import SurveyInterpreter
from app.domain.survey.optimizer import SurveyOptimizer


def test_dynamic_llm_survey_intent_without_fixed_template():
    """验证非固定模板表述的发展意愿可触发大模型抽取，并通过 merge_llm_facts_safely 动态生成 survey_profile。"""
    raw_text = (
        "江西省吉安市泰和县脱贫户张大伟（45岁，普通劳动力），配偶王丽（43岁，普通劳动力）。\n"
        "入户访谈：张大伟表示接下来打算流转山地发展黄精中药材和脐橙种植，王丽想养几箱中蜂并参加电商直播培训，还计划添置一台微耕机。"
    )
    should_call, triggers = needs_llm_fact_extraction(raw_text)
    assert should_call is True
    assert "SURVEY_WILLINGNESS_PRESENT" in triggers

    eligibility_facts = {
        "region": "泰和县",
        "identities": ["脱贫户/脱贫人口"],
        "members": [
            {"member_ref_id": "P01", "role_name": "张大伟（户主）", "age": 45, "labor_capacity": "普通劳动力"},
            {"member_ref_id": "P02", "role_name": "王丽（配偶）", "age": 43, "labor_capacity": "普通劳动力"},
        ],
    }
    extracted_facts = dict(eligibility_facts)
    clues = {
        "ambiguous_identities": [],
        "uncertain_needs": [],
        "intent_signals": [],
        "resolved_needs": [],
        "already_received_benefits": [],
        "conflicts": [],
        "query_terms": [],
        "missing_hints": [],
    }
    llm_payload = {
        "household_portrait": "泰和县2人脱贫户，均有普通劳动力，计划发展特色种养与电商",
        "future_willingness_hints": ["发展黄精和脐橙种植", "养殖中蜂", "电商直播培训", "购置微耕机"],
        "survey_intent": {
            "has_willingness": True,
            "planting_items": ["黄精", "脐橙"],
            "breeding_items": ["中蜂"],
            "skill_topics": ["电商直播"],
            "other_future_topics": ["农机购置"],
            "loan_intent": True,
            "member_intents": [
                {"member": "张大伟", "income_way": "FARMING", "planting_items": ["黄精", "脐橙"], "other_topics": ["农机购置"]},
                {"member": "王丽", "income_way": "FARMING", "breeding_items": ["中蜂"], "skill_topics": ["电商直播"]},
            ],
        },
    }

    elig_out, ext_out, clues_out, _ = merge_llm_facts_safely(
        raw_text=raw_text,
        eligibility_facts=eligibility_facts,
        extracted_facts=extracted_facts,
        clues=clues,
        evidence_map={},
        llm_payload=llm_payload,
    )
    sp = elig_out.get("survey_profile")
    assert sp and sp["has_survey"] is True
    assert sp["source"] == "LLM_DYNAMIC"
    assert ext_out.get("survey_profile") == sp
    dirs = sp["directives"]
    assert dirs["supplement_planting"] is True
    assert "黄精" in dirs["target_plant_subtypes"] and "脐橙" in dirs["target_plant_subtypes"]
    assert dirs["supplement_breeding"] is True
    assert "中蜂" in dirs["target_breed_subtypes"]
    assert dirs["supplement_skill"] is True
    assert "电商直播" in dirs["target_skill_types"]
    assert dirs["prefer_micro_loan"] is True
    assert "农机购置" in dirs["target_other_topics"]
    assert "产业帮扶" in clues_out["uncertain_needs"]
    assert "金融帮扶" in clues_out["uncertain_needs"]


def test_category3_benefit_key_separation_and_dynamic_optimizer_matching():
    """验证产业帮扶「到户产业奖补」按三级分类独立成键不被误折叠，且优化器精准命中开放式三级品种。"""
    key_oiltea = compute_benefit_family_key("产业帮扶", "种植业", "油茶", "到户产业奖补")
    key_rice = compute_benefit_family_key("产业帮扶", "种植业", "水稻", "到户产业奖补")
    key_beef = compute_benefit_family_key("产业帮扶", "养殖业", "肉牛", "到户产业奖补")
    assert key_oiltea != key_rice
    assert key_oiltea != key_beef
    assert key_oiltea[0] == "INDUSTRY_CROP"

    sp = SurveyInterpreter.merge_llm_survey_intent(
        None,
        {
            "has_willingness": True,
            "planting_items": ["脐橙"],
            "breeding_items": ["中蜂"],
            "other_future_topics": ["农机购置"],
        },
    )
    pm_orange = SimpleNamespace(category_1="产业帮扶", category_2="林果业", category_3="脐橙", canonical_name="产业奖补")
    pm_lily = SimpleNamespace(category_1="产业帮扶", category_2="种植业", category_3="百合", canonical_name="产业奖补")
    pm_bee = SimpleNamespace(category_1="产业帮扶", category_2="养殖业", category_3="蜜蜂", canonical_name="养殖业补助标准")
    pm_mach = SimpleNamespace(category_1="产业帮扶", category_2="农机购置补贴", category_3="微耕机等农机具补贴", canonical_name="中央农机购置与应用补贴")
    empty_pmv = SimpleNamespace(content_text="", conditions_text="")

    delta_o, tag_o = SurveyOptimizer.adjust_retrieval_score(pm=pm_orange, pmv=empty_pmv, survey_profile=sp, family_facts={})
    delta_l, tag_l = SurveyOptimizer.adjust_retrieval_score(pm=pm_lily, pmv=empty_pmv, survey_profile=sp, family_facts={})
    delta_b, tag_b = SurveyOptimizer.adjust_retrieval_score(pm=pm_bee, pmv=empty_pmv, survey_profile=sp, family_facts={})
    delta_m, tag_m = SurveyOptimizer.adjust_retrieval_score(pm=pm_mach, pmv=empty_pmv, survey_profile=sp, family_facts={})

    assert tag_o == "SUPPLEMENT_PLANTING_EXACT" and delta_o > 0
    assert tag_l is None and delta_l == 0.0  # 冲突三级品种不误增补
    assert tag_b == "SUPPLEMENT_BREEDING_EXACT" and delta_b > 0
    assert tag_m == "SUPPLEMENT_OTHER_FUTURE" and delta_m > 0


def test_normalize_whole_household_beneficiaries_unification():
    """验证全户成员均符合时统一归一为整户，部分成员符合与残缺成员抽取时保留个体名单。"""
    members_3 = [
        {"member_ref_id": "P01", "role_name": "熊焕银（户主）"},
        {"member_ref_id": "P02", "role_name": "熊可欣（之孙女）"},
        {"member_ref_id": "P03", "role_name": "熊谟聪（之孙子）"},
    ]

    # 1. 户级政策（beneficiaries=[]）统一为「整户」
    bens_fam, is_wh_fam = normalize_whole_household_beneficiaries([], members_3, household_size=3)
    assert is_wh_fam is True
    assert bens_fam == [{"member_ref_id": "ALL", "role_name": "整户"}]

    # 2. 个人级政策 3 人全部符合 -> 统一为「整户」
    all_3_bens = [
        {"member_ref_id": "P01", "role_name": "熊焕银（户主）"},
        {"member_ref_id": "P02", "role_name": "熊可欣（之孙女）"},
        {"member_ref_id": "P03", "role_name": "熊谟聪（之孙子）"},
    ]
    bens_all, is_wh_all = normalize_whole_household_beneficiaries(all_3_bens, members_3, household_size=3)
    assert is_wh_all is True
    assert bens_all == [{"member_ref_id": "ALL", "role_name": "整户"}]

    # 3. 个人级政策仅 2 名学生符合 -> 保持 2 人名单
    two_students = [
        {"member_ref_id": "P02", "role_name": "熊可欣（之孙女）"},
        {"member_ref_id": "P03", "role_name": "熊谟聪（之孙子）"},
    ]
    bens_sub, is_wh_sub = normalize_whole_household_beneficiaries(two_students, members_3, household_size=3)
    assert is_wh_sub is False
    assert [b["role_name"] for b in bens_sub] == ["熊可欣（之孙女）", "熊谟聪（之孙子）"]

    # 4. 家庭人口 3 人但仅解析出 1 人时，不得把单人误合并为整户
    bens_partial, is_wh_partial = normalize_whole_household_beneficiaries(
        [{"member_ref_id": "P01", "role_name": "熊焕银（户主）"}],
        [{"member_ref_id": "P01", "role_name": "熊焕银（户主）"}],
        household_size=3,
    )
    assert is_wh_partial is False
    assert [b["role_name"] for b in bens_partial] == ["熊焕银（户主）"]


def test_consolidate_matched_reasons_deduplicates_member_prefixes():
    """验证多成员共同符合、整户符合与多成员差异条件三种场景下的匹配依据去重合并效果。"""
    # 场景1：用户反馈典型案例（2名高中生各自带 4 条重复 [成员名] 前缀 + 双边依据）
    raw_students = [
        "[熊可欣（之孙女）] 属地符合（新建区）",
        "[熊可欣（之孙女）] 身份符合（低保对象）",
        "[熊可欣（之孙女）] 家庭有在校就读学生",
        "[熊可欣（之孙女）] 就读学段匹配（高中）",
        "[熊谟聪（之孙子）] 属地符合（新建区）",
        "[熊谟聪（之孙子）] 身份符合（低保对象）",
        "[熊谟聪（之孙子）] 家庭有在校就读学生",
        "[熊谟聪（之孙子）] 就读学段匹配（高中）",
        "[熊可欣（之孙女）] 家庭依据：「在读普通高中一年级学费住宿费4000元/年」 ↔ 政策条款：「对象：防止返贫致贫对象」",
    ]
    out_students = consolidate_matched_reasons(
        raw_students,
        beneficiaries=[
            {"member_ref_id": "P02", "role_name": "熊可欣（之孙女）"},
            {"member_ref_id": "P03", "role_name": "熊谟聪（之孙子）"},
        ],
        is_whole_household=False,
    )
    assert len(out_students) == 3
    assert out_students[0] == "属地符合（新建区）、身份符合（低保对象）"
    assert out_students[1] == "熊可欣（之孙女）、熊谟聪（之孙子）：就读学段匹配（高中）"
    assert out_students[2].startswith("家庭依据：") and "政策条款：" in out_students[2]
    assert all("家庭有在校就读学生" not in r for r in out_students)
    assert all("[熊可欣" not in r and "[熊谟聪" not in r for r in out_students)

    # 场景2：整户符合
    raw_whole = [
        "[发展意愿增补] 成员张某计划种植油茶",
        "[张某（户主）] 属地符合（泰和县）",
        "[张某（户主）] 身份符合（脱贫户/脱贫人口）",
        "[李某（配偶）] 属地符合（泰和县）",
        "[李某（配偶）] 身份符合（脱贫户/脱贫人口）",
    ]
    out_whole = consolidate_matched_reasons(
        raw_whole,
        beneficiaries=[{"member_ref_id": "ALL", "role_name": "整户"}],
        is_whole_household=True,
    )
    assert out_whole[0].startswith("[发展意愿增补]")
    assert out_whole[1] == "整户符合：属地符合（泰和县）、身份符合（脱贫户/脱贫人口）"

    # 场景3：不同成员命中不同个体条件（分别一行，不重复方括号）
    raw_diff = [
        "[张三（户主）] 属地符合（新建区）",
        "[张三（户主）] 健康状况匹配（患有大病）",
        "[李四（配偶）] 属地符合（新建区）",
        "[李四（配偶）] 特定受众符合（重度残疾）",
    ]
    out_diff = consolidate_matched_reasons(
        raw_diff,
        beneficiaries=[
            {"member_ref_id": "P01", "role_name": "张三（户主）"},
            {"member_ref_id": "P02", "role_name": "李四（配偶）"},
        ],
        is_whole_household=False,
    )
    assert out_diff == [
        "属地符合（新建区）",
        "张三（户主）：健康状况匹配（患有大病）",
        "李四（配偶）：特定受众符合（重度残疾）",
    ]
