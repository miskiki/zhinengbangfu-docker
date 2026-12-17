"""政策导入、校核、推荐匹配与智能体对话的 HTTP 接口层。

中文说明：本模块只做参数校验、权限守卫与编排，业务判定全部下沉到 domain 层；
所有流式接口统一走 _stream_ndjson（SSE/NDJSON）并在独立数据库会话中执行。
"""

import asyncio
import gc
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
from sqlalchemy import delete, exists, insert, select, func, desc, or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.infrastructure.db.session import get_db
from app.infrastructure.security.auth import (
    AuthPrincipal,
    require_admin,
    require_batch_caller,
    require_policy_read_caller,
    require_user,
)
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
    PolicyCauseProfile,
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
from app.domain.matching.policy_categories import extract_policy_category_path
from app.domain.matching.recommendations import explicit_policy_reference
from app.domain.matching.attribution import build_deterministic_attribution, generate_attribution, stream_attribution
from app.domain.matching.regions import DISTRICT_CITY, is_hierarchy_related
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
    """模型配置变更前的守卫：政策向量重建期间禁止修改模型配置，返回 409。"""
    if embedding_rebuild_status["state"] == "running":
        raise HTTPException(409, "政策向量正在重建，请完成后再修改模型配置。")


def publish_sse(session_id: str, event_name: str, data: dict[str, Any]) -> None:
    """向指定会话的所有 SSE 订阅队列推送事件（对话流式输出用）。"""
    queues = SSE_QUEUES.get(session_id, [])
    for q in queues:
        try:
            q.put_nowait({"event": event_name, "data": data})
        except Exception:
            pass


def now_iso() -> str:
    """返回本地时区的当前时间字符串（yyyy-MM-dd HH:mm:ss），供接口对外展示。"""
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def resolve_policy_file_path(
    object_key: str,
    file_role: Optional[str] = None,
    storage_root: Optional[Path] = None,
) -> Path:
    """兼容容器历史路径（如 /data/storage/originals/...）与本机 STORAGE_ROOT 目录。"""
    root = storage_root or settings.STORAGE_ROOT
    direct = Path(object_key)
    if direct.exists() and direct.is_file():
        return direct
    file_name = Path(object_key.replace("\\", "/")).name
    preferred = "attachments" if (file_role or "").upper() == "ATTACHMENT" else "originals"
    secondary = "originals" if preferred == "attachments" else "attachments"
    for sub in (preferred, secondary):
        candidate = root / sub / file_name
        if candidate.exists() and candidate.is_file():
            return candidate
    return root / preferred / file_name


async def _ingest_single_file(
    db: AsyncSession,
    *,
    raw_bytes: bytes,
    file_name: str,
    mime_type: str,
    max_rows_limit: int = 10000,
) -> dict[str, Any]:
    """解析并入库单个政策文件：按哈希去重、落盘原件、建立导入任务并提取政策措施。"""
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
    saved_path = (
        resolve_policy_file_path(existing_file.object_key, existing_file.file_role)
        if existing_file
        else (settings.STORAGE_ROOT / "originals" / f"{file_id}_{sha256_hex[:12]}{ext}")
    )
    created_new_disk_file = False
    if not saved_path.exists():
        saved_path.parent.mkdir(parents=True, exist_ok=True)
        saved_path.write_bytes(raw_bytes)
        created_new_disk_file = True

    try:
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
        # 使用纯字典 + 分块多行 VALUES INSERT（绕开 asyncpg executemany 在 Windows SelectorEventLoop 下大 JSON 批写入静默丢行/挂起的底层缺陷）
        pending_rows: dict[Any, list[dict[str, Any]]] = {
            model: [] for model in (
                PolicyDocument, PolicyMeasure, PolicySourceRef, PolicyMeasureVersion,
                PolicyMeasureSource, PolicyRuleVersion, PolicyChunk,
            )
        }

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

            pending_rows[PolicyDocument].append({
                "document_id": doc_id,
                "file_id": file_id,
                "title": doc_data["title"][:500],
                "doc_no": (doc_data.get("doc_no") or "")[:250] or None,
                "issuer": (doc_data.get("issuer") or "")[:250] or None,
                "issue_region": (doc_data.get("issue_region") or "")[:120] or None,
                "issued_on": str(doc_data.get("issued_on") or "2026")[:60],
                "doc_type": ext.lstrip(".").upper(),
                "verification": "AUTO_EXTRACTED",
            })

            pending_rows[PolicyMeasure].append({
                "measure_id": measure_id,
                "canonical_name": m_data["canonical_name"][:500],
                "category_1": m_data["category_1"][:120],
                "category_2": (m_data.get("category_2") or "")[:120] or None,
                "category_3": (m_data.get("category_3") or "")[:120] or None,
                "measure_kind": m_data["measure_kind"],
                "policy_attribute": m_data["policy_attribute"],
            })

            pending_rows[PolicyMeasureVersion].append({
                "version_id": version_id,
                "measure_id": measure_id,
                "applicable_regions": v_data["applicable_regions"],
                "region_text": (v_data.get("region_text") or "江西省")[:500],
                "year": str(v_data.get("year") or "2026")[:30],
                "valid_from": v_data.get("valid_from"),
                "valid_to": v_data.get("valid_to"),
                "target_groups_text": v_data.get("target_groups_text"),
                "conditions_text": v_data.get("conditions_text"),
                "content_text": v_data.get("content_text"),
                "support_method": v_data.get("support_method"),
                "benefit_category": v_data.get("benefit_category"),
                "amount_spec": v_data.get("amount_spec"),
                "workflow_spec": v_data.get("workflow_spec"),
                "dimension_tags": v_data.get("dimension_tags") or {},
                "status": "PUBLISHED",
                "catalog_revision": next_rev,
                "keyword_terms": v_data.get("keyword_terms"),
            })

            pending_rows[PolicySourceRef].append({
                "source_ref_id": src_data["source_ref_id"],
                "file_id": file_id,
                "locator_json": src_data["locator_json"],
                "natural_summary": src_data["natural_summary"],
                "business_fields_json": src_data["business_fields_json"],
                "raw_all_fields_json": src_data["raw_all_fields_json"],
                "ignored_fields_json": src_data["ignored_fields_json"],
                "extraction_method": src_data["extraction_method"],
            })

            pending_rows[PolicyMeasureSource].append({
                "version_id": version_id,
                "document_id": doc_id,
                "source_ref_id": src_data["source_ref_id"],
                "relation_kind": "PRIMARY_CLAUSE",
            })

            pending_rows[PolicyRuleVersion].append({
                "rule_version_id": rule_data["rule_version_id"],
                "version_id": version_id,
                "rule_json": rule_data,
                "schema_version": "1.0",
                "approved_by": None,
                "review_note": "导入时自动转换，待人工校核",
                "status": "PENDING_REVIEW",
            })

            pending_rows[PolicyChunk].append({
                "chunk_id": chunk_id,
                "version_id": version_id,
                "source_ref_id": src_data["source_ref_id"],
                "content": chk_data["content"],
                "keyword_terms": chk_data["keyword_terms"],
                "embedding_profile_version": "EMB_V1",
                "embedding_json": chk_data["embedding_json"],
            })

        # 按父表到子表顺序执行单语句多行 VALUES 分块写入，单批参数控制在 900 以内兼顾 SQLite 与 PostgreSQL 稳定性
        for model_cls, rows in pending_rows.items():
            if not rows:
                continue
            col_count = max(1, len(rows[0]))
            batch_size = min(100, max(20, 900 // col_count))
            for start in range(0, len(rows), batch_size):
                await db.execute(insert(model_cls).values(rows[start : start + batch_size]))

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
    except Exception:
        await db.rollback()
        if created_new_disk_file:
            try:
                saved_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    from app.domain.matching.retriever import HybridPolicyRetriever
    HybridPolicyRetriever.invalidate_cache()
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


@router.post("/policy-files", dependencies=[Depends(require_admin)])
async def upload_policy_files(
    files: list[UploadFile] = File(...),
    max_rows_limit: int = Form(10000, ge=1, le=10000),
    db: AsyncSession = Depends(get_db),
):
    """批量上传政策文件，逐个调用入库流程并返回每个文件的导入任务结果。"""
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


@router.get("/workspace-sample-files", dependencies=[Depends(require_admin)])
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


@router.post("/policy-files/import-workspace-sample", dependencies=[Depends(require_admin)])
async def import_workspace_sample_file(
    file_name: str = Form(...),
    max_rows_limit: int = Form(10000, ge=1, le=10000),
    db: AsyncSession = Depends(get_db),
):
    """导入项目内置的政策样本目录文件（仅限样本目录内，防止路径穿越）。"""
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


@router.post("/policy-measures/{measure_id}/attachment", dependencies=[Depends(require_admin)])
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


@router.get("/import-jobs", dependencies=[Depends(require_admin)])
async def list_import_jobs(db: AsyncSession = Depends(get_db)):
    """分页查询导入任务列表，返回任务状态与解析计数。"""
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


@router.get("/policy-measures", dependencies=[Depends(require_user)])
async def list_policy_measures(
    q: str = Query(""),
    category: str = Query(""),
    region: str = Query(""),
    status: str = Query(""),
    page: int = Query(1, ge=1),
    page_size: int = Query(30, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    """分页查询政策措施列表，支持关键词、地区、分类与有效期过滤。"""
    # SQL 侧直接分页计数与切片，避免每次请求把全库 9,400+ 条大对象全部加载进 Python 内存
    base_stmt = (
        select(
            PolicyMeasureVersion.version_id,
            PolicyMeasureVersion.measure_id,
            PolicyMeasureVersion.region_text,
            PolicyMeasureVersion.year,
            PolicyMeasureVersion.target_groups_text,
            PolicyMeasureVersion.conditions_text,
            PolicyMeasureVersion.content_text,
            PolicyMeasureVersion.amount_spec,
            PolicyMeasureVersion.status,
            PolicyMeasureVersion.created_at,
            PolicyMeasure.canonical_name,
            PolicyMeasure.category_1,
            PolicyMeasure.category_2,
            PolicyMeasure.category_3,
            PolicyMeasure.policy_attribute,
            PolicyRuleVersion.status.label("rule_status"),
        )
        .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
        .outerjoin(PolicyRuleVersion, PolicyRuleVersion.version_id == PolicyMeasureVersion.version_id)
        .where(PolicyMeasureVersion.status != "SUPERSEDED")
    )
    if status.strip() != "PENDING_REVIEW":
        base_stmt = base_stmt.where(PolicyMeasureVersion.status != "DRAFT")
    if q.strip():
        kw = f"%{q.strip()}%"
        base_stmt = base_stmt.where(
            or_(
                PolicyMeasure.canonical_name.ilike(kw),
                PolicyMeasureVersion.region_text.ilike(kw),
                PolicyMeasureVersion.content_text.ilike(kw),
                PolicyMeasureVersion.target_groups_text.ilike(kw),
            )
        )
    if category.strip():
        base_stmt = base_stmt.where(PolicyMeasure.category_1 == category.strip())
    if region.strip():
        base_stmt = base_stmt.where(PolicyMeasureVersion.region_text.ilike(f"%{region.strip()}%"))
    if status.strip() == "PENDING_REVIEW":
        base_stmt = base_stmt.where(PolicyRuleVersion.status.in_(("PENDING_REVIEW", "AUTO_ACTIVATED")))
    elif status.strip():
        base_stmt = base_stmt.where(PolicyRuleVersion.status == status.strip())

    total = (await db.execute(select(func.count()).select_from(base_stmt.subquery()))).scalar() or 0
    start = (page - 1) * page_size
    page_rows = (
        await db.execute(
            base_stmt.order_by(desc(PolicyMeasureVersion.created_at), PolicyMeasureVersion.version_id)
            .offset(start)
            .limit(page_size)
        )
    ).all()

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

    # 获取全部可用一级分类供筛选器使用
    cats_res = (
        await db.execute(select(PolicyMeasure.category_1).distinct())
    ).scalars().all()

    items = []
    for row in page_rows:
        amt_display = (row.amount_spec or {}).get("display_text", "按政策规定核定")
        items.append(
            {
                "measure_id": row.measure_id,
                "version_id": row.version_id,
                "canonical_name": row.canonical_name,
                "category_1": row.category_1,
                "category_2": row.category_2,
                "category_3": row.category_3,
                "policy_attribute": row.policy_attribute,
                "region_text": row.region_text or "江西省",
                "year": row.year or "2026",
                "target_groups_text": row.target_groups_text or "",
                "conditions_summary": (row.conditions_text or row.content_text or "")[:95],
                "amount_display": amt_display,
                "status": row.status,
                "rule_approval_state": row.rule_status or "PENDING_REVIEW",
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


@router.get("/policy-files", dependencies=[Depends(require_user)])
async def list_policy_files(db: AsyncSession = Depends(get_db)):
    """查询已上传的政策原文件列表（单次聚合统计解析条数，避免 N+1 查询）。"""
    files = (
        await db.execute(
            select(PolicyFile)
            .where(PolicyFile.file_role == "PRIMARY")
            .order_by(desc(PolicyFile.uploaded_at))
        )
    ).scalars().all()
    file_ids = [pf.file_id for pf in files]
    count_map: dict[str, int] = {}
    if file_ids:
        cnt_rows = (
            await db.execute(
                select(PolicySourceRef.file_id, func.count(PolicySourceRef.source_ref_id))
                .where(PolicySourceRef.file_id.in_(file_ids))
                .group_by(PolicySourceRef.file_id)
            )
        ).all()
        count_map = {fid: int(cnt or 0) for fid, cnt in cnt_rows}
    items = []
    for pf in files:
        items.append(
            {
                "file_id": pf.file_id,
                "name": pf.name,
                "mime": pf.mime,
                "size": pf.size,
                "sha256": pf.sha256[:16] + "...",
                "uploaded_at": pf.uploaded_at.strftime("%Y-%m-%d %H:%M:%S") if pf.uploaded_at else "",
                "file_role": pf.file_role,
                "measure_count": count_map.get(pf.file_id, 0),
                "schema_analysis": pf.schema_analysis_json,
            }
        )
    return {"items": items}


@router.delete("/policy-files/{file_id}", dependencies=[Depends(require_admin)])
async def delete_policy_file(file_id: str, db: AsyncSession = Depends(get_db)):
    """高速批量删除政策原文件及其关联数据（纯 SQL 分块级联 + 释放进程内检索快照，杜绝大文件卡死与内存暴涨）。"""
    if embedding_rebuild_status.get("state") == "running":
        raise HTTPException(status_code=409, detail="政策向量正在重建，请完成后再删除政策文件。")

    started = perf_counter()
    object_key_to_clean: Optional[str] = None
    preview_key_to_clean: Optional[str] = None
    deleted_versions = 0
    deleted_measures = 0

    async with POLICY_IMPORT_LOCK:
        if embedding_rebuild_status.get("state") == "running":
            raise HTTPException(status_code=409, detail="政策向量正在重建，请完成后再删除政策文件。")

        pf = (
            await db.execute(select(PolicyFile).where(PolicyFile.file_id == file_id))
        ).scalar_one_or_none()
        if not pf:
            raise HTTPException(status_code=404, detail="文件不存在")

        object_key_to_clean = pf.object_key
        preview_key_to_clean = pf.preview_key

        try:
            # 1. 解绑引用本文件作为附件的文档外键，防止删除附件文件时触发外键约束报错
            await db.execute(
                update(PolicyDocument)
                .where(PolicyDocument.attachment_file_id == file_id)
                .values(attachment_file_id=None)
            )

            # 2. 仅提取完全归属本文件（无其他文件来源引用）的 version_id 与 measure_id 纯字符串，不加载任何 ORM 大对象
            other_file_ref_exists = exists(
                select(1)
                .select_from(PolicyMeasureSource)
                .join(PolicySourceRef, PolicySourceRef.source_ref_id == PolicyMeasureSource.source_ref_id)
                .where(
                    PolicyMeasureSource.version_id == PolicyMeasureVersion.version_id,
                    PolicySourceRef.file_id != file_id,
                )
            )
            this_file_ref_exists = exists(
                select(1)
                .select_from(PolicyMeasureSource)
                .join(PolicySourceRef, PolicySourceRef.source_ref_id == PolicyMeasureSource.source_ref_id)
                .where(
                    PolicyMeasureSource.version_id == PolicyMeasureVersion.version_id,
                    PolicySourceRef.file_id == file_id,
                )
            )
            orphan_ver_rows = (
                await db.execute(
                    select(PolicyMeasureVersion.version_id, PolicyMeasureVersion.measure_id)
                    .where(this_file_ref_exists, ~other_file_ref_exists)
                )
            ).all()
            orphan_ver_ids = [row[0] for row in orphan_ver_rows]
            candidate_measure_ids = list(dict.fromkeys(row[1] for row in orphan_ver_rows if row[1]))
            deleted_versions = len(orphan_ver_ids)

            # 3. 按 1000 条分块执行纯 SQL 子表->父表删除（规避 asyncpg 32767 参数上限，兼容 PostgreSQL 与 SQLite）
            chunk_size = 1000
            for start in range(0, len(orphan_ver_ids), chunk_size):
                ver_batch = orphan_ver_ids[start : start + chunk_size]
                chunk_subq = select(PolicyChunk.chunk_id).where(PolicyChunk.version_id.in_(ver_batch))
                await db.execute(delete(PolicySearchVector).where(PolicySearchVector.chunk_id.in_(chunk_subq)))
                await db.execute(delete(PolicyCauseProfile).where(PolicyCauseProfile.policy_version_id.in_(ver_batch)))
                await db.execute(delete(PolicyChunk).where(PolicyChunk.version_id.in_(ver_batch)))
                await db.execute(delete(PolicyRuleVersion).where(PolicyRuleVersion.version_id.in_(ver_batch)))
                await db.execute(delete(PolicyMeasureSource).where(PolicyMeasureSource.version_id.in_(ver_batch)))
                await db.execute(delete(PolicyMeasureVersion).where(PolicyMeasureVersion.version_id.in_(ver_batch)))

            # 4. 清理已无任何版本引用的孤儿 PolicyMeasure（跨文件共享的举措自动保留）
            has_remaining_ver = exists(
                select(1).where(PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
            )
            for start in range(0, len(candidate_measure_ids), chunk_size):
                m_batch = candidate_measure_ids[start : start + chunk_size]
                res_m = await db.execute(
                    delete(PolicyMeasure).where(
                        PolicyMeasure.measure_id.in_(m_batch),
                        ~has_remaining_ver,
                    )
                )
                deleted_measures += int(res_m.rowcount or 0)

            # 5. 清理本文件剩余的来源引用、文档记录、导入任务与文件主记录
            file_src_subq = select(PolicySourceRef.source_ref_id).where(PolicySourceRef.file_id == file_id)
            await db.execute(
                update(PolicyChunk)
                .where(PolicyChunk.source_ref_id.in_(file_src_subq))
                .values(source_ref_id=None)
            )
            await db.execute(
                delete(PolicyMeasureSource).where(PolicyMeasureSource.source_ref_id.in_(file_src_subq))
            )
            await db.execute(delete(PolicySourceRef).where(PolicySourceRef.file_id == file_id))

            file_doc_subq = select(PolicyDocument.document_id).where(PolicyDocument.file_id == file_id)
            await db.execute(
                update(PolicyMeasureSource)
                .where(PolicyMeasureSource.document_id.in_(file_doc_subq))
                .values(document_id=None)
            )
            await db.execute(delete(PolicyDocument).where(PolicyDocument.file_id == file_id))
            await db.execute(delete(PolicyImportJob).where(PolicyImportJob.file_id == file_id))
            await db.execute(delete(PolicyFile).where(PolicyFile.file_id == file_id))

            await db.commit()
        except HTTPException:
            await db.rollback()
            raise
        except Exception as exc:
            await db.rollback()
            logger.exception("policy_file.delete_failed file_id=%s error_type=%s", file_id, type(exc).__name__)
            raise HTTPException(status_code=500, detail="删除政策文件失败，事务已安全回滚，请稍后重试。")

        # 6. 事务提交后立即清空进程内政策目录与向量快照缓存并触发 GC，彻底释放大内存占用
        from app.domain.matching.retriever import HybridPolicyRetriever
        HybridPolicyRetriever.invalidate_cache()
        gc.collect()

        # 7. 若磁盘原件/预览文件不再被其他记录引用，安全删除磁盘文件（忽略缺失或占用异常）
        for disk_key in (object_key_to_clean, preview_key_to_clean):
            if not disk_key:
                continue
            still_used = (
                await db.execute(
                    select(func.count(PolicyFile.file_id)).where(
                        or_(PolicyFile.object_key == disk_key, PolicyFile.preview_key == disk_key)
                    )
                )
            ).scalar() or 0
            if still_used == 0:
                try:
                    p = Path(disk_key)
                    if p.is_file():
                        p.unlink(missing_ok=True)
                except OSError:
                    pass

    logger.info(
        "policy_file.deleted file_id=%s versions=%d measures=%d duration_ms=%.0f",
        file_id,
        deleted_versions,
        deleted_measures,
        (perf_counter() - started) * 1000,
    )
    return {
        "ok": True,
        "deleted_file_id": file_id,
        "deleted_versions": deleted_versions,
        "deleted_measures": deleted_measures,
    }


@router.get("/policy-measures/export", dependencies=[Depends(require_user)])
async def download_policy_workbook(db: AsyncSession = Depends(get_db)):
    """导出政策工作簿 Excel（可用政策、待核政策、执行条件与出处）。"""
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
    current_principal: AuthPrincipal = Depends(require_policy_read_caller),
):
    """查询单条政策措施详情，包含原文预览、规则与命中归因。"""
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

    # 提取完整政策分类路径（一级→二级→三级→四级/五级…），必要时从原表字段兜底补齐，确保详情页准确落地「政策分类」
    category_path = extract_policy_category_path(pm, pmv)
    if len(category_path) <= 1 and src_ref is not None:
        raw_fields = {
            **(src_ref.raw_all_fields_json or {}),
            **(src_ref.business_fields_json or {}),
        }
        raw_levels: list[str] = []
        for keys in (
            ("政策一级分类", "一级分类", "帮扶大类", "政策分类", "类别"),
            ("政策二级分类", "二级分类", "帮扶子类", "子分类"),
            ("政策三级分类", "三级分类", "细分品类", "明细分类"),
            ("政策四级分类", "四级分类"),
            ("政策五级分类", "五级分类"),
        ):
            for k in keys:
                val = str(raw_fields.get(k) or "").strip()
                if val and val not in ("无", "None", "null", "-") and val not in raw_levels:
                    raw_levels.append(val)
                    break
        if len(raw_levels) > len(category_path):
            category_path = raw_levels
    category_display = " > ".join(category_path) if category_path else (pm.category_1 or "待补分类")
    _cn_levels = ("一级", "二级", "三级", "四级", "五级", "六级")
    category_level = len(category_path)
    category_level_label = (
        f"{_cn_levels[category_level - 1]}分类"
        if 1 <= category_level <= len(_cn_levels)
        else (f"{category_level}级分类" if category_level > 0 else "待补分类")
    )
    category_detailed_display = (
        " > ".join(
            f"{_cn_levels[idx] if idx < len(_cn_levels) else f'{idx + 1}级'}：{lvl}"
            for idx, lvl in enumerate(category_path)
        )
        + f"（落实至{category_level_label}）"
        if category_path
        else (pm.category_1 or "待补分类")
    )

    # 若携带了 match_task_id，校验匹配任务所属会话归属当前用户，防止跨账号越权读取家庭匹配上下文
    match_context = None
    if match_task_id:
        mt = (
            await db.execute(select(MatchTask).where(MatchTask.task_id == match_task_id))
        ).scalar_one_or_none()
        if mt and isinstance(current_principal, AuthPrincipal):
            owner_conv = (
                await db.execute(select(Conversation).where(Conversation.session_id == mt.session_id))
            ).scalar_one_or_none()
            if owner_conv is not None and current_principal.principal_type == "user":
                if owner_conv.owner_user_id != current_principal.user_id:
                    raise HTTPException(status_code=403, detail="无权查看其他账号的匹配依据上下文。")
            elif current_principal.principal_type != "user":
                mt = None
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
                            "category_primary": it.get("category_primary") or pm.category_1,
                            "category_secondary": it.get("category_secondary") or pm.category_2,
                            "category_tertiary": it.get("category_tertiary") or pm.category_3,
                            "category_path": it.get("category_path") or category_path,
                            "category_level": category_level,
                            "category_level_label": category_level_label,
                            "category_detailed_display": category_detailed_display,
                            "willingness_assisted": bool(it.get("willingness_assisted")),
                            "willingness_tag": it.get("willingness_tag"),
                            "matched_reasons": it.get("matched_reasons", []),
                            "missing_fields": it.get("missing_fields", []),
                            "verification_scope": it.get("verification_scope"),
                            "verification_summary": it.get("verification_summary"),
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
                                # 历史结果里可能残留其他县区的同名版本，这里再按层级过滤一次：
                                # 只保留本县、所属设区市与江西省，避免跨县“对照”继续出现在详情页
                                if is_hierarchy_related(
                                    pmv.region_text or "江西省", rv.get("region_text") or ""
                                )
                            ],
                        }
                        break

    # 查询同政策名称下的“本级/上级”已发布版本（本县、所属设区市、江西省）。
    # 政策按省→市→县逐级向下，一户只属于一个县，其他县区的同名版本对本户没有适用性，
    # 不再作为“地区对照版本”展示（此前会把跨县版本也列出来，属于无意义对比）。
    sibling_stmt = (
        select(PolicyMeasureVersion, PolicyMeasure)
        .join(PolicyMeasure, PolicyMeasureVersion.measure_id == PolicyMeasure.measure_id)
        .where(
            PolicyMeasure.canonical_name == pm.canonical_name,
            PolicyMeasureVersion.version_id != pmv.version_id,
            PolicyMeasureVersion.status == "PUBLISHED",
        )
        .order_by(PolicyMeasureVersion.region_text)
        .limit(50)
    )
    sibling_rows = (await db.execute(sibling_stmt)).all()
    current_scopes = [pmv.region_text] if pmv.region_text else list(pmv.applicable_regions or [])
    db_regional_versions = []
    seen_sib_keys: set[tuple[str, str]] = set()
    for s_pmv, s_pm in sibling_rows:
        sibling_scopes = [s_pmv.region_text] if s_pmv.region_text else list(s_pmv.applicable_regions or [])
        if not any(
            is_hierarchy_related(base, other)
            for base in current_scopes
            for other in sibling_scopes
        ):
            # 同级其他县区：与本户无隶属关系，直接跳过
            continue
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
        "category_path": category_path,
        "category_display": category_display,
        "category_level": category_level,
        "category_level_label": category_level_label,
        "category_detailed_display": category_detailed_display,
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


@router.get("/policy-files/{file_id}/download", dependencies=[Depends(require_user)])
async def download_policy_file(
    file_id: str,
    inline: bool = Query(False),
    db: AsyncSession = Depends(get_db),
):
    """下载或内联展示政策原文件字节流。"""
    pf = (
        await db.execute(select(PolicyFile).where(PolicyFile.file_id == file_id))
    ).scalar_one_or_none()
    resolved = resolve_policy_file_path(pf.object_key, pf.file_role) if pf and pf.object_key else None
    if not pf or not resolved or not resolved.exists():
        raise HTTPException(status_code=404, detail="原文件不存在")
    if inline:
        return FileResponse(
            path=str(resolved),
            media_type=pf.mime,
            content_disposition_type="inline",
            headers={
                "X-Frame-Options": "SAMEORIGIN",
                "Content-Security-Policy": "default-src 'self'; object-src 'self'; frame-ancestors 'self'",
            },
        )
    return FileResponse(path=str(resolved), filename=pf.name, media_type=pf.mime)


@router.get("/policy-files/{file_id}/preview", dependencies=[Depends(require_user)])
async def preview_policy_file_endpoint(
    file_id: str,
    sheet: str = Query(""),
    q: str = Query(""),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=10, le=200),
    db: AsyncSession = Depends(get_db),
):
    """分页预览已上传政策原文件内容（支持 Excel 多工作表/搜索、CSV、DOCX、TXT、PDF）。"""
    from app.domain.policy.file_preview import preview_policy_file

    pf = (
        await db.execute(select(PolicyFile).where(PolicyFile.file_id == file_id))
    ).scalar_one_or_none()
    resolved = resolve_policy_file_path(pf.object_key, pf.file_role) if pf and pf.object_key else None
    if not pf or not resolved or not resolved.exists():
        raise HTTPException(status_code=404, detail="原文件不存在或已移除")
    return await asyncio.to_thread(
        preview_policy_file,
        file_id=pf.file_id,
        file_name=pf.name,
        file_size=int(pf.size or 0),
        file_path=resolved,
        sheet=sheet,
        q=q,
        page=page,
        page_size=page_size,
    )


@router.get("/review-queue", dependencies=[Depends(require_admin)])
async def list_review_queue(
    status: str = Query("PENDING_REVIEW"),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    """查询待校核规则队列，按状态与关键词筛选。"""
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

    # 批量关联原件引用，彻底消除逐行 N+1 查询
    version_ids = [pmv.version_id for pmv, _, _ in rows]
    src_ref_by_version: dict[str, PolicySourceRef] = {}
    if version_ids:
        src_rows = (
            await db.execute(
                select(PolicyMeasureSource.version_id, PolicySourceRef)
                .join(PolicySourceRef, PolicySourceRef.source_ref_id == PolicyMeasureSource.source_ref_id)
                .where(PolicyMeasureSource.version_id.in_(version_ids))
                .order_by(PolicyMeasureSource.id.asc())
            )
        ).all()
        for vid, sref in src_rows:
            if vid not in src_ref_by_version:
                src_ref_by_version[vid] = sref

    items = []
    for pmv, pm, prv in rows:
        src_ref = src_ref_by_version.get(pmv.version_id)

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
                "content_text": pmv.content_text or "",
                "amount_display": (pmv.amount_spec or {}).get("display_text", ""),
                "human_readable_rule": (prv.rule_json or {}).get("human_readable_summary", ""),
                "source_issues": policy_quality_preview(pm, pmv, prv)["issues"],
                "source_blockers": effective_matching_rule(prv.rule_json or {}, pm.canonical_name, pmv).get("source_blockers") or [],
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


@router.post("/review-queue/approve-all", dependencies=[Depends(require_admin)])
async def approve_all_review_items(db: AsyncSession = Depends(get_db)):
    """一键批量审批通过校核队列中全部可发布规则。"""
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
    from app.domain.matching.retriever import HybridPolicyRetriever
    HybridPolicyRetriever.invalidate_cache()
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


@router.post("/review-queue/{version_id}", dependencies=[Depends(require_admin)])
async def update_review_item(
    version_id: str,
    body: ReviewUpdateRequest,
    db: AsyncSession = Depends(get_db),
):
    """处理单条校核记录：支持修正措施名称/条件/正文/金额/区域、自动重编译规则并清除已解决的陈旧阻塞后签发。"""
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

    measure = await db.get(PolicyMeasure, pmv.measure_id)
    cleaned_title = body.title.strip() if body.title is not None else None
    changed_title = bool(cleaned_title) and measure is not None and cleaned_title != measure.canonical_name
    changed_conditions = body.conditions_text is not None and body.conditions_text != pmv.conditions_text
    changed_content = body.content_text is not None and body.content_text != pmv.content_text
    changed_region = body.region_text is not None and body.region_text != pmv.region_text

    if changed_title and measure is not None:
        measure.canonical_name = cleaned_title
    if changed_conditions:
        pmv.conditions_text = body.conditions_text
    if changed_content:
        pmv.content_text = body.content_text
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
    # 若修正了名称/条件/正文/区域，或签发前规则仍残留陈旧阻塞项，则基于当前最新条款重新编译规则
    should_recompile = (
        changed_title
        or changed_conditions
        or changed_content
        or changed_region
        or (body.action == "APPROVE_PUBLISH" and bool(rule_obj.get("source_blockers")))
    )
    if should_recompile and measure is not None:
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
        blockers = effective_matching_rule(rule_obj, measure.canonical_name if measure else "", pmv).get("source_blockers")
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
        rule_obj.pop("source_review_required", None)
        rule_obj.pop("source_blockers", None)
    else:
        prv.status = "PENDING_REVIEW"
        prv.approved_by = None
        prv.approved_at = None
        rule_obj["approval_state"] = "PENDING_REVIEW"

    # 若名称或正文/条件有修正，同步刷新关联分块正文，确保检索结果即时反映最新口径
    if (changed_title or changed_conditions or changed_content) and measure is not None:
        chunks = (
            await db.execute(select(PolicyChunk).where(PolicyChunk.version_id == pmv.version_id))
        ).scalars().all()
        for ch in chunks:
            ch.content = (
                f"政策名称：{measure.canonical_name}\n"
                f"适用区域：{pmv.region_text or '江西省'}\n"
                f"帮扶类别：{measure.category_1}"
                f"{(' / ' + measure.category_2) if measure.category_2 else ''}"
                f"{(' / ' + measure.category_3) if measure.category_3 else ''}\n"
                f"适用对象：{pmv.target_groups_text or ''}\n"
                f"适用条件：{pmv.conditions_text or ''}\n"
                f"政策内容：{pmv.content_text or ''}"
            )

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
    """判定会话为智能体模式还是推荐模式（兼容历史 AGT_ 前缀与 AGENT_V1 画像）。"""
    if conv.session_id.startswith("AGT_") or conv.model_profile_version == "AGENT_V1":
        return "agent"
    return "recommend"


def _format_local_dt(dt: Optional[datetime], fmt: str) -> str:
    """把数据库时间戳统一转为本地时区字符串，避免界面显示 UTC 偏移时间。"""
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().strftime(fmt)


def _make_conversation_title(raw_text: str) -> str:
    """将首条用户输入清洗为单行会话标题，去除多余换行与空白。"""
    compact = " ".join((raw_text or "").split())
    return compact[:26] + ("..." if len(compact) > 26 else "")


async def _get_owned_conversation(
    db: AsyncSession,
    session_id: str,
    current_user: Optional[AuthPrincipal],
) -> Conversation:
    """加载指定会话并校验账号归属权：不存在返回 404，跨账号访问返回 403 实现严格会话隔离。"""
    conv = (
        await db.execute(select(Conversation).where(Conversation.session_id == session_id))
    ).scalar_one_or_none()
    if not conv:
        raise HTTPException(status_code=404, detail="会话不存在")
    if isinstance(current_user, AuthPrincipal) and current_user.user_id:
        if conv.owner_user_id != current_user.user_id:
            raise HTTPException(status_code=403, detail="无权访问其他账号的会话记录。")
    return conv


@router.get("/conversations")
async def list_conversations(
    q: str = Query(""),
    mode: str = Query(""),
    db: AsyncSession = Depends(get_db),
    current_user: AuthPrincipal = Depends(require_user),
):
    """查询当前登录账号名下的会话列表，支持按标题/摘要关键词搜索并返回各会话消息条数。"""
    stmt = select(Conversation).order_by(desc(Conversation.updated_at))
    if isinstance(current_user, AuthPrincipal) and current_user.user_id:
        stmt = stmt.where(Conversation.owner_user_id == current_user.user_id)
    if q.strip():
        kw = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(Conversation.title.ilike(kw), Conversation.summary_text.ilike(kw))
        )
    convs = (await db.execute(stmt)).scalars().all()
    session_ids = [c.session_id for c in convs]
    msg_count_map: dict[str, int] = {}
    if session_ids:
        count_rows = (
            await db.execute(
                select(
                    ConversationMessage.session_id,
                    func.count(ConversationMessage.message_id),
                )
                .where(ConversationMessage.session_id.in_(session_ids))
                .group_by(ConversationMessage.session_id)
            )
        ).all()
        msg_count_map = {sid: int(cnt or 0) for sid, cnt in count_rows}
    items = []
    for c in convs:
        conv_mode = _resolve_conv_mode(c)
        if mode and conv_mode != mode:
            continue
        items.append(
            {
                "session_id": c.session_id,
                "mode": conv_mode,
                "title": " ".join((c.title or "").split()) or c.title,
                "summary_text": c.summary_text or "家庭情况识别、政策匹配与条件核验",
                "token_used": c.token_used,
                "compress_count": c.compress_count,
                "message_count": msg_count_map.get(c.session_id, 0),
                "updated_at": _format_local_dt(c.updated_at, "%Y-%m-%d %H:%M"),
            }
        )
    return {"items": items}


@router.post("/conversations")
async def create_conversation(
    body: Optional[CreateConversationRequest] = None,
    db: AsyncSession = Depends(get_db),
    current_user: AuthPrincipal = Depends(require_user),
):
    """新建会话（推荐模式或智能体模式），绑定当前登录账号 owner_user_id 并生成带前缀的会话 ID。"""
    mode = body.mode if body else "recommend"
    is_agent = mode == "agent"
    session_id = f"{'AGT' if is_agent else 'SES'}_{uuid.uuid4().hex[:10].upper()}"
    conv = Conversation(
        session_id=session_id,
        owner_user_id=current_user.user_id if isinstance(current_user, AuthPrincipal) else None,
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
    current_user: AuthPrincipal = Depends(require_user),
):
    """查询当前登录账号名下的会话详情：消息记录、家庭快照与结构化结果。"""
    conv = await _get_owned_conversation(db, session_id, current_user)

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
        "title": " ".join((conv.title or "").split()) or conv.title,
        "summary_text": conv.summary_text,
        "message_count": len(msgs),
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
                "created_at": _format_local_dt(m.created_at, "%H:%M:%S"),
            }
            for m in msgs
        ],
    }


@router.delete("/conversations/{session_id}")
async def delete_conversation(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: AuthPrincipal = Depends(require_user),
):
    """删除当前登录账号名下的会话及其消息与家庭快照，跨账号删除返回 403。"""
    conv = (
        await db.execute(select(Conversation).where(Conversation.session_id == session_id))
    ).scalar_one_or_none()
    if conv:
        if isinstance(current_user, AuthPrincipal) and current_user.user_id:
            if conv.owner_user_id != current_user.user_id:
                raise HTTPException(status_code=403, detail="无权删除其他账号的会话记录。")
        await db.delete(conv)
        await db.commit()
    return {"ok": True, "deleted_session_id": session_id}


@router.post("/conversations/{session_id}/compress")
async def manual_compress_conversation(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: AuthPrincipal = Depends(require_user),
):
    """手动触发当前登录账号名下会话的上下文压缩，释放上下文预算。"""
    conv = await _get_owned_conversation(db, session_id, current_user)

    old_tokens = conv.token_used
    ctx = await ContextBudgetManager.compute_and_maybe_compress(db, conv, "", force=True)
    # 手动整理仅清理当前会话上下文冗余，不静默删除其他历史对话
    evicted_sessions = 0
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
    session_id: str,
    body: SendMessageRequest,
    db: AsyncSession = Depends(get_db),
    current_user: AuthPrincipal = Depends(require_user),
):
    """发送消息（非流式），校验会话归属权后复用推荐匹配主流程。"""
    await _get_owned_conversation(db, session_id, current_user)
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
    """推荐模式单轮消息主流程：事实抽取、家庭拆分、召回、规则判定、核验归因并保存会话。"""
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
            created_at=datetime.now(timezone.utc),
        )
    )
    publish_sse(session_id, "message.accepted", {"message_id": user_msg_id, "session_id": session_id})

    # 更新会话标题（首次提问时自动提取单行摘要标题）
    if conv.title in ("新建家庭帮扶政策咨询", "默认帮扶咨询会话"):
        conv.title = _make_conversation_title(text)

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

        from app.domain.conversation.llm_extractor import format_auxiliary_and_survey_context
        from app.domain.matching.recommender_service import (
            _derive_categories_from_facts,
            _pension_advisories_from_clues,
        )

        # 若携带多源业务数据表（data_tables），数据表交由大模型跨表拼接，规则底座仅解析主档原文与传统简短辅助数据
        chat_rule_aux = ""
        if not body.data_tables:
            chat_rule_aux, _ = format_auxiliary_and_survey_context(
                raw_text=seg["raw_segment"],
                structured_fam=body if len(segments) == 1 else None,
                auxiliary_data=body.auxiliary_data if len(segments) == 1 else None,
                data_tables=None,
                surveys=body.surveys if len(segments) == 1 else None,
                family_resources=body.family_resources if len(segments) == 1 else None,
            )
        chat_aux_text, _ = format_auxiliary_and_survey_context(
            raw_text=seg["raw_segment"],
            structured_fam=body if len(segments) == 1 else None,
            auxiliary_data=body.auxiliary_data if len(segments) == 1 else None,
            data_tables=body.data_tables if len(segments) == 1 else None,
            surveys=body.surveys if len(segments) == 1 else None,
            family_resources=body.family_resources if len(segments) == 1 else None,
        )
        effective_seg_text = "\n".join(p for p in (seg["raw_segment"], chat_rule_aux) if p).strip()
        updated_facts = HouseholdFactExtractor.extract_facts_from_segment(
            effective_seg_text,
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
            *_derive_categories_from_facts(eligibility_facts),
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
            auxiliary_text=chat_aux_text,
            data_tables=body.data_tables if len(segments) == 1 else None,
            surveys=body.surveys if len(segments) == 1 else None,
            family_resources=body.family_resources if len(segments) == 1 else None,
            is_chat=True,
        )
        logger.info("matching.facts_extracted revision=%d members=%d identities=%d needs=%d chat_extract=%s",
                    FACT_EXTRACTION_REVISION, len(eligibility_facts.get("members") or updated_facts["members"]),
                    len(eligibility_facts.get("identities") or updated_facts["identities"]), len(updated_facts["need_categories"]),
                    extract_trace.get("chat_extract_status"))
        from app.domain.matching.recommendations import (
            assess_household_difficulty,
            is_explicitly_excluded_from_aid,
        )

        _, _sf_normal = assess_household_difficulty(eligibility_facts, seg["raw_segment"])
        _sf_is_aid = not _sf_normal and not is_explicitly_excluded_from_aid(seg["raw_segment"])
        _sf_explicit_identities = list(dict.fromkeys(eligibility_facts.get("identities") or []))
        _sf_default_monitor = bool(
            _sf_is_aid and "监测对象(防止返贫致贫对象)" not in _sf_explicit_identities
        )
        _sf_identities = list(dict.fromkeys([
            *_sf_explicit_identities,
            *(("监测对象(防止返贫致贫对象)",) if _sf_is_aid else ()),
        ]))
        search_facts = {
            **updated_facts,
            **eligibility_facts,
            "identities": _sf_identities,
            "display_identities": _sf_explicit_identities,
            **({"_default_monitor_injected": True} if _sf_default_monitor else {}),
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
            # 把事实抽取状态透传给条款核验：
            # 标准四段式/纯结构化输入走快速通道时无需再做逐条条款核验（省掉约 1 秒模型调用）
            extract_status=str(extract_trace.get("chat_extract_status") or ""),
        )
        reranker_mode_used = eval_out["reranker_mode"]
        eval_trace = eval_out.get("pipeline_trace") or {}
        eval_trace["chat_extract_status"] = extract_trace.get("chat_extract_status")

        _fg_facts = search_facts if intent != "HYPOTHETICAL" else updated_facts
        _fg_survey = _fg_facts.get("survey_profile") if isinstance(_fg_facts.get("survey_profile"), dict) else None
        _fg_aux_insights = list(
            _fg_facts.get("auxiliary_insights")
            or ((updated_facts.get("retrieval_clues") or {}).get("auxiliary_insights") if isinstance(updated_facts.get("retrieval_clues"), dict) else [])
            or []
        )
        family_groups.append(
            {
                "family_ref_id": f_ref,
                "family_display_name": f_name,
                "extracted_facts_summary": updated_facts.get("summary_text", ""),
                "household_facts": _fg_facts,
                "survey_profile": _fg_survey,
                "auxiliary_insights": _fg_aux_insights,
                "advisories": _pension_advisories_from_clues(updated_facts.get("retrieval_clues")),
                "policy_count": len(eval_out["items"]),
                "items": eval_out["items"],
                "policy_leads": eval_out["policy_leads"],
                "pending_questions": eval_out["pending_questions"],
                "coverage_gaps": eval_out.get("coverage_gaps") or [],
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
        """把单户归因阶段状态与所用模型记录进管线轨迹，便于排查耗时与降级。"""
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
    # 历史会话默认持久化保存，不再在每次提问后按 TTL 自动删除旧会话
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
    """构造 SSE 流式响应：在独立数据库会话中执行处理函数，逐事件推送并处理客户端断开。"""
    from app.infrastructure.db.session import AsyncSessionLocal

    async def events():
        """SSE 生成器：消费队列事件并转为 event/data 文本帧，心跳保持连接。"""
        queue = asyncio.Queue()
        connected = True

        def emit(kind, data):
            """向 SSE 队列投递事件（客户端断开后静默忽略）。"""
            if connected:
                queue.put_nowait({"type": kind, "data": data})

        emitted_text = False

        def emit_text(chunk):
            """流式输出文本增量并记录是否已输出过正文。"""
            nonlocal emitted_text
            if chunk:
                emitted_text = True
                emit("text", chunk)

        async def run():
            """流式处理主体：执行处理函数，异常时输出错误事件并关闭会话。"""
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
async def stream_conversation_message(
    session_id: str,
    body: SendMessageRequest,
    db: AsyncSession = Depends(get_db),
    current_user: AuthPrincipal = Depends(require_user),
):
    """流式发送推荐消息（SSE），先校验会话归属权再启动异步匹配流。"""
    if isinstance(current_user, AuthPrincipal):
        await _get_owned_conversation(db, session_id, current_user)
    return _stream_ndjson(
        lambda db, progress, group_ready, emit_text: match_conversation_message(
            session_id, body, db, progress=progress, group_ready=group_ready,
            emit_text=emit_text,
        )
    )


@router.post(
    "/recommendations/batch",
    response_model=BatchRecommendationResponse,
    dependencies=[Depends(require_batch_caller)],
)
async def batch_recommendations_endpoint(
    body: BatchRecommendationRequest,
    db: AsyncSession = Depends(get_db),
):
    """批量推荐接口：需已登录用户令牌或局域网外部子系统 HMAC-SHA256 签名，返回逐户推荐结果与表格行。"""
    return await run_batch_recommendations(
        db,
        body,
        use_online_rerank=body.use_online_rerank,
        use_chat_extract=body.use_chat_extract,
        use_clause_verify=body.use_clause_verify,
        use_chat_attribution=body.use_chat_attribution,
    )


@router.post(
    "/recommendations/batch/stream",
    dependencies=[Depends(require_batch_caller)],
)
async def batch_recommendations_stream_endpoint(body: BatchRecommendationRequest):
    """按户实时流式推送批量匹配结果与进度（NDJSON），每完成一户即推送 `family` 事件。"""
    from app.infrastructure.db.session import AsyncSessionLocal

    async def events():
        """批量推荐 SSE 生成器：消费队列事件并转换为文本帧。"""
        queue: asyncio.Queue = asyncio.Queue()
        connected = True

        def emit(kind: str, data: Any) -> None:
            """向批量推荐 SSE 队列投递事件。"""
            if connected:
                queue.put_nowait({"type": kind, "data": data})

        async def run() -> None:
            """批量推荐流式处理主体：执行批量推荐，逐户推送进度与结果。"""
            try:
                async with AsyncSessionLocal() as db:
                    async def _on_family(res_obj, done: int, total: int) -> None:
                        """单户完成回调：推送该户的结果与进度。"""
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
    """智能体单轮处理：加载会话、调用 PolicyAdvisorAgent 并保存回答与结构化引用。"""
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
        surveys=body.surveys,
        family_resources=body.family_resources,
        auxiliary_data=body.auxiliary_data,
        data_tables=body.data_tables,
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
    current_user: AuthPrincipal = Depends(require_user),
):
    """智能体非流式消息接口，校验会话归属当前账号后执行多轮问答。"""
    await _get_owned_conversation(db, session_id, current_user)
    return await _run_agent_turn(session_id, body, db)


@router.post("/agent/conversations/{session_id}/messages/stream")
async def stream_agent_message(
    session_id: str,
    body: SendMessageRequest,
    db: AsyncSession = Depends(get_db),
    current_user: AuthPrincipal = Depends(require_user),
):
    """智能体流式消息接口（SSE），先校验会话归属权再推送流式回复。"""
    if isinstance(current_user, AuthPrincipal):
        await _get_owned_conversation(db, session_id, current_user)
    return _stream_ndjson(
        lambda db, progress, group_ready, emit_text: _run_agent_turn(
            session_id, body, db, progress=progress, group_ready=group_ready,
            emit_text=emit_text,
        )
    )


@router.get("/conversations/{session_id}/events")
async def stream_conversation_events(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: AuthPrincipal = Depends(require_user),
):
    """会话事件订阅接口（SSE），仅允许会话归属账号订阅实时匹配进度。"""
    await _get_owned_conversation(db, session_id, current_user)
    q: asyncio.Queue = asyncio.Queue()
    SSE_QUEUES.setdefault(session_id, []).append(q)

    async def event_generator():
        """会话事件生成器：先发送 connected 事件，再持续推送队列事件。"""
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


@router.get("/models", dependencies=[Depends(require_admin)])
async def list_model_profiles(db: AsyncSession = Depends(get_db)):
    """查询模型配置列表，返回各角色的可用配置与当前启用项（隐藏内部字段）。"""
    profiles = await ModelGateway.get_profiles(db)
    rows = (await db.execute(select(ModelProfile).order_by(ModelProfile.profile_id))).scalars().all()
    def public(p):
        """把模型配置转为对外结构，过滤以下划线开头的内部能力字段。"""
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


@router.post("/models/profiles", dependencies=[Depends(require_admin)])
async def save_model_option(body: ModelProfileUpdateRequest, db: AsyncSession = Depends(get_db)):
    """新增或更新单个模型配置项，校验地址与协议合法性。"""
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


@router.put("/models/profiles/{profile_id}/active", dependencies=[Depends(require_admin)])
async def activate_model_option(profile_id: str, db: AsyncSession = Depends(get_db)):
    """启用指定模型配置项（同角色内互斥）。"""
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
    """把指定角色的启用标记切换到目标配置项。"""
    rows = (await db.execute(select(ModelProfile).where(ModelProfile.role == profile.role))).scalars()
    for row in rows:
        row.capability_json = {**(row.capability_json or {}), "active": row.profile_id == profile.profile_id}


@router.delete("/models/profiles/{profile_id}", dependencies=[Depends(require_admin)])
async def delete_model_option(profile_id: str, db: AsyncSession = Depends(get_db)):
    """删除模型配置项（不具备启用能力的配置可直接删除）。"""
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
    """后台分批重建政策向量索引：先探活校验，再按小批 upsert 写入并逐批提交，防止大事务卡死。"""
    # on_conflict_do_update 是 PostgreSQL 方言专属，必须用 dialects 下的 insert，
    # 通用 sqlalchemy.insert 没有该方法。
    from sqlalchemy.dialects.postgresql import insert
    from app.domain.matching.retriever import HybridPolicyRetriever
    from app.infrastructure.db.session import AsyncSessionLocal

    try:
        async with MODEL_CONFIG_LOCK, POLICY_IMPORT_LOCK:
            # 1. 读取配置与全量文本块，并在清空旧索引前先执行一次探活校验
            async with AsyncSessionLocal() as db:
                profile = await db.get(ModelProfile, profile_id)
                if not profile or profile.role != "embedding":
                    raise ValueError("embedding profile not found")
                key = embedding_index_key(profile)
                chunk_rows = (
                    await db.execute(
                        select(PolicyChunk.chunk_id, PolicyChunk.content)
                        .order_by(PolicyChunk.chunk_id)
                    )
                ).all()
                total = len(chunk_rows)
                if total <= 0:
                    raise ValueError("empty policy catalog")
                embedding_rebuild_status.update(total=total, completed=0)

                probe_vecs = await asyncio.wait_for(
                    ModelGateway.embed_candidates(db, ["医疗救助 帮扶政策"], profile),
                    timeout=30.0,
                )
                if not probe_vecs or not probe_vecs[0] or sum(abs(v) for v in probe_vecs[0]) <= 1e-6:
                    raise ValueError("embedding probe verification failed")

                # 不再先删后建：改为逐批 upsert 原地覆盖（见下方写入处）。
                # 历史缺陷是「先 delete 全表再重建」，一旦中途超时/重启/模型抖动，
                # 索引会被留空且不可自愈。这里取消删除步骤，重建失败时旧向量仍然可用，
                # 不会出现“向量检索突然全失效”的空窗。

            # 2. 按 32 条调用嵌入模型，按 8 条小批 upsert 写入并每 32 条独立 commit，避免 asyncpg 单次超大载荷阻塞
            completed = 0
            embed_batch_size = 32
            db_sub_batch = 8
            for start in range(0, total, embed_batch_size):
                batch = chunk_rows[start : start + embed_batch_size]
                texts = [str(row.content or "")[:180] for row in batch]
                vectors = await asyncio.wait_for(
                    ModelGateway.embed_candidates(None, texts, profile),
                    timeout=45.0,
                )
                if vectors is None or len(vectors) != len(batch):
                    raise ValueError("embedding unavailable")

                payload_rows = [
                    {
                        "chunk_id": row.chunk_id,
                        "index_key": key,
                        # 保留 6 位小数可减少约 60% JSON 写入体积，余弦相似度误差 < 1e-6
                        "embedding": [round(float(v), 6) for v in vector],
                    }
                    for row, vector in zip(batch, vectors)
                ]
                # 主键为 chunk_id，用 upsert 原地覆盖：同 chunk 已有向量直接更新，
                # 无需先清空，避免重建中途失败导致索引被留空。
                upsert_stmt = insert(PolicySearchVector).on_conflict_do_update(
                    index_elements=[PolicySearchVector.chunk_id],
                    set_={
                        "index_key": insert(PolicySearchVector).excluded.index_key,
                        "embedding": insert(PolicySearchVector).excluded.embedding,
                    },
                )
                async with AsyncSessionLocal() as write_db:
                    for sub_start in range(0, len(payload_rows), db_sub_batch):
                        sub_rows = payload_rows[sub_start : sub_start + db_sub_batch]
                        await asyncio.wait_for(
                            write_db.execute(upsert_stmt.values(sub_rows)),
                            timeout=30.0,
                        )
                    await asyncio.wait_for(write_db.commit(), timeout=30.0)

                completed += len(batch)
                embedding_rebuild_status.update(completed=completed)

            # 3. 终验覆盖率并切换启用模型，同时刷新检索内存快照缓存
            async with AsyncSessionLocal() as final_db:
                indexed_count = (
                    await final_db.execute(
                        select(func.count()).select_from(PolicySearchVector).where(
                            PolicySearchVector.index_key == key
                        )
                    )
                ).scalar_one()
                if indexed_count < total:
                    raise RuntimeError("embedding index coverage incomplete")
                active_prof = await final_db.get(ModelProfile, profile_id)
                if active_prof is not None:
                    active_prof.model_name = profile.model_name
                    active_prof.status = "READY"
                    await select_active_model(final_db, active_prof)
                await final_db.commit()

            HybridPolicyRetriever.invalidate_cache()
        embedding_rebuild_status.update(state="completed", verified=True)
        logger.info("embedding.reindex_completed total=%d profile_id=%s", total, profile_id)
    except Exception as exc:
        logger.warning("embedding.reindex_failed error_type=%s detail=%s", type(exc).__name__, str(exc)[:160])
        embedding_rebuild_status.update(
            state="failed",
            verified=False,
            message="重建或索引自检失败，原模型保持不变，请检查服务地址与维数后重试。",
        )


@router.get("/models/embedding/reindex", dependencies=[Depends(require_admin)])
async def get_embedding_rebuild_status():
    """查询政策向量重建任务状态。"""
    return dict(embedding_rebuild_status)


@router.post("/models/embedding/reindex", status_code=202, dependencies=[Depends(require_admin)])
async def start_embedding_rebuild(
    profile_id: str = Form(...),
    confirmed: bool = Form(False),
    force: bool = Form(False),
    db: AsyncSession = Depends(get_db),
):
    """启动政策向量重建任务（需显式确认，已在运行时不重复启动）。"""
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


@router.put("/models", dependencies=[Depends(require_admin)])
async def update_model_profile(
    body: ModelProfileUpdateRequest,
    db: AsyncSession = Depends(get_db),
):
    """更新模型配置（兼容旧接口，仅允许 memory 角色走此入口）。"""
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


@router.post("/models/test", dependencies=[Depends(require_admin)])
async def test_model_connectivity(
    role: str = Form("chat"),
    profile_id: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
):
    """测试指定模型角色的连通性，返回在线/降级状态与耗时。"""
    ensure_model_config_available()
    profile = await db.get(ModelProfile, profile_id) if profile_id else None
    if profile_id and (not profile or profile.role != role):
        raise HTTPException(404, "模型配置不存在")
    res = await ModelGateway.test_profile_connection(db, role, profile)
    return res


# ---------------------------------------------------------------------------
# 外部数据源接入预留接口（只读，无副作用；本次不导入任何数据）
# ---------------------------------------------------------------------------

@router.get("/integrations/sources", dependencies=[Depends(require_user)])
async def list_integration_sources():
    """列出已注册的外部数据源及其字段模型摘要（不读取数据）。"""
    from app.infrastructure.adapters.registry import get_all_sources

    return {"sources": get_all_sources()}


@router.get("/integrations/households/schema", dependencies=[Depends(require_user)])
async def get_household_schema():
    """返回户表/成员表字段模型，供对接方自检。"""
    from app.infrastructure.adapters.hainan_csv_adapter import HainanCsvAdapter

    probe = HainanCsvAdapter().probe()
    return {
        "source_id": probe["source_id"],
        "status": probe["status"],
        "household_fields": probe["household_fields"],
        "member_fields": probe["member_fields"],
    }


@router.get("/integrations/medical/schema", dependencies=[Depends(require_user)])
async def get_medical_schema():
    """返回医院调查表字段模型（数据源尚未接入）。"""
    from app.infrastructure.adapters.hospital_adapter import HospitalAdapter

    probe = HospitalAdapter().probe()
    return {"source_id": probe["source_id"], "status": probe["status"], "fields": probe["fields"]}


