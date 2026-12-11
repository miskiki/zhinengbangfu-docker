"""Survey-driven retrieval score adjustment and post-evaluation recommendation intervention.

问卷驱动的检索分数调整与推荐结果干预：把农户发展意愿问卷转化为召回加权、品类增补与匹配依据说明。
"""

import logging
from typing import Any, Optional

from app.config import settings
from app.domain.survey.interpreter import PLANT_SUBTYPE_SYNONYMS, BREED_SUBTYPE_SYNONYMS

logger = logging.getLogger(__name__)

# 所有已知细分种植作物与养殖品类集合（用于排除“问卷选了油茶，政策却是百合”的跨品类误增补）
ALL_KNOWN_PLANT_C3: set[str] = {
    syn for syns in PLANT_SUBTYPE_SYNONYMS.values() for syn in syns
} | {"竹篙薯", "百合", "大棚", "林下经济", "烟叶", "莲子", "油料"}

ALL_KNOWN_BREED_C3: set[str] = {
    syn for syns in BREED_SUBTYPE_SYNONYMS.values() for syn in syns
} | {"其他家禽", "其他牲畜", "牛羊", "特种养殖", "蚕桑"}


def _willingness_boost_multiplier(score: float) -> float:
    """按家庭总意愿分返回增补权重：8 分及以上 1.25 倍，5~8 分原值，5 分以下打折 0.75。"""
    if score >= 8.0:
        return 1.25  # 高意愿
    if score >= 5.0:
        return 1.0   # 中意愿
    return 0.75      # 低意愿


class SurveyOptimizer:
    """
    问卷意愿对检索召回和推荐结果的干预优化器：
    1. 就业发展意向为创业/外出务工（且无成员选种植）：弱化、后置种植业政策；
    2. 个人意向为种植/养殖：即使档案不满足种养硬性条件，关联县级工具箱对应种植（油茶、水稻等）/养殖（生猪、肉牛等）并增补至 items；
    3. 技能学习意向：勾选想学技能 → 增补技能培训类帮扶推荐至 items；
    4. 公益性岗位意向：愿意从事公益性岗位 → 增补公益性岗位帮扶推荐至 items；
    5. 其余题目（Q5免息小额贷、Q6务工地点等）：仅作倾向性加权参考，不覆盖主判定逻辑。
    """

    @staticmethod
    def is_active(survey_profile: Optional[dict[str, Any]]) -> bool:
        """判断问卷干预是否生效：需全局开关打开且该家庭确实带有问卷画像。"""
        if not getattr(settings, "ENABLE_SURVEY_MATCHING", True):
            return False
        return bool(survey_profile and survey_profile.get("has_survey"))

    @classmethod
    def classify_measure_for_survey(
        cls,
        pm: Any,
        pmv: Any,
        survey_profile: dict[str, Any],
        family_facts: dict[str, Any],
    ) -> dict[str, Any]:
        """
        判断一条政策措施与当前家庭问卷指令的匹配关系。

        输入政策主表 pm、版本 pmv、问卷画像与家庭事实，输出各类布尔标签（是否种植/养殖/技能/公益岗及是否品类精确或冲突），供后续打分使用。
        """
        directives = survey_profile.get("directives") or {}
        cat1 = str(getattr(pm, "category_1", "") or "")
        cat2 = str(getattr(pm, "category_2", "") or "")
        cat3 = str(getattr(pm, "category_3", "") or "")
        title = str(getattr(pm, "canonical_name", "") or "")
        content = str(getattr(pmv, "content_text", "") or "")
        cond_txt = str(getattr(pmv, "conditions_text", "") or "")
        full_meta = f"{title} {cat2} {cat3}"
        full_text = f"{full_meta} {content} {cond_txt}"

        # 排除光伏电站被误判为种植或养殖
        is_pv = "光伏" in full_meta

        # 1. 种植业识别
        is_planting = (
            not is_pv
            and cat1 == "产业帮扶"
            and (
                any(k in cat2 for k in ("种植", "林果"))
                or (
                    not cat2
                    and any(
                        w in full_text
                        for w in ("种植", "油茶", "水稻", "稻谷", "茶叶", "果树", "蔬菜", "中药材", "到户产业奖补")
                    )
                )
            )
        )
        plant_exact = False
        plant_conflict = False
        if is_planting:
            # 无三级分类时退化为默认品类，保证工具箱里的通用种植措施仍能命中
            expanded_plants = directives.get("expanded_plant_terms") or ["油茶", "水稻"]
            if any(t in full_meta for t in expanded_plants) or (
                not cat3 and any(t in content for t in expanded_plants)
            ):
                plant_exact = True
            elif cat3 and cat3 not in ("种植业", "种植", "种植类", "其他", "承包耕地", "无") and not any(
                t in cat3 or cat3 in t for t in expanded_plants
            ):
                # 该政策有明确的其他三级作物品类（如问卷要油茶，该政策是百合），标记品类冲突不强行增补
                plant_conflict = True

        # 2. 养殖业识别
        is_breeding = (
            not is_pv
            and (cat1 == "产业帮扶" or (cat1 == "金融帮扶" and "养殖" in cat2))
            and (
                any(k in cat2 for k in ("养殖", "水产", "畜禽"))
                or (
                    not cat2
                    and any(
                        w in full_text
                        for w in ("养殖", "生猪", "肉牛", "家禽", "水产", "牛", "羊", "猪", "鸡", "到户产业奖补")
                    )
                )
            )
        )
        breed_exact = False
        breed_conflict = False
        if is_breeding:
            # 与种植同理：缺少品类词时用生猪/肉牛兜底，避免通用养殖措施被漏掉
            expanded_breeds = directives.get("expanded_breed_terms") or ["生猪", "猪", "肉牛", "牛"]
            if any(t in full_meta for t in expanded_breeds) or (
                not cat3 and any(t in content for t in expanded_breeds)
            ):
                breed_exact = True
            elif cat3 and cat3 not in ("养殖业", "养殖", "养殖类", "其他", "无") and not any(
                t in cat3 or cat3 in t for t in expanded_breeds
            ):
                breed_conflict = True

        # 3. 技能培训识别
        is_skill = (
            cat1 in ("就业帮扶", "产业帮扶")
            and (
                cat2 in ("技能培训", "技能鉴定")
                or any(
                    w in title
                    for w in ("技能培训", "就业技能", "职业技能", "创业培训", "培训补贴", "技能鉴定")
                )
            )
        ) or ("雨露计划" in title and "培训" in title)
        skill_exact = False
        if is_skill and directives.get("target_skill_types"):
            skill_exact = any(sk in full_text for sk in directives["target_skill_types"])

        # 4. 公益性岗位识别（兼顾护林员、保洁员等，排除家庭无残疾时的残联专岗）
        is_public_job = cat1 == "公益岗位帮扶" or any(
            w in full_meta
            for w in ("公益性岗位", "公益岗", "护林员", "保洁员", "农家书屋", "护路员")
        )
        fam_has_disability = "残疾" in (family_facts.get("health_tags") or []) or "残疾人" in (
            family_facts.get("identities") or []
        )
        # 残联专岗只面向残疾人家庭，普通家庭命中后必须排除，否则会造成误导性推荐
        if is_public_job and ("残疾" in full_meta or "残联" in full_meta) and not fam_has_disability:
            public_job_restricted = True
        else:
            public_job_restricted = False
        public_job_preferred = is_public_job and any(
            w in full_meta for w in ("护林员", "保洁员", "公益性岗位标准", "公益性岗位安置", "乡村公益")
        )

        # 5. 辅助意向：小额信贷、创业、务工区域补贴
        is_micro_loan = cat1 == "金融帮扶" and any(
            w in full_meta for w in ("小额信贷", "贴息", "创业担保贷款", "就业创业贷款")
        )
        is_entrepreneurship = cat1 == "就业帮扶" and (
            cat2 == "创业"
            or any(w in full_meta for w in ("创业补贴", "创业奖补", "一次性创业", "创业培训"))
        )

        return {
            "is_planting": is_planting,
            "plant_exact": plant_exact,
            "plant_conflict": plant_conflict,
            "is_breeding": is_breeding,
            "breed_exact": breed_exact,
            "breed_conflict": breed_conflict,
            "is_skill": is_skill,
            "skill_exact": skill_exact,
            "is_public_job": is_public_job,
            "public_job_restricted": public_job_restricted,
            "public_job_preferred": public_job_preferred,
            "is_micro_loan": is_micro_loan,
            "is_entrepreneurship": is_entrepreneurship,
        }

    @classmethod
    def adjust_retrieval_score(
        cls,
        *,
        pm: Any,
        pmv: Any,
        survey_profile: Optional[dict[str, Any]],
        family_facts: dict[str, Any],
    ) -> tuple[float, Optional[str]]:
        """
        在 HybridPolicyRetriever 阶段根据问卷意愿调整结构化召回分 struct_score。
        返回 (score_delta, directive_tag)。
        """
        if not cls.is_active(survey_profile):
            return 0.0, None

        assert survey_profile is not None
        directives = survey_profile.get("directives") or {}
        # 家庭总意愿分缺失时按 6 分（中意愿）处理，避免因缺字段导致权重归零
        h_score = float(survey_profile.get("household_total_score") or 6.0)
        mult = _willingness_boost_multiplier(h_score)
        cls_info = cls.classify_measure_for_survey(pm, pmv, survey_profile, family_facts)

        # 1. 弱化种植业（外出务工/创业 且 无成员选种植）
        # 直接给负分压低排序，但不硬性删除，保留档案条件成立时的兜底展示
        if directives.get("suppress_planting") and cls_info["is_planting"]:
            return -5.0, "DEMOTE_PLANTING"

        # 2. 增补种植业（关联县级工具箱 - 产业帮扶 - 种植业：油茶、水稻等）
        if directives.get("supplement_planting") and cls_info["is_planting"]:
            # 品类完全吻合给高分；品类冲突则不增补，交由其他类别决定排序
            if cls_info["plant_exact"]:
                return round(9.0 * mult, 2), "SUPPLEMENT_PLANTING_EXACT"
            if not cls_info["plant_conflict"]:
                return round(5.0 * mult, 2), "SUPPLEMENT_PLANTING_GENERAL"

        # 3. 增补养殖业（关联县级工具箱 - 产业帮扶 - 养殖业：生猪、肉牛等）
        if directives.get("supplement_breeding") and cls_info["is_breeding"]:
            # 与种植增补对称：精确品类加权，冲突品类直接跳过
            if cls_info["breed_exact"]:
                return round(9.0 * mult, 2), "SUPPLEMENT_BREEDING_EXACT"
            if not cls_info["breed_conflict"]:
                return round(5.0 * mult, 2), "SUPPLEMENT_BREEDING_GENERAL"

        # 4. 增补技能培训
        if directives.get("supplement_skill") and cls_info["is_skill"]:
            base = 8.0 if cls_info["skill_exact"] else 6.5
            return round(base * mult, 2), "SUPPLEMENT_SKILL"

        # 5. 增补公益性岗位
        if (
            directives.get("supplement_public_job")
            and cls_info["is_public_job"]
            and not cls_info["public_job_restricted"]
        ):
            # 护林员/保洁员等具体岗位优先，通用公益岗次之
            base = 8.0 if cls_info["public_job_preferred"] else 6.0
            return round(base * mult, 2), "SUPPLEMENT_PUBLIC_JOB"

        # 6. 其余辅助题目（小额信贷、创业补贴、务工地点倾向）仅做倾向性微调
        if directives.get("prefer_micro_loan") and cls_info["is_micro_loan"]:
            return round(3.0 * mult, 2), "AUX_MICRO_LOAN"
        if directives.get("prefer_entrepreneurship") and cls_info["is_entrepreneurship"]:
            return round(3.5 * mult, 2), "AUX_ENTREPRENEURSHIP"

        work_locs = directives.get("work_location_hints") or []
        title = str(getattr(pm, "canonical_name", "") or "")
        cat3 = str(getattr(pm, "category_3", "") or "")
        # 务工地点仅作轻微加分（2.5），不足以越过主判定结果
        if "NEARBY" in work_locs and "帮扶车间" in f"{cat3} {title}":
            return 2.5, "AUX_WORK_NEARBY"
        if "IN_PROVINCE" in work_locs and "省内" in f"{cat3} {title}":
            return 2.5, "AUX_WORK_IN_PROVINCE"
        if "OUT_PROVINCE" in work_locs and "省外" in f"{cat3} {title}":
            return 2.5, "AUX_WORK_OUT_PROVINCE"

        return 0.0, None

    @classmethod
    def ensure_survey_candidates_in_pool(
        cls,
        dedup_candidates: list[dict[str, Any]],
        scored_pool: list[dict[str, Any]],
        survey_profile: Optional[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """
        确保问卷触发的 4 类核心增补措施不会因 Top-20 截断而丢失。

        若去重候选池中缺少某类增补，则从已打分池中补入同标签且未出现过的最高分项，返回补全后的候选列表。
        """
        if not cls.is_active(survey_profile):
            return dedup_candidates

        existing_ver_ids = {item["pmv"].version_id for item in dedup_candidates}
        # 每类增补只需保留一条，避免同类政策挤占候选名额
        required_groups = (
            ("SUPPLEMENT_PLANTING_EXACT", "SUPPLEMENT_PLANTING_GENERAL"),
            ("SUPPLEMENT_BREEDING_EXACT", "SUPPLEMENT_BREEDING_GENERAL"),
            ("SUPPLEMENT_SKILL",),
            ("SUPPLEMENT_PUBLIC_JOB",),
        )
        for tag_group in required_groups:
            has_in_top = any(
                item.get("survey_tag") in tag_group for item in dedup_candidates
            )
            if has_in_top:
                continue
            # 优先从 scored_pool 中找同标签最高分项补入
            for preferred_tag in tag_group:
                found = next(
                    (
                        item
                        for item in scored_pool
                        if item.get("survey_tag") == preferred_tag
                        and item["pmv"].version_id not in existing_ver_ids
                    ),
                    None,
                )
                if found:
                    dedup_candidates.append(found)
                    existing_ver_ids.add(found["pmv"].version_id)
                    break
        return dedup_candidates

    @classmethod
    def build_supplement_reason(
        cls,
        directive_tag: str,
        pm: Any,
        survey_profile: dict[str, Any],
    ) -> str:
        """
        构造带有 [发展意愿增补] 标识的匹配依据说明，明确归属到具体问卷填报成员及意愿得分。

        输入指令标签、政策主表与问卷画像，返回面向用户的中文说明文本；无匹配成员时退化为通用说明。
        """
        members = survey_profile.get("member_surveys") or []
        cat3 = str(getattr(pm, "category_3", "") or "")
        cat2 = str(getattr(pm, "category_2", "") or "")

        if directive_tag.startswith("SUPPLEMENT_PLANTING"):
            # 优先挑真正填报种植意向的成员，找不到时退化为首位成员以免报错
            relevant = [
                m
                for m in members
                if m.get("q2_farming_type") in ("PLANTING", "BOTH")
                or m.get("q3_plant_types")
            ] or members
            m = relevant[0]
            crops = "/".join(m.get("q3_plant_types") or []) or cat3 or "油茶/水稻等作物"
            # 整数分去掉小数点，保留小数分原样展示
            score_disp = int(m["score"]) if float(m["score"]).is_integer() else m["score"]
            return (
                f"[发展意愿增补] 成员{m['member_name']}调研意向为在家务农-种植"
                f"（计划种植：{crops}，个人意愿{score_disp}分·{m['level']}），"
                f"关联县级帮扶工具箱增补种植业帮扶措施"
            )

        if directive_tag.startswith("SUPPLEMENT_BREEDING"):
            # 同理筛选填报养殖意向的成员，保持说明中的责任人与政策品类一致
            relevant = [
                m
                for m in members
                if m.get("q2_farming_type") in ("BREEDING", "BOTH")
                or m.get("q4_breed_types")
            ] or members
            m = relevant[0]
            animals = "/".join(m.get("q4_breed_types") or []) or cat3 or "生猪/肉牛等品种"
            score_disp = int(m["score"]) if float(m["score"]).is_integer() else m["score"]
            return (
                f"[发展意愿增补] 成员{m['member_name']}调研意向为在家务农-养殖"
                f"（计划养殖：{animals}，个人意愿{score_disp}分·{m['level']}），"
                f"关联县级帮扶工具箱增补养殖业帮扶措施"
            )

        if directive_tag == "SUPPLEMENT_SKILL":
            # 勾选愿意学技能或填写了具体技能类型的成员才纳入说明
            relevant = [
                m for m in members if m.get("q7_skill_intent") is True or m.get("q7_skill_types")
            ] or members
            m = relevant[0]
            skills = "/".join(m.get("q7_skill_types") or []) or cat3 or cat2 or "就业技能"
            score_disp = int(m["score"]) if float(m["score"]).is_integer() else m["score"]
            return (
                f"[发展意愿增补] 成员{m['member_name']}调研勾选愿意学习技能"
                f"（意向技能：{skills}，个人意愿{score_disp}分·{m['level']}），"
                f"增补技能培训类帮扶措施"
            )

        if directive_tag == "SUPPLEMENT_PUBLIC_JOB":
            # 只有明确愿意从事公益岗的成员才作为说明依据
            relevant = [m for m in members if m.get("q8_public_job_intent") is True] or members
            m = relevant[0]
            score_disp = int(m["score"]) if float(m["score"]).is_integer() else m["score"]
            return (
                f"[发展意愿增补] 成员{m['member_name']}调研表明愿意从事村内公益性岗位"
                f"（个人意愿{score_disp}分·{m['level']}），"
                f"增补公益性岗位相关帮扶措施"
            )

        return "[发展意愿增补] 依据农户发展意愿调研问卷增补帮扶措施"
