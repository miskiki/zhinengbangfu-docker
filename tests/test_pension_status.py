"""养老金状态研判回归测试（P1：停用 high_retirement_pension + 已领取不再"待核验"）。

政策依据（江西省人社厅《关于进一步做好贫困人员基本养老保险应保尽保工作的通知》）：
  - 代缴：年满16周岁（不含在校学生）、江西户籍、未参加城镇职工基本养老保险的缴费困难人员，
          由县（市、区）政府按100元基数代缴。
  - 待遇：年满60周岁、未领取国家规定基本养老保险待遇的困难人员，纳入城乡居民基本养老保险，
          按月发放待遇并支付终身。
  - 已按月领取养老金 ⇒ 必然已参加城乡居民基本养老保险，不应再问"参保状态"。
"""
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.domain.conversation.fact_admission import admit_household_facts
from app.domain.matching.rule_engine import DeterministicRuleEngine


def _pension_enrolled_rule():
    return {
        "schema_version": "1.2",
        "scope": "PERSON",
        "eligibility": {"all": [
            {"field": "person.pension_insurance_enrolled", "op": "EQ", "value": True},
        ]},
    }


def _decide(rule, *members, **facts):
    return DeterministicRuleEngine.evaluate_measure(
        rule_json=rule, approval_state="APPROVED",
        family_facts={"members": list(members), **facts},
    )


# ---------------------------------------------------------------------------
# P1-a 已按月领取养老金 ⇒ 参保状态确定为 True，不再输出"参保状态待核验"
# ---------------------------------------------------------------------------

def test_receiving_pension_member_counts_as_enrolled_not_pending():
    """已领养老金的老人，参保状态是已知事实（必然已参保），不应该是待核验。"""
    verdict = _decide(
        _pension_enrolled_rule(),
        {"role_name": "户主", "age": 68, "receives_pension": True, "labor_capacity": "无劳动力"},
    )
    assert verdict["verdict"] == "TRUE", verdict
    assert verdict["eligibility_status"] == "MATCHED_CONDITIONS"
    assert "城乡居民养老保险参保状态" not in (verdict.get("missing_fields") or [])
    assert any("领取" in reason for reason in verdict["matched_reasons"]), verdict["matched_reasons"]


def test_receiving_pension_reason_is_evidence_based():
    """理由必须写明依据（已按月领取待遇），而不是空泛的"已参加"。"""
    verdict = _decide(
        _pension_enrolled_rule(),
        {"role_name": "户主", "age": 61, "receives_pension": True},
    )
    joined = "".join(verdict["matched_reasons"])
    assert "养老金" in joined or "待遇" in joined


def test_age_over_60_without_any_pension_info_stays_pending():
    """60岁以上但档案无任何养老金信息：仍应待核验（这才是真正需要办理待遇的人）。"""
    verdict = _decide(
        _pension_enrolled_rule(),
        {"role_name": "户主", "age": 72, "labor_capacity": "无劳动力"},
    )
    assert verdict["verdict"] == "UNKNOWN"
    assert "城乡居民养老保险参保状态" in (verdict.get("missing_fields") or [])


def test_young_member_without_pension_info_stays_pending():
    """未到龄且无参保信息：应待核验是否需代缴，不能臆断为已参保。"""
    verdict = _decide(
        _pension_enrolled_rule(),
        {"role_name": "户主", "age": 45, "labor_capacity": "普通劳动力"},
    )
    assert verdict["verdict"] == "UNKNOWN"


def test_explicit_enrolled_false_still_wins_over_receiving_pension():
    """若档案明确写了未参保，则以明确事实为准（不因年龄臆断）。"""
    verdict = _decide(
        _pension_enrolled_rule(),
        {"role_name": "户主", "age": 68, "pension_insurance_enrolled": False},
    )
    assert verdict["verdict"] == "FALSE"


# ---------------------------------------------------------------------------
# P1-b high_retirement_pension 停用：户总额再高也不得拦掉个人参保事实
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("pension_amount", [18000, 19617, 30000, 48000])
def test_high_household_pension_total_no_longer_blocks_member_enrollment(pension_amount):
    """整户养老金合计再高，也不能据此推断成员是"职工养老"而跳过个人参保认定。

    真实回归样本 JX-SIM-165（吴样书/桂美英，60+人均1.5万）、
    JX-SIM-181（娄桥水，60+人均1.7万）均为城乡居民养老，曾被户总额口径误伤。
    """
    raw = (
        "江西省九江市某村村民，2人。\n"
        "吴样书，户主，68岁，健康，无劳动力。\n"
        "桂美英，配偶，66岁，健康，无劳动力。\n"
        "三、家庭收入和刚性支出：\n"
        f"家庭年收入{pension_amount}.00元，家庭人均收入{pension_amount / 2:.2f}元。具体组成：\n"
        "1.工资性收入：总收入0.00元。\n"
        f"3.转移性收入：总收入{pension_amount}元，其中：养老金或离退休金{pension_amount}元。\n"
    )
    facts, _, _ = admit_household_facts([raw])
    for member in facts["members"]:
        assert member.get("receives_pension") is True, member
        assert member.get("pension_insurance_enrolled") is True, (
            f"户养老金合计{pension_amount}不应阻断个人参保认定：{member}"
        )


def test_high_retirement_pension_flag_is_no_longer_set():
    """high_retirement_pension 直接停用：不再由金额阈值置位。"""
    from app.domain.matching.policy_conditions import extract_policy_family_facts

    facts = extract_policy_family_facts("家庭总收入182000元，其中：养老金或离退休金180000元。")
    assert facts.get("high_retirement_pension") is not True


# ---------------------------------------------------------------------------
# P1-c 端到端：60+有养老金收入的老人不再出现"参保状态"待核验
# ---------------------------------------------------------------------------

def test_end_to_end_batch_facts_pension_member_not_pending():
    from app.domain.matching.recommender_service import BatchFamilyInput, _build_batch_family_facts

    raw = (
        "九江市-都昌县-某乡-某村\n"
        "一、家庭基本情况：\n"
        "某村村民，1人。\n"
        "胡庄得，户主，73岁，残疾，肢体残疾，一级残疾，无劳动力。\n"
        "三、家庭收入和刚性支出：\n"
        "工资性收入：0元；转移性收入类型及金额：养老保险金：23000元；家庭总收入：23000元；家庭人均纯收入：23000元。\n"
    )
    _, batch_facts, _, _ = _build_batch_family_facts(BatchFamilyInput(raw_text=raw))
    member = batch_facts["members"][0]
    assert member.get("receives_pension") is True
    assert member.get("pension_insurance_enrolled") is True

    verdict = _decide(_pension_enrolled_rule(), member)
    assert verdict["verdict"] == "TRUE", verdict
    assert "城乡居民养老保险参保状态" not in (verdict.get("missing_fields") or [])
