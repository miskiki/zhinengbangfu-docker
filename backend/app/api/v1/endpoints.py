import asyncio
import hashlib
import json
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from sqlalchemy import delete, select, func, desc, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.infrastructure.db.session import get_db
from app.infrastructure.db.models import (
    PolicyFile,
    PolicyDocument,
    PolicyMeasure,
    PolicyMeasureVersion,
    PolicySourceRef,
    PolicyMeasureSource,
    PolicyRuleVersion,
    PolicyChunk,
    PolicySearchVector,
    PolicyImportJob,
    Conversation,
    ConversationMessage,
    SessionFamilyState,
    MatchTask,
    ModelProfile,
    OutboxEvent,
)
from app.schemas.dto import (
    BatchRecommendationRequest,
    BatchRecommendationResponse,
    CreateConversationRequest,
    ReviewUpdateRequest,
    SendMessageRequest,
    ModelProfileUpdateRequest,
)
from app.domain.agent.policy_agent import AGENT_IDENTITY, PolicyAdvisorAgent
from app.domain.policy.parser import HeterogeneousPolicyParser
from app.domain.policy.amounts import format_policy_amount
from app.domain.policy.qualification_rules import effective_matching_rule
from app.domain.policy.rule_builder import AutoRuleBuilder
from app.domain.policy.source_quality import priority_policy
from app.domain.policy.validity import policy_reference_date
from app.domain.policy.workbook_export import export_policy_workbook, policy_quality_preview
from app.domain.conversation.extractor import FACT_EXTRACTION_REVISION, HouseholdFactExtractor
from app.domain.conversation.fact_admission import admit_household_facts
from app.domain.conversation.household_validator import (
    RESULT_CODE_INVALID_HOUSEHOLD,
    RESULT_CODE_OK,
    validate_recommendation_input,
)
from app.domain.conversation.context_manager import ContextBudgetManager
from app.domain.matching.recommender_service import (
    apply_llm_fact_enrichment,
    evaluate_family_recommendations,
    run_batch_recommendations,
)
from app.domain.matching.recommendations import explicit_policy_reference
from app.domain.matching.attribution import build_deterministic_attribution, generate_attribution, stream_attribution
from app.domain.matching.regions import DISTRICT_CITY
from app.infrastructure.models.gateway import ModelGateway, embedding_index_key

router = APIRouter(prefix="/api/v1")
logger = logging.getLogger(__name__)
active_match_streams: set[asyncio.Task] = set()

# SSE 内存事件广播队列（按 session_id 隔离）
SSE_QUEUES: dict[str, list[asyncio.Queue]] = {}
POLICY_IMPORT_LOCK = asyncio.Lock()
MODEL_CONFIG_LOCK = asyncio.Lock()
embedding_rebuild_task: asyncio.Task | None = None
embedding_rebuild_status: dict[str, Any] = {"state": "idle", "completed": 0, "total": 0}


def ensure_model_config_available() -> None:
    if embedding_rebuild_status["state"] == "running":
        raise HTTPException(409, "政策向量正在重建，请完成后再修改模型配置。")


def publish_sse(session_id: str, event_name: str, data: dict[str, Any]) -> None:
    queues = SSE_QUEUES.get(session_id, [])
    for q in queues:
        try:
            q.put_nowait({"event": event_name, "data": data})
        except Exception:
            pass


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


async def _ingest_single_file(
    db: AsyncSession,
    *,
    raw_bytes: bytes,
    file_name: str,
    mime_type: str,
    max_rows_limit: int = 10000,
) -> dict[str, Any]:
    started = perf_counter()
    logger.info("import.started bytes=%d row_limit=%d", len(raw_bytes), max_rows_limit)
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()

    # 检查是否已上传过完全相同哈希的文件
    existing_file = (
        await db.execute(select(PolicyFile).where(PolicyFile.sha256 == sha256_hex))
    ).scalar_one_or_none()
    existing_job = None
    previous_count = 0
    if existing_file:
        existing_job = (
            await db.execute(
                select(PolicyImportJob)
                .where(PolicyImportJob.file_id == existing_file.file_id)
                .order_by(desc(PolicyImportJob.created_at))
            )
        ).scalars().first()
        if existing_job:
            previous_count = (existing_job.counts_json or {}).get("extracted_measures", 0)
        if existing_job and (
            max_rows_limit <= previous_count
            or (existing_job.counts_json or {}).get("row_limit") == max_rows_limit
        ):
            logger.info("import.deduplicated file_id=%s measures=%d", existing_file.file_id, previous_count)
            return {
                "job_id": existing_job.job_id,
                "file_id": existing_file.file_id,
                "file_name": existing_file.name,
                "file_size": existing_file.size,
                "step": existing_job.step,
                "state": existing_job.state,
                "counts": existing_job.counts_json,
                "field_mapping_report": existing_job.field_mapping_report,
                "deduplicated": True,
                "created_at": now_iso(),
                "updated_at": now_iso(),
            }

    file_id = existing_file.file_id if existing_file else f"FILE_{uuid.uuid4().hex[:10].upper()}"
    job_id = f"JOB_{uuid.uuid4().hex[:10].upper()}"
    ext = Path(file_name).suffix.lower() or ".xlsx"
    saved_path = Path(existing_file.object_key) if existing_file else (
        settings.STORAGE_ROOT / "originals" / f"{file_id}_{sha256_hex[:12]}{ext}"
    )
    if not saved_path.exists():
        saved_path.write_bytes(raw_bytes)

    # 解析异构文件：识别有效业务字段、排除非业务列、构建自然语言总结与可执行规则DSL
    parsed = await asyncio.to_thread(
        HeterogeneousPolicyParser.parse_file,
        file_path=saved_path,
        file_name=file_name,
        file_id=file_id,
        max_rows_limit=max_rows_limit,
    )
    parsed["counts"]["row_limit"] = max_rows_limit
    parsed["counts"]["auto_activated_rules"] = 0
    parsed["counts"]["pending_review_rules"] = parsed["counts"]["extracted_measures"]
    logger.info("import.parsed file_id=%s rows=%d measures=%d duration_ms=%.0f",
                file_id, parsed["counts"]["total_raw_rows"], parsed["counts"]["extracted_measures"],
                (perf_counter() - started) * 1000)

    pf = PolicyFile(
        file_id=file_id,
        sha256=sha256_hex,
        name=file_name,
        mime=mime_type or "application/octet-stream",
        object_key=str(saved_path),
        size=len(raw_bytes),
        file_role="PRIMARY",
        schema_analysis_json=parsed["field_mapping_report"],
    )
    if not existing_file:
        db.add(pf)
        await db.flush()

    # 获取最新 catalog_revision
    max_rev_res = await db.execute(select(func.max(PolicyMeasureVersion.catalog_revision)))
    next_rev = (max_rev_res.scalar() or 0) + 1

    items = parsed["items"][previous_count:]
    pending = {
        model: [] for model in (
            PolicyDocument, PolicyMeasure, PolicySourceRef, PolicyMeasureVersion,
            PolicyMeasureSource, PolicyRuleVersion, PolicyChunk,
        )
    }

    def stage(record):
        pending[type(record)].append(record)

    for item in items:
        doc_id = f"DOC_{uuid.uuid4().hex[:10].upper()}"
        measure_id = f"M_{uuid.uuid4().hex[:10].upper()}"
        version_id = f"PV_{uuid.uuid4().hex[:10].upper()}"
        chunk_id = f"CHK_{uuid.uuid4().hex[:10].upper()}"

        doc_data = item["document"]
        m_data = item["measure"]
        v_data = item["version"]
        src_data = item["source_ref"]
        rule_data = item["rule"]
        chk_data = item["chunk"]

        stage(
            PolicyDocument(
                document_id=doc_id,
                file_id=file_id,
                title=doc_data["title"][:500],
                doc_no=(doc_data.get("doc_no") or "")[:250] or None,
                issuer=(doc_data.get("issuer") or "")[:250] or None,
                issue_region=(doc_data.get("issue_region") or "")[:120] or None,
                issued_on=str(doc_data.get("issued_on") or "2026")[:60],
                doc_type=ext.lstrip(".").upper(),
                verification="AUTO_EXTRACTED",
            )
        )

        stage(
            PolicyMeasure(
                measure_id=measure_id,
                canonical_name=m_data["canonical_name"][:500],
                category_1=m_data["category_1"][:120],
                category_2=(m_data.get("category_2") or "")[:120] or None,
                category_3=(m_data.get("category_3") or "")[:120] or None,
                measure_kind=m_data["measure_kind"],
                policy_attribute=m_data["policy_attribute"],
            )
        )

        stage(
            PolicyMeasureVersion(
                version_id=version_id,
                measure_id=measure_id,
                applicable_regions=v_data["applicable_regions"],
                region_text=(v_data.get("region_text") or "江西省")[:500],
                year=str(v_data.get("year") or "2026")[:30],
                valid_from=v_data.get("valid_from"),
                valid_to=v_data.get("valid_to"),
                target_groups_text=v_data.get("target_groups_text"),
                conditions_text=v_data.get("conditions_text"),
                content_text=v_data.get("content_text"),
                support_method=v_data.get("support_method"),
                benefit_category=v_data.get("benefit_category"),
                amount_spec=v_data.get("amount_spec"),
                workflow_spec=v_data.get("workflow_spec"),
                dimension_tags=v_data.get("dimension_tags") or {},
                status="PUBLISHED",
                catalog_revision=next_rev,
                keyword_terms=v_data.get("keyword_terms"),
            )
        )

        stage(
            PolicySourceRef(
                source_ref_id=src_data["source_ref_id"],
                file_id=file_id,
                locator_json=src_data["locator_json"],
                natural_summary=src_data["natural_summary"],
                business_fields_json=src_data["business_fields_json"],
                raw_all_fields_json=src_data["raw_all_fields_json"],
                ignored_fields_json=src_data["ignored_fields_json"],
                extraction_method=src_data["extraction_method"],
            )
        )

        stage(
            PolicyMeasureSource(
                version_id=version_id,
                document_id=doc_id,
                source_ref_id=src_data["source_ref_id"],
                relation_kind="PRIMARY_CLAUSE",
            )
        )

        stage(
            PolicyRuleVersion(
                rule_version_id=rule_data["rule_version_id"],
                version_id=version_id,
                rule_json=rule_data,
                schema_version="1.0",
                approved_by=None,
                review_note="导入时自动转换，待人工校核",
                status="PENDING_REVIEW",
            )
        )

        stage(
            PolicyChunk(
                chunk_id=chunk_id,
                version_id=version_id,
                source_ref_id=src_data["source_ref_id"],
                content=chk_data["content"],
                keyword_terms=chk_data["keyword_terms"],
                embedding_profile_version="EMB_V1",
                embedding_json=chk_data["embedding_json"],
            )
        )

    # Flush parent rows first so PostgreSQL can enforce foreign keys during import.
    for records in pending.values():
        for record in records:
            db.add(record)
        await db.flush()

    job = PolicyImportJob(
        job_id=job_id,
        file_id=file_id,
        step="PUBLISHED",
        state="COMPLETED",
        counts_json=parsed["counts"],
        field_mapping_report=parsed["field_mapping_report"],
    )
    db.add(job)
    db.add(
        OutboxEvent(
            event_id=f"EVT_{uuid.uuid4().hex[:10].upper()}",
            event_type="CATALOG_REVISION_PUBLISHED",
            payload={"file_id": file_id, "catalog_revision": next_rev, "count": len(items)},
        )
    )
    await db.commit()
    logger.info("import.completed job_id=%s file_id=%s added=%d total=%d duration_ms=%.0f",
                job_id, file_id, len(items), parsed["counts"]["extracted_measures"],
                (perf_counter() - started) * 1000)

    return {
        "job_id": job_id,
        "file_id": file_id,
        "file_name": file_name,
        "file_size": len(raw_bytes),
        "step": "PUBLISHED",
        "state": "COMPLETED",
        "counts": parsed["counts"],
        "field_mapping_report": parsed["field_mapping_report"],
        "deduplicated": False,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }


@router.post("/policy-files")
async def upload_policy_files(
    files: list[UploadFile] = File(...),
    max_rows_limit: int = Form(10000, ge=1, le=10000),
    db: AsyncSession = Depends(get_db),
):
    results = []
    for f in files:
        raw_bytes = await f.read()
        if not raw_bytes:
            continue
        async with POLICY_IMPORT_LOCK:
            res = await _ingest_single_file(
                db,
                raw_bytes=raw_bytes,
                file_name=f.filename or "未命名政策文件.xlsx",
                mime_type=f.content_type or "application/octet-stream",
                max_rows_limit=max_rows_limit,
            )
        results.append(res)
    return {"jobs": results}


@router.get("/workspace-sample-files")
async def list_workspace_sample_files():
    """
    列出工作区 `政策文件` 目录下的样本文件供用户在导入界面一键选取或核验。
    """
    sample_dir = settings.POLICY_SAMPLE_DIR
    files_info = []
    if sample_dir.exists():
        for p in sorted(sample_dir.iterdir()):
            if p.is_file() and not p.name.startswith("~$"):
                files_info.append(
                    {
                        "name": p.name,
                        "size": p.stat().st_size,
                        "path": str(p),
                    }
                )
    return {"sample_files": files_info}


@router.post("/policy-files/import-workspace-sample")
async def import_workspace_sample_file(
    file_name: str = Form(...),
    max_rows_limit: int = Form(10000, ge=1, le=10000),
    db: AsyncSession = Depends(get_db),
):
    sample_dir = settings.POLICY_SAMPLE_DIR
    target = (sample_dir / Path(file_name).name).resolve()
    if not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail=f"未找到样本政策文件: {file_name}")

    raw_bytes = target.read_bytes()
    async with POLICY_IMPORT_LOCK:
        res = await _ingest_single_file(
            db,
            raw_bytes=raw_bytes,
            file_name=target.name,
            mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            max_rows_limit=max_rows_limit,
        )
    return {"job": res}


@router.post("/policy-measures/{measure_id}/attachment")
async def upload_official_attachment(
    measure_id: str,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
):
    """
    预留的第33列原始公文附件（Word/PDF）关联上传接口。
    """
    raw_bytes = await file.read()
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    att_file_id = f"ATT_{uuid.uuid4().hex[:10].upper()}"
    ext = Path(file.filename or "attachment.pdf").suffix.lower()
    saved_path = settings.STORAGE_ROOT / "attachments" / f"{att_file_id}{ext}"
    saved_path.write_bytes(raw_bytes)

    pf = PolicyFile(
        file_id=att_file_id,
        sha256=sha256_hex,
        name=file.filename or "官方政策原件附件.pdf",
        mime=file.content_type or "application/pdf",
        object_key=str(saved_path),
        size=len(raw_bytes),
        file_role="ATTACHMENT",
    )
    db.add(pf)

    pmv = (
        await db.execute(
            select(PolicyMeasureVersion).where(PolicyMeasureVersion.measure_id == measure_id)
        )
    ).scalars().first()
    if pmv:
        pms = (
            await db.execute(
                select(PolicyMeasureSource).where(PolicyMeasureSource.version_id == pmv.version_id)
            )
        ).scalars().first()
        if pms and pms.document_id:
            doc = (
                await db.execute(
                    select(PolicyDocument).where(PolicyDocument.document_id == pms.document_id)
                )
            ).scalar_one_or_none()
            if doc:
                doc.attachment_file_id = att_file_id

    await db.commit()
    return {
        "attachment_file_id": att_file_id,
        "file_name": pf.name,
        "size": pf.size,
        "message": "原始公文附件已成功关联至该政策措施",
    }


@router.get("/import-jobs")
async def list_import_jobs(db: AsyncSession = Depends(get_db)):
    stmt = (
        select(PolicyImportJob, PolicyFile)
        .join(PolicyFile, PolicyImportJob.file_id == PolicyFile.file_id)
        .order_by(desc(PolicyImportJob.created_at))
    )
    rows = (await db.execute(stmt)).all()
    items = []
    for job, pf in rows:
        items.append(
            {
                "job_id": job.job_id,
                "file_id": pf.file_id,
                "file_name": pf.name,
                "file_size": pf.size,
                "step": job.step,
                "state": job.state,
                "counts": job.counts_json,
                "field_mapping_report": job.field_mapping_report,
                "error_message": job.error_message,
                "created_at": job.created_at.strftime("%Y-%m-%d %H:%M:%S") if job.created_at else "",
            }
        )
    return {"items": items}


@router.get("/policy-measures")
async def list_policy_measures(
    q: str = Query(""),
    category: str = Query(""),
    region: str = Query(""),
    status: str = Query(""),
    page: int = Query(1, ge=1),
    page_size: int = Query(30, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(PolicyMeasureVersion, PolicyMeasure, PolicyRuleVersion)
        .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
        .outerjoin(PolicyRuleVersion, PolicyRuleVersion.version_id == PolicyMeasureVersion.version_id)
    )

    stmt = stmt.where(PolicyMeasureVersion.status != "SUPERSEDED")
    if status.strip() != "PENDING_REVIEW":
        stmt = stmt.where(PolicyMeasureVersion.status != "DRAFT")
    if q.strip():
        kw = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                PolicyMeasure.canonical_name.ilike(kw),
                PolicyMeasureVersion.region_text.ilike(kw),
                PolicyMeasureVersion.content_text.ilike(kw),
                PolicyMeasureVersion.target_groups_text.ilike(kw),
            )
        )
    if category.strip():
        stmt = stmt.where(PolicyMeasure.category_1 == category.strip())
    if region.strip():
        stmt = stmt.where(PolicyMeasureVersion.region_text.ilike(f"%{region.strip()}%"))
    if status.strip() == "PENDING_REVIEW":
        stmt = stmt.where(PolicyRuleVersion.status.in_(("PENDING_REVIEW", "AUTO_ACTIVATED")))
    elif status.strip():
        stmt = stmt.where(PolicyRuleVersion.status == status.strip())

    all_rows = (await db.execute(stmt.order_by(desc(PolicyMeasureVersion.created_at)))).all()
    total = len(all_rows)
    start = (page - 1) * page_size
    page_rows = all_rows[start : start + page_size]

    # 统计指标
    total_measures_count = (await db.execute(select(func.count(PolicyMeasure.measure_id)))).scalar() or 0
    total_files_count = (
        await db.execute(
            select(func.count(PolicyFile.file_id)).where(PolicyFile.file_role == "PRIMARY")
        )
    ).scalar() or 0
    approved_rules_count = (
        await db.execute(
            select(func.count(PolicyRuleVersion.rule_version_id)).where(
                PolicyRuleVersion.status == "APPROVED"
            )
        )
    ).scalar() or 0
    auto_rules_count = (
        await db.execute(
            select(func.count(PolicyRuleVersion.rule_version_id)).where(
                PolicyRuleVersion.status.in_(("PENDING_REVIEW", "AUTO_ACTIVATED"))
            )
        )
    ).scalar() or 0

    # 获取全部可用一级分类与热门地区供筛选器使用
    cats_res = (
        await db.execute(select(PolicyMeasure.category_1).distinct())
    ).scalars().all()

    items = []
    for pmv, pm, prv in page_rows:
        amt_display = (pmv.amount_spec or {}).get("display_text", "按政策规定核定")
        items.append(
            {
                "measure_id": pm.measure_id,
                "version_id": pmv.version_id,
                "canonical_name": pm.canonical_name,
                "category_1": pm.category_1,
                "category_2": pm.category_2,
                "category_3": pm.category_3,
                "policy_attribute": pm.policy_attribute,
                "region_text": pmv.region_text or "江西省",
                "year": pmv.year or "2026",
                "target_groups_text": pmv.target_groups_text or "",
                "conditions_summary": (pmv.conditions_text or pmv.content_text or "")[:95],
                "amount_display": amt_display,
                "status": pmv.status,
                "rule_approval_state": prv.status if prv else "PENDING_REVIEW",
            }
        )

    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "metrics": {
            "total_measures": total_measures_count,
            "total_files": total_files_count,
            "auto_activated_rules": auto_rules_count,
            "human_approved_rules": approved_rules_count,
        },
        "categories": sorted([c for c in cats_res if c]),
        "items": items,
    }


@router.get("/policy-files")
async def list_policy_files(db: AsyncSession = Depends(get_db)):
    files = (
        await db.execute(
            select(PolicyFile)
            .where(PolicyFile.file_role == "PRIMARY")
            .order_by(desc(PolicyFile.uploaded_at))
        )
    ).scalars().all()
    items = []
    for pf in files:
        cnt = (
            await db.execute(
                select(func.count(PolicySourceRef.source_ref_id)).where(
                    PolicySourceRef.file_id == pf.file_id
                )
            )
        ).scalar() or 0
        items.append(
            {
                "file_id": pf.file_id,
                "name": pf.name,
                "mime": pf.mime,
                "size": pf.size,
                "sha256": pf.sha256[:16] + "...",
                "uploaded_at": pf.uploaded_at.strftime("%Y-%m-%d %H:%M:%S") if pf.uploaded_at else "",
                "file_role": pf.file_role,
                "measure_count": cnt,
                "schema_analysis": pf.schema_analysis_json,
            }
        )
    return {"items": items}


@router.delete("/policy-files/{file_id}")
async def delete_policy_file(file_id: str, db: AsyncSession = Depends(get_db)):
    pf = (
        await db.execute(select(PolicyFile).where(PolicyFile.file_id == file_id))
    ).scalar_one_or_none()
    if not pf:
        raise HTTPException(status_code=404, detail="文件不存在")

    # 查找关联的 source_ref -> version -> measure 并清理
    src_refs = (
        await db.execute(select(PolicySourceRef).where(PolicySourceRef.file_id == file_id))
    ).scalars().all()
    src_ids = [s.source_ref_id for s in src_refs]
    if src_ids:
        pms_rows = (
            await db.execute(
                select(PolicyMeasureSource).where(PolicyMeasureSource.source_ref_id.in_(src_ids))
            )
        ).scalars().all()
        ver_ids = [r.version_id for r in pms_rows]
        if ver_ids:
            pmvs = (
                await db.execute(
                    select(PolicyMeasureVersion).where(PolicyMeasureVersion.version_id.in_(ver_ids))
                )
            ).scalars().all()
            m_ids = [v.measure_id for v in pmvs]
            for m_id in m_ids:
                m_obj = (
                    await db.execute(select(PolicyMeasure).where(PolicyMeasure.measure_id == m_id))
                ).scalar_one_or_none()
                if m_obj:
                    await db.delete(m_obj)

    docs = (
        await db.execute(select(PolicyDocument).where(PolicyDocument.file_id == file_id))
    ).scalars().all()
    for d in docs:
        await db.delete(d)

    await db.delete(pf)
    await db.commit()
    return {"ok": True, "deleted_file_id": file_id}


@router.get("/policy-measures/export")
async def download_policy_workbook(db: AsyncSession = Depends(get_db)):
    primary_source = (
        select(func.min(PolicyMeasureSource.id))
        .where(PolicyMeasureSource.version_id == PolicyMeasureVersion.version_id)
        .correlate(PolicyMeasureVersion).scalar_subquery()
    )
    stmt = (
        select(PolicyMeasure, PolicyMeasureVersion, PolicyRuleVersion, PolicySourceRef, PolicyDocument)
        .join(PolicyMeasureVersion, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
        .outerjoin(PolicyRuleVersion, PolicyRuleVersion.version_id == PolicyMeasureVersion.version_id)
        .outerjoin(PolicyMeasureSource, PolicyMeasureSource.id == primary_source)
        .outerjoin(PolicySourceRef, PolicySourceRef.source_ref_id == PolicyMeasureSource.source_ref_id)
        .outerjoin(PolicyDocument, PolicyDocument.document_id == PolicyMeasureSource.document_id)
        .where(PolicyMeasureVersion.status != "SUPERSEDED")
        .order_by(PolicyMeasure.category_1, PolicyMeasureVersion.region_text, PolicyMeasure.canonical_name)
    )
    records = [row for row in (await db.execute(stmt)).all() if priority_policy(row[0].canonical_name, row[0].category_1)]
    today = policy_reference_date()
    content = await asyncio.to_thread(export_policy_workbook, records, today)
    return Response(
        content, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="aid-policy-quality-{today:%Y%m%d}.xlsx"'},
    )


@router.get("/policy-measures/{measure_id}")
async def get_policy_measure_detail(
    measure_id: str,
    match_task_id: Optional[str] = Query(None),
    family_ref_id: Optional[str] = Query(None),
    policy_version_id: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(PolicyMeasureVersion, PolicyMeasure, PolicyRuleVersion)
        .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
        .outerjoin(PolicyRuleVersion, PolicyRuleVersion.version_id == PolicyMeasureVersion.version_id)
        .where(PolicyMeasure.measure_id == measure_id)
    )
    if policy_version_id:
        stmt = stmt.where(PolicyMeasureVersion.version_id == policy_version_id)
    else:
        stmt = stmt.order_by(
            (PolicyMeasureVersion.status == "PUBLISHED").desc(),
            PolicyMeasureVersion.catalog_revision.desc(),
            PolicyMeasureVersion.created_at.desc(),
        )
    row = (await db.execute(stmt)).first()
    if not row:
        raise HTTPException(status_code=404, detail="未找到该政策措施")

    pmv, pm, prv = row

    pms = (
        await db.execute(
            select(PolicyMeasureSource).where(PolicyMeasureSource.version_id == pmv.version_id)
        )
    ).scalars().first()

    src_ref = None
    doc_obj = None
    att_file = None
    if pms:
        src_ref = (
            await db.execute(
                select(PolicySourceRef).where(PolicySourceRef.source_ref_id == pms.source_ref_id)
            )
        ).scalar_one_or_none()
        if pms.document_id:
            doc_obj = (
                await db.execute(
                    select(PolicyDocument).where(PolicyDocument.document_id == pms.document_id)
                )
            ).scalar_one_or_none()
            if doc_obj and doc_obj.attachment_file_id:
                att_file = (
                    await db.execute(
                        select(PolicyFile).where(PolicyFile.file_id == doc_obj.attachment_file_id)
                    )
                ).scalar_one_or_none()

    # 若携带了 match_task_id，提取本次会话的匹配依据
    match_context = None
    if match_task_id:
        mt = (
            await db.execute(select(MatchTask).where(MatchTask.task_id == match_task_id))
        ).scalar_one_or_none()
        if mt and mt.result_json:
            for fg in mt.result_json.get("family_groups", []):
                if family_ref_id and fg.get("family_ref_id") != family_ref_id:
                    continue
                for it in [*fg.get("items", []), *fg.get("policy_leads", [])]:
                    if it.get("measure_id") == measure_id and (
                        not it.get("policy_version_id") or it["policy_version_id"] == pmv.version_id
                    ):
                        match_context = {
                            "family_display_name": fg.get("family_display_name"),
                            "eligibility_status": it.get("eligibility_status"),
                            "eligibility_label": it.get("eligibility_label"),
                            "matched_reasons": it.get("matched_reasons", []),
                            "missing_fields": it.get("missing_fields", []),
                            "rule_version_id": it.get("rule_version_id") or (prv.rule_version_id if prv else ""),
                            "beneficiaries": it.get("beneficiaries", []),
                            "combination_notice": it.get("combination_notice"),
                            "difference_summary": it.get("difference_summary"),
                            "source_documents": it.get("source_documents", []),
                            "regional_versions": [
                                {
                                    "measure_id": rv.get("measure_id"),
                                    "policy_version_id": rv.get("policy_version_id"),
                                    "measure_title": rv.get("measure_title") or pm.canonical_name,
                                    "region_text": rv.get("region_text"),
                                    "policy_attribute": rv.get("policy_attribute"),
                                    "amount_display": rv.get("amount_display"),
                                    "implement_department": rv.get("implement_department"),
                                    "difference_summary": rv.get("difference_summary"),
                                }
                                for rv in (it.get("regional_versions") or [])
                            ],
                        }
                        break

    # 查询同政策名称下的其他地区/层级已发布对照版本（即使未传 match_task_id 也能完整展示地区对照）
    sibling_stmt = (
        select(PolicyMeasureVersion, PolicyMeasure)
        .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
        .where(
            PolicyMeasure.canonical_name == pm.canonical_name,
            PolicyMeasureVersion.version_id != pmv.version_id,
            PolicyMeasureVersion.status == "PUBLISHED",
        )
        .order_by(PolicyMeasureVersion.region_text)
        .limit(10)
    )
    sibling_rows = (await db.execute(sibling_stmt)).all()
    db_regional_versions = []
    seen_sib_keys: set[tuple[str, str]] = set()
    for s_pmv, s_pm in sibling_rows:
        sig = (s_pmv.region_text or "江西省", s_pm.measure_id)
        if sig in seen_sib_keys:
            continue
        seen_sib_keys.add(sig)
        s_amt = format_policy_amount(dict(s_pmv.amount_spec or {})) if s_pmv.amount_spec else "按政策规定核定"
        db_regional_versions.append({
            "measure_id": s_pm.measure_id,
            "policy_version_id": s_pmv.version_id,
            "measure_title": s_pm.canonical_name,
            "region_text": s_pmv.region_text or "江西省",
            "policy_attribute": s_pm.policy_attribute,
            "amount_display": s_amt,
            "implement_department": str((s_pmv.workflow_spec or {}).get("implement_department") or ""),
            "conditions_text": (s_pmv.conditions_text or "")[:120],
        })
    effective_regional_versions = (
        (match_context.get("regional_versions") if match_context and match_context.get("regional_versions") else None)
        or db_regional_versions
    )

    amount_spec = dict(pmv.amount_spec or {})
    if amount_spec:
        amount_spec["display_text"] = format_policy_amount(amount_spec)
    return {
        "measure_id": pm.measure_id,
        "version_id": pmv.version_id,
        "canonical_name": pm.canonical_name,
        "category_1": pm.category_1,
        "category_2": pm.category_2,
        "category_3": pm.category_3,
        "policy_attribute": pm.policy_attribute,
        "region_text": pmv.region_text or "江西省",
        "applicable_regions": pmv.applicable_regions or [],
        "year": pmv.year or "2026",
        "valid_from": pmv.valid_from,
        "valid_to": pmv.valid_to,
        "content_text": pmv.content_text or "",
        "target_groups_text": pmv.target_groups_text or "",
        "conditions_text": pmv.conditions_text or "",
        "support_method": pmv.support_method,
        "benefit_category": pmv.benefit_category,
        "amount_spec": amount_spec,
        "workflow_spec": pmv.workflow_spec or {},
        "dimension_tags": pmv.dimension_tags or {},
        "status": pmv.status,
        "rule_version_id": prv.rule_version_id if prv else None,
        "rule_approval_state": prv.status if prv else "PENDING_REVIEW",
        "rule_json": prv.rule_json if prv else {},
        "policy_quality": policy_quality_preview(pm, pmv, prv),
        "document_info": {
            "document_id": doc_obj.document_id if doc_obj else None,
            "title": doc_obj.title if doc_obj else "原政策文件",
            "doc_no": doc_obj.doc_no if doc_obj else None,
            "issuer": doc_obj.issuer if doc_obj else None,
            "official_attachment": (
                {
                    "file_id": att_file.file_id,
                    "name": att_file.name,
                    "size": att_file.size,
                    "download_url": f"/api/v1/policy-files/{att_file.file_id}/download",
                }
                if att_file
                else None
            ),
        },
        "source_preview": {
            "source_ref_id": src_ref.source_ref_id if src_ref else None,
            "locator": src_ref.locator_json if src_ref else {},
            "natural_summary": src_ref.natural_summary if src_ref else "未找到行级溯源总结",
            "business_fields": src_ref.business_fields_json if src_ref else {},
            "raw_all_fields": src_ref.raw_all_fields_json if src_ref else {},
            "ignored_fields": src_ref.ignored_fields_json if src_ref else [],
            "extraction_method": src_ref.extraction_method if src_ref else "STRUCTURED_EXCEL",
        },
        "match_context": match_context,
        "regional_versions": effective_regional_versions,
    }


@router.get("/policy-files/{file_id}/download")
async def download_policy_file(file_id: str, db: AsyncSession = Depends(get_db)):
    pf = (
        await db.execute(select(PolicyFile).where(PolicyFile.file_id == file_id))
    ).scalar_one_or_none()
    if not pf or not Path(pf.object_key).exists():
        raise HTTPException(status_code=404, detail="原文件不存在")
    return FileResponse(path=pf.object_key, filename=pf.name, media_type=pf.mime)


@router.get("/review-queue")
async def list_review_queue(
    status: str = Query("PENDING_REVIEW"),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    stmt = (
        select(PolicyMeasureVersion, PolicyMeasure, PolicyRuleVersion)
        .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
        .join(PolicyRuleVersion, PolicyRuleVersion.version_id == PolicyMeasureVersion.version_id)
    )
    status_filter = status.strip().upper()
    if status_filter == "APPROVED":
        stmt = stmt.where(PolicyRuleVersion.status == "APPROVED")
    elif status_filter != "ALL":
        stmt = stmt.where(PolicyRuleVersion.status != "APPROVED")

    stmt = stmt.order_by(desc(PolicyMeasureVersion.created_at)).limit(limit)
    rows = (await db.execute(stmt)).all()

    pending_count = (
        await db.execute(
            select(func.count(PolicyRuleVersion.rule_version_id)).where(
                PolicyRuleVersion.status != "APPROVED"
            )
        )
    ).scalar() or 0
    approved_count = (
        await db.execute(
            select(func.count(PolicyRuleVersion.rule_version_id)).where(
                PolicyRuleVersion.status == "APPROVED"
            )
        )
    ).scalar() or 0

    items = []
    for pmv, pm, prv in rows:
        pms = (
            await db.execute(
                select(PolicyMeasureSource).where(PolicyMeasureSource.version_id == pmv.version_id)
            )
        ).scalars().first()
        src_ref = None
        if pms:
            src_ref = (
                await db.execute(
                    select(PolicySourceRef).where(PolicySourceRef.source_ref_id == pms.source_ref_id)
                )
            ).scalar_one_or_none()

        items.append(
            {
                "measure_id": pm.measure_id,
                "version_id": pmv.version_id,
                "rule_version_id": prv.rule_version_id,
                "title": pm.canonical_name,
                "region_text": pmv.region_text or "江西省",
                "category_1": pm.category_1,
                "policy_attribute": pm.policy_attribute,
                "status": prv.status,
                "original_natural_summary": src_ref.natural_summary if src_ref else pmv.content_text,
                "locator": src_ref.locator_json if src_ref else {},
                "conditions_text": pmv.conditions_text or "",
                "amount_display": (pmv.amount_spec or {}).get("display_text", ""),
                "human_readable_rule": (prv.rule_json or {}).get("human_readable_summary", ""),
                "source_issues": policy_quality_preview(pm, pmv, prv)["issues"],
                "rule_json": prv.rule_json or {},
                "review_note": prv.review_note or "",
            }
        )
    return {
        "items": items,
        "counts": {
            "pending": pending_count,
            "approved": approved_count,
            "total": pending_count + approved_count,
        },
    }


@router.post("/review-queue/approve-all")
async def approve_all_review_items(db: AsyncSession = Depends(get_db)):
    rows = (
        await db.execute(
            select(PolicyRuleVersion, PolicyMeasureVersion, PolicyMeasure.canonical_name)
            .join(PolicyMeasureVersion, PolicyMeasureVersion.version_id == PolicyRuleVersion.version_id)
            .join(PolicyMeasure, PolicyMeasure.measure_id == PolicyMeasureVersion.measure_id)
            .where(PolicyRuleVersion.status == "PENDING_REVIEW", PolicyMeasureVersion.status == "PUBLISHED")
        )
    ).all()
    rows = [
        prv for prv, version, title in rows
        if not (prv.rule_json or {}).get("source_review_required")
        and not effective_matching_rule(prv.rule_json or {}, title, version).get("source_blockers")
    ]
    approved_at = datetime.now(timezone.utc)
    for prv in rows:
        rule_obj = dict(prv.rule_json or {})
        rule_obj["approval_state"] = "APPROVED"
        prv.status = "APPROVED"
        prv.approved_by = prv.approved_by or "POLICY_APPROVER"
        prv.approved_at = prv.approved_at or approved_at
        prv.review_note = "一键确认审阅并签发正式规则版本"
        prv.rule_json = rule_obj
    await db.commit()
    logger.info("policy.reviewed_all approved_count=%d", len(rows))
    return {
        "ok": True,
        "approved_count": len(rows),
        "message": (
            f"已签发 {len(rows)} 条可批量校核的政策规则"
            if rows
            else "当前没有可批量签发的规则，待校核版本可逐条查看"
        ),
    }


@router.post("/review-queue/{version_id}")
async def update_review_item(
    version_id: str,
    body: ReviewUpdateRequest,
    db: AsyncSession = Depends(get_db),
):
    pmv = (
        await db.execute(
            select(PolicyMeasureVersion).where(PolicyMeasureVersion.version_id == version_id)
        )
    ).scalar_one_or_none()
    prv = (
        await db.execute(
            select(PolicyRuleVersion).where(PolicyRuleVersion.version_id == version_id)
        )
    ).scalar_one_or_none()
    if not pmv or not prv:
        raise HTTPException(status_code=404, detail="未找到待校核政策版本")
    if prv.rule_version_id != body.rule_version_id:
        raise HTTPException(status_code=409, detail="规则版本已变更，请刷新后再提交")

    changed_conditions = body.conditions_text is not None and body.conditions_text != pmv.conditions_text
    changed_region = body.region_text is not None and body.region_text != pmv.region_text
    if changed_conditions:
        pmv.conditions_text = body.conditions_text
    if changed_region:
        pmv.region_text = body.region_text
        pmv.applicable_regions = [body.region_text] if body.region_text else []
    if body.amount_display is not None:
        amt = dict(pmv.amount_spec or {})
        if body.amount_display != amt.get("display_text"):
            amt["display_text"] = body.amount_display
            amt["reviewed_display_text"] = body.amount_display
        amt["amount_status"] = "VERIFIED"
        pmv.amount_spec = amt

    rule_obj = dict(prv.rule_json or {})
    if changed_conditions or changed_region:
        measure = await db.get(PolicyMeasure, pmv.measure_id)
        issued_in = (await db.execute(
            select(PolicyDocument.issue_region)
            .join(PolicyMeasureSource, PolicyMeasureSource.document_id == PolicyDocument.document_id)
            .where(PolicyMeasureSource.version_id == pmv.version_id)
        )).scalars().first()
        data = AutoRuleBuilder.version_business_data(measure, pmv)
        data["issue_region"] = issued_in
        refs = rule_obj.get("source_ref_ids") or []
        rule_obj = AutoRuleBuilder.build_rule_dsl(business_data=data, source_ref_id=refs[0] if refs else "")
        rule_obj["source_ref_ids"] = refs
    if body.rule_json:
        rule_obj.update(body.rule_json)
    rule_obj["rule_version_id"] = prv.rule_version_id
    prv.schema_version = rule_obj.get("schema_version") or prv.schema_version

    if body.action == "APPROVE_PUBLISH":
        measure = await db.get(PolicyMeasure, pmv.measure_id)
        blockers = effective_matching_rule(rule_obj, measure.canonical_name, pmv).get("source_blockers")
        if blockers:
            raise HTTPException(422, " ".join(blockers))
        if pmv.status in {"DRAFT", "SUPERSEDED"}:
            previous_versions = (await db.execute(
                select(PolicyMeasureVersion).where(
                    PolicyMeasureVersion.measure_id == pmv.measure_id,
                    PolicyMeasureVersion.status == "PUBLISHED",
                )
            )).scalars().all()
            for previous in previous_versions:
                previous.status = "SUPERSEDED"
            pmv.status = "PUBLISHED"
        prv.status = "APPROVED"
        prv.approved_by = "POLICY_APPROVER"
        prv.approved_at = datetime.now(timezone.utc)
        rule_obj["approval_state"] = "APPROVED"
    else:
        prv.status = "PENDING_REVIEW"
        prv.approved_by = None
        prv.approved_at = None
        rule_obj["approval_state"] = "PENDING_REVIEW"

    prv.rule_json = rule_obj
    if body.review_note is not None:
        prv.review_note = body.review_note

    await db.commit()
    from app.domain.matching.retriever import HybridPolicyRetriever
    HybridPolicyRetriever.invalidate_cache()
    logger.info("policy.reviewed version_id=%s status=%s", version_id, prv.status)
    return {
        "ok": True,
        "version_id": version_id,
        "status": prv.status,
        "message": "已确认审阅并签发正式规则版本" if body.action == "APPROVE_PUBLISH" else "规则草案与校核意见已保存",
    }


def _resolve_conv_mode(conv: Conversation) -> str:
    if conv.session_id.startswith("AGT_") or conv.model_profile_version == "AGENT_V1":
        return "agent"
    return "recommend"


@router.get("/conversations")
async def list_conversations(
    q: str = Query(""),
    mode: str = Query(""),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(Conversation).order_by(desc(Conversation.updated_at))
    if q.strip():
        kw = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(Conversation.title.ilike(kw), Conversation.summary_text.ilike(kw))
        )
    convs = (await db.execute(stmt)).scalars().all()
    items = []
    for c in convs:
        conv_mode = _resolve_conv_mode(c)
        if mode and conv_mode != mode:
            continue
        items.append(
            {
                "session_id": c.session_id,
                "mode": conv_mode,
                "title": c.title,
                "summary_text": c.summary_text or "家庭情况识别、政策匹配与条件核验",
                "token_used": c.token_used,
                "compress_count": c.compress_count,
                "updated_at": c.updated_at.strftime("%Y-%m-%d %H:%M") if c.updated_at else "",
            }
        )
    return {"items": items}


@router.post("/conversations")
async def create_conversation(
    body: Optional[CreateConversationRequest] = None,
    db: AsyncSession = Depends(get_db),
):
    mode = body.mode if body else "recommend"
    is_agent = mode == "agent"
    session_id = f"{'AGT' if is_agent else 'SES'}_{uuid.uuid4().hex[:10].upper()}"
    conv = Conversation(
        session_id=session_id,
        title="新建智能政策对话" if is_agent else "新建家庭帮扶政策咨询",
        summary_text=(
            "知策政策顾问智能体 · 支持全库政策检索、多轮追问、办事指南与家庭匹配"
            if is_agent
            else "尚未发送消息 · 临时家庭事实将在对话中自动提取"
        ),
        model_profile_version="AGENT_V1" if is_agent else "RECOMMEND_V1",
        token_used=540,
        compress_count=0,
    )
    db.add(conv)
    await db.commit()
    ctx = await ContextBudgetManager.compute_and_maybe_compress(db, conv, "")
    return {
        "session_id": session_id,
        "mode": mode,
        "title": conv.title,
        "agent_identity": AGENT_IDENTITY if is_agent else None,
        "context_usage": ctx,
        "messages": [],
    }


@router.get("/conversations/{session_id}")
async def get_conversation_detail(
    session_id: str,
    db: AsyncSession = Depends(get_db),
):
    conv = (
        await db.execute(select(Conversation).where(Conversation.session_id == session_id))
    ).scalar_one_or_none()
    if not conv:
        raise HTTPException(status_code=404, detail="会话不存在")

    msgs = (
        await db.execute(
            select(ConversationMessage)
            .where(ConversationMessage.session_id == session_id)
            .order_by(ConversationMessage.created_at.asc())
        )
    ).scalars().all()

    snapshots = (
        await db.execute(
            select(SessionFamilyState)
            .where(
                SessionFamilyState.session_id == session_id,
                SessionFamilyState.is_current == True,  # noqa: E712
            )
        )
    ).scalars().all()

    ctx = await ContextBudgetManager.compute_and_maybe_compress(db, conv, "")
    conv_mode = _resolve_conv_mode(conv)

    return {
        "session_id": conv.session_id,
        "mode": conv_mode,
        "agent_identity": AGENT_IDENTITY if conv_mode == "agent" else None,
        "title": conv.title,
        "summary_text": conv.summary_text,
        "context_usage": ctx,
        "family_snapshots": [
            {
                "snapshot_id": s.snapshot_id,
                "family_ref_id": s.family_ref_id,
                "family_display_name": s.family_display_name,
                "version": s.version,
                "facts": s.facts_json,
            }
            for s in snapshots
        ],
        "messages": [
            {
                "message_id": m.message_id,
                "role": m.role,
                "message_type": m.message_type,
                "text": m.text,
                "structured_payload": m.structured_payload,
                "created_at": m.created_at.strftime("%H:%M:%S") if m.created_at else "",
            }
            for m in msgs
        ],
    }


@router.delete("/conversations/{session_id}")
async def delete_conversation(session_id: str, db: AsyncSession = Depends(get_db)):
    conv = (
        await db.execute(select(Conversation).where(Conversation.session_id == session_id))
    ).scalar_one_or_none()
    if conv:
        await db.delete(conv)
        await db.commit()
    return {"ok": True, "deleted_session_id": session_id}


@router.post("/conversations/{session_id}/compress")
async def manual_compress_conversation(session_id: str, db: AsyncSession = Depends(get_db)):
    conv = (
        await db.execute(select(Conversation).where(Conversation.session_id == session_id))
    ).scalar_one_or_none()
    if not conv:
        raise HTTPException(status_code=404, detail="会话不存在")

    old_tokens = conv.token_used
    ctx = await ContextBudgetManager.compute_and_maybe_compress(db, conv, "", force=True)
    evicted_sessions = await ContextBudgetManager.evict_stale_sessions(db)
    await db.commit()
    return {
        "ok": True,
        "saved_tokens": max(0, old_tokens - conv.token_used),
        "evicted_messages": ctx.get("evicted_messages", 0),
        "evicted_snapshots": ctx.get("evicted_snapshots", 0),
        "evicted_tasks": ctx.get("evicted_tasks", 0),
        "evicted_sessions": evicted_sessions,
        "context_usage": ctx,
    }


@router.post("/conversations/{session_id}/messages")
async def send_conversation_message(
    session_id: str, body: SendMessageRequest, db: AsyncSession = Depends(get_db),
):
    return await match_conversation_message(session_id, body, db)


async def match_conversation_message(
    session_id: str,
    body: SendMessageRequest,
    db: AsyncSession,
    *,
    progress=None,
    group_ready=None,
    emit_text=None,
):
    started = perf_counter()
    conv = (
        await db.execute(select(Conversation).where(Conversation.session_id == session_id))
    ).scalar_one_or_none()
    if not conv:
        raise HTTPException(status_code=404, detail="会话不存在")

    text = body.text.strip()
    if not text and not body.surveys:
        raise HTTPException(status_code=400, detail="消息内容不能为空")
    if progress:
        progress("识别咨询诉求与家庭信息")

    user_msg_id = f"MSG_U_{uuid.uuid4().hex[:10].upper()}"
    db.add(
        ConversationMessage(
            message_id=user_msg_id,
            session_id=session_id,
            role="user",
            message_type="TEXT",
            text=text,
            request_id=body.request_id,
        )
    )
    publish_sse(session_id, "message.accepted", {"message_id": user_msg_id, "session_id": session_id})

    # 更新会话标题（首次提问时自动提取摘要标题）
    if conv.title in ("新建家庭帮扶政策咨询", "默认帮扶咨询会话"):
        conv.title = text[:26] + ("..." if len(text) > 26 else "")

    # 检查政策库是否已有上传的政策措施
    total_measures = (
        await db.execute(select(func.count(PolicyMeasure.measure_id)))
    ).scalar() or 0

    if total_measures == 0:
        assistant_msg_id = f"MSG_A_{uuid.uuid4().hex[:10].upper()}"
        guide_text = (
            "当前政策资料库尚未导入任何政策文件。请先点击左侧导航的「**文件导入**」，"
            "上传您的异构政策文件（如《江西省范围内政策.xlsx》或《市县政策.xlsx》）。\n\n"
            "导入后即可检索相关政策，资格判断将在人工校核并签发规则后启用。"
        )
        db.add(
            ConversationMessage(
                message_id=assistant_msg_id,
                session_id=session_id,
                role="assistant",
                message_type="TEXT",
                text=guide_text,
                structured_payload={"result_code": 4003, "error_code": "POLICY_CATALOG_EMPTY", "family_groups": []},
            )
        )
        conv.token_used += ContextBudgetManager.estimate_tokens(text + guide_text)
        conv.updated_at = datetime.now(timezone.utc)
        ctx = await ContextBudgetManager.compute_and_maybe_compress(db, conv, "")
        await db.commit()
        return {
            "message_id": assistant_msg_id,
            "session_id": session_id,
            "role": "assistant",
            "message_type": "TEXT",
            "result_code": 4003,
            "error_code": "POLICY_CATALOG_EMPTY",
            "text": guide_text,
            "family_groups": [],
            "context_usage": ctx,
            "created_at": now_iso(),
        }

    # 读取当前会话已有的临时家庭快照
    existing_snapshots_res = await db.execute(
        select(SessionFamilyState).where(
            SessionFamilyState.session_id == session_id,
            SessionFamilyState.is_current == True,  # noqa: E712
        )
    )
    existing_snapshots = {
        s.family_ref_id: s for s in existing_snapshots_res.scalars().all()
    }

    # 意图识别与多户边界切分
    routing = HouseholdFactExtractor.classify_intent_and_split(
        text, has_existing_families=bool(existing_snapshots)
    )
    intent = routing["intent"]
    logger.info("matching.started intent=%s groups=%d", intent, len(routing["segments"]))

    # 若是询问具体某项政策的申请流程/材料
    if intent == "POLICY_DETAIL":
        stmt = select(PolicyMeasureVersion, PolicyMeasure).join(
            PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id
        )
        all_m = (await db.execute(stmt)).all()
        matched_m = None
        for pmv, pm in all_m:
            if body.focus_measure_id and pm.measure_id == body.focus_measure_id:
                matched_m = (pmv, pm)
                break
            if not body.focus_measure_id and explicit_policy_reference(pm.canonical_name, text):
                matched_m = (pmv, pm)
                break

        if matched_m:
            pmv, pm = matched_m
            wf = pmv.workflow_spec or {}
            amt = (pmv.amount_spec or {}).get("standard_value") or "请查阅政策原文"
            reply_txt = (
                f"关于「**{pm.canonical_name}**」（适用区域：{pmv.region_text}｜属性：{pm.policy_attribute}）：\n"
                f"1. **适用对象与条件**：{pmv.target_groups_text or '资料未列明'}；{pmv.conditions_text or '请核对原文'}。\n"
                f"2. **原表标准**：{amt}。\n"
                f"3. **申领流程与经办部门**：{wf.get('application_workflow') or '资料未列明'}（实施部门：{wf.get('implement_department') or '资料未列明'}）。"
            )
            assistant_msg_id = f"MSG_A_{uuid.uuid4().hex[:10].upper()}"
            payload = {"focus_measure_id": pm.measure_id, "measure_title": pm.canonical_name}
            db.add(
                ConversationMessage(
                    message_id=assistant_msg_id,
                    session_id=session_id,
                    role="assistant",
                    message_type="TEXT",
                    text=reply_txt,
                    structured_payload=payload,
                )
            )
            conv.token_used += ContextBudgetManager.estimate_tokens(text + reply_txt)
            conv.updated_at = datetime.now(timezone.utc)
            ctx = await ContextBudgetManager.compute_and_maybe_compress(db, conv, "")
            await db.commit()
            return {
                "message_id": assistant_msg_id,
                "session_id": session_id,
                "role": "assistant",
                "message_type": "TEXT",
                "result_code": RESULT_CODE_OK,
                "error_code": "OK",
                "text": reply_txt,
                "structured_payload": payload,
                "family_groups": [],
                "context_usage": ctx,
                "created_at": now_iso(),
            }

    # 执行单户或多户临时事实更新 + 校验输入合法性
    segments = routing["segments"]
    if not segments:
        segments = [{"family_ref_id": "F01", "family_display_name": "当前咨询家庭", "raw_segment": text}]
        intent = "UPDATE_FACTS" if "F01" in existing_snapshots else "NEW_SINGLE_FAMILY"

    first_ref = segments[0]["family_ref_id"]
    first_prev = existing_snapshots.get(first_ref) if intent in ("UPDATE_FACTS", "HYPOTHETICAL") else None
    preview_facts = HouseholdFactExtractor.extract_facts_from_segment(
        segments[0]["raw_segment"],
        base_facts=first_prev.facts_json if first_prev else None,
        structured_surveys=body.surveys,
        structured_resources=body.family_resources,
    )
    preview_elig, _, _ = admit_household_facts(preview_facts["raw_history"])
    validation = validate_recommendation_input(
        raw_text=text,
        extracted_facts=preview_facts,
        eligibility_facts=preview_elig,
        intent=intent,
        has_existing_families=bool(existing_snapshots),
        has_explicit_policy=False,
        focus_measure_id=body.focus_measure_id,
    )
    if not validation["valid"]:
        all_names = (await db.execute(select(PolicyMeasure.canonical_name))).scalars().all()
        if any(explicit_policy_reference(name, text) for name in all_names):
            validation = {"valid": True, "code": RESULT_CODE_OK, "error_code": "OK", "message": ""}

    if (
        len(existing_snapshots) > 1 and intent in ("UPDATE_FACTS", "HYPOTHETICAL")
        and not routing.get("target_family_ref_id")
    ):
        validation = {
            "valid": False,
            "error_code": "HOUSEHOLD_REFERENCE_REQUIRED",
            "message": "当前会话有多户家庭，请在补充信息时指明户别。",
            "guidance": "例如：补充第2户，儿子已在省外务工3个月。",
        }

    if not validation["valid"]:
        assistant_msg_id = f"MSG_A_{uuid.uuid4().hex[:10].upper()}"
        reject_text = f"{validation['message']}\n\n{validation['guidance']}"
        reject_payload = {
            "result_code": RESULT_CODE_INVALID_HOUSEHOLD,
            "error_code": validation["error_code"],
            "guidance": validation["guidance"],
            "family_groups": [],
        }
        db.add(
            ConversationMessage(
                message_id=assistant_msg_id,
                session_id=session_id,
                role="assistant",
                message_type="REQUEST_MISSING_FACTS",
                text=reject_text,
                structured_payload=reject_payload,
                request_id=body.request_id,
            )
        )
        conv.token_used += ContextBudgetManager.estimate_tokens(text + reject_text)
        conv.updated_at = datetime.now(timezone.utc)
        ctx = await ContextBudgetManager.compute_and_maybe_compress(db, conv, "")
        await db.commit()
        publish_sse(session_id, "context.usage", ctx)
        return {
            "message_id": assistant_msg_id,
            "session_id": session_id,
            "role": "assistant",
            "message_type": "REQUEST_MISSING_FACTS",
            "result_code": RESULT_CODE_INVALID_HOUSEHOLD,
            "error_code": validation["error_code"],
            "text": reject_text,
            "structured_payload": reject_payload,
            "family_groups": [],
            "completeness": "INVALID_INPUT",
            "catalog_revision": 1,
            "family_snapshot_ids": [],
            "context_usage": ctx,
            "created_at": now_iso(),
        }

    family_groups = []
    snapshot_ids = []
    reranker_mode_used = "HYBRID_RRF_FALLBACK"

    for seg in segments:
        if progress:
            progress(f"正在识别第 {len(family_groups) + 1} 户的咨询主题")
        f_ref = seg["family_ref_id"]
        f_name = seg["family_display_name"]
        prev_snap = existing_snapshots.get(f_ref)

        # 如果是新输入的多户，或者新单户且不是增量补充，则不混用上一轮其他家庭状态
        base_facts = None
        if intent in ("UPDATE_FACTS", "HYPOTHETICAL") and prev_snap:
            base_facts = prev_snap.facts_json
            f_name = prev_snap.family_display_name
            if base_facts.get("extraction_revision") != FACT_EXTRACTION_REVISION and base_facts.get("raw_history"):
                history = base_facts["raw_history"]
                base_facts = None
                for previous_text in history:
                    base_facts = HouseholdFactExtractor.extract_facts_from_segment(previous_text, base_facts)

        updated_facts = HouseholdFactExtractor.extract_facts_from_segment(
            seg["raw_segment"],
            base_facts=base_facts,
            structured_surveys=body.surveys if len(segments) == 1 else None,
            structured_resources=body.family_resources if len(segments) == 1 else None,
        )
        eligibility_facts, fact_evidence, fact_questions = admit_household_facts(
            updated_facts["raw_history"]
        )
        if updated_facts.get("survey_profile"):
            eligibility_facts["survey_profile"] = updated_facts["survey_profile"]
        if updated_facts.get("labor_capacity") and not eligibility_facts.get("labor_capacity"):
            eligibility_facts["labor_capacity"] = updated_facts["labor_capacity"]
        if updated_facts.get("pension_insurance_enrolled") is not None and eligibility_facts.get("pension_insurance_enrolled") is None:
            eligibility_facts["pension_insurance_enrolled"] = updated_facts["pension_insurance_enrolled"]
        if updated_facts.get("confirmed_out_of_province_work") is not None and eligibility_facts.get("confirmed_out_of_province_work") is None:
            eligibility_facts["confirmed_out_of_province_work"] = updated_facts["confirmed_out_of_province_work"]
        derived_needs = list(dict.fromkeys([
            *updated_facts["need_categories"],
            *(["健康帮扶"] if eligibility_facts.get("has_medical_need") or "因病" in (eligibility_facts.get("poverty_causes") or []) else []),
            *(["住房安全保障"] if eligibility_facts.get("has_housing_need") else []),
            *(["产业帮扶"] if eligibility_facts.get("has_industry_need") else []),
            *(["义务教育保障", "其他教育帮扶"] if eligibility_facts.get("has_student") or "因学" in (eligibility_facts.get("poverty_causes") or []) else []),
            *(["就业帮扶"] if eligibility_facts.get("confirmed_out_of_province_work") is True else []),
            *(["综合保障"] if eligibility_facts.get("identities") or "因残" in (eligibility_facts.get("poverty_causes") or []) else []),
        ]))
        updated_facts["need_categories"] = derived_needs
        updated_facts["qualification_facts"] = eligibility_facts
        updated_facts["qualification_evidence"] = fact_evidence
        updated_facts["summary_text"] = HouseholdFactExtractor.format_facts_summary({
            **eligibility_facts,
            "need_categories": updated_facts["need_categories"],
            "survey_profile": updated_facts.get("survey_profile"),
        })
        updated_facts, eligibility_facts, fact_questions, search_text, extract_trace = await apply_llm_fact_enrichment(
            db,
            fam=None,
            raw_text=seg["raw_segment"],
            extracted_facts=updated_facts,
            eligibility_facts=eligibility_facts,
            fact_questions=fact_questions,
        )
        logger.info("matching.facts_extracted revision=%d members=%d identities=%d needs=%d chat_extract=%s",
                    FACT_EXTRACTION_REVISION, len(eligibility_facts.get("members") or updated_facts["members"]),
                    len(eligibility_facts.get("identities") or updated_facts["identities"]), len(updated_facts["need_categories"]),
                    extract_trace.get("chat_extract_status"))
        search_facts = {
            **updated_facts,
            **eligibility_facts,
            "need_categories": updated_facts["need_categories"],
            "summary_text": updated_facts["summary_text"],
        }
        if eligibility_facts.get("region"):
            search_facts["region"] = eligibility_facts["region"]
        elif any("属地" in question for question in fact_questions):
            search_facts["region"] = None

        # 假设情景（HYPOTHETICAL）不覆盖正式会话快照
        new_snap_id = f"FS_{uuid.uuid4().hex[:10].upper()}"
        snapshot_ids.append(new_snap_id)
        if intent != "HYPOTHETICAL" and prev_snap:
            prev_snap.is_current = False

        db.add(
            SessionFamilyState(
                snapshot_id=new_snap_id,
                session_id=session_id,
                family_ref_id=f_ref,
                family_display_name=f_name,
                scenario_id=f"SCEN_{uuid.uuid4().hex[:6].upper()}" if intent == "HYPOTHETICAL" else None,
                facts_json=updated_facts,
                version=(prev_snap.version + 1) if prev_snap else 1,
                is_current=(intent != "HYPOTHETICAL"),
            )
        )

        eval_out = await evaluate_family_recommendations(
            db,
            search_facts=search_facts,
            eligibility_facts=eligibility_facts,
            raw_query_text=search_text,
            raw_segment=seg["raw_segment"],
            fact_questions=fact_questions,
            focus_measure_id=body.focus_measure_id,
            progress=progress,
            explicit_matcher=explicit_policy_reference,
        )
        reranker_mode_used = eval_out["reranker_mode"]
        eval_trace = eval_out.get("pipeline_trace") or {}
        eval_trace["chat_extract_status"] = extract_trace.get("chat_extract_status")

        family_groups.append(
            {
                "family_ref_id": f_ref,
                "family_display_name": f_name,
                "extracted_facts_summary": updated_facts.get("summary_text", ""),
                "household_facts": search_facts if intent != "HYPOTHETICAL" else updated_facts,
                "policy_count": len(eval_out["items"]),
                "items": eval_out["items"],
                "policy_leads": eval_out["policy_leads"],
                "pending_questions": eval_out["pending_questions"],
                "pipeline_trace": eval_trace,
            }
        )
        if group_ready:
            group_ready(family_groups[-1])

    match_task_id = f"MATCH_{uuid.uuid4().hex[:10].upper()}"
    msg_type = (
        "MULTI_FAMILY_RECOMMENDATIONS"
        if len(family_groups) > 1
        else "POLICY_RECOMMENDATIONS"
    )

    def _record_attr_trace(group: dict[str, Any], status: str, latency_ms: float) -> None:
        trace = group.setdefault("pipeline_trace", {})
        trace["chat_attribution_status"] = status
        models_used = trace.setdefault("models_used", {})
        models_used["chat_attribution"] = status
        stage_timings = trace.setdefault("stage_timings_ms", {})
        stage_timings["attribution"] = round(float(latency_ms), 1)

    if emit_text:
        # 每户的建议经过文案校验后再推送到推荐表前。
        attribution_parts: list[str] = []
        for g_idx, group in enumerate(family_groups):
            if g_idx > 0:
                sep = "\n\n"
                attribution_parts.append(sep)
                emit_text(sep)
            attr_trace: dict[str, Any] = {}
            attr_started = perf_counter()
            async for part in stream_attribution(db, group, trace_out=attr_trace):
                if not part:
                    continue
                attribution_parts.append(part)
                emit_text(part)
            attr_elapsed = (perf_counter() - attr_started) * 1000
            _record_attr_trace(
                group,
                str(attr_trace.get("status") or "CALLED"),
                float(attr_trace.get("latency_ms") if attr_trace.get("latency_ms") is not None else attr_elapsed),
            )
        if attribution_parts:
            lead_text = "".join(attribution_parts)
        else:
            lead_text = "建议结合各户实际情况和政策适用条件，核实下表所列帮扶措施。"
    else:
        if len(family_groups) > 1:
            from app.domain.matching.attribution import generate_attributions_batch

            batch_pairs = await generate_attributions_batch(db, family_groups)
            attr_parts = []
            for group, (attr_text, attr_res) in zip(family_groups, batch_pairs):
                attr_parts.append(attr_text)
                _record_attr_trace(
                    group,
                    str(getattr(attr_res, "status", None) or "CALLED"),
                    float(getattr(attr_res, "latency_ms", 0.0) or 0.0),
                )
        else:
            attr_parts = []
            for group in family_groups:
                attr_text, attr_res = await generate_attribution(db, group)
                attr_parts.append(attr_text)
                _record_attr_trace(
                    group,
                    str(getattr(attr_res, "status", None) or "CALLED"),
                    float(getattr(attr_res, "latency_ms", 0.0) or 0.0),
                )
        lead_text = "\n\n".join(attr_parts)
        if len(family_groups) == 1 and intent == "HYPOTHETICAL":
            lead_text = "以下建议基于假设情景，原家庭情况记录继续保留。" + lead_text
        elif len(family_groups) == 1 and intent == "UPDATE_FACTS":
            lead_text = "结合补充的家庭情况，更新帮扶建议如下。" + lead_text

    result_payload = {
        "result_code": RESULT_CODE_OK,
        "error_code": "OK",
        "match_task_id": match_task_id,
        "reranker_mode": reranker_mode_used,
        "family_groups": family_groups,
        "family_snapshot_ids": snapshot_ids,
    }

    db.add(
        MatchTask(
            task_id=match_task_id,
            session_id=session_id,
            request_id=body.request_id,
            assessment_date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            catalog_revision=1,
            reranker_mode=reranker_mode_used,
            state="COMPLETED",
            result_json=result_payload,
        )
    )

    assistant_msg_id = f"MSG_A_{uuid.uuid4().hex[:10].upper()}"
    db.add(
        ConversationMessage(
            message_id=assistant_msg_id,
            session_id=session_id,
            role="assistant",
            message_type=msg_type,
            text=lead_text,
            structured_payload=result_payload,
            request_id=body.request_id,
        )
    )

    conv.summary_text = family_groups[0]["extracted_facts_summary"][:120]
    conv.token_used += ContextBudgetManager.estimate_tokens(text + lead_text) + 180
    conv.updated_at = datetime.now(timezone.utc)
    ctx = await ContextBudgetManager.compute_and_maybe_compress(db, conv, "")
    await ContextBudgetManager.evict_stale_sessions(db)
    await db.commit()

    publish_sse(
        session_id,
        "recommendations.ready",
        {"task_id": match_task_id, "message_id": assistant_msg_id},
    )
    publish_sse(session_id, "context.usage", ctx)
    logger.info("matching.completed task_id=%s groups=%d recommendations=%d duration_ms=%.0f",
                match_task_id, len(family_groups), sum(group["policy_count"] for group in family_groups),
                (perf_counter() - started) * 1000)
    logger.info("matching.result_counts task_id=%s verified=%d leads=%d", match_task_id,
                sum(len(group["items"]) for group in family_groups),
                sum(len(group["policy_leads"]) for group in family_groups))

    return {
        "message_id": assistant_msg_id,
        "session_id": session_id,
        "role": "assistant",
        "message_type": msg_type,
        "result_code": RESULT_CODE_OK,
        "error_code": "OK",
        "text": lead_text,
        "match_task_id": match_task_id,
        "reranker_mode": reranker_mode_used,
        "family_groups": family_groups,
        "completeness": "COMPLETE_WITH_PENDING_FACTS",
        "catalog_revision": 1,
        "family_snapshot_ids": snapshot_ids,
        "context_usage": ctx,
        "created_at": now_iso(),
    }


def _stream_ndjson(handler):
    from app.infrastructure.db.session import AsyncSessionLocal

    async def events():
        queue = asyncio.Queue()
        connected = True

        def emit(kind, data):
            if connected:
                queue.put_nowait({"type": kind, "data": data})

        emitted_text = False

        def emit_text(chunk):
            nonlocal emitted_text
            if chunk:
                emitted_text = True
                emit("text", chunk)

        async def run():
            try:
                async with AsyncSessionLocal() as db:
                    result = await handler(
                        db,
                        lambda stage: emit("progress", stage),
                        lambda group: emit("group", group),
                        emit_text,
                    )
                # 兜底：handler 未发出任何流式文本时，才按句切分整段文本。
                if not emitted_text:
                    for part in re.split(r"(?<=[。！？\n])", result["text"]):
                        if part:
                            emit("text", part)
                emit("done", result)
            except HTTPException as exc:
                emit("error", exc.detail)
            except Exception as exc:
                logger.error("matching.stream_failed error_type=%s", type(exc).__name__)
                emit("error", "本次请求处理失败，请查看后端日志。")
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(run())
        active_match_streams.add(task)
        task.add_done_callback(active_match_streams.discard)
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), 10)
                except asyncio.TimeoutError:
                    yield "\n"
                    continue
                if event is None:
                    break
                yield json.dumps(event, ensure_ascii=False) + "\n"
        finally:
            connected = False

    return StreamingResponse(
        events(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/conversations/{session_id}/messages/stream")
async def stream_conversation_message(session_id: str, body: SendMessageRequest):
    return _stream_ndjson(
        lambda db, progress, group_ready, emit_text: match_conversation_message(
            session_id, body, db, progress=progress, group_ready=group_ready,
            emit_text=emit_text,
        )
    )


@router.post("/recommendations/batch", response_model=BatchRecommendationResponse)
async def batch_recommendations_endpoint(
    body: BatchRecommendationRequest,
    db: AsyncSession = Depends(get_db),
):
    return await run_batch_recommendations(
        db,
        body,
        use_online_rerank=body.use_online_rerank,
        use_chat_extract=body.use_chat_extract,
        use_clause_verify=body.use_clause_verify,
        use_chat_attribution=body.use_chat_attribution,
    )


@router.post("/recommendations/batch/stream")
async def batch_recommendations_stream_endpoint(body: BatchRecommendationRequest):
    """按户实时流式推送批量匹配结果与进度（NDJSON），每完成一户即推送 `family` 事件。"""
    from app.infrastructure.db.session import AsyncSessionLocal

    async def events():
        queue: asyncio.Queue = asyncio.Queue()
        connected = True

        def emit(kind: str, data: Any) -> None:
            if connected:
                queue.put_nowait({"type": kind, "data": data})

        async def run() -> None:
            try:
                async with AsyncSessionLocal() as db:
                    async def _on_family(res_obj, done: int, total: int) -> None:
                        emit("family", {
                            "done": done,
                            "total": total,
                            "family_id": res_obj.family_id,
                            "family_display_name": res_obj.family_display_name,
                            "result": res_obj.model_dump(),
                        })

                    final_res = await run_batch_recommendations(
                        db,
                        body,
                        use_online_rerank=body.use_online_rerank,
                        use_chat_extract=body.use_chat_extract,
                        use_clause_verify=body.use_clause_verify,
                        use_chat_attribution=body.use_chat_attribution,
                        on_family_done=_on_family,
                    )
                emit("done", final_res.model_dump())
            except HTTPException as exc:
                emit("error", exc.detail)
            except Exception as exc:
                logger.error("batch.stream_failed error_type=%s", type(exc).__name__)
                emit("error", "批量匹配流式处理失败，请查看后端日志。")
            finally:
                queue.put_nowait(None)

        task = asyncio.create_task(run())
        active_match_streams.add(task)
        task.add_done_callback(active_match_streams.discard)
        try:
            emit("started", {"total": len(body.families or [])})
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), 10)
                except asyncio.TimeoutError:
                    yield "\n"
                    continue
                if event is None:
                    break
                yield json.dumps(event, ensure_ascii=False) + "\n"
        finally:
            connected = False

    return StreamingResponse(
        events(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _run_agent_turn(
    session_id: str,
    body: SendMessageRequest,
    db: AsyncSession,
    *,
    progress=None,
    group_ready=None,
    emit_text=None,
):
    conv = (
        await db.execute(select(Conversation).where(Conversation.session_id == session_id))
    ).scalar_one_or_none()
    if not conv:
        raise HTTPException(status_code=404, detail="会话不存在")
    res = await PolicyAdvisorAgent.respond(
        db,
        conv=conv,
        user_text=body.text,
        request_id=body.request_id,
        focus_measure_id=body.focus_measure_id,
        progress=progress,
        emit_text=emit_text,
    )
    if group_ready:
        for fg in res.get("family_groups") or []:
            group_ready(fg)
    publish_sse(session_id, "context.usage", res["context_usage"])
    return res


@router.post("/agent/conversations/{session_id}/messages")
async def send_agent_message(
    session_id: str,
    body: SendMessageRequest,
    db: AsyncSession = Depends(get_db),
):
    return await _run_agent_turn(session_id, body, db)


@router.post("/agent/conversations/{session_id}/messages/stream")
async def stream_agent_message(session_id: str, body: SendMessageRequest):
    return _stream_ndjson(
        lambda db, progress, group_ready, emit_text: _run_agent_turn(
            session_id, body, db, progress=progress, group_ready=group_ready,
            emit_text=emit_text,
        )
    )


@router.get("/conversations/{session_id}/events")
async def stream_conversation_events(session_id: str):
    q: asyncio.Queue = asyncio.Queue()
    SSE_QUEUES.setdefault(session_id, []).append(q)

    async def event_generator():
        try:
            yield f"event: connected\ndata: {json.dumps({'session_id': session_id})}\n\n"
            while True:
                try:
                    item = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield f"event: {item['event']}\ndata: {json.dumps(item['data'], ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            if session_id in SSE_QUEUES and q in SSE_QUEUES[session_id]:
                SSE_QUEUES[session_id].remove(q)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.get("/models")
async def list_model_profiles(db: AsyncSession = Depends(get_db)):
    profiles = await ModelGateway.get_profiles(db)
    rows = (await db.execute(select(ModelProfile).order_by(ModelProfile.profile_id))).scalars().all()
    def public(p):
        capabilities = {k: v for k, v in (p.capability_json or {}).items() if not k.startswith("_")}
        return {
            "profile_id": p.profile_id,
            "role": p.role,
            "model_name": p.model_name,
            "endpoint_url": p.endpoint_url,
            "api_key_masked": p.api_key_masked,
            "capability_json": capabilities,
            "nickname": capabilities.get("nickname") or p.model_name,
            "active": capabilities.get("active", True),
            "config_version": p.config_version,
            "status": p.status,
        }
    total_chunks = (await db.execute(select(func.count()).select_from(PolicyChunk))).scalar_one()
    embedding = profiles.get("embedding")
    index_key = embedding_index_key(embedding) if embedding else ""
    indexed = (await db.execute(select(func.count()).select_from(PolicySearchVector).where(
        PolicySearchVector.index_key == index_key
    ))).scalar_one()
    return {"profiles": {role: public(p) for role, p in profiles.items()},
            "models": [public(p) for p in rows if p.role != "memory"],
            "embedding_index": {"total": total_chunks, "indexed": indexed}}


@router.post("/models/profiles")
async def save_model_option(body: ModelProfileUpdateRequest, db: AsyncSession = Depends(get_db)):
    from urllib.parse import urlsplit

    if body.role not in ("chat", "embedding", "reranker"):
        raise HTTPException(422, "模型类型无效")
    endpoint = (body.endpoint_url or "").strip()
    if endpoint and "://" not in endpoint:
        endpoint = f"http://{endpoint}"
    parts = urlsplit(endpoint)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise HTTPException(422, "请填写有效的 HTTP 或 HTTPS 服务地址")
    ensure_model_config_available()
    async with MODEL_CONFIG_LOCK:
        ensure_model_config_available()
        p = await db.get(ModelProfile, body.profile_id) if body.profile_id else None
        if body.profile_id and (not p or p.role != body.role):
            raise HTTPException(404, "模型配置不存在")
        if p is None:
            p = ModelProfile(profile_id=f"MP_{uuid.uuid4().hex}", role=body.role,
                             capability_json={"active": False}, config_version=0)
            db.add(p)
        cap = dict(p.capability_json or {})
        incoming = body.capability_json or {}
        if body.role == "chat":
            protocol = incoming.get("protocol", cap.get("protocol", "auto"))
            timeout = incoming.get("timeout_sec", cap.get("timeout_sec", 60))
            if protocol not in ("auto", "openai", "anthropic"):
                raise HTTPException(422, "对话协议须为自动识别、OpenAI 或 Anthropic")
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 180:
                raise HTTPException(422, "对话响应超时须为 1 至 180 秒")
            cap.update(protocol=protocol, timeout_sec=timeout)
            if "disable_thinking" in incoming:
                if not isinstance(incoming["disable_thinking"], bool):
                    raise HTTPException(422, "关闭深度思考须为布尔值")
                cap["disable_thinking"] = incoming["disable_thinking"]
        if body.role == "embedding":
            dimensions = incoming.get("dimensions")
            if not isinstance(dimensions, int) or isinstance(dimensions, bool) or not 1 <= dimensions <= 8192:
                raise HTTPException(422, "嵌入维数须为 1 至 8192")
            if cap.get("active", True) and cap.get("dimensions") != dimensions:
                raise HTTPException(409, "请保存为另一条模型配置，再切换到新的向量维度。")
            if (p.model_name, p.endpoint_url, cap.get("dimensions")) != (body.model_name.strip() or "auto", endpoint, dimensions):
                cap["index_revision"] = cap.get("index_revision", 0) + 1
            cap["dimensions"] = dimensions
        if body.role == "reranker":
            batch = incoming.get("max_batch", cap.get("max_batch", 32))
            timeout = incoming.get("timeout_sec", cap.get("timeout_sec", 8))
            if isinstance(batch, bool) or not isinstance(batch, int) or not 1 <= batch <= 32 or isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 60:
                raise HTTPException(422, "重排批量须为 1 至 32，超时须为 1 至 60 秒")
            cap.update(max_batch=batch, timeout_sec=timeout)
            if "active" in incoming and isinstance(incoming["active"], bool):
                cap["active"] = incoming["active"]
        cap.pop("last_error", None)
        cap["nickname"] = (body.nickname or body.model_name).strip()[:100]
        if body.api_key:
            cap["_api_key"] = body.api_key.strip()
            p.api_key_masked = "****"
        p.capability_json = cap
        p.endpoint_url = endpoint
        p.model_name = body.model_name.strip() or "auto"
        p.config_version += 1
        p.status = "STANDBY_FALLBACK"
        await db.commit()
        return {"profile_id": p.profile_id}


@router.put("/models/profiles/{profile_id}/active")
async def activate_model_option(profile_id: str, db: AsyncSession = Depends(get_db)):
    ensure_model_config_available()
    async with MODEL_CONFIG_LOCK:
        ensure_model_config_available()
        p = await db.get(ModelProfile, profile_id)
        if not p or p.role == "memory":
            raise HTTPException(404, "模型配置不存在")
        if p.role == "embedding":
            current = (await ModelGateway.get_profiles(db)).get("embedding")
            current_dimension = (current.capability_json or {}).get("dimensions") if current else None
            target_dimension = (p.capability_json or {}).get("dimensions")
            total_chunks = (await db.execute(select(func.count()).select_from(PolicyChunk))).scalar_one()
            target_key = embedding_index_key(p)
            target_indexed = (
                await db.execute(
                    select(func.count()).select_from(PolicySearchVector).where(
                        PolicySearchVector.index_key == target_key
                    )
                )
            ).scalar_one()
            if (
                total_chunks > 0
                and target_indexed < total_chunks
                and (not current or current.profile_id != profile_id)
            ) or (current and current.profile_id != profile_id and current_dimension != target_dimension):
                return {
                    "ok": False, "requires_rebuild": True,
                    "current_dimension": current_dimension, "target_dimension": target_dimension,
                    "indexed": target_indexed, "total_chunks": total_chunks,
                    "nickname": (p.capability_json or {}).get("nickname") or p.model_name,
                }
        await select_active_model(db, p)
        await db.commit()
    return {"ok": True}


async def select_active_model(db: AsyncSession, profile: ModelProfile) -> None:
    rows = (await db.execute(select(ModelProfile).where(ModelProfile.role == profile.role))).scalars()
    for row in rows:
        row.capability_json = {**(row.capability_json or {}), "active": row.profile_id == profile.profile_id}


@router.delete("/models/profiles/{profile_id}")
async def delete_model_option(profile_id: str, db: AsyncSession = Depends(get_db)):
    ensure_model_config_available()
    async with MODEL_CONFIG_LOCK:
        ensure_model_config_available()
        p = await db.get(ModelProfile, profile_id)
        if not p or p.role == "memory":
            raise HTTPException(404, "模型配置不存在")
        if (p.capability_json or {}).get("active", True):
            raise HTTPException(409, "请先选中同类型的其他模型，再删除当前模型")
        await db.delete(p)
        await db.commit()
    return {"ok": True}


async def run_embedding_rebuild(profile_id: str):
    from app.infrastructure.db.session import AsyncSessionLocal

    try:
        async with MODEL_CONFIG_LOCK, POLICY_IMPORT_LOCK, AsyncSessionLocal() as db:
            profile = await db.get(ModelProfile, profile_id)
            if not profile or profile.role != "embedding":
                raise ValueError("embedding profile not found")
            key = embedding_index_key(profile)
            total = (await db.execute(select(func.count()).select_from(PolicyChunk))).scalar_one()
            if total <= 0:
                raise ValueError("empty policy catalog")
            embedding_rebuild_status.update(total=total)
            await db.execute(delete(PolicySearchVector))
            completed = 0
            while completed < total:
                rows = (await db.execute(select(PolicyChunk.chunk_id, PolicyChunk.content)
                        .order_by(PolicyChunk.chunk_id).offset(completed).limit(32))).all()
                if not rows:
                    raise RuntimeError("policy catalog changed during indexing")
                vectors = await ModelGateway.embed_candidates(
                    db, [row.content[:180] for row in rows], profile
                )
                if vectors is None:
                    raise ValueError("embedding unavailable")
                for row, vector in zip(rows, vectors):
                    db.add(PolicySearchVector(chunk_id=row.chunk_id, index_key=key, embedding=vector))
                await db.flush()
                completed += len(rows)
                embedding_rebuild_status.update(completed=completed)

            # Verify query embedding sanity & index completeness before committing & switching active model
            probe_vecs = await ModelGateway.embed_candidates(db, ["医疗救助 帮扶政策"], profile)
            if not probe_vecs or not probe_vecs[0] or sum(abs(v) for v in probe_vecs[0]) <= 1e-6:
                raise ValueError("embedding probe verification failed")
            indexed_count = (
                await db.execute(
                    select(func.count()).select_from(PolicySearchVector).where(
                        PolicySearchVector.index_key == key
                    )
                )
            ).scalar_one()
            if indexed_count < total:
                raise RuntimeError("embedding index coverage incomplete")

            await select_active_model(db, profile)
            await db.commit()
        embedding_rebuild_status.update(state="completed", verified=True)
    except Exception as exc:
        logger.warning("embedding.reindex_failed error_type=%s", type(exc).__name__)
        embedding_rebuild_status.update(state="failed", verified=False, message="重建或索引自检失败，原模型保持不变，请检查服务地址与维数后重试。")


@router.get("/models/embedding/reindex")
async def get_embedding_rebuild_status():
    return dict(embedding_rebuild_status)


@router.post("/models/embedding/reindex", status_code=202)
async def start_embedding_rebuild(
    profile_id: str = Form(...),
    confirmed: bool = Form(False),
    force: bool = Form(False),
    db: AsyncSession = Depends(get_db),
):
    global embedding_rebuild_task
    if not confirmed:
        raise HTTPException(422, "请确认重建政策向量。")
    ensure_model_config_available()
    async with MODEL_CONFIG_LOCK:
        ensure_model_config_available()
        profile = await db.get(ModelProfile, profile_id)
        if not profile or profile.role != "embedding" or not profile.endpoint_url:
            raise HTTPException(422, "请选择已保存且配置了服务地址的嵌入模型。")
        current = (await ModelGateway.get_profiles(db)).get("embedding")
        total_chunks = (await db.execute(select(func.count()).select_from(PolicyChunk))).scalar_one()
        if total_chunks == 0:
            raise HTTPException(422, "当前政策库尚未导入任何政策，暂无可重建的向量数据。")
        target_key = embedding_index_key(profile)
        target_indexed = (
            await db.execute(
                select(func.count()).select_from(PolicySearchVector).where(
                    PolicySearchVector.index_key == target_key
                )
            )
        ).scalar_one()
        if not force and current and target_indexed >= total_chunks and (
            current.profile_id == profile_id
            or (current.capability_json or {}).get("dimensions") == (profile.capability_json or {}).get("dimensions")
        ):
            raise HTTPException(409, "该模型政策向量索引已完整就绪，无需重复切换重建；如需覆盖重算请确认强制重建。")
        embedding_rebuild_status.clear()
        embedding_rebuild_status.update(
            state="running", completed=0, total=total_chunks, profile_id=profile_id,
            nickname=(profile.capability_json or {}).get("nickname") or profile.model_name,
        )
        embedding_rebuild_task = asyncio.create_task(run_embedding_rebuild(profile_id))
    return dict(embedding_rebuild_status)


@router.put("/models")
async def update_model_profile(
    body: ModelProfileUpdateRequest,
    db: AsyncSession = Depends(get_db),
):
    if body.role != "memory":
        raise HTTPException(422, "请通过模型配置列表更新模型。")
    profiles = await ModelGateway.get_profiles(db)
    p = profiles.get(body.role)
    if not p:
        raise HTTPException(status_code=404, detail=f"未找到模型角色: {body.role}")

    p.model_name = body.model_name.strip() or p.model_name
    if body.endpoint_url is not None:
        p.endpoint_url = body.endpoint_url.strip()
    if body.api_key:
        k = body.api_key.strip()
        p.api_key_masked = f"{k[:4]}****{k[-4:]}" if len(k) >= 8 else "****"
    if body.capability_json:
        cap = dict(p.capability_json or {})
        for key in ("context_limit", "max_output_tokens", "compression_threshold", "dimensions", "max_batch", "timeout_sec"):
            if key in body.capability_json:
                cap[key] = body.capability_json[key]
        p.capability_json = cap

    p.config_version += 1
    p.updated_at = datetime.now(timezone.utc)
    if p.endpoint_url:
        p.status = "READY"
    else:
        p.status = "STANDBY_FALLBACK"

    # 若修改了chat或memory的窗口参数，同步两侧
    if body.role in ("chat", "memory") and body.capability_json:
        other_role = "memory" if body.role == "chat" else "chat"
        other_p = profiles.get(other_role)
        if other_p:
            ocap = dict(other_p.capability_json or {})
            for k in ("context_limit", "max_output_tokens", "compression_threshold"):
                if k in body.capability_json:
                    ocap[k] = body.capability_json[k]
            other_p.capability_json = ocap

    await db.commit()
    return {
        "ok": True,
        "role": p.role,
        "status": p.status,
        "config_version": p.config_version,
        "message": "模型与上下文配置已保存并更新版本",
    }


@router.post("/models/test")
async def test_model_connectivity(
    role: str = Form("chat"),
    profile_id: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
):
    ensure_model_config_available()
    profile = await db.get(ModelProfile, profile_id) if profile_id else None
    if profile_id and (not profile or profile.role != role):
        raise HTTPException(404, "模型配置不存在")
    res = await ModelGateway.test_profile_connection(db, role, profile)
    return res

