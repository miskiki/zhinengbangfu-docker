"""逐条核实“待核验”是真缺信息还是假核验（离线全库版）。

中文说明：
推荐服务已经会在每次评估后自动自检（结果写入 pipeline_trace.verification_audit），
本脚本用于**离线全库审计**：换一套家庭事实，把 9483 条已审批规则全部跑一遍，
定位还有哪些字段属于“家庭已有值却判未知”的假核验。

日常无需手工执行；仅在排查大面积误判、或调整规则引擎后做回归时使用。

用法（在 backend 目录下执行）：
    python -m scripts.audit_pending_verifications --facts /tmp/facts.json
    python -m scripts.audit_pending_verifications --session SES_79EC574E6A
    python -m scripts.audit_pending_verifications --facts /tmp/facts.json --csv /tmp/audit.csv
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select

from app.domain.matching.pending_audit import audit_pending_rule
from app.domain.matching.rule_engine import DeterministicRuleEngine
from app.infrastructure.db.models import PolicyMeasure, PolicyMeasureVersion, PolicyRuleVersion
from app.infrastructure.db.session import AsyncSessionLocal


async def load_rules() -> list[dict[str, Any]]:
    """从数据库读取全部已审批规则（含政策名、地区、类别）。"""
    async with AsyncSessionLocal() as db:
        rows = (await db.execute(
            select(
                PolicyMeasure.canonical_name,
                PolicyMeasureVersion.region_text,
                PolicyMeasure.category_1,
                PolicyRuleVersion.rule_json,
            )
            .join(PolicyMeasureVersion, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
            .join(PolicyRuleVersion, PolicyRuleVersion.version_id == PolicyMeasureVersion.version_id)
            .where(PolicyRuleVersion.status == "APPROVED")
        )).all()
    return [
        {"name": name, "region": region, "category": category, "rule": rule}
        for name, region, category, rule in rows
    ]


async def load_facts_from_session(session_id: str) -> dict[str, Any]:
    """从会话家庭快照读取最新一份家庭事实。"""
    from app.infrastructure.db.models import SessionFamilyState

    async with AsyncSessionLocal() as db:
        row = (await db.execute(
            select(SessionFamilyState.facts_json)
            .where(SessionFamilyState.session_id == session_id, SessionFamilyState.is_current.is_(True))
            .order_by(SessionFamilyState.created_at.desc())
            .limit(1)
        )).scalar_one_or_none()
    if not row:
        raise SystemExit(f"会话 {session_id} 没有当前家庭快照")
    return dict(row)


async def run_audit(facts: dict[str, Any], *, limit: int, csv_path: Optional[Path]) -> None:
    """执行审计并按字段汇总假核验与真实缺项。"""
    rules = await load_rules()
    pending = 0
    fake_by_field: Counter[str] = Counter()
    real_by_field: Counter[str] = Counter()
    fake_examples: dict[str, list[str]] = defaultdict(list)
    rows: list[dict[str, Any]] = []

    for row in rules:
        verdict = DeterministicRuleEngine.evaluate_measure(
            rule_json=row["rule"], approval_state="APPROVED", family_facts=facts,
        )
        if verdict.get("eligibility_label") != "待核验":
            continue
        pending += 1
        details = audit_pending_rule(row["rule"], facts)
        fake = [d for d in details if d["has_value"]]
        real = [d for d in details if not d["has_value"]]
        for d in fake:
            fake_by_field[d["field"]] += 1
            if len(fake_examples[d["field"]]) < 3:
                fake_examples[d["field"]].append(f"{row['name']}（{row['region'] or '省级'}）")
        for d in real:
            real_by_field[d["field"]] += 1
        rows.append({
            "政策": row["name"],
            "地区": row["region"] or "",
            "类别": row["category"] or "",
            "假核验字段": "、".join(sorted({d["field"] for d in fake})) or "",
            "真缺字段": "、".join(sorted({d["field"] for d in real})) or "",
            "缺失提示": "；".join(d["missing"] for d in details if d["missing"])[:200],
        })

    print(f"已审批规则总数：{len(rules)}")
    print(f"当前家庭被判“待核验”的政策：{pending} 条")
    print("\n=== 假核验字段（家庭已有值，代码没读清）===")
    if not fake_by_field:
        print("  无")
    for field, count in fake_by_field.most_common():
        print(f"  {count:5}  {field}")
        for example in fake_examples[field]:
            print(f"         例：{example}")
    print("\n=== 真实缺项字段（家庭确实没有该信息）===")
    if not real_by_field:
        print("  无")
    for field, count in real_by_field.most_common(20):
        print(f"  {count:5}  {field}")

    print(f"\n=== 待核验明细（最多 {limit} 条）===")
    for item in rows[:limit]:
        print(f"- {item['政策']}（{item['地区']}）｜假核验：{item['假核验字段'] or '无'}｜真缺：{item['真缺字段'] or '无'}")

    if csv_path:
        with csv_path.open("w", newline="", encoding="utf-8-sig") as fh:
            writer = csv.DictWriter(fh, fieldnames=["政策", "地区", "类别", "假核验字段", "真缺字段", "缺失提示"])
            writer.writeheader()
            writer.writerows(rows)
        print(f"\n明细已写入 {csv_path}")


def main() -> None:
    """命令行入口：解析参数、载入家庭事实并执行审计。"""
    parser = argparse.ArgumentParser(description="逐条核实待核验是否为假核验（离线全库）")
    parser.add_argument("--facts", help="家庭事实 JSON 文件路径")
    parser.add_argument("--session", help="会话 ID（读取其当前家庭快照）")
    parser.add_argument("--csv", help="导出明细 CSV 路径")
    parser.add_argument("--limit", type=int, default=30, help="控制台最多打印多少条政策明细")
    args = parser.parse_args()

    if args.facts:
        facts = json.loads(Path(args.facts).read_text(encoding="utf-8"))
    elif args.session:
        facts = asyncio.run(load_facts_from_session(args.session))
    else:
        raise SystemExit("请提供 --facts 或 --session")

    asyncio.run(run_audit(facts, limit=args.limit, csv_path=Path(args.csv) if args.csv else None))


if __name__ == "__main__":
    main()
