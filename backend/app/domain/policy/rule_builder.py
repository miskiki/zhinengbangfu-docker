"""把政策业务字段编译为待校核规则 DSL。

中文说明：只做“结构化翻译”，不替人工下结论——产出的规则默认待校核，
由校核队列审批通过后才参与匹配；金额、学段、特殊受众等判定口径在此统一收口。
"""

import re

from app.domain.policy.qualification_rules import apply_member_requirements, compile_specific_requirements
from app.domain.policy.amounts import format_policy_amount
import uuid
from typing import Any, Optional

from app.domain.matching.policy_taxonomy import (
    classify_policy_role,
    extract_industry_crops,
    extract_policy_education_stages,
    extract_policy_special_tags,
    is_non_crop_industry_placeholder,
)


_NEGATED_STUDENT_RE = re.compile(
    r"(?:不含|不包括|除去?)\s*(?:全日制)?(?:在校|在读)?学生|非在校(?:学生)?|非在读学生"
)


class AutoRuleBuilder:
    """将识别出的政策业务字段转换为待校核的资格规则 DSL。"""

    ALL_LABOR_TYPES = {"普通劳动力", "技能劳动力", "弱劳动力或半劳动力", "丧失劳动力", "无劳动力"}

    @staticmethod
    def version_business_data(measure, version):
        """把政策版本业务字段整理为规则构建所需的统一数据结构（维度标签、金额规格、来源文本等）。"""
        dimensions = version.dimension_tags or {}
        amount = version.amount_spec or {}
        return {
            "policy_name": measure.canonical_name,
            "policy_attribute": measure.policy_attribute,
            "category_1": measure.category_1,
            "category_2": measure.category_2,
            "category_3": measure.category_3,
            "applicable_region": version.region_text,
            "target_group": version.target_groups_text,
            "eligibility_condition": version.conditions_text,
            "policy_content": version.content_text,
            **{key: dimensions.get(key) for key in (
                "labor_capacity_type", "health_status", "labor_age_range", "poverty_cause_type",
            )},
            "subsidy_standard": amount.get("standard_value"),
            "subsidy_unit": amount.get("unit"),
            "subsidy_cycle": amount.get("cycle"),
            "max_limit": amount.get("max_limit"),
        }

    @classmethod
    def build_rule_dsl(
        cls,
        *,
        business_data: dict[str, Any],
        source_ref_id: str,
    ) -> dict[str, Any]:
        """根据政策标题、适用对象、资格条件与正文生成规则 DSL，供确定性规则引擎执行。"""
        rule_version_id = f"RULE_{uuid.uuid4().hex[:10].upper()}"
        all_conditions: list[dict[str, Any]] = []

        policy_name = str(business_data.get("policy_name") or "").strip()
        policy_attr = str(business_data.get("policy_attribute") or "").strip()
        cat_1 = str(business_data.get("category_1") or "").strip()
        cat_3 = str(business_data.get("category_3") or "").strip()

        # 1. 属地适用条件 (REGION_APPLIES)
        app_region = str(
            business_data.get("applicable_region")
            or business_data.get("issue_region")
            or "江西省全省"
        ).strip()
        regions = [
            r.strip()
            for r in re.split(r"[,，、;；\s]+", app_region)
            if r.strip()
        ]
        all_conditions.append(
            {
                "op": "REGION_APPLIES",
                "field": "family.region",
                "label": f"属地范围：{app_region}",
                "value": regions if regions else ["江西省全省"],
                "issue_region": str(business_data.get("issue_region") or ""),
                "required_level": "HARD",
            }
        )

        # 2. 政策适用对象 (target_group)
        target_raw = str(business_data.get("target_group") or "").strip()
        cond_raw = str(business_data.get("eligibility_condition") or "").strip()
        content_raw = str(business_data.get("policy_content") or "").strip()

        identities = cls._extract_identities(
            target_raw, cond_raw, title=policy_name, policy_attribute=policy_attr
        )
        # A generic graduate tag must not override the alternative audiences in创业补贴.
        entrepreneurship = "创业补贴" in policy_name and bool(re.search(r"返乡(?:入乡)?农民工", f"{target_raw} {cond_raw}"))
        if identities and "ALL_HOUSEHOLDS" not in identities and not entrepreneurship:
            all_conditions.append(
                {
                    "op": "IN",
                    "field": "family.identities",
                    "label": f"适用对象身份：{target_raw or policy_name or '特定帮扶对象'}",
                    "value": identities,
                    "required_level": "HARD",
                }
            )

        # 2b. 强专属窄受众守卫（新生儿、孕产妇、孤儿、艾滋病儿童、水库移民、计生特殊、高校毕业生、重度残疾等）
        special_tags = extract_policy_special_tags(
            policy_name, target_raw, cond_raw, content_text=content_raw
        )
        if special_tags and not entrepreneurship:
            all_conditions.append(
                {
                    "op": "IN",
                    "field": "person.special_tags",
                    "label": f"特定受众资格：{'/'.join(special_tags)}",
                    "value": special_tags,
                    "required_level": "HARD",
                }
            )

        # 3. 适用劳动能力类型 (labor_capacity_type)
        labor_raw = str(business_data.get("labor_capacity_type") or "").strip()
        if labor_raw and labor_raw not in ("无限制", "不限", "全部"):
            labor_items = {
                x.strip() for x in re.split(r"[,，、/]+", labor_raw) if x.strip()
            }
            # 若没有覆盖全部5类劳动力，则生成条件约束
            if labor_items and not cls.ALL_LABOR_TYPES.issubset(labor_items):
                all_conditions.append(
                    {
                        "op": "IN",
                        "field": "person.labor_capacity",
                        "label": f"劳动能力要求：{labor_raw}",
                        "value": sorted(labor_items),
                        "required_level": "SOFT_VERIFY",
                    }
                )

        # 4. 适用健康状况 (health_status)
        health_raw = str(business_data.get("health_status") or "").strip()
        if health_raw and health_raw not in ("无限制", "不限", "全部", "健康"):
            health_items = [
                x.strip() for x in re.split(r"[,，、/]+", health_raw) if x.strip()
            ]
            if health_items:
                all_conditions.append(
                    {
                        "op": "IN",
                        "field": "person.health_status",
                        "label": f"健康状况要求：{health_raw}",
                        "value": health_items,
                        "required_level": "HARD",
                    }
                )

        # 5. 适用劳动力年龄 (labor_age_range，含异常区间消毒与高龄文本补充)
        age_raw = str(business_data.get("labor_age_range") or "").strip()
        age_cond = cls._parse_age_condition(age_raw, title=policy_name, cond_raw=cond_raw)
        precise_requirements, replaces_generic_health = compile_specific_requirements(
            policy_name, target_raw, cond_raw, content_raw,
        )
        if age_cond and not replaces_generic_health:
            all_conditions.append(age_cond)

        # 6. 适用致贫返贫类型 (poverty_cause_type)
        cause_raw = str(business_data.get("poverty_cause_type") or "").strip()
        if cause_raw and cause_raw not in ("无限制", "不限", "全部"):
            causes = [
                x.strip() for x in re.split(r"[,，、/]+", cause_raw) if x.strip()
            ]
            if causes:
                all_conditions.append(
                    {
                        "op": "IN",
                        "field": "family.poverty_causes",
                        "label": f"致贫/返贫风险类型：{cause_raw}",
                        "value": causes,
                        "required_level": "SOFT_VERIFY",
                    }
                )

        # 7. 适用条件中的专项事实核验提取（含否定语境防护、教育学段、种养品种）
        specific_conds = cls._extract_specific_clause_conditions(
            cond_raw,
            content_raw,
            cat_1,
            title=policy_name,
            target_raw=target_raw,
            category_3=cat_3,
        )
        if replaces_generic_health:
            specific_conds = [c for c in specific_conds if c["field"] != "family.has_medical_need"]
        if any("唯一住房" in condition.get("label", "") for condition in precise_requirements):
            specific_conds = [c for c in specific_conds if c["field"] != "family.has_housing_need"]
        all_conditions.extend(specific_conds)
        all_conditions.extend(precise_requirements)

        # 判断作用域：涉及个人年龄、残疾、参保、就学、务工、特定个人标签的为PERSON级，否则FAMILY级
        scope = "FAMILY"
        if any(cls._has_person_condition(condition) for condition in all_conditions):
            scope = "PERSON"

        # 金额规格解析
        amount_spec = cls._build_amount_spec(business_data)
        policy_role = classify_policy_role(policy_name, target_raw, content_raw)

        rule = apply_member_requirements({
            "schema_version": "1.2",
            "rule_version_id": rule_version_id,
            "scope": scope,
            "policy_role": policy_role,
            "screening_measure": replaces_generic_health,
            "eligibility": {
                "all": all_conditions,
            },
            "exclusions": {"all": []},
            "combination": {
                "mutex_measure_ids": [],
                "allow_stacking": True,
                "note": "同类别互斥或重复享受以当地主管部门核定为准",
            },
            "amount": amount_spec,
            "source_ref_ids": [source_ref_id],
            "approval_state": "PENDING_REVIEW",
        }, policy_name, target_raw, cond_raw, content_raw)
        rule["human_readable_summary"] = cls._format_human_summary(rule["eligibility"]["all"], amount_spec)
        return rule

    @classmethod
    def _has_person_condition(cls, condition):
        """判断条件树中是否出现 person. 前缀的个人级字段。"""
        return str(condition.get("field", "")).startswith("person.") or any(
            cls._has_person_condition(child)
            for group in ("all", "any")
            for child in condition.get(group, [])
        )

    @classmethod
    def _extract_identities(
        cls,
        target_raw: str,
        cond_raw: str,
        *,
        title: str = "",
        policy_attribute: str = "",
    ) -> list[str]:
        """从适用对象文本中抽取帮扶身份标签，供身份条件节点使用。"""
        combined = f"{title} {target_raw} {cond_raw}"
        has_general = any(
            w in target_raw for w in ("所有农户", "一般农户", "全体居民", "城乡居民")
        ) and not any(w in target_raw for w in ("仅限", "只限"))
        has_vulnerable_in_target = any(
            w in target_raw
            for w in ("防止返贫", "监测对象", "监测户", "脱贫", "低保", "特困", "五保", "孤儿", "事实无人抚养")
        )

        # 仅当目标对象确为一般/全体居民且非“倾斜”帮扶政策时，才标为 ALL_HOUSEHOLDS
        if has_general and not has_vulnerable_in_target and "倾斜" not in policy_attribute:
            if not any(w in title for w in ("低保", "特困", "脱贫", "防止返贫", "监测", "防贫", "小额信贷", "雨露计划", "孤儿", "事实无人抚养")):
                return ["ALL_HOUSEHOLDS"]

        identities: list[str] = []
        mapping = [
            ("防止返贫", "监测对象(防止返贫致贫对象)"),
            ("监测对象", "监测对象(防止返贫致贫对象)"),
            ("监测户", "监测对象(防止返贫致贫对象)"),
            ("脱贫", "脱贫户/脱贫人口"),
            ("建档立卡", "脱贫户/脱贫人口"),
            ("低保", "低保对象"),
            ("最低生活保障", "低保对象"),
            ("特困", "特困人员"),
            ("五保", "特困人员"),
            ("孤儿", "孤儿/困境儿童"),
            ("事实无人抚养", "孤儿/困境儿童"),
            ("留守儿童", "孤儿/困境儿童"),
            ("残疾", "残疾人"),
            ("低收入", "农村低收入群体"),
            ("毕业生", "高校毕业生"),
        ]
        for kw, canonical in mapping:
            if kw in combined and canonical not in identities:
                identities.append(canonical)
        # 帮扶小额信贷类政策即使原表未写明对象，默认面向脱贫户与监测对象
        if not identities and "小额信贷" in title:
            identities = ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]
        return identities

    @classmethod
    def _parse_age_condition(
        cls,
        age_raw: str,
        *,
        title: str = "",
        cond_raw: str = "",
    ) -> Optional[dict[str, Any]]:
        """解析年龄区间表述（如“年满16周岁”“60周岁以上”），转换为年龄上下界。"""
        is_elderly_policy = any(w in title for w in ("老年", "高龄", "失能护理"))
        is_stage_edu_policy = any(
            w in f"{title} {cond_raw}"
            for w in ("学前", "小学", "初中", "义务教育", "高中", "中职", "高职", "本专科", "本科", "大专", "高校", "高考", "助学金", "免学杂费", "免学费", "雨露计划")
        )
        has_explicit_text_age = bool(
            re.search(r"\d+\s*[-~至到—]\s*\d+\s*周?岁|年满\s*\d+\s*周?岁|\d+\s*周?岁(?:以上|以下)", f"{title} {cond_raw}")
        )
        if is_stage_edu_policy and not has_explicit_text_age:
            return None
        if age_raw and age_raw not in ("无限制", "不限", "全部"):
            m_range = re.match(r"^(\d{1,3})\s*[-~至到]\s*(\d{1,3})$", age_raw)
            if m_range:
                low, high = int(m_range.group(1)), int(m_range.group(2))
                # 消毒脏区间：如 1-111、0-100、16-100、16-120、18-120 等实质为“不限”的占位区间
                if low <= 18 and high >= 100 and not is_elderly_policy:
                    return None
                # 消毒老年人补贴误录区间（如 6-120 -> 60-120）
                if is_elderly_policy and low < 55:
                    low = 80 if ("高龄" in title or "80" in title) else 60
                return {
                    "op": "BETWEEN",
                    "field": "person.age",
                    "label": f"年龄范围：{low}至{high}周岁",
                    "min": low,
                    "max": high,
                    "unit": "周岁",
                    "required_level": "HARD",
                }
            m_gte = re.match(r"^(\d{1,3})\s*[-~以上岁+]+$", age_raw)
            if m_gte:
                low = int(m_gte.group(1))
                if is_elderly_policy and low < 55:
                    low = 80 if ("高龄" in title or "80" in title) else 60
                return {
                    "op": "GTE",
                    "field": "person.age",
                    "label": f"年龄要求：年满{low}周岁及以上",
                    "min": low,
                    "unit": "周岁",
                    "required_level": "HARD",
                }

        # 补充：若原表未填 age_raw，但标题/条件明确限定高龄/老年人或筛查/儿童年龄区间（如 结直肠癌筛查（40-65岁）、0-14周岁先心病）
        if is_elderly_policy:
            m_txt = re.search(r"(\d{2})\s*(?:周)?岁以上|年满\s*(\d{2})\s*(?:周)?岁", f"{title} {cond_raw}")
            low = int(m_txt.group(1) or m_txt.group(2)) if m_txt else (80 if "高龄" in title else 60)
            if low >= 55:
                return {
                    "op": "GTE",
                    "field": "person.age",
                    "label": f"年龄要求：年满{low}周岁及以上",
                    "min": low,
                    "unit": "周岁",
                    "required_level": "HARD",
                }
        m_title_range = re.search(r"(\d{1,2})\s*[-~至到—]+\s*(\d{1,2})\s*(?:周)?岁", f"{title} {cond_raw}")
        if m_title_range:
            low, high = int(m_title_range.group(1)), int(m_title_range.group(2))
            if 0 <= low < high <= 100:
                return {
                    "op": "BETWEEN",
                    "field": "person.age",
                    "label": f"年龄范围：{low}至{high}周岁",
                    "min": low,
                    "max": high,
                    "unit": "周岁",
                    "required_level": "HARD",
                }
        return None

    @classmethod
    def _extract_specific_clause_conditions(
        cls,
        cond_raw: str,
        content_raw: str,
        category_1: Optional[str],
        *,
        title: str = "",
        target_raw: str = "",
        category_3: str = "",
    ) -> list[dict[str, Any]]:
        """从政策条款中抽取可硬校验的具体要求（年龄、学籍、参保等）并转为条件分支。"""
        conds: list[dict[str, Any]] = []
        text = f"{cond_raw} {content_raw}"
        cat = str(category_1 or "")

        if "省外务工" in text or "外出务工" in text:
            conds.append(
                {
                    "op": "EQ",
                    "field": "person.migrant_worker",
                    "label": "务工情况：须有外出/省外务工就业事实",
                    "value": True,
                    "required_level": "SOFT_VERIFY",
                }
            )
        if "参加城乡居民基本养老保险" in text or "养老保险代缴" in f"{title} {text}":
            conds.append(
                {
                    "op": "EQ",
                    "field": "person.pension_insurance_enrolled",
                    "label": "参保情况：参加城乡居民基本养老保险",
                    "value": True,
                    "required_level": "SOFT_VERIFY",
                }
            )

        # 就学条件：严格区分“不含在校学生”（如养老保险代缴）与真实教育政策
        is_negated_student = bool(_NEGATED_STUDENT_RE.search(text))
        is_pension_policy = "养老保险" in title or "养老保险代缴" in text
        if is_negated_student and ("教育" not in cat):
            conds.append(
                {
                    "op": "NOT_EQ",
                    "field": "person.is_student",
                    "label": "排除条件：不含在校学生",
                    "value": True,
                    "required_level": "HARD",
                }
            )
        elif not is_pension_policy and (
            "教育" in cat
            or any(
                w in f"{title} {cond_raw}"
                for w in (
                    "学籍", "在校", "就读", "义务教育", "高中", "中职", "高职",
                    "本科", "专科", "雨露计划", "助学金", "助学贷款",
                    "高校新生", "考取全日制", "残疾学生", "助学补助",
                )
            )
        ):
            # 再次确认不是单句否定导致的误触发
            if not is_negated_student:
                conds.append(
                    {
                        "op": "EQ",
                        "field": "person.is_student",
                        "label": "就学情况：家庭中有正式学籍在校就读学生",
                        "value": True,
                        "required_level": "HARD",
                    }
                )
                stages = extract_policy_education_stages(
                    title, target_raw, cond_raw, cat, content_text=content_raw
                )
                if stages:
                    conds.append(
                        {
                            "op": "IN",
                            "field": "person.education_stage",
                            "label": f"就读学段要求：{'/'.join(stages)}",
                            "value": stages,
                            "required_level": "HARD",
                        }
                    )

        if any(w in text for w in ("住院", "门诊", "医疗费", "大病", "慢病", "诊疗")) or "健康" in cat:
            conds.append(
                {
                    "op": "EQ",
                    "field": "family.has_medical_need",
                    "label": "医疗与健康：存在患病就医、住院或医疗参保救助需求",
                    "value": True,
                    "required_level": "SOFT_VERIFY",
                }
            )
        if any(w in text for w in ("危房", "住房安全", "修缮", "改造")) or "住房" in cat:
            conds.append(
                {
                    "op": "EQ",
                    "field": "family.has_housing_need",
                    "label": "住房情况：存在农村危房改造或住房安全保障需求",
                    "value": True,
                    "required_level": "SOFT_VERIFY",
                }
            )
        if any(w in text for w in ("种植", "养殖", "稻谷", "油茶", "蜜柚", "牛", "羊", "产业")) or "产业" in cat:
            conds.append(
                {
                    "op": "EQ",
                    "field": "family.has_industry_need",
                    "label": "产业发展：具备种植、养殖或特色农业产业发展条件/意愿",
                    "value": True,
                    "required_level": "SOFT_VERIFY",
                }
            )
            crops = extract_industry_crops(title, category_3, cond_raw)
            _GENERIC_CAT3 = {
                "", "其他", "综合", "通用", "一般", "其他种植", "其他养殖",
                "产业奖补", "到户产业奖补", "经营主体奖补", "联农带农", "产业帮扶",
            }
            if (
                not crops
                and "产业" in cat
                and category_3
                and category_3.strip() not in _GENERIC_CAT3
                and not is_non_crop_industry_placeholder(category_3.strip())
            ):
                crops = [category_3.strip()]
            if crops and "产业" in cat:
                conds.append(
                    {
                        "op": "IN",
                        "field": "family.industry_crops",
                        "label": f"适用种养品种：{'/'.join(crops)}",
                        "value": crops,
                        "required_level": "SOFT_VERIFY",
                    }
                )
        if "饮水" in cat or "农村饮水" in title:
            conds.append(
                {
                    "op": "EQ",
                    "field": "family.has_water_need",
                    "label": "饮水安全：存在农村饮水安全保障需求",
                    "value": True,
                    "required_level": "SOFT_VERIFY",
                }
            )
        if "因灾" in cat:
            conds.append(
                {
                    "op": "EQ",
                    "field": "family.has_disaster_need",
                    "label": "因灾情况：家庭存在自然灾害受损救助需求",
                    "value": True,
                    "required_level": "HARD",
                }
            )
        return conds

    @classmethod
    def _build_amount_spec(cls, business_data: dict[str, Any]) -> dict[str, Any]:
        """把补贴标准文本解析为金额规格结构，供展示与金额类条件使用。"""
        std = str(business_data.get("subsidy_standard") or "").strip()
        unit = str(business_data.get("subsidy_unit") or "").strip()
        cycle = str(business_data.get("subsidy_cycle") or "").strip()
        max_limit = str(business_data.get("max_limit") or "").strip()

        if not std or std in ("None", "null", "-"):
            return {
                "calc_mode": "UNSPECIFIED",
                "standard_value": None,
                "max_limit": max_limit or None,
                "unit": unit or None,
                "cycle": cycle or None,
                "display_text": "依当地现行政策文件及实际核定为准",
                "amount_status": "POLICY_TEXT_ONLY",
            }

        display = format_policy_amount({
            "standard_value": std,
            "unit": unit,
            "cycle": cycle,
            "max_limit": max_limit,
        })

        return {
            "calc_mode": "FIXED" if re.match(r"^\d+(\.\d+)?$", std) else "TIERED",
            "standard_value": std,
            "max_limit": max_limit or None,
            "unit": unit or None,
            "cycle": cycle or None,
            "display_text": display,
            "amount_status": "VERIFIED" if unit else "UNIT_UNVERIFIED",
        }

    @classmethod
    def _format_human_summary(
        cls, conditions: list[dict[str, Any]], amount_spec: dict[str, Any]
    ) -> str:
        """生成规则的通俗中文摘要，便于校核人员快速理解判定口径。"""
        lines = ["自动提取规则DSL（已激活可执行）："]
        for c in conditions:
            lines.append(f"- {c.get('label', c.get('field', '条件'))}")
        lines.append(f"- 补贴标准：{amount_spec.get('display_text', '按政策核定')}")
        return "\n".join(lines)

