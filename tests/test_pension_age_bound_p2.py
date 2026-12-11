"""P2：代缴类政策年龄上限应与地方经办口径一致（未满60周岁）。

政策依据：
  - 江西省 2026 明白纸第42条只写"年满16周岁（不含在校学生）"，未写上限；
  - 但地方经办口径普遍限定 60 周岁以下：
      余干县"16周岁以上（非在校生）、60周岁以下"
      修水县"16-59周岁非在校生"
      三清山"年满16周岁，未满60周岁"
      抚州高新区"16-59周岁的脱贫户和监测户"
      横峰县"16岁以上，60岁以下非在校生"
  - 制度层面（国发〔2014〕8号）：60周岁是"领取"起点，缴费期至60周岁止。
  - 故代缴（缴费端）年龄区间取 16-59（闭区间），60 岁及以上应走"待遇"而非继续代缴。
"""
from pathlib import Path
from types import SimpleNamespace
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.domain.policy.qualification_rules import effective_matching_rule


def _contribution_rule(title="城乡居民基本养老保险代缴（补100元基数）"):
    version = SimpleNamespace(
        target_groups_text="低保对象、特困人员、脱贫户和防止返贫致贫对象、重度残疾人等缴费困难群体",
        conditions_text="年满16周岁（不含在校学生）、具有江西省户籍、未参加城镇职工基本养老保险",
        content_text="由县（市、区）政府按100元为基数代缴城乡居民基本养老保险费",
    )
    stored = {"schema_version": "1.2", "scope": "PERSON", "eligibility": {"all": []}}
    return effective_matching_rule(stored, title, version)


def _age_conditions(rule):
    """收集规则中所有 person.age 条件。"""
    found = []

    def walk(node):
        if not isinstance(node, dict):
            return
        if node.get("field") == "person.age":
            found.append(node)
        for key in ("all", "any", "not"):
            child = node.get(key)
            if isinstance(child, list):
                for item in child:
                    walk(item)
            elif isinstance(child, dict):
                walk(child)

    walk(rule.get("eligibility") or {})
    walk(rule.get("exclusions") or {})
    return found


def test_contribution_rule_has_age_upper_bound_below_60():
    """代缴规则必须带“未满60周岁”上限（闭区间取 59），与地方经办口径一致。"""
    age_conds = _age_conditions(_contribution_rule())
    assert age_conds, "代缴规则缺少年龄条件"
    has_upper = any(c.get("op") == "BETWEEN" and c.get("max") == 59 for c in age_conds)
    assert has_upper, f"代缴规则缺少“未满60周岁”上限：{age_conds}"


def test_contribution_rule_still_has_age_lower_bound_16():
    age_conds = _age_conditions(_contribution_rule())
    has_lower = any(
        (c.get("op") == "BETWEEN" and c.get("min") == 16) or (c.get("op") == "GTE" and c.get("min") == 16)
        for c in age_conds
    )
    assert has_lower, f"代缴规则丢失 16 周岁下限：{age_conds}"


def test_benefit_rule_has_no_age_upper_bound():
    """待遇类（含“支付终身”）不得被加 60 岁上限——待遇本身就是60岁以后的事。"""
    version = SimpleNamespace(
        target_groups_text="参加城乡居民基本养老保险的低保对象、特困人员、重度残疾人等缴费困难群体",
        conditions_text="具体代缴金额、比例和待遇金额原文未说明",
        content_text="地方政府按最低缴费档次代缴部分或全部保费；已按规定发放养老保险待遇的困难群体，支付终身",
    )
    stored = {"schema_version": "1.2", "scope": "PERSON", "eligibility": {"all": []}}
    rule = effective_matching_rule(stored, "城乡居民养老保险代缴及待遇", version)
    age_conds = _age_conditions(rule)
    assert not any(c.get("op") == "BETWEEN" and c.get("max") == 59 for c in age_conds), (
        f"待遇类政策不应有 60 岁上限：{age_conds}"
    )
