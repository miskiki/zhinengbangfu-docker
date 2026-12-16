"""政策文件删除安全性与性能回归测试：覆盖大批量分块清理、附件外键解绑、跨文件共享保护、向量重建冲突与缓存释放。"""

import asyncio
import sys
import tempfile
from pathlib import Path

import httpx
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.api.v1 import endpoints
from app.domain.matching.retriever import HybridPolicyRetriever
from app.infrastructure.db.models import (
    Base,
    PolicyCauseProfile,
    PolicyChunk,
    PolicyDocument,
    PolicyFile,
    PolicyImportJob,
    PolicyMeasure,
    PolicyMeasureSource,
    PolicyMeasureVersion,
    PolicyRuleVersion,
    PolicySearchVector,
    PolicySourceRef,
)
from app.infrastructure.db.session import SyncToAsyncSessionAdapter, get_db
from app.infrastructure.security.auth import AuthPrincipal, require_admin, require_user
from app.main import app


def _make_fk_sqlite_db():
    """构建开启 PRAGMA foreign_keys=ON 的内存 SQLite 测试库，严格校验外键约束。"""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_conn, _conn_record):
        """在每个 SQLite 连接上强制开启外键检查，模拟 PostgreSQL 外键约束行为。"""
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    return engine, factory


def test_delete_large_policy_file_cleans_all_tables_cache_and_disk():
    """验证删除含 1,250 条政策（含向量、语义画像、规则、文档、导入任务）的大文件时，分块纯 SQL 完整清理且释放缓存。"""
    async def scenario():
        engine, factory = _make_fk_sqlite_db()
        admin = AuthPrincipal(principal_type="user", user_id="U_ADMIN", username="admin", display_name="管理员", role="admin")

        with tempfile.TemporaryDirectory() as tmpdir:
            disk_file = Path(tmpdir) / "big_policy.xlsx"
            disk_file.write_bytes(b"fake-xlsx-content")

            async with SyncToAsyncSessionAdapter(factory()) as db:
                db.add(
                    PolicyFile(
                        file_id="PF_BIG_01",
                        sha256="sha_big_01",
                        name="大批量测试政策.xlsx",
                        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        object_key=str(disk_file),
                        size=17,
                        file_role="PRIMARY",
                    )
                )
                await db.flush()
                db.add(
                    PolicyDocument(
                        document_id="DOC_BIG_01",
                        file_id="PF_BIG_01",
                        title="测试文件",
                    )
                )
                db.add(
                    PolicyImportJob(
                        job_id="JOB_BIG_01",
                        file_id="PF_BIG_01",
                        step="PUBLISHED",
                        state="COMPLETED",
                        counts_json={"extracted_measures": 1250},
                    )
                )
                await db.flush()
                for idx in range(1250):
                    db.add(PolicyMeasure(measure_id=f"M_BIG_{idx:04d}", canonical_name=f"政策{idx}", category_1="产业帮扶"))
                await db.flush()
                for idx in range(1250):
                    db.add(PolicyMeasureVersion(version_id=f"V_BIG_{idx:04d}", measure_id=f"M_BIG_{idx:04d}", status="PUBLISHED"))
                    db.add(
                        PolicySourceRef(
                            source_ref_id=f"S_BIG_{idx:04d}",
                            file_id="PF_BIG_01",
                            locator_json={"row": idx},
                            natural_summary=f"第{idx}行",
                        )
                    )
                await db.flush()
                for idx in range(1250):
                    vid = f"V_BIG_{idx:04d}"
                    sid = f"S_BIG_{idx:04d}"
                    cid = f"C_BIG_{idx:04d}"
                    db.add(PolicyMeasureSource(version_id=vid, document_id="DOC_BIG_01", source_ref_id=sid))
                    db.add(
                        PolicyRuleVersion(
                            rule_version_id=f"R_BIG_{idx:04d}",
                            version_id=vid,
                            rule_json={"eligibility": {"all": []}},
                            status="APPROVED",
                        )
                    )
                    db.add(PolicyChunk(chunk_id=cid, version_id=vid, source_ref_id=sid, content=f"正文{idx}"))
                    db.add(
                        PolicyCauseProfile(
                            profile_id=f"CP_BIG_{idx:04d}",
                            policy_version_id=vid,
                            causes=["因病"],
                            profile_revision=1,
                        )
                    )
                await db.flush()
                for idx in range(1250):
                    db.add(PolicySearchVector(chunk_id=f"C_BIG_{idx:04d}", index_key="idx_test", embedding=[0.1, 0.2]))
                await db.commit()

            # 注入模拟缓存条目，验证删除后立即清空快照缓存
            HybridPolicyRetriever._SNAPSHOT_CACHE[("dummy_bind", "dummy_key")] = {"rows": [1, 2, 3]}

            async def override_get_db():
                async with SyncToAsyncSessionAdapter(factory()) as db:
                    yield db

            app.dependency_overrides[get_db] = override_get_db
            app.dependency_overrides[require_admin] = lambda: admin
            app.dependency_overrides[require_user] = lambda: admin
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    resp = await client.delete("/api/v1/policy-files/PF_BIG_01")
                    assert resp.status_code == 200
                    body = resp.json()
                    assert body["ok"] is True
                    assert body["deleted_file_id"] == "PF_BIG_01"
                    assert body["deleted_versions"] == 1250
                    assert body["deleted_measures"] == 1250

                    # 重复删除同一文件返回 404，不崩溃
                    resp2 = await client.delete("/api/v1/policy-files/PF_BIG_01")
                    assert resp2.status_code == 404
            finally:
                app.dependency_overrides.clear()

            assert len(HybridPolicyRetriever._SNAPSHOT_CACHE) == 0
            assert not disk_file.exists()

            async with SyncToAsyncSessionAdapter(factory()) as check_db:
                for model in (
                    PolicyFile,
                    PolicyDocument,
                    PolicySourceRef,
                    PolicyMeasure,
                    PolicyMeasureVersion,
                    PolicyMeasureSource,
                    PolicyRuleVersion,
                    PolicyChunk,
                    PolicySearchVector,
                    PolicyCauseProfile,
                    PolicyImportJob,
                ):
                    cnt = (await check_db.execute(select(func.count()).select_from(model))).scalar()
                    assert cnt == 0, f"{model.__tablename__} 仍有残留记录: {cnt}"
        engine.dispose()

    asyncio.run(scenario())


def test_delete_attachment_and_shared_measure_preserves_other_file_and_guards_reindex():
    """验证删除附件文件不触发外键崩溃、跨文件共享政策不被误删，以及向量重建中返回 409 保护。"""
    async def scenario():
        engine, factory = _make_fk_sqlite_db()
        admin = AuthPrincipal(principal_type="user", user_id="U_ADMIN", username="admin", display_name="管理员", role="admin")

        async with SyncToAsyncSessionAdapter(factory()) as db:
            db.add(PolicyFile(file_id="PF_MAIN", sha256="s1", name="主文件.xlsx", mime="application/octet-stream", object_key="", size=10, file_role="PRIMARY"))
            db.add(PolicyFile(file_id="PF_ATT", sha256="s2", name="附件.pdf", mime="application/pdf", object_key="", size=10, file_role="ATTACHMENT"))
            db.add(PolicyMeasure(measure_id="M_SHARED", canonical_name="跨文件共享政策", category_1="综合保障"))
            await db.flush()
            db.add(PolicyDocument(document_id="DOC_MAIN", file_id="PF_MAIN", attachment_file_id="PF_ATT", title="主公文"))
            db.add(PolicyMeasureVersion(version_id="V_SHARED", measure_id="M_SHARED", status="PUBLISHED"))
            db.add(PolicySourceRef(source_ref_id="SR_MAIN", file_id="PF_MAIN", locator_json={}, natural_summary="主来源"))
            db.add(PolicySourceRef(source_ref_id="SR_ATT", file_id="PF_ATT", locator_json={}, natural_summary="附件补充"))
            await db.flush()
            db.add(PolicyMeasureSource(version_id="V_SHARED", document_id="DOC_MAIN", source_ref_id="SR_MAIN"))
            db.add(PolicyMeasureSource(version_id="V_SHARED", document_id="DOC_MAIN", source_ref_id="SR_ATT"))
            await db.commit()

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[require_admin] = lambda: admin
        app.dependency_overrides[require_user] = lambda: admin
        prev_state = endpoints.embedding_rebuild_status.get("state")
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                # 向量重建运行中禁止删除，返回 409 提示
                endpoints.embedding_rebuild_status["state"] = "running"
                busy_resp = await client.delete("/api/v1/policy-files/PF_ATT")
                assert busy_resp.status_code == 409

                # 重建结束后删除附件文件：解绑 attachment_file_id，且共享的 M_SHARED / V_SHARED 完好保留
                endpoints.embedding_rebuild_status["state"] = "idle"
                ok_resp = await client.delete("/api/v1/policy-files/PF_ATT")
                assert ok_resp.status_code == 200
                assert ok_resp.json()["deleted_versions"] == 0
                assert ok_resp.json()["deleted_measures"] == 0
        finally:
            endpoints.embedding_rebuild_status["state"] = prev_state or "idle"
            app.dependency_overrides.clear()

        async with SyncToAsyncSessionAdapter(factory()) as check_db:
            doc = await check_db.get(PolicyDocument, "DOC_MAIN")
            assert doc is not None
            assert doc.attachment_file_id is None
            assert await check_db.get(PolicyMeasure, "M_SHARED") is not None
            assert await check_db.get(PolicyMeasureVersion, "V_SHARED") is not None
            assert await check_db.get(PolicyFile, "PF_ATT") is None
        engine.dispose()

    asyncio.run(scenario())


def test_ingest_multi_values_lossless_and_cleans_disk_on_error():
    """验证分块多行 VALUES 导入全量无损落库，且数据库写入失败时自动回滚并清理新建磁盘原件。"""
    import io
    from unittest.mock import patch
    import openpyxl

    async def scenario():
        engine, factory = _make_fk_sqlite_db()
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["年份", "政策名称", "政策一级分类", "政策二级分类", "政策三级分类", "政策适用范围", "补贴标准/元"])
        for idx in range(65):
            ws.append(["2026", f"分块测试政策{idx}", "产业帮扶", "种植业", "油茶种植", "泰和县", f"{idx + 1}00元"])
        buf = io.BytesIO()
        wb.save(buf)
        raw_xlsx = buf.getvalue()

        with tempfile.TemporaryDirectory() as tmpdir:
            storage_root = Path(tmpdir)
            with patch.object(endpoints.settings, "STORAGE_ROOT", storage_root):
                # 1. 正常导入 65 条（跨越 batch_size 分块边界），全部 7 张表均应无损入库
                async with SyncToAsyncSessionAdapter(factory()) as db:
                    res = await endpoints._ingest_single_file(
                        db,
                        raw_bytes=raw_xlsx,
                        file_name="分块入库测试.xlsx",
                        mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        max_rows_limit=1000,
                    )
                    assert res["counts"]["extracted_measures"] == 65
                    for model in (
                        PolicyDocument,
                        PolicyMeasure,
                        PolicySourceRef,
                        PolicyMeasureVersion,
                        PolicyMeasureSource,
                        PolicyRuleVersion,
                        PolicyChunk,
                    ):
                        cnt = (await db.execute(select(func.count()).select_from(model))).scalar()
                        assert cnt == 65, f"{model.__tablename__} 入库条数不一致: {cnt}"

                # 2. 模拟写入异常：应自动回滚并清理新建的磁盘原件，不遗留孤儿文件
                originals_before = set((storage_root / "originals").glob("*.xlsx"))
                async with SyncToAsyncSessionAdapter(factory()) as db:
                    with patch.object(db, "commit", side_effect=RuntimeError("simulated commit failure")):
                        try:
                            await endpoints._ingest_single_file(
                                db,
                                raw_bytes=raw_xlsx + b" ",
                                file_name="失败回滚测试.xlsx",
                                mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                                max_rows_limit=1000,
                            )
                            assert False, "应抛出模拟异常"
                        except RuntimeError:
                            pass
                originals_after = set((storage_root / "originals").glob("*.xlsx"))
                assert originals_after == originals_before
        engine.dispose()

    asyncio.run(scenario())
