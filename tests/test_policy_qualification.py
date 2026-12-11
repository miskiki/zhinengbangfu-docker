from datetime import date
from pathlib import Path
import asyncio
from types import SimpleNamespace
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.domain.conversation.fact_admission import admit_household_facts
from app.domain.matching.retriever import HybridPolicyRetriever
from app.domain.matching.regions import region_verdict
from app.domain.matching.rule_engine import DeterministicRuleEngine
from app.domain.policy.amounts import format_policy_amount
from app.domain.policy.parser import HeterogeneousPolicyParser
from app.domain.policy.qualification_rules import effective_matching_rule
from app.domain.policy.rule_builder import AutoRuleBuilder
from app.domain.policy.validity import policy_is_effective


def compile_rule(name, conditions, content="", target="所有农户", category="健康帮扶"):
    return AutoRuleBuilder.build_rule_dsl(
        business_data={
            "policy_name": name, "target_group": target, "category_1": category,
            "applicable_region": "江西省全省", "eligibility_condition": conditions,
            "policy_content": content, "labor_age_range": "0-110",
        },
        source_ref_id="SRC_TEST",
    )


def decide(rule, *members, **facts):
    return DeterministicRuleEngine.evaluate_measure(
        rule_json=rule, approval_state="APPROVED",
        family_facts={"members": list(members), **facts},
    )


def test_batch_and_dialogue_use_member_facts_and_uniform_medical_count():
    from app.domain.matching.recommender_service import BatchFamilyInput, _build_batch_family_facts

    text = ("全家2人\n户主45岁，普通劳动力，已参加城乡居民养老保险，已参加职工医保，确诊右股骨远端骨巨细胞瘤。\n"
            "儿子12岁，小学在读，住宿费开支0元，周一到周五住学校宿舍，准备申请补助。\n"
            "2人已参加城乡居民医疗保险（含职工医保），0人未参加城乡居民医疗保险。")
    raw, _, _ = admit_household_facts([text])
    payload = BatchFamilyInput(raw_text=text, members=[{"role_name": "甲（户主）"}, {"role_name": "乙（儿子）", "is_student": False}])
    _, batch, _, _ = _build_batch_family_facts(payload)
    for result in (raw, batch):
        parent, child = result["members"]
        assert parent["medicare_enrolled"] is True
        assert parent["age"] == 45 and parent["labor_capacity"] == "普通劳动力"
        assert parent["pension_insurance_enrolled"] is True
        assert parent["employee_medicare"] is True and parent["diagnosis"] == "右股骨远端骨巨细胞瘤"
        assert child["medicare_enrolled"] is True and "employee_medicare" not in child
        assert child["boarding_fee"] == 0 and child["boarding"] is True and child["is_student"] is True
    facts, _, _ = admit_household_facts(["户主50岁，未参保，未参加居民医保，大病保险已报销。"])
    person = facts["members"][0]
    assert person["resident_medicare"] is False
    assert not {"pension_insurance_enrolled", "medicare_enrolled", "health_tags"} & person.keys()


def test_member_rules_apply_to_legacy_policy_and_check_same_beneficiary():
    name = "困难残疾人生活补贴"
    source = SimpleNamespace(target_groups_text="一般农户", conditions_text="享受低保的持证残疾人", content_text="")
    legacy = {"schema_version": "1.2", "eligibility": {"all": []}, "scope": "FAMILY"}
    rule = effective_matching_rule(legacy, name, source)
    assert decide(rule, {"disability_certified": True, "receives_dibao": False},
                  {"disability_certified": False, "receives_dibao": True})["verdict"] == "FALSE"
    assert decide(rule, {"disability_certified": True, "receives_dibao": True})["verdict"] == "TRUE"
    facts, _, _ = admit_household_facts(["儿子49岁，原为二级残疾，现已复评为三级残疾，持残疾证。"])
    assert facts["members"][0]["disability_level"] == 3
    assert "重度残疾" not in facts["members"][0].get("special_tags", [])


def test_vague_provincial_source_cannot_replace_local_disability_gate():
    source = SimpleNamespace(target_groups_text="城乡困难残疾人", conditions_text="两项补贴中的生活补贴", content_text="110元")
    rule = effective_matching_rule(
        {"schema_version": "1.2", "scope": "FAMILY", "eligibility": {
            "all": [{"field": "family.identities", "op": "IN", "value": ["残疾人"]}],
        }},
        "困难残疾人生活补贴", source,
    )
    assert decide(rule, {"disability_certified": False}, identities=["残疾人"])["eligibility_status"] == "POLICY_UNVERIFIED"


def test_source_fragments_keep_provenance_and_unique_exclusions():
    from app.domain.policy.source_quality import describe_conditions, source_fragments
    from app.domain.matching.policy_taxonomy import classify_policy_intent_gate

    fragments = source_fragments("享受低保的持证残疾人", "享受低保的持证残疾人。",
                                "享受低保的持证残疾人；具体档次按当地细则核验")
    assert len(fragments) == 2
    assert fragments[0]["sources"] == ["适用对象", "资格条件", "政策内容"]
    rule = compile_rule("困难残疾人生活补贴", "享受低保的持证残疾人")
    indexed = {row["field"]: row for row in describe_conditions(rule, fragments)}
    assert indexed["person.disability_certified"]["source_candidates"] == [fragments[0]]
    assert classify_policy_intent_gate("职业技能鉴定补贴标准", "就业帮扶") is None
    facts, _, _ = admit_household_facts(["户主35岁，普通劳动力。"])
    assert facts["members"][0]["labor_capacity"] == "普通劳动力"


def test_skill_assessment_requires_source_audience_first_assessment_and_certificate():
    name = "职业技能鉴定补贴标准"
    rule = compile_rule(name, "五类人员通过初次职业技能鉴定并取得职业资格证书", category="就业帮扶")
    assert decide(rule, {"skill_subsidy_audience": True})["verdict"] == "UNKNOWN"
    person = {"skill_subsidy_audience": True, "first_skill_assessment": True, "skill_assessment_certificate": True}
    assert decide(rule, person)["verdict"] == "TRUE"
    assert decide(rule, {**person, "skill_assessment_certificate": False})["verdict"] == "FALSE"
    conflict = compile_rule(name, "参加就业技能培训并取得培训合格证书", category="就业帮扶")
    assert decide(conflict, person)["verdict"] != "TRUE"


def test_medical_insurance_and_combined_boarding_policy_preserve_distinctions():
    med = compile_rule("职工基本医疗保险住院待遇", "参加职工基本医疗保险的人员")
    assert decide(med, {"medicare_enrolled": True}, has_medical_need=True)["verdict"] == "UNKNOWN"
    assert decide(med, {"employee_medicare": True}, has_medical_need=True)["verdict"] == "TRUE"
    assert decide(med, {"medicare_enrolled": False}, has_medical_need=True)["verdict"] == "FALSE"
    school = compile_rule("寄宿生和非寄宿生教育补助", "义务教育阶段在籍在校困难学生", category="义务教育保障")
    for status in (True, False):
        assert decide(school, {"age": 10, "is_student": True, "education_stages": ["小学"], "boarding": status})["verdict"] == "TRUE"


def test_household_medicare_count_and_scheme_hints_do_not_admit_unverified_eligibility():
    from app.domain.matching.recommender_service import BatchFamilyInput, _build_batch_family_facts
    text = ("户口人数：3人。户主45岁，外出务工已8年。配偶42岁，在家务农。儿子12岁，小学在读。\n"
            "已参加城乡居民医疗保险（含职工医保）人数：3人。")
    facts, _, questions = admit_household_facts([text])
    assert not questions
    for data in (facts, _build_batch_family_facts(BatchFamilyInput(raw_text=text))[1]):
        assert data["medicare_count"] == {"scope": "basic", "enrolled": 3, "total": 3}
        assert all(m["medicare_enrolled"] is True for m in data["members"])
        assert all("resident_medicare" not in m and "employee_medicare" not in m for m in data["members"])
        assert ["职工医保" in m["medicare_scheme_hint"] for m in data["members"]] == [True, False, False]
        rule = compile_rule("职工基本医疗保险住院待遇", "参加职工基本医疗保险的人员")
        verdict = decide(rule, data["members"][0], has_medical_need=True)
        assert verdict["verdict"] == "UNKNOWN" and "优先核对职工医保" in verdict["missing_fields"][0]


def test_partial_count_uses_only_known_member_status_and_respects_resident_scope():
    prefix = "全家3人。户主45岁，已参加职工医保。配偶42岁。儿子12岁。\n"
    facts, _, _ = admit_household_facts([prefix + "1人已参加城乡居民医疗保险（含职工医保）。"])
    assert [m["medicare_enrolled"] for m in facts["members"]] == [True, False, False]
    facts, _, _ = admit_household_facts([prefix + "2人已参加城乡居民医疗保险（含职工医保）。"])
    assert all("medicare_enrolled" not in m for m in facts["members"][1:])
    facts, _, questions = admit_household_facts([prefix + "0人已参加基本医保。"])
    assert questions and facts["members"][0]["medicare_enrolled"] is True
    assert all("medicare_enrolled" not in m for m in facts["members"][1:])
    facts, _, _ = admit_household_facts([prefix + "0人已参加城乡居民医疗保险。"])
    assert all(m["resident_medicare"] is False and "medicare_enrolled" not in m for m in facts["members"][1:])


def test_missing_income_subsidy_is_not_a_positive_or_negative_dibao_fact():
    rule = {"eligibility": {"all": [{"field": "family.identities", "op": "IN", "value": ["低保对象"]}]}}
    missing, _, _ = admit_household_facts(["户主40岁，家庭年收入8000元。"])
    assert decide(rule, **missing)["verdict"] == "UNKNOWN"
    ambiguous, _, _ = admit_household_facts(["户主40岁，享受低保或特困待遇。"])
    assert decide(rule, **ambiguous)["verdict"] == "UNKNOWN"
    assert "receives_dibao" not in ambiguous["members"][0]
    denied, _, _ = admit_household_facts(["户主40岁。全家均未纳入低保。"])
    assert decide(rule, **denied)["verdict"] == "FALSE"


def test_100_yuan_pension_uses_approved_source_and_same_member_facts():
    from app.domain.matching.recommender_service import BatchFamilyInput, _build_batch_family_facts

    title = "城乡居民基本养老保险代缴（补100元基数）"
    version = SimpleNamespace(
        target_groups_text="低保对象、特困人员、脱贫户和防止返贫致贫对象、重度残疾人等缴费困难群体",
        conditions_text="年满16周岁（不含在校学生）、具有江西省户籍、未参加城镇职工基本养老保险",
        content_text="由县（市、区）政府按100元为基数代缴城乡居民基本养老保险费",
    )
    stored = {"schema_version": "1.2", "scope": "PERSON", "eligibility": {"all": [
        {"field": "person.pension_insurance_enrolled", "op": "EQ", "value": True},
    ]}}
    rule = effective_matching_rule(stored, title, version)
    prefix = "户主49岁，享受低保，江西户籍，非在校生"
    for raw, expected in (
        (prefix + "，未参加职工养老保险，未参加城乡居民养老保险。", "TRUE"),
        (prefix + "，未参加职工养老保险。", "TRUE"),
        (prefix + "，已参加职工基本养老保险。", "FALSE"),
        (prefix + "，已参加职工医保。", "UNKNOWN"),
        (prefix.replace("49", "15") + "，未参加职工养老保险。", "FALSE"),
        (prefix.replace("非在校生", "高中在读") + "，未参加职工养老保险。", "FALSE"),
        (prefix.replace("江西户籍", "非江西户籍") + "，未参加职工养老保险。", "FALSE"),
        (prefix.replace("49", "68") + "，未参加职工养老保险，正在领取城乡居民养老金。", "FALSE"),
        # 68 岁已超过代缴缴费期上限（地方经办口径 16-59 周岁），直接排除而非待核验
        (prefix.replace("49", "68") + "，未参加职工养老保险。", "FALSE"),
        # 59 岁仍在缴费期内、参保状态未知 → 由“缴费阶段”推定可代缴（TRUE）
        (prefix.replace("49", "59") + "，未参加职工养老保险。", "TRUE"),
        (prefix.replace("享受低保", "享受低保或特困待遇") + "，未参加职工养老保险。", "UNKNOWN"),
        ("户主49岁，享受低保，江西户籍，非在校生，已参加职工养老保险；"
         "配偶45岁，不享受低保，不是特困人员，江西户籍，非在校生，未参加职工养老保险。", "UNKNOWN"),
    ):
        admitted, _, _ = admit_household_facts([raw])
        batch = _build_batch_family_facts(BatchFamilyInput(raw_text=raw))[1]
        for facts in (admitted, batch):
            assert decide(rule, **facts)["verdict"] == expected, raw
    assert effective_matching_rule(rule, title, version) == rule


def test_legacy_maternity_uses_source_instead_of_generic_medical_demand():
    old = {"scope": "FAMILY", "schema_version": "1.1", "eligibility": {"all": [
        {"op": "REGION_APPLIES", "field": "family.region", "value": ["江西省"]},
        {"op": "EQ", "field": "family.has_medical_need", "value": True},
    ]}}
    version = SimpleNamespace(
        target_groups_text="所有农户",
        conditions_text="未进行过地中海贫血基因检测妊娠20周以内的孕妇",
        content_text="免费项目：地中海贫血基因检测",
    )
    rule = effective_matching_rule(old, "民生实事", version)
    assert decide(rule, {"age": 86, "pregnant": False}, has_medical_need=True)["verdict"] == "FALSE"
    evidence = {"pregnant": True, "gestational_weeks": 20, "thalassemia_tested": False}
    assert decide(rule, evidence)["verdict"] == "TRUE"
    assert decide(rule, {**evidence, "gestational_weeks": 21})["verdict"] == "FALSE"
    assert decide(rule, {**evidence, "thalassemia_tested": True})["verdict"] == "FALSE"
    assert decide(rule, {"pregnant": True, "gestational_weeks": 20})["verdict"] == "UNKNOWN"


@pytest.mark.parametrize("member,expected", [
    ({"age": 86}, "FALSE"),
    ({"newborn": True, "birth_age_hours": 47, "discharged": False, "hearing_screen_result": "PASSED"}, "FALSE"),
    ({"newborn": True, "birth_age_hours": 48, "discharged": False}, "TRUE"),
    ({"birth_age_hours": 42 * 24, "discharged": True, "hearing_screen_result": "MISSED"}, "TRUE"),
    ({"birth_age_hours": 43 * 24, "discharged": True, "hearing_screen_result": "FAILED"}, "FALSE"),
])
def test_hearing_screening_initial_and_repeat_boundaries(member, expected):
    rule = compile_rule(
        "免费新生儿听力筛查", "新生儿",
        "新生儿出生后48小时-出院前。出生后48小时-出院前未通过者及漏筛者于42天内免费进行双耳复筛。",
    )
    assert decide(rule, member)["verdict"] == expected


def test_eligibility_exclusion_cannot_borrow_member_evidence():
    rule = {"scope": "PERSON", "eligibility": {"any": [
        {"op": "GTE", "field": "person.age", "min": 60},
        {"op": "IN", "field": "person.special_tags", "value": ["返乡农民工"]},
    ]}, "exclusions": {"all": [{"op": "EQ", "field": "person.is_student", "value": True}]}}
    members = [
        {"member_ref_id": "a", "age": 69, "is_student": False},
        {"member_ref_id": "b", "age": 68, "is_student": False},
        {"member_ref_id": "c", "age": 20, "is_student": True},
    ]
    matched = decide(rule, *members, special_tags=["返乡农民工"])
    assert [b["member_ref_id"] for b in matched["beneficiaries"]] == ["a", "b"]
    assert decide(rule, {"age": 64, "is_student": True})["verdict"] == "FALSE"
    assert decide(rule, {"age": 64})["verdict"] == "UNKNOWN"


def test_entrepreneurship_alternatives_operation_and_boarding():
    startup = compile_rule(
        "一次性创业补贴", "在江西省首次创办小微企业，注册后正常运营1年以上",
        target="离校2年内高校毕业生、就业困难人员、返乡农民工", category="就业帮扶",
    )
    returning = {"special_tags": ["返乡农民工"], "business_operation_months": 12,
                 "first_business": True, "business_in_province": True}
    assert decide(startup, returning)["verdict"] == "TRUE"
    assert decide(startup, {**returning, "business_operation_months": 11})["verdict"] == "FALSE"
    school = compile_rule(
        "困难学生补助", "义务教育阶段在籍在校非寄宿的家庭经济困难学生", category="义务教育保障",
    )
    pupil = {"is_student": True, "education_stages": ["初中"]}
    assert decide(school, {**pupil, "boarding": True})["verdict"] == "FALSE"
    assert decide(school, {**pupil, "boarding": False})["verdict"] == "TRUE"
    assert decide(school, pupil)["verdict"] == "UNKNOWN"


def test_household_address_and_province_default_consumed_by_rules():
    for text, expected in [
        ("广丰区，家庭共2人", "广丰区"),
        ("地址：弋阳县；家庭共2人", "弋阳县"),
        ("居住在上饶市广丰区，儿子在南昌市住院", "广丰区"),
        ("现居福建省，家庭共2人", "福建省"),
    ]:
        assert admit_household_facts([text])[0]["region"] == expected
    rule = {"eligibility": {"all": [{"op": "REGION_APPLIES", "field": "family.region", "value": ["江西省"]}]}}
    assert decide(rule)["verdict"] == "TRUE"
    assert decide(rule, region="福建省")["verdict"] == "FALSE"
    assert region_verdict("江西省", ["洞头乡"], family_town="洞头乡", issue_region="会昌县") == "UNKNOWN"
    assert region_verdict("赣州市", ["洞头乡"], family_town="洞头乡", issue_region="会昌县") == "UNKNOWN"


def test_validity_and_amount():
    assert policy_is_effective("2026年1月1日", "2026-11-20", date(2026, 11, 20))
    assert not policy_is_effective("2026年1月1日", "2026-11-19", date(2026, 11, 20))
    assert not policy_is_effective("2026-11-21", "长期有效", date(2026, 11, 20))
    assert format_policy_amount({"standard_value": 500, "unit": "亩"}) == "500元/亩"
    assert format_policy_amount({"standard_value": "60%", "unit": "元"}) == "60%"


def test_unstructured_eligibility_is_not_truncated():
    tail = "免费新生儿疾病筛查，适用对象为新生儿。"
    raw = "政策措施" + "说明文字" * 300 + tail
    item = HeterogeneousPolicyParser._parse_unstructured_blocks(
        full_text=raw, file_name="政策.txt", file_id="file", extraction_method="TEXT_SECTION_PARSER",
    )["items"][0]
    assert tail in str(item)
    assert decide(item["rule"], {"age": 86}, has_medical_need=True)["verdict"] == "FALSE"


def test_qualified_core_retrieval_is_independent_of_semantic_limit():
    rows = []
    for i in range(32):
        name = f"措施{i}资格核验"
        version = SimpleNamespace(
            version_id=f"V{i}", region_text="莲花县", applicable_regions=["莲花县"],
            valid_from=None, valid_to="2000-12-31" if i == 31 else None,
            target_groups_text="", conditions_text="", content_text="", dimension_tags={},
            keyword_terms="查询" if i < 30 else "",
        )
        policy = SimpleNamespace(
            measure_id=f"M{i}", canonical_name=name, category_1=f"类别{i}",
            category_2="", category_3="", policy_attribute="倾斜",
        )
        compiled = {"schema_version": "1.2", "eligibility": {"all": [
            {"field": "family.identities", "op": "IN", "value": ["低保对象" if i >= 30 else "特困人员"]}
        ]}}
        rows.append((version, policy, SimpleNamespace(rule_json=compiled, status="APPROVED")))
    snapshot = {"rows": rows, "chunk_by_ver": {}, "src_by_ver": {}}
    facts = {"region": "莲花县", "identities": ["低保对象"]}
    candidates, _ = asyncio.run(HybridPolicyRetriever.retrieve_candidates(
        None, family_facts=facts, raw_query_text="查询", snapshot=snapshot, allow_online_rerank=False,
    ))
    ids = {item["pmv"].version_id for item in candidates}
    assert "V30" in ids
    assert "V31" not in ids


def test_housing_disaster_and_medical_specific_conditions():
    housing = compile_rule(
        "农村危房改造补助标准", "农村低收入群体的唯一住房为C,D级危房，或是无房户",
        category="住房安全保障",
    )
    assert decide(housing, housing_units=2, housing_hazard_grade="D", housing_aid_audience=True)["verdict"] == "FALSE"
    assert decide(housing, housing_units=0, housing_aid_audience=True)["verdict"] == "TRUE"
    disaster = compile_rule("住房恢复重建", "用于帮助因灾住房倒塌的受灾群众", category="因灾救助")
    assert decide(disaster, disaster_housing_damage=False)["verdict"] == "FALSE"
    assert decide(disaster, disaster_housing_damage=True)["verdict"] == "TRUE"

    medical = compile_rule(
        "医疗倾斜救助", "规范转诊且在省内就医，经基本医保、大病保险、医疗救助后，"
        "个人自付年度累计超过上年度城乡居民人均可支配收入50%以上的部分",
    )
    applicant = {"formal_referral": True, "in_province_care": True,
                 "triple_medical_settlement": True, "local_income_self_pay_ratio": 0.51}
    assert decide(medical, applicant, has_medical_need=True)["verdict"] == "TRUE"
    assert decide(medical, {**applicant, "formal_referral": False}, has_medical_need=True)["verdict"] == "FALSE"

def test_staged_rules_preserve_active_version_until_individual_review(monkeypatch):
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.api.v1.endpoints import approve_all_review_items, get_policy_measure_detail, update_review_item
    from app.infrastructure.db.models import (
        Base, PolicyFile, PolicyMeasure, PolicyMeasureSource, PolicyMeasureVersion,
        PolicyRuleVersion, PolicySourceRef,
    )
    from app.infrastructure.db.session import SyncToAsyncSessionAdapter
    from app.schemas.dto import ReviewUpdateRequest
    from scripts import recompile_rules

    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(recompile_rules, "AsyncSessionLocal", lambda: SyncToAsyncSessionAdapter(factory()))

    async def check():
        async with SyncToAsyncSessionAdapter(factory()) as db:
            db.add(PolicyFile(file_id="f", sha256="x", name="政策.xlsx", mime="text/plain",
                              object_key="政策.xlsx", size=1, file_role="PRIMARY"))
            db.add(PolicyMeasure(measure_id="m", canonical_name="免费新生儿疾病筛查",
                                 category_1="健康帮扶", policy_attribute="普惠"))
            db.add(PolicyMeasureVersion(version_id="old", measure_id="m", region_text="江西省",
                                        conditions_text="新生儿", content_text="免费新生儿疾病筛查"))
            db.add(PolicySourceRef(source_ref_id="s", file_id="f", locator_json={},
                                   natural_summary="第1条", extraction_method="STRUCTURED_EXCEL"))
            db.add(PolicyMeasureSource(version_id="old", source_ref_id="s"))
            db.add(PolicyRuleVersion(rule_version_id="r", version_id="old", status="APPROVED", rule_json={
                "scope": "FAMILY", "eligibility": {"all": [
                    {"op": "EQ", "field": "family.has_medical_need", "value": True},
                ]},
            }))
            await db.commit()

        preview = await recompile_rules.recompile_all_published_rules()
        assert preview["counts"] == {"changed": 1}
        staged = await recompile_rules.recompile_all_published_rules(stage=True, category="健康帮扶")
        assert staged["counts"]["staged"] == 1
        assert "staged" not in (await recompile_rules.recompile_all_published_rules(stage=True))["counts"]

        async with SyncToAsyncSessionAdapter(factory()) as db:
            draft = (await db.execute(select(PolicyMeasureVersion).where(
                PolicyMeasureVersion.status == "DRAFT"
            ))).scalars().one()
            rule = (await db.execute(select(PolicyRuleVersion).where(
                PolicyRuleVersion.version_id == draft.version_id
            ))).scalars().one()
            assert (await approve_all_review_items(db))["approved_count"] == 0
            assert rule.status == "PENDING_REVIEW"
            await update_review_item(draft.version_id, ReviewUpdateRequest(
                rule_version_id=rule.rule_version_id, action="APPROVE_PUBLISH",
                conditions_text="适用对象为江西省新生儿",
            ), db)
            old = await get_policy_measure_detail(
                "m", match_task_id=None, family_ref_id=None, policy_version_id="old", db=db,
            )
            active = await get_policy_measure_detail(
                "m", match_task_id=None, family_ref_id=None, policy_version_id=None, db=db,
            )
            assert old["version_id"] == "old" and old["status"] == "SUPERSEDED"
            assert active["version_id"] == draft.version_id and active["status"] == "PUBLISHED"
            assert active["rule_approval_state"] == "APPROVED"
            assert active["source_preview"]["extraction_method"] == "STRUCTURED_EXCEL"
            await update_review_item("old", ReviewUpdateRequest(
                rule_version_id="r", action="APPROVE_PUBLISH",
            ), db)
            restored = await get_policy_measure_detail(
                "m", match_task_id=None, family_ref_id=None, policy_version_id=None, db=db,
            )
            assert restored["version_id"] == "old" and restored["status"] == "PUBLISHED"
        assert (await recompile_rules.recompile_all_published_rules(stage=True))["counts"]["existing_revision"] == 1

    try:
        asyncio.run(check())
    finally:
        engine.dispose()


def test_screening_title_age_locks_both_new_and_legacy_rules():
    title = "结直肠癌筛查（40-65岁）"
    conditions = "免费筛查；对发现的癌前病变及早期患者随访并指导规范化诊断治疗"
    legacy = {"scope": "FAMILY", "schema_version": "1.1", "eligibility": {"all": [
        {"op": "REGION_APPLIES", "field": "family.region", "value": ["江西省"]},
        {"op": "EQ", "field": "family.has_medical_need", "value": True},
    ]}}
    version = SimpleNamespace(conditions_text=conditions, target_groups_text="所有农户", content_text=conditions)
    for rule in (compile_rule(title, conditions), effective_matching_rule(legacy, title, version)):
        assert decide(rule, {"age": 39}, has_medical_need=True)["verdict"] == "FALSE"
        assert decide(rule, {"age": 40})["verdict"] == "TRUE"
        assert decide(rule, {"age": 65})["verdict"] == "TRUE"
        assert decide(rule, {"age": 66}, has_medical_need=True)["verdict"] == "FALSE"
        assert decide(rule, {"age": 86}, has_medical_need=True)["verdict"] == "FALSE"
        assert decide(rule, {"role_name": "成员"})["verdict"] == "UNKNOWN"


def test_observed_policy_gates_use_the_correct_beneficiary_and_duration():
    from app.domain.matching.recommender_service import BatchFamilyInput, _build_batch_family_facts

    work = compile_rule("省外、务工交通补贴标准", "脱贫劳动力（含监测对象）稳定就业满3个月以上",
                        content="本人实际已在省外稳定务工满3个月", category="就业帮扶")
    for clause, expected in (
        ("已在省外务工1个月", "FALSE"),
        ("已在省外务工3个月", "TRUE"),
        ("已在省外务工", "UNKNOWN"),
        ("准备到省外务工3个月", "UNKNOWN"),
        ("尚未在省外务工", "FALSE"),
    ):
        raw = f"户主49岁，{clause}。"
        for facts in (admit_household_facts([raw])[0], _build_batch_family_facts(BatchFamilyInput(raw_text=raw))[1]):
            assert decide(work, **facts)["verdict"] == expected

    old = {"scope": "PERSON", "eligibility": {"all": [
        {"field": "family.identities", "op": "IN", "value": ["低保对象"]},
        {"field": "person.age", "op": "GTE", "min": 60},
    ]}}
    raw = "全家2人。户主68岁。儿子49岁，享受低保。"
    for facts in (admit_household_facts([raw])[0], _build_batch_family_facts(BatchFamilyInput(raw_text=raw))[1]):
        assert decide(old, **facts)["verdict"] != "TRUE"

    pension = compile_rule(
        "城乡居民基本养老保险代缴（补100元基数）",
        "年满16周岁（不含在校学生）、具有江西省户籍、未参加城镇职工基本养老保险",
        target="低保对象、脱贫户和防止返贫致贫对象",
    )
    # 代缴属缴费端，地方经办口径 16-59 周岁；60 岁及以上应走待遇，不再代缴。
    facts, _, _ = admit_household_facts([
        "本户为监测对象。户主59岁，非在校学生，江西户籍，未参加职工养老保险，正在缴纳城乡居民基本养老保险。"
    ])
    assert decide(pension, **facts)["verdict"] == "TRUE"
    over_age, _, _ = admit_household_facts([
        "本户为监测对象。户主68岁，非在校学生，江西户籍，未参加职工养老保险，正在缴纳城乡居民基本养老保险。"
    ])
    assert decide(pension, **over_age)["verdict"] == "FALSE"

    skill = compile_rule("职业技能鉴定补贴", "取得职业技能等级证书；其他对象限制原文未说明",
                         target="通过初次职业技能鉴定并取得相应证书者", category="就业帮扶")
    assert decide(skill, {"first_skill_assessment": True, "skill_assessment_certificate": True})[
        "eligibility_status"
    ] == "POLICY_UNVERIFIED"


def test_inferred_education_stage_does_not_establish_eligibility():
    rule = compile_rule("高中学生资助", "高中在校学生", category="普通高中教育")
    facts, _, _ = admit_household_facts(["儿子17岁，是一名在校学生。"])
    assert decide(rule, **facts)["verdict"] == "UNKNOWN"
    facts, _, _ = admit_household_facts(["儿子17岁，正在读高中。", "补充：儿子已毕业。"])
    assert "education_stages" not in facts["members"][0]
    assert decide(rule, **facts)["verdict"] == "FALSE"


def test_shared_hukou_requires_register_evidence_and_preserves_conflicts():
    from app.domain.matching.recommender_service import BatchFamilyInput, _build_batch_family_facts
    rule = {"scope": "PERSON", "eligibility": {"all": [
        {"field": "person.jiangxi_hukou", "op": "EQ", "value": True},
    ]}}
    for raw, expected in (
        ("住在婺源县。户主50岁。儿子25岁。", "UNKNOWN"),
        ("户主50岁，户籍在婺源县。儿子25岁。", "UNKNOWN"),
        ("全家在同一个户口本上。户主50岁，户籍在婺源县。儿子25岁。", "TRUE"),
        ("户口簿登记地址：上饶市婺源县。户主50岁。儿子25岁。", "TRUE"),
        ("全家在同一户口簿。户主50岁，江西户籍。儿子25岁，户籍在广东省。女儿20岁。", "UNKNOWN"),
    ):
        admitted, _, questions = admit_household_facts([raw])
        batch = _build_batch_family_facts(BatchFamilyInput(raw_text=raw, region="江西省上饶市婺源县"))[1]
        for facts in (admitted, batch):
            assert decide(rule, facts["members"][-1], household_jiangxi_hukou=facts.get("household_jiangxi_hukou"))[
                "verdict"
            ] == expected, raw
        if "广东省" in raw:
            assert questions and admitted["members"][1]["jiangxi_hukou"] is False
    assert "region" not in admit_household_facts(["户主50岁，户籍在婺源县。儿子25岁。"])[0]


def test_unemployed_members_do_not_get_inferred_employee_medicare():
    from app.domain.matching.recommender_service import BatchFamilyInput, _build_batch_family_facts
    history = ["全家2人。户主45岁，长期在外务工。配偶43岁，已参加职工医保。"
               "2人已参加基本医保。", "户主目前未就业。"]
    direct = admit_household_facts(history)[0]
    structured = _build_batch_family_facts(BatchFamilyInput(
        raw_text=history[0],
        members=[{"role_name": "户主", "desc": "未就业"}, {"role_name": "配偶", "desc": "未就业"}],
    ))[1]
    for result in (direct, structured):
        person, spouse = result["members"]
        assert person["currently_unemployed"] is True
        assert "employee_medicare" not in person
        assert "优先核对居民医保" in person["medicare_scheme_hint"]
        assert spouse["employee_medicare"] is True


def test_jiangxi_profile_shared_register_uses_household_region_before_matching():
    from app.domain.matching.recommender_service import BatchFamilyInput, _build_batch_family_facts

    raw = "全家都在一个户口里。户主43岁。儿子19岁。"
    batch = _build_batch_family_facts(BatchFamilyInput(region="江西省上饶市婺源县", raw_text=raw))[1]
    dialogue, _, _ = admit_household_facts(["江西省上饶市婺源县。" + raw])
    for facts in (batch, dialogue):
        assert facts["household_jiangxi_hukou"] is True
    facts = _build_batch_family_facts(BatchFamilyInput(
        region="江西省上饶市婺源县", raw_text=raw + "儿子户籍在广东省。",
    ))[1]
    assert facts["members"][1]["jiangxi_hukou"] is False
    assert facts["household_jiangxi_hukou"] is not True


def test_recommendation_does_not_ask_about_disability_without_a_relevant_signal(monkeypatch):
    from app.domain.matching.recommender_service import evaluate_family_recommendations

    certificate = {"field": "person.disability_certified", "op": "EQ", "value": True}
    student = {"field": "person.is_student", "op": "EQ", "value": True}
    low_income = {"field": "person.receives_dibao", "op": "EQ", "value": True}
    rule = {"scope": "PERSON", "eligibility": {"all": [low_income, {"any": [certificate, student]}]}}
    pm = SimpleNamespace(measure_id="M", canonical_name="家庭教育资助", policy_attribute="倾斜",
                         category_1="其他", category_2="", category_3="")
    pmv = SimpleNamespace(version_id="V", region_text="江西省", applicable_regions=["江西省"],
                          target_groups_text="", conditions_text="", content_text="", amount_spec={},
                          workflow_spec={})
    candidate = {"pm": pm, "pmv": pmv, "prv": SimpleNamespace(status="APPROVED", rule_version_id="R", rule_json=rule),
                 "region_verdict": "TRUE", "regional_versions": [], "source_ref_ids": ["SRC"], "related": True}

    async def candidates(*args, **kwargs):
        return [candidate], "OFFLINE"

    monkeypatch.setattr(HybridPolicyRetriever, "retrieve_candidates", candidates)
    facts = {"region": "江西省", "members": [{"role_name": "户主", "receives_dibao": True}]}

    def run(focus=None):
        return asyncio.run(evaluate_family_recommendations(
            None, search_facts={}, eligibility_facts=facts, raw_query_text="", raw_segment="", focus_measure_id=focus,
        ))

    ordinary = run()
    assert not ordinary["items"]
    assert len(ordinary["policy_leads"]) == 1
    assert ordinary["pending_questions"] == ordinary["policy_leads"][0]["missing_fields"]
    assert all("残疾" not in issue for issue in ordinary["pending_questions"])
    assert any("在校" in issue for issue in ordinary["pending_questions"])
    assert any("残疾" in issue for issue in run("M")["pending_questions"])

    rule["eligibility"]["all"] = [low_income, certificate, student]
    assert not run()["policy_leads"]
    facts["members"][0]["disability_level"] = 3
    assert any("残疾人证" in issue for issue in run()["pending_questions"])


def test_non_unit_labor_profiles_exclude_employee_medicare_with_exception_guards():
    from app.domain.matching.recommender_service import BatchFamilyInput, _build_batch_family_facts

    emp_only = compile_rule("职工基本医疗保险住院待遇", "参加城镇职工基本医疗保险的人员")
    non_emp_sub = compile_rule("医保缴费补助", "未参加城镇职工基本医疗保险的脱贫人口和监测对象", target="脱贫人口,防止返贫致贫对象")
    res_only = compile_rule("城乡居民基本医疗保险住院待遇", "参加城乡居民基本医疗保险的人员")
    pension_sub = compile_rule(
        "城乡居民基本养老保险代缴（补100元基数）",
        "年满16周岁（不含在校学生）、具有江西省户籍、未参加城镇职工基本养老保险",
        target="低保对象、脱贫户和防止返贫致贫对象",
    )

    # 1. 弱劳动力/半劳动力（未就业或自由就业）、未就业人员、无劳动力人员：默认排除职工医保，且匹配“未参加城镇职工基本医疗保险”
    non_emp_cases = [
        "本户为脱贫户，全家1人，1人已参加基本医保。户主54岁，江西户籍，弱劳动力或半劳动力，未就业，正在缴纳城乡居民基本养老保险。",
        "本户为监测对象，全家1人，1人已参加基本医保。户主52岁，江西户籍，弱劳动力，自由就业，正在缴纳城乡居民基本养老保险。",
        "本户为脱贫户，全家1人，1人已参加基本医保。户主48岁，江西户籍，半劳动力，打零工，正在缴纳城乡居民基本养老保险。",
        "本户为脱贫户，全家1人，1人已参加基本医保。户主39岁，江西户籍，普通劳动力，目前未就业，正在缴纳城乡居民基本养老保险。",
        "本户为脱贫户，全家1人，1人已参加基本医保。户主58岁，江西户籍，无劳动力，未就业，正在缴纳城乡居民基本养老保险。",
    ]
    for raw in non_emp_cases:
        admitted, _, _ = admit_household_facts([raw])
        batch_free = _build_batch_family_facts(BatchFamilyInput(raw_text=raw))[1]
        batch_roster = _build_batch_family_facts(
            BatchFamilyInput(raw_text=raw, members=[{"role_name": "户主"}])
        )[1]
        for facts in (admitted, batch_free, batch_roster):
            med_facts = {**facts, "has_medical_need": True}
            assert decide(emp_only, **med_facts)["verdict"] == "FALSE", raw
            assert decide(non_emp_sub, **med_facts)["verdict"] == "TRUE", raw
            assert decide(res_only, **med_facts)["verdict"] == "TRUE", raw
            assert decide(pension_sub, **facts)["verdict"] == "TRUE", raw

    # 2. 在企业或单位稳定工作（未写明具体险种）：保留职工医保待核验，不误判排除
    unit_raw = "本户为脱贫户，全家1人，1人已参加基本医保。户主38岁，普通劳动力，在县工业园企业稳定工作，签订劳动合同。"
    for facts in (admit_household_facts([unit_raw])[0], _build_batch_family_facts(BatchFamilyInput(raw_text=unit_raw))[1]):
        res = decide(emp_only, **{**facts, "has_medical_need": True})
        assert res["verdict"] == "UNKNOWN"
        assert "优先核对职工医保" in res["missing_fields"][0]

    # 3. 制度例外保护：显式参加职工医保/缴纳职工五险、高额企业离退休金、正在领取失业保险金
    explicit_flex = "全家1人。户主46岁，弱劳动力，灵活就业，已缴纳职工五险。"
    assert decide(emp_only, **{**admit_household_facts([explicit_flex])[0], "has_medical_need": True})["verdict"] == "TRUE"

    retire_raw = "全家1人，1人已参加基本医保。户主65岁，无劳动力，未就业。养老金或离退休金 26000 元。"
    assert decide(emp_only, **{**admit_household_facts([retire_raw])[0], "has_medical_need": True})["verdict"] == "UNKNOWN"

    unemp_benefit_raw = "全家1人，1人已参加基本医保。户主42岁，普通劳动力，目前未就业，正在领取失业保险金。"
    assert decide(emp_only, **{**admit_household_facts([unemp_benefit_raw])[0], "has_medical_need": True})["verdict"] == "UNKNOWN"


def test_disabled_spouse_pension_policy_excludes_healthy_head_and_negated_dibao_tekun():
    from app.domain.conversation.extractor import HouseholdFactExtractor
    from app.domain.matching.recommender_service import BatchFamilyInput, _build_batch_family_facts

    archive = """南昌市-南昌经济技术开发区-乐化镇-江桥村
一、家庭基本情况：
江桥村村民，2 人。
邓帮照,户主，66岁，健康，弱劳动力或半劳动力，已就业，务工就业渠道为自行外出务工，务工就业地点为县内，已连续务工3个月以上。
江秉桃,配偶，67岁，残疾，残疾类型听力残疾，残疾等级一级残疾，未享受低保或特困待遇，不是家庭主要劳动力，弱劳动力或半劳动力，未就业。
二、“三保障”和饮水安全：
1.义务教育：不存在义务教育阶段失学或辍学学生。
2.住房保障：住房类型为自建房，属于安全住房。
3.基本医疗：整户共2人，其中2人已参加城乡居民医疗保险（含职工医保），0人未参加城乡居民医疗保险（含职工医保）。
4.安全饮水：饮水取水方式为：自来水，不存在饮水安全问题。
三、家庭收入和刚性支出：
家庭年收入76308.52元，家庭人均收入38054.26元。具体组成：
1.工资性收入：总收入36000.00元，其中：邓帮照务工12月，务工收入36000元。
2.生产经营性收入：总收入0元，总支出0元，净收入0元。
3.转移性收入：总收入40308.52元，其中：养老金或离退休金38688.12元；其他转移性收入1620.4元。
4.财产性收入：总收入0元。
5.刚性支出：总金额200.00元，其中：残疾人康复200元。
四、突出困难和自主应对能力：
家庭突出困难为因残，有自主应对能力，家庭成员中无公职人员，无商品房或门面，未持有汽车，存款金额范围为0-5（含）万元，非共同生活法定赡养义务人有赡养能力。"""

    seg_facts = HouseholdFactExtractor.extract_facts_from_segment(archive)
    assert seg_facts["identities"] == ["残疾人"]
    assert "林果" not in seg_facts.get("industry_crops", [])

    admitted, _, _ = admit_household_facts([archive])
    batch = _build_batch_family_facts(BatchFamilyInput(raw_text=archive))[1]

    # 1. 省级合并政策（含“支付终身”）：健康户主邓帮照不得借用配偶残疾身份混入核验对象，仅一级重度残疾配偶江秉桃进入参保核验
    combined_ver = SimpleNamespace(
        target_groups_text="参加城乡居民基本养老保险的低保对象、特困人员、重度残疾人等缴费困难群体；符合条件的防止返贫致贫对象",
        conditions_text="具体代缴金额、比例和待遇金额原文未说明",
        content_text="地方政府按最低缴费档次代缴部分或全部保费；已按规定发放养老保险待遇的困难群体，支付终身",
    )
    stored_combined = {
        "schema_version": "1.2",
        "scope": "PERSON",
        "eligibility": {"all": [
            {"op": "IN", "field": "family.identities", "value": ["监测对象(防止返贫致贫对象)", "低保对象", "特困人员", "残疾人"]},
            {"op": "EQ", "field": "person.pension_insurance_enrolled", "value": True},
        ]},
    }
    combined_rule = effective_matching_rule(stored_combined, "城乡居民养老保险代缴及待遇", combined_ver)

    # 2. 市县纯代缴政策（无领待支付终身条款）：两人均已年满66/67岁且领取养老金，不再处于缴费期，直接排除
    local_sub_rule = compile_rule(
        "城乡居民基本养老保险代缴政策",
        "年满16周岁（不含在校学生）、具有江西省户籍、未参加城镇职工基本养老保险，非现役军人的已参加城乡居保的城乡低保人员、特困人员和重度残疾人员",
        content="对符合条件的缴费困难群体按每人每年100元代缴城乡居民养老保险。",
        target="所有农户",
        category="综合保障",
    )

    for facts in (admitted, batch):
        assert facts["identities"] == ["残疾人"]
        assert facts.get("household_dibao_absent") is True
        assert facts.get("household_tek_absent") is True
        assert "林果" not in facts.get("industry_crops", [])

        res_combined = decide(combined_rule, **facts)
        # 两人均已满60岁且户内有养老金收入 ⇒ 参保状态是已知事实，应直接认定为已享受待遇，
        # 不再输出“城乡居民养老保险参保状态”待核验（原断言 UNKNOWN 记录的是已修复的缺陷）。
        assert res_combined["verdict"] == "TRUE"
        assert all("邓帮照" not in r for r in res_combined["matched_reasons"])
        assert any("江秉桃" in r and "重度残疾" in r for r in res_combined["matched_reasons"])
        assert res_combined["missing_fields"] == []
        assert all("城乡居民养老保险参保状态" not in r for r in res_combined["matched_reasons"])
        # 关键行为：仅一级重度残疾配偶江秉桃进入认定，健康户主邓帮照不得借用配偶残疾身份
        assert [b["role_name"] for b in res_combined["beneficiaries"]] == ["江秉桃（配偶）"]

        assert decide(local_sub_rule, **facts)["verdict"] == "FALSE"


def test_global_aid_target_identity_and_zero_boarding_fee_day_student(monkeypatch):
    from app.domain.matching.recommender_service import (
        BatchFamilyInput,
        _build_batch_family_facts,
        evaluate_family_recommendations,
    )

    # 1. 学费和住宿费开支为0元/年 -> 全学段默认判定为走读生（非寄宿 boarding=False）
    raw_students = """南昌市-安义县-万埠镇-南楼村
一、家庭基本情况：
南楼村村民，3 人。
王某,户主，46岁，患大病，患病名称肺癌，弱劳动力或半劳动力，未就业。
王秋月,之女，14岁，健康，无劳动力，就读公办学校，在读八年级，学费和住宿费开支0元/年。
许国庆,之子，18岁，健康，无劳动力，就读公办学校，在读普通高中三年级，学费和住宿费开支为0元/年。"""

    admitted, _, _ = admit_household_facts([raw_students])
    batch_free = _build_batch_family_facts(BatchFamilyInput(raw_text=raw_students))[1]
    batch_roster = _build_batch_family_facts(
        BatchFamilyInput(
            raw_text=raw_students,
            members=[
                {"role_name": "王某（户主）"},
                {"role_name": "王秋月（之女）"},
                {"role_name": "许国庆（之子）"},
            ],
        )
    )[1]

    non_boarding_junior = compile_rule(
        "非寄宿生义务教育家庭经济困难学生生活补助",
        "义务教育阶段非寄宿的家庭经济困难学生",
        target="防止返贫致贫对象,脱贫人口",
        category="义务教育保障",
    )
    boarding_junior = compile_rule(
        "寄宿生义务教育家庭经济困难学生生活补助",
        "义务教育阶段寄宿在校的家庭经济困难学生",
        target="防止返贫致贫对象,脱贫人口",
        category="义务教育保障",
    )

    for facts in (admitted, batch_free, batch_roster):
        by_role = {m["role_name"]: m for m in facts["members"]}
        assert by_role["王秋月（之女）"]["boarding_fee"] == 0.0
        assert by_role["王秋月（之女）"]["boarding"] is False
        assert by_role["许国庆（之子）"]["boarding_fee"] == 0.0
        assert by_role["许国庆（之子）"]["boarding"] is False

        # 走读补助直接匹配，寄宿补助直接排除（不再待核验是否寄宿）
        aid_facts = {**facts, "_is_aid_target_household": True}
        assert decide(non_boarding_junior, **aid_facts)["verdict"] == "TRUE"
        assert decide(boarding_junior, **aid_facts)["verdict"] == "FALSE"

    # 2. 全局性帮扶身份认定：无“五、综合判定”结论的真实困难档案自动具备监测对象/脱贫户基准帮扶身份，但不泛化特困/低保专属身份
    pm_edu = SimpleNamespace(
        measure_id="M_EDU", canonical_name="非寄宿生义务教育家庭经济困难学生生活补助",
        policy_attribute="倾斜", category_1="义务教育保障", category_2="生活补助", category_3="",
    )
    pmv_edu = SimpleNamespace(
        version_id="V_EDU", region_text="安义县", applicable_regions=["安义县"],
        target_groups_text="防止返贫致贫对象,脱贫人口", conditions_text="义务教育阶段非寄宿的家庭经济困难学生",
        content_text="初中非寄宿生每年补助750元", amount_spec={"standard_value": "750", "unit": "元/年"}, workflow_spec={},
    )
    tekun_rule = compile_rule("特困人员基本生活补贴", "城乡特困供养人员", target="特困人员", category="综合保障")
    pm_tek = SimpleNamespace(
        measure_id="M_TEK", canonical_name="特困人员基本生活补贴",
        policy_attribute="倾斜", category_1="综合保障", category_2="特困供养", category_3="",
    )
    pmv_tek = SimpleNamespace(
        version_id="V_TEK", region_text="安义县", applicable_regions=["安义县"],
        target_groups_text="特困人员", conditions_text="城乡特困供养人员",
        content_text="按月发放特困基本生活费", amount_spec={}, workflow_spec={},
    )

    async def fake_retrieve(*args, **kwargs):
        return [
            {
                "pm": pm_edu, "pmv": pmv_edu,
                "prv": SimpleNamespace(status="APPROVED", rule_version_id="R_EDU", rule_json=non_boarding_junior),
                "qualification_rule": non_boarding_junior,
                "region_verdict": "TRUE", "regional_versions": [], "source_ref_ids": ["SRC_1"], "related": True,
            },
            {
                "pm": pm_tek, "pmv": pmv_tek,
                "prv": SimpleNamespace(status="APPROVED", rule_version_id="R_TEK", rule_json=tekun_rule),
                "qualification_rule": tekun_rule,
                "region_verdict": "TRUE", "regional_versions": [], "source_ref_ids": ["SRC_2"], "related": True,
            },
        ], "OFFLINE"

    monkeypatch.setattr(HybridPolicyRetriever, "retrieve_candidates", fake_retrieve)

    out_aid = asyncio.run(evaluate_family_recommendations(
        None, search_facts={"need_categories": ["义务教育保障", "综合保障"]},
        eligibility_facts=admitted, raw_query_text=raw_students, raw_segment=raw_students,
    ))
    assert [i["measure_title"] for i in out_aid["items"]] == ["非寄宿生义务教育家庭经济困难学生生活补助"]
    assert not out_aid["policy_leads"]

    # 3. 若档案明确给出“不纳入监测”结论，尊重显式否定结论，不强行赋予默认监测/脱贫身份
    raw_excluded = raw_students + "\n五、综合结论：\n初步认定，该户不纳入监测。"
    out_excluded = asyncio.run(evaluate_family_recommendations(
        None, search_facts={"need_categories": ["义务教育保障"]},
        eligibility_facts=admitted, raw_query_text=raw_excluded, raw_segment=raw_excluded,
    ))
    assert not out_excluded["items"]


def test_tightened_audience_guards_and_informal_normal_labor_exclusion():
    from app.domain.matching.policy_taxonomy import classify_policy_role
    from app.domain.matching.recommendations import restricted_lead_audience

    # 1. “最低生活保障”与“低保”同等拦截非低保家庭
    assert restricted_lead_audience("最低生活保障标准", ["监测对象(防止返贫致贫对象)", "脱贫户/脱贫人口"])
    assert restricted_lead_audience("城市最低生活保障标准", ["监测对象(防止返贫致贫对象)"])
    assert not restricted_lead_audience("最低生活保障标准", ["低保对象"])

    # 2. 儿童基本生活补贴（含艾滋病儿童/事实无人抚养条件）必须拦截无对应事实的成年人家庭
    hiv_child_rule = effective_matching_rule(
        {"schema_version": "1.2", "scope": "FAMILY", "eligibility": {"all": [
            {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
        ]}},
        "儿童基本生活补贴",
        SimpleNamespace(
            target_groups_text="脱贫人口,防止返贫致贫对象",
            conditions_text="感染艾滋病病毒的儿童（指未满18周岁的未成年人）。",
            content_text="",
        ),
    )
    assert decide(
        hiv_child_rule,
        {"role_name": "户主", "age": 45, "health_tags": []},
        _is_aid_target_household=True,
    )["verdict"] == "FALSE"

    orphan_child_rule = compile_rule(
        "儿童基本生活补贴",
        "父母双方均符合重残、重病、服刑在押的儿童；或者父母一方死亡或失踪，另一方符合重残的儿童。",
        target="一般农户,脱贫人口,防止返贫致贫对象",
        category="综合保障",
    )
    assert decide(
        orphan_child_rule,
        {"role_name": "户主", "age": 45, "health_tags": []},
        _is_aid_target_household=True,
    )["verdict"] == "FALSE"

    # 3. 非个人帮扶基础设施条目拦截
    assert classify_policy_role("农村公路健康发展") == "NON_SUBSTANTIVE_ADMIN"

    # 4. 普通劳动力但属于打零工/公益岗/自由就业（非企业稳定用工），默认排除职工医保与职工养老
    emp_med = compile_rule("职工基本医疗保险住院待遇", "参加城镇职工基本医疗保险的人员")
    pension_sub = compile_rule(
        "城乡居民基本养老保险代缴（补100元基数）",
        "年满16周岁（不含在校学生）、具有江西省户籍、未参加城镇职工基本养老保险",
        target="脱贫户和防止返贫致贫对象",
    )
    informal_raw = "本户为脱贫户，全家1人，1人已参加基本医保。户主42岁，普通劳动力，江西户籍，打零工，正在缴纳城乡居民基本养老保险。"
    facts = admit_household_facts([informal_raw])[0]
    assert decide(emp_med, **{**facts, "has_medical_need": True})["verdict"] == "FALSE"
    assert decide(pension_sub, **facts)["verdict"] == "TRUE"

    # 5. 在校学生与16周岁以下未成年人不进入养老保险参保核验（直接排除，不问“城乡居民养老保险参保状态”）
    pension_generic = compile_rule(
        "城乡居民养老保险代缴及待遇",
        "参加城乡居民基本养老保险的脱贫人口和防止返贫致贫对象",
        content="地方政府按最低缴费档次代缴部分或全部保费；已按规定发放养老保险待遇的困难群体，支付终身",
        target="低保对象,脱贫人口,防止返贫致贫对象",
        category="综合保障",
    )
    student_or_child_raw = "本户为脱贫户，全家2人。儿子14岁，健康，无劳动力，初中在读；女儿19岁，健康，在读高职。"
    sc_facts = {**admit_household_facts([student_or_child_raw])[0], "_is_aid_target_household": True}
    assert decide(pension_generic, **sc_facts)["verdict"] == "FALSE"
    assert decide(pension_sub, **sc_facts)["verdict"] == "FALSE"

    # 6. 农村60岁以上老人领有低额养老金（<18000元/年，如2823.48元）且非单位稳定用工，自动认定已参加城乡居保，不再弹出参保状态待核验
    rural_retire_raw = "景德镇市-浮梁县-瑶里镇-高岭村\n高岭村村民，1人。\n陈新保,户主，64岁，患大病，无劳动力。\n低保金5964元；养老金或离退休金2823.48元。"
    rural_retire_facts = admit_household_facts([rural_retire_raw])[0]
    assert rural_retire_facts["members"][0]["receives_pension"] is True
    assert rural_retire_facts["members"][0]["pension_insurance_enrolled"] is True
    assert decide(pension_generic, **rural_retire_facts)["verdict"] == "TRUE"

    # 7. “养老保险金：23000元”等表述同样识别为已领取养老金，直接排除补100元代缴
    pension_income_raw = "九江市-彭泽县-黄花镇-东风村\n东风村村民，1人；胡庄得，户主，73岁，一级残疾，丧失劳动力；\n转移性收入类型及金额: 养老保险金：23000元；"
    pi_facts = admit_household_facts([pension_income_raw])[0]
    assert pi_facts["members"][0]["receives_pension"] is True
    assert decide(pension_sub, **pi_facts)["verdict"] == "FALSE"


def test_member_disability_isolation_non_jx_migrant_duration_and_delta_verification():
    # 1. 家庭已有残疾成员时，绝不向明确健康的成员反问“健康状况要求：残疾”
    dis_aid = {
        "scope": "PERSON",
        "eligibility": {
            "all": [
                {"field": "person.health_status", "op": "IN", "value": ["残疾"], "label": "健康状况要求：残疾"},
                {"field": "person.labor_capacity", "op": "IN", "value": ["普通劳动力", "弱劳动力或半劳动力"]},
            ]
        },
    }
    raw_dis = (
        "南昌市-进贤县\n一、家庭基本情况：\n村民，3人。\n"
        "后结印，户主，79岁，健康，弱劳或半劳动力，未务工；\n"
        "焦燕，之外孙女，35岁，残疾，肢体残疾，二级残疾，无劳动力，不是在校生；"
    )
    dis_facts = admit_household_facts([raw_dis])[0]
    assert decide(dis_aid, **dis_facts)["verdict"] == "FALSE"

    # 2. 务工地点为省外具体省份（如福建）+ 收入节记录累计务工6个月 -> 自动认定省外稳定务工满3个月
    work_rule = compile_rule(
        "外出务工补贴",
        "脱贫劳动力及监测对象省外稳定务工满3个月以上",
        content="给予一次性交通补贴",
        category="就业帮扶",
    )
    raw_fj = (
        "南昌市-进贤县\n一、家庭基本情况：\n村民，1人。\n"
        "付丽平，户主，37岁，患大病，普通劳动力，自由择业，务工地点：福建；\n"
        "付丽平累计务工月数：6个月，务工总收入：27000元；"
    )
    fj_facts = {**admit_household_facts([raw_fj])[0], "_is_aid_target_household": True}
    assert fj_facts["members"][0]["confirmed_out_of_province_work"] is True
    assert fj_facts["members"][0]["out_of_province_work_months"] == 6
    assert decide(work_rule, **fj_facts)["verdict"] == "TRUE"

    # 3. 差量核实：已确认省外务工但未写时长时，仅追问时长是否满3个月，不再笼统问“是否省外务工”
    delta_facts = {**admit_household_facts(["户主38岁，普通劳动力，在广东打工。"])[0], "_is_aid_target_household": True}
    delta_res = decide(work_rule, **delta_facts)
    assert delta_res["verdict"] == "UNKNOWN"
    assert any("时长" in m and "3个月" in m for m in delta_res["missing_fields"])

    # 4. 自有住房且无任何危房线索 -> 直接排除危房改造，不反问“无房户或唯一住房C/D级危房”
    housing_rule = compile_rule("农村危房改造补助", "农村低收入群体的唯一住房为C,D级危房，或是无房户", category="住房安全保障")
    own_house_facts = admit_household_facts(["全家参加城乡居民医保1人，自有住房，住房饮水无问题；"])[0]
    assert own_house_facts.get("housing_safe") is True
    assert decide(housing_rule, **{**own_house_facts, "housing_aid_audience": True})["verdict"] == "FALSE"








