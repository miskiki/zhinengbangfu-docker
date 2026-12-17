"""Qualification fields shared by policy compilation and matching.

政策编译与匹配共用的资格条件字段定义，以及从原文中抽取家庭/成员事实的规则函数。
"""

import re

from app.domain.matching.heuristics import HIGH_RETIREMENT_PENSION_YUAN
from app.domain.matching.regions import (
    extract_household_address,
    is_jiangxi_place,
    region_verdict,
)


BOOLEAN_FACTS = {
    "pregnant": "是否妊娠",
    "newborn": "是否为新生儿",
    "discharged": "是否已出院",
    "thalassemia_tested": "是否已做地中海贫血基因检测",
    "boarding": "是否寄宿",
}
NUMBER_FACTS = {
    "gestational_weeks": "孕周",
    "birth_age_hours": "出生后小时数或日龄",
    "business_operation_months": "已正常经营的月数",
    "months_since_graduation": "从高校离校至今的月数",
    "out_of_province_work_months": "本人已在省外稳定务工的月数",
}
MEDICARE_SCHEMES = {
    "employee_medicare": r"(?:城镇)?(?:企业)?职工(?:基本)?(?:医保|医疗保险)",
    "resident_medicare": r"(?:城乡)?居民(?:基本)?(?:医保|医疗保险)",
}
# 经历/行为类事实：只有“做过”才会被记录在家庭档案里。
# 档案没有记载时按“未发生”处理，否则这些政策会永远停留在“待核验”，
# 而用户无论怎么补录都无法消除（因为这类信息本身不在户表口径内）。
# 注意：筛查类（地贫检测、听力初筛）不在此列——"尚未筛查"往往正是补贴的适用情形，
# 缺记载时必须继续按未知处理，不能判为未发生。
_BEHAVIOR_FACTS_ABSENT_IS_FALSE = {
    "first_skill_assessment",
    "skill_assessment_certificate",
    "preemployment_training",
    "first_business",
    "business_in_province",
    "business_operation_months",
}
MEMBER_EVIDENCE_FACTS = {
    "medicare_enrolled": "是否参加基本医保",
    "employee_medicare": "是否参加职工医保",
    "resident_medicare": "是否参加居民医保",
    "long_term_migrant_work": "是否有持续外出务工描述",
    "currently_unemployed": "当前是否未就业",
    "work_channel": "务工就业渠道",
    "work_location": "务工就业地点",
    "home_activity": "是否有明确在家活动描述",
    "disability_certified": "是否持有残疾人证",
    "disability_level": "当前残疾等级",
    "disability_type": "残疾类别",
    "diagnosis": "原文诊断",
    "boarding_fee": "原文住宿费金额",
    "first_skill_assessment": "是否通过初次职业技能鉴定",
    "skill_assessment_certificate": "是否取得鉴定认可的证书",
    "vocational_student": "是否为职业院校在校生",
    "preemployment_training": "是否为劳动预备制人员",
    "skill_subsidy_audience": "是否属于本政策列明的五类人员",
    "skill_assessment_source_verified": "政策库是否已核实鉴定补贴适用条件",
    "receives_dibao": "本人是否享受低保",
    "receives_tek": "本人是否纳入特困供养",
    "jiangxi_hukou": "本人是否具有江西户籍",
    "employee_pension_enrolled": "本人是否参加职工基本养老保险",
    "receives_pension": "本人是否正在领取基本养老保险待遇",
    "pension_contribution_phase": "是否仍处于养老保险缴费阶段",
}
POLICY_FACTS = {
    **BOOLEAN_FACTS, **NUMBER_FACTS, **MEMBER_EVIDENCE_FACTS,
    "hearing_screen_result": "初筛结果或是否漏筛",
    "first_business": "是否首次创业",
    "business_in_province": "是否在江西省内登记经营",
}


FAMILY_POLICY_FACTS = {
    "housing_units": "现有住房套数",
    "housing_hazard_grade": "正式危房鉴定等级",
    "disaster_housing_damage": "住房是否因灾倒塌或损坏",
    "housing_aid_audience": "是否已核实属于该措施规定的农村低收入住房保障对象",
    "household_dibao_absent": "整户是否明确未纳入低保",
    "household_tek_absent": "整户是否明确未纳入特困供养",
    "household_jiangxi_hukou": "整户是否明确具有江西户籍",
    "same_household_register": "是否明确全体成员在同一户口簿",
    "high_retirement_pension": "家庭是否存在企业或单位离退休标准养老金",
}
ADDITIONAL_PERSON_FACTS = {
    "formal_referral": "是否办理规范转诊",
    "in_province_care": "是否在省内就医",
    "triple_medical_settlement": "是否已完成基本医保、大病保险和医疗救助结算",
    "local_income_self_pay_ratio": "结算后政策范围内累计个人自付与原文指定收入基数之比",
    "formal_unit_employment": "是否在企业或单位稳定就业",
    "receiving_unemployment_benefit": "是否正在领取失业保险金",
}


def is_non_employee_insurance_member(member: dict | None, family_facts: dict | None = None) -> bool:
    """Return True when a member's labor/employment profile rules out unit employee insurance absent explicit evidence.

    中文说明：当成员缺乏职工医保/职工养老的明确证据，且其劳动能力、就业状态或年龄明显不符合
    单位职工特征时返回 True，用于把“职工医保/职工养老”类条件判为不成立而非未知。
    """
    if not member:
        return False
    if (
        member.get("employee_medicare") is True
        or member.get("employee_pension_enrolled") is True
        or member.get("formal_unit_employment") is True
        or member.get("receiving_unemployment_benefit") is True
    ):
        return False
    # 已按月领取养老金的到龄人员，可能是职工养老/职工医保退休人员；在无明确险种证据时
    # 不臆断为“非职工”。这里用【年龄+领取事实】这一结构化信号，
    # 取代原先按“整户养老金合计≥18000”推断的做法（该阈值口径错误且无制度依据，已停用）。
    if (member.get("age") or 0) >= 60 and member.get("receives_pension") is True:
        return False
    labor = member.get("labor_capacity") or ""
    work_channel = member.get("work_channel") or ""
    age = member.get("age")
    if (
        re.search(r"无劳动|丧失劳动", labor)
        or member.get("is_student") is True
        or (age is not None and age < 16)
        or (age is not None and age < 18 and member.get("currently_unemployed") is not False)
    ):
        return True
    if member.get("currently_unemployed") is True:
        return True
    if (
        re.search(r"弱劳动|半劳动", labor)
        and not member.get("long_term_migrant_work")
        and not re.search(r"企业|公司|单位|工厂|机关|事业|组织外出", work_channel)
    ):
        return True
    if (
        not member.get("long_term_migrant_work")
        and any(k in work_channel for k in ("公益性岗位", "打零工", "零散务工", "就近打零工", "自由就业", "自由择业", "灵活务工", "自行外出", "其他形式"))
    ):
        return True
    return False


def is_already_known_verification_question(
    question: str,
    eligibility_facts: dict | None,
    beneficiaries: list[dict] | None = None,
) -> bool:
    """判断一条待核验提示是否在家庭/成员已知客观事实中已被明确证实，避免产生虚假待核验。"""
    q = (question or "").strip()
    if not q or not eligibility_facts:
        return False
    members = eligibility_facts.get("members") or []
    ben_roles = {
        str(b.get("role_name") or "").strip()
        for b in (beneficiaries or [])
        if str(b.get("role_name") or "").strip() not in ("", "整户", "全家", "家庭")
    }
    target_members = [m for m in members if str(m.get("role_name") or "").strip() in ben_roles] if ben_roles else list(members)
    if not target_members:
        target_members = list(members)

    # 1. 新生儿身份：0 岁 / 已有出生小时数 / 已有新生儿标签时，不得再追问“是否为新生儿”（但具体的48小时/42天/初筛结果除外）
    if "新生儿" in q and not re.search(r"48小时|42天|初筛|复筛|漏筛|出院|采血|听力", q):
        if any(
            (m.get("age") is not None and m["age"] == 0)
            or m.get("newborn") is True
            or m.get("birth_age_hours") is not None
            or "新生儿" in (m.get("special_tags") or [])
            for m in target_members
        ):
            return True

    # 2. 妊娠状态：已明确记载孕周或妊娠事实，不得再仅追问“是否孕妇/妊娠”（孕周范围或地贫检测除外）
    if re.search(r"是否(?:孕妇|怀孕|处于妊娠|妊娠期)", q) and not re.search(r"孕周|地贫|地中海|检测|筛查", q):
        if any(m.get("pregnant") is True or m.get("gestational_weeks") is not None for m in target_members):
            return True

    # 3. 医保险种：已在目标成员上明确记载居民医保/职工医保/基本医保时，不得重复追问
    if re.search(r"(?:是否|核实).{0,6}(?:参加|参保).{0,6}居民.{0,4}医保|居民基本医疗保险", q):
        if target_members and all(m.get("resident_medicare") is not None for m in target_members):
            return True
    if re.search(r"(?:是否|核实).{0,6}(?:参加|参保).{0,6}职工.{0,4}医保|职工基本医疗保险", q):
        if target_members and all(m.get("employee_medicare") is not None for m in target_members):
            return True
    if re.search(r"(?:是否|核实).{0,6}(?:参加|参保).{0,4}基本医保", q) and "职工" not in q and "居民" not in q:
        if target_members and all(m.get("medicare_enrolled") is not None for m in target_members):
            return True

    # 4. 在校与学段：已明确在读及学段时，不得仅追问“是否在校/就读学段”（寄宿/资助档次等除外）
    if re.search(r"(?:是否|核实).{0,4}(?:在校|在读)|具体就读学段", q) and not re.search(r"寄宿|走读|学籍|档次|学费|资助", q):
        if target_members and all(
            m.get("is_student") is False or (m.get("is_student") is True and bool(m.get("education_stages")))
            for m in target_members
        ):
            return True

    # 5. 年龄门槛：所有目标成员均已有明确年龄时，不得仅追问“年龄是否符合/是否年满X岁”
    if re.search(r"(?:是否|核实).{0,4}(?:年满\d+周?岁|年龄是否|具体年龄)", q):
        if target_members and all(m.get("age") is not None for m in target_members):
            return True

    # 6. 属地：家庭属地已明确，不得再仅追问“家庭所在属地/区县”
    if re.search(r"(?:是否|核实).{0,4}(?:属地|所在县|所在区|所属地区)", q) and eligibility_facts.get("region"):
        return True

    return False


def evaluate_policy_fact(condition, family_facts, member):
    """按条件字段取值并判定 TRUE/FALSE/UNKNOWN，返回 (判定结果, 命中说明, 缺失问题)。

    入参 condition 形如 {"field": "person.age", "op": "GTE", "min": 16}；
    field 前缀决定从家庭事实还是成员事实取值，未知字段或运算符直接抛 ValueError。
    """
    field = condition["field"]
    scope, _, key = field.partition(".")
    definitions = FAMILY_POLICY_FACTS if scope == "family" else {**POLICY_FACTS, **ADDITIONAL_PERSON_FACTS}
    label = condition.get("label") or definitions.get(key) or field
    if scope not in {"family", "person"} or key not in definitions:
        raise ValueError(f"Unsupported policy fact: {field}")
    facts = family_facts if scope == "family" else (member or {})
    value = facts.get(key)
    if key == "receives_dibao" and value is None:
        # 整户被认定为低保对象时，默认每位成员都享受；若已标注为“仅个别成员”则不据此推断
        if "低保对象" in (family_facts.get("identities") or []) and "低保对象" not in (family_facts.get("member_only_identities") or []):
            value = True
        elif family_facts.get("household_dibao_absent") is True:
            value = False
        elif (
            "特困人员" in (family_facts.get("identities") or [])
            and "特困人员" not in (family_facts.get("member_only_identities") or [])
        ):
            # 制度互斥：整户已按特困人员认定且未标注个别成员低保时，成员不享受低保，
            # 直接判不成立，避免对特困户反复追问“是否享受低保”。
            value = False
    if key == "receives_tek" and value is None:
        # 特困供养与低保同理：整户身份可上推到个人，但普通劳动力/在校/已就业等明确情形可反证不成立
        if "特困人员" in (family_facts.get("identities") or []) and "特困人员" not in (family_facts.get("member_only_identities") or []):
            value = True
        elif (
            family_facts.get("household_tek_absent") is True
            or (
                # 制度互斥：整户已认定为低保对象且未标注个别成员特困时，不享受特困供养
                "低保对象" in (family_facts.get("identities") or [])
                and "特困人员" not in (family_facts.get("member_only_identities") or [])
            )
            or facts.get("currently_unemployed") is False
            or facts.get("is_student") is True
            or facts.get("labor_capacity") in ("普通劳动力", "技能劳动力")
        ):
            value = False
    if key == "jiangxi_hukou" and value is None:
        value = family_facts.get("household_jiangxi_hukou")
    if key == "pension_contribution_phase":
        # 已领取养老金、在校生或未满 16 岁不可能处于缴费阶段；其余按“未领取/未满 60 岁”推定仍在缴费
        receiving = facts.get("receives_pension")
        if receiving is True or facts.get("is_student") is True or (facts.get("age") is not None and facts["age"] < 16):
            return "FALSE", "", ""
        if (facts.get("pension_contribution_phase") is True or receiving is False
                or (facts.get("age") is not None and facts["age"] < 60)):
            return "TRUE", "养老保险缴费阶段符合", ""
        return "UNKNOWN", "", "是否已领取养老金或仍需缴费"
    if key in MEDICARE_SCHEMES and facts.get("medicare_enrolled") is False:
        value = False
    if value is None and scope == "person":
        if key == "medicare_enrolled" and (
            facts.get("resident_medicare") is True
            or facts.get("employee_medicare") is True
        ):
            value = True
        elif key == "resident_medicare" and facts.get("employee_medicare") is True:
            # 制度互斥：已参加城镇职工基本医保者不得同时参加城乡居民基本医保
            value = False
        elif key == "employee_medicare" and (
            facts.get("resident_medicare") is True
            or is_non_employee_insurance_member(facts, family_facts)
        ):
            value = False
        elif key == "employee_pension_enrolled" and is_non_employee_insurance_member(facts, family_facts):
            value = False
        elif key == "newborn" and (
            (facts.get("age") is not None and facts["age"] == 0)
            or facts.get("birth_age_hours") is not None
            or "新生儿" in (facts.get("special_tags") or [])
        ):
            # 成员档案明确记载 0 岁或出生小时数/新生儿标签时，直接认定为新生儿，
            # 不再生成“需核验适用对象为新生儿”的虚假待核验
            value = True
        elif key == "pregnant" and facts.get("gestational_weeks") is not None:
            # 档案已明确记载孕周，直接认定处于妊娠期
            value = True
        elif key == "boarding" and (facts.get("boarding_fee") or 0) > 0:
            # 档案明确记载发生校内住宿费支出，直接认定为寄宿生
            value = True
    if value is None and key in ("newborn", "birth_age_hours", "hearing_screen_result") and (
        (facts.get("age") is not None and facts["age"] >= 1)
        or facts.get("is_student") is True
        or facts.get("currently_unemployed") is not None
    ):
        return "FALSE", "", ""
    if value is None and key == "boarding" and (
        facts.get("is_student") is False
        or (
            facts.get("is_student") is None
            and facts.get("age") is not None
            and (facts["age"] < 3 or facts["age"] >= 30)
        )
    ):
        return "FALSE", "", ""
    if value is None and key in ("pregnant", "gestational_weeks", "thalassemia_tested"):
        role = facts.get("base_role") or facts.get("role_name") or ""
        age = facts.get("age")
        if (
            any(k in role for k in ("之子", "儿子", "丈夫", "之父", "父亲", "爷爷", "外公", "孙子", "之孙", "女婿", "兄弟"))
            or (age is not None and (age < 18 or age >= 55))
            or facts.get("is_student") is True
        ):
            return "FALSE", "", ""
    if value is None and key == "out_of_province_work_months" and (
        facts.get("confirmed_out_of_province_work") is False
        or facts.get("currently_unemployed") is True
        or facts.get("is_student") is True
        or facts.get("home_activity") is True
        or facts.get("labor_capacity") == "丧失劳动力,无劳动力"
        or (facts.get("age") is not None and (facts["age"] < 16 or facts["age"] >= 70))
    ):
        return "FALSE", "", ""
    if value is None and key == "housing_hazard_grade" and (
        family_facts.get("housing_safe") is True or family_facts.get("has_housing_need") is False
    ):
        return "FALSE", "", ""
    if value is None and key == "housing_units" and (
        family_facts.get("housing_safe") is True
        or family_facts.get("has_housing_need") is False
        or family_facts.get("has_own_housing") is True
    ) and condition.get("op") == "EQ" and condition.get("value") == 0:
        return "FALSE", "", ""
    if value is None and key == "disaster_housing_damage" and (
        family_facts.get("housing_safe") is True and not family_facts.get("has_disaster_need")
    ):
        return "FALSE", "", ""
    if value is None and key == "vocational_student" and facts.get("is_student") is True:
        # 在校且学段为中职/高职，即职业院校在校生；用于免学费、助学类政策的正向判定；
        # 学段明确为小学/初中/高中/本专科等非职业院校时直接排除，不留待核验
        stages = set(facts.get("education_stages") or [])
        if stages & {"中职", "高职"}:
            return "TRUE", "职业院校在校生（学段匹配）", ""
        if stages:
            return "FALSE", "", ""
    if value is None:
        # 行为/经历类事实缺记载时判“未发生”，避免生成无法消除的虚假待核验
        if key in _BEHAVIOR_FACTS_ABSENT_IS_FALSE:
            return "FALSE", "", ""
        # 在校/毕业类：已明确不是在校生或年龄明显不在学龄/离校范围，则直接判不成立
        if key in ("vocational_student", "months_since_graduation") and (
            facts.get("is_student") is False
            or (
                facts.get("is_student") is None
                and facts.get("age") is not None
                and (facts["age"] < 14 or facts["age"] >= 45)
            )
        ):
            return "FALSE", "", ""
        if key == "out_of_province_work_months":
            req_min = condition.get("min", 3)
            # 已确认省外务工但缺时长时只问时长；连是否省外务工都不确定时问完整条件
            if facts.get("confirmed_out_of_province_work") is True:
                return "UNKNOWN", "", f"省外稳定务工时长是否已满{req_min}个月"
            return "UNKNOWN", "", f"是否在省外稳定务工且时长满{req_min}个月"
        if key in MEDICARE_SCHEMES and facts.get("medicare_scheme_hint"):
            label = f"{label}（{facts['medicare_scheme_hint']}）"
        return "UNKNOWN", "", label
    op = condition["op"]
    expected = condition.get("value")
    if op == "EQ":
        matches = value == expected
    elif op == "IN":
        matches = value in expected
    elif op == "BETWEEN":
        matches = condition["min"] <= value <= condition["max"]
    elif op == "LTE":
        matches = value <= condition["max"]
    elif op == "GTE":
        matches = value >= condition["min"]
    elif op == "GT":
        matches = value > condition["min"]
    else:
        raise ValueError(f"Unsupported operator for {field}: {op}")
    if key == "out_of_province_work_months" and matches:
        label = f"本人已在省外务工{value}个月，达到原文{condition['min']}个月门槛"
    return ("TRUE", label, "") if matches else ("FALSE", "", "")


def extract_policy_member_facts(text: str) -> dict:
    """Read explicit evidence from a clause already attributed to one member.

    中文说明：从已归属到某位成员的条款原文中抽取务工时长、孕产、就学、参保等可判定事实；
    先复用通用成员证据抽取，再补充省外务工月数与养老金缴费阶段等专项判断。
    """
    results = extract_member_evidence(text)
    work_duration = re.search(
        r"(?:(?:省外|外省|外地)(?:稳定)?(?:务工|打工|就业)|务工(?:就业)?地点(?:为|[：:])\s*(?:省外|外省|外地)[^。；;\n]{0,18}?(?:连续|累计|稳定)?(?:务工|打工|就业))\s*(?:已满|已连续|连续|已|满|超过|达)?\s*(\d+)\s*(个月|月|年)",
        text,
    )
    if re.search(r"未连续务工\s*(\d+)\s*个月", text):
        results["uncontinuous_migrant_work"] = True
    if re.search(r"(?:未曾|尚未|未|没有|没)\s*(?:在|去)?(?:省外|外省)(?:务工|打工|就业)|务工(?:就业)?地点(?:为|[：:])\s*省外[^。；;\n]{0,12}?未连续务工", text):
        results.update(out_of_province_work_months=0, confirmed_out_of_province_work=False)
    elif work_duration and not re.search(r"曾经|曾在|往年|去年|此前|计划|准备|打算|如果|假设", text):
        results.update(
            out_of_province_work_months=int(work_duration[1]) * (12 if work_duration[2] == "年" else 1),
            confirmed_out_of_province_work=True,
        )
    elif re.search(r"务工(?:就业)?地点(?:为|[：:])\s*(?:省外|外省|外地)|(?:在|赴|去|到)(?:省外|外省|外地)(?:稳定)?(?:务工|打工|就业)", text) and not re.search(
        r"未连续|未务工|未就业|曾经|曾在|往年|去年|此前|计划|准备|打算|如果|假设", text
    ):
        results["confirmed_out_of_province_work"] = True
        results.setdefault("work_location", "省外")
    else:
        loc_m = re.search(r"务工(?:就业)?地点(?:为|[：:])\s*([^，,。；;\n]+)", text)
        if not loc_m:
            loc_m = re.search(
                r"(?:在|赴|去|到)\s*((?:广东|浙江|福建|江苏|上海|北京|天津|重庆|山东|河南|湖北|湖南|安徽|四川|河北|陕西|山西|辽宁|吉林|黑龙江|广西|海南|贵州|云南|内蒙古|新疆|宁夏|青海|西藏)(?:省|市|自治区)?|(?:深圳|广州|东莞|佛山|中山|惠州|珠海|温州|杭州|宁波|嘉兴|金华|义乌|绍兴|台州|苏州|无锡|常州|南京|昆山|厦门|泉州|福州|漳州|长沙|武汉|合肥|成都|西安|郑州)(?:市)?)\s*(?:务工|打工|就业|上班)",
                text,
            )
        if loc_m:
            loc_val = loc_m[1].strip()
            results.setdefault("work_location", loc_val)
            # 省内/省外判定统一走 regions.is_jiangxi_place，避免在此硬编码一份设区市清单
            is_in_jx = (
                loc_val in ("县内", "省内县外", "省内", "市内", "本村", "本乡", "本镇", "本县", "本区", "本地")
                or is_jiangxi_place(loc_val)
            )
            if is_in_jx:
                results.update(out_of_province_work_months=0, confirmed_out_of_province_work=False)
            elif (
                loc_val
                and loc_val not in ("无", "未务工", "未就业", "待定", "未知", "不详")
                and not re.search(r"未连续|未务工|未就业|曾经|曾在|往年|去年|此前|计划|准备|打算|如果|假设", text)
            ):
                results["confirmed_out_of_province_work"] = True
                dur_any = re.search(
                    r"(?:已连续|连续|累计|稳定|已)?(?:务工|打工|就业)(?:时间|月数|时长)?\s*(?:已满|满|超过|达)?\s*(\d+)\s*(个月|月|年)",
                    text,
                )
                if dur_any:
                    results["out_of_province_work_months"] = int(dur_any[1]) * (12 if dur_any[2] == "年" else 1)
        elif results.get("currently_unemployed") is True:
            results.update(out_of_province_work_months=0, confirmed_out_of_province_work=False)
    if re.search(r"(?<!未)(?<!没)正在缴纳(?:城乡)?居民(?:基本)?养老保险", text):
        results["pension_contribution_phase"] = True
    for key, yes, no in (
        ("pregnant", r"怀孕|妊娠|孕妇|孕周|孕\s*\d+\s*周", r"未怀孕|没有怀孕|非孕妇|未妊娠"),
        ("newborn", r"新生儿", r"非新生儿|不是新生儿"),
        ("discharged", r"已出院|已经出院", r"未出院|尚未出院|还未出院|仍在住院"),
        ("thalassemia_tested", r"(?:已|做过|完成).{0,8}地中海贫血基因(?:检测|筛查)", r"(?:未|没|没有).{0,8}(?:做|进行|接受).{0,6}地中海贫血基因(?:检测|筛查)"),
        ("boarding", r"寄宿(?:生|在校|\s*$)|住校|住(?:在)?(?:学校|校内)?宿舍", r"非寄宿|不寄宿|未寄宿|不住校|走读|每天(?:放学)?回家"),
        ("first_business", r"首次(?:创业|创办|登记)", r"非首次(?:创业|创办|登记)|从未(?:开店|创业|登记)"),
    ):
        if re.search(no, text):
            results[key] = False
        elif re.search(yes, text):
            results[key] = True
    for key, positive, negative in (
        ("formal_referral", r"已(?:办理|完成|通过)规范转诊", r"未(?:办理|完成)?(?:规范)?转诊"),
        ("in_province_care", r"(?:在|于)江西省内(?:就医|住院)|省内就医", r"省外(?:就医|住院)"),
        ("triple_medical_settlement", r"已(?:完成|办理).{0,6}三重制度(?:结算|支付)", r"未(?:完成|办理).{0,6}三重制度(?:结算|支付)"),
    ):
        if re.search(negative, text):
            results[key] = False
        elif re.search(positive, text):
            results[key] = True
    weeks = re.search(r"(?:孕周\s*[：:]?\s*|孕|怀孕|妊娠)\s*(\d+(?:\.\d+)?)\s*周", text)
    if weeks:
        results["gestational_weeks"] = float(weeks[1])
    birth = re.search(r"(?:出生(?:后)?|日龄\s*[：:]?)\s*(\d+(?:\.\d+)?)\s*(小时|天|日)", text)
    if birth:
        results["birth_age_hours"] = float(birth[1]) * (1 if birth[2] == "小时" else 24)
    graduation = re.search(r"(?:已毕业|毕业|离校)(?:已满|已|满|了)?\s*(\d+)\s*(个月|年)", text)
    if graduation:
        results["months_since_graduation"] = int(graduation[1]) * (12 if graduation[2] == "年" else 1)
    if re.search(r"在(?:江西省内|江西省).{0,14}(?:登记注册|创办企业|工商登记)", text):
        results["business_in_province"] = True
    elif re.search(r"在省外.{0,14}(?:登记注册|创办企业|工商登记)", text):
        results["business_in_province"] = False
    operation = re.search(r"(?:正常)?经营(?:已满|满|了)?\s*(\d+)\s*(个月|年)", text)
    if operation:
        results["business_operation_months"] = int(operation[1]) * (12 if operation[2] == "年" else 1)
    if re.search(r"初筛(?:未通过|没通过|不通过)|漏筛", text) and not re.search(r"(?:未|没有|无)漏筛", text):
        results["hearing_screen_result"] = "MISSED" if "漏筛" in text else "FAILED"
    elif re.search(r"初筛(?:已)?通过", text):
        results["hearing_screen_result"] = "PASSED"
    return results


_HUKOU_ADDRESS = re.compile(
    r"(?:户籍(?:地|地址)?|户口(?:簿|本)?(?:登记地址|登记地|地址|所在地)?)"
    r"\s*(?:登记在|落在|在|为|是|[：:])\s*([^，,。；;]+)"
)


def extract_jiangxi_hukou(text: str) -> bool | None:
    """判断原文是否表明本人为江西户籍：明确是返回 True，明确不是返回 False，无法判定返回 None。"""
    if re.search(r"非江西(?:省)?户籍|没有江西(?:省)?户籍|未取得江西(?:省)?户籍", text):
        return False
    if re.search(r"江西(?:省)?户籍", text):
        return True
    match = _HUKOU_ADDRESS.search(text)
    # 出现“曾/原先/计划”等修饰说明该户籍描述并非当前状态，不能据此下结论
    if not match or re.search(r"曾|原先|原户籍|计划|准备|打算|是否", text[:match.start()]):
        return None
    address = match[1].strip()
    if address.startswith(("省外", "外省")):
        return False
    if address == "江西" or address.startswith("江西省"):
        return True
    region = extract_household_address(f"户籍地址：{address}")
    verdict = region_verdict(region, ["江西省"])
    return {"TRUE": True, "FALSE": False}.get(verdict)


def reconcile_household_hukou(facts: dict) -> str | None:
    """校验整户户籍与成员户籍是否自洽：冲突时删除整户结论并返回提示语，自洽则补全整户结论。

    返回 None 表示无需提示；返回字符串表示需要向用户展示的核对提醒。
    """
    known = {m["jiangxi_hukou"] for m in facts.get("members", []) if m.get("jiangxi_hukou") is not None}
    household = facts.get("household_jiangxi_hukou")
    same_register = facts.get("same_household_register") is True
    if (household is not None and (not household) in known) or (same_register and len(known) > 1):
        # 整户结论与成员记录相反（或同户口簿却出现两种户籍结论）时，宁可置为未知也不保留错误结论
        facts.pop("household_jiangxi_hukou", None)
        return "整户户籍与成员户籍记录不一致，请核对当前户口簿登记。"
    if household is None and same_register:
        if known:
            # 同一户口簿前提下，成员户籍一致即可上推为整户结论
            facts["household_jiangxi_hukou"] = next(iter(known))
        elif region_verdict(facts.get("region"), ["江西省"]) == "TRUE":
            facts["household_jiangxi_hukou"] = True
    return None


def extract_member_evidence(text: str) -> dict:
    """逐句抽取单个成员的就业、参保、残疾、低保、技能鉴定等证据，返回事实字典。

    会跳过含“是否/计划/曾经”等不确定语气的分句，避免把假设或历史描述当作当前事实。
    """
    facts = {}
    for clause in re.split(r"[，,。；;\n]", text):
        if re.search(r"是否|能否|计划|打算|准备|可能|如果|原为|曾为|此前|原先", clause):
            continue
        if re.search(r"(?<!曾)(?<!原)未就业|(?<!曾)(?<!原)未务工|(?:目前|现在|当前|尚|仍)(?:未(?:再)?就业|无业|待业|没有工作)|失业待业", clause):
            facts["currently_unemployed"] = True
        elif re.search(
            r"(?<!未)已就业|(?:目前|现在|当前|现已|已重新)(?:在|参加)?(?:就业|工作|务工)|目前在.{0,12}(?:就业|工作|务工)"
            r"|(?:自由择业|自由就业|灵活就业|灵活务工|自主就业|打零工|零散务工|就近打零工|组织外出务工|自行外出务工|公益性岗位(?:安置)?)",
            clause,
        ):
            facts["currently_unemployed"] = False
        m_chan = re.search(r"务工就业渠道为\s*([^，,。；;\n]+)", clause)
        if m_chan:
            facts["work_channel"] = m_chan[1].strip()
        elif "公益性岗位" in clause and not re.search(r"未|没有|不", clause):
            facts["work_channel"] = "公益性岗位安置"
        elif not re.search(r"未|没有|不|非", clause):
            informal_m = re.search(r"(自由就业|自由择业|灵活就业|灵活务工|自主就业|打零工|零散务工|就近打零工)", clause)
            if informal_m:
                facts["work_channel"] = informal_m[1]
        if not re.search(r"未|没有|无|非|不在|曾|原为", clause):
            if re.search(
                r"(?:在|于)?(?:企业|公司|单位|工厂|机关|事业单位|国企).{0,10}(?:稳定(?:工作|就业|务工)|正式(?:工作|上班|就业|职工|员工)|在职)"
                r"|签订(?:正式)?劳动合同|(?:企业|公司|单位)在职职工",
                clause,
            ):
                facts["formal_unit_employment"] = True
                facts["currently_unemployed"] = False
            elif re.search(r"(?:企业|单位|机关|事业单位|国企)退休|退休职工|领取(?:城镇)?(?:企业)?职工(?:基本)?养老金", clause):
                facts.update(formal_unit_employment=True, employee_pension_enrolled=True, receives_pension=True)
            if re.search(r"(?:灵活就业|自由就业|自由择业|个人身份)?.{0,10}(?:已|正在)?(?:缴纳|参加)(?:城镇)?职工(?:社保|社会保险|五险)", clause):
                facts["employee_pension_enrolled"] = True
                if "五险" in clause:
                    facts.update(employee_medicare=True, medicare_enrolled=True)
            if re.search(r"(?:正在|目前|按月)?领取失业(?:保险)?金", clause):
                facts["receiving_unemployment_benefit"] = True
        m_loc = re.search(r"务工(?:就业)?地点(?:为|[：:])\s*([^，,。；;\n]+)", clause)
        if m_loc:
            facts["work_location"] = m_loc[1].strip()
        hukou = extract_jiangxi_hukou(clause)
        if hukou is not None:
            facts["jiangxi_hukou"] = hukou
        is_count = bool(re.search(r"含职工|\d+\s*人\s*(?:已|未)|医保人数|医疗保险人数|已参保人数", clause))
        if not is_count and re.search(r"(?:未(?:参加|缴纳)|没有(?:参加|缴纳)|没参)[^，。]{0,5}(?:基本医保|医疗保险|医保)", clause):
            if not any(re.search(pattern, clause) for pattern in MEDICARE_SCHEMES.values()):
                facts["medicare_enrolled"] = False
        elif not is_count and re.search(
            r"(?:已参加|已缴纳|参加了|已参)[^，。]{0,8}(?:医保|医疗保险)", clause
        ):
            facts["medicare_enrolled"] = True
        for key, pattern in MEDICARE_SCHEMES.items():
            if is_count:
                continue
            if re.search(rf"(?:未参加|未缴纳|没有参加|没参加|未参)(?:的)?\s*{pattern}", clause):
                facts[key] = False
            elif re.search(rf"(?:参加了?|缴纳了?|参保类型[：:]?|医保[：:])\s*{pattern}|{pattern}\s*(?:已参保|已缴)", clause):
                facts.update({key: True, "medicare_enrolled": True})
        if not re.search(r"未|没有|不再|曾|以前|已返乡", clause) and (
            re.search(r"(?:长期|常年|连续)\s*(?:外出|在外|省外)(?:务工|打工|就业)", clause)
            or re.search(r"(?:外出|在外|省外)(?:务工|打工|就业)\s*(?:已|满|超过)?\s*(?:[1-9]\d*|[一二两三四五六七八九十多])\s*年", clause)
        ):
            facts["long_term_migrant_work"] = True
        if not re.search(r"未|没有|不再|曾|以前", clause) and re.search(r"在家(?:务农|种地|照料|照顾)|长期在家|常年在家", clause):
            facts["home_activity"] = True
        fee = re.search(r"(?:学费\s*(?:和|、|及|与)\s*)?住宿费\s*(?:开支)?\s*(?:为|是|[：:])?\s*(\d+(?:\.\d+)?)\s*元", clause)
        if fee:
            facts["boarding_fee"] = float(fee[1])
        if not re.search(r"无残疾|没有残疾|非残疾", clause):
            level = re.search(r"([一二三四1-4])级(?:.{0,4}残疾|$)|残疾(?:等级)?[：:]?\s*([一二三四1-4])级", clause)
            if level:
                facts["disability_level"] = int((level[1] or level[2]).translate(str.maketrans("一二三四", "1234")))
            kind = re.search(r"(智力|肢体|视力|听力|言语|精神|多重)残疾", clause)
            if kind:
                facts["disability_type"] = kind[1]
        for key, positive, negative in (
            ("disability_certified", r"持有?(?:有效)?残疾(?:人)?证|已办理残疾(?:人)?证", r"(?:未(?:办|持有?)|没有).{0,3}残疾(?:人)?证|无残疾(?:人)?证|未持证"),
            ("receives_dibao", r"享受低保(?!\s*(?:或|待遇\s*或))|领取低保金|是低保对象|纳入低保", r"未享受低保|不享受低保|没有享受低保|已退出低保|未纳入低保|不是低保对象"),
            ("receives_tek", r"(?:享受|纳入|已纳入)特困(?:供养|待遇)?|是特困人员", r"(?:未|不|没有)(?:纳入|享受)(?:低保(?:或|、|及))?特困(?:供养|待遇)?|不是特困(?:人员|对象)|退出特困供养"),
            ("employee_pension_enrolled", r"(?:已参加|参加了|已缴纳|正在缴纳)\s*(?:城镇)?(?:企业)?职工(?:基本)?养老保险",
             r"(?:未参加|没有参加|没参加|未缴纳)\s*(?:城镇)?(?:企业)?职工(?:基本)?养老保险"),
            ("receives_pension", r"(?:正在|已经|已|每月|按月)?领取(?:国家规定的)?(?:城乡居民|城镇职工|职工|基本养老保险)?养老金|(?:已经|已|正在)领取(?:国家规定的)?(?:基本)?养老保险待遇",
             r"(?:未|没有|尚未)(?:开始)?领取.{0,12}(?:养老金|养老保险待遇)"),
            ("first_skill_assessment", r"(?:通过初次|首次通过)职业技能(?:鉴定|等级认定)", r"未通过初次职业技能鉴定|(?:并非|不是)初次职业技能鉴定"),
            ("skill_assessment_certificate", r"取得.{0,3}(?:职业资格|职业技能等级|专项职业能力)证书", r"仅取得培训合格证书|未取得(?:职业资格|职业技能等级|专项职业能力)证书"),
            ("vocational_student", r"(?:职业院校|中职|高职|职高|技师学院|技工院校|技校)(?:在校|在读|就读)?|(?:在读|就读)于?(?:职业院校|中职|高职|职高|技师学院|技工院校|技校)", r"非职业院校在校生|(?:职业院校|中职|高职|职高|技师学院|技工院校|技校)已毕业"),
            ("preemployment_training", r"属于劳动预备制|参加劳动预备制培训", r"不属于劳动预备制|非劳动预备制"),
        ):
            if re.search(negative, clause):
                facts[key] = False
            elif re.search(positive, clause):
                facts[key] = True
        if any(re.search(pattern, clause) for pattern in (
            r"(?:城乡)?(?:脱贫|贫困)劳动力", r"符合条件的高校毕业生",
            r"应届(?:初中|高中|初高中)毕业(?:生)?.{0,5}(?:未继续升学|未升学)|未继续升学的应届(?:初中|高中|初高中)毕业",
            r"农村转移就业劳动者", r"城镇(?:登记失业人员|已办理失业登记)",
        )) and not re.search(r"不属于|并非|不是|未登记", clause):
            facts["skill_subsidy_audience"] = True
        diagnosis = re.search(r"(?:确诊(?:为)?|诊断为|患有|患病名称\s*[：:]?)\s*([^：:，。；,;]{2,45})", clause)
        if diagnosis:
            facts["diagnosis"] = diagnosis[1].strip()
    return facts


_MEMBER_COUNT_SCHEME = rf"(?:{MEDICARE_SCHEMES['resident_medicare']}|基本(?:医保|医疗保险))"
_INCLUDES_EMPLOYEE = r"\s*[（(]\s*(?:包含|含)\s*(?:城镇)?(?:企业)?职工(?:基本)?(?:医保|医疗保险)\s*[）)]"
_COUNT_INSURED = re.compile(
    rf"(?:(?P<before>\d+)\s*人\s*已参加\s*(?P<scheme>{_MEMBER_COUNT_SCHEME})(?P<including>{_INCLUDES_EMPLOYEE})?"
    rf"|已参加\s*(?P<label>{_MEMBER_COUNT_SCHEME})(?P<included>{_INCLUDES_EMPLOYEE})?\s*人数\s*(?:为|[：:])?\s*(?P<after>\d+)\s*人?"
    rf"|(?:全家|全户|整户)(?:共)?(?:已)?参加\s*(?P<all_scheme>{_MEMBER_COUNT_SCHEME})(?P<all_inc>{_INCLUDES_EMPLOYEE})?\s*(?P<all_num>\d+)\s*人)"
)


def apply_household_medicare(members: list[dict], texts: list[str], household_size: int | None) -> tuple[dict, list[str]]:
    """Infer coverage by count. Keep demographic scheme hints out of eligibility facts.

    中文说明：按“X 人已参加居民医保”等整户统计口径反推各成员参保状态，返回 (统计摘要, 需人工核对的问题列表)。
    仅当统计口径唯一且与家庭人数自洽时才回填成员事实，否则只生成核对问题、不臆断。
    """
    counts = set()
    for text in texts:
        for line in text.splitlines():
            if re.search(r"假设|如果|计划|能否|是否|曾经|往年|上年度", line):
                continue
            for match in _COUNT_INSURED.finditer(line):
                scheme = match["scheme"] or match["label"] or match["all_scheme"]
                includes = bool(match["including"] or match["included"] or match["all_inc"])
                scope = "basic" if includes or scheme.startswith("基本") else "resident"
                remainder = line[match.end():]
                negative = re.match(rf"\s*[，,、；;]?\s*(\d+)\s*人\s*未参加\s*{re.escape(scheme)}", remainder)
                insured_num = int(match["before"] or match["after"] or match["all_num"])
                counts.add((scope, insured_num, int(negative[1]) if negative else None))

    summary = {}
    questions = []
    for member in members:
        member.pop("medicare_scheme_hint", None)
        if any(member.get(key) is True for key in MEDICARE_SCHEMES):
            member.setdefault("medicare_enrolled", True)
    if len(counts) == 1:
        scope, insured, uninsured = counts.pop()
        summary = {"scope": scope, "enrolled": insured, "total": household_size}
        has_deceased_in_text = any(re.search(r"(?:^|[，,。；;\s])(?:已)?死亡(?:[，,。；;\s]|$)", t) for t in texts)
        # 原文提到有人死亡时，成员列表可能已剔除逝者，此时以实际成员数作为可比口径，避免误报人数不一致
        effective_total = len(members) if (has_deceased_in_text and len(members) == insured) else household_size
        if household_size and not has_deceased_in_text and (insured > household_size or (uninsured is not None and insured + uninsured != household_size)):
            questions.append("医保统计人数与家庭人数不一致，请核对同一统计口径和时期。")
        elif effective_total and len(members) == effective_total:
            field = "medicare_enrolled" if scope == "basic" else "resident_medicare"
            values = [
                # 居民医保统计下，已明确参加职工医保或明确未参保的成员不应再按居民医保计入
                False if scope == "resident" and member.get(field) is None and (
                    member.get("medicare_enrolled") is False or member.get("employee_medicare") is True
                ) else member.get(field)
                for member in members
            ]
            known_yes, known_no = values.count(True), values.count(False)
            if known_yes > insured or known_no > effective_total - insured:
                questions.append("个人医保记录与整户参保统计不一致，请核对当前参保情况。")
            elif known_yes == insured or known_no == effective_total - insured:
                remaining = known_no == effective_total - insured
                for member, value in zip(members, values):
                    if value is None:
                        member[field] = remaining
                        if scope == "resident" and remaining:
                            member["medicare_enrolled"] = True
    elif counts:
        questions.append("原文出现多组参保统计，请核对当前有效的统计口径和人数。")

    is_village_archive = any(re.search(r"村民[，,]\s*\d+\s*人", t) for t in texts)
    # 说明：这里的“养老金单项 ≥ 阈值”只用于阻止把退休人员误判为居民医保参保人，
    # 是防御性判断，不是“是否存在单位离退休人员”的认定依据（该口径无制度依据）。
    has_high_retirement = any(
        float(m[1]) >= HIGH_RETIREMENT_PENSION_YUAN
        for t in texts
        for m in re.finditer(r"(?:养老金或离退休金|养老保险金|养老金|离退休金|退休金)\s*[：:]?\s*(\d+(?:\.\d+)?)\s*元", t)
    )
    for member in members:
        if member.get("medicare_enrolled") is not True or any(member.get(key) is True for key in MEDICARE_SCHEMES):
            continue
        w_chan = member.get("work_channel") or ""
        w_loc = member.get("work_location") or ""
        high_retire_guard = has_high_retirement and (member.get("age") or 0) >= 50
        if member.get("currently_unemployed") is True and not member.get("receiving_unemployment_benefit") and not high_retire_guard:
            if member.get("resident_medicare") is not False and not member.get("formal_unit_employment"):
                member["resident_medicare"] = True
                member["medicare_scheme_hint"] = "当前未就业，非企业或单位稳定工作，可优先核对居民医保"
        elif (
            member.get("resident_medicare") is not False
            and not member.get("long_term_migrant_work")
            and not member.get("formal_unit_employment")
            and not member.get("receiving_unemployment_benefit")
            and not high_retire_guard
            and not re.search(r"企业|公司|单位|工厂|机关|事业|组织外出", w_chan)
            and (
                is_village_archive
                or re.search(r"无劳动|丧失劳动|弱劳动|半劳动", member.get("labor_capacity") or "")
                or any(k in w_chan for k in ("自行外出", "公益性岗位"))
            )
        ):
            member["resident_medicare"] = True
        elif member.get("formal_unit_employment") is True and member.get("employee_medicare") is not False:
            member["medicare_scheme_hint"] = "在企业或单位稳定工作，可优先核对职工医保"
        elif member.get("is_student") is True or (member.get("age") is not None and member["age"] < 18):
            if member.get("resident_medicare") is not False:
                member["medicare_scheme_hint"] = "在校就读或未成年，可优先核对居民医保"
        elif member.get("long_term_migrant_work") and member.get("employee_medicare") is not False:
            member["medicare_scheme_hint"] = "有持续务工记录，可优先核对职工医保"
        elif member.get("currently_unemployed") is False:
            if "公益性岗位" in w_chan or w_loc in ("县内", "本村", "本乡") or any(
                k in w_chan for k in ("自行外出", "自由择业", "自由就业", "灵活就业", "灵活务工", "自主就业", "打零工", "零散务工", "其他形式")
            ):
                member["medicare_scheme_hint"] = "灵活务工或就近就业，农村居民通常参加居民医保，正规用工可核对职工医保"
            else:
                member["medicare_scheme_hint"] = "当前已就业，可按实际用工参保记录核对居民医保或职工医保"
        elif member.get("resident_medicare") is not False and (
            member.get("home_activity") or member.get("is_student") is True
            or (member.get("age") is not None and member["age"] < 18)
            or re.search(r"无劳动|丧失劳动|弱劳动|半劳动", member.get("labor_capacity") or "")
        ):
            member["medicare_scheme_hint"] = "有居家、就学、未成年或劳动能力受限记录，可优先核对居民医保"
    return summary, questions


def extract_policy_family_facts(text: str) -> dict:
    """抽取整户层面的政策事实（低保/特困整户缺失、户籍、住房套数与危房等级等），返回事实字典。"""
    results = {}
    if re.search(r"(?:全家|全户|整户|家庭成员均)\s*(?:均|都)?\s*(?:未享受低保|不享受低保|未纳入低保|没有低保对象|无人享受低保)", text):
        results["household_dibao_absent"] = True
    elif re.search(r"(?:本户|该户|全家|全户|整户)\s*(?:已纳入低保|是低保户|享受低保)(?!\s*或)", text):
        results["household_dibao_absent"] = False
    if re.search(r"(?:全家|全户|整户|家庭成员均)\s*(?:均|都)?\s*(?:未(?:享受|纳入)(?:低保(?:或|、|及))?特困|不享受特困|没有特困人员|不是特困户)", text):
        results["household_tek_absent"] = True
    elif re.search(r"(?:本户|该户|全家|全户|整户)\s*(?:已纳入特困|是特困户|享受特困供养)", text):
        results["household_tek_absent"] = False
    if re.search(r"村民[，,]\s*\d+\s*人|整户共\s*\d+\s*人[，,]\s*其中|(?:全家|全户|整户)参加城乡居民医保\s*\d+\s*人", text):
        results["same_household_register"] = True
    for clause in re.split(r"[，,]", text):
        clause = clause.strip()
        if re.match(r"(?:全家|全户|整户|全体家庭成员|家庭成员(?:均|都|全部)|(?:本户|该户)?户口(?:簿|本)(?:登记地址|登记地|地址))", clause):
            hukou = extract_jiangxi_hukou(clause)
            if hukou is not None:
                results["household_jiangxi_hukou"] = hukou
        if re.search(r"^(?:全家|全户|整户|一家[人子]|全体家庭成员|家庭成员|户口(?:均|都)|\d+人(?:均|都))", clause):
            shared_register = re.search(
                r"(?:同一(?:本|个)?|一个|一本)户口(?:[簿本]|[里内])|同户口[簿本]", clause,
            )
            if shared_register:
                before = clause[:shared_register.start()]
                results["same_household_register"] = not re.search(
                    r"不在|不属|并非|不是|不全在|未在", before,
                )
    housing_count = re.search(r"(?:现有|拥有|名下有)\s*(\d+|一|两|二|三)\s*(?:套|处)住房", text)
    if re.search(r"无房户|没有自有住房", text):
        results["housing_units"] = 0
    elif re.search(r"非唯一住房|不是唯一住房|多套住房|两套以上住房", text):
        results["housing_units"] = 2
    elif re.search(r"(?<!非)(?<!不是)唯一住房", text):
        results["housing_units"] = 1
    elif housing_count:
        count = {"一": "1", "两": "2", "二": "2", "三": "3"}.get(housing_count[1], housing_count[1])
        results["housing_units"] = int(count)
    hazard = re.search(r"(?:已鉴定为|经鉴定为|鉴定等级[：:]?)\s*([ABCDＡＢＣＤ])级", text)
    if hazard:
        results["housing_hazard_grade"] = hazard[1].translate(str.maketrans("ＡＢＣＤ", "ABCD"))
    if re.search(r"自有住房|自建房|商品房|保障房|安置房", text) and not re.search(r"无房户|没有自有住房|无自有住房", text):
        results["has_own_housing"] = True
    has_hazard_cue = bool(re.search(r"危房|漏雨|开裂|倒塌|损坏|土坯房|危旧|修房|[CDＣＤ]级|存在住房(?:安全)?(?:隐患|问题)|住房存在(?:安全)?(?:隐患|问题)|住房困难", text))
    if (
        re.search(r"属于安全住房|住房安全稳固|稳固安全住房|不存在住房安全问题|住房饮水无问题|住房无问题|住房安全无问题", text)
        or (results.get("has_own_housing") and not has_hazard_cue)
    ) and not has_hazard_cue:
        results["housing_safe"] = True
    if re.search(r"住房未受灾|因灾未造成住房损坏", text):
        results["disaster_housing_damage"] = False
    elif re.search(r"因(?:灾|洪水|洪灾|暴雨).{0,10}(?:住房|房屋).{0,8}(?:倒塌|损坏)", text):
        results["disaster_housing_damage"] = True
    # 【已停用】high_retirement_pension 阈值判定。
    # 停用原因：原规则用“整户养老金合计 ≥ 18000 元/年”推断“该户有企业/单位离退休人员”，
    # 存在三重缺陷（真实 222 户回归验证）：
    #   1. 口径错误：判的是整户合计，却用于推断单个成员，8 户被误伤
    #      （如户总额 19617 元/两位老人，人均仅 9808 元，属正常城乡居民养老水平）；
    #   2. 阈值无制度依据：18000 元/年 = 1500 元/月，恰好落在江西城乡居民养老
    #      （约 133-225 元/月）与职工养老（约 2500-4000 元/月）之间的模糊地带；
    #   3. 文本无可用证据：档案中“职工”仅出现在“城乡居民医疗保险（含职工医保）”模板句，
    #      “离退休”仅出现在收入字段名“养老金或离退休金”，
    #      真正可判定职工养老的表述（退休职工/机关事业国企退休等）出现 0 户。
    # 结论：任何基于金额或关键词的职工养老推断都会误判。若后续需要区分养老险种，
    # 应由数据源提供显式字段（pension_scheme_type）或交由 LLM 结合原文语境判断。
    return results
