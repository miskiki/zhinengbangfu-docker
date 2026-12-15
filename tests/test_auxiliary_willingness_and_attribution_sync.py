"""全量辅助信息理解、未来发展意愿辅助推荐标记与归因上下对齐回归测试。"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def test_dto_preserves_auxiliary_data_and_extra_fields():
    """批量与对话入参 DTO 必须保留 auxiliary_data 及任意扩展辅助字段，不得静默丢弃。"""
    from app.domain.conversation.llm_extractor import format_auxiliary_and_survey_context
    from app.schemas.dto import BatchFamilyInput, SendMessageRequest

    fam = BatchFamilyInput(
        family_id="AUX_01",
        region="莲花县",
        raw_text="莲花县脱贫户，张三（户主，55岁，患大病）。",
        auxiliary_data={"医保部门数据": "张三参加城乡居民基本医疗保险，配偶李四参加城镇职工医疗保险"},
        medicare_records=[{"name": "张三", "scheme": "城乡居民医保"}],
    )
    aux_text, _ = format_auxiliary_and_survey_context(raw_text=fam.raw_text or "", structured_fam=fam)
    assert "医保部门数据" in aux_text
    assert "城镇职工医疗保险" in aux_text
    assert "medicare_records" in aux_text

    msg = SendMessageRequest(
        text="帮我分析莲花县张三家庭",
        auxiliary_data={"医保推送": "张三居民医保在保"},
        civil_affairs_note="已纳入低保",
    )
    chat_aux, _ = format_auxiliary_and_survey_context(
        raw_text=msg.text, structured_fam=msg, auxiliary_data=msg.auxiliary_data
    )
    assert "医保推送" in chat_aux
    assert "civil_affairs_note" in chat_aux


def test_llm_extractor_triggers_and_merges_medicare_and_future_willingness():
    """含辅助数据、意愿问卷或对话模式必须触发大模型抽取，并正确并入医保险种、辅助洞察与未来意愿。"""
    from app.domain.conversation.llm_extractor import (
        _build_extract_messages,
        merge_llm_facts_safely,
        needs_llm_fact_extraction,
    )
    from app.schemas.dto import BatchFamilyInput, MemberSurveyInputDTO, SurveyQAItemDTO

    fam = BatchFamilyInput(
        family_id="AUX_02",
        region="湾里管理局",
        raw_text="南昌市-湾里管理局\n一、家庭基本情况：\n周某,户主，50岁，患大病。\n二、“三保障”和饮水安全：\n1.义务教育：不存在失学。\n三、家庭收入和刚性支出：\n家庭年收入20000元。\n四、突出困难和自主应对能力：\n因病。",
        auxiliary_data={"医保明细": "周某参保城乡居民医保，配偶参保城镇职工医保"},
        surveys=[
            MemberSurveyInputDTO(
                member_name="周某",
                qa_pairs=[SurveyQAItemDTO(question="计划种植什么？", answer="油茶")],
            )
        ],
    )
    should_call, triggers = needs_llm_fact_extraction(
        fam.raw_text or "",
        structured_fam=fam,
        rule_admitted={"region": "湾里管理局", "members": [{"role_name": "周某（户主）"}]},
    )
    assert should_call is True
    assert "AUXILIARY_DATA_PRESENT" in triggers
    assert "SURVEY_WILLINGNESS_PRESENT" in triggers

    should_chat, chat_triggers = needs_llm_fact_extraction(
        "莲花县脱贫户，户主60岁患病。",
        is_chat=True,
    )
    assert should_chat is True
    assert "CONVERSATION_MODE" in chat_triggers

    msgs = _build_extract_messages(
        "周某，户主，50岁，患大病。",
        structured_fam=fam,
        auxiliary_text="医保明细：周某居民医保，配偶职工医保",
        survey_text="周某：问：计划种植什么？ 答：油茶",
    )
    user_msg = msgs[-1]["content"]
    assert "<辅助与部门数据>" in user_msg and "周某居民医保" in user_msg
    assert "<农户发展意愿问卷（未来发展辅助）>" in user_msg and "油茶" in user_msg

    elig = {
        "region": "湾里管理局",
        "identities": [],
        "poverty_causes": ["因病"],
        "survey_profile": {"has_survey": True},
        "members": [
            {"member_ref_id": "P01", "role_name": "周某（户主）", "person_name": "周某", "age": 50, "health_tags": []},
            {"member_ref_id": "P02", "role_name": "李某（配偶）", "person_name": "李某", "age": 48, "health_tags": []},
        ],
    }
    ext = dict(elig)
    clues = {"ambiguous_identities": [], "uncertain_needs": [], "query_terms": [], "conflicts": []}
    ev_map = {}
    llm_payload = {
        "household_portrait": "2人户，户主患大病参居民医保，配偶参职工医保，有意愿种油茶",
        "auxiliary_insights": ["医保数据：周某参保城乡居民医保，李某参保城镇职工医保", "发展意愿问卷：周某计划种植油茶"],
        "future_willingness_hints": ["计划种植油茶"],
        "intent_signals": ["SKILL_TRAINING"],
        "resolved_needs": [{
            "need_category": "产业帮扶",
            "problem": "计划种植油茶增收",
            "willingness": "FUTURE",
            "member": "周某（户主）",
            "query": "油茶种植补贴",
            "evidence": "问卷计划种植油茶",
        }],
        "members": [
            {"role_name": "周某（户主）", "resident_medicare": True, "evidence": "医保数据居民医保"},
            {"role_name": "李某（配偶）", "medicare_type": "城镇职工医保", "evidence": "医保数据职工医保"},
        ],
    }
    elig, ext, clues, _ = merge_llm_facts_safely(
        raw_text=fam.raw_text or "",
        eligibility_facts=elig,
        extracted_facts=ext,
        clues=clues,
        evidence_map=ev_map,
        llm_payload=llm_payload,
    )
    assert elig["members"][0]["resident_medicare"] is True
    assert elig["members"][0]["medicare_enrolled"] is True
    assert elig["members"][1]["employee_medicare"] is True
    assert elig["members"][1]["medicare_enrolled"] is True
    assert len(elig["auxiliary_insights"]) == 2
    assert "计划种植油茶" in clues["future_willingness_hints"]
    assert clues["resolved_needs"][0]["willingness"] == "FUTURE"


def test_policy_fit_judge_includes_survey_and_protects_willingness_items():
    """对症判断必须透传问卷画像与辅助信息，并对有劳动力户的合法意愿辅助政策防误杀（整户无劳动力仍受规则3约束）。"""
    from app.domain.matching.policy_fit_judge import (
        _household_fingerprint,
        apply_fit_verdicts,
        build_fit_payload,
    )

    base_facts = {
        "poverty_causes": ["因病"],
        "members": [{"role_name": "张三（户主）", "age": 45, "labor_capacity": "普通劳动力"}],
        "identities": ["监测对象(防止返贫致贫对象)"],
    }
    survey_facts = {
        **base_facts,
        "auxiliary_insights": ["医保数据：户主参加城乡居民医保"],
        "survey_profile": {
            "has_survey": True,
            "household_willingness_level": "中意愿",
            "household_total_score": 8.0,
            "summary_label": "发展意愿画像：中意愿（8分），计划种植油茶",
            "directives": {"supplement_planting": True, "plant_crops": ["油茶"]},
        },
    }
    assert _household_fingerprint(base_facts) != _household_fingerprint(survey_facts)

    cands = [{
        "measure_id": "M_OILTEA",
        "measure_title": "油茶种植补助",
        "category_primary": "产业帮扶",
        "category_secondary": "种植业补助",
        "eligibility_status": "MATCHED_CONDITIONS",
        "willingness_assisted": True,
        "willingness_tag": "未来发展意愿辅助推荐",
        "matched_reasons": ["[发展意愿增补] 计划种植油茶"],
        "_rule_verdict": "TRUE",
    }]
    payload = build_fit_payload(eligibility_facts=survey_facts, candidates=cands)
    assert payload["household"]["survey_willingness"]["level"] == "中意愿"
    assert payload["household"]["auxiliary_insights"] == ["医保数据：户主参加城乡居民医保"]
    assert payload["candidates"][0]["willingness_assisted"] is True

    # 有劳动力户：即便模型误判 MISFIT，也必须按部分对症保留在正式推荐项中
    items = [dict(cands[0])]
    leads = []
    stats = apply_fit_verdicts(
        items_dto=items,
        policy_leads=leads,
        judgements={"M_OILTEA": {"fit": "MISFIT", "reason": "当前因病致贫", "matched_members": [], "evidence_need": ""}},
        eligibility_facts=survey_facts,
    )
    assert len(items) == 1 and len(leads) == 0
    assert items[0]["fit_verdict"] == "PARTIAL"
    assert stats["misfit_overridden"] == 1

    # 整户无劳动力户：不得绕过规则 3 强行保留
    no_labor_facts = {
        **survey_facts,
        "members": [{"role_name": "张三（户主）", "age": 78, "labor_capacity": "无劳动力"}],
    }
    items_nl = [dict(cands[0])]
    leads_nl = []
    apply_fit_verdicts(
        items_dto=items_nl,
        policy_leads=leads_nl,
        judgements={"M_OILTEA": {"fit": "MISFIT", "reason": "无劳动力", "matched_members": [], "evidence_need": ""}},
        eligibility_facts=no_labor_facts,
    )
    assert len(items_nl) == 0 and len(leads_nl) == 1


def test_attribution_first_sentence_strictly_matches_subsection_categories():
    """归因首句总述的大类清单必须与下方【大类】及子类明细严格一一对应，缺类自动补全、虚类自动剔除。"""
    from app.domain.matching.attribution import (
        _enforce_labor_attribution_guard,
        build_deterministic_attribution,
    )

    fg = {
        "family_ref_id": "F_SYNC",
        "family_display_name": "张某家庭",
        "household_facts": {
            "region": "莲花县",
            "household_size": 2,
            "identities": ["监测对象(防止返贫致贫对象)"],
            "poverty_causes": ["因病"],
            "auxiliary_insights": ["医保数据：张某参加城乡居民医保"],
            "members": [
                {"role_name": "张某（户主）", "age": 52, "health_tags": ["患有大病"], "labor_capacity": "弱劳动力或半劳动力", "resident_medicare": True},
                {"role_name": "李某（配偶）", "age": 50, "labor_capacity": "普通劳动力"},
            ],
        },
        "items": [
            {
                "measure_id": "M1", "measure_title": "临时救助", "category_primary": "综合保障",
                "category_secondary": "社会救助", "matched_reasons": ["困难家庭"], "beneficiaries": [],
                "eligibility_status": "MATCHED_CONDITIONS",
            },
            {
                "measure_id": "M2", "measure_title": "油茶种植奖补", "category_primary": "产业帮扶",
                "category_secondary": "特色种植", "matched_reasons": ["[发展意愿增补] 计划种植油茶"],
                "willingness_assisted": True, "willingness_tag": "未来发展意愿辅助推荐",
                "beneficiaries": [{"role_name": "李某（配偶）"}], "eligibility_status": "MATCHED_CONDITIONS",
            },
            {
                "measure_id": "M3", "measure_title": "城乡居民医疗救助", "category_primary": "健康帮扶",
                "category_secondary": "医疗救助", "matched_reasons": ["患有大病"],
                "beneficiaries": [{"role_name": "张某（户主）"}], "eligibility_status": "MATCHED_CONDITIONS",
            },
        ],
        "policy_leads": [],
        "pending_questions": [],
        "coverage_gaps": [],
    }

    # 模拟大模型漏掉了「产业帮扶」大类，同时在首句只写了「健康帮扶」，还多编了一个「搬迁」大类
    imperfect_llm = (
        "该户为莲花县监测对象，共2人，核心困难因病，综合研判匹配以下健康帮扶帮扶政策，因人施策如下：\n"
        "【健康帮扶】\n"
        "张某（户主）：患大病，匹配城乡居民医疗救助，减轻医疗自付负担。\n"
        "【搬迁】\n"
        "整户：无需搬迁，匹配搬迁政策。"
    )
    fixed = _enforce_labor_attribution_guard(imperfect_llm, fg["household_facts"], family_group=fg)
    lines = [ln.strip() for ln in fixed.splitlines() if ln.strip()]
    first_line = lines[0]
    section_headers = [
        m.group(1) for ln in lines[1:]
        for m in [re.fullmatch(r"【([^】]+)】", ln)]
        if m
    ]
    assert section_headers == ["综合保障", "产业帮扶", "健康帮扶"]
    assert "综合研判匹配以下综合保障、产业帮扶、健康帮扶等帮扶政策" in first_line
    assert "【搬迁】" not in fixed
    assert "未来发展意愿辅助推荐" in fixed
    assert "特色种植子类" in fixed

    det = build_deterministic_attribution(fg)
    det_lines = [ln.strip() for ln in det.splitlines() if ln.strip()]
    det_headers = [
        m.group(1) for ln in det_lines[1:]
        for m in [re.fullmatch(r"【([^】]+)】", ln)]
        if m
    ]
    assert det_headers == ["综合保障", "产业帮扶", "健康帮扶"]
    assert "综合研判匹配以下综合保障、产业帮扶、健康帮扶等帮扶政策" in det_lines[0]
    assert "未来发展意愿辅助推荐" in det


def test_shared_recommendation_table_renders_concise_policy_benefit_and_targets():
    """主前端与测试子平台共用的推荐表组件应精简展示：政策名称 + 补助 + 符合对象，不使用“福利”词汇且不堆砌冗长说明。"""
    table_src = (ROOT / "frontend" / "src" / "components" / "FamilyRecommendationsTable.vue").read_text(encoding="utf-8")
    assert "conciseRowSegments" in table_src
    assert "eligibleTargetsLabel" in table_src
    assert "`补助${amt}`" in table_src
    assert "福利：" not in table_src
    assert "符合对象：${eligibleTargetsLabel(item)}" in table_src
    assert "willingness_tag" in table_src
    assert "对症说明：" not in table_src
    assert "实施部门：" not in table_src
    assert "按政策分档核定" not in table_src
