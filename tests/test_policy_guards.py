"""统一业务守卫（policy_guards.py）与快照语义画像缓存回归测试。"""

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.domain.matching.policy_guards import (
    evaluate_policy_business_guards,
    filter_development_beneficiaries,
    resolve_household_aid_context,
)


def test_resolve_household_aid_context_rule2_and_rule3():
    """统一上下文必须严格区分规则 2（有劳动力未就业）与规则 3（整户无劳动力）。"""
    no_labor_facts = {
        "region": "湾里管理局",
        "poverty_causes": ["因病"],
        "members": [
            {"member_ref_id": "P01", "role_name": "黄勇（户主）", "labor_capacity": "丧失劳动力,无劳动力", "employment_status": "NO_LABOR"}
        ],
    }
    ctx_no_labor = resolve_household_aid_context(no_labor_facts, "黄勇瘫痪在床")
    assert ctx_no_labor.is_whole_no_labor is True
    assert ctx_no_labor.can_develop is False
    assert "监测对象(防止返贫致贫对象)" in ctx_no_labor.admitted_identities

    unemployed_facts = {
        "region": "安义县",
        "poverty_causes": ["因病"],
        "members": [
            {"member_ref_id": "P01", "role_name": "张某（户主）", "labor_capacity": "弱劳动力或半劳动力", "employment_status": "UNEMPLOYED"}
        ],
    }
    ctx_dev = resolve_household_aid_context(unemployed_facts, "户主未就业")
    assert ctx_dev.is_whole_no_labor is False
    assert ctx_dev.can_develop is True


def test_social_assistance_mutex_and_transport_guards():
    """已认定低保时排除低保边缘政策；省内县外交通补贴只保留省内县外务工受益人。"""
    facts = {
        "region": "湾里管理局",
        "identities": ["低保对象"],
        "poverty_causes": ["因病"],
        "members": [
            {"member_ref_id": "P01", "role_name": "周某（户主）", "work_location": "省内县外", "labor_capacity": "普通劳动力"},
            {"member_ref_id": "P02", "role_name": "周子（之子）", "work_location": "省外", "confirmed_out_of_province_work": True, "labor_capacity": "普通劳动力"},
        ],
    }
    ctx = resolve_household_aid_context(facts, "周某省内县外务工，周子省外务工")

    pm_edge = SimpleNamespace(canonical_name="低保边缘家庭医疗救助", category_1="健康帮扶", policy_attribute="倾斜")
    pmv_edge = SimpleNamespace(conditions_text="低保边缘家庭")
    out_edge = evaluate_policy_business_guards(
        bucket="items", pm=pm_edge, pmv=pmv_edge, rule={}, version={},
        eval_res={"verdict": "TRUE", "matched_reasons": ["身份符合"]}, preliminary={"verdict": "TRUE"},
        ctx=ctx, eligibility_facts=facts, search_facts={}, raw_segment="",
        explicit=False, is_survey_supplemented=False, only_generic_reasons=False,
        fam_has_farming=False, survey_active=False, survey_directives={},
        intent_signals_set=set(), resolved_need_cats=set(),
    )
    assert out_edge.bucket is None

    pm_in_prov = SimpleNamespace(canonical_name="一次性交通补贴（省内）", category_1="就业帮扶", policy_attribute="倾斜")
    pmv_in_prov = SimpleNamespace(conditions_text="省内县外稳定务工满3个月")
    out_in = evaluate_policy_business_guards(
        bucket="items", pm=pm_in_prov, pmv=pmv_in_prov, rule={}, version={},
        eval_res={
            "verdict": "TRUE",
            "matched_reasons": ["劳动能力匹配"],
            "beneficiaries": [
                {"member_ref_id": "P01", "role_name": "周某（户主）"},
                {"member_ref_id": "P02", "role_name": "周子（之子）"},
            ],
        },
        preliminary={"verdict": "TRUE"},
        ctx=ctx, eligibility_facts=facts, search_facts={}, raw_segment="省内县外务工",
        explicit=False, is_survey_supplemented=False, only_generic_reasons=False,
        fam_has_farming=False, survey_active=False, survey_directives={},
        intent_signals_set=set(), resolved_need_cats=set(),
    )
    assert out_in.bucket == "items"
    assert [b["member_ref_id"] for b in out_in.eval_res["beneficiaries"]] == ["P01"]


def test_filter_development_beneficiaries_excludes_no_labor_and_minors():
    """开发式帮扶受益人收口必须剔除无劳动力成员与未成年在校生。"""
    members = [
        {"member_ref_id": "P01", "role_name": "户主", "age": 72, "labor_capacity": "丧失劳动力,无劳动力"},
        {"member_ref_id": "P02", "role_name": "之子", "age": 42, "labor_capacity": "普通劳动力"},
        {"member_ref_id": "P03", "role_name": "之孙", "age": 12, "is_student": True, "labor_capacity": "无劳动力"},
    ]
    bens = [{"member_ref_id": m["member_ref_id"], "role_name": m["role_name"]} for m in members]
    filtered = filter_development_beneficiaries(bens, members, "乡村公益性岗位补贴")
    assert [b["member_ref_id"] for b in filtered] == ["P02"]
