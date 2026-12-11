"""归因分段格式与约束测试。"""

import inspect
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def test_prompt_requires_category_sections():
    """提示词必须要求按【大类名称】紧凑分段且不含多余空行。"""
    from app.domain.matching import attribution as a

    prompt = a.ATTRIBUTION_SYSTEM_PROMPT
    assert "【大类" in prompt and "因人施策如下" in prompt
    assert "暂无可匹配政策" in prompt
    assert "不适用开发式帮扶" in prompt
    assert "空行" in prompt


def test_prompt_removes_length_limit():
    """提示词不得再限制 110–145 字。"""
    from app.domain.matching import attribution as a

    prompt = a.ATTRIBUTION_SYSTEM_PROMPT
    assert "110" not in prompt and "145" not in prompt


def test_prompt_forbids_fabrication():
    """提示词必须保留禁止编造与禁止"已享受"的约束。"""
    from app.domain.matching import attribution as a

    prompt = a.ATTRIBUTION_SYSTEM_PROMPT
    assert "编造" in prompt
    assert "已享受" in prompt or "已认定" in prompt


def test_batch_prompt_uses_sections_structure():
    """批量提示词必须要求 sections 数组结构。"""
    from app.domain.matching import attribution as a

    prompt = a.BATCH_ATTRIBUTION_SYSTEM_PROMPT
    assert "sections" in prompt
    assert "category" in prompt


def test_parse_batch_sections_structure():
    """sections 结构必须能解析为无空行【大类】紧凑段落。"""
    from app.domain.matching import attribution as a

    entry = {
        "family_id": "F1",
        "risk": "该户因病致贫，因人施策如下：",
        "sections": [
            {"category": "健康帮扶", "text": "张三（户主）：患大病，匹配医疗救助，减轻医疗负担。"},
            {"category": "综合保障", "text": "整户：困难家庭，匹配临时救助，缓解生活压力。"},
        ],
        "check": "",
    }
    out = a._assemble_structured_attribution(entry)
    assert "【健康帮扶】" in out
    assert "【综合保障】" in out
    assert "\n\n" not in out
    assert "匹配医疗救助" in out


def test_parse_batch_backward_compat_focus():
    """旧 focus 结构仍需兼容一个版本。"""
    from app.domain.matching import attribution as a

    entry = {
        "family_id": "F1",
        "risk": "该户因病致贫",
        "focus": "- 健康帮扶：建议落实医疗救助。",
        "check": "",
    }
    out = a._assemble_structured_attribution(entry)
    assert "健康帮扶" in out


def test_normalize_layout_keeps_category_heading():
    """归一化不得再删除分类小标题（回归测试）。"""
    from app.domain.matching.attribution import _normalize_category_layout

    text = "- 健康帮扶：建议优先落实医疗救助。"
    out = _normalize_category_layout(text)
    assert "- 健康帮扶：" in out


def test_normalize_layout_still_removes_old_three_section_titles():
    """旧式三段标题仍应移除。"""
    from app.domain.matching.attribution import _normalize_category_layout

    text = "【户情与风险诊断】该户困难。\n【重点措施与深层依据】建议落实救助。"
    out = _normalize_category_layout(text)
    assert "【户情与风险诊断】" not in out
    assert "【重点措施与深层依据】" not in out


def _sample_group_with_items():
    return {
        "family_ref_id": "F1",
        "family_display_name": "测试户",
        "household_facts": {
            "region": "莲花县",
            "identities": ["低保对象"],
            "poverty_causes": ["因病"],
            "members": [{"role_name": "户主", "age": 74, "health_tags": ["患有大病"], "labor_capacity": "无劳动力"}],
            "annual_household_income": 20000,
            "rigid_expenses": 6000,
        },
        "items": [
            {"measure_id": "M1", "measure_title": "医疗救助", "category_primary": "健康帮扶",
             "matched_reasons": ["患有大病"], "amount_display": "按65%救助", "eligibility_status": "MATCHED_CONDITIONS"},
            {"measure_id": "M2", "measure_title": "低保", "category_primary": "综合保障",
             "matched_reasons": ["低保身份"], "amount_display": "785元/月", "eligibility_status": "MATCHED_CONDITIONS"},
        ],
        "policy_leads": [],
        "pending_questions": [],
        "coverage_gaps": [],
    }


def test_deterministic_attribution_has_category_sections():
    """确定性归因必须按【大类】紧凑无空行分段且顺序符合 15 类顺序。"""
    from app.domain.matching.attribution import build_deterministic_attribution

    text = build_deterministic_attribution(_sample_group_with_items())
    assert "【综合保障】" in text
    assert "【健康帮扶】" in text
    assert "\n\n" not in text
    assert "因人施策如下：" in text
    assert text.index("【综合保障】") < text.index("【健康帮扶】")


def test_attribution_mentions_no_labor_for_rule3_household():
    """整户无劳动力的户归因必须写明不适用开发式帮扶。"""
    from app.domain.matching.attribution import build_deterministic_attribution

    text = build_deterministic_attribution(_sample_group_with_items())
    assert "该户无劳动力，不适用开发式帮扶" in text


def test_attribution_mentions_no_policy_for_gap():
    """有覆盖缺口时必须写暂无可匹配政策。"""
    from app.domain.matching.attribution import build_deterministic_attribution

    group = _sample_group_with_items()
    group["coverage_gaps"] = [{
        "rule": "RULE1", "reason": "NO_CANDIDATE", "cause": "因安全住房",
        "message": "该户存在「因安全住房」困难，但政策库中暂无可匹配该类困难的政策。",
        "required_categories": [], "matched_categories": [],
    }]
    text = build_deterministic_attribution(group)
    assert "暂无可匹配政策" in text
    assert "因安全住房" in text


def test_attribution_token_limits_raised():
    """归因 token 上限必须提升到能容纳分段内容。"""
    from app.domain.matching import attribution as a

    src = inspect.getsource(a.generate_attribution)
    assert "max_tokens=900" in src or "max_tokens=1400" in src

    src_batch = inspect.getsource(a.generate_attributions_batch)
    assert "420" in src_batch


def test_validity_check_allows_word_match_in_context():
    """校验不应因出现"匹配"二字就判废。"""
    from app.domain.matching.attribution import _is_valid_attribution_text

    text = "该户情况与政策条件契合，建议优先考虑医疗救助，可减轻负担。"
    assert _is_valid_attribution_text(text) is True

    bad = "已命中该政策，建议申报。"
    assert _is_valid_attribution_text(bad) is False


def test_attribution_prompt_includes_problem_solved_and_semantic_reason():
    """归因输入必须提供政策作用与语义理由，供模型写"能解决什么困难"。"""
    from app.domain.matching.attribution import build_attribution_messages

    group = _sample_group_with_items()
    group["items"][0]["_cause_profile"] = {"problem_solved": "减轻住院自付负担", "effect": "REDUCE_BURDEN"}
    group["items"][0]["semantic_reason"] = "该户有患大病成员，可减轻医疗负担"
    msgs = build_attribution_messages(group)
    user_content = msgs[-1]["content"]
    assert "减轻住院自付负担" in user_content
    assert "该户有患大病成员" in user_content


def test_attribution_omits_verbose_benefit_standards():
    """归因只写政策名称本身，不得附带繁杂的补贴标准和金额细则。"""
    from app.domain.matching.attribution import (
        _strip_policy_standard_parentheticals,
        build_deterministic_attribution,
    )

    det = build_deterministic_attribution(_sample_group_with_items())
    assert "按65%救助" not in det
    assert "785元/月" not in det
    assert "匹配医疗救助，" in det
    assert "匹配低保，" in det

    raw = (
        "该户为莲花县低保对象，共1人，因人施策如下：\n"
        "【综合保障】\n"
        "户主（74岁）：低保家庭，匹配农村最低生活保障（标准：785元/人/月），保障基本生活。"
    )
    cleaned = _strip_policy_standard_parentheticals(raw)
    assert "785元/人/月" not in cleaned
    assert "匹配农村最低生活保障，保障基本生活。" in cleaned
    assert "户主（74岁）" in cleaned


def test_rule3_labor_guard_injects_and_strips_accurately():
    """整户无劳动力缺漏措辞时必须强制补齐，户内有劳动力时必须剔除矛盾表述。"""
    from app.domain.matching.attribution import _enforce_labor_attribution_guard

    no_labor_facts = {
        "members": [{"role_name": "户主", "age": 78, "labor_capacity": "无劳动力"}],
    }
    missing_phrase = (
        "该户为上犹县特困人员，共1人，核心困难因缺劳动力，综合研判匹配以下综合保障帮扶政策，因人施策如下：\n"
        "【综合保障】\n"
        "户主：78岁无劳动力，匹配特困供养，保障基本生活。"
    )
    fixed = _enforce_labor_attribution_guard(missing_phrase, no_labor_facts)
    assert "整户无劳动力，不适用开发式帮扶" in fixed
    assert "\n\n" not in fixed

    has_labor_facts = {
        "members": [{"role_name": "户主", "age": 42, "labor_capacity": "普通劳动力"}],
    }
    contradictory = (
        "该户为莲花县脱贫户，共1人，整户无劳动力，不适用开发式帮扶，综合研判匹配就业帮扶：\n"
        "【就业帮扶】\n"
        "户主：42岁普通劳动力，匹配跨省务工交通补助，促进外出就业。"
    )
    fixed_labor = _enforce_labor_attribution_guard(contradictory, has_labor_facts)
    assert "不适用开发式帮扶" not in fixed_labor


def test_attribution_strips_embedded_newlines_in_policy_title():
    """政策名称含源表残留换行时，归因输出必须清洗为单行完整名称。"""
    from app.domain.matching.attribution import build_deterministic_attribution

    group = _sample_group_with_items()
    group["items"][1]["measure_title"] = "特困人员基本\n生活费"
    det = build_deterministic_attribution(group)
    assert "特困人员基本生活费" in det
    assert "特困人员基本\n生活费" not in det


def test_dedupe_attribution_merges_repeated_members_and_strips_monitor_verify():
    """归因去重护栏必须合并多人重复拆行、剔除跨类重复政策并过滤监测对象身份核实冗余行。"""
    from app.domain.matching.attribution import _dedupe_attribution_lines

    raw = (
        "该户为新建区监测对象，共5人，因人施策如下：\n"
        "【综合保障】\n"
        "整户：因病困难，匹配三重制度保障，减轻医疗费用负担。\n"
        "熊焕银：患大病，匹配三重制度保障，减轻医疗费用负担。\n"
        "熊国华：弱劳动力，匹配三重制度保障，减轻医疗费用负担。\n"
        "【就业帮扶】\n"
        "熊国华：省外务工，匹配脱贫劳动力外出务工交通补贴，降低交通成本。\n"
        "熊珊：省外务工，匹配脱贫劳动力外出务工交通补贴，降低交通成本。\n"
        "熊国华：弱劳动力，匹配公益性岗位补助，稳定就业收入。\n"
        "【公益岗位帮扶】\n"
        "熊国华：弱劳动力，匹配公益性岗位补助，稳定就业收入。\n"
        "【待核实事项】\n"
        "熊焕银：需核实是否属于监测对象。\n"
        "熊焕银：待核实先诊疗后付费政策适用性。\n"
        "熊国华：待核实先诊疗后付费政策适用性。\n"
        "熊珊：待核实先诊疗后付费政策适用性。"
    )
    out = _dedupe_attribution_lines(raw)
    assert out.count("三重制度保障") == 1
    assert out.count("脱贫劳动力外出务工交通补贴") == 1
    assert "熊国华、熊珊：" in out
    assert out.count("公益性岗位补助") == 1
    assert "【公益岗位帮扶】" not in out  # 唯一行跨类去重后空大类标题一并移除
    assert "是否属于监测对象" not in out
    assert out.count("先诊疗后付费") == 1
    assert "整户：待核实先诊疗后付费" in out
