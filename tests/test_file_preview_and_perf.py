"""政策原始文件在线预览（Excel 多表/分页/搜索、CSV、TXT、DOCX、PDF）单元测试。"""

from __future__ import annotations

import sys
from pathlib import Path

import openpyxl

BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.domain.policy.file_preview import preview_policy_file  # noqa: E402


def test_excel_multisheet_preview_search_and_pagination(tmp_path: Path):
    """Excel 原件预览支持自动跳过标题行、多工作表切换、关键词筛选与分页。"""
    xlsx_path = tmp_path / "sample.xlsx"
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "政策汇总"
    ws1.append(["市县政策汇总大标题"])
    ws1.append(["年份", "政策所属行政区域", "政策名称", "补贴标准"])
    ws1.append(["2026", "莲花县", "雨露计划补助", "3000元/年"])
    ws1.append(["2026", "万安县", "就业技能培训补贴", "1200-5000元"])
    ws1.append(["2026", "乐安县", "医疗救助补贴", "按比例报销"])

    ws2 = wb.create_sheet("说明")
    ws2.append(["项目", "说明"])
    ws2.append(["来源", "原始政策汇编"])
    wb.save(xlsx_path)

    res = preview_policy_file(
        file_id="F_TEST",
        file_name="sample.xlsx",
        file_size=xlsx_path.stat().st_size,
        file_path=xlsx_path,
        page=1,
        page_size=10,
    )
    assert res["preview_kind"] == "table"
    assert res["active_sheet"] == "政策汇总"
    assert len(res["sheets"]) == 2
    assert res["headers"] == ["年份", "政策所属行政区域", "政策名称", "补贴标准"]
    assert res["total_rows"] == 3
    assert res["rows"][0]["cells"][2] == "雨露计划补助"

    # 关键词过滤
    filtered = preview_policy_file(
        file_id="F_TEST",
        file_name="sample.xlsx",
        file_size=xlsx_path.stat().st_size,
        file_path=xlsx_path,
        q="万安县",
    )
    assert filtered["total_rows"] == 1
    assert filtered["rows"][0]["cells"][1] == "万安县"

    # 切换工作表
    sheet2 = preview_policy_file(
        file_id="F_TEST",
        file_name="sample.xlsx",
        file_size=xlsx_path.stat().st_size,
        file_path=xlsx_path,
        sheet="说明",
    )
    assert sheet2["active_sheet"] == "说明"
    assert sheet2["total_rows"] == 1


def test_csv_txt_and_pdf_preview(tmp_path: Path):
    """CSV、TXT 与 PDF 均能按对应预览模式返回结构化数据或内联地址。"""
    csv_path = tmp_path / "policies.csv"
    csv_path.write_text("地区,名称\n南昌市,低保补助\n九江市,特困供养\n", encoding="utf-8")
    res_csv = preview_policy_file(
        file_id="F_CSV",
        file_name="policies.csv",
        file_size=csv_path.stat().st_size,
        file_path=csv_path,
    )
    assert res_csv["preview_kind"] == "table"
    assert res_csv["total_rows"] == 2

    txt_path = tmp_path / "note.txt"
    txt_path.write_text("第一条：防止返贫监测对象医疗救助\n第二条：雨露计划职业教育补助\n", encoding="utf-8")
    res_txt = preview_policy_file(
        file_id="F_TXT",
        file_name="note.txt",
        file_size=txt_path.stat().st_size,
        file_path=txt_path,
        q="雨露",
    )
    assert res_txt["preview_kind"] == "text"
    assert res_txt["total_blocks"] == 1

    pdf_path = tmp_path / "doc.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n")
    res_pdf = preview_policy_file(
        file_id="F_PDF",
        file_name="doc.pdf",
        file_size=pdf_path.stat().st_size,
        file_path=pdf_path,
    )
    assert res_pdf["preview_kind"] == "pdf"
    assert res_pdf["inline_url"] == "/api/v1/policy-files/F_PDF/download?inline=1"
