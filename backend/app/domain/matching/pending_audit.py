"""待核验自检：区分“假核验”和“真缺信息”。

中文说明：
推荐链路里被判为“待核验”的政策，必须能回答一个问题——缺的到底是家庭没提供的信息，
还是代码没读出来的信息。本模块把待核验政策拆到条件叶子，逐条比对家庭事实：
- 字段在家庭事实里已有值，却仍判 UNKNOWN → 假核验（代码问题，需修代码）；
- 字段确实没有值 → 真缺信息（应提示农户补录）。

调用方：
1）推荐服务在每次评估后自动调用，把结果写入 pipeline_trace.verification_audit 并告警；
2）scripts/audit_pending_verifications.py 用于离线全库审计。
"""

from __future__ import annotations

from typing import Any, Optional

from app.domain.matching.rule_engine import DeterministicRuleEngine


def iter_condition_leaves(node: Any):
    """递归产出条件树中的叶子条件（含 field/op 的节点）。"""
    if not isinstance(node, dict):
        return
    if "field" in node:
        yield node
        return
    for key in ("all", "any"):
        for child in node.get(key) or []:
            yield from iter_condition_leaves(child)
    if node.get("not"):
        yield from iter_condition_leaves(node["not"])


def _is_blank(value: Any) -> bool:
    """判断事实取值是否为空（None/空串/空列表/空字典）。"""
    return value is None or value == "" or value == [] or value == {}


def fact_value_present(field: str, family_facts: dict[str, Any]) -> bool:
    """判断家庭事实中是否已存在该条件所需字段的值。

    person.* 只要任一成员有值即视为“家庭信息里有”，用于区分假核验与真实缺失。
    """
    scope, _, key = field.partition(".")
    if scope == "family":
        return key in family_facts and not _is_blank(family_facts.get(key))
    if scope == "person":
        for member in family_facts.get("members") or []:
            if not _is_blank(member.get(key)):
                return True
        return False
    return False


def audit_pending_rule(
    rule_json: dict[str, Any],
    family_facts: dict[str, Any],
) -> list[dict[str, Any]]:
    """审计单条规则中判不出结果的条件，标记该字段在家庭事实里是否已有值。

    返回 [{field, label, missing, has_value, required_level, member}]；
    has_value=True 的条目即为“假核验嫌疑”，应通过修代码消除，而不是向农户追问。
    """
    members = family_facts.get("members") or []
    details: list[dict[str, Any]] = []
    seen: set[str] = set()
    for group in (rule_json.get("eligibility") or {}, rule_json.get("exclusions") or {}):
        for cond in iter_condition_leaves(group):
            field = str(cond.get("field") or "")
            if not field or field in seen:
                continue
            subjects: list[Optional[dict[str, Any]]] = [None]
            if field.startswith("person."):
                subjects = members or [None]
            for member in subjects:
                try:
                    truth, _reason, missing = DeterministicRuleEngine._eval_single_condition(
                        cond, family_facts, member
                    )
                except (KeyError, TypeError, ValueError):
                    # 脏规则/不支持字段：按“规则不可执行”记录，交由人工复核
                    details.append({
                        "field": field,
                        "label": cond.get("label") or field,
                        "missing": "规则字段无法评估",
                        "has_value": fact_value_present(field, family_facts),
                        "required_level": cond.get("required_level"),
                    })
                    seen.add(field)
                    break
                if truth == "UNKNOWN":
                    details.append({
                        "field": field,
                        "label": cond.get("label") or field,
                        "missing": missing or "",
                        "has_value": fact_value_present(field, family_facts),
                        "required_level": cond.get("required_level"),
                        "member": (member or {}).get("role_name"),
                    })
                    seen.add(field)
                    break
    return details
