"""Compile high-risk source clauses into explicit eligibility conditions.

中文说明：把高风险政策条款（新生儿筛查、残疾鉴定、务工时长等）编译为显式的硬性资格条件，
避免仅靠模型语义判断；编译结果仍进入人工校核，不直接生效。
"""

import re
from app.domain.policy.source_quality import source_issues

from app.domain.matching.policy_conditions import (
    ADDITIONAL_PERSON_FACTS, FAMILY_POLICY_FACTS, MEDICARE_SCHEMES, POLICY_FACTS,
)
from app.domain.matching.policy_taxonomy import (
    extract_policy_education_stages,
    extract_policy_special_tags,
    is_non_crop_industry_placeholder,
)


def _condition(key, op="EQ", value=True, *, label=None, scope="person", **limits):
    """构造一条硬性资格条件节点：统一补齐字段名、算子、取值与中文标签，供规则编译复用。"""
    return {
        "field": f"{scope}.{key}",
        "op": op,
        "value": value,
        "label": label or POLICY_FACTS.get(key) or FAMILY_POLICY_FACTS.get(key) or ADDITIONAL_PERSON_FACTS.get(key) or key,
        "required_level": "HARD",
        **limits,
    }


def compile_specific_requirements(title, target, conditions, content):
    """把高风险政策条款编译为显式资格条件分支，返回可直接执行的规则片段集合。"""
    source = f"{title} {target} {conditions} {content}"
    compact = re.sub(r"\s+", "", source)
    if "新生儿" in compact and ("听力" in compact or ("双耳" in compact and "复筛" in compact)):
        initial = bool(re.search(r"48小时.{0,3}出院前[。；;]|(?:首次|初筛).{0,18}48小时", compact))
        repeat = "42天" in compact and ("漏筛" in compact or "未通过" in compact)
        branches = []
        if initial:
            branches.append({"all": [
                _condition("newborn", label="适用对象为出生后的新生儿"),
                _condition("birth_age_hours", "GTE", min=48, label="初筛：出生已满48小时"),
                _condition("discharged", value=False, label="初筛：尚未出院"),
            ]})
        if repeat:
            branches.append({"all": [
                _condition("birth_age_hours", "LTE", max=42 * 24, label="复筛：出生后42天内"),
                _condition("hearing_screen_result", "IN", ["FAILED", "MISSED"], label="复筛：初筛未通过或漏筛"),
            ]})
        return ([{"any": branches, "label": "新生儿听力筛查路径"}] if branches else [
            _condition("newborn", label="适用对象为新生儿")
        ]), True

    if "孕妇" in compact or "妊娠" in conditions or "产前筛查" in title:
        requirements = [_condition("pregnant", label="当前处于妊娠期")]
        if "地中海贫血" in compact and re.search(r"(?:妊娠|孕)\s*20\s*(?:周以内|周内|周及以内)", compact):
            requirements.append(_condition("gestational_weeks", "LTE", max=20, label="妊娠20周以内"))
            if re.search(r"未(?:进行|做|接受)过?", compact):
                requirements.append(_condition("thalassemia_tested", value=False, label="既往未做地中海贫血基因检测"))
        else:
            windows = re.findall(r"(\d{1,2})[-－—~～至](\d{1,2})周", conditions)
            if windows:
                requirements.append({"any": [
                    _condition("gestational_weeks", "BETWEEN", min=int(lo), max=int(hi),
                            label=f"孕周符合原文的{lo}至{hi}周范围")
                    for lo, hi in windows
                ], "label": "妊娠筛查孕周范围"})
        return requirements, True

    if "新生儿" in compact and re.search(r"筛查|基因检测|遗传四项", compact):
        return [_condition("newborn", label="适用对象为新生儿")], True

    requirements = []
    if "筛查" in title:
        age_range = re.search(
            r"(?<!\d)(\d{1,3})\s*(?:周?岁)?\s*[-－–—~～至到]\s*(\d{1,3})\s*周?岁",
            title,
        )
        if age_range:
            minimum, maximum = map(int, age_range.groups())
            if 0 <= minimum <= maximum <= 120:
                requirements.append(_condition(
                    "age", "BETWEEN", min=minimum, max=maximum,
                    label=f"筛查对象年龄为{minimum}至{maximum}周岁",
                ))
                if "结直肠癌筛查" in title:
                    return requirements, True

    if "危房改造" in title and "无房户" in compact and re.search(r"唯一住房|仅有一处住房", compact):
        requirements.append({"any": [
            _condition("housing_units", value=0, scope="family", label="核实为无房户"),
            {"all": [
                _condition("housing_units", value=1, scope="family", label="现有唯一一处住房"),
                _condition("housing_hazard_grade", "IN", ["C", "D"], scope="family", label="住房已鉴定为C级或D级危房"),
            ]},
        ], "label": "唯一住房为C/D级危房或无房"})
        if re.search(r"六类对象|六类低收入|农村低收入群体", compact):
            requirements.append(_condition("housing_aid_audience", scope="family"))

    if "住房" in title and re.search(r"因灾住房(?:倒塌|一般损坏|严重损坏)|因灾.{0,6}住房倒塌", compact):
        requirements.append(_condition("disaster_housing_damage", scope="family"))

    if "规范转诊" in compact and "在省内就医" in compact and all(
        term in compact for term in ("基本医保", "大病保险", "医疗救助")
    ):
        requirements.extend([
            _condition("formal_referral", label="已办理规范转诊"),
            _condition("in_province_care", label="本次在江西省内就医"),
            _condition("triple_medical_settlement", label="已完成三重制度结算"),
        ])
        threshold = re.search(r"(?:超过|达到).{0,40}人均可支配收入(\d+(?:\.\d+)?)%", compact)
        if threshold:
            requirements.append(_condition(
                "local_income_self_pay_ratio", "GT" if threshold[0].startswith("超过") else "GTE",
                min=float(threshold[1]) / 100,
                label=f"政策内累计自付费用满足原文收入基数的{threshold[1]}%门槛",
            ))

    if re.search(r"非寄宿|不寄宿|走读", f"{title} {target} {conditions}"):
        requirements.append(_condition("boarding", value=False, label="在校走读或非寄宿"))
    elif re.search(r"寄宿(?:在校|学生|生|制)", f"{title} {target} {conditions}"):
        requirements.append(_condition("boarding", label="在校寄宿"))

    if "创业补贴" in title and "首次" in compact:
        if re.search(r"(?:江西省|我省)(?:行政区域)?内?首次(?:创办|创业)", compact):
            requirements.append(_condition("business_in_province", label="在江西省内登记经营"))
        requirements.append(_condition("first_business", label="有首次创业事实"))
        if re.search(r"(?:登记|注册|营业).{0,32}(?:正常)?经营.{0,6}(?:1|一)年|正常运营(?:满)?(?:1|一)年", compact):
            requirements.append(_condition("business_operation_months", "GTE", min=12, label="已正常经营满一年"))
    if "创业补贴" in title and re.search(r"返乡(?:入乡)?农民工", compact):
        graduate = _condition("special_tags", "IN", ["高校毕业生"], label="属于高校毕业生")
        if re.search(r"离校(?:2|二|两)年内", compact):
            graduate = {"all": [
                graduate, _condition("months_since_graduation", "LTE", max=24, label="高校离校不超过两年"),
            ]}
        alt_audiences = [
            graduate,
            _condition("special_tags", "IN", ["失业/就业困难", "返乡农民工"], label="属于就业困难人员或返乡农民工"),
        ]
        if re.search(r"脱贫(?:人口|家庭|户|劳动力)|监测(?:对象|户)|防止返贫", compact):
            alt_audiences.append(
                _condition("identities", "IN", ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"], scope="family", label="属于脱贫劳动力或防止返贫监测对象")
            )
        requirements.append({"any": alt_audiences, "label": "符合创业补贴适用对象之一"})
    return requirements, False


def effective_matching_rule(rule, title, version):
    """Apply supported source constraints to legacy rules without writing approvals.
    取政策实际生效的匹配规则：历史规则按当前版本信息升级，避免旧口径继续生效。"""
    target, conditions, content = (version.target_groups_text or "", version.conditions_text or "", version.content_text or "")
    rule = _upgrade_legacy_rule(rule, title, version)
    return apply_member_requirements(rule, title, target, conditions, content)


def apply_member_requirements(rule, title, target, conditions, content):
    """把成员级硬性要求并入规则，保证个人级政策按每位成员独立核验。"""
    if not rule:
        return rule
    source = f"{target} {conditions} {content}"
    issues = source_issues(title, target, conditions, content)
    if issues and ("困难残疾人生活补贴" in title or "职业技能鉴定补贴" in title):
        if any("摘录缺少" in issue or "初次鉴定条款" in issue for issue in issues):
            rule = {**rule, "source_blockers": issues}
    requirements, replace = [], set()
    if re.search(r"务工.*(?:交通|补贴|奖补)|交通.*(?:务工|补贴)|跨省务工", title) and ("省外" in f"{title} {source}" or "跨省" in f"{title} {source}"):
        duration = re.search(
            r"(?:连续|稳定|累计|务工|就业)[^。；;\n]{0,12}?(\d+)\s*个?月",
            source,
        )
        req_m = int(duration[1]) if duration else (3 if "三个月" in source else None)
        if req_m:
            requirements.append(_condition("out_of_province_work_months", "GTE", min=req_m,
                                           label=f"本人省外稳定务工满{req_m}个月"))
            replace.add("person.migrant_worker")
    if re.fullmatch(r"城乡居民基本养老保险代缴[（(]补\s*100\s*元基数[）)]", title.strip()):
        # This source sets eligibility for contribution assistance, including new enrollment.
        audience = []
        if "低保" in target:
            audience.append(_condition("receives_dibao", label="本人为低保对象"))
        if "特困" in target:
            audience.append(_condition("receives_tek", label="本人已纳入特困供养"))
        if "重度残疾" in target:
            audience.append(_condition("special_tags", "IN", ["重度残疾"], label="本人为重度残疾人"))
        household_groups = []
        if re.search(r"脱贫户|脱贫人口|返贫致贫人口", target):
            household_groups.append("脱贫户/脱贫人口")
        if re.search(r"监测对象|监测户|防止返贫致贫对象", target):
            household_groups.append("监测对象(防止返贫致贫对象)")
        if household_groups:
            audience.append(_condition("identities", "IN", household_groups, scope="family", label="本户具有政策原文列明的帮扶身份"))
        if not audience:
            return {**rule, "source_blockers": ["代缴原文缺少可识别的适用对象，请核对政策来源。"]}
        minimum = re.search(r"年满\s*(\d+)\s*(?:周)?岁", conditions)
        if not minimum or not all(re.search(pattern, conditions) for pattern in (
            r"不含在校(?:学生|生)", r"江西(?:省)?户籍",
            r"未参加(?:城镇)?(?:企业)?职工(?:基本)?养老保险",
        )):
            return {**rule, "source_blockers": ["请核对代缴政策的年龄、在校、户籍和职工养老保险条件。"]}
        requirements.extend([
            {"any": audience, "label": "符合代缴对象之一"},
            # 年龄：地方经办口径普遍限定 16-59 周岁（余干县/修水县/三清山/抚州高新区/横峰县）。
            # 省级明白纸只写“年满16周岁”未写上限，但制度上 60 周岁为待遇领取起点，
            # 故代缴（缴费端）统一按“未满60周岁”封顶（闭区间故取 max=59）；60 岁及以上应走“待遇”。
            _condition("age", "BETWEEN", min=max(int(minimum[1]), 16), max=59, label="年满16周岁且未满60周岁（缴费阶段）"),
            _condition("is_student", "NOT_EQ", True, label="非在校学生"),
            _condition("jiangxi_hukou", label="本人具有江西户籍"),
            _condition("employee_pension_enrolled", value=False, label="未参加职工基本养老保险"),
            _condition("pension_contribution_phase", label="待核实是否仍处于养老保险缴费阶段"),
        ])
        replace.update({"family.identities", "family.has_medical_need", "person.pension_insurance_enrolled", "person.special_tags"})
    elif (
        re.search(r"养老(?:保险|金).*代缴|代缴.*养老(?:保险|金)|参加城乡居民养老保险社保帮扶|城乡居民基本养老保险补贴", title)
        and not re.search(r"独女|二女|计生", f"{title} {source}")
    ):
        authored_pension = f"{target} {conditions} {content}"
        audience = []
        if "低保" in authored_pension:
            audience.append(_condition("receives_dibao", label="本人为低保对象"))
        if "特困" in authored_pension or "五保" in authored_pension:
            audience.append(_condition("receives_tek", label="本人已纳入特困供养"))
        if "重度残疾" in authored_pension:
            audience.append(_condition("special_tags", "IN", ["重度残疾"], label="本人为重度残疾人"))
        household_groups = []
        if re.search(r"脱贫户|脱贫人口|返贫致贫人口|建档立卡|贫困人员", authored_pension):
            household_groups.append("脱贫户/脱贫人口")
        if re.search(r"监测对象|监测户|防止返贫", authored_pension):
            household_groups.append("监测对象(防止返贫致贫对象)")
        if household_groups:
            audience.append(_condition("identities", "IN", household_groups, scope="family", label="本户属于脱贫户或防止返贫监测对象"))
        if audience:
            requirements.append({"any": audience, "label": "符合养老保险帮扶困难对象之一"})
            replace.update({"family.identities", "person.special_tags"})
        has_benefit_clause = bool(re.search(r"支付终身|发放.{0,12}养老保险待遇|年满\s*60\s*周?岁.{0,16}领取", f"{title} {source}"))
        if not has_benefit_clause:
            replace.add("person.pension_insurance_enrolled")
            requirements.append(_condition("pension_contribution_phase", label="处于城乡居民养老保险缴费阶段"))
            if re.search(r"年满\s*(?:16|十六)\s*周?岁|16\s*[-~至]\s*59\s*周?岁", f"{conditions} {content}"):
                # 纯代缴（无“支付终身”等领待条款）同属缴费端，按“未满60周岁”封顶（闭区间取 59）。
                requirements.append(_condition("age", "BETWEEN", min=16, max=59, label="年满16周岁且未满60周岁（缴费阶段）"))
            if re.search(r"不含在校|非在校|不包含在校", f"{conditions} {content}"):
                requirements.append(_condition("is_student", "NOT_EQ", True, label="非在校学生"))
            if re.search(r"未参加.{0,10}职工.{0,6}养老保险|没有参加职工养老保险", f"{conditions} {content}"):
                requirements.append(_condition("employee_pension_enrolled", value=False, label="未参加职工基本养老保险"))
    if "职业技能鉴定补贴" in title:
        # Title/body conflicts and unspecified source versions cannot establish eligibility.
        if "五类人员" in source and re.search(r"初次.{0,14}(?:鉴定|认定)", source):
            audience = _condition("skill_subsidy_audience")
            if re.search(r"五类人员(?:以及|和|及)职业院校(?:在校)?学生", source):
                audience = {"any": [audience, _condition("vocational_student")]}
            requirements.extend([audience, _condition("first_skill_assessment"), _condition("skill_assessment_certificate")])
            exclusions = " ".join(re.findall(r"(?:不含|不包括)[^）)；。]+", source))
            if "职业院校" in exclusions:
                requirements.append(_condition("vocational_student", value=False))
            if "劳动预备制" in exclusions:
                requirements.append(_condition("preemployment_training", value=False))
        else:
            return {
                **rule,
                "source_blockers": list(dict.fromkeys([
                    *rule.get("source_blockers", []), "请校核原文列明的职业技能鉴定补贴适用对象及首次鉴定条款。",
                ])),
            }
        replace.update({"family.identities", "person.special_tags", "person.is_student", "person.education_stage", "person.migrant_worker", "person.skill_assessment_source_verified"})

    if re.search(r"享受低保的持证残疾人|低保(?:家庭|对象)中的持证残疾人", source):
        requirements.extend([_condition("receives_dibao"), _condition("disability_certified")])
        replace.add("family.identities")

    authored_audience = f"{target} {conditions}"
    for key, scheme in MEDICARE_SCHEMES.items():
        if re.search(rf"(?:未参加|未参保|未缴纳)\s*{scheme}", authored_audience):
            requirements.append(_condition(key, value=False))
        elif re.search(rf"(?:已参加|参加)\s*{scheme}|{scheme}参保人员", authored_audience):
            # An aggregate with both schemes is a distinct condition, not two requirements.
            if not re.search(
                r"含(?:城镇)?(?:企业)?职工(?:基本)?(?:医保|医疗保险)|居民.{0,12}(?:或|和|及).{0,8}职工|职工.{0,12}(?:或|和|及).{0,8}居民",
                authored_audience,
            ):
                requirements.append(_condition(key))

    eligibility = rule.get("eligibility") or {}
    existing_fields = {c.get("field") for c in eligibility.get("all", []) if isinstance(c, dict)}
    if re.search(r"寄宿生(?:和|及|、|与|或)非寄宿生|寄宿(?:和|及|与)非寄宿", title):
        replace.add("person.boarding")
    elif "person.boarding" not in existing_fields:
        if re.search(r"非寄宿|不寄宿|走读", f"{title} {target} {conditions}"):
            requirements.append(_condition("boarding", value=False, label="在校走读或非寄宿"))
        elif re.search(r"寄宿(?:在校|学生|生|制)", f"{title} {target} {conditions}"):
            requirements.append(_condition("boarding", label="在校寄宿"))
    if title.strip() in ("免学杂费", "免学费") and "person.is_student" in existing_fields and "person.education_stage" not in existing_fields:
        stages = extract_policy_education_stages(title, target, conditions, "", content_text=content)
        if stages:
            requirements.append({
                "op": "IN",
                "field": "person.education_stage",
                "label": f"就读学段要求：{'/'.join(stages)}",
                "value": stages,
                "required_level": "HARD",
            })
    # 1) 中考/高考/考取大学/滋蕙计划等升学节点政策，或已有规则中含被“一、二、三年级”/排除条款污染的学段节点，统一按清洗后学段覆写
    clean_stages = extract_policy_education_stages(title, target, conditions, "", content_text=content)
    if clean_stages:
        existing_stage_node = next(
            (c for c in eligibility.get("all", []) if isinstance(c, dict) and c.get("field") == "person.education_stage"),
            None,
        )
        is_exam_milestone = bool(re.search(r"中考|高考加分|高考入学|考取大学|大学新生|滋蕙计划", title))
        if is_exam_milestone and "person.education_stage" not in existing_fields:
            requirements.append({
                "op": "EQ",
                "field": "person.is_student",
                "label": "就学情况：家庭中有对应学段在校学生",
                "value": True,
                "required_level": "HARD",
            })
            requirements.append({
                "op": "IN",
                "field": "person.education_stage",
                "label": f"就读学段要求：{'/'.join(clean_stages)}",
                "value": clean_stages,
                "required_level": "HARD",
            })
        elif existing_stage_node is not None:
            stored_vals = existing_stage_node.get("value")
            stored_list = stored_vals if isinstance(stored_vals, list) else ([stored_vals] if stored_vals else [])
            # 仅当旧规则多出非适用学段（如中职助学金误带“小学”、普通高中助学金因“不包括中职”误带“中职”）时收窄
            if stored_list and set(stored_list) != set(clean_stages) and (
                ("小学" in stored_list and "小学" not in clean_stages)
                or ("中职" in stored_list and "中职" not in clean_stages and re.search(r"不包括|不含", f"{target} {conditions}"))
                or is_exam_milestone
            ):
                requirements.append({
                    "op": "IN",
                    "field": "person.education_stage",
                    "label": f"就读学段要求：{'/'.join(clean_stages)}",
                    "value": clean_stages,
                    "required_level": "HARD",
                })
                replace.add("person.education_stage")
    if (
        ("person.education_stage" in existing_fields or "person.is_student" in existing_fields)
        and "person.age" in existing_fields
        and not re.search(r"\d+\s*[-~至到—]\s*\d+\s*周?岁|年满\s*\d+\s*周?岁|\d+\s*周?岁(?:以上|以下)", f"{title} {conditions}")
    ):
        replace.add("person.age")
    if any(w in title for w in ("机动轮椅车", "轮椅车燃油")):
        requirements.append(_condition("special_tags", "IN", ["残疾人机动轮椅车"], label="特定受众资格：残疾人机动轮椅车"))
        replace.add("person.special_tags")
    elif any(w in title for w in ("社保补贴", "社会保险补贴")) and "就业困难人员" in authored_audience:
        requirements.append(_condition("special_tags", "IN", ["失业/就业困难"], label="特定受众资格：失业/就业困难"))
    if (
        "残疾" in title
        and not (existing_fields & {"person.health_status", "person.disability_certified", "person.special_tags"})
        and not any(r.get("field") in {"person.health_status", "person.disability_certified", "person.special_tags"} for r in requirements if isinstance(r, dict))
    ):
        requirements.append({
            "op": "IN",
            "field": "person.health_status",
            "label": "健康状况要求：残疾",
            "value": ["残疾", "重度残疾"],
            "required_level": "HARD",
        })
    special_tags = extract_policy_special_tags(title, target, conditions, content_text=content)
    if (
        special_tags
        and "person.special_tags" not in existing_fields
        and not any(r.get("field") == "person.special_tags" for r in requirements if isinstance(r, dict))
        and not ("创业补贴" in title and bool(re.search(r"返乡(?:入乡)?农民工", f"{target} {conditions}")))
    ):
        requirements.append(_condition(
            "special_tags", "IN", special_tags, label=f"特定受众资格：{'/'.join(special_tags)}"
        ))
    # 清理历史规则中把“农机购置与应用补贴/承包耕地/农业机械”等非具体农作物品种误编译进 family.industry_crops 的条件节点，
    # 避免已入库农机/耕地类普惠政策因字面品种不等而漏判或被压到参考
    all_nodes = eligibility.get("all", [])
    cleaned_non_crop_nodes = False
    sanitized_all = []
    for node in all_nodes:
        if isinstance(node, dict) and node.get("field") == "family.industry_crops":
            vals = node.get("value")
            val_list = vals if isinstance(vals, list) else ([vals] if vals is not None else [])
            if val_list and all(is_non_crop_industry_placeholder(str(v)) for v in val_list):
                cleaned_non_crop_nodes = True
                continue
        sanitized_all.append(node)
    if cleaned_non_crop_nodes:
        eligibility = {**eligibility, "all": sanitized_all}
        rule = {**rule, "eligibility": eligibility}

    if not requirements and not replace:
        return rule
    replace.update(c["field"] for c in requirements if "field" in c)
    existing = [c for c in eligibility.get("all", []) if c.get("field") not in replace and c not in requirements]
    return {**rule, "scope": "PERSON", "eligibility": {**eligibility, "all": [*existing, *requirements]}}


def _upgrade_legacy_rule(rule, title, version):
    """升级旧版规则结构，补齐新版字段与条件节点，保持向前兼容。"""
    if not rule or rule.get("schema_version") == "1.2":
        return rule
    target = version.target_groups_text or ""
    conditions = version.conditions_text or ""
    content = version.content_text or ""
    requirements, precise_health = compile_specific_requirements(title, target, conditions, content)
    if not requirements:
        return rule
    eligibility = rule.get("eligibility") or {}
    entrepreneurship = "创业补贴" in title and bool(re.search(r"返乡(?:入乡)?农民工", f"{target} {conditions}"))
    omitted = {"family.has_medical_need", "person.age"} if precise_health else set()
    if entrepreneurship:
        omitted.update({"family.identities", "person.special_tags"})
    if any("唯一住房" in condition.get("label", "") for condition in requirements):
        omitted.add("family.has_housing_need")
    preserved = [condition for condition in eligibility.get("all", []) if condition.get("field") not in omitted]
    def uses_person(node):
        """判断规则是否包含个人级条件，用于决定按成员维度还是按家庭维度评估。"""
        return node.get("field", "").startswith("person.") or any(
            uses_person(child) for group in ("all", "any") for child in node.get(group, [])
        )

    scope = "PERSON" if any(uses_person(condition) for condition in requirements) else rule.get("scope", "FAMILY")
    return {**rule, "scope": scope, "screening_measure": precise_health, "eligibility": {
        **eligibility, "all": [*preserved, *requirements],
    }}
