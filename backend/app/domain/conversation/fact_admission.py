"""Evidence-backed facts allowed to influence eligibility.

中文说明：本模块从多轮对话原文中提取“有原文证据支撑”的家庭事实，
只有被准入规则确认的事实才允许参与后续资格判定，其余仅作展示或追问。
"""

import re

from app.domain.conversation.extractor import (
    HouseholdFactExtractor,
    MEDICAL_FACT,
    MEMBER_ROLE,
    medical_expense_stated,
    stated,
)
from app.domain.matching.policy_taxonomy import (
    extract_industry_crops,
    extract_member_special_tags,
)
from app.domain.matching.policy_conditions import (
    apply_household_medicare,
    extract_policy_family_facts,
    is_non_employee_insurance_member,
    reconcile_household_hukou,
)
from app.domain.matching.regions import extract_household_address, extract_town
from app.domain.survey.interpreter import SurveyInterpreter


IDENTITIES = {
    "低保对象": r"(?:是|属于|认定为)?低保(?:户|对象)|(?:整户|全家)?享受低保(?:待遇)?|低保金\s*[：:]?\s*[1-9]",
    "脱贫户/脱贫人口": r"(?:是|属于|认定为)?(?:脱贫户|脱贫人口)",
    "监测对象(防止返贫致贫对象)": r"(?:是|属于|认定为|拟纳入|符合纳入)?(?:防止返贫(?:致贫)?(?:监测)?对象|监测户|监测对象|边缘易致贫户|突发严重困难户|脱贫不稳定户)",
    "特困人员": r"(?:是|属于|认定为)?(?:特困(?:人员|供养户|户)|五保户?)|(?:整户|全家)?享受(?:特困供养|五保)|(?:特困(?:供养)?金|五保金)\s*[：:]?\s*[1-9]",
    "残疾人": r"(?:听力|视力|肢体|智力|精神|多重)?残疾[，,]?\s*(?:残疾等级)?[一二三四1234]级残疾|持.{0,3}残疾证",
    "孤儿/困境儿童": r"(?:是|属于)?(?:孤儿|事实无人抚养儿童)",
    "高校毕业生": r"(?:是|属于)?(?:应届)?高校毕业生",
}
# 致贫原因正则由常量派生，保证与官方 10 项口径一致；
# 注意：不再识别"因缺资金/因缺技术/因缺土地"（不在官方口径内）。
from app.domain.matching.poverty_causes import POVERTY_CAUSES, normalize_poverty_cause_list

_POVERTY_CAUSE_RE = re.compile(
    "|".join(re.escape(c) for c in POVERTY_CAUSES)
    + r"|因缺劳力|缺劳动力|缺劳力|因灾|因产业项目失败"
)
UNCERTAIN = re.compile(r"想了解|咨询|申请|能否|能不能|可不可以|是否|准备|(?<!改造)(?<!帮扶)计划|假设|如果|(?<!随时)可能|不确定|吗[？?]?$")


def admit_household_facts(history: list[str]) -> tuple[dict, dict, list[str]]:
    """从多轮对话原文中提取可准入的家庭事实，返回 (事实字典, 证据映射, 待核实问题列表)。"""
    facts = {"members": [], "identities": [], "poverty_causes": []}
    evidence = {}
    household_size = None
    region_conflict = False
    member_conflicts = set()
    household_identities = set()
    member_identities = {"低保对象": "receives_dibao", "特困人员": "receives_tek"}
    for turn in history:
        previous_role = None
        # 先拆分出农户意向调查/发展意愿问卷段落，避免问卷题目/备选项（如“想种植水稻还是养殖”）
        # 污染当前客观档案的 industry_crops / has_industry_need / poverty_causes。
        archive_turn, survey_turn = SurveyInterpreter.split_archive_and_survey(turn)
        effective_turn = archive_turn if archive_turn.strip() else turn
        if survey_turn and re.search(r"耕地(?:面积)?\s*[：:=为是]?\s*[1-9]\d*(?:\.\d+)?\s*亩", survey_turn) and not re.search(r"无耕地|没有耕地", survey_turn):
            facts["has_farmland"] = True
        for sentence in re.split(r"[。；;！!\n]+|[，,](?=\s*(?:想了解|想咨询|能否|能不能|可不可以|可以(?:申请|办理|享受)|能(?:申请|办|领)|请问|是否(?:可以|符合|能)|准备|计划|打算))", effective_turn):
            sentence = sentence.strip()
            if not sentence or UNCERTAIN.search(sentence):
                # 含咨询、假设或申请意向的句子不算已确认事实，直接跳过
                continue
            household_location_clauses = []
            address_owner = previous_role
            for clause in re.split(r"[，,]", sentence):
                clause = clause.strip()
                role = MEMBER_ROLE.search(clause)
                if role:
                    address_owner = role.group()
                    continue
                if re.match(r"本户|该户|全家|全户|整户|家庭|户口(?:簿|本)", clause):
                    address_owner = None
                if not address_owner or re.match(r"家庭地址|家庭住址|全家|全户", clause):
                    household_location_clauses.append(clause)
            region = extract_household_address("，".join(household_location_clauses))
            if region:
                if facts.get("region") and facts["region"] != region and not re.search(r"更正|其实|实际|现已迁", sentence):
                    # 不同属地且无更正语气时先标记冲突，最终清空属地并生成追问
                    region_conflict = True
                else:
                    facts["region"] = region
                    evidence["region"] = sentence
                    region_conflict = False
                    town = next((value for clause in household_location_clauses
                                 if extract_household_address(clause) == region
                                 and (value := extract_town(clause))), None)
                    facts.pop("town", None)
                    evidence.pop("town", None)
                    if town:
                        facts["town"] = town
                        evidence["town"] = sentence
            for key, value in extract_policy_family_facts(sentence).items():
                facts[key] = value
                evidence[key] = sentence
            size = re.search(r"(?:全家|全户|整户|家庭共|家庭人口|户口人数|家庭人数)\s*(?:共|有|为|[：:])?\s*(\d+)\s*人|村民[，,]\s*(\d+)\s*人", sentence)
            if size:
                parsed_size = int(size.group(1) or size.group(2))
                # 已从首段建档信息解析出户人数且已收满具名成员时，不被后续自主应对能力叙述中的“未迁入亲属”改写户人数
                if not (
                    household_size is not None
                    and len(facts["members"]) == household_size
                    and all(m.get("person_name") for m in facts["members"])
                    and re.search(r"户籍未迁入|未迁入|自主应对能力", sentence)
                ):
                    household_size = parsed_size
                    facts["household_size"] = household_size
                    evidence["household_size"] = sentence
            for field, label in (
                ("annual_household_income", r"家庭(?:年|总)收入"),
                ("annual_per_capita_income", r"家庭人均(?:年|纯)?收入"),
                ("rigid_expenses", r"(?:(?:大额)?刚性支出(?:总额|总金额)?\s*[：:]?\s*(?:总金额)?|教育、医疗等刚性支出总金额)"),
                # 新增：规则 2/3 依赖的收入分项
                ("wage_income", r"工资性收入(?:[^。；\n]{0,12}?总收入)?\s*[：:]?\s*(?:总收入\s*)?"),
                ("business_income", r"生产经营性收入(?:[^。；\n]{0,12}?总收入)?\s*[：:]?\s*(?:总收入\s*)?"),
                ("transfer_income", r"转移性收入(?:[^。；\n]{0,12}?总收入)?\s*[：:]?\s*(?:总收入\s*)?"),
                ("property_income", r"财产性收入(?:[^。；\n]{0,12}?总收入)?\s*[：:]?\s*(?:总收入\s*)?"),
            ):
                amount = re.search(rf"{label}\s*(?:为|是|[：:])?\s*(-?\d+(?:\.\d+)?)\s*元", sentence)
                if amount:
                    # 收入分项字段统一转为浮点，便于后续做 ==0 与阈值比较
                    raw_val = amount.group(1)
                    facts[field] = float(raw_val) if field in (
                        "wage_income", "business_income", "transfer_income", "property_income"
                    ) else raw_val
                    evidence[field] = sentence
            # 「刚性支出」后夹带支出构成（如“刚性支出：医疗消费7100元”）时，标签后不紧跟数字，
            # 上面的正则取不到金额，这里补齐，避免刚性支出整体丢失。
            if "rigid_expenses" not in facts and "刚性支出" in sentence:
                rigid_amount = re.search(r"刚性支出[^。；\n]{0,24}?(-?\d+(?:\.\d+)?)\s*元", sentence)
                if rigid_amount:
                    facts["rigid_expenses"] = rigid_amount.group(1)
                    evidence["rigid_expenses"] = sentence
            roles = list(MEMBER_ROLE.finditer(sentence))
            if roles:
                previous_role = roles[-1].group()
            elif re.match(r"本户|该户|全家|全户|整户|家庭|户口|所在", sentence):
                # 句子切回整户主语时清空成员上下文，防止后续整户属性挂到上一成员
                previous_role = None
            household_subject = re.match(r"(?:本户|该户|全家|全户|整户|家庭)(?:目前|当前)?(?:已)?(?:为|是|系|属于|认定为|被认定为)?", sentence)
            identity_text = sentence[household_subject.end():] if household_subject else sentence
            for identity, pattern in IDENTITIES.items():
                label = identity.split("/")[0].split("(")[0]
                if re.search(r"(?:不是|并非|不属于|未享受|不享受|已退出|取消|不纳入|无需纳入|暂不纳入|不符合纳入).{0,6}" + re.escape(label.removesuffix("对象")), sentence):
                    # 明确否定时撤销整户身份认定，并同步清理对应证据
                    if household_subject or not previous_role or identity not in member_identities:
                        household_identities.discard(identity)
                        if identity in facts["identities"]:
                            facts["identities"].remove(identity)
                        evidence.pop(f"identity:{identity}", None)
                elif (
                    (identity == "低保对象" and re.search(r"低保金\s*[：:]?\s*[1-9]|(?:整户|全家|本户|该户)享受低保(?!\s*或)", sentence))
                    or (identity == "特困人员" and re.search(r"(?:整户|全家|本户|该户)享受(?:特困供养|五保)|(?:特困(?:供养)?金|五保金)\s*[：:]?\s*[1-9]", sentence))
                    or (
                        identity == "监测对象(防止返贫致贫对象)"
                        and re.search(
                            r"(?:拟纳入|符合纳入|已纳入|属于|认定为|风险类型为)\s*(?:防止返贫(?:致贫)?(?:监测)?对象|监测户|监测对象|边缘易致贫户|突发严重困难户|脱贫不稳定户)"
                            r"|(?:^|[，,；;\s])(?:纳入监测|同意监测)(?:$|[，,。；;\s])",
                            sentence,
                        )
                        and not re.search(r"不纳入|无需纳入|暂不纳入|不符合纳入", sentence)
                    )
                    or (identity == "残疾人" and re.search(r"(?:[一二三四1234]级.{0,4}残疾|持.{0,3}残疾证)", sentence))
                    or any(re.fullmatch(pattern, part.strip()) for part in re.split(r"[，,:：]", identity_text))
                ):
                    if identity not in facts["identities"]:
                        facts["identities"].append(identity)
                    evidence[f"identity:{identity}"] = sentence
                    if identity in member_identities and (household_subject or not previous_role):
                        household_identities.add(identity)
            # 只截取逗号前的致贫原因列举片段，防止后半句“其他自主应对能力相关情况”误命中「其他」
            cause_clause = re.search(r"(?:致贫原因|突出困难|主要风险|纳入原因)(?:为|是|[：:])?\s*([^，,。；;\n]+)", sentence)
            if cause_clause:
                found_causes = normalize_poverty_cause_list(_POVERTY_CAUSE_RE.findall(cause_clause.group(1)))
                if found_causes:
                    facts["poverty_causes"] = normalize_poverty_cause_list(
                        [*facts["poverty_causes"], *found_causes]
                    )
                    evidence["poverty_causes"] = sentence
            else:
                # 兜底识别自由叙述段（如“五、纳入建议：罗序华因病丧失劳动能力”“刚性支出：因病：53905元”）中的显式致贫原因（排除泛词“其他”与“四、因灾损失”栏目头）
                if not re.match(r"^[一二三四五六七八九十]+、", sentence) and "因灾损失" not in sentence:
                    explicit_causes = [
                        c for c in normalize_poverty_cause_list(_POVERTY_CAUSE_RE.findall(sentence))
                        if c != "其他"
                    ]
                    if explicit_causes and not re.search(r"不存在|无因|没有因|非因", sentence):
                        facts["poverty_causes"] = normalize_poverty_cause_list(
                            [*facts["poverty_causes"], *explicit_causes]
                        )
                        evidence.setdefault("poverty_causes", sentence)
            for field, pattern in (
                ("has_medical_need", MEDICAL_FACT),
                ("has_housing_need", re.compile(r"房屋漏雨|鉴定为[CDＣＤ]级危房|房屋开裂|危房|非安全住房|简易房|土坯房|住房安全.{0,4}(?:隐患|问题)")),
                ("has_industry_need", re.compile(r"(?:种植|养殖).{0,16}\d+(?:亩|头|只)|(?:计划|打算|发展).{0,8}(?:种植|养殖|产业)")),
                ("has_water_need", re.compile(r"饮水困难|水质不达标|饮水(?:安全)?(?:存在)?(?:隐患|问题)(?!佐证|说明|附件|材料|证明)|饮水有问题|吃水困难")),
                ("has_disaster_need", re.compile(r"受灾|因灾(?:导致|造成)|(?<![一二三四五六七八九十]、)因灾损失(?![：:]?\s*$)|洪涝|火灾|台风")),
            ):
                if any(stated(part, pattern) for part in re.split(r"[，,]", sentence)):
                    if field == "has_water_need" and facts.get("has_water_need") is False and re.search(r"佐证|附件|材料|说明", sentence):
                        continue
                    facts[field] = True
                    evidence[field] = sentence
            # 带金额的医疗支出（如“刚性支出：医疗消费7100元”）视为存在医疗需求证据
            if not facts.get("has_medical_need"):
                if any(medical_expense_stated(part) for part in re.split(r"[，,]", sentence)):
                    facts["has_medical_need"] = True
                    evidence["has_medical_need"] = sentence
            if re.search(r"非安全住房|简易房|鉴定为[CDＣＤ]级危房", sentence):
                facts["has_housing_need"] = True
                facts["housing_safe"] = False
                evidence["has_housing_need"] = sentence
            if re.search(r"不存在饮水安全问题|饮水无问题|水质达标", sentence):
                facts["has_water_need"] = False
            if re.search(r"自有住房|自建房|商品房|保障房|安置房", sentence) and not re.search(r"无房户|没有自有住房|无自有住房", sentence):
                facts["has_own_housing"] = True
            has_sent_hazard = bool(
                re.search(r"危房|非安全住房|简易房|漏雨|开裂|倒塌|损坏|土坯房|危旧|修房|[CDＣＤ]级|存在住房(?:安全)?(?:隐患|问题)|住房存在(?:安全)?(?:隐患|问题)|住房困难", sentence)
            )
            if (
                re.search(r"属于安全住房|住房安全稳固|稳固安全住房|不存在住房安全问题|住房饮水无问题|住房无问题|住房安全无问题", sentence)
                or (facts.get("has_own_housing") and not has_sent_hazard and not facts.get("has_housing_need"))
            ) and not has_sent_hazard:
                facts["has_housing_need"] = False
                facts["housing_safe"] = True
            if re.search(r"不存在义务教育阶段失学或辍学学生|无失学辍学", sentence):
                facts["no_compulsory_dropout"] = True
            if (
                re.search(r"耕地(?:面积)?\s*[：:=为是]?\s*[1-9]|承包(?:耕地|水田|旱地|田地)|水田\s*[1-9]|旱地\s*[1-9]", sentence)
                and not re.search(r"无耕地|没有耕地|耕地(?:面积)?\s*[：:=为是]?\s*0(?:\.0+)?\s*亩", sentence)
            ):
                facts["has_farmland"] = True
            crops = extract_industry_crops(conditions=sentence)
            if crops and not re.search(r"未种植|未养殖|没有种植|没有养殖|不种植|不养殖", sentence):
                existing_crops = facts.setdefault("industry_crops", [])
                for c in crops:
                    if c not in existing_crops:
                        existing_crops.append(c)
            stags = extract_member_special_tags(sentence)
            if stags:
                existing_stags = facts.setdefault("special_tags", [])
                for st in stags:
                    if st not in existing_stags:
                        existing_stags.append(st)
            member_text = sentence
            if previous_role and not roles and (
                re.match(r"(?:具有)?江西(?:省)?户籍|(?:非江西|没有江西)(?:省)?户籍|户籍(?:地|地址)?[在为是：:]|户口[在为是：:]|未就业|目前(?:未就业|无业|待业)|(?:未|已|正在)参加|正在缴纳|(?:正在)?(?:读|上|就读)|已毕业|在读", sentence)
                and not re.search(r"人数|\d+\s*人", sentence)
            ):
                # 省略主语的续句按上一成员补全称谓，保证属性落到正确成员
                member_text = f"{previous_role}，{sentence}"
            for member in HouseholdFactExtractor._extract_members(member_text):
                if member["role_name"].startswith("成员") and not re.search(
                    re.escape(member["role_name"]) + r"(?![0-9])", member_text
                ):
                    # 占位称谓“成员N”在原文无对应编号时多为误抽，跳过
                    continue
                role = member["role_name"]
                prior = next((m for m in facts["members"] if m["role_name"] == role), None)
                if prior is None and not member.get("person_name"):
                    # 匹配档案后续说明段中通过姓名或唯一角色引用的已建档具名成员
                    by_name = [
                        m for m in facts["members"]
                        if m.get("person_name") and m["person_name"] in member_text
                    ]
                    if len(by_name) == 1:
                        prior = by_name[0]
                    else:
                        role_aliases = {
                            "儿子": ("儿子", "之子"),
                            "之子": ("儿子", "之子"),
                            "女儿": ("女儿", "之女"),
                            "之女": ("女儿", "之女"),
                            "母亲": ("母亲", "之母"),
                            "之母": ("母亲", "之母"),
                            "父亲": ("父亲", "之父"),
                            "之父": ("父亲", "之父"),
                            "孙子": ("孙子", "之孙子", "之孙"),
                            "孙女": ("孙女", "之孙女"),
                        }.get(role, (role,))
                        by_base = [
                            m for m in facts["members"]
                            if m.get("base_role") in role_aliases
                            and (member.get("age") is None or m.get("age") in (None, member.get("age")))
                        ]
                        if len(by_base) == 1:
                            prior = by_base[0]
                if prior is None:
                    if (
                        household_size is not None
                        and len(facts["members"]) == household_size
                        and all(m.get("person_name") for m in facts["members"])
                        and not member.get("person_name")
                    ):
                        # 已提取满整户具名档案成员时，忽略后续说明段落中提及的外嫁/已故等非本户无名角色
                        continue
                    prior = {"role_name": role}
                    facts["members"].append(prior)
                role = prior["role_name"]
                if member.get("is_student") is False:
                    prior.pop("education_stages", None)
                    evidence.pop(f"member:{role}:education_stages", None)
                for key, value in member.items():
                    if key != "role_name" and value is not None and value != []:
                        evidence_key = f"member:{role}:{key}"
                        if key in ("health_tags", "special_tags", "education_stages") and isinstance(value, list):
                            prior[key] = list(dict.fromkeys([*(prior.get(key) or []), *value]))
                            evidence[evidence_key] = sentence
                            continue
                        if key == "age" and prior.get(key) not in (None, value) and not re.search(r"更正|实际|其实", sentence):
                            # 同一成员年龄前后矛盾且无更正说明时，先摘除年龄并记录待核实
                            member_conflicts.add(role)
                            prior.pop(key, None)
                            evidence.pop(evidence_key, None)
                            continue
                        if key == "age" and role in member_conflicts:
                            if not re.search(r"更正|实际|其实", sentence):
                                continue
                            member_conflicts.remove(role)
                        prior[key] = value
                        evidence[evidence_key] = sentence
    member_only = [
        identity for identity, key in member_identities.items()
        if identity not in household_identities and any(m.get(key) is True for m in facts["members"])
    ]
    # 身份仅由个别成员命中时记为“仅部分成员享受”，后续按成员分别套用政策
    for identity, key in member_identities.items():
        if identity not in household_identities and identity not in member_only and any(
            m.get(key) is False for m in facts["members"]
        ):
            if identity in facts["identities"]:
                facts["identities"].remove(identity)
            evidence.pop(f"identity:{identity}", None)
    if member_only:
        facts["member_only_identities"] = member_only
    if any(member.get("is_student") is True for member in facts["members"]):
        facts["has_student"] = True
        evidence["has_student"] = next(value for key, value in evidence.items() if key.endswith(":is_student"))
    questions = []
    if region_conflict:
        # 属地存在歧义时宁可留空并追问，也不能带错属地进入匹配
        facts.pop("region", None)
        evidence.pop("region", None)
        questions.append("原文提到不同地区，请确认这户用于申请的属地。")
    if household_size is not None and len(facts["members"]) > household_size:
        # 成员数超过原文户人数，说明抽取可能串户，整批成员回退并请用户确认
        facts["members"] = []
        facts.pop("has_student", None)
        evidence.pop("has_student", None)
        evidence = {key: value for key, value in evidence.items() if not key.startswith("member:")}
        questions.append(f"原文写明家庭有 {household_size} 人，但识别到更多成员，请确认成员及各自情况。")
    for role in sorted(member_conflicts):
        questions.append(f"原文对{role}年龄的描述不一致，请确认年龄。")
    hukou_question = reconcile_household_hukou(facts)
    if hukou_question:
        questions.append(hukou_question)
    summary, coverage_questions = apply_household_medicare(facts["members"], history, household_size)
    if summary:
        facts["medicare_count"] = summary
    questions.extend(coverage_questions)
    joined_history = "\n".join(history)
    is_archive_doc = household_size is not None and "一、家庭基本情况" in joined_history
    is_village_no_civil = bool(re.search(r"村民[，,]\s*\d+\s*人", joined_history)) and "无公职人员" in joined_history
    # 村级档案明确“无公职人员”时，普通家庭成员不可能参加职工养老，可安全判定为非职工参保
    for idx, mem in enumerate(facts["members"], start=1):
        mem.setdefault("member_ref_id", f"P{idx:02d}")
        HouseholdFactExtractor._finalize_member_student_status(mem)
        if mem.get("is_student") is None and is_archive_doc:
            # 标准档案已列全成员，未标注在读即视为非在校生
            mem["is_student"] = False
        if mem.get("boarding") is None and (
            (mem.get("is_student") is not False and mem.get("boarding_fee") == 0)
            or (mem.get("education_stages") and set(mem["education_stages"]) <= {"小学", "学前"})
        ):
            # 小学/学前阶段且无寄宿费记录，按走读处理
            mem["boarding"] = False
        if (
            is_village_no_civil
            and mem.get("employee_pension_enrolled") is None
            and is_non_employee_insurance_member(mem, facts)
        ):
            mem["employee_pension_enrolled"] = False
    if (
        household_size is not None
        and len(facts["members"]) == household_size
        and facts["members"]
        and all(m.get("is_student") is False for m in facts["members"])
        and facts.get("has_student") is None
    ):
        facts["has_student"] = False
    if re.search(r"(?:养老金或离退休金|养老保险金|养老金|离退休金|退休金)\s*[：:]?\s*[1-9]\d*(?:\.\d+)?\s*元", joined_history):
        for mem in facts["members"]:
            if (mem.get("age") or 0) >= 60 and mem.get("receives_pension") is None:
                mem["receives_pension"] = True
            # 已核实按月领取养老金 ⇒ 必然已参加城乡居民基本养老保险（制度前提，非推断）。
            # 直接认定，不再受户级金额阈值或劳动能力画像影响。
            if (mem.get("age") or 0) >= 60 and mem.get("receives_pension") is True:
                if mem.get("pension_insurance_enrolled") is None:
                    mem["pension_insurance_enrolled"] = True
                continue
            if (
                (mem.get("age") or 0) >= 60
                and mem.get("pension_insurance_enrolled") is None
                and is_non_employee_insurance_member(mem, facts)
            ):
                mem["pension_insurance_enrolled"] = True
    # 关联第3节收入明细中的“姓名+务工月数”（如“付丽平累计务工月数：6个月”“周求龙务工11月”）到对应成员
    for wm_match in re.finditer(r"([\u4e00-\u9fa5]{2,4}?)(?:累计)?务工(?:月数)?\s*[：:]?\s*(\d{1,2})\s*个?月", joined_history):
        w_name, w_months_str = wm_match.group(1), wm_match.group(2)
        w_months = int(w_months_str)
        for mem in facts["members"]:
            if mem.get("person_name") == w_name:
                mem["work_months"] = max(mem.get("work_months") or 0, w_months)
                if mem.get("uncontinuous_migrant_work") and w_months < 3:
                    mem["out_of_province_work_months"] = w_months
                    mem["confirmed_out_of_province_work"] = False
                elif mem.get("confirmed_out_of_province_work") is True:
                    mem["out_of_province_work_months"] = max(mem.get("out_of_province_work_months") or 0, w_months)

    has_dibao_money = bool(re.search(r"低保金\s*[：:]?\s*[1-9]", joined_history))
    has_tek_money = bool(re.search(r"(?:特困(?:供养)?金|五保金)\s*[：:]?\s*[1-9]", joined_history))
    has_wage_income = bool(re.search(r"工资性收入\s*[：:]\s*(?:总收入\s*)?[1-9]", joined_history))
    # 上面三个标志用于消解“低保或特困”这类模板合并表述，金额/工资为 0 时不能作为已享受依据
    # 若整户有低保金，但某成员明确标注“未享受低保”（如部分成员分户/单人保），纳入 member_only_identities 避免误套用至未享受成员
    if "低保对象" in facts["identities"] and any(m.get("receives_dibao") is False for m in facts["members"]):
        mo_list = facts.setdefault("member_only_identities", [])
        if "低保对象" not in mo_list:
            mo_list.append("低保对象")
        for mem in facts["members"]:
            if mem.get("receives_dibao") is None:
                mem["receives_dibao"] = True

    has_income_section = bool(is_archive_doc or "转移性收入" in joined_history)
    # 在建档/监测标准档案中消解模板合并字段“享受低保或特困待遇”：
    # 1) 有明确低保金(>0)且无特困金 -> 实为低保，非特困；
    # 2) 有工资性收入或法定赡养义务人有赡养能力 -> 不符合特困“三无”硬门槛，故“享受低保或特困待遇”必然为低保对象！
    has_cohabiting_able_or_student = len(facts["members"]) >= 2 and any(
        m.get("is_student") is True
        or any(k in (m.get("labor_capacity") or "") for k in ("普通劳动", "技能劳动", "弱劳动", "半劳动"))
        or m.get("explicit_healthy") is True
        for m in facts["members"]
    )
    if is_archive_doc and not has_tek_money and (
        has_dibao_money
        or has_wage_income
        or has_cohabiting_able_or_student
        or "非共同生活法定赡养义务人有赡养能力" in joined_history
    ):
        facts["household_tek_absent"] = True
        if re.search(r"(?<!未)(?<!不)(?<!没有)(?<!非)享受低保\s*或\s*特困", joined_history):
            if "低保对象" not in facts["identities"]:
                facts["identities"].append("低保对象")
            facts["household_dibao_absent"] = False
            for mem in facts["members"]:
                ev_str = " ".join(
                    str(v) for k, v in evidence.items() if k.startswith(f"member:{mem.get('role_name')}:")
                )
                if (
                    mem.get("receives_dibao") is None
                    and mem.get("person_name")
                    and re.search(rf"{re.escape(mem['person_name'])}[^\n]*?(?<!未)(?<!不)享受低保\s*或\s*特困", joined_history)
                ):
                    mem["receives_dibao"] = True
                    mem["receives_tek"] = False
            if any(m.get("receives_dibao") is True for m in facts["members"]) and not has_dibao_money:
                mo_list = facts.setdefault("member_only_identities", [])
                if "低保对象" not in mo_list:
                    mo_list.append("低保对象")

    has_explicit_dibao_ambiguity = bool(
        re.search(
            r"(?<!未享受)(?<!不享受)(?<!未纳入)(?<!没有)(?<!无)(?<!非)(?:低保\s*或\s*特困|特困\s*或\s*低保)|"
            r"(?:拟纳入|申请|拟申请|疑似|待认定).{0,6}低保",
            joined_history,
        )
    ) and "低保对象" not in facts["identities"]
    # 原文存在“低保或特困”“拟申请低保”等歧义时，不能反推为“整户未享受低保”
    if (
        "低保对象" not in facts["identities"]
        and facts.get("household_dibao_absent") is None
        and not has_explicit_dibao_ambiguity
        and (
            re.search(r"转移性收入\s*[：:]\s*总收入\s*0(?:\.0+)?\s*元|低保金\s*[：:]?\s*0(?:\.0+)?\s*元|(?:未|不|没有)(?:享受|纳入)低保|无低保|非低保", joined_history)
            or has_income_section
        )
        and not re.search(r"(?<!未)(?<!不)(?<!没有)(?<!非)享受低保|低保户|是低保对象|低保金\s*[：:]?\s*[1-9]", joined_history)
    ):
        facts["household_dibao_absent"] = True
    has_explicit_tek_ambiguity = bool(
        re.search(
            r"(?<!未享受)(?<!不享受)(?<!未纳入)(?<!没有)(?<!无)(?<!非)(?:低保\s*或\s*特困|特困\s*或\s*低保)|"
            r"(?:拟纳入|申请|拟申请|疑似|待认定).{0,6}特困",
            joined_history,
        )
    )
    if (
        "特困人员" not in facts["identities"]
        and facts.get("household_tek_absent") is None
        and not has_explicit_tek_ambiguity
        and (
            has_income_section
            or "非共同生活法定赡养义务人有赡养能力" in joined_history
            or re.search(r"(?:未|不|没有)(?:享受|纳入)特困|非特困|不是特困", joined_history)
        )
        and not re.search(r"(?<!未)(?<!不)(?<!没有)(?:享受|纳入)(?:特困|五保)|(?:特困(?:供养)?|五保)户|是特困人员|(?:特困(?:供养)?金|五保金)\s*[：:]?\s*[1-9]", joined_history)
    ):
        facts["household_tek_absent"] = True
    # 末段补充/纳入建议里若明确出现某具名成员“瘫痪在床/丧失劳动能力/脑出血住院”等最新近况，
    # 同步刷新该成员劳动能力与健康状态，防止旧档“弱劳动力”误触发开发式帮扶（守住规则 3 红线）。
    for mem in facts["members"]:
        pname = mem.get("person_name") or ""
        if not pname:
            continue
        for para in re.split(r"[\n。；;]+", joined_history):
            if pname not in para:
                continue
            if re.search(r"瘫痪|卧床|丧失劳动(?:能力)?", para) and not re.search(r"未瘫痪|非丧失", para):
                mem["labor_capacity"] = "丧失劳动力,无劳动力"
                HouseholdFactExtractor._finalize_member_employment_status(mem)
                if re.search(r"瘫痪|卧床|失能|不能自理", para):
                    mem.setdefault("special_tags", [])
                    if "失能/半失能" not in mem["special_tags"]:
                        mem["special_tags"].append("失能/半失能")
            if re.search(r"脑出血|脑梗|癌症|肿瘤|尿毒症|ICU|重症监护", para) and "患有大病" not in (mem.get("health_tags") or []):
                mem.setdefault("health_tags", []).append("患有大病")
                facts["has_medical_need"] = True
    fam_health = list(dict.fromkeys([
        *(facts.get("health_tags") or []),
        *(ht for m in facts["members"] for ht in (m.get("health_tags") or [])),
    ]))
    # 把成员级健康标签上卷为家庭级，供整户政策条件使用
    if fam_health:
        facts["health_tags"] = fam_health
    # 对不含“四、突出困难”栏目的标准档案（如“三、家庭收支 + 四、因灾损失”模板），
    # 若尚未显式写出致贫原因，基于已核实客观困难事实推导官方口径致贫原因，避免规则 1 覆盖检查漏判。
    if is_archive_doc and not facts.get("poverty_causes"):
        inferred_causes: list[str] = []
        if facts.get("has_medical_need") or any(
            t in ("患有大病", "患长期慢性病") for t in fam_health
        ):
            inferred_causes.append("因病")
        if "残疾人" in facts["identities"] or any("残疾" in t for t in fam_health):
            inferred_causes.append("因残")
        if facts.get("has_student") is True and re.search(r"学费|住宿费|教育.{0,8}[1-9]\d*", joined_history):
            inferred_causes.append("因学")
        if facts.get("has_housing_need") is True:
            inferred_causes.append("因安全住房")
        if facts.get("has_disaster_need") is True:
            inferred_causes.append("因自然灾害")
        if inferred_causes:
            facts["poverty_causes"] = normalize_poverty_cause_list(inferred_causes)
            evidence.setdefault("poverty_causes", "档案已确认患病/残疾/就学等客观困难事实")
    fam_stages = list(dict.fromkeys([
        *(facts.get("education_stages") or []),
        *(es for m in facts["members"] for es in (m.get("education_stages") or [])),
    ]))
    if fam_stages:
        facts["education_stages"] = fam_stages
    fam_stags = list(dict.fromkeys([
        *(facts.get("special_tags") or []),
        *(st for m in facts["members"] for st in (m.get("special_tags") or [])),
    ]))
    if fam_stags:
        facts["special_tags"] = fam_stags
    if any(
        re.search(r"(?:^|[（(])(?:之子|儿子|长子|次子|三子)(?:$|[）)])", str(m.get("role_name") or m.get("base_role") or ""))
        for m in facts["members"]
    ):
        facts["has_son"] = True
    if any(m.get("confirmed_out_of_province_work") is True for m in facts["members"]):
        facts["confirmed_out_of_province_work"] = True
    return facts, evidence, questions
