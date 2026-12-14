#!/usr/bin/env python3
"""从临时库 aid_match_restore 恢复 271 条被删政策及其关联数据到当前库 aid_match_db。

背景：2026-12-11 按名称关键词删除了 271 条政策（触发数据库级联删除），
删除前已 pg_dump 备份到 aid_match_restore。本脚本按外键依赖顺序把这些数据插回，
并保留当前库已有数据（已审批状态）不变——采用 ON CONFLICT DO NOTHING。

用法：在项目根目录执行 backend/.venv/bin/python scripts/restore_deleted_policies.py
"""
import asyncio
import csv
import json
import sys
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

ROOT = Path(__file__).resolve().parent.parent
PWD = next(l.split("=", 1)[1].strip() for l in (ROOT / "deploy" / ".env").read_text().splitlines() if l.startswith("POSTGRES_PASSWORD="))
DSN = "postgresql+asyncpg://aid_admin:{}@127.0.0.1:5432/{}"
CUR = create_async_engine(DSN.format(PWD, "aid_match_db"))
REST = create_async_engine(DSN.format(PWD, "aid_match_restore"))

# 从清单读取 271 个 measure_id
ids = [r[0] for r in list(csv.reader(open(ROOT / "backend" / "storage" / "deleted_policies_list_20261211.csv", encoding="utf-8-sig")))[1:]]


async def fetch_all(conn, sql, params):
    res = await conn.execute(text(sql), params)
    return [dict(row._mapping) for row in res.fetchall()]


def insert_sql(table, rows):
    """生成带 ON CONFLICT DO NOTHING 的批量 INSERT（用 first row 的键）。"""
    if not rows:
        return None
    cols = list(rows[0].keys())
    col_list = ", ".join(f'"{c}"' for c in cols)
    params = ", ".join(f":{c}" for c in cols)
    return f'INSERT INTO {table} ({col_list}) VALUES ({params}) ON CONFLICT DO NOTHING', cols


async def main():
    async with REST.connect() as r, CUR.connect() as c:
        # 按 id 取出各表原始行
        measures = await fetch_all(r, "SELECT * FROM policy_measure WHERE measure_id = ANY(:ids)", {"ids": ids})
        versions = await fetch_all(r, "SELECT * FROM policy_measure_version WHERE measure_id = ANY(:ids)", {"ids": ids})
        ver_ids = [v["version_id"] for v in versions]

        srcs = await fetch_all(r, "SELECT * FROM policy_source_ref WHERE source_ref_id IN (SELECT source_ref_id FROM policy_measure_source WHERE version_id = ANY(:v))", {"v": ver_ids})
        docs = await fetch_all(r, "SELECT * FROM policy_document WHERE document_id IN (SELECT document_id FROM policy_measure_source WHERE version_id = ANY(:v) AND document_id IS NOT NULL)", {"v": ver_ids})
        pms = await fetch_all(r, "SELECT * FROM policy_measure_source WHERE version_id = ANY(:v)", {"v": ver_ids})
        rules = await fetch_all(r, "SELECT * FROM policy_rule_version WHERE version_id = ANY(:v)", {"v": ver_ids})
        chunks = await fetch_all(r, "SELECT * FROM policy_chunk WHERE version_id = ANY(:v)", {"v": ver_ids})
        chunk_ids = [ch["chunk_id"] for ch in chunks]
        vecs = await fetch_all(r, "SELECT * FROM policy_search_vector WHERE chunk_id = ANY(:v)", {"v": chunk_ids}) if chunk_ids else []
        causes = await fetch_all(r, "SELECT * FROM policy_cause_profile WHERE policy_version_id = ANY(:v)", {"v": ver_ids})

        # 按外键依赖顺序插入
        plan = [
            ("policy_document", docs),
            ("policy_source_ref", srcs),
            ("policy_measure", measures),
            ("policy_measure_version", versions),
            ("policy_measure_source", pms),
            ("policy_rule_version", rules),
            ("policy_chunk", chunks),
            ("policy_search_vector", vecs),
            ("policy_cause_profile", causes),
        ]
        total = 0
        for table, rows in plan:
            spec = insert_sql(table, rows)
            if not spec:
                print(f"  {table}: 0 行（跳过）")
                continue
            sql, cols = spec
            # asyncpg 不会自动序列化 dict/list 到 JSON 列，需手动 json.dumps
            def norm(v):
                if isinstance(v, (dict, list)):
                    return json.dumps(v, ensure_ascii=False)
                return v
            await c.execute(text(sql), [{col: norm(row[col]) for col in cols} for row in rows])
            print(f"  {table}: {len(rows)} 行")
            total += len(rows)
        await c.commit()
        print(f"\n插入总行数: {total}")

        # 验证
        n = (await c.execute(text("SELECT count(*) FROM policy_measure WHERE measure_id = ANY(:ids)"), {"ids": ids})).scalar()
        print(f"当前库已恢复政策: {n}/{len(ids)}")
    await CUR.dispose()
    await REST.dispose()


if __name__ == "__main__":
    asyncio.run(main())
