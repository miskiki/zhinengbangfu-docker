"""在线对症判断：让大模型逐条判断"这条政策对这一户是否对症"。

中文说明：这是模型真正进入推荐判断链的核心环节。模型只回答"是否对症"，
不决定资格——资格由确定性规则引擎判定，规则 FALSE 的政策不会进入本环节。
模型判 MISFIT 时只降级为待核实线索，不删除，保留人工复核入口。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from time import perf_counter
from typing import Any, Optional

from app.config import settings
from app.infrastructure.models.scheduler import ModelScheduler

logger = logging.getLogger(__name__)

FIT_VALUES: tuple[str, ...] = ("FIT", "PARTIAL", "MISFIT")

FIT_JUDGE_SYSTEM_PROMPT = """你是江西省基层帮扶政策研判助手。给定一户家庭的具体情况和一批候选政策，判断每条政策对"这一户"是否对症。

判断依据（按优先级）：
1. 该户的致贫原因、成员构成、健康/残疾/就学/就业/收入状况；
2. 每条政策的语义画像（causes / problem_solved / effect / audience_hint）；
3. 规则引擎对该政策的判定结果与理由（rule_verdict / rule_reasons）。

三档判定：
- FIT：该政策能直接缓解该户已明确的致贫原因或核心困难，且受益对象与本户实际成员高度吻合；
- PARTIAL：与该户困难有一定关联，但只覆盖次要需求，或受益对象/适用情形尚待核实；例如：户内确有对应学段在校生（如普通高中/中职/义务教育/高等教育）且政策面向该学段免学费或助学，仅需核实困难身份时，应判 PARTIAL，不得误判 MISFIT；
- MISFIT：以下情形应果断判 MISFIT——① 与本户已明确致贫原因无实质关联；② 政策针对城镇/特定人群/特定产业/特定学段而本户明显不符合（如农村户匹配城市低保、无在校生匹配教育补贴、无种养/务工需求匹配泛化产业或就业项）；③ 仅为宽泛普惠服务且不能实质缓解本户核心困难；④ 仅面向住院就医结算的程序性政策（如「先诊疗后付费」「一站式结算」等住院类政策），而本户无住院/大病支出或无明确住院就医需求，应判 MISFIT。

硬性约束：
1. 不得虚构政策：只能从给定的 candidates 中挑选，measure_id 必须原样返回；
2. 严禁因"规则判定符合（MATCHED_CONDITIONS）"就一律判 FIT——规则只证明资格，对症必须独立严格把关；
3. 不得因"政策金额小"就判 MISFIT ——金额大小不代表是否对症；
4. 本系统研判的困难家庭均默认为已认定的监测对象（防止返贫致贫对象），严禁在 reason 或 evidence_need 中提出“需核实是否属于监测对象/防止返贫对象/脱贫人口/帮扶对象”等身份核实要求，也不得仅因未显式写明“监测对象/脱贫户”字样就将政策降级或判为 MISFIT；
5. reason 必须写清"对本户起什么作用"或"为什么不对症"，≤30 字，精炼直接；
6. matched_members 必须是该户实际成员称谓（如"户主""配偶""之子"），无则给 []；
7. evidence_need 只在该政策需要补充核实具体业务条件（如住院票据、危房等级、在校状态等，不含监测对象/困难帮扶身份）时填写，否则给 ""。

输出严格 JSON（勿用 Markdown 代码块）：
{"judgements": [{"measure_id": "...", "fit": "FIT|PARTIAL|MISFIT", "reason": "...", "matched_members": ["户主"], "evidence_need": "..."}]}
"""


def _household_summary(eligibility_facts: dict[str, Any]) -> dict[str, Any]:
    """把家庭事实裁剪为对症判断需要的精简结构。"""
    members = []
    for m in (eligibility_facts.get("members") or [])[:8]:
        members.append({
            "role": m.get("role_name") or m.get("base_role") or "成员",
            "age": m.get("age"),
            "health": "/".join(m.get("health_tags") or []),
            "labor": m.get("labor_capacity") or "",
            "is_student": m.get("is_student"),
            "employment": m.get("employment_status") or "",
        })
    return {
        "poverty_causes": list(eligibility_facts.get("poverty_causes") or []),
        "members": members,
        "wage_income": eligibility_facts.get("wage_income"),
        "business_income": eligibility_facts.get("business_income"),
        "annual_per_capita_income": eligibility_facts.get("annual_per_capita_income"),
        "rigid_expenses": eligibility_facts.get("rigid_expenses"),
        "identities": list(eligibility_facts.get("identities") or []),
        "employment_status": eligibility_facts.get("household_employment_status") or "",
    }


def _candidate_summary(item: dict[str, Any]) -> dict[str, Any]:
    """把候选政策裁剪为对症判断需要的结构（含语义画像）。"""
    profile = item.get("_cause_profile") or {}
    return {
        "measure_id": item.get("measure_id"),
        "title": item.get("measure_title") or "",
        "category_1": item.get("category_primary") or "",
        "category_2": item.get("category_secondary") or "",
        "category_3": item.get("category_tertiary") or "",
        "profile": {
            "causes": list(profile.get("causes") or []),
            "problem_solved": str(profile.get("problem_solved") or "")[:60],
            "effect": profile.get("effect") or "",
            "audience_hint": list(profile.get("audience_hint") or [])[:4],
        } if profile else None,
        "rule_verdict": item.get("eligibility_status") or "",
        "rule_reasons": [
            r for r in (item.get("matched_reasons") or []) if "属地符合" not in str(r)
        ][:3],
    }


def build_fit_payload(
    *,
    eligibility_facts: dict[str, Any],
    candidates: list[dict[str, Any]],
    max_candidates: int = 12,
) -> dict[str, Any]:
    """构造对症判断输入：家庭事实 + 候选政策（按优先级排序后截断）。"""
    # 排序：优先判断最可能被推荐的（priority_tier 小、final_score 高）
    ordered = sorted(
        candidates,
        key=lambda c: (
            c.get("_priority_tier", 2),
            -float(c.get("_final_score", 0.0) or 0.0),
        ),
    )[:max_candidates]
    return {
        "household": _household_summary(eligibility_facts),
        "candidates": [_candidate_summary(c) for c in ordered],
    }


def build_fit_messages(payload: dict[str, Any]) -> list[dict[str, str]]:
    """组装对症判断提示词。"""
    return [
        {"role": "system", "content": FIT_JUDGE_SYSTEM_PROMPT},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]


def _strip_code_fence(raw: str) -> str:
    """去掉模型可能输出的 ```json ... ``` 包裹。"""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
    return text


def parse_fit_response(raw: str, valid_measure_ids: set[str]) -> dict[str, dict[str, Any]]:
    """解析对症判断响应。

    - 过滤 measure_id 不在候选内的条目（防模型虚构政策）
    - 非法 fit 值按 PARTIAL 兜底（保守：不删除也不强推）
    - 解析失败的整批返回空 dict，由调用方按 PARTIAL 降级
    """
    text = _strip_code_fence(raw)
    if not text:
        return {}

    obj: Any = None
    try:
        obj = json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if m:
            try:
                obj = json.loads(m.group(0))
            except Exception:
                obj = None

    judgements: list[Any] = []
    if isinstance(obj, dict) and isinstance(obj.get("judgements"), list):
        judgements = obj["judgements"]
    elif isinstance(obj, list):
        judgements = obj
    else:
        # 容错：若整段 JSON 因长度被截断，退化为逐条提取完整的单条裁决对象，避免整批作废
        for obj_match in re.finditer(r'\{[^{}]*"measure_id"\s*:\s*"[^"]+"[^{}]*\}', text):
            try:
                sub = json.loads(obj_match.group(0))
                if isinstance(sub, dict):
                    judgements.append(sub)
            except Exception:
                continue
    if not judgements:
        return {}

    out: dict[str, dict[str, Any]] = {}
    for entry in judgements:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("measure_id") or "").strip()
        if not mid or mid not in valid_measure_ids:
            # 模型虚构或对不上候选：直接忽略，不写入结果
            continue
        fit = str(entry.get("fit") or "").upper()
        if fit not in FIT_VALUES:
            fit = "PARTIAL"
        out[mid] = {
            "fit": fit,
            "reason": str(entry.get("reason") or "")[:40],
            "matched_members": [
                str(x) for x in (entry.get("matched_members") or []) if str(x).strip()
            ][:4],
            "evidence_need": str(entry.get("evidence_need") or "")[:80],
        }
    return out


_REDUNDANT_MONITOR_VERIFY_RE = re.compile(
    r"(?:核实|核验|确认|是否|具备|属于|认定).{0,12}(?:监测对象|防止返贫|监测户|脱贫人口|脱贫户|困难/帮扶身份|帮扶身份)"
)


def _clean_evidence_need(need: str) -> str:
    """过滤掉“核实是否属于监测对象/脱贫户”这类冗余身份核实提示，仅保留实质性业务条件核实。"""
    cleaned = str(need or "").strip()
    if not cleaned:
        return ""
    if _REDUNDANT_MONITOR_VERIFY_RE.search(cleaned):
        return ""
    return cleaned


def apply_fit_verdicts(
    *,
    items_dto: list[dict[str, Any]],
    policy_leads: list[dict[str, Any]],
    judgements: dict[str, dict[str, Any]],
) -> dict[str, int]:
    """按 3.3.4 的裁决表把 fit 结果落到位。

    重要：
    - MISFIT 只降级不删除（保证"有据可查"）
    - 模型漏判的候选标 _fit_missing，保留原状
    - 本函数不改变已确认之外的资格真相（资格由规则决定，模型不能翻案）
    """
    stats = {
        "promoted": 0, "kept": 0, "demoted_to_leads": 0, "missing": 0,
        "fit_count": 0, "partial_count": 0, "misfit_count": 0,
    }
    existing_leads = list(policy_leads)

    # 1. 处理正式推荐项
    kept_items: list[dict[str, Any]] = []
    for item in items_dto:
        mid = item.get("measure_id")
        judgement = judgements.get(mid)
        if judgement is None:
            item["_fit_missing"] = True
            stats["missing"] += 1
            kept_items.append(item)
            continue
        fit = judgement["fit"]
        if fit == "FIT":
            stats["fit_count"] += 1
        elif fit == "PARTIAL":
            stats["partial_count"] += 1
        elif fit == "MISFIT":
            stats["misfit_count"] += 1
        if fit == "MISFIT":
            # 降级为待核实线索：复制一份并标注，原 item 不再保留在正式推荐
            demoted = {**item}
            demoted["eligibility_status"] = "PENDING_FACTS"
            demoted["eligibility_label"] = "待核验"
            demoted["fit_note"] = "语义判定可能不对症，建议人工复核"
            demoted["semantic_reason"] = judgement.get("reason") or ""
            demoted["_fit"] = "MISFIT"
            policy_leads.append(demoted)
            stats["demoted_to_leads"] += 1
            continue
        item["semantic_reason"] = judgement.get("reason") or ""
        item["_fit"] = fit
        if fit == "PARTIAL":
            item["fit_note"] = "部分对症"
        kept_items.append(item)
        stats["kept"] += 1
    items_dto[:] = kept_items

    # 2. 处理已有待核实线索：补写语义理由与核验提示（不改变其规则状态）
    for lead in existing_leads:
        judgement = judgements.get(lead.get("measure_id"))
        if judgement is None:
            continue
        fit = judgement["fit"]
        if fit == "FIT":
            stats["fit_count"] += 1
        elif fit == "PARTIAL":
            stats["partial_count"] += 1
        elif fit == "MISFIT":
            stats["misfit_count"] += 1
        lead["semantic_reason"] = judgement.get("reason") or ""
        lead["_fit"] = fit
        if fit == "PARTIAL":
            lead["fit_note"] = "部分对症"
        elif fit == "MISFIT":
            lead["fit_note"] = "语义判定可能不对症，建议人工复核"
        elif fit == "FIT":
            need = _clean_evidence_need(judgement.get("evidence_need") or "")
            if need:
                mf = list(lead.get("missing_fields") or [])
                if need not in mf:
                    mf.append(need)
                lead["missing_fields"] = mf
        stats["kept"] += 1

    return stats


async def judge_fit(
    db: Any,
    *,
    eligibility_facts: dict[str, Any],
    candidates: list[dict[str, Any]],
    profiles: Optional[dict[str, Any]] = None,
    budget: Any = None,
    enabled: bool = True,
) -> tuple[dict[str, dict[str, Any]], str, float]:
    """单户对症判断。返回 (judgement_map, status, elapsed_ms)。

    status 取值：
    - CALLED / FALLBACK_TIMEOUT / FALLBACK_PARSE_ERROR / SKIPPED_NO_ENDPOINT / DISABLED
    任何失败都返回空 map，由调用方按 PARTIAL 降级（不删除、不强推）。
    """
    if not enabled or not getattr(settings, "ENABLE_LLM_FIT_JUDGE", True):
        return {}, "DISABLED", 0.0
    if not candidates:
        return {}, "SKIPPED_NOT_NEEDED", 0.0

    payload = build_fit_payload(
        eligibility_facts=eligibility_facts,
        candidates=candidates,
        max_candidates=int(getattr(settings, "CHAT_FIT_JUDGE_MAX_CANDIDATES", 12)),
    )
    valid_ids = {c["measure_id"] for c in payload["candidates"] if c.get("measure_id")}
    if not valid_ids:
        return {}, "SKIPPED_NOT_NEEDED", 0.0

    started = perf_counter()
    messages = build_fit_messages(payload)
    res = await ModelScheduler.call_chat(
        db,
        messages=messages,
        profiles=profiles,
        purpose="fit_judge",
        max_tokens=1600,
        temperature=0.0,
        timeout_sec=max(25.0, float(getattr(settings, "CHAT_FIT_JUDGE_TIMEOUT_SEC", 20.0))),
        budget=budget,
        enabled=True,
    )
    elapsed_ms = (perf_counter() - started) * 1000

    if not res.value:
        return {}, res.status, elapsed_ms

    judgements = parse_fit_response(str(res.value), valid_ids)
    if not judgements:
        return {}, "FALLBACK_PARSE_ERROR", elapsed_ms
    return judgements, "CALLED", elapsed_ms


async def judge_fit_batch(
    db: Any,
    *,
    households: list[tuple[dict[str, Any], list[dict[str, Any]]]],
    profiles: Optional[dict[str, Any]] = None,
    budget: Any = None,
    enabled: bool = True,
    batch_size: int = 5,
) -> list[tuple[dict[str, dict[str, Any]], str, float]]:
    """微批对症判断：按 batch_size 分组并发，结果顺序与输入一致。

    说明：当前实现为逐户调用（每户一次模型调用），batch_size 用于控制并发分组粒度；
    若后续要合并为单次多户调用，需扩展提示词契约（见设计文档 D8）。
    """
    if not enabled or not getattr(settings, "ENABLE_LLM_FIT_JUDGE", True):
        return [({}, "DISABLED", 0.0) for _ in households]

    size = max(1, int(batch_size or getattr(settings, "CHAT_FIT_JUDGE_BATCH_SIZE", 5)))
    results: list[Optional[tuple[dict, str, float]]] = [None] * len(households)
    sem = asyncio.Semaphore(size)

    async def process(idx: int, facts: dict[str, Any], cands: list[dict[str, Any]]) -> None:
        """在并发信号量约束下执行单户对症判断并写回结果槽位。"""
        async with sem:
            results[idx] = await judge_fit(
                db, eligibility_facts=facts, candidates=cands,
                profiles=profiles, budget=budget, enabled=enabled,
            )

    await asyncio.gather(*(process(i, f, c) for i, (f, c) in enumerate(households)))
    return [r if r is not None else ({}, "FALLBACK_ERROR", 0.0) for r in results]
