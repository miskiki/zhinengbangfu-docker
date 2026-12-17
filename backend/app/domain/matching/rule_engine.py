"""确定性政策资格规则引擎。

中文说明：基于白名单算子解释政策条件，输出 TRUE/FALSE/UNKNOWN 三值资格结论，不执行任意代码。
"""

import re
from typing import Any

from app.domain.matching.policy_conditions import evaluate_policy_fact
from app.domain.matching.policy_taxonomy import (
    crops_semantically_match,
    is_non_crop_industry_placeholder,
)
from app.domain.matching.poverty_causes import normalize_poverty_cause_list
from app.domain.matching.recommendations import DEFAULT_AID_IDENTITIES
from app.domain.matching.regions import is_town_scope, region_verdict, unresolvable_scopes


def _iter_leaf_conditions(node: Any):
    """递归产出条件树中的叶子条件（含 field/op 的节点），供静态检查复用。"""
    if not isinstance(node, dict):
        return
    if "field" in node:
        yield node
        return
    for key in ("all", "any"):
        for child in node.get(key) or []:
            yield from _iter_leaf_conditions(child)
    if node.get("not"):
        yield from _iter_leaf_conditions(node["not"])


def _is_disability_condition(node):
    """判断单个条件节点是否与“残疾”相关。

    输入为条件字典；当字段属于残疾专项字段，或取值全部包含“残疾”字样时返回 True。
    """
    field = node["field"]
    if field in {"person.disability_certified", "person.disability_level", "person.disability_type"}:
        return True
    values = node.get("value")
    return (
        field in {"person.health_status", "person.special_tags", "family.identities"}
        and bool(values)
        and all("残疾" in str(value) for value in (values if isinstance(values, list) else [values]))
    )


def _has_disability_evidence(subject):
    """判断主体（成员或家庭）是否存在残疾证据。

    综合残疾证、残疾等级/类型以及健康、特殊、身份标签判断；以“无/未/非/不”开头的否定标签不计入。
    """
    tags = [*(subject.get("health_tags") or []), *(subject.get("special_tags") or []),
            *(subject.get("identities") or [])]
    # 以“无/未/非/不”开头的标签表示明确否定，不能作为残疾证据，否则会把无残疾家庭误判为待核实
    return bool(
        subject.get("disability_certified") is True or subject.get("disability_level")
        or subject.get("disability_type") or any("残疾" in tag and not tag.startswith(("无", "未", "非", "不")) for tag in tags)
    )


class DeterministicRuleEngine:
    """
    确定性资格规则引擎（三值逻辑 TRUE / FALSE / UNKNOWN）：
    - 严格遵守第5章要求：不执行任意代码，只解释白名单算子；
    - 个人级政策（scope=PERSON）对每位家庭成员独立评估整组条件，绝不将不同成员的部分条件拼凑；
    - 区分政策属性（普惠/倾斜）与资格核验状态（MATCHED_CONDITIONS / PENDING_FACTS / NOT_MATCHED / POLICY_UNVERIFIED）。
    """

    @staticmethod
    def _is_complete_profile(family_facts: dict[str, Any]) -> bool:
        """判断当前家庭档案是否属于结构化/完整画像（避免对已明确无残疾/非困难的家庭误报待核实）。"""
        if any(
            family_facts.get(k) is not None
            for k in ("household_size", "annual_household_income", "annual_per_capita_income")
        ):
            return True
        if family_facts.get("has_student") is False:
            return True
        for m in family_facts.get("members") or []:
            if m.get("age") is not None and (m.get("labor_capacity") is not None or "health_tags" in m):
                return True
        return False

    @classmethod
    def evaluate_measure(
        cls,
        *,
        rule_json: dict[str, Any],
        approval_state: str,
        family_facts: dict[str, Any],
        ask_unrelated_disability: bool = True,
    ) -> dict[str, Any]:
        """评估某条措施对家庭的资格结论。

        输入规则 JSON、审批状态、家庭事实及是否追问无关残疾；返回含 verdict、
        eligibility_status、eligibility_label、missing_fields、matched_reasons 的字典。
        规则未审批/有来源阻塞时返回 POLICY_UNVERIFIED；结构非法时返回“规则需人工复核”。
        """
        # 未审批或来源存在阻塞项的规则不能作为资格依据，只能标记为待校核，避免误判为不符合
        if not rule_json or approval_state != "APPROVED" or rule_json.get("source_blockers"):
            return {
                "verdict": "UNKNOWN",
                "eligibility_status": "POLICY_UNVERIFIED",
                "eligibility_label": "政策来源待校核" if (rule_json or {}).get("source_blockers") else "规则待校核",
                "missing_fields": (rule_json or {}).get("source_blockers", []),
                "matched_reasons": [],
            }

        eligibility = rule_json.get("eligibility") or {}
        exclusions = rule_json.get("exclusions") or {}
        # 政策侧硬伤优先拦截：属地范围是“省级重点帮扶县”这类无法落到具体区县的占位时，
        # 无论家庭怎么补录都无法回答，应标为“政策规则待校核”，不能变成农户的待核验事项。
        unresolved_regions = cls._unresolvable_region_scopes(eligibility)
        if unresolved_regions:
            return {
                "verdict": "UNKNOWN",
                "eligibility_status": "POLICY_UNVERIFIED",
                "eligibility_label": "政策属地口径待校核",
                "missing_fields": [f"政策属地范围未落到具体区县：{'、'.join(unresolved_regions)[:40]}"],
                "matched_reasons": [],
            }
        invalid = {
            "verdict": "UNKNOWN",
            "eligibility_status": "POLICY_UNVERIFIED",
            "eligibility_label": "规则需人工复核",
            "missing_fields": [],
            "matched_reasons": [],
        }
        try:
            fields = cls._condition_fields(eligibility) | cls._condition_fields(exclusions)
            if not fields or rule_json.get("scope", "FAMILY") not in ("PERSON", "FAMILY"):
                return invalid
            person_fields = {field for field in fields if field.startswith("person.")}
            if person_fields and rule_json.get("scope") == "FAMILY":
                return invalid

            members = [
                {**member, "member_ref_id": member.get("member_ref_id") or f"P{offset:02d}"}
                for offset, member in enumerate(family_facts.get("members") or [], 1)
            ]
            # 无成员明细时：个人级条件多于一个字段才用空成员占位，让评估能逐项产出待核验字段；否则按家庭级兜底（member=None）评估
            subjects = members or ([{}] if len(person_fields) > 1 else [None])
            if not person_fields:
                subjects = [None]

            matched, pending = [], []
            for member in subjects:
                ask_disability = ask_unrelated_disability or _has_disability_evidence(member or family_facts)
                result = cls._evaluate_group(eligibility, family_facts, member, ask_disability)
                if any(exclusions.values()):
                    excluded = cls._evaluate_group(exclusions, family_facts, member, ask_disability)
                    # 排除条件命中意味着“不符合”，因此对排除组结果取反后再与资格条件合并
                    reversed_truth = {"TRUE": "FALSE", "FALSE": "TRUE", "UNKNOWN": "UNKNOWN"}
                    result = cls._combine(
                        [result, (reversed_truth[excluded[0]], [], excluded[2])], all_required=True,
                    )
                truth, reasons, missing = result
                if member:
                    name = member.get("role_name") or "家庭成员"
                    reasons = [f"[{name}] {reason}" for reason in reasons]
                if truth == "TRUE":
                    matched.append((reasons, member))
                elif truth == "UNKNOWN":
                    pending.append((reasons, missing, member))

            if matched:
                verdict = cls._summarize_verdict(
                    False, list(dict.fromkeys(reason for reasons, _ in matched for reason in reasons)), [], approval_state,
                )
                if verdict["verdict"] == "TRUE":
                    verdict["beneficiaries"] = [
                        {"member_ref_id": member.get("member_ref_id"), "role_name": member.get("role_name")}
                        for _, member in matched if member
                    ]
                return verdict
            if pending:
                # 优先选择带有明确缺失字段的分支（避免无字段可问的 UNKNOWN 被直接判为不符），再取缺失项最少者；同分时保留匹配理由更多的分支
                best_key = lambda pair: (not pair[1], len(pair[1]), -len(pair[0]))
                reasons, missing, pending_member = min(pending, key=best_key)
                if not missing:
                    return cls._summarize_verdict(True, [], [], approval_state)
                verdict = cls._summarize_verdict(False, reasons, missing, approval_state)
                if pending_member and pending_member.get("role_name"):
                    best_score = best_key((reasons, missing, pending_member))
                    tied_members = [
                        m for r, ms, m in pending
                        if m and m.get("role_name") and best_key((r, ms, m)) == best_score and ms == missing
                    ]
                    seen_refs: set[str] = set()
                    beneficiaries = []
                    for m in tied_members:
                        ref_key = m.get("member_ref_id") or m.get("role_name")
                        if ref_key not in seen_refs:
                            seen_refs.add(ref_key)
                            beneficiaries.append({"member_ref_id": m.get("member_ref_id"), "role_name": m.get("role_name")})
                    verdict["beneficiaries"] = beneficiaries
                return verdict
            return cls._summarize_verdict(True, [], [], approval_state)
        except (KeyError, TypeError, ValueError, RecursionError):
            # 规则结构异常（字段缺失、类型不符、嵌套过深等）统一降级为“需人工复核”，避免单条脏规则中断整批匹配
            return invalid

    @classmethod
    def _unresolvable_region_scopes(cls, eligibility: dict[str, Any]) -> list[str]:
        """收集无法落到具体区县的政策属地占位（如“省级乡村振兴重点帮扶县及政策延伸县”）。

        返回去重后的占位文本；为空表示属地条件可正常判定。
        """
        found: list[str] = []
        for cond in _iter_leaf_conditions(eligibility):
            if cond.get("field") != "family.region" or cond.get("op") != "REGION_APPLIES":
                continue
            raw = cond.get("value")
            scopes = raw if isinstance(raw, list) else [raw]
            for scope in unresolvable_scopes([str(s) for s in scopes if s]):
                if scope not in found:
                    found.append(scope)
        return found

    @classmethod
    def _condition_fields(cls, node: dict[str, Any]) -> set[str]:
        """收集条件树中引用的全部字段名。

        同时校验节点结构：只允许白名单算子与 all/any/not/label 组合；结构非法时抛 ValueError。
        """
        if not isinstance(node, dict):
            raise ValueError("Invalid policy condition node")
        if "field" in node or "op" in node:
            if not node.get("field") or node.get("op") not in {
                "REGION_APPLIES", "IN", "EQ", "NOT_EQ", "NEQ", "BETWEEN", "GTE", "GT", "LTE",
            }:
                raise ValueError("Invalid policy condition")
            return {node["field"]}
        if not set(node) <= {"all", "any", "not", "label"}:
            raise ValueError("Invalid policy condition group")
        fields: set[str] = set()
        for key in ("all", "any"):
            for child in node.get(key, []):
                fields.update(cls._condition_fields(child))
        if node.get("not"):
            fields.update(cls._condition_fields(node["not"]))
        return fields

    @classmethod
    def _evaluate_group(cls, node, facts, member, ask_disability):
        """递归评估条件组，返回 (三值结论, 命中理由列表, 缺失字段列表)。

        node 为单个条件或 all/any/not 组合节点；ask_disability 控制无残疾证据时是否追问残疾相关字段。
        """
        if "field" in node:
            truth, reason, missing = cls._eval_single_condition(node, facts, member)
            if truth == "UNKNOWN" and node.get("required_level") == "SOFT_VERIFY":
                # 软性核验条件（如“因病致贫风险”“医疗与健康需求”）在证据缺失时按通过处理：
                # 既不生成待核验追问，也不阻断资格结论。否则 required_level 形同虚设，
                # 整条政策会因一个软条件长期停留在“待核验”。
                return "TRUE", [], []
            ask = truth == "UNKNOWN" and (ask_disability or not _is_disability_condition(node))
            return truth, [reason] if reason else [], [missing or node["field"]] if ask else []
        results = [cls._evaluate_group(child, facts, member, ask_disability) for child in node.get("all", [])]
        if node.get("any"):
            results.append(cls._combine(
                [cls._evaluate_group(child, facts, member, ask_disability) for child in node["any"]], all_required=False,
            ))
        if node.get("not"):
            truth, _, missing = cls._evaluate_group(node["not"], facts, member, ask_disability)
            results.append(({"TRUE": "FALSE", "FALSE": "TRUE", "UNKNOWN": "UNKNOWN"}[truth], [], missing))
        return cls._combine(results, all_required=True)

    @staticmethod
    def _combine(results, *, all_required):
        """按 AND（all_required=True）或 OR（False）合并多个三值结果。

        返回 (合并结论, 去重后的理由, 待核验字段)；AND 遇 FALSE 即 FALSE，OR 遇 TRUE 即 TRUE。
        """
        terminal = "FALSE" if all_required else "TRUE"
        if any(truth == terminal for truth, _, _ in results):
            truth = terminal
        elif any(truth == "UNKNOWN" for truth, _, _ in results):
            truth = "UNKNOWN"
        else:
            truth = "TRUE" if all_required else "FALSE"
        return (
            truth,
            list(dict.fromkeys(reason for state, reasons, _ in results
                               if state != "FALSE" and (all_required or state == "TRUE" or truth == "UNKNOWN")
                               for reason in reasons)),
            DeterministicRuleEngine._missing_conditions(results, all_required) if truth == "UNKNOWN" else [],
        )

    @staticmethod
    def _missing_conditions(results, all_required):
        """汇总待核验字段，供前端提示用户补充信息。

        AND 场景合并所有缺失项；OR 场景仅一个分支时直接返回其字段，多分支时合并为“满足任一条件”的选项文案。
        AND 场景下若某个未知分支没有可追问字段，则整体返回空列表（无法靠补充字段消除未知）。
        """
        branches = [list(dict.fromkeys(missing)) for state, _, missing in results if state == "UNKNOWN"]
        if all_required and any(not branch for branch in branches):
            return []
        branches = [branch for branch in branches if branch]
        if all_required or len(branches) <= 1:
            return list(dict.fromkeys(field for branch in branches for field in branch))
        options = list(dict.fromkeys("、".join(branch) for branch in branches if branch))
        return ["满足任一条件：" + " 或 ".join(options)] if options else []

    @classmethod
    def _eval_single_condition(
        cls,
        cond: dict[str, Any],
        family_facts: dict[str, Any],
        member: dict[str, Any] | None,
    ) -> tuple[str, str, str]:
        """评估单个叶子条件，返回 (TRUE/FALSE/UNKNOWN, 命中理由, 缺失字段)。

        cond 为含 field/op/label/value 的条件；family_facts 为家庭事实，member 为当前评估成员（家庭级条件可为 None）。
        命中理由用于展示，缺失字段仅在 UNKNOWN 且有追问必要时返回。
        """
        op = cond.get("op", "")
        field = cond.get("field", "")
        label = cond.get("label", field)
        expected = cond.get("value")

        # 1. 属地判断（支持区县与乡镇/街道精细核验，防止跨县/跨乡串用）
        if op == "REGION_APPLIES":
            fam_reg = family_facts.get("region") or "江西省"
            fam_town = family_facts.get("town")
            allowed_regs = expected if isinstance(expected, list) else [str(expected or "")]
            verdict = region_verdict(
                fam_reg, allowed_regs, family_town=fam_town, issue_region=cond.get("issue_region"),
            )
            if verdict == "TRUE":
                loc_disp = f"{fam_reg or ''}{fam_town or ''}" if fam_town and any(is_town_scope(r) for r in allowed_regs) else (fam_reg or "")
                return verdict, f"属地符合（{loc_disp}）", ""
            if verdict == "UNKNOWN":
                if any(is_town_scope(r) for r in allowed_regs):
                    town_preview = "、".join(allowed_regs[:4]) + ("等" if len(allowed_regs) > 4 else "")
                    return verdict, "", f"家庭所在乡镇/街道（政策仅限：{town_preview}）"
                return verdict, "", f"家庭所属的市或县（该措施适用：{','.join(allowed_regs[:3])}）"
            return verdict, "", ""

        # 2. 家庭身份认定判断
        if field == "family.identities":
            fam_ids: list[str] = list(family_facts.get("identities") or [])
            allowed_ids: list[str] = expected if isinstance(expected, list) else [str(expected)]
            if "ALL_HOUSEHOLDS" in allowed_ids:
                return "TRUE", "适用范围覆盖一般农户及帮扶对象", ""
            if family_facts.get("household_dibao_absent") is True:
                allowed_ids = [identity for identity in allowed_ids if identity != "低保对象"]
                if not allowed_ids:
                    return "FALSE", "", ""
            if family_facts.get("household_tek_absent") is True:
                allowed_ids = [identity for identity in allowed_ids if identity != "特困人员"]
                if not allowed_ids:
                    return "FALSE", "", ""
            if family_facts.get("_is_excluded_from_monitoring") is True:
                allowed_ids = [identity for identity in allowed_ids if identity != "监测对象(防止返贫致贫对象)"]
                if not allowed_ids:
                    return "FALSE", "", ""
            scoped_fam_ids = fam_ids
            if member is not None and fam_ids:
                individual_fields = {"低保对象": "receives_dibao", "特困人员": "receives_tek"}
                member_only = family_facts.get("member_only_identities") or []
                scoped_fam_ids = [
                    identity for identity in fam_ids
                    if identity not in member_only or member.get(individual_fields.get(identity)) is True
                ]
            hit = [i for i in scoped_fam_ids if i in allowed_ids]
            if hit:
                explicit_ids = set(family_facts.get("_explicit_identities") or [])
                if (
                    family_facts.get("_default_monitor_injected") is True
                    and hit[0] == "监测对象(防止返贫致贫对象)"
                    and "监测对象(防止返贫致贫对象)" not in explicit_ids
                ):
                    non_default = [i for i in hit if i != "监测对象(防止返贫致贫对象)"]
                    if non_default:
                        return "TRUE", f"身份符合（{non_default[0]}）", ""
                    return "TRUE", "符合帮扶政策适用范围", ""
                return "TRUE", f"身份符合（{hit[0]}）", ""
            if family_facts.get("_is_aid_target_household") is True and not family_facts.get("_is_confirmed_normal"):
                default_hits = [i for i in DEFAULT_AID_IDENTITIES if i in allowed_ids]
                if default_hits:
                    if family_facts.get("_default_monitor_injected") is True:
                        return "TRUE", "符合帮扶政策适用范围", ""
                    return "TRUE", f"帮扶对象身份符合（{default_hits[0]}）", ""
            if fam_ids:
                pass
            ambiguous_ids = [
                i for i in (family_facts.get("_ambiguous_identities") or [])
                if not (i == "低保对象" and family_facts.get("household_dibao_absent") is True)
                and not (i == "特困人员" and family_facts.get("household_tek_absent") is True)
                and not (i == "监测对象(防止返贫致贫对象)" and family_facts.get("_is_excluded_from_monitoring") is True)
                and not (
                    family_facts.get("_is_aid_target_household") is True
                    and not family_facts.get("_is_confirmed_normal")
                    and i in DEFAULT_AID_IDENTITIES
                )
            ]
            amb_hits = [i for i in ambiguous_ids if i in allowed_ids]
            if amb_hits:
                return "UNKNOWN", "", f"请核实是否已正式认定为「{'/'.join(amb_hits[:2])}」"
            if not fam_ids:
                if family_facts.get("_is_confirmed_normal") or family_facts.get("_is_excluded_from_monitoring"):
                    return "FALSE", "", ""
                if cls._is_complete_profile(family_facts):
                    allowed_ids = [i for i in allowed_ids if i not in ("特困人员", "孤儿/困境儿童", "残疾人")]
                    if not allowed_ids:
                        return "FALSE", "", ""
                return "UNKNOWN", "", f"困难/帮扶身份认定情况（如{'/'.join(allowed_ids[:2])}）"
            if cls._is_complete_profile(family_facts) or "特困人员" in allowed_ids:
                return "FALSE", "", ""
            return "UNKNOWN", "", f"是否具备「{'/'.join(allowed_ids[:2])}」认定身份"

        # 3. 年龄区间判断 (成员级或家庭最高/相关成员年龄)
        if field == "person.age":
            age_val = member.get("age") if member is not None else None
            if age_val is None and member is None:
                ages = [m.get("age") for m in (family_facts.get("members") or []) if m.get("age") is not None]
                # 家庭级条件只有在成员年龄唯一可确定时才采用；多人年龄不同无法代表全家，按待核验处理
                age_val = ages[0] if len(ages) == 1 else None
            if age_val is None:
                return "UNKNOWN", "", label
            low = cond.get("min", 0)
            high = cond.get("max", 150)
            if op == "BETWEEN":
                if low <= age_val <= high:
                    return "TRUE", f"年龄符合（{age_val}岁，要求{low}-{high}岁）", ""
                return "FALSE", "", ""
            if op == "GTE":
                if age_val >= low:
                    return "TRUE", f"年龄符合（{age_val}岁 ≥ {low}岁）", ""
                return "FALSE", "", ""

        # 4. 健康状况判断（若全家均未提及对应疾病/残疾，直接判 FALSE，避免对无残疾家庭提示“待核实残疾”）
        if field == "person.health_status":
            health_tags = (
                member.get("health_tags")
                if member is not None
                else family_facts.get("health_tags") or []
            )
            allowed = expected if isinstance(expected, list) else [str(expected)]
            if member and "残疾" in allowed and (
                member.get("disability_level") or member.get("disability_type") or member.get("disability_certified") is True
            ):
                return "TRUE", "成员档案明确记载残疾情况", ""
            all_fam_health = set(family_facts.get("health_tags") or []) | {
                tag
                for m in (family_facts.get("members") or [])
                for tag in (m.get("health_tags") or [])
            }
            if health_tags and any(h in allowed for h in health_tags):
                return "TRUE", f"健康状况匹配（{'/'.join(health_tags)}）", ""
            if member is not None and (member.get("explicit_healthy") is True or bool(member.get("health_tags"))):
                return "FALSE", "", ""
            if not any(h in allowed for h in all_fam_health):
                return "FALSE", "", ""
            return "UNKNOWN", "", label

        # 5. 劳动能力判断（明确不符时判 FALSE，避免无劳动力成员误触发就业/创业政策）
        if field == "person.labor_capacity":
            labor = (
                member.get("labor_capacity")
                if member is not None
                else family_facts.get("labor_capacity")
            )
            allowed = expected if isinstance(expected, list) else [str(expected)]
            if not labor and member is not None and member.get("employment_status") == "NO_LABOR":
                labor = "丧失劳动力,无劳动力"
            if not labor:
                if member is not None and (
                    member.get("is_student") is True
                    or (member.get("age") is not None and member["age"] < 16)
                ):
                    # 在校学生和未满 16 周岁成员通常不具备劳动能力，直接判不符，避免误触发就业/创业类政策
                    return "FALSE", "", ""
                return "UNKNOWN", "", "成员劳动能力认定情况"
            labor_set = {x.strip() for x in str(labor).split(",") if x.strip()}
            if labor_set.intersection(allowed):
                return "TRUE", f"劳动能力匹配（{labor}）", ""
            return "FALSE", "", ""

        # 5b. 强专属窄受众守卫（新生儿、孕产妇、孤儿、艾滋病儿童、水库移民、计生特殊、高校毕业生、重度残疾等）
        if field == "person.special_tags":
            if member is None:
                return "UNKNOWN", "", label
            allowed = expected if isinstance(expected, list) else [str(expected)]
            all_tags = set(member.get("special_tags") or [])
            # 补充由成员/家庭结构化属性直接推导出的特殊标签
            mem_health = set(member.get("health_tags") or [])
            mem_age = member.get("age")
            fam_ids = set(family_facts.get("identities") or [])
            if "孤儿/困境儿童" in fam_ids:
                all_tags.add("孤儿/事实无人抚养")
            if "高校毕业生" in fam_ids:
                all_tags.add("高校毕业生")
            if (mem_age is not None and mem_age == 0) or member.get("newborn") is True or member.get("birth_age_hours") is not None:
                all_tags.add("新生儿")
            if member.get("pregnant") is True or member.get("gestational_weeks") is not None:
                all_tags.add("孕产妇/备孕")
            if "残疾" in mem_health and mem_age is not None and mem_age < 18:
                all_tags.add("残疾儿童")
            level = member.get("disability_level")
            if level in (1, 2) or (level is None and any("重度" in h or "一级" in h or "二级" in h for h in mem_health)):
                all_tags.add("重度残疾")
            if level in (3, 4):
                all_tags.discard("重度残疾")
            # 失能/半失能仅由明确失能/瘫痪/卧床/不能自理证据触发，严禁从普通老龄或弱劳动力推定
            mem_diag = str(member.get("diagnosis") or "")
            if re.search(r"(?:半|部分|完全|重度)?失能|失智|瘫痪|长期卧床|不能自理|植物人", f"{' '.join(mem_health)} {mem_diag}"):
                all_tags.add("失能/半失能")
            # 家庭结构硬校验：户内有儿子（之子/儿子/长子/次子/三子）绝不可能属于二女户/独女户
            has_son = bool(family_facts.get("has_son")) or any(
                re.search(r"(?:^|[（(])(?:之子|儿子|长子|次子|三子)(?:$|[）)])", str(m.get("role_name") or m.get("base_role") or ""))
                for m in (family_facts.get("members") or [])
                if isinstance(m, dict)
            )
            if has_son:
                all_tags.discard("计生二女户/独女户")
            hit = [t for t in all_tags if t in allowed]
            if hit:
                return "TRUE", f"特定受众符合（{hit[0]}）", ""
            return "FALSE", "", ""

        # 6. 致贫/返贫风险类型（双方先归一到官方 10 项，再做集合精确比较）
        if field == "family.poverty_causes":
            causes = normalize_poverty_cause_list(family_facts.get("poverty_causes") or [])
            allowed = normalize_poverty_cause_list(
                expected if isinstance(expected, list) else [str(expected)]
            )
            if not causes:
                if cls._is_complete_profile(family_facts):
                    return "FALSE", "", ""
                return "UNKNOWN", "", label
            if set(causes) & set(allowed):
                return "TRUE", f"风险类型契合（{'/'.join(causes)}）", ""
            if cls._is_complete_profile(family_facts):
                return "FALSE", "", ""
            return "UNKNOWN", "", label

        # 7. 专项事实核验（参保、务工、在校学生、学段、医疗、住房、产业、种养品种）
        if field == "person.pension_insurance_enrolled":
            val = (
                member.get("pension_insurance_enrolled")
                if member is not None
                else family_facts.get("pension_insurance_enrolled")
            )
            if val is True:
                return "TRUE", "已参加城乡居民基本养老保险", ""
            if val is False:
                return "FALSE", "", ""
            # 已按月领取养老金 ⇒ 必然已参加城乡居民基本养老保险。
            # 这是制度前提（未参保无法产生待遇发放），不是推断，故不再回问“参保状态”。
            receiving = (
                member.get("receives_pension") if member is not None
                else family_facts.get("receives_pension")
            )
            if receiving is True:
                return "TRUE", "已按月领取城乡居民基本养老保险待遇（参保状态已明确）", ""
            if member is not None and (
                member.get("is_student") is True
                or (member.get("age") is not None and member["age"] < 16)
            ):
                return "FALSE", "", ""
            return "UNKNOWN", "", "城乡居民养老保险参保状态"

        if field == "person.migrant_worker":
            subj = member if member is not None else family_facts
            val = subj.get("confirmed_out_of_province_work")
            if val is True:
                return "TRUE", "已提供省外务工就业事实", ""
            if val is False:
                return "FALSE", "", ""
            if member is not None and (
                member.get("is_student") is True
                or member.get("currently_unemployed") is True
                or member.get("home_activity") is True
                or member.get("labor_capacity") == "丧失劳动力,无劳动力"
                or (member.get("age") is not None and (member["age"] < 16 or member["age"] >= 70))
            ):
                return "FALSE", "", ""
            if subj.get("work_location") == "省外":
                return "UNKNOWN", "", "省外稳定务工时长是否符合政策规定月数"
            return "UNKNOWN", "", "是否在省外稳定务工满规定月数"

        if field == "person.is_student":
            val = (
                member.get("is_student")
                if member is not None
                else family_facts.get("has_student")
            )
            if val is None and member is not None:
                if member.get("education_stages"):
                    val = True
                elif member.get("age") is not None and member["age"] < 3:
                    # 0-2岁婴幼儿不可能在校就读，直接认定为非在校学生
                    val = False
            if op in ("NOT_EQ", "NEQ") and expected is True:
                if val is True:
                    return "FALSE", "", ""
                if val is False:
                    return "TRUE", "非在校学生", ""
                return "UNKNOWN", "", "是否在校就读"
            if val is True:
                return "TRUE", "家庭有在校就读学生", ""
            if (
                val is False
                or (val is None and family_facts.get("has_student") is False)
            ):
                return "FALSE", "", ""
            return "UNKNOWN", "", "在校就读学段及正式学籍信息"

        if field == "person.education_stage":
            allowed = expected if isinstance(expected, list) else [str(expected)]
            if member is not None:
                stages = list(member.get("education_stages") or [])
                if member.get("is_student") is False:
                    return "FALSE", "", ""
                if (
                    not stages
                    and member.get("is_student") is None
                    and (
                        (member.get("age") is not None and (member["age"] < 3 or member["age"] >= 25))
                        or member.get("employment_status") == "EMPLOYED"
                        or member.get("currently_unemployed") is True
                    )
                ):
                    return "FALSE", "", ""
            else:
                stages = list(family_facts.get("education_stages") or [])
            if stages:
                hit = [s for s in stages if s in allowed]
                if hit:
                    return "TRUE", f"就读学段匹配（{hit[0]}）", ""
                return "FALSE", "", ""
            # 若成员不是学生，直接判 FALSE
            is_stu = member.get("is_student") if member is not None else family_facts.get("has_student")
            if is_stu is False or family_facts.get("has_student") is False:
                return "FALSE", "", ""
            return "UNKNOWN", "", f"在校学生具体就读学段（政策适用：{'/'.join(allowed[:3])}）"

        if field == "family.has_medical_need":
            if family_facts.get("has_medical_need"):
                return "TRUE", "存在患病就医/医疗保障需求", ""
            if cls._is_complete_profile(family_facts):
                return "FALSE", "", ""
            return "UNKNOWN", "", "具体医疗费用支出及医保报销结算情况"

        if field == "family.has_housing_need":
            if family_facts.get("has_housing_need"):
                return "TRUE", "存在农村住房安全保障需求", ""
            if (
                family_facts.get("has_housing_need") is False
                or family_facts.get("housing_safe") is True
                or cls._is_complete_profile(family_facts)
            ):
                return "FALSE", "", ""
            return "UNKNOWN", "", "房屋危险等级鉴定及是否唯一住房情况"

        if field == "family.has_industry_need":
            if family_facts.get("has_industry_need"):
                return "TRUE", "存在农业种植/养殖产业发展意愿或规模", ""
            if cls._is_complete_profile(family_facts):
                return "FALSE", "", ""
            return "UNKNOWN", "", "具体种植/养殖品种、规模及联农带农核验情况"

        if field == "family.industry_crops":
            allowed = expected if isinstance(expected, list) else [str(expected)]
            # 历史导入规则可能把“农机购置与应用补贴/承包耕地/农业机械”等非具体品种的二级/三级分类写入 industry_crops；
            # 此类农机/耕地类条目只要家庭具备务农/耕地/产业发展事实即可通过，不再要求字面品种相等。
            if allowed and all(is_non_crop_industry_placeholder(str(a)) for a in allowed):
                if (
                    family_facts.get("has_industry_need")
                    or family_facts.get("industry_crops")
                    or family_facts.get("has_farmland")
                    or any(k in (family_facts.get("family_resources") or {}) for k in ("耕地", "林地", "水田", "旱地", "水面"))
                ):
                    return "TRUE", "具备农业生产经营或耕地/种养基础条件", ""
                return "FALSE", "", ""
            fam_crops = list(family_facts.get("industry_crops") or [])
            if fam_crops:
                hit = crops_semantically_match(fam_crops, allowed)
                if hit:
                    return "TRUE", f"种养品种匹配（{hit[0]}）", ""
                return "FALSE", "", ""
            # 家庭未提及具体品种时，不再向无明确该品种种养事实的家庭泛推单项作物奖补
            return "FALSE", "", ""

        if field == "family.has_water_need":
            if family_facts.get("has_water_need"):
                return "TRUE", "存在农村饮水安全保障需求", ""
            if cls._is_complete_profile(family_facts) or family_facts.get("has_water_need") is False:
                return "FALSE", "", ""
            return "UNKNOWN", "", "饮水安全及取水现状核验"

        if field == "family.has_disaster_need":
            # 灾害类需求只要出现任一受灾迹象即视为有需求；无任何迹象时直接判无，不进入待核验以免反复追问
            if (
                family_facts.get("has_disaster_need")
                or family_facts.get("disaster_housing_damage")
                or "因灾" in (family_facts.get("poverty_causes") or [])
            ):
                return "TRUE", "存在自然灾害受损救助需求", ""
            return "FALSE", "", ""

        return evaluate_policy_fact(cond, family_facts, member)

    @classmethod
    def _summarize_verdict(
        cls,
        has_false: bool,
        matched_reasons: list[str],
        missing_fields: list[str],
        approval_state: str,
    ) -> dict[str, Any]:
        """把三值结论包装为统一的资格结果字典。

        has_false 表示存在明确不符；无缺失字段且有命中理由时为 TRUE/MATCHED_CONDITIONS，
        否则为 UNKNOWN/PENDING_FACTS，并携带待核验字段与命中理由。
        """
        if has_false:
            return {
                "verdict": "FALSE",
                "eligibility_status": "NOT_MATCHED",
                "eligibility_label": "条件不符",
                "missing_fields": [],
                "matched_reasons": matched_reasons,
            }
        if not missing_fields and matched_reasons:
            return {
                "verdict": "TRUE",
                "eligibility_status": "MATCHED_CONDITIONS",
                "eligibility_label": "符合已知条件",
                "missing_fields": [],
                "matched_reasons": matched_reasons,
            }
        return {
            "verdict": "UNKNOWN",
            "eligibility_status": "PENDING_FACTS",
            "eligibility_label": "待核验",
            "missing_fields": missing_fields,
            "matched_reasons": matched_reasons,
        }

