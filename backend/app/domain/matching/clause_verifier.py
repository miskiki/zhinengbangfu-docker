"""LLM clause-by-clause evidence verification for key candidates and screening-clue measures.

对重点候选政策与词表线索措施执行大模型逐条条款证据核验：输出适用成员、家庭原文依据、
对应政策条款依据以及仍缺失的核实条件，供正式建议与待核实线索分流使用。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from time import perf_counter
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.domain.matching.llm_cache import TTLCache
from app.domain.matching.policy_conditions import is_already_known_verification_question
from app.infrastructure.models.scheduler import ExecutionBudget, ModelCallResult, ModelScheduler

logger = logging.getLogger(__name__)

# 条款核验结果缓存：同一家庭证据 + 同一候选条款清单，模型结论可直接复用。
# 缓存的是模型原始输出文本，命中后仍走原有解析与落位逻辑，保证行为一致。
_CLAUSE_CACHE = TTLCache(max_entries=64, ttl_sec=900.0)

CLAUSE_VERIFY_SYSTEM_PROMPT = """你是江西省智能帮扶系统的「政策条款逐条证据核验专家」。
请将提供的 <家庭事实与原文证据> 与 <候选政策条款清单> 逐条比对核验，并严格遵守以下要求：
1. 逐条核对每项候选政策的「适用对象」「资格条件」「政策内容」与家庭及具体成员的客观事实（严禁臆测未提及特征）：
   - 必须精准指出该政策具体适用到哪位家庭成员（beneficiary_member）；个人级政策仅指向对应候选成员，只要户内已有任一成员符合条件即判 ELIGIBLE，严禁笼统写“整户”或要求核验整户；仅纯户级政策写“整户”；
   - 必须引用支持该判定的家庭原文依据短句（household_evidence）；
   - 必须引用对应的政策原文条款短句（policy_clause_evidence）；
2. 核验结论（verdict）只能取以下三者之一：
   - "ELIGIBLE"：家庭或任一具体成员原文已有明确事实满足该政策的核心适用对象与条件；
   - "NEEDS_VERIFICATION"：家庭或具体候选成员与该政策高度相关，但还缺 1 个关键业务条件未在原文明确交代。此时必须在 missing_condition_question 中只提一个最具体、面向对应成员可直接核实的问题（例如：“请核实张三（之子）是否属于初次参加职业技能鉴定并已取得证书？”）；严禁对已知客观事实（0岁新生儿/已知学段/年龄/医保险种/属地/种养意向）或系统默认监测身份重复提问；
   - "INELIGIBLE"：家庭事实与政策适用对象或排他条件明确不符（如年龄、学段、身份、意愿或已享待遇冲突）。
3. 只输出一个紧凑单行合法 JSON 对象（不要换行缩进或 Markdown 代码块，evidence 控制在 25 字内）：
{"verifications":[{"measure_id":"","verdict":"ELIGIBLE|NEEDS_VERIFICATION|INELIGIBLE","beneficiary_member":"适用成员或整户","household_evidence":"25字内家庭依据","policy_clause_evidence":"25字内政策依据","missing_condition_question":"NEEDS_VERIFICATION时问一个具体问题，否则为空串"}]}"""


def _safe_parse_verify_json(raw: str) -> list[dict[str, Any]]:
    """容错解析模型返回的核验 JSON：兼容代码块包裹、前后杂文与裸数组，返回字典条目列表。"""
    if not raw:
        return []
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        # 模型偶尔会加 Markdown 代码块围栏，先剥掉再解析
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        obj = json.loads(cleaned)
    except Exception:
        # 解析失败时退而截取首个大括号片段，容忍模型在 JSON 前后附带说明文字
        m = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if not m:
            return []
        try:
            obj = json.loads(m.group(0))
        except Exception:
            return []
    if isinstance(obj, dict) and isinstance(obj.get("verifications"), list):
        return [x for x in obj["verifications"] if isinstance(x, dict)]
    if isinstance(obj, list):
        return [x for x in obj if isinstance(x, dict)]
    return []


def _format_dual_evidence_reason(
    beneficiary_member: str,
    household_evidence: str,
    policy_clause_evidence: str,
) -> str:
    """把适用成员、家庭依据与政策条款依据拼成“家庭依据 ↔ 政策条款”的双边证据说明。"""
    h_ev = (household_evidence or "").strip().strip("「」\"'")
    p_ev = (policy_clause_evidence or "").strip().strip("「」\"'")
    mem = (beneficiary_member or "").strip()
    # 整户/全家类成员标签不单独加前缀，避免出现“[整户]”这类冗余展示
    prefix = f"[{mem}] " if (mem and mem not in ("整户", "全家", "家庭")) else ""
    parts: list[str] = []
    if h_ev:
        parts.append(f"家庭依据：「{h_ev[:65]}」")
    if p_ev:
        parts.append(f"政策条款：「{p_ev[:65]}」")
    return prefix + " ↔ ".join(parts) if parts else ""


def attach_deterministic_dual_evidence(
    *,
    items_dto: list[dict[str, Any]],
    policy_leads: list[dict[str, Any]],
    eligibility_facts: dict[str, Any],
    search_facts: dict[str, Any],
    raw_segment: str,
) -> None:
    """
    确保每条建议（无论模型在线或离线回退）都能清晰指出「家庭依据」和「政策条款依据」两边的对齐证据。
    若模型核验已写入双边依据则直接保留；否则从成员原文片段与政策适用对象/条件原文中提取补充。
    """
    evidence_map = search_facts.get("evidence_map") or {}
    members = eligibility_facts.get("members") or []
    member_by_role = {m.get("role_name"): m for m in members if m.get("role_name")}
    raw_lines = [ln.strip() for ln in (raw_segment or "").splitlines() if ln.strip()]

    for row in [*items_dto, *policy_leads]:
        reasons = row.get("matched_reasons") or []
        if any("家庭依据：" in r and "政策条款：" in r for r in reasons):
            continue

        # 1. 定位家庭侧原文依据
        bens = row.get("beneficiaries") or []
        ben_role = bens[0].get("role_name") if bens else ""
        h_quote = ""
        if ben_role:
            ev_entry = evidence_map.get(f"member:{ben_role}")
            if isinstance(ev_entry, dict) and ev_entry.get("text"):
                h_quote = str(ev_entry["text"])
            elif ben_role in member_by_role and member_by_role[ben_role].get("raw_clause"):
                h_quote = str(member_by_role[ben_role]["raw_clause"])
            else:
                base_r = ben_role.split("（")[0]
                for ln in raw_lines:
                    if base_r and base_r in ln:
                        h_quote = ln[:65]
                        break
        if not h_quote:
            for k, v in evidence_map.items():
                if isinstance(v, dict) and v.get("text"):
                    h_quote = str(v["text"])
                    break
        if not h_quote and raw_lines:
            h_quote = raw_lines[0][:65]
        if not h_quote:
            h_quote = (search_facts.get("summary_text") or "")[:65]

        # 2. 定位政策侧条款依据
        cond_txt = (row.get("_conditions_text") or "").strip()
        tgt_txt = (row.get("_target_groups_text") or "").strip()
        p_quote = ""
        if cond_txt and tgt_txt and tgt_txt not in cond_txt:
            p_quote = f"对象：{tgt_txt[:28]}；条件：{cond_txt[:42]}"
        elif cond_txt:
            p_quote = cond_txt[:65]
        elif tgt_txt:
            p_quote = f"适用对象：{tgt_txt[:55]}"
        else:
            p_quote = f"{row.get('measure_title', '')}（{row.get('region_text', '江西省')}）"

        # 整户或多人共同受益时不再给双边证据加单个 [成员名] 前缀，避免展示重复
        ev_subject = ben_role if (len(bens) == 1 and ben_role and ben_role not in ("整户", "全家", "家庭")) else "整户"
        dual_reason = _format_dual_evidence_reason(ev_subject, h_quote, p_quote)
        if dual_reason and dual_reason not in reasons:
            row["matched_reasons"] = [*reasons, dual_reason]


async def verify_candidates_with_llm(
    db: Optional[AsyncSession],
    *,
    search_facts: dict[str, Any],
    eligibility_facts: dict[str, Any],
    raw_segment: str,
    items_dto: list[dict[str, Any]],
    policy_leads: list[dict[str, Any]],
    review_candidates: list[dict[str, Any]],
    profiles: Optional[dict[str, Any]] = None,
    budget: Optional[ExecutionBudget] = None,
    enabled: bool = True,
    extract_status: str = "",
) -> tuple[str, float, dict[str, int]]:
    """
    对重点候选及词表线索待复核措施（review_candidates）执行主模型逐条条款核验：
    - 返回适用成员、家庭原文支持、对应政策条款、还缺哪个条件（最多只问一个具体问题）；
    - 硬性规则红线（已由规则引擎判定 verdict == FALSE 的年龄/学段/身份硬冲突）不得突破为正式 items；
    - 词表未命中但语义相关的措施：若模型核验条件齐全且规则未判 FALSE，可进入正式建议或带单条具体问题进入待核实线索；若模型判定不适用则过滤。
    """
    t0 = perf_counter()
    stats = {"reviewed": 0, "promoted_or_kept": 0, "to_leads": 0, "excluded": 0}

    if not enabled or not getattr(settings, "ENABLE_LLM_CLAUSE_VERIFICATION", True):
        attach_deterministic_dual_evidence(
            items_dto=items_dto,
            policy_leads=policy_leads,
            eligibility_facts=eligibility_facts,
            search_facts=search_facts,
            raw_segment=raw_segment,
        )
        return "DISABLED", 0.0, stats

    # 仅在存在需要模型条款复核的候选（review_candidates）、未解疑难线索，或尚未由主模型提取过事实的自由叙述时调用条款核验
    has_narrative = len((raw_segment or "").strip()) >= 12
    is_fast_track_extract = str(extract_status or "").startswith("SKIPPED_STRUCTURED_FAST_TRACK")
    clues = search_facts.get("retrieval_clues") or {}
    has_unresolved_clues = bool(
        clues.get("ambiguous_identities")
        or clues.get("conflicts")
    )
    is_extracted_short_template = (
        str(extract_status or "").startswith("CALLED")
        and ("一、家庭基本情况" in (raw_segment or "") or "全家参加城乡居民医保" in (raw_segment or ""))
        and len((raw_segment or "").strip()) < 2200
        and not clues.get("conflicts")
    )
    fit_judge_active = bool(getattr(settings, "ENABLE_LLM_FIT_JUDGE", True))
    if is_fast_track_extract or is_extracted_short_template or (
        not review_candidates and (
            fit_judge_active
            or not has_narrative
            or (str(extract_status or "").startswith("CALLED") and not has_unresolved_clues)
        )
    ):
        for rc in review_candidates:
            if rc.get("_semantic_intent_hit") or rc.get("missing_fields") or rc.get("_default_question"):
                q_one = (rc.get("missing_fields") or [rc.get("_default_question") or "请核实是否符合该项政策的申报条件"])[0]
                rc["eligibility_status"] = "PENDING_FACTS"
                rc["eligibility_label"] = "待核验"
                rc["missing_fields"] = [q_one]
                if all(pl["measure_id"] != rc["measure_id"] for pl in policy_leads) and all(it["measure_id"] != rc["measure_id"] for it in items_dto):
                    policy_leads.append(rc)
                    stats["to_leads"] += 1
        attach_deterministic_dual_evidence(
            items_dto=items_dto,
            policy_leads=policy_leads,
            eligibility_facts=eligibility_facts,
            search_facts=search_facts,
            raw_segment=raw_segment,
        )
        skip_tag = "SKIPPED_STRUCTURED_FAST_TRACK" if is_fast_track_extract else "SKIPPED_ALREADY_EXTRACTED"
        return skip_tag, 0.0, stats

    # 组装待核验清单：优先纳入 review_candidates（词表待复核项），再按需抽样核心 items_dto / policy_leads 做双边依据对齐（上限 4 条，控制核验耗时）
    to_verify: list[dict[str, Any]] = []
    seen_mids: set[str] = set()
    max_verify = min(4, len(review_candidates)) if review_candidates else 2
    for src_list in (review_candidates[:4], items_dto[:1], policy_leads[:1]):
        for cand in src_list:
            mid = cand.get("measure_id")
            if not mid or mid in seen_mids:
                continue
            seen_mids.add(mid)
            to_verify.append(cand)
            if len(to_verify) >= max_verify:
                break
        if len(to_verify) >= max_verify:
            break

    if not to_verify:
        return "SKIPPED_NO_CANDIDATES", 0.0, stats

    raw_clean = (raw_segment or "").strip()
    if len(raw_clean) > 1400:
        raw_excerpt = f"{raw_clean[:700]}\n...\n{raw_clean[-700:]}"
    else:
        raw_excerpt = raw_clean

    clues = search_facts.get("retrieval_clues") or {}
    household_context = {
        "region": eligibility_facts.get("region"),
        "identities": eligibility_facts.get("identities") or [],
        "ambiguous_identities": clues.get("ambiguous_identities") or [],
        "poverty_causes": eligibility_facts.get("poverty_causes") or [],
        "resolved_needs": clues.get("resolved_needs") or [],
        "already_received_benefits": clues.get("already_received_benefits") or [],
        "members": [
            {
                "role_name": m.get("role_name"),
                "age": m.get("age"),
                "newborn": m.get("newborn") if m.get("newborn") is not None else (True if m.get("age") == 0 else None),
                "pregnant": m.get("pregnant"),
                "is_student": m.get("is_student"),
                "education_stages": m.get("education_stages") or [],
                "health_tags": m.get("health_tags") or [],
                "special_tags": m.get("special_tags") or [],
                "resident_medicare": m.get("resident_medicare"),
                "employee_medicare": m.get("employee_medicare"),
                "medicare_enrolled": m.get("medicare_enrolled"),
                "labor_capacity": m.get("labor_capacity"),
                "work_location": m.get("work_location"),
                "confirmed_out_of_province_work": m.get("confirmed_out_of_province_work"),
                "first_skill_assessment": m.get("first_skill_assessment"),
                "skill_assessment_certificate": m.get("skill_assessment_certificate"),
            }
            for m in (eligibility_facts.get("members") or [])
        ],
        "raw_text": raw_excerpt,
    }

    policy_list_payload = [
        {
            "measure_id": c["measure_id"],
            "title": c["measure_title"],
            "category": c.get("category_primary") or "",
            "region": c.get("region_text") or "",
            "target_groups": (c.get("_target_groups_text") or "")[:90],
            "conditions": (c.get("_conditions_text") or "")[:150],
            "amount": c.get("amount_display") or c.get("_amount_text") or "",
            "current_rule_status": c.get("eligibility_status") or "",
            "missing_fields_from_rule": c.get("missing_fields") or [],
            "review_reason": c.get("_review_reason") or "KEY_CANDIDATE_EVIDENCE_CHECK",
        }
        for c in to_verify
    ]

    messages = [
        {"role": "system", "content": CLAUSE_VERIFY_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                "<家庭事实与原文证据>\n"
                f"{json.dumps(household_context, ensure_ascii=False)}\n"
                "</家庭事实与原文证据>\n\n"
                "<候选政策条款清单>\n"
                f"{json.dumps(policy_list_payload, ensure_ascii=False)}\n"
                "</候选政策条款清单>"
            ),
        },
    ]

    # 先查缓存：提示词与家庭/候选清单完全一致时复用上次模型原文，跳过网络调用
    cache_key = hashlib.md5(
        (CLAUSE_VERIFY_SYSTEM_PROMPT + "|" + messages[1]["content"]).encode("utf-8")
    ).hexdigest()
    cached_raw = _CLAUSE_CACHE.get(cache_key)
    if cached_raw is not None:
        raw_val = str(cached_raw)
        call_status = "CACHE_HIT"
        elapsed_ms = (perf_counter() - t0) * 1000
    else:
        res = await ModelScheduler.call_chat(
            db,
            messages=messages,
            profiles=profiles,
            purpose="clause_verify",
            max_tokens=560,
            temperature=0.0,
            timeout_sec=float(getattr(settings, "CHAT_CLAUSE_VERIFY_TIMEOUT_SEC", 15.0)),
            budget=budget,
            enabled=True,
        )
        elapsed_ms = (perf_counter() - t0) * 1000
        raw_val = str(res.value or "").strip()
        call_status = res.status
        if raw_val:
            _CLAUSE_CACHE.put(cache_key, raw_val)
    parsed_valid_empty = False
    if raw_val:
        try:
            _obj = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_val, flags=re.IGNORECASE | re.DOTALL).strip())
            if isinstance(_obj, dict) and isinstance(_obj.get("verifications"), list) and len(_obj["verifications"]) == 0:
                # 空数组是模型给出的合法结论（本批候选均不适用），不能与解析失败混为一谈而触发降级
                parsed_valid_empty = True
        except Exception:
            pass
    verifications = _safe_parse_verify_json(raw_val) if raw_val else []

    if not verifications and not parsed_valid_empty:
        # 离线或超时降级：review_candidates 中属于语义意图明确命中的转为待核实线索（只问 1 个具体问题），其余走确定性双边证据补齐
        for rc in review_candidates:
            if rc.get("_semantic_intent_hit"):
                q_one = (rc.get("missing_fields") or [rc.get("_default_question") or "请核实是否符合该项政策的申报条件"])[0]
                rc["eligibility_status"] = "PENDING_FACTS"
                rc["eligibility_label"] = "待核验"
                rc["missing_fields"] = [q_one]
                if all(pl["measure_id"] != rc["measure_id"] for pl in policy_leads) and all(it["measure_id"] != rc["measure_id"] for it in items_dto):
                    policy_leads.append(rc)
                    stats["to_leads"] += 1
            else:
                stats["excluded"] += 1
        attach_deterministic_dual_evidence(
            items_dto=items_dto,
            policy_leads=policy_leads,
            eligibility_facts=eligibility_facts,
            search_facts=search_facts,
            raw_segment=raw_segment,
        )
        fallback_status = call_status if call_status != "CALLED" else "FALLBACK_PARSE_ERROR"
        return fallback_status, elapsed_ms, stats

    ver_by_mid = {str(v.get("measure_id") or ""): v for v in verifications if v.get("measure_id")}
    stats["reviewed"] = len(ver_by_mid)

    members = eligibility_facts.get("members") or []

    def _resolve_beneficiaries(ben_name: str, existing_bens: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """把模型给出的成员称谓映射回家庭事实中的成员条目；已有受益对象时原样保留。"""
        if existing_bens:
            return existing_bens
        b_clean = (ben_name or "").strip()
        if not b_clean or b_clean in ("整户", "全家", "家庭"):
            return existing_bens
        for m in members:
            rname = m.get("role_name") or ""
            brole = m.get("base_role") or ""
            if b_clean == rname or b_clean == brole or (b_clean in rname) or (rname and rname in b_clean):
                return [{"member_ref_id": m.get("member_ref_id"), "role_name": rname}]
        # 模型给出的称谓无法对上任何成员时，保留称谓并默认挂到 P01，避免静默丢弃受益对象信息
        return [{"member_ref_id": "P01", "role_name": b_clean}]

    # 1. 处理已有 items_dto 的证据对齐
    kept_items: list[dict[str, Any]] = []
    for item in items_dto:
        v = ver_by_mid.get(item["measure_id"])
        if v:
            verdict_str = str(v.get("verdict") or "ELIGIBLE").upper()
            dual_reason = _format_dual_evidence_reason(
                str(v.get("beneficiary_member") or ""),
                str(v.get("household_evidence") or ""),
                str(v.get("policy_clause_evidence") or ""),
            )
            item["beneficiaries"] = _resolve_beneficiaries(
                str(v.get("beneficiary_member") or ""),
                item.get("beneficiaries") or [],
            )
            if dual_reason and dual_reason not in item["matched_reasons"]:
                item["matched_reasons"] = [*item["matched_reasons"], dual_reason]
                item["short_summary"] = f"{item.get('short_summary') or ''} ｜ {dual_reason}".strip(" ｜ ")
            # 若该项原本只是弱规则命中且模型明确指出与原文已享待遇或事实冲突，则降为待核实或移除
            if verdict_str == "NEEDS_VERIFICATION" and item.get("_needs_clause_review"):
                q_one = str(v.get("missing_condition_question") or "").strip()
                if q_one and is_already_known_verification_question(q_one, eligibility_facts, item.get("beneficiaries")):
                    q_one = ""
                if not q_one:
                    existing_mf = [
                        mf for mf in (item.get("missing_fields") or [])
                        if not is_already_known_verification_question(mf, eligibility_facts, item.get("beneficiaries"))
                    ]
                    if not existing_mf and item.get("eligibility_status") == "MATCHED_CONDITIONS":
                        kept_items.append(item)
                        continue
                    q_one = existing_mf[0] if existing_mf else (item.get("_default_question") or "请核实该项政策的具体办理条件")
                item["eligibility_status"] = "PENDING_FACTS"
                item["eligibility_label"] = "待核验"
                item["missing_fields"] = [q_one]
                if all(pl["measure_id"] != item["measure_id"] for pl in policy_leads):
                    policy_leads.append(item)
                stats["to_leads"] += 1
                continue
            if verdict_str == "INELIGIBLE" and item.get("_needs_clause_review"):
                stats["excluded"] += 1
                continue
        kept_items.append(item)
    items_dto[:] = kept_items

    # 2. 处理已有 policy_leads 的证据对齐与单问题收敛
    for lead in policy_leads:
        v = ver_by_mid.get(lead["measure_id"])
        if v:
            dual_reason = _format_dual_evidence_reason(
                str(v.get("beneficiary_member") or ""),
                str(v.get("household_evidence") or ""),
                str(v.get("policy_clause_evidence") or ""),
            )
            lead["beneficiaries"] = _resolve_beneficiaries(
                str(v.get("beneficiary_member") or ""),
                lead.get("beneficiaries") or [],
            )
            if dual_reason and dual_reason not in lead["matched_reasons"]:
                lead["matched_reasons"] = [*lead["matched_reasons"], dual_reason]
                lead["short_summary"] = f"{lead.get('short_summary') or ''} ｜ {dual_reason}".strip(" ｜ ")
            q_one = str(v.get("missing_condition_question") or "").strip()
            if q_one and not is_already_known_verification_question(q_one, eligibility_facts, lead.get("beneficiaries")):
                lead["missing_fields"] = [q_one]

    # 3. 处理词表未命中但送交模型复核的候选（review_candidates）
    existing_item_ids = {it["measure_id"] for it in items_dto}
    existing_lead_ids = {pl["measure_id"] for pl in policy_leads}

    for rc in review_candidates:
        mid = rc["measure_id"]
        if mid in existing_item_ids or mid in existing_lead_ids:
            continue
        v = ver_by_mid.get(mid)
        if not v:
            stats["excluded"] += 1
            continue
        verdict_str = str(v.get("verdict") or "INELIGIBLE").upper()
        dual_reason = _format_dual_evidence_reason(
            str(v.get("beneficiary_member") or ""),
            str(v.get("household_evidence") or ""),
            str(v.get("policy_clause_evidence") or ""),
        )
        rc["beneficiaries"] = _resolve_beneficiaries(
            str(v.get("beneficiary_member") or ""),
            rc.get("beneficiaries") or [],
        )
        if dual_reason and dual_reason not in rc["matched_reasons"]:
            rc["matched_reasons"] = [*rc["matched_reasons"], dual_reason]
            rc["short_summary"] = f"{rc.get('short_summary') or ''} ｜ {dual_reason}".strip(" ｜ ")

        rule_verdict = rc.get("_rule_verdict", "UNKNOWN")
        rule_approved = rc.get("_rule_approved", True)
        region_ok = rc.get("_region_verdict") == "TRUE"

        if verdict_str == "ELIGIBLE" and rule_verdict != "FALSE" and rule_approved and region_ok and (
            not rc.get("missing_fields") or rc.get("_semantic_intent_hit")
        ):
            # 模型判符合也必须同时通过规则红线（硬性 FALSE、未批准、属地不符均不得转正）
            rc["eligibility_status"] = "MATCHED_CONDITIONS"
            rc["eligibility_label"] = "符合已知条件"
            rc["missing_fields"] = []
            items_dto.append(rc)
            existing_item_ids.add(mid)
            stats["promoted_or_kept"] += 1
        elif verdict_str in ("ELIGIBLE", "NEEDS_VERIFICATION") and rule_verdict != "FALSE":
            q_one = str(v.get("missing_condition_question") or "").strip()
            if not q_one:
                existing_missing = rc.get("missing_fields") or []
                q_one = existing_missing[0] if existing_missing else (rc.get("_default_question") or f"请核实是否满足「{rc['measure_title']}」的具体申报条件")
            rc["eligibility_status"] = "PENDING_FACTS"
            rc["eligibility_label"] = "待核验"
            rc["missing_fields"] = [q_one]
            policy_leads.append(rc)
            existing_lead_ids.add(mid)
            stats["to_leads"] += 1
        else:
            stats["excluded"] += 1

    # 4. 对所有留存条目补齐双边证据格式兜底
    attach_deterministic_dual_evidence(
        items_dto=items_dto,
        policy_leads=policy_leads,
        eligibility_facts=eligibility_facts,
        search_facts=search_facts,
        raw_segment=raw_segment,
    )
    return "CALLED", elapsed_ms, stats
