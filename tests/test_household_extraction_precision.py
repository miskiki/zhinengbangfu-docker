"""家庭信息精准抽取与成员/困难/身份识别回归测试。"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.domain.conversation.extractor import HouseholdFactExtractor
from app.domain.conversation.fact_admission import admit_household_facts
from app.domain.matching.aid_rules import is_whole_household_no_labor


def test_admit_recognizes_extended_kinship_roles():
    """之祖父、之祖母、之岳母等称谓必须完整识别，不得漏人。"""
    text = (
        "九江市-都昌县-汪墩乡-大桥村\n"
        "一、家庭基本情况：\n"
        "大桥村村民，4人。\n"
        "汪家南，户主，45岁，健康，普通劳动力，已就业。\n"
        "汪卫祖，之祖父，78岁，长期慢性病，无劳动力。\n"
        "王龙凤，之祖母，76岁，健康，无劳动力。\n"
        "苏秀娥，之岳母，72岁，健康，无劳动力。\n"
    )
    facts, _, _ = admit_household_facts([text])
    roles = {m["role_name"] for m in facts["members"]}
    assert roles == {"汪家南（户主）", "汪卫祖（之祖父）", "王龙凤（之祖母）", "苏秀娥（之岳母）"}


def test_admit_does_not_add_unregistered_narrative_relatives():
    """首段已列全具名户籍成员时，第四段自主应对能力提及的未迁入儿媳与孙子不得污染成员列表。"""
    text = (
        "九江市-修水县-西港镇-马祖湖村\n"
        "一、家庭基本情况：\n"
        "马祖湖村村民，4人。\n"
        "梁炜霖，之子，26岁，健康，普通劳动力，已就业。\n"
        "梁欣妮，之女，17岁，健康，无劳动力，在读普通高中三年级。\n"
        "梁泽敏，户主，49岁，患大病，肝癌，弱劳动力或半劳动力。\n"
        "周五花，配偶，47岁，长期慢性病，弱劳动力或半劳动力。\n"
        "四、突出困难和自主应对能力：\n"
        "家庭突出困难为因病，有自主应对能力，其他自主应对能力相关情况为该户户籍人口4人，家庭人口6人，"
        "儿媳赖千敏户籍未迁入，日前其孙子出生。\n"
    )
    facts, _, _ = admit_household_facts([text])
    assert facts["household_size"] == 4
    assert len(facts["members"]) == 4


def test_admit_recognizes_wubao_unsafe_housing_water_and_monitoring():
    """五保金、非安全住房（含危房改造计划）、饮水有问题与纳入监测均必须准确识别。"""
    wubao_text = (
        "鹰潭市-余江区-潢溪镇-桂林村\n"
        "一、家庭基本情况：\n"
        "桂林村村民，1人。\n"
        "朱天生，户主，70岁，长期慢性病，糖尿病，弱劳或半劳动力，未务工。\n"
        "三、家庭收支：\n"
        "转移性收入类型及金额：五保金：11940元；家庭总收入：16171.36元。\n"
        "四、因灾损失：\n无。\n"
    )
    f_wb, _, _ = admit_household_facts([wubao_text])
    assert "特困人员" in f_wb["identities"]
    assert f_wb.get("household_tek_absent") is not True
    assert "因病" in f_wb["poverty_causes"]

    housing_water_text = (
        "萍乡市-芦溪县-芦溪镇-新田村\n"
        "一、家庭基本情况：\n"
        "新田村村民，1人。\n"
        "张某，户主，50岁，健康，普通劳动力。\n"
        "二、“三保障”和饮水安全：\n"
        "2.住房保障：住房类型为自建房，属于非安全住房，住房存在简易房问题，本年度进行过危房改造或纳入危房改造计划。\n"
        "4.安全饮水：饮水有问题：有异味和杂质。\n"
        "五、纳入建议：\n"
        "纳入监测，张某因病丧失劳动能力，同意监测。\n"
    )
    f_hw, _, _ = admit_household_facts([housing_water_text])
    assert f_hw.get("has_housing_need") is True
    assert f_hw.get("housing_safe") is False
    assert f_hw.get("has_water_need") is True
    assert "监测对象(防止返贫致贫对象)" in f_hw["identities"]
    assert "因病" in f_hw["poverty_causes"]


def test_tail_paralysis_update_overrides_stale_labor_for_rule3():
    """末段补充明确写明独居成员突发脑出血瘫痪在床时，必须覆盖旧档弱劳动力并触发规则 3 整户无劳动力判定。"""
    text = (
        "南昌市-湾里管理局-梅岭镇-东昌村\n"
        "一、家庭基本情况：\n"
        "东昌村村民，1人。\n"
        "黄勇，户主，47岁，残疾，肢体残疾，二级残疾，弱劳或半劳动力，自由择业。\n"
        "三、家庭收支：\n"
        "存在教育、医疗等刚性支出：因病：53905.11元。\n"
        "五、纳入建议：\n"
        "纳入监测，黄勇突发脑出血，经抢救现行动能力还未恢复瘫痪在床，现康复住院。\n"
    )
    facts, _, _ = admit_household_facts([text])
    assert len(facts["members"]) == 1
    assert facts["members"][0]["labor_capacity"] == "丧失劳动力,无劳动力"
    assert facts["members"][0]["employment_status"] == "NO_LABOR"
    assert is_whole_household_no_labor(facts) is True
    assert "因病" in facts["poverty_causes"]


def test_format_facts_summary_includes_causes_and_member_details():
    """家庭摘要必须清晰展示致困原因与成员学段/劳动能力等核心信息。"""
    summary = HouseholdFactExtractor.format_facts_summary({
        "region": "安义县",
        "household_size": 2,
        "poverty_causes": ["因病", "因学"],
        "members": [
            {"role_name": "袁志伟（户主）", "age": 41, "health_tags": ["患有大病"], "labor_capacity": "弱劳动力或半劳动力"},
            {"role_name": "袁梦晨（之女）", "age": 15, "is_student": True, "education_stages": ["中职"], "labor_capacity": "丧失劳动力,无劳动力"},
        ],
    })
    assert "致困原因：因病/因学" in summary
    assert "在读中职" in summary
    assert "弱劳动力或半劳动力" in summary


def test_llm_extract_triggers_on_rich_archives_and_merges_portrait_safely():
    """真实业务长档案、自主应对附注及因灾损失模板应触发模型理解，并安全合并画像、诊断与失能更新。"""
    from app.domain.conversation.llm_extractor import merge_llm_facts_safely, needs_llm_fact_extraction

    rich_archive = (
        "鹰潭市-余江区-潢溪镇-桂林村\n"
        "一、家庭基本情况：\n桂林村村民，1人。\n"
        "朱天生，户主，70岁，长期慢性病，糖尿病，未住院，后续医药费1000元，弱劳或半劳动力，未务工。\n"
        "二、“三保障”和饮水安全：\n全家参加城乡居民医保1人，自有住房，不存在义务教育阶段失学辍学，住房饮水无问题。\n"
        "三、家庭收支：\n工资性收入：0元；五保金：11940元；家庭总收入：16171.36元。\n"
        "四、因灾损失：\n无。"
    )
    should_call, reasons = needs_llm_fact_extraction(
        rich_archive, rule_admitted={"region": "余江区", "members": [{"role_name": "朱天生（户主）"}]}
    )
    assert should_call is True
    assert "SUBSTANTIVE_NARRATIVE" in reasons

    elig = {
        "region": "湾里管理局",
        "identities": ["残疾人"],
        "poverty_causes": [],
        "members": [
            {"member_ref_id": "P01", "role_name": "黄勇（户主）", "labor_capacity": "弱劳动力或半劳动力", "health_tags": ["残疾"]}
        ],
    }
    ext = {"need_categories": []}
    clues = {"ambiguous_identities": [], "uncertain_needs": [], "intent_signals": [], "resolved_needs": [], "already_received_benefits": [], "conflicts": [], "query_terms": [], "missing_hints": []}
    ev = {}
    new_elig, new_ext, _, _ = merge_llm_facts_safely(
        raw_text="黄勇突发脑出血瘫痪在床，医疗支出53905元。",
        eligibility_facts=elig,
        extracted_facts=ext,
        clues=clues,
        evidence_map=ev,
        llm_payload={
            "household_portrait": "独居47岁户主突发脑出血瘫痪在床无劳动力，医疗支出5.4万元",
            "poverty_causes": ["因病"],
            "has_medical_need": True,
            "members": [
                {"role_name": "黄勇", "age": "47", "diagnosis": "脑出血", "labor_capacity": "丧失劳动力,无劳动力", "health_tags": ["患有大病"]}
            ],
        },
    )
    assert new_elig["household_portrait"].startswith("独居47岁")
    assert new_ext["household_portrait"] == new_elig["household_portrait"]
    assert "因病" in new_elig["poverty_causes"]
    assert new_elig["members"][0]["age"] == 47
    assert new_elig["members"][0]["diagnosis"] == "脑出血"
    assert new_elig["members"][0]["labor_capacity"] == "丧失劳动力,无劳动力"
    assert new_elig["members"][0]["employment_status"] == "NO_LABOR"


def test_merge_llm_blocks_illness_pollution_on_explicit_healthy_member():
    """模型若误把配偶疾病张冠李戴到原文明确健康的户主身上，合并层必须拦截。"""
    from app.domain.conversation.llm_extractor import merge_llm_facts_safely

    elig = {
        "region": "湾里管理局",
        "members": [
            {"member_ref_id": "P01", "role_name": "张大（户主）", "person_name": "张大", "explicit_healthy": True, "health_tags": []},
            {"member_ref_id": "P02", "role_name": "李二（配偶）", "person_name": "李二", "health_tags": ["患有大病"]},
        ],
    }
    clues = {"ambiguous_identities": [], "uncertain_needs": [], "intent_signals": [], "resolved_needs": [], "already_received_benefits": [], "conflicts": [], "query_terms": [], "missing_hints": []}
    new_elig, _, _, _ = merge_llm_facts_safely(
        raw_text="张大，户主，58岁，健康，普通劳动力。\n李二，配偶，58岁，患大病恶性肿瘤。",
        eligibility_facts=elig,
        extracted_facts={"need_categories": []},
        clues=clues,
        evidence_map={},
        llm_payload={
            "members": [
                {"role_name": "张大（户主）", "diagnosis": "恶性肿瘤", "health_tags": ["患有大病"]},
            ],
        },
    )
    assert new_elig["members"][0]["health_tags"] == []
    assert "diagnosis" not in new_elig["members"][0]


def test_merge_llm_does_not_append_phantom_member_when_named_roster_full():
    """具名户籍成员已满 household_size 时，模型输出合称/未匹配称谓不得追加幽灵成员。"""
    from app.domain.conversation.llm_extractor import merge_llm_facts_safely

    elig = {
        "region": "新建区",
        "household_size": 2,
        "members": [
            {"member_ref_id": "P01", "role_name": "熊焕银（户主）", "person_name": "熊焕银", "is_student": False},
            {"member_ref_id": "P02", "role_name": "熊逸凡（之孙子）", "person_name": "熊逸凡", "is_student": True, "education_stages": ["初中"]},
        ],
    }
    clues = {"ambiguous_identities": [], "uncertain_needs": [], "intent_signals": [], "resolved_needs": [], "already_received_benefits": [], "conflicts": [], "query_terms": [], "missing_hints": []}
    new_elig, _, _, _ = merge_llm_facts_safely(
        raw_text="熊焕银户主72岁，熊逸凡13岁在读初中。",
        eligibility_facts=elig,
        extracted_facts={"need_categories": []},
        clues=clues,
        evidence_map={},
        llm_payload={
            "members": [
                {"role_name": "孙子孙女", "evidence": "在读初中"},
            ],
        },
    )
    assert len(new_elig["members"]) == 2



