"""家庭事实规则抽取器：从自然语言档案与对话中解析属地、身份、健康、成员和帮扶需求等结构化事实。"""
import re
from typing import Any, Optional

from app.domain.matching.policy_conditions import extract_policy_member_facts
from app.domain.matching.policy_taxonomy import (
    extract_industry_crops,
    extract_member_special_tags,
    infer_member_education_stages,
)
from app.domain.matching.regions import extract_region, extract_town
from app.domain.survey.interpreter import SurveyInterpreter


CLAUSE_SPLIT = re.compile(r"[，,。；;！!\n]+")
NEGATED_OR_PLANNED = re.compile(r"不存在|没有|并非|不是|未曾|尚未|未|无|不需要|计划|打算|准备|能否|是否")
MEMBER_ROLE = re.compile(
    r"成员[0-9一二三四五六七八九十]+|之兄弟姐妹|兄弟姐妹|之外祖母|之外祖父|之外孙女|之外孙子|之外孙|之祖母|之祖父|之岳母|之岳父|之公公|之婆婆|之儿媳|之女婿|之孙女|之孙子|之孙|之父|之母|之子|之女|户主|本人|配偶|外祖父|外祖母|祖父|祖母|外公|外婆|岳父|岳母|公公|婆婆|父亲|母亲|爷爷|奶奶|丈夫|妻子|长子|次子|长女|次女|外孙女|外孙|孙子|孙女|儿媳|女婿|儿子|女儿|孩子|老人"
)
NAME_WITH_ROLE_PREFIX = re.compile(
    r"^\s*((?!某某)[\u4e00-\u9fa5]{2,4})\s*[,，]\s*(之兄弟姐妹|兄弟姐妹|之外祖母|之外祖父|之外孙女|之外孙子|之外孙|之祖母|之祖父|之岳母|之岳父|之公公|之婆婆|之儿媳|之女婿|之孙女|之孙子|之孙|之父|之母|之子|之女|户主|配偶|外祖父|外祖母|祖父|祖母|外公|外婆|岳父|岳母|公公|婆婆|父亲|母亲|爷爷|奶奶|丈夫|妻子|长子|次子|长女|次女|外孙女|外孙|孙子|孙女|儿媳|女婿|儿子|女儿|其他)\s*(?:[,，]|(?=\d+\s*岁))"
)
MEDICAL_FACT = re.compile(r"患(?:有)?(?:慢性肾衰竭|肾衰竭|尿毒症|癌症|大病(?!保险)|重病)|长期慢性病|慢性病|透析(?:治疗)?|瘫痪|患病|住院|确诊|诊断为")
SERIOUS_ILLNESS = re.compile(r"慢性肾衰竭|肾衰竭|尿毒症|癌症|大病(?!保险|报销|救助|政策|补贴)|重病|透析|瘫痪")
CHRONIC_ILLNESS = re.compile(r"长期慢性病|慢性病")
# 医疗支出类表述（仅限明确指向医疗/医药/就医/住院且金额大于 0 的支出）才属于“存在患病就医需求”的原文证据；
# 不得把泛称“刚性支出”（可能是教育学费、残疾人康复等）或“教育、医疗等刚性支出总金额”误判为医疗需求。
MEDICAL_EXPENSE_FACT = re.compile(
    r"医疗支出|医疗消费|医疗费用|医药费|看病支出|就医支出|住院费用|大病支出|自付医疗"
    r"|(?:医疗|医药|看病|就医|住院)[^，。；]{0,10}?(?:支出|消费|花费|费用|自付|开支)"
    r"|(?:医疗|医药|因病)\s*[：:]?\s*(?:[1-9]\d*(?:\.\d+)?|0\.\d*[1-9])\s*(?:万元|元)"
)
ENROLLED_STUDENT = re.compile(r"在读|在校就读|正在读|(?:读|上)(?:小学|初中|高中|大学|中职|高职|技师学院|技校|学前|幼儿园)|是(?:一名)?在校学生|就读公办学校|就读民办学校")
FACT_EXTRACTION_REVISION = 10


def stated(clause: str, pattern: re.Pattern) -> bool:
    """判断分句是否明确陈述了某事实：命中模式且不含否定、计划或咨询语气。"""
    return bool(pattern.search(clause) and not NEGATED_OR_PLANNED.search(clause))


def medical_expense_stated(clause: str) -> bool:
    """判断分句是否陈述了“带金额的医疗支出”。

    仅有“医疗费用报销比例/补助标准”等政策口径、或没有金额的表述不算医疗需求证据，
    避免把政策条文误当成农户已发生的医疗支出。
    """
    if not stated(clause, MEDICAL_EXPENSE_FACT):
        return False
    if re.search(r"如果|假如|假设|能不能|可不可以|符不符合", clause):
        # 假设/咨询语气描述的不是已发生的支出
        return False
    if not re.search(r"(?:[1-9]\d*(?:\.\d+)?|0\.\d*[1-9])\s*(?:万元|元)", clause):
        return False
    if re.search(r"教育[、,，和及与]?医疗等?刚性支出", clause) and not re.search(
        r"(?:医疗|医药|看病|就医|住院|因病)\s*[：:]?\s*(?:[1-9]\d*(?:\.\d+)?|0\.\d*[1-9])\s*(?:万元|元)",
        clause,
    ):
        return False
    if re.search(r"报销比例|补助标准|补助比例|封顶|限额|政策规定", clause) and not re.search(
        r"自付|个人负担|自己承担|个人承担", clause
    ):
        return False
    return True


class HouseholdFactExtractor:
    """提取家庭事实，按成员和会话隔离。"""

    @staticmethod
    def retrieval_text(text: str) -> str:
        """提取用于政策检索的正文：剥离问卷部分并过滤无信息量的模板句。"""
        archive_text, _ = SurveyInterpreter.split_archive_and_survey(text)
        # 有档案正文时优先使用档案部分，避免问卷题干干扰政策检索
        target = archive_text if archive_text else text
        fragments = re.split(r"[。；;！!\n]+", target)
        return "。".join(
            fragment.strip() for fragment in fragments
            if fragment.strip() and not re.search(
                r"不存在.{0,24}(?:学生|失学|辍学|饮水安全)|住房类型为|(?:工资性|生产经营性|转移性|财产性)收入[：:]",
                fragment,
            )
        )

    @classmethod
    def classify_intent_and_split(
        cls, text: str, has_existing_families: bool
    ) -> dict[str, Any]:
        """判断输入意图（多户/政策咨询/假设/补充更正/单户）并按户切分原文片段。"""
        clean = text.strip()

        # 1. 检查是否为多户文本
        multi_matches = list(
            re.finditer(
                r"(?:家庭\s*[一二三四五六七八九十1-9]|第\s*[一二三四五六七八九十1-9]\s*户|户\s*[一二三四五六七八九十1-9])\s*[：:、，,]?",
                clean,
            )
        )
        # 至少出现两个“家庭一/第二户”式标记才判定为多户，避免单个称谓误切分
        if len(multi_matches) >= 2:
            segments = []
            for i, m in enumerate(multi_matches):
                start = m.start()
                end = multi_matches[i + 1].start() if i + 1 < len(multi_matches) else len(clean)
                label = re.sub(r"[：:、，,\s]", "", m.group(0))
                segments.append(
                    {
                        "family_ref_id": f"F{i + 1:02d}",
                        "family_display_name": label,
                        "raw_segment": clean[start:end].strip(),
                        "span": [start, end],
                    }
                )
            return {"intent": "NEW_MULTI_FAMILY", "segments": segments}

        # 2. 检查是否为追问某项政策申请流程/详细说明
        if any(
            kw in clean
            for kw in ("怎么申请", "如何申请", "办理流程", "所需材料", "找哪个部门", "详细说明", "怎么领")
        ):
            return {"intent": "POLICY_DETAIL", "segments": []}

        # 3. 检查是否为假设情景问题
        if any(kw in clean for kw in ("假设", "如果", "假如", "要是没有")):
            target_ref = cls._detect_target_family_ref(clean)
            return {
                "intent": "HYPOTHETICAL",
                "target_family_ref_id": target_ref,
                "segments": [
                    {
                        "family_ref_id": target_ref or "F01",
                        "family_display_name": "假设情景分支",
                        "raw_segment": clean,
                    }
                ],
            }

        # 4. 检查是否为对已有家庭的补充/更正
        # 已有家庭时，短句通常是对当前家庭的补充说明，直接归为更新意图
        if has_existing_families and (
            any(
                kw in clean
                for kw in ("补充", "更正", "其实", "另外", "已经参保", "已参保", "刚查了", "第二户", "第一户", "家庭一", "家庭二", "这户", "他儿子", "老人")
            )
            or len(clean) <= 36
        ):
            target_ref = cls._detect_target_family_ref(clean)
            return {
                "intent": "UPDATE_FACTS",
                "target_family_ref_id": target_ref,
                "segments": [
                    {
                        "family_ref_id": target_ref or "F01",
                        "family_display_name": "当前家庭",
                        "raw_segment": clean,
                    }
                ],
            }

        return {
            "intent": "NEW_SINGLE_FAMILY",
            "segments": [
                {
                    "family_ref_id": "F01",
                    "family_display_name": "当前咨询家庭",
                    "raw_segment": clean,
                }
            ],
        }

    @classmethod
    def _detect_target_family_ref(cls, text: str) -> Optional[str]:
        """从“第二户/家庭三”等指代中解析目标家庭编号（F01 起），无法识别时返回 None。"""
        cn_map = dict(zip("一二三四五六七八九十", range(1, 11)))
        number = r"(\d+|[一二三四五六七八九十])"
        m = re.search(rf"(?:第\s*{number}\s*户|(?:家庭|户)\s*{number})", text)
        if m:
            label = m[1] or m[2]
            idx = cn_map[label] if label in cn_map else int(label)
            return f"F{idx:02d}"
        return None

    @classmethod
    def extract_facts_from_segment(
        cls,
        raw_text: str,
        base_facts: Optional[dict[str, Any]] = None,
        *,
        structured_surveys: Optional[list[Any]] = None,
        structured_resources: Optional[Any] = None,
    ) -> dict[str, Any]:
        """
        从单户自然语言描述中提取结构化临时事实（支持在 base_facts 基础上增量 Patch 更新）。
        同时支持剥离并解析农户发展意愿调研问卷（结构化或问答文本）。

        输入 raw_text 为单户原文，base_facts 为已有事实（为空则新建事实字典）；
        返回包含 members、identities、need_categories、summary_text 等键的事实字典。
        """
        # base_facts 存在时逐字段复制为新字典，避免原地修改上游快照
        facts: dict[str, Any] = (
            {
                "region": base_facts.get("region"),
                "town": base_facts.get("town"),
                "identities": list(base_facts.get("identities") or []),
                "poverty_causes": list(base_facts.get("poverty_causes") or []),
                "health_tags": list(base_facts.get("health_tags") or []),
                "labor_capacity": base_facts.get("labor_capacity"),
                "members": list(base_facts.get("members") or []),
                "pension_insurance_enrolled": base_facts.get("pension_insurance_enrolled"),
                "migrant_worker": base_facts.get("migrant_worker"),
                "confirmed_out_of_province_work": base_facts.get("confirmed_out_of_province_work"),
                "has_student": base_facts.get("has_student"),
                "has_medical_need": base_facts.get("has_medical_need", False),
                "has_housing_need": base_facts.get("has_housing_need", False),
                "has_industry_need": base_facts.get("has_industry_need", False),
                "special_tags": list(base_facts.get("special_tags") or []),
                "education_stages": list(base_facts.get("education_stages") or []),
                "industry_crops": list(base_facts.get("industry_crops") or []),
                "need_categories": list(base_facts.get("need_categories") or []),
                "raw_history": list(base_facts.get("raw_history") or []),
                "survey_history": list(base_facts.get("survey_history") or []),
                "survey_profile": base_facts.get("survey_profile"),
            }
            if base_facts
            else {
                "region": None,
                "town": None,
                "identities": [],
                "poverty_causes": [],
                "health_tags": [],
                "labor_capacity": None,
                "members": [],
                "pension_insurance_enrolled": None,
                "migrant_worker": None,
                "has_student": None,
                "has_medical_need": False,
                "has_housing_need": False,
                "has_industry_need": False,
                "special_tags": [],
                "education_stages": [],
                "industry_crops": [],
                "need_categories": [],
                "raw_history": [],
                "survey_history": [],
                "survey_profile": None,
            }
        )

        archive_text, survey_text = SurveyInterpreter.split_archive_and_survey(raw_text)
        # 若拆分后档案正文非空，仅将纯档案正文送入 raw_history，防止问卷题干干扰客观准入
        facts["raw_history"].append(archive_text if archive_text else raw_text)
        if survey_text:
            facts["survey_history"].append(survey_text)

        text_for_archive = archive_text if archive_text else raw_text
        region = extract_region(text_for_archive) or extract_region(raw_text)
        if region:
            facts["region"] = region
        town = extract_town(text_for_archive)
        if town:
            facts["town"] = town

        # 2. 识别帮扶身份认定 (支持否定/假设排除，如“不是低保”“假设没有特困”)
        id_patterns = [
            ("防止返贫", "监测对象(防止返贫致贫对象)"),
            ("监测户", "监测对象(防止返贫致贫对象)"),
            ("监测对象", "监测对象(防止返贫致贫对象)"),
            ("边缘易致贫", "监测对象(防止返贫致贫对象)"),
            ("突发严重困难", "监测对象(防止返贫致贫对象)"),
            ("脱贫户", "脱贫户/脱贫人口"),
            ("脱贫人口", "脱贫户/脱贫人口"),
            ("建档立卡", "脱贫户/脱贫人口"),
            ("低保", "低保对象"),
            ("特困", "特困人员"),
            ("五保", "特困人员"),
            ("孤儿", "孤儿/困境儿童"),
            ("事实无人抚养", "孤儿/困境儿童"),
            ("留守儿童", "孤儿/困境儿童"),
            ("残疾", "残疾人"),
            ("低收入", "农村低收入群体"),
        ]
        clauses = CLAUSE_SPLIT.split(text_for_archive)
        neg_id_prefix = r"(?:不是|并非|不属于|非|没有|未享受|不享受|未纳入|不纳入|已退出|取消|暂不纳入|无需纳入|不符合纳入|假设没有|假设不是)"
        for kw, label in id_patterns:
            neg_re = re.compile(rf"{neg_id_prefix}[^，。；]{{0,8}}{kw}")
            pos_clauses = [
                c for c in clauses
                if kw in c
                and not neg_re.search(c)
                and not (kw == "低保" and re.search(r"低保金\s*[：:]?\s*0(?:\.0+)?\s*元", c))
            ]
            if pos_clauses:
                if label not in facts["identities"]:
                    facts["identities"].append(label)
            elif neg_re.search(text_for_archive) and label in facts["identities"]:
                facts["identities"].remove(label)
        medical = any(stated(clause, MEDICAL_FACT) for clause in clauses)
        if not medical:
            # 无“患病/住院”类表述时，带金额的医疗支出（刚性支出中的医疗消费等）也算医疗需求
            medical = any(medical_expense_stated(clause) for clause in clauses)
        # 3. 区分已陈述的情况与栏目、否定描述和咨询关键词。
        if medical:
            if any(stated(clause, SERIOUS_ILLNESS) for clause in clauses) and "患有大病" not in facts["health_tags"]:
                facts["health_tags"].append("患有大病")
            if any(stated(clause, CHRONIC_ILLNESS) for clause in clauses) and "患长期慢性病" not in facts["health_tags"]:
                facts["health_tags"].append("患长期慢性病")
            facts["has_medical_need"] = True
            if "健康帮扶" not in facts["need_categories"]:
                facts["need_categories"].append("健康帮扶")

        if any(stated(clause, re.compile(r"有残疾|重度残疾|[一二三四1234]级.{0,4}残疾|持.{0,3}残疾证")) for clause in clauses):
            if "残疾" not in facts["health_tags"]:
                facts["health_tags"].append("残疾")
            if "综合保障" not in facts["need_categories"]:
                facts["need_categories"].append("综合保障")

        if any(stated(clause, ENROLLED_STUDENT) for clause in clauses):
            facts["has_student"] = True
            if "义务教育保障" not in facts["need_categories"]:
                facts["need_categories"].append("义务教育保障")
            if "其他教育帮扶" not in facts["need_categories"]:
                facts["need_categories"].append("其他教育帮扶")

        # 家庭级劳动能力由成员级聚合（见成员抽取之后），此处暂不基于整段文本判定，
        # 避免单个无劳动力成员污染整户（历史缺陷修复，见 Task 0.3）。

        # 4. 识别专项状态（养老参保、外出务工、住房、产业、金融）
        if re.search(r"(未参加|没有参加|没交)\s*(?:城乡)?居民(?:基本)?养老保险", text_for_archive):
            facts["pension_insurance_enrolled"] = False
        elif re.search(r"(?:参加了?|交了|已缴纳?)\s*(?:城乡)?居民(?:基本)?养老保险", text_for_archive):
            facts["pension_insurance_enrolled"] = True

        employment = any(
            re.search(r"想.{0,8}(?:务工|打工|就业)|找工作|就业帮扶|务工补贴|准备.{0,8}(?:务工|打工)|(?:正在|已在|目前在).{0,4}(?:务工|打工)", clause)
            for clause in clauses
        )
        if "省外" in text_for_archive:
            if re.search(r"(?:尚未|还没|没有|未曾).{0,8}省外(?:务工|打工|就业)", text_for_archive):
                facts["confirmed_out_of_province_work"] = False
            elif re.search(r"(?:已经在|正在|目前在|已在)省外(?:务工|打工|就业)", text_for_archive):
                facts["confirmed_out_of_province_work"] = True
        if employment and "就业帮扶" not in facts["need_categories"]:
            facts["need_categories"].append("就业帮扶")

        if (
            any(stated(clause, re.compile(r"危房|房屋漏雨|房屋开裂|住房安全.{0,4}(?:隐患|问题)|申请.{0,5}(?:修房|危房改造)")) for clause in clauses)
            or re.search(r"非安全住房|简易房|鉴定为[CDＣＤ]级危房", text_for_archive)
        ):
            facts["has_housing_need"] = True
            if "住房安全保障" not in facts["need_categories"]:
                facts["need_categories"].append("住房安全保障")

        if any(re.search(r"(?:种植|养殖).{0,16}(?:亩|头|只|补贴)|耕地(?:面积|规模)?.{0,8}(?:\d+(?:\.\d+)?\s*亩|较大)|(?:想|计划|准备).{0,6}(?:种植|养殖)|产业帮扶|产业补贴", clause)
               for clause in clauses if not re.search(r"不存在|没有|并非|不需要|未种植|未养殖", clause)):
            facts["has_industry_need"] = True
            if "产业帮扶" not in facts["need_categories"]:
                facts["need_categories"].append("产业帮扶")

        if any(w in text_for_archive for w in ("贷款", "借钱", "信贷", "贴息", "资金")):
            if "金融帮扶" not in facts["need_categories"]:
                facts["need_categories"].append("金融帮扶")

        if any(w in text_for_archive for w in ("老人", "岁", "养老", "低保", "特困", "残疾", "生活困难")):
            if "综合保障" not in facts["need_categories"]:
                facts["need_categories"].append("综合保障")

        # 5. 抽取具体家庭成员及其独立属性（避免不同成员条件混淆）
        extracted_members = cls._extract_members(text_for_archive)
        if extracted_members:
            # 合并或更新成员列表
            existing_by_role = {m["role_name"]: m for m in facts["members"]}
            for em in extracted_members:
                old = existing_by_role.get(em["role_name"])
                if old:
                    changes = {key: value for key, value in em.items()
                               if key not in ("member_ref_id", "health_tags", "special_tags", "education_stages") and value is not None}
                    existing_by_role[em["role_name"]] = {
                        **old, **changes,
                        "health_tags": list(dict.fromkeys([*(old.get("health_tags") or []), *em["health_tags"]])),
                        "special_tags": list(dict.fromkeys([*(old.get("special_tags") or []), *(em.get("special_tags") or [])])),
                        "education_stages": list(dict.fromkeys([*(old.get("education_stages") or []), *(em.get("education_stages") or [])])),
                    }
                else:
                    em["member_ref_id"] = f"P{len(existing_by_role) + 1:02d}"
                    existing_by_role[em["role_name"]] = em
            facts["members"] = list(existing_by_role.values())

        # 家庭级劳动能力按成员级聚合：取家庭中最强的劳动能力，避免单个无劳动力成员污染整户
        member_labors = [str(m.get("labor_capacity") or "") for m in facts.get("members") or []]
        if member_labors:
            if any(any(k in lab for k in ("普通劳动", "技能劳动")) for lab in member_labors):
                facts["labor_capacity"] = "普通劳动力"
            elif any(any(k in lab for k in ("弱劳动", "半劳动")) for lab in member_labors):
                facts["labor_capacity"] = "弱劳动力或半劳动力"
            else:
                facts["labor_capacity"] = "丧失劳动力,无劳动力"
        else:
            # 无成员信息时退回文本判断（保持原有兜底行为）
            if any(w in text_for_archive for w in ("丧失劳动", "无劳动", "无劳力", "重度残疾", "卧床", "不能干活")):
                facts["labor_capacity"] = "丧失劳动力,无劳动力"
            elif any(w in text_for_archive for w in ("弱劳动", "半劳动", "弱劳", "半劳", "体弱")):
                facts["labor_capacity"] = "弱劳动力或半劳动力"
            elif any(stated(clause, re.compile("有劳动能力|普通劳动力")) for clause in clauses):
                facts["labor_capacity"] = "普通劳动力"

        # 汇总家庭级特殊标签、学段与种养品种
        for st in extract_member_special_tags(text_for_archive, facts.get("health_tags")):
            if st not in facts["special_tags"]:
                facts["special_tags"].append(st)
        for m in facts["members"]:
            for st in m.get("special_tags") or []:
                if st not in facts["special_tags"]:
                    facts["special_tags"].append(st)
            for es in m.get("education_stages") or []:
                if es not in facts["education_stages"]:
                    facts["education_stages"].append(es)
        for crop in extract_industry_crops(conditions=text_for_archive):
            if crop not in facts["industry_crops"] and not re.search(rf"(?:未|没有|不).{{0,4}}{crop}", text_for_archive):
                facts["industry_crops"].append(crop)

        # 6. 解析并聚合农户发展意愿调研问卷（支持文本问卷与结构化问卷双通道）
        if facts["survey_history"] or structured_surveys or structured_resources:
            survey_profile = SurveyInterpreter.parse_and_analyze(
                survey_text="\n".join(facts["survey_history"]),
                structured_surveys=structured_surveys,
                structured_resources=structured_resources,
                household_members=facts["members"],
            )
            if survey_profile.get("has_survey"):
                facts["survey_profile"] = survey_profile
                directives = survey_profile["directives"]
                if directives.get("supplement_planting") or directives.get("supplement_breeding"):
                    if "产业帮扶" not in facts["need_categories"]:
                        facts["need_categories"].append("产业帮扶")
                if (
                    directives.get("supplement_skill")
                    or directives.get("prefer_entrepreneurship")
                    or directives.get("work_location_hints")
                ):
                    if "就业帮扶" not in facts["need_categories"]:
                        facts["need_categories"].append("就业帮扶")
                if directives.get("supplement_public_job"):
                    for cat_name in ("公益岗位帮扶", "就业帮扶"):
                        if cat_name not in facts["need_categories"]:
                            facts["need_categories"].append(cat_name)
                if directives.get("prefer_micro_loan"):
                    if "金融帮扶" not in facts["need_categories"]:
                        facts["need_categories"].append("金融帮扶")

        # 致贫原因统一从原文识别并归一（覆盖官方 10 项，含此前的漏抽项）
        # 注意："其他"只从「突出困难/致贫原因/主要风险/纳入原因」子句中抽取，避免被"其他转移性收入"等无关文本误命中
        from app.domain.matching.poverty_causes import POVERTY_CAUSES, normalize_poverty_cause_list

        _found_causes: list[str] = []
        _cause_clause_re = re.compile(
            r"(?:致贫原因|突出困难|主要风险|纳入原因)(?:为|是|[：:])?\s*([^，,。；;\n]+)"
        )
        _all_cause_literals = POVERTY_CAUSES + ("因缺劳力", "缺劳动力", "缺劳力", "因灾", "因产业项目失败")
        for _cm in _cause_clause_re.finditer(text_for_archive):
            _clause_body = _cm.group(1)
            for _lit in _all_cause_literals:
                if _lit in _clause_body:
                    _found_causes.append(_lit)
        # 其余 9 项具体致贫原因（不含"其他"）允许从全文显式出现中兜底补抽（排除“四、因灾损失：无”栏目头）
        _clean_cause_text = re.sub(r"[一二三四五六七八九十]+、因灾损失[：:]?\s*(?:\n\s*)?无[。.]?", "", text_for_archive)
        _specific_literals = tuple(c for c in _all_cause_literals if c != "其他")
        for _lit in _specific_literals:
            if _lit == "因灾" and not re.search(r"因灾(?!损失[：:]?\s*(?:\n\s*)?无)", _clean_cause_text):
                continue
            if _lit in _clean_cause_text:
                _found_causes.append(_lit)
        if _found_causes:
            facts["poverty_causes"] = normalize_poverty_cause_list(
                [*facts.get("poverty_causes", []), *_found_causes]
            )

        facts["summary_text"] = cls.format_facts_summary(facts)
        facts["extraction_revision"] = FACT_EXTRACTION_REVISION
        return facts

    @classmethod
    def _extract_members(cls, text: str) -> list[dict[str, Any]]:
        """按“姓名,称谓,年龄,属性”解析家庭成员列表，并把属性严格归属到对应成员。"""
        # 优先处理以 "姓名,称谓，XX岁..." 开头的多语句段落（避免逗号切分后把同一人的多段属性丢掉，或同名角色被覆盖）
        m_named = NAME_WITH_ROLE_PREFIX.match(text)
        if m_named and "\n" not in text.strip():
            person_name, raw_role = m_named.group(1), m_named.group(2)
            role_name = f"{person_name}（{raw_role}）"
            rest = text[m_named.end():]
            if re.search(r"(?:^|[，,。；;\s])(?:已)?死亡(?:[，,。；;\s]|$)", rest):
                # 已故人员不计入在册家庭成员，直接跳过
                return []
            mem: dict[str, Any] = {
                "role_name": role_name,
                "base_role": raw_role,
                "person_name": person_name,
                "health_tags": [],
                "employment_status": "UNKNOWN",
                "employment_stability": "UNKNOWN",
            }
            age_m = re.search(r"(\d{1,3})\s*岁", rest)
            if age_m and int(age_m.group(1)) <= 120:
                mem["age"] = int(age_m.group(1))
            mem.update(extract_policy_member_facts(text))
            for fragment in re.split(r"[，,。；;！!\n]+", rest):
                clause = (fragment or "").strip()
                if not clause:
                    continue
                cls._populate_member_from_clause(mem, clause)
            if mem.get("disability_level") in (1, 2) and "重度残疾" not in mem["health_tags"]:
                mem["health_tags"].append("重度残疾")
            if mem.get("disability_level") in (3, 4):
                mem["special_tags"] = [tag for tag in mem.get("special_tags", []) if tag != "重度残疾"]
            cls._finalize_member_student_status(mem)
            cls._finalize_member_employment_status(mem)
            if mem.get("is_student") is not False and mem.get("boarding") is None and mem.get("boarding_fee") == 0:
                mem["boarding"] = False
            return [mem]

        members: dict[str, dict[str, Any]] = {}
        current_member: Optional[dict[str, Any]] = None
        for fragment in re.split(r"([。；;！!\n])|[，,]", text):
            clause = (fragment or "").strip()
            if fragment == "\n":
                # 换行视为成员段落边界，防止上一段成员属性串到下一段
                current_member = None
            if not clause:
                continue
            if clause in "。；;！!" or re.match(r"^(?:\d+[.、]|[一二三四五六七八九十]+、|家庭成员中|全家|整户|其中)", clause):
                current_member = None
                continue
            role_matches = list(MEMBER_ROLE.finditer(clause))
            # 同句出现多个称谓或带否定/计划语气时，无法确定属性归属，放弃该分句
            if len(role_matches) > 1 or (role_matches and NEGATED_OR_PLANNED.search(clause)
                                        and role_matches[0].start() > 0):
                current_member = None
                continue
            matched_role = role_matches[0].group() if role_matches else None
            age_m = re.search(r"(\d{1,3})\s*岁", clause)
            if matched_role or (age_m and not current_member and re.match(r"^\d+\s*岁", clause)):
                role_name = matched_role or f"成员{len(members) + 1}"
                current_member = members.setdefault(
                    role_name,
                    {
                        "role_name": role_name,
                        "health_tags": [],
                        "employment_status": "UNKNOWN",
                        "employment_stability": "UNKNOWN",
                    },
                )
            mem = current_member
            if mem is not None and age_m and (matched_role or re.fullmatch(r"\d+\s*岁", clause)):
                age = int(age_m.group(1))
                if age <= 120:
                    mem["age"] = age

            if mem is not None:
                cls._populate_member_from_clause(mem, clause)

        for member in members.values():
            if member.get("disability_level") in (1, 2) and "重度残疾" not in member["health_tags"]:
                member["health_tags"].append("重度残疾")
            if member.get("disability_level") in (3, 4):
                member["special_tags"] = [tag for tag in member.get("special_tags", []) if tag != "重度残疾"]
            cls._finalize_member_student_status(member)
            cls._finalize_member_employment_status(member)
            if member.get("is_student") is not False and member.get("boarding") is None and member.get("boarding_fee") == 0:
                member["boarding"] = False
        return list(members.values())

    @classmethod
    def _finalize_member_employment_status(cls, mem: dict[str, Any]) -> None:
        """结合劳动能力收口成员就业状态：无/丧失劳动力统一标为 NO_LABOR。"""
        labor_txt = str(mem.get("labor_capacity") or "")
        if "无劳动" in labor_txt or "丧失劳动" in labor_txt:
            mem["employment_status"] = "NO_LABOR"

    @classmethod
    def _finalize_member_student_status(cls, mem: dict[str, Any]) -> None:
        """在无明确在校/毕业表述时，依据年龄、角色和务工状态推断成员是否为学生。"""
        if mem.get("is_student") is not None:
            return
        if mem.get("education_stages"):
            mem["is_student"] = True
            return
        age = mem.get("age")
        role = mem.get("base_role") or mem.get("role_name") or ""
        if (
            mem.get("currently_unemployed") is not None
            or mem.get("confirmed_out_of_province_work") is True
            or mem.get("long_term_migrant_work") is True
            or mem.get("home_activity") is True
            or bool(mem.get("work_location"))
            or bool(mem.get("work_channel"))
            or bool(mem.get("labor_capacity"))
            or bool(mem.get("person_name"))
            or (age is not None and (age >= 24 or age < 3))
            or role in {
                "配偶", "丈夫", "妻子", "父亲", "母亲", "之父", "之母",
                "爷爷", "奶奶", "外公", "外婆", "岳父", "岳母", "公公", "婆婆",
                "之儿媳", "儿媳", "之女婿", "女婿", "老人",
            }
            or (role == "户主" and age is not None and age >= 22)
        ):
            mem["is_student"] = False

    @classmethod
    def _populate_member_from_clause(cls, mem: dict[str, Any], clause: str) -> None:
        """把单个分句中的年龄、健康、劳动能力、学段、参保等信息合并进成员字典。"""
        # 含计划/假设语气的分句不作为已确认事实，避免把意愿写成现状
        if not re.search(r"计划|打算|准备|能否|是否|可能|如果|假设", clause):
            mem.update(extract_policy_member_facts(clause))
        if re.search(r"(?:^|[，,；;\s])健康(?:$|[，,；;\s])", clause) and not re.search(r"不健康|非健康", clause):
            mem["explicit_healthy"] = True
        if stated(clause, re.compile("残疾")) and "残疾" not in mem["health_tags"]:
            mem["health_tags"].append("残疾")
        if stated(clause, SERIOUS_ILLNESS) and "患有大病" not in mem["health_tags"]:
            mem["health_tags"].append("患有大病")
        if stated(clause, CHRONIC_ILLNESS) and "患长期慢性病" not in mem["health_tags"]:
            mem["health_tags"].append("患长期慢性病")
        if any(w in clause for w in ("丧失劳动", "无劳动", "无劳力", "重度残疾", "瘫痪", "卧床")):
            mem["labor_capacity"] = "丧失劳动力,无劳动力"
        elif any(w in clause for w in ("弱劳动", "半劳动", "弱劳", "半劳")):
            mem["labor_capacity"] = "弱劳动力或半劳动力"
        elif stated(clause, re.compile(r"技能劳动力")):
            mem["labor_capacity"] = "技能劳动力"
        elif stated(clause, re.compile(r"普通劳动力|有劳动能力")):
            mem["labor_capacity"] = "普通劳动力"
        if re.search(r"不是在校学生|非在校学生|不是在校生|非在校生|不是学生|未在校|已毕业|现在没上学|已不在校", clause):
            mem["is_student"] = False
        elif stated(clause, ENROLLED_STUDENT):
            mem["is_student"] = True
        stages = infer_member_education_stages(clause)
        if stages and mem.get("is_student") is not False and not NEGATED_OR_PLANNED.search(clause):
            mem.setdefault("education_stages", [])
            for st in stages:
                if st not in mem["education_stages"]:
                    mem["education_stages"].append(st)
            if set(mem["education_stages"]) & {"高中", "中职", "高职", "本专科", "研究生", "学前"} and not re.search(r"小学|初中|[七八九]年级", clause):
                # 已出现更高学段时剔除低学段，避免同一成员被同时标成小学与高中
                mem["education_stages"] = [s for s in mem["education_stages"] if s not in ("小学", "初中")]
            if set(mem["education_stages"]) <= {"小学", "学前"} and mem.get("boarding") is None:
                mem["boarding"] = False
        stags = extract_member_special_tags(clause, mem.get("health_tags"))
        if stags:
            mem.setdefault("special_tags", [])
            for st in stags:
                if st not in mem["special_tags"]:
                    mem["special_tags"].append(st)
        if re.search(r"(?:没有参加|未参加|没参加|没交)\s*(?:城乡)?居民(?:基本)?养老保险|(?:未参加|未参)城乡居保", clause):
            mem["pension_insurance_enrolled"] = False
        elif not re.search(r"未|没|不|曾|以前|计划|准备|如果|可能", clause) and re.search(
            r"(?:参加了?|已缴纳?|交了)\s*(?:城乡)?居民(?:基本)?养老保险|已参加城乡居保", clause
        ):
            mem["pension_insurance_enrolled"] = True
        if re.search(r"(?:已经在|正在|目前在|已在)省外(?:务工|打工|就业)|务工就业地点为省外|务工地点[：:]\s*省外", clause) and not NEGATED_OR_PLANNED.search(clause):
            mem["confirmed_out_of_province_work"] = True
        # 就业状态与稳定性：供规则 2「有劳动力未务工/就业不稳」使用
        if re.search(r"未就业|未务工|无业|待业", clause):
            mem["employment_status"] = "UNEMPLOYED"
        elif re.search(r"已就业|务工|打工|在职", clause) and not NEGATED_OR_PLANNED.search(clause):
            if mem.get("employment_status") != "UNEMPLOYED":
                mem["employment_status"] = "EMPLOYED"
        if re.search(r"工作不稳定|打零工|灵活就业|自由择业|临时工", clause):
            mem["employment_stability"] = "UNSTABLE"
        elif re.search(r"连续务工\s*\d+\s*个月|连续务工3个月以上|正式员工|单位就业", clause):
            mem["employment_stability"] = "STABLE"

    @classmethod
    def format_facts_summary(cls, facts: dict[str, Any]) -> str:
        """把事实字典拼装成供提示词与界面展示的单行中文摘要。"""
        parts = []
        reg_disp = facts.get("region") or "未明确县区"
        if facts.get("town") and facts["town"] not in reg_disp:
            reg_disp = f"{reg_disp}{facts['town']}"
        parts.append(f"属地：{reg_disp}")
        if facts.get("household_size"):
            parts.append(f"家庭人数：{facts['household_size']}人")
        coverage = facts.get("medicare_count")
        if coverage:
            total = f"/{coverage['total']}" if coverage.get("total") else ""
            kind = "基本医保（含职工）" if coverage["scope"] == "basic" else "居民医保"
            parts.append(f"{kind}统计：{coverage['enrolled']}{total}人")
        for field, label in (("annual_household_income", "家庭年收入"),
                             ("annual_per_capita_income", "家庭人均收入"),
                             ("rigid_expenses", "刚性支出")):
            if field in facts:
                parts.append(f"{label}：{facts[field]}元")
        if facts.get("identities"):
            parts.append(f"身份：{'/'.join(facts['identities'])}")
        if facts.get("poverty_causes"):
            parts.append(f"致困原因：{'/'.join(facts['poverty_causes'])}")
        if facts.get("has_housing_need") is True:
            parts.append("住房：存在安全隐患")
        if facts.get("has_water_need") is True:
            parts.append("饮水：存在饮水问题")
        if facts.get("members"):
            m_strs = []
            for m in facts["members"]:
                s = m["role_name"]
                detail_bits = []
                if m.get("age") is not None:
                    detail_bits.append(f"{m['age']}岁")
                h_bits = list(m.get("health_tags") or [])
                if m.get("diagnosis") and m["diagnosis"] not in h_bits:
                    h_bits.append(str(m["diagnosis"]))
                if h_bits:
                    detail_bits.append("/".join(h_bits))
                if m.get("disability_level"):
                    detail_bits.append(f"{m['disability_level']}级残疾")
                if m.get("is_student") is True:
                    st_txt = "/".join(m.get("education_stages") or [])
                    detail_bits.append(f"在读{st_txt}" if st_txt else "在校生")
                if detail_bits:
                    s += f"({','.join(detail_bits)})"
                if m.get("labor_capacity") == "丧失劳动力,无劳动力":
                    s += "（无劳动力）"
                elif m.get("labor_capacity") and not m.get("is_student"):
                    s += f"（{m['labor_capacity']}）"
                if m.get("work_location"):
                    s += f"（{m['work_location']}务工）"
                elif m.get("employment_status") == "UNEMPLOYED":
                    s += "（未就业）"
                if m.get("employee_medicare") is True:
                    s += "（职工医保）"
                elif m.get("resident_medicare") is True:
                    s += "（居民医保）"
                elif m.get("medicare_enrolled") is False:
                    s += "（未参加基本医保）"
                elif m.get("medicare_enrolled") is True:
                    hint = m.get("medicare_scheme_hint")
                    s += f"（已参保，险种待核{'；' + hint if hint else ''}）"
                m_strs.append(s)
            parts.append(f"成员：{'、'.join(m_strs)}")
        if facts.get("household_portrait"):
            parts.append(f"画像：{facts['household_portrait']}")
        if facts.get("labor_capacity") == "丧失劳动力,无劳动力":
            parts.append("劳动能力：无劳动力")
        if facts.get("need_categories"):
            parts.append(f"识别诉求：{'/'.join(facts['need_categories'])}")
        survey_prof = facts.get("survey_profile")
        if isinstance(survey_prof, dict) and survey_prof.get("has_survey") and survey_prof.get("summary_label"):
            parts.append(survey_prof["summary_label"])
        return " ｜ ".join(parts)

