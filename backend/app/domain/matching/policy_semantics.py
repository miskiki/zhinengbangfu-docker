"""政策语义画像：让大模型判断每条政策"能解决哪些致贫原因、起什么作用"。

中文说明：政策文件几乎不写致贫原因，因此本模块离线调用大模型，结合政策名称、
一二三级分类、正文、适用对象与补贴标准，产出结构化画像，作为规则 1 的判定基础。
画像按政策版本存储，可人工审核、可增量重算，不参与任何资格判定。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from typing import Any, Optional

from app.domain.matching.policy_categories import POLICY_CATEGORIES
from app.domain.matching.poverty_causes import CATEGORY_CAUSE_PRIOR, CAUSE_SET
from app.infrastructure.models.scheduler import ModelScheduler

logger = logging.getLogger(__name__)

PROFILE_REVISION: int = 1

# 作用类型枚举：固定 6 个，归因措辞以此为据
EFFECT_VALUES: tuple[str, ...] = (
    "REDUCE_BURDEN",   # 减轻支出负担
    "INCREASE_INCOME", # 增加收入
    "EMPLOYMENT",      # 促进就业
    "CAPABILITY",      # 提升能力
    "GUARANTEE",       # 兜底保障
    "SERVICE",         # 提供服务/便利
)

_CONFIDENCE_VALUES = ("HIGH", "MEDIUM", "LOW")

PROFILE_SYSTEM_PROMPT = """你是江西省帮扶政策研判专家。给定一条政策的完整信息，判断这条政策"能帮助解决哪些类型的家庭困难"。

判断原则：
1. 以"这条政策是否真的能缓解该困难"为准，不是"该困难是否常伴随此类政策"；
2. 不要只看一级分类。同样是"综合保障"，防贫保险能服务因病/因学/因意外，高龄津贴只服务老年，必须逐条判断；
3. 允许返回空数组（causes: []）：如果这条政策对具体困难家庭没有直接帮助（如通动力电、入户道路硬化等基础设施类），返回空数组，不要硬凑；
4. 可以多选：一条政策能同时服务多个原因时全部列出；
5. 必须给出证据：evidence_quote 必须是政策原文（含标题、正文、适用对象、条件或标准）中的连续片段（不超过 80 字），不得改写、不得拼接，内部不要包含英文双引号；
6. 看不准时降低 confidence（LOW），不要强行给 HIGH；当正文较短时，请结合标题、分类、适用对象与补贴标准作出专业判断；
7. effect 为必填项，即使 causes 为空数组也必须从 6 个作用类型枚举中选一个最贴合的值（兜底供养/低保/特困选 GUARANTEE，公共服务/基础设施选 SERVICE），严禁留空；problem_solved 控制在 60 字以内。

致贫原因枚举（causes 只能从这些值中选）：
{build_causes}

作用类型枚举（effect 只能从这些值中选）：
{build_effects}

输出严格 JSON（勿用 Markdown 代码块）：
{{"causes": [...], "problem_solved": "...", "effect": "...", "audience_hint": [...], "evidence_quote": "...", "confidence": "..."}}
"""


def _truncate(value: Any, limit: int) -> str:
    """安全截断文本，保留原文前 limit 个字符。"""
    text = str(value or "").strip()
    return text[:limit]


def build_profile_payload(pm: Any, pmv: Any) -> dict[str, Any]:
    """把政策记录裁剪为画像输入（字段截断见设计文档 3.3.3）。"""
    amount_spec = getattr(pmv, "amount_spec", None) or {}
    return {
        "policy_version_id": getattr(pmv, "version_id", ""),
        "title": _truncate(getattr(pm, "canonical_name", ""), 60),
        "category_1": str(getattr(pm, "category_1", "") or ""),
        "category_2": _truncate(getattr(pm, "category_2", ""), 40),
        "category_3": _truncate(getattr(pm, "category_3", ""), 40),
        "content": _truncate(getattr(pmv, "content_text", ""), 300),
        "target_groups": _truncate(getattr(pmv, "target_groups_text", ""), 150),
        "conditions": _truncate(getattr(pmv, "conditions_text", ""), 200),
        "amount": _truncate(amount_spec.get("display_text"), 80),
    }


def build_profile_messages(payload: dict[str, Any]) -> list[dict[str, str]]:
    """组装画像提示词；并按一级分类注入类别先验（仅提示，不是判定依据）。"""
    prior_lines = [
        f"  致贫原因「{cause}」常见于：{'、'.join(cats)}"
        for cause, cats in CATEGORY_CAUSE_PRIOR.items()
    ]
    system = PROFILE_SYSTEM_PROMPT.format(
        build_causes="、".join(sorted(CAUSE_SET)),
        build_effects="、".join(EFFECT_VALUES),
    )
    system += "\n\n[类别先验提示]（仅供参考，不是判定依据）\n" + "\n".join(prior_lines)
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]


def _strip_code_fence(raw: str) -> str:
    """去掉模型可能输出的 ```json ... ``` 包裹。"""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
    return text


def _try_parse_profile_json(text: str) -> Optional[dict[str, Any]]:
    """尽力解析模型输出的 JSON 对象，容忍常见括号笔误（如结尾多余的 `]`）与尾逗号。"""
    candidates = [text]
    m = re.search(r"\{.*\}", text, flags=re.DOTALL)
    if m and m.group(0) != text:
        candidates.append(m.group(0))

    for cand in candidates:
        for variant in (
            cand,
            re.sub(r",\s*([}\]])", r"\1", cand),
            re.sub(
                r'"\s*\]\s*,\s*"(confidence|effect|causes|problem_solved|evidence_quote|audience_hint)"',
                r'", "\1"',
                re.sub(r'"\s*\]\s*\}', '"}', cand),
            ),
            re.sub(
                r",\s*([}\]])",
                r"\1",
                re.sub(
                    r'"\s*\]\s*,\s*"(confidence|effect|causes|problem_solved|evidence_quote|audience_hint)"',
                    r'", "\1"',
                    re.sub(r'"\s*\]\s*\}', '"}', cand),
                ),
            ),
        ):
            try:
                parsed = json.loads(variant)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                continue

    # 兜底：若仍因内部未转义引号或轻微截断导致 json.loads 失败，按字段提取合法值
    eff_m = re.search(r'"effect"\s*:\s*"([A-Za-z_]+)"', text)
    if not eff_m:
        return None
    causes_m = re.search(r'"causes"\s*:\s*\[([^\]]*)\]', text, flags=re.DOTALL)
    causes = re.findall(r'"([^"]+)"', causes_m.group(1)) if causes_m else []
    aud_m = re.search(r'"audience_hint"\s*:\s*\[([^\]]*)\]', text, flags=re.DOTALL)
    audience = re.findall(r'"([^"]+)"', aud_m.group(1)) if aud_m else []
    conf_m = re.search(r'"confidence"\s*:\s*"(HIGH|MEDIUM|LOW)"', text, flags=re.IGNORECASE)
    prob_m = re.search(r'"problem_solved"\s*:\s*"([^"\n]{2,160})', text)
    ev_m = re.search(r'"evidence_quote"\s*:\s*"([^"\n]{2,220})', text)
    return {
        "causes": causes,
        "problem_solved": prob_m.group(1).rstrip('",]}') if prob_m else "",
        "effect": eff_m.group(1),
        "audience_hint": audience,
        "evidence_quote": ev_m.group(1).rstrip('",]}') if ev_m else "",
        "confidence": conf_m.group(1).upper() if conf_m else "MEDIUM",
    }


def parse_profile_response(raw: str, policy_version_id: str) -> dict[str, Any]:
    """解析画像响应。

    返回 dict，含 ok 标记：
    - ok=True 时含 causes/problem_solved/effect/audience_hint/evidence_quote/confidence
    - ok=False 时含 error 字段，调用方应记为 FAILED
    """
    text = _strip_code_fence(raw)
    if not text:
        return {"ok": False, "error": "empty_response", "policy_version_id": policy_version_id}

    obj = _try_parse_profile_json(text)
    if obj is None:
        if "{" not in text:
            return {"ok": False, "error": "json_not_found", "policy_version_id": policy_version_id}
        return {"ok": False, "error": "json_parse_error", "policy_version_id": policy_version_id}

    effect = str(obj.get("effect") or "").upper()
    if effect not in EFFECT_VALUES:
        # effect 非法直接判失败，避免污染归因措辞
        return {"ok": False, "error": f"invalid_effect:{effect}", "policy_version_id": policy_version_id}

    confidence = str(obj.get("confidence") or "LOW").upper()
    if confidence not in _CONFIDENCE_VALUES:
        confidence = "LOW"

    raw_causes = obj.get("causes") or []
    causes = [
        str(c).strip() for c in raw_causes
        if isinstance(c, str) and str(c).strip() in CAUSE_SET
    ]
    # 去重保序
    causes = list(dict.fromkeys(causes))

    audience = [
        str(a).strip() for a in (obj.get("audience_hint") or [])
        if isinstance(a, str) and str(a).strip()
    ][:6]

    return {
        "ok": True,
        "policy_version_id": policy_version_id,
        "causes": causes,
        "problem_solved": _truncate(obj.get("problem_solved"), 100),
        "effect": effect,
        "audience_hint": audience,
        "evidence_quote": _truncate(obj.get("evidence_quote"), 200),
        "confidence": confidence,
    }


def causes_profiled_for(
    profile: Optional[dict[str, Any]],
    cause: str,
    *,
    min_confidence: str = "MEDIUM",
) -> bool:
    """判断画像是否声明能服务某致贫原因，且置信度达标。

    LOW 置信度不参与规则 1 的达标判定（但可作为线索）。
    """
    if not profile or profile.get("ok") is False:
        return False
    causes = profile.get("causes") or []
    if cause not in causes:
        return False
    order = {v: i for i, v in enumerate(_CONFIDENCE_VALUES)}
    conf = str(profile.get("confidence") or "LOW").upper()
    return order.get(conf, 99) <= order.get(min_confidence.upper(), 1)


async def generate_one_profile(
    db: Any,
    *,
    pm: Any,
    pmv: Any,
    profiles: Optional[dict[str, Any]] = None,
    budget: Any = None,
    revision: int = PROFILE_REVISION,
) -> dict[str, Any]:
    """生成单条政策画像：调用模型、解析、失败时重试一次，返回结果（不写库）。"""
    payload = build_profile_payload(pm, pmv)
    messages = build_profile_messages(payload)
    last_parsed: dict[str, Any] = {
        "ok": False,
        "error": "empty_response",
        "policy_version_id": payload["policy_version_id"],
        "model_name": "",
    }
    for attempt in range(2):
        res = await ModelScheduler.call_chat(
            db,
            messages=messages,
            profiles=profiles,
            purpose="policy_profile",
            max_tokens=650 if attempt == 0 else 760,
            temperature=0.0 if attempt == 0 else 0.15,
            timeout_sec=24.0,
            budget=budget,
            enabled=True,
        )
        if not res.value:
            last_parsed = {
                "ok": False,
                "error": res.status,
                "policy_version_id": payload["policy_version_id"],
                "model_name": getattr(res, "model_name", "") or "",
            }
            continue
        parsed = parse_profile_response(str(res.value), payload["policy_version_id"])
        parsed["model_name"] = getattr(res, "model_name", "") or ""
        if parsed.get("ok"):
            return parsed
        last_parsed = parsed
    return last_parsed


async def generate_profile_batch(
    db: Any,
    *,
    profiles: Optional[dict[str, Any]] = None,
    budget: Any = None,
    concurrency: int = 6,
    limit: Optional[int] = None,
    revision: int = PROFILE_REVISION,
    only_missing: bool = False,
    region_filter: Optional[str] = None,
    commit_every: int = 20,
) -> dict[str, int]:
    """批量生成政策语义画像并写库（支持增量断点续跑与并发安全落库）。

    返回 {"total": n, "ok": n, "failed": n, "skipped": n}。
    重要：先预加载模型配置，并发阶段仅执行模型 HTTP 调用，数据库写入通过
    db_lock 串行落库并定期提交，避免 SQLAlchemy AsyncSession 并发冲突。
    """
    from sqlalchemy import select
    from app.infrastructure.db.models import PolicyMeasure, PolicyMeasureVersion, PolicyCauseProfile
    from app.infrastructure.models.gateway import ModelGateway

    # 1. 取待处理政策（已发布版本）
    stmt = (
        select(PolicyMeasureVersion, PolicyMeasure)
        .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
        .where(PolicyMeasureVersion.status == "PUBLISHED")
    )
    if region_filter:
        stmt = stmt.where(PolicyMeasureVersion.region_text.contains(region_filter))
    rows = (await db.execute(stmt)).all() if db is not None else []

    existing_vids: set[str] = set()
    if db is not None and only_missing and rows:
        existing_rows = (await db.execute(
            select(PolicyCauseProfile.policy_version_id).where(
                PolicyCauseProfile.profile_revision == revision,
            )
        )).scalars().all()
        existing_vids = set(existing_rows)

    skipped = 0
    pending_rows = []
    for pmv, pm in rows:
        if only_missing and pmv.version_id in existing_vids:
            skipped += 1
            continue
        pending_rows.append((pmv, pm))
    if limit:
        pending_rows = pending_rows[:limit]

    # 预加载模型档案，避免多个并发协程同时通过同一 AsyncSession 查询 model_profile
    loaded_profiles = profiles
    if loaded_profiles is None and db is not None:
        try:
            loaded_profiles = await ModelGateway.get_profiles(db)
        except Exception:
            loaded_profiles = None

    total = len(pending_rows)
    ok = failed = 0
    written_since_commit = 0
    sem = asyncio.Semaphore(max(1, concurrency))
    db_lock = asyncio.Lock()

    async def process(pmv: Any, pm: Any) -> None:
        """处理单条：并发调模型 + 串行安全落库；异常只记失败不抛出。"""
        nonlocal ok, failed, written_since_commit
        async with sem:
            try:
                result = await generate_one_profile(
                    None if loaded_profiles is not None else db,
                    pm=pm, pmv=pmv, profiles=loaded_profiles, budget=budget, revision=revision,
                )
            except Exception as exc:
                logger.warning("policy_profile.error version=%s err=%s", pmv.version_id, type(exc).__name__)
                failed += 1
                return
            if not result.get("ok"):
                failed += 1
                return
            if db is None:
                ok += 1
                return
            async with db_lock:
                existing = (await db.execute(
                    select(PolicyCauseProfile).where(
                        PolicyCauseProfile.policy_version_id == pmv.version_id,
                        PolicyCauseProfile.profile_revision == revision,
                    )
                )).scalars().first()
                if existing is None:
                    existing = PolicyCauseProfile(
                        profile_id=f"PCP_{uuid.uuid4().hex[:12].upper()}",
                        policy_version_id=pmv.version_id,
                        profile_revision=revision,
                    )
                    db.add(existing)
                existing.causes = result.get("causes") or []
                existing.problem_solved = result.get("problem_solved") or ""
                existing.effect = result.get("effect") or "SERVICE"
                existing.audience_hint = result.get("audience_hint") or []
                existing.evidence_quote = result.get("evidence_quote") or ""
                existing.confidence = result.get("confidence") or "LOW"
                existing.model_name = result.get("model_name") or ""
                ok += 1
                written_since_commit += 1
                if written_since_commit >= max(1, commit_every):
                    await db.commit()
                    written_since_commit = 0

    await asyncio.gather(*(process(pmv, pm) for pmv, pm in pending_rows))
    if db is not None:
        await db.commit()
    return {"total": total, "ok": ok, "failed": failed, "skipped": skipped}


async def load_profile_map(
    db: Any,
    *,
    version_ids: list[str],
    revision: int = PROFILE_REVISION,
) -> dict[str, dict[str, Any]]:
    """批量读取画像，返回 {policy_version_id: profile_dict}，避免逐条查询造成 N+1。"""
    from sqlalchemy import select
    from app.infrastructure.db.models import PolicyCauseProfile

    if not version_ids:
        return {}
    rows = (await db.execute(
        select(PolicyCauseProfile).where(
            PolicyCauseProfile.policy_version_id.in_(version_ids),
            PolicyCauseProfile.profile_revision == revision,
        )
    )).scalars().all()
    return {
        r.policy_version_id: {
            "ok": True,
            "policy_version_id": r.policy_version_id,
            "causes": list(r.causes or []),
            "problem_solved": r.problem_solved or "",
            "effect": r.effect or "SERVICE",
            "audience_hint": list(r.audience_hint or []),
            "evidence_quote": r.evidence_quote or "",
            "confidence": r.confidence or "LOW",
        }
        for r in rows
    }
