import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.domain.conversation.extractor import HouseholdFactExtractor
from app.domain.conversation.fact_admission import admit_household_facts


def test_report_facts_survive_a_question_and_followup():
    facts, evidence, questions = admit_household_facts([
        "莲花县村民，1人。户主，60岁，患慢性肾衰竭，想了解医疗救助。"
        "家庭年收入 14853.62 元，家庭人均收入 14853.62 元。刚性支出：总金额 7100 元。",
        "还有其他帮扶政策吗？",
    ])
    assert facts["members"][0]["age"] == 60 and facts["has_medical_need"]
    assert facts["household_size"] == 1
    assert facts["annual_per_capita_income"] == "14853.62"
    assert facts["rigid_expenses"] == "7100"
    assert "刚性支出" in evidence["rigid_expenses"]
    assert not questions


def test_qualification_rejects_queries_and_inconsistent_members():
    facts, evidence, questions = admit_household_facts([
        "全家1人。想了解低保怎么申请。准备去省外务工。父亲70岁，儿子25岁。"
    ])
    assert not facts["identities"] and not facts["members"]
    assert "confirmed_out_of_province_work" not in facts
    assert questions and not any(key.startswith("member:") for key in evidence)


def test_qualification_keeps_original_evidence_and_member_updates():
    facts, evidence, questions = admit_household_facts([
        "萍乡市莲花县村民，1人。某某，户主，60岁，患慢性肾衰竭。低保金 100 元。",
        "户主已参加城乡居民养老保险。",
    ])
    assert facts["region"] == "莲花县" and facts["identities"] == ["低保对象"]
    assert facts["members"][0]["age"] == 60
    assert facts["members"][0]["pension_insurance_enrolled"] is True
    assert evidence["member:户主:age"].find("60岁") >= 0
    assert not questions


def test_structured_single_household_does_not_invent_members_or_needs():
    facts = HouseholdFactExtractor.extract_facts_from_segment(
        "一、家庭基本情况：\n萍乡市莲花县村民，1 人。\n"
        "某某，户主，60 岁，患慢性肾衰竭，每周去医院透析，无劳动力，未就业。\n"
        "二、三保障：\n1. 义务教育：不存在义务教育阶段失学或辍学学生。\n"
        "2. 住房保障：住房类型为自建房，设施破旧。\n"
        "三、家庭收入：\n生产经营净收入 1600 元；低保金 7580 元。\n"
        "四、突出困难：\n家庭突出困难为因病。"
    )
    assert [(member["role_name"], member["age"]) for member in facts["members"]] == [("户主", 60)]
    assert facts["has_student"] is None
    assert not facts["has_industry_need"]
    assert not facts["has_housing_need"]
    assert facts["identities"] == ["低保对象"]
    assert facts["poverty_causes"] == ["因病"]
    assert facts["need_categories"] == ["健康帮扶", "综合保障"]


def test_members_remain_separate_and_followup_preserves_age():
    extract = HouseholdFactExtractor.extract_facts_from_segment
    facts = extract("父亲70岁，儿子25岁，儿子有残疾。")
    updated = extract("父亲已参加城乡居民养老保险。", facts)
    father, son = updated["members"]
    assert father["age"] == 70 and father["pension_insurance_enrolled"] is True
    assert not father["health_tags"]
    assert son["age"] == 25 and son["health_tags"] == ["残疾"]



def test_evidence_survives_question_punctuation_and_numbered_members():
    from app.domain.conversation.fact_admission import admit_household_facts

    facts, _, _ = admit_household_facts([
        "户主49岁，江西户籍，享受低保，可以办理什么补贴吗？"
    ])
    assert facts["members"][0]["age"] == 49
    assert facts["members"][0]["jiangxi_hukou"] is True
    assert facts["members"][0]["receives_dibao"] is True

    facts, _, _ = admit_household_facts([
        "全家2人。成员1：49岁。江西户籍。未参加职工养老保险。成员2：17岁。正在读高中。"
    ])
    adult, pupil = facts["members"]
    assert adult["jiangxi_hukou"] is True and adult["employee_pension_enrolled"] is False
    assert pupil["is_student"] is True and pupil["education_stages"] == ["高中"]


def test_household_labor_capacity_not_polluted_by_single_no_labor_member():
    """单个无劳动力成员不得把整个家庭打成无劳动力。"""
    from app.domain.conversation.extractor import HouseholdFactExtractor

    text = (
        "一、家庭基本情况：\n"
        "张三,户主，40岁，健康，普通劳动力，已就业，务工就业渠道为自行外出务工，务工就业地点为省外，已连续务工3个月以上。\n"
        "李四,配偶，38岁，患大病，患病名称肺癌，无劳动力。"
    )
    facts = HouseholdFactExtractor.extract_facts_from_segment(text)
    assert facts["labor_capacity"] != "丧失劳动力,无劳动力"
    assert facts["labor_capacity"] in ("普通劳动力", "弱劳动力或半劳动力")


def test_household_labor_capacity_all_no_labor_stays_no_labor():
    """全员无劳动力时，家庭级仍应是无劳动力。"""
    from app.domain.conversation.extractor import HouseholdFactExtractor

    text = (
        "一、家庭基本情况：\n"
        "王五,户主，75岁，患大病，无劳动力。\n"
        "赵六,配偶，72岁，长期慢性病，无劳动力。"
    )
    facts = HouseholdFactExtractor.extract_facts_from_segment(text)
    assert facts["labor_capacity"] == "丧失劳动力,无劳动力"


def test_member_employment_status_and_stability():
    """成员必须产出就业状态与稳定性，供规则 2 判定。"""
    from app.domain.conversation.extractor import HouseholdFactExtractor

    text = (
        "一、家庭基本情况：\n"
        "张三,户主，40岁，健康，普通劳动力，已就业，务工就业渠道为自行外出务工，务工就业地点为省外，已连续务工3个月以上。\n"
        "李四,配偶，38岁，健康，普通劳动力，未就业。\n"
        "王五,之子，15岁，健康，无劳动力，就读公办学校，在读八年级。"
    )
    facts = HouseholdFactExtractor.extract_facts_from_segment(text)
    members = {m["role_name"]: m for m in facts["members"]}
    assert members["户主"]["employment_status"] == "EMPLOYED"
    assert members["户主"]["employment_stability"] == "STABLE"
    assert members["配偶"]["employment_status"] == "UNEMPLOYED"
    assert members["之子"]["employment_status"] == "NO_LABOR"

