"""系统整体帮扶规则的确定性判定与覆盖检查。

中文说明：本模块只做纯函数判定，不依赖数据库与模型。
全系统统一执行六项核心规则：
- 规则 1（按致贫原因精准匹配 + 缺口显式披露）：对症判定由 policy_fit_judge 协同完成，本模块负责覆盖校验；
- 规则 2（有劳动力未就业 / 非整户无劳动力兜底户落实开发式帮扶）：放行并提权开发式四类；
- 规则 3（整户无劳动力不安排开发式帮扶）：硬过滤排除产业/就业/公益岗/金融四类；
- 规则 4（严格基于真实输入事实与受众/学段守卫）：严禁臆测未提及特征、严禁向无对应受益人/学段/结构的家庭误推；
- 规则 5（默认监测身份仅内部匹配不对外宣称）：系统内部默认困难户按监测对象口径评估，但输入未提及/未隐含时不出现在回答描述中；
- 规则 6（待核验对象校准与单人符合即享原则）：个人级待核验必须精准指向具体候选成员并附已具备前提与核实要点，户内已有成员符合同政策/同待遇族时不再重复核验整户。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Optional

from app.domain.matching.policy_categories import DEVELOPMENT_CATEGORIES, normalize_category
from app.domain.matching.poverty_causes import CATEGORY_CAUSE_PRIOR, normalize_poverty_cause_list

# 判定"有劳动能力"的关键词：普通/技能/弱/半，四类任一即视为有劳动能力
_LABOR_KEYWORDS = ("普通劳动", "技能劳动", "弱劳动", "半劳动")


@dataclass(frozen=True)
class CoverageGap:
    """一处覆盖缺口：某条规则要求的大类/政策未被满足。"""

    rule: Literal["RULE1", "RULE2", "RULE3"]
    reason: Literal["NO_CANDIDATE", "NO_ELIGIBLE", "FILTERED_BY_RULE3"]
    message: str
    cause: Optional[str] = None
    required_categories: tuple[str, ...] = ()
    matched_categories: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        """转为可 JSON 序列化的字典。"""
        return {
            "rule": self.rule,
            "reason": self.reason,
            "message": self.message,
            "cause": self.cause,
            "required_categories": list(self.required_categories),
            "matched_categories": list(self.matched_categories),
        }


def is_whole_household_no_labor(facts: dict[str, Any]) -> bool:
    """按成员级判定整户是否无劳动力。

    判定规则（对应设计文档 3.3.4）：
    1. members 为空 -> False（无法判定，不误判为兜底户）
    2. 任一成员含 普通/技能/弱/半 劳动能力 -> False
    3. 存在劳动能力为空的成员 -> False（未知不当成无）
    4. 全部成员明确且均不含上述关键词 -> True

    注意：只读 facts["members"]，绝不读 facts["labor_capacity"]（家庭级字段不可信）。
    """
    members = facts.get("members") or []
    if not members:
        return False
    unknown = 0
    for member in members:
        labor = str(member.get("labor_capacity") or "").strip()
        if not labor:
            unknown += 1
            continue
        if any(k in labor for k in _LABOR_KEYWORDS):
            return False
    if unknown > 0:
        return False
    return True


def household_has_labor(facts: dict[str, Any]) -> bool:
    """是否存在任一普通/技能/弱/半劳动力。"""
    for member in facts.get("members") or []:
        labor = str(member.get("labor_capacity") or "").strip()
        if any(k in labor for k in _LABOR_KEYWORDS):
            return True
    return False


def household_is_unemployed(facts: dict[str, Any]) -> bool:
    """有劳动力但未务工或就业不稳定。

    判定：
    1. 无任何劳动力 -> False
    2. 全部有劳动能力成员均未就业，或无已就业成员且家庭工资性收入明确为 0 -> True
    3. 有人未就业 + 有人就业不稳 -> True
    4. 全部稳定就业 -> False
    5. 其余（含大量 unknown）-> False（无法判定时不加权重，避免误导）
    """
    if not household_has_labor(facts):
        return False

    employed = unemployed = unknown = unstable = 0
    for member in facts.get("members") or []:
        labor = str(member.get("labor_capacity") or "").strip()
        if not any(k in labor for k in _LABOR_KEYWORDS):
            continue
        status = str(member.get("employment_status") or "UNKNOWN").upper()
        if status == "EMPLOYED":
            employed += 1
        elif status == "UNEMPLOYED":
            unemployed += 1
        else:
            unknown += 1
        if str(member.get("employment_stability") or "").upper() == "UNSTABLE":
            unstable += 1

    wage_zero = False
    raw_wage = facts.get("wage_income")
    if raw_wage is not None and str(raw_wage).strip() != "":
        try:
            wage_zero = float(raw_wage) == 0.0
        except (TypeError, ValueError):
            wage_zero = False

    if employed == 0 and (unemployed > 0 or wage_zero):
        return True
    if unemployed > 0 and unstable > 0:
        return True
    if unstable > 0 and employed > 0:
        return True
    return False


def is_partial_labor_safeguard_household(facts: dict[str, Any]) -> bool:
    """判定是否为「非整户无劳动力的兜底保障户」。

    中文说明：对应规则 2 补充说明——存在普通/技能/弱/半劳动力，且具备兜底保障特征
    （低保/特困身份或致贫原因含「因缺劳动力」）的家庭，需在开发式四类中至少落实一项。
    """
    if is_whole_household_no_labor(facts) or not household_has_labor(facts):
        return False
    identities = {str(x) for x in (facts.get("identities") or [])}
    causes = set(normalize_poverty_cause_list(facts.get("poverty_causes") or []))
    return bool(identities & {"低保对象", "特困人员"} or "因缺劳动力" in causes)


def category_hit_set(items: list[dict[str, Any]], leads: list[dict[str, Any]]) -> set[str]:
    """统计正式推荐项与待核实线索中出现的已归一化大类集合。"""
    hit: set[str] = set()
    for row in list(items or []) + list(leads or []):
        cat = normalize_category(row.get("category_primary"))
        if cat:
            hit.add(cat)
    return hit


def detect_coverage_gaps(
    *,
    facts: dict[str, Any],
    items: list[dict[str, Any]],
    leads: list[dict[str, Any]],
    candidates_by_category: dict[str, int],
    cause_profiles: Optional[dict[str, list[dict[str, Any]]]] = None,
) -> list[CoverageGap]:
    """检查规则 1/2/3 的覆盖情况，产出缺口清单。

    - 规则 1：每个致贫原因是否至少命中一条"语义画像判定能服务该原因"的政策
    - 规则 2：有劳动力未就业时是否至少有一条开发式四类
    - 规则 3：整户无劳动力时是否至少有一条综合保障
    """
    gaps: list[CoverageGap] = []
    hit = category_hit_set(items, leads)
    profiles = cause_profiles or {}
    all_items = list(items or []) + list(leads or [])
    hit_measure_ids = {str(r.get("measure_id") or "") for r in all_items if r.get("measure_id")}

    # ---- 规则 1：致贫原因覆盖 ----
    # 判定口径：一个困难类别只需在其“对应帮扶大类”中命中至少一条帮扶措施即视为覆盖，
    # 不要求逐条政策与原因一一对应（如因病 → 健康帮扶/综合保障等大类中有一条即可）。
    for cause in normalize_poverty_cause_list(facts.get("poverty_causes") or []):
        required_cats = tuple(CATEGORY_CAUSE_PRIOR.get(cause, ()))
        prior_hit = hit & set(required_cats)
        if prior_hit:
            # 对应大类已覆盖，不再要求画像逐条命中
            continue
        profiled = profiles.get(cause) or []
        profiled_ids = {str(p.get("measure_id") or "") for p in profiled if p.get("measure_id")}
        if profiled_ids & hit_measure_ids:
            # 画像判定能服务该原因的政策已进入建议/线索
            continue
        category_text = "、".join(required_cats) if required_cats else "对应大类"
        if not profiled_ids:
            gaps.append(CoverageGap(
                rule="RULE1", reason="NO_CANDIDATE", cause=cause,
                required_categories=required_cats,
                matched_categories=tuple(sorted(hit)),
                message=f"该户存在「{cause}」困难，但未匹配到「{category_text}」大类的帮扶措施。",
            ))
        else:
            gaps.append(CoverageGap(
                rule="RULE1", reason="NO_ELIGIBLE", cause=cause,
                required_categories=required_cats,
                matched_categories=tuple(sorted(hit)),
                message=f"该户存在「{cause}」困难，「{category_text}」大类的候选政策经研判均不符合本户条件。",
            ))

    # ---- 规则 3：整户无劳动力 ----
    if is_whole_household_no_labor(facts):
        if "综合保障" not in hit:
            gaps.append(CoverageGap(
                rule="RULE3", reason="NO_ELIGIBLE",
                required_categories=("综合保障",),
                matched_categories=tuple(sorted(hit)),
                message="该户整户无劳动力，应至少落实一项综合保障政策，但当前未匹配到。",
            ))
        # 若命中开发式四类，说明硬过滤漏了（数据异常），记一条告警级缺口
        dev_hit = hit & DEVELOPMENT_CATEGORIES
        if dev_hit:
            gaps.append(CoverageGap(
                rule="RULE3", reason="FILTERED_BY_RULE3",
                required_categories=tuple(sorted(DEVELOPMENT_CATEGORIES)),
                matched_categories=tuple(sorted(dev_hit)),
                message=f"该户整户无劳动力，不应出现开发式帮扶（当前出现：{'、'.join(sorted(dev_hit))}），请检查过滤逻辑。",
            ))
    # ---- 规则 2（含补充说明）：有劳动力未就业 / 非整户无劳动力的兜底保障户 ----
    elif household_has_labor(facts) and (
        household_is_unemployed(facts) or is_partial_labor_safeguard_household(facts)
    ):
        if not (hit & DEVELOPMENT_CATEGORIES):
            gaps.append(CoverageGap(
                rule="RULE2", reason="NO_ELIGIBLE",
                required_categories=tuple(sorted(DEVELOPMENT_CATEGORIES)),
                matched_categories=tuple(sorted(hit)),
                message="该户有劳动力但未就业或属非整户无劳动力兜底保障户，应至少落实一项开发式帮扶（产业/就业/公益岗位/金融），但当前未匹配到。",
            ))

    return gaps
