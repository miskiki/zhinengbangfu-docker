import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.domain.matching import attribution as a


FAMILY_FACTS = {
    "region": "莲花县",
    "identities": ["低保对象"],
    "poverty_causes": ["因病"],
    "health_tags": ["患有大病"],
    "household_size": 2,
    "members": [
        {"role_name": "户主", "age": 72, "health_tags": ["患有大病"]},
        {"role_name": "子女", "is_student": True, "age": 16},
    ],
    "need_categories": ["健康帮扶", "义务教育保障"],
}


FG = {
    "extracted_facts_summary": "属地：莲花县 ｜ 身份：低保对象 ｜ 成员：户主(72岁,患有大病)、子女(16岁) ｜ 识别诉求：健康帮扶/义务教育保障",
    "household_facts": FAMILY_FACTS,
    "items": [{
        "measure_title": "慢性病医疗救助",
        "category_primary": "健康帮扶",
        "eligibility_label": "符合已知条件",
        "matched_reasons": ["低保身份", "患有大病"],
        "missing_fields": [],
    }, {
        "measure_title": "雨露计划补助",
        "category_primary": "义务教育保障",
        "eligibility_label": "符合已知条件",
        "matched_reasons": ["子女在读"],
        "missing_fields": [],
    }],
    "policy_leads": [{"measure_title": "困难残疾人补贴", "category_primary": "综合保障"}],
    "pending_questions": [],
}


def test_prompt_is_grasroots_officer_oriented_without_consultation_wording():
    prompt = a.ATTRIBUTION_SYSTEM_PROMPT
    assert "基层" in prompt and "研判" in prompt  # 面向基层工作人员的研判说明
    assert "主要咨询" not in prompt and "前来咨询" not in prompt  # 不把家庭描述成来咨询的人
    # 明确禁止把家庭当成咨询者（禁令中出现"咨询"字样是可以的）
    assert "严禁" in prompt and "咨询" in prompt
    assert "落到实处" in prompt or "可落地" in prompt or "落实" in prompt


def test_facts_input_does_not_label_needs_as_consultation():
    user = a.build_attribution_messages(FG)[-1]["content"]
    assert "咨询诉求" not in user
    assert "识别诉求" not in user
    assert "致困原因" in user
    assert "72" in user and "16" in user


def test_deterministic_attribution_explains_grounded_reasons_not_consultation():
    text = a.build_deterministic_attribution(FG)
    assert "咨询" not in text
    assert "您" not in text and "你" not in text
    assert "莲花县" in text and "低保" in text and "大病" in text
    # 必须逐条给出政策依据（为什么用得上）
    assert "慢性病医疗救助" in text and "低保" in text
    assert "雨露计划" in text and ("在读" in text or "子女" in text)
    assert "【健康帮扶】" in text and "匹配" in text
    assert "\n\n" not in text
    assert "建议核实" in text


def test_deterministic_attribution_uses_plain_language_for_rule_reasons():
    group = {
        **FG,
        "items": [{**FG["items"][0], "matched_reasons": ["健康状况匹配", "命中规则"]}],
    }
    text = a.build_deterministic_attribution(group)
    assert "健康状况符合" in text
    assert all(word not in text for word in ("命中", "召回", "筛中"))


def test_stream_attribution_falls_back_to_deterministic_when_model_offline():
    async def scenario():
        async def offline(db, *, messages, **kwargs):
            yield None

        with patch.object(a.ModelGateway, "chat_messages_stream", new=offline):
            parts = [p async for p in a.stream_attribution(None, FG)]
        text = "".join(parts)
        assert "慢性病医疗救助" in text and "低保" in text
        assert "您" not in text and "你" not in text

    asyncio.run(scenario())


def test_stream_attribution_streams_model_chunks_verbatim():
    async def scenario():
        async def online(db, *, messages, **kwargs):
            yield "该家庭"
            yield "为莲花县低保户，"
            yield "故推荐医疗救助。"

        with patch.object(a.ModelGateway, "chat_messages_stream", new=online):
            parts = [p async for p in a.stream_attribution(None, FG)]
        assert parts == ["该家庭", "为莲花县低保户，", "故推荐医疗救助。"]

    asyncio.run(scenario())


def test_stream_attribution_falls_back_when_technical_word_spans_chunks():
    async def scenario():
        async def online(db, *, messages, **kwargs):
            yield "根据该户实际情况，建议优先关注医疗支出。已命"
            yield "中医疗救助政策。"

        with patch.object(a.ModelGateway, "chat_messages_stream", new=online):
            parts = [p async for p in a.stream_attribution(None, FG)]
        assert parts == [a.build_deterministic_attribution(FG)]

    asyncio.run(scenario())


def test_facts_formatting_marks_healthy_member_and_negated_dibao_tekun():
    group = {
        "household_facts": {
            "region": "南昌经济技术开发区",
            "household_size": 2,
            "identities": ["残疾人"],
            "poverty_causes": ["因残"],
            "health_tags": ["残疾", "重度残疾"],
            "members": [
                {"role_name": "邓帮照（户主）", "age": 66, "health_tags": []},
                {"role_name": "江秉桃（配偶）", "age": 67, "health_tags": ["残疾", "重度残疾"], "receives_dibao": False, "receives_tek": False},
            ],
        },
        "items": [],
        "policy_leads": [],
        "pending_questions": [],
    }
    user_msg = a.build_attribution_messages(group)[-1]["content"]
    assert "帮扶身份：残疾人" in user_msg
    assert "低保对象" not in user_msg and "特困人员" not in user_msg
    assert "邓帮照（户主）（66岁，健康）" in user_msg
    assert "未享受低保" in user_msg and "未享受特困" in user_msg


def test_stream_attribution_records_trace_out_statuses():
    async def scenario():
        async def online_ok(db, *, messages, **kwargs):
            yield "该户情况清楚，建议重点核实慢性病医疗救助。"

        trace_ok: dict = {}
        with patch.object(a.ModelGateway, "chat_messages_stream", new=online_ok):
            parts_ok = [p async for p in a.stream_attribution(None, FG, trace_out=trace_ok)]
        assert "".join(parts_ok).startswith("该户情况清楚")
        assert trace_ok["status"] == "CALLED"
        assert isinstance(trace_ok["latency_ms"], float)

        async def online_guard(db, *, messages, **kwargs):
            yield "已命中医疗救助，建议核实。"

        trace_guard: dict = {}
        with patch.object(a.ModelGateway, "chat_messages_stream", new=online_guard):
            parts_guard = [p async for p in a.stream_attribution(None, FG, trace_out=trace_guard)]
        assert parts_guard == [a.build_deterministic_attribution(FG)]
        assert trace_guard["status"] == "FALLBACK_GUARD"

        async def offline(db, *, messages, **kwargs):
            yield None

        trace_off: dict = {}
        with patch.object(a.ModelGateway, "chat_messages_stream", new=offline):
            _ = [p async for p in a.stream_attribution(None, FG, trace_out=trace_off)]
        assert trace_off["status"] == "FALLBACK_OFFLINE"

    asyncio.run(scenario())


def test_attribution_includes_financial_burden_ratio_amount_beneficiaries_and_three_sections():
    rich_group = {
        "household_facts": {
            **FAMILY_FACTS,
            "annual_household_income": 50000.0,
            "annual_per_capita_income": 25000.0,
            "rigid_expenses": 15000.0,
            "retrieval_clues": {
                "already_received_benefits": ["城乡居民基本医疗保险"],
                "ambiguous_identities": [],
                "conflicts": [],
            },
        },
        "items": [{
            **FG["items"][0],
            "beneficiaries": [{"role_name": "户主"}],
            "amount_display": "合规费用分段按65%报销",
            "combination_notice": "已优先展示县级高标版本",
        }],
        "policy_leads": FG["policy_leads"],
        "pending_questions": ["请核实近一年自费票据"],
    }
    user_msg = a.build_attribution_messages(rich_group)[-1]["content"]
    assert "人均收入：25000元" in user_msg
    assert "30.0%" in user_msg
    assert "对象：户主" in user_msg
    # 归因仅保留简洁政策名称，不再向模型注入冗长的具体帮扶标准/福利细则
    assert "合规费用分段按65%报销" not in user_msg
    assert "已享待遇（注意去重）：城乡居民基本医疗保险" in user_msg

    det = a.build_deterministic_attribution(rich_group)
    assert "【户情与风险诊断】" not in det  # 旧式三段标题必须移除
    # v2.1 起归因按大类分段，健康帮扶必须出现且不含繁杂标准括号
    assert "健康帮扶" in det
    assert "慢性病医疗救助" in det
    assert "合规费用分段按65%报销" not in det
    assert "30.0%" in det and "户主" in det


