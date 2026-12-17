"""覆盖帮扶推荐与智能对话五大系统性优化的端到端回归测试：
1. 消除基于家庭已知客观事实的虚假待核验（0岁新生儿、孕周、医保险种互斥、住宿费、非学龄学生判定等）；
2. 意向辅助推荐标签升级与「推荐表 ↔ 文字归因 ↔ 智能对话」条目与数量严格一致；
3. 普惠直享与有客观事实支撑的政策（农机购置补贴、耕地地力保护补贴、新生儿筛查等）不被误降为“参考”；
4. 农户意向调查登记表/农户意见驱动精准辅助推荐（如鸡、鸭、鹅家畜/家禽），并抑制跨方向冲突作物种植推荐；
5. 政策详情与原件溯源接口及抽屉完整落地展示「政策分类」。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.domain.agent.policy_agent import PolicyAdvisorAgent
from app.domain.conversation.fact_admission import admit_household_facts
from app.domain.matching.attribution import (
    _enforce_labor_attribution_guard,
    build_deterministic_attribution,
)
from app.domain.matching.policy_conditions import is_already_known_verification_question
from app.domain.matching.policy_fit_judge import apply_fit_verdicts, build_fit_payload
from app.domain.matching.recommender_service import evaluate_family_recommendations
from app.domain.matching.rule_engine import DeterministicRuleEngine
from app.domain.policy.qualification_rules import effective_matching_rule
from app.domain.policy.rule_builder import AutoRuleBuilder
from app.domain.survey.interpreter import SurveyInterpreter
from app.infrastructure.db.models import (
    Base,
    PolicyDocument,
    PolicyFile,
    PolicyMeasure,
    PolicyMeasureSource,
    PolicyMeasureVersion,
    PolicyRuleVersion,
    PolicySourceRef,
)
from app.infrastructure.db.session import SyncToAsyncSessionAdapter, get_db
from app.main import app


def _make_sqlite_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    return engine, factory


def test_zero_year_old_newborn_and_fact_derived_conditions_have_no_false_pending():
    """0岁成员及孕周、医保互斥、寄宿费、非学龄等已知事实必须直接判定，绝不产生虚假待核验。"""
    nb_rule = AutoRuleBuilder.build_rule_dsl(
        business_data={
            "policy_name": "免费新生儿疾病筛查",
            "target_group": "新生儿",
            "category_1": "健康帮扶",
            "applicable_region": "江西省全省",
            "eligibility_condition": "适用对象为江西省新生儿",
            "policy_content": "为新生儿免费开展遗传代谢病筛查",
            "labor_age_range": "0-110",
        },
        source_ref_id="SRC_NB",
    )
    # 0岁孙子邓安泽：仅提供 age=0（未手工传 newborn=True），必须直接 MATCHED_CONDITIONS，零待核验
    fam_0yo = {
        "region": "莲花县",
        "members": [
            {"member_ref_id": "P01", "role_name": "邓某（户主）", "age": 58, "labor_capacity": "普通劳动力"},
            {"member_ref_id": "P02", "role_name": "邓安泽（之孙子）", "age": 0, "labor_capacity": "无劳动力"},
        ],
    }
    res_0 = DeterministicRuleEngine.evaluate_measure(
        rule_json=nb_rule, approval_state="APPROVED", family_facts=fam_0yo
    )
    assert res_0["verdict"] == "TRUE"
    assert res_0["eligibility_status"] == "MATCHED_CONDITIONS"
    assert res_0["missing_fields"] == []
    assert [b["role_name"] for b in res_0["beneficiaries"]] == ["邓安泽（之孙子）"]

    # 1岁幼儿不再适用新生儿筛查
    fam_1yo = {
        "region": "莲花县",
        "members": [{"member_ref_id": "P02", "role_name": "幼儿（之孙子）", "age": 1}],
    }
    res_1 = DeterministicRuleEngine.evaluate_measure(
        rule_json=nb_rule, approval_state="APPROVED", family_facts=fam_1yo
    )
    assert res_1["verdict"] == "FALSE"

    # 孕周已明确 -> pregnant 自动为 TRUE
    preg_rule = {
        "schema_version": "1.2",
        "scope": "PERSON",
        "eligibility": {"all": [{"field": "person.pregnant", "op": "EQ", "value": True}]},
    }
    res_preg = DeterministicRuleEngine.evaluate_measure(
        rule_json=preg_rule,
        approval_state="APPROVED",
        family_facts={"members": [{"role_name": "儿媳", "age": 26, "gestational_weeks": 16}]},
    )
    assert res_preg["verdict"] == "TRUE" and res_preg["missing_fields"] == []

    # 职工医保已明确 -> resident_medicare 互斥判 FALSE，medicare_enrolled 判 TRUE
    res_med_rule = {
        "schema_version": "1.2",
        "scope": "PERSON",
        "eligibility": {"all": [{"field": "person.resident_medicare", "op": "EQ", "value": True}]},
    }
    res_emp = DeterministicRuleEngine.evaluate_measure(
        rule_json=res_med_rule,
        approval_state="APPROVED",
        family_facts={"members": [{"role_name": "户主", "age": 42, "employee_medicare": True}]},
    )
    assert res_emp["verdict"] == "FALSE"

    basic_med_rule = {
        "schema_version": "1.2",
        "scope": "PERSON",
        "eligibility": {"all": [{"field": "person.medicare_enrolled", "op": "EQ", "value": True}]},
    }
    res_basic = DeterministicRuleEngine.evaluate_measure(
        rule_json=basic_med_rule,
        approval_state="APPROVED",
        family_facts={"members": [{"role_name": "户主", "age": 42, "resident_medicare": True}]},
    )
    assert res_basic["verdict"] == "TRUE"

    # 0岁婴幼儿未标注 is_student 时直接判非在校学生；已注明学段成员直接判在校学生
    stu_rule = {
        "schema_version": "1.2",
        "scope": "PERSON",
        "eligibility": {"all": [{"field": "person.is_student", "op": "EQ", "value": True}]},
    }
    res_infant_stu = DeterministicRuleEngine.evaluate_measure(
        rule_json=stu_rule,
        approval_state="APPROVED",
        family_facts={"members": [{"role_name": "邓安泽（之孙子）", "age": 0}]},
    )
    assert res_infant_stu["verdict"] == "FALSE" and res_infant_stu["missing_fields"] == []
    res_stage_stu = DeterministicRuleEngine.evaluate_measure(
        rule_json=stu_rule,
        approval_state="APPROVED",
        family_facts={"members": [{"role_name": "孙女", "age": 10, "education_stages": ["小学"]}]},
    )
    assert res_stage_stu["verdict"] == "TRUE" and res_stage_stu["missing_fields"] == []

    # 已知事实过滤函数：拦截“适用对象为新生儿”，保留具体的“出生已满48小时”
    assert is_already_known_verification_question(
        "适用对象为新生儿", fam_0yo, [{"role_name": "邓安泽（之孙子）"}]
    ) is True
    assert is_already_known_verification_question(
        "初筛：出生已满48小时", fam_0yo, [{"role_name": "邓安泽（之孙子）"}]
    ) is False


def test_agri_machinery_rule_sanitization_and_fit_judge_evidence_protection():
    """农机购置补贴/耕地地力补贴不得被误编译进具体农作物品种，且客观直享政策不被对症模型误压为参考。"""
    built_mach = AutoRuleBuilder.build_rule_dsl(
        business_data={
            "policy_name": "中央农机购置与应用补贴",
            "target_group": "从事农业生产的农民和农业生产经营组织",
            "category_1": "产业帮扶",
            "category_2": "农机购置补贴",
            "category_3": "农机购置与应用补贴",
            "applicable_region": "江西省全省",
            "eligibility_condition": "从事农业生产的农民购置补贴范围内农机具",
            "policy_content": "定额补贴",
        },
        source_ref_id="SRC_MACH",
    )
    fields_compiled = [c.get("field") for c in built_mach["eligibility"]["all"]]
    assert "family.industry_crops" not in fields_compiled

    # 历史已入库的脏规则（category_3 被编译成 family.industry_crops=["农机购置与应用补贴"]）运行时自动净化并通过
    legacy_dirty_rule = {
        "schema_version": "1.2",
        "scope": "FAMILY",
        "eligibility": {
            "all": [
                {"field": "family.region", "op": "REGION_APPLIES", "value": ["莲花县"]},
                {"field": "family.has_industry_need", "op": "EQ", "value": True},
                {"field": "family.industry_crops", "op": "IN", "value": ["农机购置与应用补贴"]},
            ]
        },
    }
    ver_stub = SimpleNamespace(target_groups_text="所有农户", conditions_text="农机购置补贴", content_text="")
    cleaned_rule = effective_matching_rule(legacy_dirty_rule, "中央农机购置与应用补贴", ver_stub)
    assert all(c.get("field") != "family.industry_crops" for c in cleaned_rule["eligibility"]["all"])
    res_mach = DeterministicRuleEngine.evaluate_measure(
        rule_json=legacy_dirty_rule,
        approval_state="APPROVED",
        family_facts={"region": "莲花县", "has_farmland": True, "has_industry_need": True},
    )
    assert res_mach["eligibility_status"] == "MATCHED_CONDITIONS"

    # 对症判断：因病家庭同时有耕地/0岁新生儿时，农机购置补贴与新生儿筛查均不得被 MISFIT 压入参考
    facts_mixed = {
        "region": "莲花县",
        "identities": ["监测对象(防止返贫致贫对象)"],
        "poverty_causes": ["因病"],
        "has_medical_need": True,
        "has_farmland": True,
        "_fam_has_farming": True,
        "family_resources": {"耕地面积": 3.0},
        "members": [
            {"role_name": "邓某（户主）", "age": 55, "labor_capacity": "普通劳动力", "health_tags": ["患有大病"]},
            {"role_name": "邓安泽（之孙子）", "age": 0, "labor_capacity": "无劳动力"},
        ],
    }
    items = [
        {
            "measure_id": "M_MACH",
            "measure_title": "农机购置补贴标准",
            "category_primary": "生产生活条件改善",
            "eligibility_status": "MATCHED_CONDITIONS",
            "matched_reasons": ["具备农业生产经营条件，符合农机/生产普惠直享范围"],
            "_rule_verdict": "TRUE",
        },
        {
            "measure_id": "M_NB",
            "measure_title": "免费新生儿疾病筛查",
            "category_primary": "健康帮扶",
            "eligibility_status": "MATCHED_CONDITIONS",
            "matched_reasons": ["特定受众符合（新生儿）"],
            "beneficiaries": [{"role_name": "邓安泽（之孙子）"}],
            "_rule_verdict": "TRUE",
        },
        {
            "measure_id": "M_UNREL",
            "measure_title": "无关专项测试政策",
            "category_primary": "社会帮扶",
            "eligibility_status": "MATCHED_CONDITIONS",
            "matched_reasons": ["属地符合"],
            "_rule_verdict": "TRUE",
        },
    ]
    leads: list[dict] = []
    payload = build_fit_payload(eligibility_facts=facts_mixed, candidates=items)
    assert payload["household"]["has_farming"] is True
    assert payload["household"]["members"][1]["newborn"] is True

    stats = apply_fit_verdicts(
        items_dto=items,
        policy_leads=leads,
        judgements={
            "M_MACH": {"fit": "MISFIT", "reason": "因病致贫", "matched_members": [], "evidence_need": ""},
            "M_NB": {"fit": "MISFIT", "reason": "非核心困难", "matched_members": [], "evidence_need": ""},
            "M_UNREL": {"fit": "MISFIT", "reason": "无关联", "matched_members": [], "evidence_need": ""},
        },
        eligibility_facts=facts_mixed,
    )
    kept_ids = {it["measure_id"] for it in items}
    assert "M_MACH" in kept_ids
    assert "M_NB" in kept_ids
    assert "M_UNREL" not in kept_ids
    assert stats["misfit_overridden"] == 2
    assert len(leads) == 1 and leads[0]["measure_id"] == "M_UNREL"
    assert "参考" not in leads[0]["eligibility_label"]
    assert leads[0]["eligibility_label"] == "扩展备选（待复核）"


def test_farmer_intention_survey_breeding_end_to_end_and_suppresses_planting():
    """农户意向调查登记表（农户意见：愿意养殖鸡、鸭、鹅家畜）端到端测试：
    - 正确拆分并解析养殖品种，不污染档案作物；
    - 精准推荐家禽/家畜养殖辅助政策并纳入正式 items；
    - 抑制无关农作物种植政策（水稻/蔬菜）；
    - 普惠农机购置补贴与0岁新生儿筛查直接进入 items（不降为待校核/参考，零假核验）。
    """
    raw_input = (
        "江西省萍乡市莲花县\n"
        "一、家庭基本情况：\n"
        "脱贫户，全家3人。邓建国，户主，54岁，普通劳动力，患长期慢性病；"
        "李梅，配偶，52岁，弱劳动力或半劳动力；邓安泽，之孙子，0岁，无劳动力。\n"
        "二、家庭收入与资源：\n"
        "家庭年收入18000元，承包耕地3亩，生产经营性收入2000元，住房安全稳固。\n"
        "农户意向调查登记表\n"
        "家庭资源情况：耕地面积：3亩\n"
        "农户意见：愿意养殖（鸡、鸭、鹅家畜），不愿种植农作物。\n"
    )
    archive_part, survey_part = SurveyInterpreter.split_archive_and_survey(raw_input)
    assert "农户意向调查登记表" in survey_part
    assert "愿意养殖" not in archive_part

    admitted, _, _ = admit_household_facts([raw_input])
    assert admitted.get("has_farmland") is True
    assert not admitted.get("industry_crops")  # 问卷意愿不得污染当前在种作物

    sp = SurveyInterpreter.parse_and_analyze(
        survey_text=survey_part,
        household_members=admitted.get("members") or [],
    )
    assert sp["has_survey"] is True
    dirs = sp["directives"]
    assert dirs["supplement_breeding"] is True
    assert dirs["supplement_planting"] is False
    assert dirs["suppress_unrelated_planting"] is True
    for species in ("鸡", "鸭", "鹅", "家畜"):
        assert species in dirs["target_breed_subtypes"]

    async def scenario():
        engine, factory = _make_sqlite_db()
        sync_db = factory()
        db = SyncToAsyncSessionAdapter(sync_db)
        try:
            db.add(PolicyFile(file_id="PF_T1", name="莲花县政策.xlsx", mime="xlsx", object_key="test/t1.xlsx", size=100, sha256="t1"))
            db.add(PolicyDocument(document_id="DOC_T1", file_id="PF_T1", title="莲花县帮扶政策汇编", doc_no="莲政发〔2026〕1号"))

            catalog = [
                # 1. 养殖业：鸡/鸭/鹅/肉禽/蛋禽（应纳入 items 且带未来发展意愿辅助推荐）
                ("PM_POULTRY_1", "PMV_P1", "PRV_P1", "SRC_P1", "到户产业奖补", "产业帮扶", "养殖业", "肉禽",
                 "倾斜", "莲花县", "脱贫户、监测对象", "脱贫户发展肉禽（鸡、鸭、鹅）养殖达标予以奖补", "50元/羽",
                 {"scope": "FAMILY", "eligibility": {"all": [
                     {"field": "family.region", "op": "REGION_APPLIES", "value": ["莲花县"]},
                     {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                     {"field": "family.has_industry_need", "op": "EQ", "value": True},
                     {"field": "family.industry_crops", "op": "IN", "value": ["肉禽"]},
                 ]}}),
                ("PM_POULTRY_2", "PMV_P2", "PRV_P2", "SRC_P2", "家禽养殖奖补", "产业帮扶", "养殖业", "蛋禽（种禽）",
                 "倾斜", "莲花县", "脱贫户、监测对象", "脱贫户发展蛋禽（土鸡、麻鸭、鹅）养殖予以奖补", "40元/羽",
                 {"scope": "FAMILY", "eligibility": {"all": [
                     {"field": "family.region", "op": "REGION_APPLIES", "value": ["莲花县"]},
                     {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                     {"field": "family.has_industry_need", "op": "EQ", "value": True},
                     {"field": "family.industry_crops", "op": "IN", "value": ["蛋禽（种禽）"]},
                 ]}}),
                ("PM_LIVESTOCK_3", "PMV_P3", "PRV_P3", "SRC_P3", "畜禽养殖补助", "产业帮扶", "养殖业", "生猪",
                 "倾斜", "莲花县", "脱贫户、监测对象", "脱贫户发展生猪等家畜养殖予以奖补", "500元/头",
                 {"scope": "FAMILY", "eligibility": {"all": [
                     {"field": "family.region", "op": "REGION_APPLIES", "value": ["莲花县"]},
                     {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                     {"field": "family.has_industry_need", "op": "EQ", "value": True},
                     {"field": "family.industry_crops", "op": "IN", "value": ["生猪"]},
                 ]}}),
                # 2. 冲突农作物种植政策（农户明确仅愿养殖、不愿种植，必须抑制）
                ("PM_RICE", "PMV_RICE", "PRV_RICE", "SRC_RICE", "水稻种植奖补", "产业帮扶", "种植业", "水稻",
                 "倾斜", "莲花县", "脱贫户、监测对象", "脱贫户种植水稻予以奖补", "300元/亩",
                 {"scope": "FAMILY", "eligibility": {"all": [
                     {"field": "family.region", "op": "REGION_APPLIES", "value": ["莲花县"]},
                     {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                 ]}}),
                ("PM_VEG", "PMV_VEG", "PRV_VEG", "SRC_VEG", "蔬菜种植奖补", "产业帮扶", "种植业", "蔬菜",
                 "倾斜", "莲花县", "脱贫户、监测对象", "脱贫户种植蔬菜予以奖补", "400元/亩",
                 {"scope": "FAMILY", "eligibility": {"all": [
                     {"field": "family.region", "op": "REGION_APPLIES", "value": ["莲花县"]},
                     {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                 ]}}),
                # 3. 农机购置补贴（仅有属地条件的普惠规则，应直享进入 items 而非降级为待校核/参考）
                ("PM_MACH", "PMV_MACH", "PRV_MACH", "SRC_MACH", "农机购置补贴标准", "生产生活条件改善", "农机购置补贴", "农机购置补贴",
                 "普惠", "江西省", "所有农户", "购置补贴范围内农机具按标准补贴", "定额补贴",
                 {"scope": "FAMILY", "eligibility": {"all": [
                     {"field": "family.region", "op": "REGION_APPLIES", "value": ["江西省"]},
                 ]}}),
                # 4. 免费新生儿疾病筛查（0岁孙子邓安泽直接符合，零待核验）
                ("PM_NB", "PMV_NB", "PRV_NB", "SRC_NB", "免费新生儿疾病筛查", "健康帮扶", "疾病筛查", "新生儿筛查",
                 "普惠", "江西省", "新生儿", "适用对象为江西省新生儿", "免费",
                 {"schema_version": "1.2", "scope": "PERSON", "screening_measure": True, "eligibility": {"all": [
                     {"field": "family.region", "op": "REGION_APPLIES", "value": ["江西省"]},
                     {"field": "person.special_tags", "op": "IN", "value": ["新生儿"]},
                     {"field": "person.newborn", "op": "EQ", "value": True, "label": "适用对象为新生儿"},
                 ]}}),
                # 5. 规则待校核（PENDING_REVIEW）政策：绝对不允许进入匹配推荐表或线索
                ("PM_UNAPPROVED", "PMV_UNAPP", "PRV_UNAPP", "SRC_UNAPP", "未审阅测试补助", "综合保障", "临时救助", "临时救助",
                 "倾斜", "莲花县", "脱贫户、监测对象", "脱贫户临时救助", "1000元",
                 {"scope": "FAMILY", "eligibility": {"all": [
                     {"field": "family.region", "op": "REGION_APPLIES", "value": ["莲花县"]},
                     {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口"]},
                 ]}}),
            ]

            for idx, (mid, vid, rid, sid, title, c1, c2, c3, attr, reg, tgt, cond, amt, rule) in enumerate(catalog, start=1):
                db.add(PolicyMeasure(
                    measure_id=mid, canonical_name=title, category_1=c1, category_2=c2, category_3=c3, policy_attribute=attr
                ))
                db.add(PolicyMeasureVersion(
                    version_id=vid, measure_id=mid, applicable_regions=[reg], region_text=reg,
                    target_groups_text=tgt, conditions_text=cond, content_text=cond,
                    amount_spec={"standard_value": amt, "display_text": amt},
                    workflow_spec={"implement_department": "莲花县农业农村局"},
                    status="PUBLISHED",
                ))
                db.add(PolicyRuleVersion(
                    rule_version_id=rid,
                    version_id=vid,
                    rule_json=rule,
                    status="PENDING_REVIEW" if mid == "PM_UNAPPROVED" else "APPROVED",
                    review_note="pending" if mid == "PM_UNAPPROVED" else "ok",
                ))
                db.add(PolicySourceRef(
                    source_ref_id=sid, file_id="PF_T1", locator_json={"sheet": "政策", "row_index": idx},
                    natural_summary=title, business_fields_json={"政策名称": title}, raw_all_fields_json={"政策名称": title},
                ))
                db.add(PolicyMeasureSource(version_id=vid, document_id="DOC_T1", source_ref_id=sid))
            await db.commit()

            search_facts = {**admitted, "survey_profile": sp, "summary_text": "莲花县脱贫户3人，有耕地3亩，0岁孙子"}
            eval_out = await evaluate_family_recommendations(
                db,
                eligibility_facts=admitted,
                search_facts=search_facts,
                raw_segment=raw_input,
                raw_query_text=raw_input,
                allow_online_rerank=False,
                use_online_embedding=False,
                use_clause_verify=False,
            )

            item_ids = {it["measure_id"] for it in eval_out["items"]}
            lead_ids = {ld["measure_id"] for ld in eval_out["policy_leads"]}
            all_ids = item_ids | lead_ids

            # 1) 养殖政策进入正式 items，且带「意向辅助」标签（非“参考”）
            assert "PM_POULTRY_1" in item_ids
            assert "PM_POULTRY_2" in item_ids
            for mid in ("PM_POULTRY_1", "PM_POULTRY_2"):
                row = next(it for it in eval_out["items"] if it["measure_id"] == mid)
                assert row["eligibility_status"] == "MATCHED_CONDITIONS"
                assert row["willingness_assisted"] is True
                assert row["willingness_tag"] == "意向辅助"

            # 1b) 规则待校核（PENDING_REVIEW）政策绝不进入推荐项或线索
            assert "PM_UNAPPROVED" not in all_ids
            assert all(
                ld.get("eligibility_status") not in ("POLICY_UNVERIFIED", "SEMANTIC_MISFIT")
                for ld in eval_out["policy_leads"]
            )

            # 2) 农作物种植政策（水稻、蔬菜）必须被抑制，绝不出现在推荐表或线索中
            assert "PM_RICE" not in all_ids
            assert "PM_VEG" not in all_ids

            # 3) 农机购置补贴直接进入 items（MATCHED_CONDITIONS），不降为 POLICY_UNVERIFIED/参考
            assert "PM_MACH" in item_ids
            mach_row = next(it for it in eval_out["items"] if it["measure_id"] == "PM_MACH")
            assert mach_row["eligibility_status"] == "MATCHED_CONDITIONS"

            # 4) 0岁孙子邓安泽直接符合新生儿疾病筛查，零待核验
            assert "PM_NB" in item_ids
            assert "PM_NB" not in lead_ids
            nb_row = next(it for it in eval_out["items"] if it["measure_id"] == "PM_NB")
            assert nb_row["eligibility_status"] == "MATCHED_CONDITIONS"
            assert nb_row["missing_fields"] == []
            assert any("邓安泽" in str(b.get("role_name") or "") for b in nb_row["beneficiaries"])

            # 5) 归因文字与推荐表内容完全同步（覆盖全部大类与政策）
            fg = {
                "family_ref_id": "F1",
                "family_display_name": "邓建国户",
                "household_facts": search_facts,
                "survey_profile": sp,
                "items": eval_out["items"],
                "policy_leads": eval_out["policy_leads"],
                "pending_questions": eval_out["pending_questions"],
                "coverage_gaps": eval_out["coverage_gaps"],
            }
            det_attr = build_deterministic_attribution(fg)
            assert "农机购置补贴标准" in det_attr
            assert "免费新生儿疾病筛查" in det_attr
            assert "未来发展意愿辅助推荐" in det_attr
            assert "水稻种植奖补" not in det_attr
        finally:
            sync_db.close()
            engine.dispose()

    asyncio.run(scenario())


def test_attribution_smart_chat_and_table_sync_without_reference_label():
    """验证归因漏项自动回填、智能对话证据透传真实意向与受益人、离线回复零技术词，且前端推荐表去“参考”字样。"""
    fg = {
        "family_ref_id": "F_SYNC_2",
        "family_display_name": "邓建国户",
        "extracted_facts_summary": "莲花县脱贫户，3人，0岁孙子，有耕地",
        "household_facts": {
            "region": "莲花县",
            "household_size": 3,
            "identities": ["脱贫户/脱贫人口"],
            "members": [
                {"role_name": "邓建国（户主）", "age": 54, "labor_capacity": "普通劳动力"},
                {"role_name": "邓安泽（之孙子）", "age": 0, "labor_capacity": "无劳动力"},
            ],
        },
        "survey_profile": {
            "has_survey": True,
            "summary_label": "发展意愿：邓建国(务农+养殖鸡/鸭/鹅·6分)，整户6分(中意愿)",
            "other_willingness": "愿意养殖鸡、鸭、鹅家畜",
            "directives": {"supplement_breeding": True, "target_breed_subtypes": ["鸡", "鸭", "鹅", "家畜"]},
        },
        "items": [
            {
                "measure_id": "M1",
                "measure_title": "到户产业奖补（养殖业·肉禽）",
                "category_primary": "产业帮扶",
                "category_path": ["产业帮扶", "养殖业", "肉禽"],
                "region_text": "莲花县",
                "amount_display": "50元/羽",
                "eligibility_status": "MATCHED_CONDITIONS",
                "willingness_assisted": True,
                "willingness_tag": "意向辅助",
                "beneficiaries": [{"role_name": "整户"}],
                "matched_reasons": ["[发展意愿增补] 计划养殖鸡/鸭/鹅"],
            },
            {
                "measure_id": "M2",
                "measure_title": "家禽养殖奖补（养殖业·蛋禽）",
                "category_primary": "产业帮扶",
                "category_path": ["产业帮扶", "养殖业", "蛋禽"],
                "region_text": "莲花县",
                "amount_display": "40元/羽",
                "eligibility_status": "MATCHED_CONDITIONS",
                "willingness_assisted": True,
                "willingness_tag": "意向辅助",
                "beneficiaries": [{"role_name": "整户"}],
                "matched_reasons": ["[发展意愿增补] 计划养殖鸡/鸭/鹅"],
            },
            {
                "measure_id": "M3",
                "measure_title": "免费新生儿疾病筛查",
                "category_primary": "健康帮扶",
                "category_path": ["健康帮扶", "疾病筛查"],
                "region_text": "江西省",
                "amount_display": "免费",
                "eligibility_status": "MATCHED_CONDITIONS",
                "willingness_assisted": False,
                "beneficiaries": [{"role_name": "邓安泽（之孙子）"}],
                "matched_reasons": ["特定受众符合（新生儿）"],
            },
        ],
        "policy_leads": [
            {
                "measure_id": "M4",
                "measure_title": "跨省务工交通补贴",
                "category_primary": "就业帮扶",
                "region_text": "莲花县",
                "eligibility_status": "PENDING_FACTS",
                "eligibility_label": "待核验",
                "missing_fields": ["省外稳定务工时长是否已满3个月"],
            }
        ],
        "pending_questions": ["省外稳定务工时长是否已满3个月"],
        "coverage_gaps": [],
    }

    # 1. 模型归因在【产业帮扶】中漏写了第2条政策 -> 后置护栏必须自动补齐
    partial_llm = (
        "该户为莲花县脱贫户，共3人，综合研判匹配以下产业帮扶、健康帮扶帮扶政策，因人施策如下：\n"
        "【产业帮扶】\n"
        "整户：有养殖意向，匹配到户产业奖补（养殖业·肉禽），支持家禽养殖增收（意向辅助·未来发展意愿辅助推荐）。\n"
        "【健康帮扶】\n"
        "邓安泽（之孙子）：0岁新生儿，匹配免费新生儿疾病筛查，做好新生儿健康筛查。"
    )
    synced = _enforce_labor_attribution_guard(partial_llm, fg["household_facts"], family_group=fg)
    assert "家禽养殖奖补" in synced
    assert "扩展备选" not in synced

    # 2. 智能对话证据格式化：必须真实读取 survey_profile 与 beneficiaries.role_name 并同步总项数
    ev = PolicyAdvisorAgent._format_evidence_for_prompt(
        overview=None,
        scope_stats=None,
        detail_bundle=None,
        cited_policies=[],
        family_groups=[fg],
        max_chars=5000,
    )
    assert "意向养殖:鸡、鸭、鹅、家畜" in ev
    assert "对象:邓安泽（之孙子）" in ev
    assert "下方推荐表共 4 项" in ev
    assert "意向辅助 2 项" in ev
    assert "待核验政策（1项）" in ev
    assert "扩展备选" not in ev

    # 3. 智能对话离线兜底回复：不得使用“命中”，数量与推荐表完全一致
    offline = PolicyAdvisorAgent._build_offline_grounded_reply(
        user_text="帮我评估这户",
        overview=None,
        detail_bundle=None,
        cited_policies=[],
        family_groups=[fg],
        plan={"asks_overview": False},
    )
    assert "命中" not in offline
    assert "共 **4** 项" in offline
    assert "意向辅助推荐 **2** 项" in offline

    # 4. 智能对话严格家庭锚点必须识别「农户意向调查登记表」「农户意见：」「意愿等级:」
    assert PolicyAdvisorAgent._STRICT_HOUSEHOLD_ANCHOR.search("农户意向调查登记表\n农户意见：愿意养殖鸡鸭鹅")
    assert PolicyAdvisorAgent._STRICT_HOUSEHOLD_ANCHOR.search("意愿等级:无。为了增加家庭收入，农户王细玉更倾向于在家务农")

    # 5. 前端推荐表组件检查：模板中去除“参考/规则待校核/扩展备选”，使用“意向辅助”及不重叠三项统计
    table_vue = (ROOT / "frontend" / "src" / "components" / "FamilyRecommendationsTable.vue").read_text(encoding="utf-8")
    table_tpl = table_vue.split("<script", 1)[0]
    assert "意愿后置参考" not in table_tpl
    assert "· 参考 {{" not in table_tpl
    assert "'MISFIT' ? '参考'" not in table_tpl
    assert "扩展备选" not in table_tpl
    assert "规则待校核" not in table_tpl
    assert "directVerifiedItems" in table_vue
    assert "意向辅助" in table_vue
    assert "意向低优先" in table_vue


def test_policy_detail_api_and_drawer_expose_policy_classification():
    """政策详情与原件溯源接口与前端抽屉必须明确落地展示完整多级「政策分类」。"""
    async def scenario():
        engine, factory = _make_sqlite_db()
        sync_db = factory()
        db = SyncToAsyncSessionAdapter(sync_db)
        try:
            db.add(PolicyFile(file_id="PF_DET", name="分类测试.xlsx", mime="xlsx", object_key="test/det.xlsx", size=10, sha256="det"))
            db.add(PolicyDocument(document_id="DOC_DET", file_id="PF_DET", title="分类测试文件"))
            db.add(PolicyMeasure(
                measure_id="PM_CAT_3",
                canonical_name="家禽养殖奖补",
                category_1="产业帮扶",
                category_2="养殖业",
                category_3="家禽",
                policy_attribute="倾斜",
            ))
            db.add(PolicyMeasureVersion(
                version_id="PMV_CAT_3",
                measure_id="PM_CAT_3",
                applicable_regions=["莲花县"],
                region_text="莲花县",
                target_groups_text="脱贫户、监测对象",
                conditions_text="发展鸡鸭鹅家禽养殖",
                content_text="按羽补助",
                amount_spec={"standard_value": "50元/羽", "display_text": "50元/羽"},
                status="PUBLISHED",
            ))
            db.add(PolicyRuleVersion(
                rule_version_id="PRV_CAT_3",
                version_id="PMV_CAT_3",
                rule_json={"scope": "FAMILY", "eligibility": {"all": []}},
                status="APPROVED",
            ))
            db.add(PolicySourceRef(
                source_ref_id="SRC_CAT_3",
                file_id="PF_DET",
                locator_json={"sheet": "Sheet1", "row_index": 2},
                natural_summary="家禽养殖奖补",
                business_fields_json={"政策一级分类": "产业帮扶", "政策二级分类": "养殖业", "政策三级分类": "家禽"},
                raw_all_fields_json={"政策一级分类": "产业帮扶", "政策二级分类": "养殖业", "政策三级分类": "家禽"},
            ))
            db.add(PolicyMeasureSource(version_id="PMV_CAT_3", document_id="DOC_DET", source_ref_id="SRC_CAT_3"))
            await db.commit()
        finally:
            sync_db.close()

        async def override_get_db():
            s = factory()
            try:
                yield SyncToAsyncSessionAdapter(s)
            finally:
                s.close()

        app.dependency_overrides[get_db] = override_get_db
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                resp = await client.get("/api/v1/policy-measures/PM_CAT_3")
                assert resp.status_code == 200
                data = resp.json()
                assert data["category_path"] == ["产业帮扶", "养殖业", "家禽"]
                assert data["category_display"] == "产业帮扶 > 养殖业 > 家禽"
                assert data["category_level"] == 3
                assert data["category_level_label"] == "三级分类"
                assert data["category_detailed_display"] == "一级：产业帮扶 > 二级：养殖业 > 三级：家禽（落实至三级分类）"
                assert data["policy_attribute"] == "倾斜"
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())

    app_vue = (ROOT / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")
    assert "<dt>政策分类</dt>" in app_vue
    assert "formatPolicyCategoryPath(activePolicyDetail)" in app_vue
    assert "formatPolicyCategoryLevelBadge(activePolicyDetail)" in app_vue
    assert "<dt>政策属性</dt>" in app_vue


def test_narrative_summary_willingness_multi_member_parsing_and_llm_trigger():
    """验证总结性/叙述性农户意愿描述（示例1/2/3）可正确拆解多成员意向并触发大模型抽取。"""
    from app.domain.conversation.llm_extractor import needs_llm_fact_extraction

    s1 = (
        "江西省吉安市泰和县脱贫户，3人。\n"
        "意愿等级:无。为了增加家庭收入，农户刘检发更倾向于在家务农，参与种植产业，具体倾向种植稻谷。"
        "发展种植需要启动资金；为了增加家庭收入，农户刘天盛更倾向于外出务工，具体倾向省外打工；"
        "为了增加家庭收入，农户周亲更倾向于外出务工，具体倾向省外打工"
    )
    arch1, surv1 = SurveyInterpreter.split_archive_and_survey(s1)
    assert "刘检发" in surv1 and "稻谷" not in arch1
    sp1 = SurveyInterpreter.parse_and_analyze(survey_text=surv1)
    assert len(sp1["member_surveys"]) == 3
    assert [m["member_name"] for m in sp1["member_surveys"]] == ["刘检发", "刘天盛", "周亲"]
    assert sp1["directives"]["target_plant_subtypes"] == ["稻谷"]
    assert sp1["directives"]["prefer_micro_loan"] is True
    assert sp1["directives"]["work_location_hints"] == ["OUT_PROVINCE"]
    assert sp1["directives"]["suppress_unrelated_breeding"] is True
    ok1, trg1 = needs_llm_fact_extraction(s1)
    assert ok1 is True and "SURVEY_WILLINGNESS_PRESENT" in trg1

    s2 = (
        "意愿等级:无。为了增加家庭收入，农户蔡贤标更倾向于外出务工，具体倾向省外打工，为了方便更好的打工，想学点电焊技能；"
        "为了增加家庭收入，农户曾日平更倾向于在家务农，参与种植产业，具体倾向种植水果。发展种植不需要启动资金；"
        "为了增加家庭收入，农户曾日娣更倾向于在家务农，参与种植产业，具体倾向种植水果。发展种植不需要启动资金 。"
    )
    sp2 = SurveyInterpreter.parse_and_analyze(survey_text=s2)
    assert [m["member_name"] for m in sp2["member_surveys"]] == ["蔡贤标", "曾日平", "曾日娣"]
    assert sp2["directives"]["target_skill_types"] == ["电焊"]
    assert sp2["directives"]["target_plant_subtypes"] == ["水果"]
    assert sp2["directives"]["prefer_micro_loan"] is False
    assert sp2["directives"]["suppress_unrelated_breeding"] is True

    s3 = "意愿等级:无。为了增加家庭收入，农户王细玉更倾向于在家务农，参与养殖产业，具体倾向养殖鸡鸭鹅。发展养殖需要启动资金"
    sp3 = SurveyInterpreter.parse_and_analyze(survey_text=s3)
    assert [m["member_name"] for m in sp3["member_surveys"]] == ["王细玉"]
    assert sp3["directives"]["target_breed_subtypes"] == ["鸡", "鸭", "鹅"]
    assert sp3["directives"]["prefer_micro_loan"] is True
    assert sp3["directives"]["suppress_unrelated_planting"] is True


def test_clean_chat_composers_have_no_extra_interface_links():
    """帮扶推荐与智能对话两个聊天输入框必须干净无额外接口按钮或4001技术提示。"""
    import re
    app_vue = (ROOT / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")
    # 定位两个 composer 区块
    composers = re.findall(r'<div class="composer">.*?</div>\s*</div>\s*</div>', app_vue, flags=re.S)
    assert len(composers) >= 2
    for block in composers[:2]:
        assert "composer-link" not in block
        assert "外部批量接口" not in block
        assert "接口工作台" not in block
        assert "4001" not in block
        assert "<textarea" in block and "placeholder=" in block


def test_narrow_audience_and_family_structure_and_exam_stage_guards():
    """验证二女户/独生子女/计生特殊/退捕渔民/退役士兵/失能老人/中高考政策严防无依据误推与结构矛盾。"""
    from app.domain.matching.policy_taxonomy import (
        classify_policy_role,
        extract_policy_education_stages,
        extract_policy_special_tags,
    )
    from app.domain.policy.qualification_rules import effective_matching_rule
    from types import SimpleNamespace

    # 1. 有儿子的普通困难家庭绝不可命中二女户、独生子女、计生特殊、退役士兵、退捕渔民、失能老人、中考/高考加分
    fam_with_son_text = (
        "江西省赣州市定南县某村\n"
        "一、家庭基本情况：村民，3人。\n"
        "张三，户主，62岁，健康，弱劳动力或半劳动力，未就业。\n"
        "李四，配偶，58岁，患大病，高血压并发症，已住院，医疗费用12000元，无劳动力。\n"
        "张小明，之子，26岁，健康，普通劳动力，已就业。\n"
        "二、三保障：住房安全，不存在饮水安全问题。\n"
        "本户为防止返贫监测对象，主要困难因病。"
    )
    facts, _, _ = admit_household_facts([fam_with_son_text])
    assert facts.get("has_son") is True

    legacy_base = {
        "schema_version": "1.2",
        "scope": "FAMILY",
        "eligibility": {
            "all": [
                {"op": "REGION_APPLIES", "field": "family.region", "value": ["定南县"]},
                {"op": "EQ", "field": "family.has_medical_need", "value": True},
            ]
        },
    }
    narrow_cases = [
        ("农村已扎二女户家庭新型农村社会养老保险补助金", "所有农户", "农村已扎二女户", ""),
        ("农村独生子女一家，二女户家庭中考加分", "所有农户", "农村独生子女、二女户家庭", ""),
        ("农村已扎二女户家庭考取大学奖励金", "所有农户", "农村已扎二女户家庭考取大学", ""),
        ("特殊家庭一次性抚慰金", "所有农户", "每人一次性发放5000元抚慰金", "部分计划生育家庭扶助"),
        ("60周岁农村籍老年退役士兵生活补助", "所有农户", "60周岁农村籍老年退役士兵", ""),
        ("退捕渔民缴费补贴", "所有农户", "退捕渔民", ""),
        ("经济困难失能老年人居家养老上门服务", "有需求的经济困难失能、部分失能老年人", "60岁以上失能老年人", ""),
    ]
    for title, tgt, cnd, cnt in narrow_cases:
        ver = SimpleNamespace(target_groups_text=tgt, conditions_text=cnd, content_text=cnt)
        eff = effective_matching_rule(legacy_base, title, ver)
        res = DeterministicRuleEngine.evaluate_measure(rule_json=eff, approval_state="APPROVED", family_facts=facts)
        assert res["eligibility_status"] == "NOT_MATCHED", f"{title} 不应命中无此特征且有儿子的家庭"

    # 即使误带“计生二女户/独女户”标签，家里有儿子时规则引擎也必须确定性判 NOT_MATCHED
    poisoned_facts = {
        **facts,
        "members": [{**m, "special_tags": ["计生二女户/独女户"]} for m in facts["members"]],
    }
    ver_ernv = SimpleNamespace(target_groups_text="所有农户", conditions_text="农村已扎二女户", content_text="")
    eff_ernv = effective_matching_rule(legacy_base, "农村已扎二女户家庭新型农村社会养老保险补助金", ver_ernv)
    assert DeterministicRuleEngine.evaluate_measure(
        rule_json=eff_ernv, approval_state="APPROVED", family_facts=poisoned_facts
    )["eligibility_status"] == "NOT_MATCHED"

    # 明确瘫痪卧床失能的68岁老人可命中失能老人政策
    incap_facts = {
        "region": "定南县",
        "has_medical_need": True,
        "members": [{"role_name": "王老（户主）", "age": 68, "health_tags": ["瘫痪"], "special_tags": ["失能/半失能"]}],
    }
    ver_sn = SimpleNamespace(target_groups_text="有需求的经济困难失能、部分失能老年人", conditions_text="60岁以上失能老年人", content_text="")
    eff_sn = effective_matching_rule(legacy_base, "经济困难失能老年人居家养老上门服务", ver_sn)
    assert DeterministicRuleEngine.evaluate_measure(
        rule_json=eff_sn, approval_state="APPROVED", family_facts=incap_facts
    )["eligibility_status"] == "MATCHED_CONDITIONS"

    # 2. 中职助学金（一、二、三年级）不得误判为小学；普通高中助学金（不包括中职）不得误判为中职
    assert extract_policy_education_stages(
        "国家助学金",
        "所有农户",
        "全日制中等职业学校在籍在校一、二、三年级学生中符合资助条件的家庭经济困难学生",
        "其他教育帮扶",
    ) == ["中职"]
    assert extract_policy_education_stages(
        "国家助学金",
        "所有农户",
        "资助对象：在全日制普通高中学校（含民办）在籍在校学生(不包括复读生和已享受中职国家助学金的综合高中学生)。",
        "其他教育帮扶",
    ) == ["高中"]
    assert extract_policy_education_stages("农村独生子女一家，二女户家庭中考加分", "所有农户", "") == ["初中"]
    assert extract_policy_education_stages("高考入学政府资助", "所有农户", "当年考取全日制普通高等院校新生") == ["本专科", "高职"]
    assert "失能/半失能" not in extract_policy_special_tags(
        "特困人员照料护理补贴—二类区域", "二类区域失能、部分失能、全自理特困人员", ""
    )

    # 3. 统揽方案/操作细则/供水工程建设/企业招用岗位补贴角色拦截
    assert classify_policy_role("江西省2026年民生实事安排方案（赣府发〔2026〕4号）") == "REFERENCE_POLICY"
    assert classify_policy_role("雨露计划补助操作细则（赣农字〔2025〕71号）") == "REFERENCE_POLICY"
    assert classify_policy_role("农村供水工程规范化建设与维养") == "NON_SUBSTANTIVE_ADMIN"
    assert classify_policy_role("园区企业帮扶对象岗位补贴", "防止返贫致贫对象", "园区企业招用岗位补贴") == "EMPLOYER_SIDE"


def test_no_false_medical_or_water_need_and_dev_beneficiary_drop():
    """纯因残/纯教育刚性支出不得误判为医疗需求；安全饮水后附‘饮水问题佐证’不得翻转为饮水隐患；开发式无劳动力受益人必须清零。"""
    from app.domain.matching.policy_guards import filter_development_beneficiaries

    pure_disability = (
        "江西省南昌市南昌经济技术开发区\n"
        "一、家庭基本情况：2人。邓帮照，户主，66岁，健康，弱劳动力；江秉桃，配偶，67岁，一级听力残疾，弱劳动力。\n"
        "二、三保障：住房安全，自来水，不存在饮水安全问题。\n"
        "三、家庭收入和刚性支出：家庭年收入76308元，5.刚性支出：总金额200.00元，其中：残疾人康复200元。\n"
        "致贫原因：因残。"
    )
    f_dis, _, _ = admit_household_facts([pure_disability])
    assert not f_dis.get("has_medical_need")
    assert f_dis.get("has_water_need") is False

    pure_edu_and_water_caption = (
        "江西省萍乡市芦溪县\n"
        "一、家庭基本情况：2人。张某，户主，45岁，健康，普通劳动力；张小，之子，12岁，健康，在读小学。\n"
        "二、三保障：4.安全饮水：饮水取水方式为：自来水，不存在饮水安全问题。\n"
        "饮水问题佐证（2）\n"
        "三、家庭收支：5.刚性支出：总金额2200.00元，其中：教育2200.00元。\n"
    )
    f_edu, _, _ = admit_household_facts([pure_edu_and_water_caption])
    assert not f_edu.get("has_medical_need")
    assert f_edu.get("has_water_need") is False

    # 若开发式政策初筛仅命中未成年在校生或高龄无劳动力，filter_development_beneficiaries 必须返回空列表（不再回退保留未成年学生）
    minors = [
        {"member_ref_id": "P1", "role_name": "熊可欣（之孙女）", "age": 15, "is_student": True, "labor_capacity": "无劳动力"},
        {"member_ref_id": "P2", "role_name": "熊谟聪（之孙子）", "age": 16, "is_student": True, "labor_capacity": "普通劳动力"},
        {"member_ref_id": "P3", "role_name": "熊焕银（户主）", "age": 72, "labor_capacity": ""},
    ]
    bens = [{"member_ref_id": m["member_ref_id"], "role_name": m["role_name"]} for m in minors]
    assert filter_development_beneficiaries(bens, minors, "就业技能培训补贴") == []


def test_default_monitor_identity_matches_internally_but_hidden_in_outputs():
    """系统内部默认困难户按监测口径匹配，但输入未提及或未隐含监测对象时，回答/归因/理由中均不得写出该默认身份。"""
    from app.domain.matching.attribution import (
        _enforce_labor_attribution_guard,
        build_attribution_messages,
        build_deterministic_attribution,
    )
    from app.domain.matching.policy_guards import resolve_household_aid_context

    # 1. 输入未提及监测对象，仅陈述属地与患病事实
    raw_no_monitor = (
        "江西省南昌市湾里管理局\n"
        "一、家庭基本情况：2人。周某，户主，58岁，健康，普通劳动力；杨某，配偶，56岁，患大病，癌症，无劳动力。\n"
        "二、三保障：住房安全，饮水安全。\n"
        "三、家庭收支：年收入20000元，医疗费用35000元。\n"
        "突出困难：因病。"
    )
    elig_facts, _, _ = admit_household_facts([raw_no_monitor])
    assert "监测对象(防止返贫致贫对象)" not in (elig_facts.get("identities") or [])

    ctx = resolve_household_aid_context(elig_facts, raw_no_monitor)
    assert ctx.is_aid_target is True
    assert ctx.default_monitor_injected is True
    assert "监测对象(防止返贫致贫对象)" in ctx.admitted_identities  # 内部默认仍生效

    # 规则引擎内部仍可命中监测对象政策，但 matched_reasons 不泄露“监测对象(防止返贫致贫对象)”字样
    mon_rule = {
        "schema_version": "1.2",
        "scope": "FAMILY",
        "eligibility": {
            "all": [
                {"op": "REGION_APPLIES", "field": "family.region", "value": ["湾里管理局"]},
                {"op": "IN", "field": "family.identities", "value": ["监测对象(防止返贫致贫对象)"]},
            ]
        },
    }
    eval_res = DeterministicRuleEngine.evaluate_measure(
        rule_json=mon_rule, approval_state="APPROVED", family_facts=ctx.eval_facts
    )
    assert eval_res["eligibility_status"] == "MATCHED_CONDITIONS"
    assert all("监测对象" not in r and "防止返贫致贫对象" not in r for r in eval_res["matched_reasons"])

    # 归因提示词输入、确定性回退与后置护栏均不暴露默认监测身份
    fg = {
        "family_ref_id": "F01",
        "household_facts": {
            **elig_facts,
            "identities": ctx.admitted_identities,
            "display_identities": ctx.explicit_identities,
            "_default_monitor_injected": True,
        },
        "items": [
            {
                "measure_id": "M_MED",
                "measure_title": "医疗救助",
                "category_primary": "健康帮扶",
                "eligibility_status": "MATCHED_CONDITIONS",
                "beneficiaries": [{"role_name": "杨某（配偶）"}],
                "matched_reasons": ["符合帮扶政策适用范围", "存在患病就医/医疗保障需求"],
            }
        ],
        "policy_leads": [],
        "pending_questions": [],
    }
    msgs = build_attribution_messages(fg)
    assert "监测对象" not in msgs[1]["content"]
    det = build_deterministic_attribution(fg)
    assert "监测对象" not in det and "防止返贫致贫对象" not in det
    assert "该户位于湾里管理局" in det

    # 即使大模型在回复中误写系统默认监测身份，后置护栏也能清洗掉
    leaked_llm = (
        "该户为湾里管理局监测对象(防止返贫致贫对象)，共2人，核心困难因病，综合研判匹配以下健康帮扶等帮扶政策，因人施策如下：\n"
        "【健康帮扶】\n"
        "杨某（配偶）：患大病，匹配医疗救助，减轻医疗费用负担。"
    )
    guarded = _enforce_labor_attribution_guard(leaked_llm, fg["household_facts"], fg)
    assert "监测对象" not in guarded and "防止返贫致贫对象" not in guarded

    # 2. 若输入原文明确提及或隐含（如“边缘易致贫户”/“低保户”），则正常保留展示
    raw_explicit = (
        "江西省南昌市湾里管理局\n"
        "本户为边缘易致贫户，2人。周某，户主，58岁；杨某，配偶，56岁，患大病。"
    )
    elig_exp, _, _ = admit_household_facts([raw_explicit])
    ctx_exp = resolve_household_aid_context(elig_exp, raw_explicit)
    assert ctx_exp.default_monitor_injected is False
    assert "监测对象(防止返贫致贫对象)" in ctx_exp.explicit_identities
    fg_exp = {
        **fg,
        "household_facts": {
            **elig_exp,
            "identities": ctx_exp.admitted_identities,
            "display_identities": ctx_exp.explicit_identities,
        },
    }
    det_exp = build_deterministic_attribution(fg_exp)
    assert "监测对象" in det_exp


def test_pending_verification_calibration_single_member_and_rich_summary():
    """验证待核验对象校准：同待遇族已有成员享受则剔除冗余待核验；个人级精准定位具体成员并说明单人符合即可享受；高信息量摘要同步归因。"""
    from app.domain.matching.attribution import build_deterministic_attribution
    from app.domain.matching.policy_guards import calibrate_pending_verification_leads

    members = [
        {"member_ref_id": "P1", "role_name": "张父（户主）", "age": 70, "labor_capacity": "无劳动力"},
        {"member_ref_id": "P2", "role_name": "张子（之子）", "age": 35, "labor_capacity": "普通劳动力", "work_location": "省外"},
        {"member_ref_id": "P3", "role_name": "张媳（之儿媳）", "age": 33, "labor_capacity": "弱劳动力或半劳动力"},
        {"member_ref_id": "P4", "role_name": "张孙（之孙）", "age": 10, "is_student": True, "education_stages": ["小学"], "labor_capacity": "无劳动力"},
    ]
    items_dto = [
        {
            "measure_id": "M_ALREADY_MIG",
            "measure_title": "外出务工交通补贴标准",
            "category_primary": "就业帮扶",
            "eligibility_status": "MATCHED_CONDITIONS",
            "beneficiaries": [{"member_ref_id": "P2", "role_name": "张子（之子）"}],
        }
    ]
    policy_leads = [
        # 1. 同待遇族（跨省务工交通补贴）已有 P2 满足并享受 -> 必须剔除冗余待核验
        {
            "measure_id": "M_DUP_MIG",
            "measure_title": "跨省务工一次性交通补助",
            "category_primary": "就业帮扶",
            "eligibility_status": "PENDING_FACTS",
            "beneficiaries": [{"member_ref_id": "P3", "role_name": "张媳（之儿媳）"}],
            "missing_fields": ["是否在省外稳定务工满3个月"],
            "matched_reasons": ["属地符合"],
            "amount_display": "500元/年",
            "_conditions_text": "省外稳定务工满3个月以上",
        },
        # 2. 个人级技能培训待核验（初筛 beneficiaries 为空）-> 自动锁定 P2/P3 劳动力成员（排除70岁无劳动力与10岁小学生），提示任一符合即享
        {
            "measure_id": "M_SKILL",
            "measure_title": "就业技能培训补贴",
            "category_primary": "就业帮扶",
            "eligibility_status": "PENDING_FACTS",
            "beneficiaries": [],
            "missing_fields": ["是否参加政府补贴性职业技能培训并取得合格证书"],
            "matched_reasons": ["符合帮扶政策适用范围", "劳动能力匹配（普通劳动力）"],
            "amount_display": "最高1800元/次",
            "_conditions_text": "参加定点机构职业技能培训并取得证书后按标准给予补贴",
        },
        # 3. 个人级寄宿生补助 -> 自动锁定唯一在校生 P4，提示该成员核验符合即可享受无需核验整户
        {
            "measure_id": "M_BOARD",
            "measure_title": "义务教育阶段寄宿生生活补助",
            "category_primary": "义务教育保障",
            "eligibility_status": "PENDING_FACTS",
            "beneficiaries": [],
            "missing_fields": ["在校寄宿"],
            "matched_reasons": ["就读学段匹配（小学）"],
            "amount_display": "1250元/年",
            "_conditions_text": "义务教育阶段家庭经济困难寄宿生",
        },
        # 4. 户级危房改造待核验 -> 保留整户（户级统一条件）
        {
            "measure_id": "M_HOUSE",
            "measure_title": "农村危房改造补助",
            "category_primary": "住房安全保障",
            "eligibility_status": "PENDING_FACTS",
            "beneficiaries": [],
            "missing_fields": ["正式危房鉴定等级（C/D级）"],
            "matched_reasons": ["属地符合"],
            "amount_display": "按鉴定等级核定",
            "_conditions_text": "唯一住房经鉴定为C级或D级危房",
        },
    ]

    cal = calibrate_pending_verification_leads(
        items_dto=items_dto, policy_leads=policy_leads, members=members
    )
    by_id = {x["measure_id"]: x for x in cal}
    # 1. 同待遇族已享的冗余待核验已剔除
    assert "M_DUP_MIG" not in by_id

    # 2. 技能培训仅指向 P2/P3，不指向整户/老人/小学生，且包含单人符合即享提示与参考标准
    skill = by_id["M_SKILL"]
    assert skill["verification_scope"] == "PERSON"
    assert {b["role_name"] for b in skill["beneficiaries"]} == {"张子（之子）", "张媳（之儿媳）"}
    assert "户内任一成员符合即可享受，无需整户逐一核验" in skill["verification_summary"]
    assert "最高1800元/次" in skill["verification_summary"]
    assert "已具备前提：" in skill["verification_summary"]

    # 3. 寄宿补助仅指向 P4（张孙），不指向整户
    board = by_id["M_BOARD"]
    assert board["verification_scope"] == "PERSON"
    assert [b["role_name"] for b in board["beneficiaries"]] == ["张孙（之孙）"]
    assert "该成员核验符合即可享受，无需核验整户" in board["verification_summary"]
    assert "1250元/年" in board["verification_summary"]

    # 4. 危房改造为户级条件
    house = by_id["M_HOUSE"]
    assert house["verification_scope"] == "FAMILY"
    assert house["beneficiaries"] == []
    assert "核验对象：整户（户级统一条件）" in house["verification_summary"]

    # 5. 无合理候选成员的个人级待核验（如无残疾人的家庭遇到残疾人补贴待核验）直接舍弃
    no_dis = calibrate_pending_verification_leads(
        items_dto=[],
        policy_leads=[{
            "measure_id": "M_DIS",
            "measure_title": "困难残疾人生活补贴",
            "category_primary": "综合保障",
            "eligibility_status": "PENDING_FACTS",
            "beneficiaries": [],
            "missing_fields": ["残疾人证及等级"],
            "matched_reasons": [],
            "amount_display": "100元/月",
        }],
        members=members,
    )
    assert no_dis == []

    # 6. 归因文本【待核实事项】展示校准后的成员对象而非笼统“整户：需核验”
    det = build_deterministic_attribution({
        "household_facts": {"region": "莲花县", "members": members, "display_identities": [], "_default_monitor_injected": True},
        "items": items_dto,
        "policy_leads": cal,
        "pending_questions": ["在校寄宿"],
    })
    assert "【待核实事项】" in det
    assert "张孙（之孙）（该成员核验符合即可享受，无需核验整户）" in det
    assert "整户：需核验" not in det
