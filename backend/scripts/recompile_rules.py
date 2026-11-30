"""Preview or stage versioned policy rules without altering active versions.

Run from the backend directory with python -m scripts.recompile_rules.
The default is a read-only preview. Explicit --stage creates pending versions.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import select

from app.domain.policy.rule_builder import AutoRuleBuilder
from app.infrastructure.db.models import (
    PolicyDocument, PolicyMeasure, PolicyMeasureSource, PolicyMeasureVersion, PolicyRuleVersion,
)
from app.infrastructure.db.session import AsyncSessionLocal


async def recompile_all_published_rules(*, stage: bool = False, category: str | None = None) -> dict:
    counts = Counter()
    categories = Counter()
    async with AsyncSessionLocal() as db:
        stmt = (
            select(PolicyMeasureVersion, PolicyMeasure, PolicyRuleVersion)
            .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
            .join(PolicyRuleVersion, PolicyRuleVersion.version_id == PolicyMeasureVersion.version_id)
            .where(PolicyMeasureVersion.status == "PUBLISHED")
        )
        if category:
            stmt = stmt.where(PolicyMeasure.category_1 == category)
        rows = (await db.execute(stmt)).all()
        source_rows = (await db.execute(
            select(PolicyMeasureSource, PolicyDocument.issue_region)
            .outerjoin(PolicyDocument, PolicyMeasureSource.document_id == PolicyDocument.document_id)
        )).all()
        sources = {}
        for source, issued_in in source_rows:
            sources.setdefault(source.version_id, []).append((source, issued_in))
        drafts = set((await db.execute(
            select(PolicyMeasureVersion.measure_id).where(PolicyMeasureVersion.status == "DRAFT")
        )).scalars())
        existing_version_ids = set((await db.execute(select(
            PolicyMeasureVersion.version_id
        ))).scalars()) if stage else set()
        for version, measure, stored_rule in rows:
            refs = sources.get(version.version_id) or []
            if not refs:
                counts["missing_source"] += 1
                continue
            source_ids = [source.source_ref_id for source, _ in refs]
            business_data = AutoRuleBuilder.version_business_data(measure, version)
            business_data["issue_region"] = next((region for _, region in refs if region), "")
            compiled = AutoRuleBuilder.build_rule_dsl(business_data=business_data, source_ref_id=source_ids[0])
            rule_keys = ("schema_version", "scope", "eligibility", "exclusions", "policy_role", "source_blockers")
            if all(compiled.get(key) == stored_rule.rule_json.get(key) for key in rule_keys):
                counts["unchanged"] += 1
                continue
            counts["changed"] += 1
            categories[measure.category_1] += 1
            if not stage or measure.measure_id in drafts:
                continue
            revision_key = version.version_id + json.dumps(
                {key: compiled.get(key) for key in rule_keys}, ensure_ascii=False, sort_keys=True,
            )
            draft_id = f"PV_{uuid5(NAMESPACE_URL, revision_key).hex[:16].upper()}"
            if draft_id in existing_version_ids:
                counts["existing_revision"] += 1
                continue
            draft_fields = {
                column.name: getattr(version, column.name) for column in PolicyMeasureVersion.__table__.columns
                if column.name not in {"version_id", "status", "catalog_revision", "created_at"}
            }
            db.add(PolicyMeasureVersion(
                version_id=draft_id, status="DRAFT", catalog_revision=version.catalog_revision + 1,
                **draft_fields,
            ))
            await db.flush()
            compiled["source_ref_ids"] = source_ids
            db.add(PolicyRuleVersion(
                rule_version_id=compiled["rule_version_id"], version_id=draft_id,
                schema_version=compiled["schema_version"], rule_json=compiled,
                status="PENDING_REVIEW",
            ))
            for source, _ in refs:
                db.add(PolicyMeasureSource(
                    version_id=draft_id, document_id=source.document_id,
                    source_ref_id=source.source_ref_id, relation_kind=source.relation_kind,
                ))
            counts["staged"] += 1
            drafts.add(measure.measure_id)
            existing_version_ids.add(draft_id)
        if stage:
            await db.commit()
    return {"counts": dict(counts), "changed_by_category": dict(categories)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", action="store_true", help="Create pending policy versions for individual review.")
    parser.add_argument("--category", help="Preview or stage a single policy category.")
    args = parser.parse_args()
    print(asyncio.run(recompile_all_published_rules(stage=args.stage, category=args.category)))
