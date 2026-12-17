"""在线对症判断：让大模型逐条判断"这条政策对这一户是否对症"。

中文说明：这是模型真正进入推荐判断链的核心环节。模型只回答"是否对症"，
不决定资格——资格由确定性规则引擎判定，规则 FALSE 的政策不会进入本环节。
模型判 MISFIT 时只降级为待核实线索，不删除，保留人工复核入口。
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import re
from time import perf_counter
from typing import Any, Optional

from app.config import settings
from app.domain.matching.llm_cache import TTLCache
from app.domain.matching.policy_conditions import is_already_known_verification_question
from app.infrastructure.models.scheduler import ModelScheduler

logger = logging.getLogger(__name__)

FIT_VALUES: tuple[str, ...] = ("FIT", "PARTIAL", "MISFIT")

# 提示词语义版本：提示词或判定口径调整时必须 +1，使旧缓存自动失效
FIT_PROMPT_VERSION = 10

# 对症判断结果缓存：同一户（事实指纹相同）+ 同一批候选政策可直接复用，
# 避免用户反复重算/补充信息后再次全量调用模型。容量与 TTL 见 TTLCache 说明。
_FIT_CACHE = TTLCache(max_entries=128, ttl_sec=900.0)


def _household_fingerprint(facts: dict[str, Any]) -> str:
    """把家庭事实压成指纹，用于对症判断缓存键。

    只纳入会改变“是否对症”的字段（困难原因、身份、成员健康/劳动力/就学/就业、收支），
    不含展示文案等易变内容，保证同户不同表述能命中同一缓存。
    """
    member_keys = (
        "role_name", "age", "labor_capacity", "is_student", "education_stages", "boarding",
        "health_tags", "diagnosis", "disability_level", "employment_status", "employment_stability",
        "work_location", "work_months", "medicare_enrolled", "resident_medicare", "employee_medicare",
        "pension_insurance_enrolled",
    )
    survey_prof = facts.get("survey_profile") if isinstance(facts.get("survey_profile"), dict) else {}
    slim = {
        "causes": sorted(str(x) for x in (facts.get("poverty_causes") or [])),
        "identities": sorted(str(x) for x in (facts.get("identities") or [])),
        "health": sorted(str(x) for x in (facts.get("health_tags") or [])),
        "region": facts.get("region"),
        "portrait": facts.get("household_portrait") or "",
        "aux": sorted(str(x) for x in (facts.get("auxiliary_insights") or [])),
        "survey": {
            "has": bool(survey_prof.get("has_survey")),
            "level": survey_prof.get("household_willingness_level") or "",
            "summary": survey_prof.get("summary_label") or "",
            "directives": survey_prof.get("directives") or {},
        } if survey_prof.get("has_survey") else None,
        "members": [
            {k: m.get(k) for k in member_keys}
            for m in (facts.get("members") or [])
        ],
        "income": facts.get("annual_household_income"),
        "per_capita": facts.get("annual_per_capita_income"),
        "rigid": facts.get("rigid_expenses"),
        "medical": facts.get("has_medical_need"),
        "housing": facts.get("has_housing_need"),
        "housing_safe": facts.get("housing_safe"),
        "water": facts.get("has_water_need"),
        "industry": facts.get("has_industry_need"),
    }
    raw = json.dumps(slim, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def _candidate_fingerprint(candidates: list[dict[str, Any]]) -> str:
    """候选政策指纹：同一批 measure/版本/规则判定才能复用同一份对症结论。"""
    rows = sorted(
        [
            str(c.get("measure_id") or ""),
            str(c.get("policy_version_id") or ""),
            str(c.get("rule_version_id") or ""),
            str(c.get("eligibility_status") or ""),
            str(c.get("category_primary") or ""),
        ]
        for c in candidates
    )
    raw = json.dumps(rows, ensure_ascii=False)
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def _cache_get(key: str) -> Optional[dict[str, dict[str, Any]]]:
    """读取对症判断缓存（LRU+TTL 由 TTLCache 统一维护）。"""
    return _FIT_CACHE.get(key)


def _cache_put(key: str, value: dict[str, dict[str, Any]]) -> None:
    """写入对症判断缓存，超容由 TTLCache 自动淘汰最久未用项。"""
    _FIT_CACHE.put(key, value)


FIT_JUDGE_SYSTEM_PROMPT = """你是江西省基层帮扶政策对症研判助手。严格基于输入的真实家庭事实与政策适用对象/资格条件，严禁猜测或脑补未提及特征，对编号 1..N 的每条候选政策判档：
- F(FIT)：直接缓解核心困难/致贫原因且真实受益对象吻合（患大病/慢病/住院时的医保/医疗救助/大病保险/资助参保/先诊疗后付费/一站式结算均判 F）；规则已核验符合的客观直享政策（具备耕地/务农的农机购置补贴与耕地地力保护补贴、0岁新生儿筛查、对应学段在校生资助、高龄/残疾/低保/特困/防贫保等）判 F 或 P；标「意愿辅助」且契合农户意向且户内有劳动力判 F。
- P(PARTIAL)：有明确事实关联、覆盖次要需求、具备普惠/直享基础条件或个别业务条件待核实。
- M(MISFIT)：与真实家庭事实、困难及农户意向无实质关联或相似度弱；政策适用对象/特殊身份（二女户/独生子女/退役士兵/退捕渔民/失能老人/高校毕业生等）户内并不存在或与家庭结构矛盾（如家里有儿子却推二女户）；政策针对的中考/高考加分/考取大学/特定学段/受益角色户内并无对应人员；医保险种/种养方向明显冲突（如仅愿养殖却推种植）。
规则：逐号输出不得漏号；系统内部已默认按困难帮扶监测口径评估，勿因身份或金额小或主要致困原因属其他类别而对真实符合条件的直享政策判 M，且单条政策只要户内任一成员符合条件即判 F/P 无需整户核验；有劳动力户的「意愿辅助」勿因因病/残/学判 M；evidence_need 严禁重复追问已知事实（0岁新生儿/已知学段/医保/属地/监测身份），且必须指向具体待核验成员与具体业务条件；理由≤8字；只输出单行紧凑JSON（无换行无代码块，仅待核验缺具体业务条件时加第3项核实问题）：
{"j":{"1":["F","大病医疗减负"],"2":["P","农机普惠直享"],"3":["M","户内无适用对象"]}}"""


def _household_summary(eligibility_facts: dict[str, Any]) -> dict[str, Any]:
    """把家庭事实整理为高信息密度、全要素的对症判断结构（含画像、成员学段/病种/残疾/务工/住房饮水）。"""
    members = []
    for m in (eligibility_facts.get("members") or [])[:8]:
        h_parts = [str(x) for x in (m.get("health_tags") or []) if x]
        if m.get("diagnosis") and str(m["diagnosis"]) not in h_parts:
            h_parts.append(str(m["diagnosis"]))
        if m.get("disability_level"):
            h_parts.append(f"{m['disability_level']}级残疾")
        entry: dict[str, Any] = {
            "role": m.get("role_name") or m.get("base_role") or "成员",
        }
        if m.get("age") is not None:
            entry["age"] = m["age"]
            if m["age"] == 0:
                entry["newborn"] = True
        if m.get("newborn") is True:
            entry["newborn"] = True
        if m.get("pregnant") is True or m.get("gestational_weeks") is not None:
            entry["pregnant"] = True
        if m.get("special_tags"):
            entry["special_tags"] = list(m["special_tags"])
        if h_parts:
            entry["health"] = "/".join(h_parts)
        if m.get("labor_capacity"):
            entry["labor"] = m["labor_capacity"]
        if m.get("is_student") is True:
            entry["is_student"] = True
            if m.get("education_stages"):
                entry["edu_stages"] = list(m["education_stages"])
            if m.get("boarding") is not None:
                entry["boarding"] = m["boarding"]
        if m.get("employment_status") and m.get("employment_status") != "UNKNOWN":
            entry["employment"] = m["employment_status"]
        if m.get("work_location"):
            entry["work_loc"] = m["work_location"]
        elif m.get("confirmed_out_of_province_work") is True:
            entry["work_loc"] = "省外"
        if m.get("work_months") or m.get("out_of_province_work_months"):
            entry["work_months"] = m.get("out_of_province_work_months") or m.get("work_months")
        if m.get("employee_medicare") is True:
            entry["medicare"] = "职工医保"
        elif m.get("resident_medicare") is True:
            entry["medicare"] = "居民医保"
        members.append(entry)

    out: dict[str, Any] = {
        "poverty_causes": list(eligibility_facts.get("poverty_causes") or []),
        "members": members,
        "health_tags": list(eligibility_facts.get("health_tags") or []),
        "has_medical_need": eligibility_facts.get("has_medical_need"),
        "wage_income": eligibility_facts.get("wage_income"),
        "business_income": eligibility_facts.get("business_income"),
        "annual_per_household_income": eligibility_facts.get("annual_household_income"),
        "annual_per_capita_income": eligibility_facts.get("annual_per_capita_income"),
        "rigid_expenses": eligibility_facts.get("rigid_expenses"),
        "identities": list(eligibility_facts.get("identities") or []),
        "employment_status": eligibility_facts.get("household_employment_status") or "",
    }
    if eligibility_facts.get("household_portrait"):
        out["portrait"] = eligibility_facts["household_portrait"]
    if eligibility_facts.get("region"):
        out["region"] = eligibility_facts["region"]
    if eligibility_facts.get("has_housing_need") is True:
        out["has_housing_need"] = True
    if eligibility_facts.get("has_water_need") is True:
        out["has_water_need"] = True
    if eligibility_facts.get("has_disaster_need") is True:
        out["has_disaster_need"] = True
    if eligibility_facts.get("has_industry_need") is True or eligibility_facts.get("_fam_has_farming") is True:
        out["has_farming"] = True
    if eligibility_facts.get("industry_crops"):
        out["industry_crops"] = list(eligibility_facts["industry_crops"])
    fam_res = eligibility_facts.get("family_resources") or (
        (eligibility_facts.get("survey_profile") or {}).get("family_resources")
        if isinstance(eligibility_facts.get("survey_profile"), dict)
        else None
    )
    if isinstance(fam_res, dict) and fam_res:
        out["family_resources"] = {k: v for k, v in fam_res.items() if v}
    aux_ins = [str(x) for x in (eligibility_facts.get("auxiliary_insights") or []) if str(x).strip()]
    if aux_ins:
        out["auxiliary_insights"] = aux_ins[:6]
    survey_prof = eligibility_facts.get("survey_profile")
    if isinstance(survey_prof, dict) and survey_prof.get("has_survey"):
        dirs = survey_prof.get("directives") or {}
        compact_dirs = {
            k: v for k, v in dirs.items()
            if v not in (None, False, "", [])
        }
        out["survey_willingness"] = {
            "level": survey_prof.get("household_willingness_level") or "",
            "score": survey_prof.get("household_total_score"),
            "summary": str(survey_prof.get("summary_label") or "")[:120],
            "directives": compact_dirs,
        }
    return out


def _candidate_summary(item: dict[str, Any]) -> dict[str, Any]:
    """把候选政策裁剪为高信噪比紧凑结构（含语义画像与未来意愿辅助标记），减少冗余提示词开销。"""
    profile = item.get("_cause_profile") or {}
    out: dict[str, Any] = {
        "measure_id": item.get("measure_id"),
        "title": item.get("measure_title") or "",
        "category_1": item.get("category_primary") or "",
        "rule_verdict": item.get("eligibility_status") or "",
    }
    if item.get("category_path"):
        out["category_path"] = " > ".join(str(x) for x in item["category_path"] if x)
    else:
        if item.get("category_2") or item.get("category_secondary"):
            out["category_2"] = item.get("category_secondary") or item.get("category_2") or ""
        if item.get("category_tertiary") and item.get("category_tertiary") != out.get("category_2"):
            out["category_3"] = item.get("category_tertiary")
    if item.get("willingness_assisted") or item.get("_survey_supplemented"):
        out["willingness_assisted"] = True
        if item.get("willingness_tag"):
            out["willingness_tag"] = item["willingness_tag"]
    if profile:
        out["profile"] = {
            "causes": list(profile.get("causes") or []),
            "problem_solved": str(profile.get("problem_solved") or "")[:28],
            "effect": profile.get("effect") or "",
        }
    reasons = [str(r)[:28] for r in (item.get("matched_reasons") or []) if "属地符合" not in str(r)][:1]
    if reasons:
        out["rule_reasons"] = reasons
    return out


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


def _format_compact_fit_user_prompt(payload: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """把对症判断输入压缩为高信噪比管道文本（较嵌套 JSON 节省 ~75% 字符），并返回编号→measure_id 映射。"""
    hh = payload.get("household") or {}
    hh_bits: list[str] = []
    if hh.get("region"):
        hh_bits.append(str(hh["region"]))
    if hh.get("identities"):
        hh_bits.append("/".join(str(x) for x in hh["identities"][:3]))
    if hh.get("poverty_causes"):
        hh_bits.append("致困:" + "/".join(str(x) for x in hh["poverty_causes"]))
    if hh.get("health_tags"):
        hh_bits.append("健康:" + "/".join(str(x) for x in hh["health_tags"][:3]))
    fin = []
    if hh.get("annual_per_household_income") is not None:
        fin.append(f"年收{hh['annual_per_household_income']}")
    if hh.get("annual_per_capita_income") is not None:
        fin.append(f"人均{hh['annual_per_capita_income']}")
    if hh.get("rigid_expenses") is not None:
        fin.append(f"刚性{hh['rigid_expenses']}")
    if fin:
        hh_bits.append("/".join(fin))
    if hh.get("has_housing_need"):
        hh_bits.append("住房需求")
    if hh.get("has_water_need"):
        hh_bits.append("饮水需求")
    if hh.get("has_disaster_need"):
        hh_bits.append("因灾受损")
    if hh.get("has_farming"):
        crop_txt = "/".join(str(x) for x in (hh.get("industry_crops") or [])[:4])
        hh_bits.append(f"务农({crop_txt})" if crop_txt else "务农/有耕地")
    if isinstance(hh.get("family_resources"), dict) and hh["family_resources"]:
        res_txt = "/".join(f"{k}{v}" for k, v in list(hh["family_resources"].items())[:3])
        hh_bits.append(f"资源:{res_txt}")
    if hh.get("portrait"):
        hh_bits.append("画像:" + str(hh["portrait"])[:45])

    mem_parts: list[str] = []
    for m in hh.get("members") or []:
        if not isinstance(m, dict):
            continue
        bits = [str(m.get("role") or "成员")]
        if m.get("age") is not None:
            bits.append(f"{m['age']}岁")
        if m.get("newborn"):
            bits.append("新生儿")
        if m.get("pregnant"):
            bits.append("妊娠期")
        if m.get("health"):
            bits.append(str(m["health"])[:18])
        if m.get("labor"):
            bits.append(str(m["labor"])[:10])
        if m.get("is_student"):
            st = "/".join(str(x) for x in (m.get("edu_stages") or []))
            bits.append(f"在读{st}" if st else "在读")
        if m.get("work_loc"):
            wm = f"{m['work_months']}月" if m.get("work_months") else ""
            bits.append(f"{m['work_loc']}务工{wm}")
        if m.get("medicare"):
            bits.append(str(m["medicare"]))
        mem_parts.append(f"{bits[0]}({','.join(bits[1:])})" if len(bits) > 1 else bits[0])

    lines = ["户情：" + "｜".join(hh_bits)]
    if mem_parts:
        lines.append("成员：" + "、".join(mem_parts))
    if hh.get("auxiliary_insights"):
        lines.append("辅助：" + "；".join(str(x)[:28] for x in hh["auxiliary_insights"][:4]))
    sw = hh.get("survey_willingness")
    if isinstance(sw, dict) and sw.get("summary"):
        lines.append("未来意愿：" + str(sw["summary"])[:90])

    lines.append("候选(号|名称|分类|态|作用)：")
    index_to_id: dict[str, str] = {}
    for idx, c in enumerate(payload.get("candidates") or [], start=1):
        mid = str(c.get("measure_id") or "").strip()
        if not mid:
            continue
        k = str(idx)
        index_to_id[k] = mid
        title = str(c.get("title") or "")[:30]
        cpath = str(c.get("category_path") or c.get("category_1") or "")[:30]
        rv = "核" if c.get("rule_verdict") == "PENDING_FACTS" else "符"
        will = "·意愿辅助" if c.get("willingness_assisted") else ""
        prof = c.get("profile") or {}
        prob = str(prof.get("problem_solved") or "")[:24]
        if not prob and c.get("rule_reasons"):
            prob = str(c["rule_reasons"][0])[:24]
        lines.append(f"{k}|{title}|{cpath}|{rv}{will}|{prob}")
    return "\n".join(lines), index_to_id


def build_fit_messages(
    payload: dict[str, Any],
    *,
    return_index_map: bool = False,
) -> Any:
    """组装对症判断提示词（默认使用紧凑管道格式，大幅压缩 Token 开销）。"""
    user_txt, index_to_id = _format_compact_fit_user_prompt(payload)
    msgs = [
        {"role": "system", "content": FIT_JUDGE_SYSTEM_PROMPT},
        {"role": "user", "content": user_txt},
    ]
    if return_index_map:
        return msgs, index_to_id
    return msgs


def _strip_code_fence(raw: str) -> str:
    """去掉模型可能输出的 ```json ... ``` 包裹。"""
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
    return text


_SHORT_FIT_MAP = {"F": "FIT", "FIT": "FIT", "P": "PARTIAL", "PARTIAL": "PARTIAL", "M": "MISFIT", "MISFIT": "MISFIT"}


def parse_fit_response(
    raw: str,
    valid_measure_ids: set[str],
    *,
    index_to_id: Optional[dict[str, str]] = None,
) -> dict[str, dict[str, Any]]:
    """解析对症判断响应（兼容紧凑编号格式 {"j":{"1":["F","理由"]}} 与旧版 judgements 数组）。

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

    # 1. 优先解析新版紧凑编号字典 {"j":{"1":["F","理由",可选核实问题], ...}}
    out: dict[str, dict[str, Any]] = {}
    idx_map = index_to_id or {}
    compact_map = obj.get("j") if isinstance(obj, dict) and isinstance(obj.get("j"), dict) else None
    if compact_map is None and isinstance(obj, dict) and idx_map and any(k in idx_map for k in obj.keys()):
        compact_map = obj
    if isinstance(compact_map, dict):
        for k, val in compact_map.items():
            mid = idx_map.get(str(k).strip(), str(k).strip())
            if not mid or mid not in valid_measure_ids:
                continue
            if isinstance(val, list) and val:
                raw_fit = str(val[0] or "").strip().upper()
                reason = str(val[1] or "")[:40] if len(val) > 1 else ""
                ev_need = str(val[2] or "")[:80] if len(val) > 2 else ""
            elif isinstance(val, dict):
                raw_fit = str(val.get("fit") or val.get("f") or "").strip().upper()
                reason = str(val.get("reason") or val.get("r") or "")[:40]
                ev_need = str(val.get("evidence_need") or val.get("e") or "")[:80]
            elif isinstance(val, str):
                raw_fit = val.strip().upper()
                reason = ""
                ev_need = ""
            else:
                continue
            out[mid] = {
                "fit": _SHORT_FIT_MAP.get(raw_fit, "PARTIAL"),
                "reason": reason,
                "matched_members": [],
                "evidence_need": ev_need,
            }
        if out:
            return out

    # 2. 容错解析截断的紧凑编号项（如 "1":["F","大病减负"]）
    if idx_map and '"j"' in text:
        for m_pair in re.finditer(r'"(\d+)"\s*:\s*\[\s*"([FPM]|FIT|PARTIAL|MISFIT)"\s*(?:,\s*"([^"]*)")?(?:\s*,\s*"([^"]*)")?\s*\]', text, flags=re.IGNORECASE):
            mid = idx_map.get(m_pair.group(1))
            if not mid or mid not in valid_measure_ids:
                continue
            out[mid] = {
                "fit": _SHORT_FIT_MAP.get(m_pair.group(2).upper(), "PARTIAL"),
                "reason": str(m_pair.group(3) or "")[:40],
                "matched_members": [],
                "evidence_need": str(m_pair.group(4) or "")[:80],
            }
        if out:
            return out

    # 3. 兼容旧版 {"judgements":[{"measure_id":"...","fit":"...","reason":"..."}]}
    judgements: list[Any] = []
    if isinstance(obj, dict) and isinstance(obj.get("judgements"), list):
        judgements = obj["judgements"]
    elif isinstance(obj, list):
        judgements = obj
    else:
        for obj_match in re.finditer(r'\{[^{}]*"measure_id"\s*:\s*"[^"]+"[^{}]*\}', text):
            try:
                sub = json.loads(obj_match.group(0))
                if isinstance(sub, dict):
                    judgements.append(sub)
            except Exception:
                continue
    if not judgements:
        return {}

    for entry in judgements:
        if not isinstance(entry, dict):
            continue
        mid = str(entry.get("measure_id") or "").strip()
        if not mid or mid not in valid_measure_ids:
            continue
        fit = _SHORT_FIT_MAP.get(str(entry.get("fit") or "").upper(), "PARTIAL")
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


# 有确凿家庭事实支撑的大类：模型若仍判 MISFIT，按部分对症保留，不降级成“参考/备选”线索，
# 避免把规则已核验符合的客观直享政策（农机购置补贴、耕地地力补贴、新生儿筛查、在校资助、低保/养老等）误压到参考。
_EVIDENCE_GUARDED_CATEGORIES = {
    "健康帮扶",
    "公益岗位帮扶",
    "就业帮扶",
    "生产生活条件改善",
    "产业帮扶",
    "义务教育保障",
    "其他教育帮扶",
    "综合保障",
    "住房安全保障",
    "饮水安全保障",
    "因灾救助",
    "金融帮扶",
}


def _household_has_medical_evidence(facts: Optional[dict[str, Any]]) -> bool:
    """判断家庭是否有确凿的就医或特定人群健康筛查事实（医疗需求、大病/慢性病、新生儿/孕产妇）。"""
    if not facts:
        return False
    if facts.get("has_medical_need") is True:
        return True
    tags = [str(t) for t in (facts.get("health_tags") or [])]
    tags += [str(t) for m in (facts.get("members") or []) for t in (m.get("health_tags") or [])]
    return any(("大病" in t or "重病" in t or "慢性病" in t) for t in tags)


def _household_has_employment_need(facts: Optional[dict[str, Any]]) -> bool:
    """判断家庭是否确有就业帮扶需求：存在未就业、弱/半劳动力、就业不稳定或明确务工/考证成员。"""
    if not facts:
        return False
    for m in facts.get("members") or []:
        labor = str(m.get("labor_capacity") or "")
        if "弱劳动" in labor or "半劳动" in labor:
            return True
        if str(m.get("employment_status") or "").upper() == "UNEMPLOYED":
            return True
        if str(m.get("employment_stability") or "").upper() == "UNSTABLE":
            return True
        if m.get("confirmed_out_of_province_work") is True or m.get("work_location"):
            return True
        if m.get("first_skill_assessment") is True or m.get("skill_assessment_certificate") is True:
            return True
    return False


def _household_has_farming_evidence(facts: Optional[dict[str, Any]]) -> bool:
    """判断家庭是否有务农、耕地/林地/水面资源或农业生产经营事实。"""
    if not facts:
        return False
    if facts.get("_fam_has_farming") is True or facts.get("has_industry_need") is True or facts.get("has_farmland") is True:
        return True
    if facts.get("industry_crops"):
        return True
    try:
        if float(facts.get("business_income") or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    for res in (
        facts.get("family_resources"),
        (facts.get("survey_profile") or {}).get("family_resources")
        if isinstance(facts.get("survey_profile"), dict)
        else None,
    ):
        if isinstance(res, dict) and any(
            any(k in str(rk) for k in ("耕地", "林地", "林果", "牧草", "水面", "水田", "旱地"))
            and (float(rv) > 0 if isinstance(rv, (int, float)) else False)
            for rk, rv in res.items()
        ):
            return True
    return False


def _has_evidence_for_item(item: dict[str, Any], facts: Optional[dict[str, Any]]) -> bool:
    """按政策大类与具体条目核验依据，判断家庭是否有确凿事实支撑规则已符合的政策不被模型误杀为 MISFIT。"""
    if not facts:
        return False
    category = str(item.get("category_primary") or "")
    title = str(item.get("measure_title") or "")
    reasons_blob = " ".join(str(r) for r in (item.get("matched_reasons") or []))
    members = facts.get("members") or []

    # 特定窄受众或明确直享条款通过规则引擎命中时（如0岁新生儿筛查、孕产妇、重度残疾、孤儿等）直接保护
    if "特定受众符合" in reasons_blob or "普惠直享" in reasons_blob or "符合新生儿" in reasons_blob:
        return True

    if category == "健康帮扶":
        if _household_has_medical_evidence(facts):
            return True
        if "新生儿" in title and any(
            (m.get("age") is not None and m["age"] == 0)
            or m.get("newborn") is True
            or m.get("birth_age_hours") is not None
            for m in members
        ):
            return True
        if any(k in title for k in ("孕妇", "产前", "孕产妇")) and any(
            m.get("pregnant") is True or m.get("gestational_weeks") is not None for m in members
        ):
            return True
        return False

    if category in ("公益岗位帮扶", "就业帮扶"):
        return _household_has_employment_need(facts)

    if category == "生产生活条件改善":
        return _household_has_farming_evidence(facts)

    if category == "产业帮扶":
        from app.domain.matching.aid_rules import is_whole_household_no_labor

        if is_whole_household_no_labor(facts):
            return False
        if item.get("_survey_demoted"):
            return False
        return _household_has_farming_evidence(facts)

    if category in ("义务教育保障", "其他教育帮扶"):
        return any(m.get("is_student") is True or bool(m.get("education_stages")) for m in members)

    if category == "综合保障":
        has_ids = bool(facts.get("identities"))
        has_elder_or_dis = any(
            (m.get("age") is not None and m["age"] >= 60)
            or m.get("disability_certified") is True
            or bool(m.get("disability_level"))
            or "残疾" in " ".join(m.get("health_tags") or [])
            for m in members
        )
        return has_ids or has_elder_or_dis or ("身份符合" in reasons_blob) or ("养老" in reasons_blob)

    if category == "住房安全保障":
        return facts.get("has_housing_need") is True or facts.get("housing_hazard_grade") in ("C", "D")

    if category == "饮水安全保障":
        return facts.get("has_water_need") is True

    if category == "因灾救助":
        return (
            facts.get("has_disaster_need") is True
            or facts.get("disaster_housing_damage") is True
            or any("灾" in str(c) for c in (facts.get("poverty_causes") or []))
        )

    if category == "金融帮扶":
        if "防贫保" in title and (bool(facts.get("identities")) or bool(facts.get("poverty_causes"))):
            return True
        survey_dirs = ((facts.get("survey_profile") or {}).get("directives") or {}) if isinstance(facts.get("survey_profile"), dict) else {}
        if survey_dirs.get("prefer_micro_loan"):
            return True
        return False

    return False


def _has_evidence_for_category(category: str, facts: Optional[dict[str, Any]]) -> bool:
    """兼容旧调用入口：按政策大类判断家庭是否有确凿事实支撑。"""
    return _has_evidence_for_item({"category_primary": category}, facts)


def apply_fit_verdicts(
    *,
    items_dto: list[dict[str, Any]],
    policy_leads: list[dict[str, Any]],
    judgements: dict[str, dict[str, Any]],
    eligibility_facts: Optional[dict[str, Any]] = None,
) -> dict[str, int]:
    """按 3.3.4 的裁决表把 fit 结果落到位。

    重要：
    - MISFIT 只降级不删除（保证"有据可查"）
    - 模型漏判的候选标 _fit_missing，保留原状
    - 本函数不改变已确认之外的资格真相（资格由规则决定，模型不能翻案）
    - 家庭已有确凿事实（如大病/住院/医疗支出）且规则判定符合时，MISFIT 降级为“部分对症存疑”，
      不再标成待核验——待核验的语义是“缺信息”，不是“模型认为不对症”。
    """
    stats = {
        "promoted": 0, "kept": 0, "demoted_to_leads": 0, "missing": 0,
        "fit_count": 0, "partial_count": 0, "misfit_count": 0, "misfit_overridden": 0,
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
        is_willingness_item = bool(item.get("willingness_assisted") or item.get("_survey_supplemented"))
        if (
            fit == "MISFIT"
            and item.get("_rule_verdict") == "TRUE"
            and is_willingness_item
        ):
            from app.domain.matching.aid_rules import is_whole_household_no_labor

            if not (eligibility_facts and is_whole_household_no_labor(eligibility_facts)):
                # 未来发展意愿辅助推荐已通过规则核验且家庭非整户无劳动力：不降级为不对症，按部分对症保留
                fit = "PARTIAL"
                item["fit_note"] = "未来发展意愿辅助推荐（语义存疑，按部分对症保留）"
                stats["misfit_overridden"] += 1
        elif (
            fit == "MISFIT"
            and item.get("_rule_verdict") == "TRUE"
            and str(item.get("category_primary") or "") in _EVIDENCE_GUARDED_CATEGORIES
            and _has_evidence_for_item(item, eligibility_facts)
        ):
            # 规则已确认符合，且家庭确有对应客观事实（如耕地/务农直享、新生儿、在读、医疗/低保等）：
            # 模型仅因主致困原因属其他类别而判 MISFIT 时不误压到参考，按部分对症保留在正式推荐表
            fit = "PARTIAL"
            item["fit_note"] = "规则与客观事实已符合（语义判定存疑，按部分对症保留）"
            stats["misfit_overridden"] += 1
        if fit == "FIT":
            stats["fit_count"] += 1
        elif fit == "PARTIAL":
            stats["partial_count"] += 1
        elif fit == "MISFIT":
            stats["misfit_count"] += 1
        if fit == "MISFIT":
            # 降级为扩展备选线索：复制一份并标注，原 item 不再保留在正式推荐。
            # 注意：这里的问题是“模型认为不对症”，不是“缺信息”，因此不能显示为待核验，也不使用含糊的“参考”字样。
            demoted = {**item}
            demoted["eligibility_status"] = "SEMANTIC_MISFIT"
            demoted["eligibility_label"] = "扩展备选（待复核）"
            demoted["fit_note"] = "语义判定可能不对症，建议人工复核"
            demoted["semantic_reason"] = judgement.get("reason") or ""
            demoted["_fit"] = "MISFIT"
            demoted["fit_verdict"] = "MISFIT"
            policy_leads.append(demoted)
            stats["demoted_to_leads"] += 1
            continue
        item["semantic_reason"] = judgement.get("reason") or ""
        item["_fit"] = fit
        item["fit_verdict"] = fit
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
        lead["fit_verdict"] = fit
        if fit == "PARTIAL":
            lead["fit_note"] = "部分对症"
        elif fit == "MISFIT":
            lead["fit_note"] = "语义判定可能不对症，建议人工复核"
        elif fit == "FIT":
            need = _clean_evidence_need(judgement.get("evidence_need") or "")
            if need and not is_already_known_verification_question(need, eligibility_facts, lead.get("beneficiaries")):
                mf = list(lead.get("missing_fields") or [])
                if need not in mf:
                    mf.append(need)
                lead["missing_fields"] = mf
        stats["kept"] += 1

    return stats


async def _judge_chunk(
    *,
    eligibility_facts: dict[str, Any],
    candidates: list[dict[str, Any]],
    profiles: Optional[dict[str, Any]],
    budget: Any,
    max_candidates: int,
) -> tuple[dict[str, dict[str, Any]], str]:
    """对一批候选政策执行一次模型调用并解析结果（供分块并发复用）。

    说明：这里显式传 db=None——profiles 已在上层统一取好，模型网关不需要再用数据库会话；
    这样多个分块可以真正并发，不会因为共享同一个 AsyncSession 而互相阻塞或报错。
    """
    payload = build_fit_payload(
        eligibility_facts=eligibility_facts,
        candidates=candidates,
        max_candidates=max_candidates,
    )
    valid_ids = {c["measure_id"] for c in payload["candidates"] if c.get("measure_id")}
    if not valid_ids:
        return {}, "SKIPPED_NOT_NEEDED"
    msgs, index_to_id = build_fit_messages(payload, return_index_map=True)
    res = await ModelScheduler.call_chat(
        None,
        messages=msgs,
        profiles=profiles,
        purpose="fit_judge",
        max_tokens=360,
        temperature=0.0,
        timeout_sec=max(25.0, float(getattr(settings, "CHAT_FIT_JUDGE_TIMEOUT_SEC", 20.0))),
        budget=budget,
        enabled=True,
    )
    if not res.value:
        return {}, res.status
    return parse_fit_response(str(res.value), valid_ids, index_to_id=index_to_id), res.status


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
    - CALLED / CACHE_HIT / FALLBACK_TIMEOUT / FALLBACK_PARSE_ERROR / SKIPPED_NO_ENDPOINT / DISABLED
    任何失败都返回空 map，由调用方按 PARTIAL 降级（不删除、不强推）。

    性能说明（两处优化）：
    1）候选政策按 CHAT_FIT_JUDGE_CHUNKS 分块并发调用：本地模型单次生成受吞吐限制，
       拆成 2 块并发可把 11 条候选的判定从 ~4.7s 降到 ~3.6s（块数再多会争抢模型槽位，反而变慢）；
    2）同户同候选批次的判定结果按指纹缓存（LRU+TTL），用户补充信息后重算可直接命中。
    """
    if not enabled or not getattr(settings, "ENABLE_LLM_FIT_JUDGE", True):
        return {}, "DISABLED", 0.0
    if not candidates:
        return {}, "SKIPPED_NOT_NEEDED", 0.0

    max_candidates = int(getattr(settings, "CHAT_FIT_JUDGE_MAX_CANDIDATES", 16))
    trimmed = sorted(
        candidates,
        key=lambda c: (c.get("_priority_tier", 2), -float(c.get("_final_score", 0.0) or 0.0)),
    )[:max_candidates]
    if not trimmed:
        return {}, "SKIPPED_NOT_NEEDED", 0.0

    # 结果缓存键 = 家庭事实指纹 + 候选批指纹 + 提示词版本
    cache_key = hashlib.md5(
        f"{FIT_PROMPT_VERSION}|{_household_fingerprint(eligibility_facts)}|{_candidate_fingerprint(trimmed)}".encode()
    ).hexdigest()
    cached = _cache_get(cache_key)
    if cached is not None:
        return copy.deepcopy(cached), "CACHE_HIT", 0.0

    started = perf_counter()
    # profiles 只取一次，避免每个分块各查一次库；取不到时回退到单块（仍可正常调用）
    if profiles is None and db is not None:
        try:
            from app.infrastructure.models.gateway import ModelGateway

            profiles = await ModelGateway.get_profiles(db)
        except Exception:  # 档案读取失败不影响主流程，交给模型网关按默认配置处理
            profiles = None

    chunk_count = max(1, int(getattr(settings, "CHAT_FIT_JUDGE_CHUNKS", 1)))
    # 仅在显式配置多分块且候选足够多时拆分，避免多户并发下自相争抢模型槽位
    chunk_count = min(chunk_count, 2, max(1, len(trimmed) // 6))
    size = (len(trimmed) + chunk_count - 1) // chunk_count
    chunks = [trimmed[i:i + size] for i in range(0, len(trimmed), size)]

    results = await asyncio.gather(
        *(
            _judge_chunk(
                eligibility_facts=eligibility_facts,
                candidates=chunk,
                profiles=profiles,
                budget=budget,
                max_candidates=max_candidates,
            )
            for chunk in chunks
        ),
        return_exceptions=True,
    )

    merged: dict[str, dict[str, Any]] = {}
    statuses: list[str] = []
    for res in results:
        if isinstance(res, Exception):
            statuses.append("FALLBACK_ERROR")
            continue
        part, status = res
        statuses.append(status)
        merged.update(part)
    elapsed_ms = (perf_counter() - started) * 1000

    if not merged:
        failure = next((s for s in statuses if s not in ("CALLED",)), "FALLBACK_PARSE_ERROR")
        return {}, failure, elapsed_ms
    if any(s not in ("CALLED", "SKIPPED_NOT_NEEDED") for s in statuses):
        # 部分分块失败时仍返回已成功的判定，但要留痕，便于发现模型端不稳定
        logger.warning("fit_judge.partial statuses=%s judged=%d/%d", statuses, len(merged), len(trimmed))
    _cache_put(cache_key, merged)
    return merged, "CALLED", elapsed_ms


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
    # 批量场景下先取一次模型档案：避免多户并发时同一个数据库会话被同时读取
    if profiles is None and db is not None:
        try:
            from app.infrastructure.models.gateway import ModelGateway

            profiles = await ModelGateway.get_profiles(db)
        except Exception:  # 档案读取失败不影响逐户调用，交给网关按默认配置处理
            profiles = None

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
