"""政策原始文件在线预览服务：支持 Excel（多工作表+分页+搜索+缓存）、CSV、TXT/MD、DOCX 与 PDF 预览。"""

from __future__ import annotations

from collections import OrderedDict
import csv
import math
from pathlib import Path
import threading
import xml.etree.ElementTree as ET
import zipfile
from typing import Any

import openpyxl

_WORKBOOK_CACHE_LOCK = threading.Lock()
_WORKBOOK_CACHE: OrderedDict[tuple[str, int, int], dict[str, Any]] = OrderedDict()
# 政策原件（如 4MB+ 的 Excel）首次解析成本高，扩大缓存上限避免多文件来回切换时反复解析。
_WORKBOOK_CACHE_MAX = 16


def _cell_to_text(value: Any) -> str:
    """将 Excel 单元格值统一转为紧凑可读字符串，避免 None/浮点尾零污染表格。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _detect_header_index(sample_rows: list[list[str]]) -> int:
    """从前若干行中自动识别表头行（跳过仅占 1 列的大标题行）。"""
    best_idx = 0
    best_non_empty = -1
    for idx, row in enumerate(sample_rows[:5]):
        non_empty = sum(1 for cell in row if cell)
        if non_empty >= 3:
            return idx
        if non_empty > best_non_empty:
            best_non_empty = non_empty
            best_idx = idx
    return best_idx


def _load_excel_workbook_cached(file_path: Path) -> dict[str, Any]:
    """解析并缓存 Excel 工作簿的所有工作表内容，加速分页、切表与关键词检索。"""
    stat = file_path.stat()
    cache_key = (str(file_path.resolve()), stat.st_mtime_ns, stat.st_size)
    with _WORKBOOK_CACHE_LOCK:
        cached = _WORKBOOK_CACHE.get(cache_key)
        if cached is not None:
            _WORKBOOK_CACHE.move_to_end(cache_key)
            return cached

    wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
    sheets_data: dict[str, dict[str, Any]] = {}
    sheet_summaries: list[dict[str, Any]] = []
    try:
        for sname in wb.sheetnames:
            ws = wb[sname]
            raw_rows: list[tuple[int, list[str]]] = []
            max_cols = 0
            for excel_row_num, row_tuple in enumerate(ws.iter_rows(values_only=True), start=1):
                cells = [_cell_to_text(v) for v in row_tuple]
                # 裁剪尾部连续空列，避免空格式列撑大横向滚动条
                while cells and cells[-1] == "":
                    cells.pop()
                if not any(cells):
                    continue
                if len(cells) > max_cols:
                    max_cols = len(cells)
                raw_rows.append((excel_row_num, cells))

            if not raw_rows:
                sheets_data[sname] = {"headers": [], "rows": []}
                sheet_summaries.append({"name": sname, "row_count": 0, "col_count": 0})
                continue

            header_pos = _detect_header_index([r[1] for r in raw_rows[:5]])
            header_cells = raw_rows[header_pos][1]
            col_count = max(max_cols, len(header_cells))
            headers = [
                header_cells[i] if i < len(header_cells) and header_cells[i] else f"列 {i + 1}"
                for i in range(col_count)
            ]
            data_rows: list[tuple[int, list[str], str]] = []
            for excel_row_num, cells in raw_rows[header_pos + 1 :]:
                padded = cells + [""] * (col_count - len(cells)) if len(cells) < col_count else cells[:col_count]
                search_blob = "\x1f".join(padded).lower()
                data_rows.append((excel_row_num, padded, search_blob))

            sheets_data[sname] = {"headers": headers, "rows": data_rows}
            sheet_summaries.append({"name": sname, "row_count": len(data_rows), "col_count": col_count})
    finally:
        wb.close()

    payload = {"sheets": sheet_summaries, "data": sheets_data}
    with _WORKBOOK_CACHE_LOCK:
        _WORKBOOK_CACHE[cache_key] = payload
        _WORKBOOK_CACHE.move_to_end(cache_key)
        while len(_WORKBOOK_CACHE) > _WORKBOOK_CACHE_MAX:
            _WORKBOOK_CACHE.popitem(last=False)
    return payload


def _decode_text_bytes(raw: bytes) -> str:
    """按 UTF-8 / UTF-8-SIG / GB18030 顺序安全解码文本文件字节。"""
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_docx_blocks(file_path: Path) -> list[str]:
    """无需额外第三方依赖，从 DOCX 的 word/document.xml 提取段落与表格行用于只读预览。"""
    blocks: list[str] = []
    with zipfile.ZipFile(file_path, "r") as zf:
        if "word/document.xml" not in zf.namelist():
            return blocks
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    for para in root.findall(".//w:p", ns):
        texts = [node.text for node in para.findall(".//w:t", ns) if node.text]
        line = "".join(texts).strip()
        if line:
            blocks.append(line)
    return blocks


def preview_policy_file(
    *,
    file_id: str,
    file_name: str,
    file_size: int,
    file_path: Path,
    sheet: str = "",
    q: str = "",
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    """根据原文件扩展名生成分页结构化预览数据（表格 / 文档段落 / PDF 内嵌链接）。"""
    ext = (Path(file_name).suffix or file_path.suffix or "").lower()
    kw = (q or "").strip().lower()
    page = max(1, int(page))
    page_size = max(10, min(200, int(page_size)))

    if ext in {".xlsx", ".xlsm"}:
        wb_data = _load_excel_workbook_cached(file_path)
        sheets = wb_data["sheets"]
        if not sheets:
            return {
                "preview_kind": "table",
                "file_id": file_id,
                "file_name": file_name,
                "file_size": file_size,
                "ext": ext,
                "sheets": [],
                "active_sheet": "",
                "headers": [],
                "rows": [],
                "total_rows": 0,
                "page": 1,
                "page_size": page_size,
                "total_pages": 1,
            }
        active_sheet = sheet if sheet in wb_data["data"] else sheets[0]["name"]
        sheet_obj = wb_data["data"][active_sheet]
        rows_all = sheet_obj["rows"]
        if kw:
            filtered = [r for r in rows_all if kw in r[2]]
        else:
            filtered = rows_all
        total_rows = len(filtered)
        total_pages = max(1, math.ceil(total_rows / page_size))
        page = min(page, total_pages)
        start = (page - 1) * page_size
        page_rows = [
            {"row_num": row_num, "cells": cells}
            for row_num, cells, _ in filtered[start : start + page_size]
        ]
        return {
            "preview_kind": "table",
            "file_id": file_id,
            "file_name": file_name,
            "file_size": file_size,
            "ext": ext,
            "sheets": sheets,
            "active_sheet": active_sheet,
            "headers": sheet_obj["headers"],
            "rows": page_rows,
            "total_rows": total_rows,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
        }

    if ext == ".csv":
        text = _decode_text_bytes(file_path.read_bytes())
        parsed = list(csv.reader(text.splitlines()))
        non_empty = [r for r in parsed if any(c.strip() for c in r)]
        headers = [c.strip() or f"列 {i + 1}" for i, c in enumerate(non_empty[0])] if non_empty else []
        col_count = len(headers)
        data_rows: list[tuple[int, list[str], str]] = []
        for idx, r in enumerate(non_empty[1:], start=2):
            cells = [c.strip() for c in r]
            padded = cells + [""] * (col_count - len(cells)) if len(cells) < col_count else cells[:col_count]
            data_rows.append((idx, padded, "\x1f".join(padded).lower()))
        filtered = [r for r in data_rows if not kw or kw in r[2]]
        total_rows = len(filtered)
        total_pages = max(1, math.ceil(total_rows / page_size))
        page = min(page, total_pages)
        start = (page - 1) * page_size
        return {
            "preview_kind": "table",
            "file_id": file_id,
            "file_name": file_name,
            "file_size": file_size,
            "ext": ext,
            "sheets": [{"name": "CSV 数据表", "row_count": len(data_rows), "col_count": col_count}],
            "active_sheet": "CSV 数据表",
            "headers": headers,
            "rows": [{"row_num": rn, "cells": cells} for rn, cells, _ in filtered[start : start + page_size]],
            "total_rows": total_rows,
            "page": page,
            "page_size": page_size,
            "total_pages": total_pages,
        }

    if ext == ".pdf":
        return {
            "preview_kind": "pdf",
            "file_id": file_id,
            "file_name": file_name,
            "file_size": file_size,
            "ext": ext,
            "inline_url": f"/api/v1/policy-files/{file_id}/download?inline=1",
        }

    if ext == ".docx":
        blocks_all = _extract_docx_blocks(file_path)
    else:
        text = _decode_text_bytes(file_path.read_bytes())
        blocks_all = [line for line in text.splitlines() if line.strip()]

    filtered_blocks = [
        {"index": idx, "text": b}
        for idx, b in enumerate(blocks_all, start=1)
        if not kw or kw in b.lower()
    ]
    total_blocks = len(filtered_blocks)
    total_pages = max(1, math.ceil(total_blocks / page_size))
    page = min(page, total_pages)
    start = (page - 1) * page_size
    return {
        "preview_kind": "text",
        "file_id": file_id,
        "file_name": file_name,
        "file_size": file_size,
        "ext": ext or ".txt",
        "blocks": filtered_blocks[start : start + page_size],
        "total_blocks": total_blocks,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }
