import csv
import sys
from pathlib import Path

import openpyxl
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.domain.policy.parser import HeterogeneousPolicyParser


def parse_table(path, table):
    if path.suffix == ".csv":
        with path.open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerows(table)
    else:
        workbook = openpyxl.Workbook()
        for row in table:
            workbook.active.append(row)
        workbook.save(path)
        workbook.close()
    return HeterogeneousPolicyParser.parse_file(file_path=path, file_name=path.name, file_id="test")


@pytest.mark.parametrize("extension", [".csv", ".xlsx"])
def test_import_uses_header_meaning_instead_of_column_order(tmp_path, extension):
    rows = [
        ["县级帮扶清单"],
        ["台账分组", "申领年龄", "补 助 金 额（元）", "帮扶项目", "说明",
         "救助对象", "覆盖地区", "申领资格", None],
        ["特困人员", "60岁以上", "200元", "生活补助", "低保对象另行统计",
         "低保对象", "莲花县", "按规定申请", "500元"],
        ["特困人员", "65岁以上", "300元", "生活补助（专项）", "适用对象与政策内容见文件",
         "低保对象", "莲花县", "按规定申请", "600元"],
    ]

    result = parse_table(tmp_path / f"original{extension}", rows)
    swapped = parse_table(tmp_path / f"reordered{extension}", [rows[0], *[row[::-1] for row in rows[1:]]])
    assert len(result["items"]) == len(swapped["items"]) == 2
    for original, reordered in zip(result["items"], swapped["items"]):
        assert original["measure"] == reordered["measure"]
        assert original["rule"]["eligibility"] == reordered["rule"]["eligibility"]
        assert original["rule"]["amount"] == reordered["rule"]["amount"]
        assert original["rule"]["approval_state"] == "PENDING_REVIEW"

    first = result["items"][0]
    assert first["source_ref"]["locator_json"]["row_number"] == 3
    assert first["version"]["target_groups_text"] == "低保对象"
    assert first["version"]["region_text"] == "莲花县"
    assert any(c["field"] == "person.age" for c in first["rule"]["eligibility"]["all"])
    assert "200" in first["rule"]["amount"]["display_text"]
    assert first["source_ref"]["raw_all_fields_json"]["列_9"] == "500元"


@pytest.mark.parametrize("extension", [".csv", ".xlsx"])
def test_import_reads_grouped_headers_and_infers_field_from_values(tmp_path, extension):
    rows = [
        ["县级帮扶清单"],
        ["政策", "", "补助", "核验项"],
        ["名称", "适用对象", "标准", "甲"],
        ["生活补助", "低保对象", "200元", "60岁以上"],
        ["名称", "适用对象", "标准", "甲"],
        ["专项生活补助", "特困人员", "300元", "65岁以上"],
    ]
    result = parse_table(tmp_path / f"grouped{extension}", rows)
    assert [item["measure"]["canonical_name"] for item in result["items"]] == ["生活补助", "专项生活补助"]
    assert [item["source_ref"]["locator_json"]["row_number"] for item in result["items"]] == [4, 6]
    mapping = {c["raw_header"]: c["canonical_key"] for c in result["field_mapping_report"]["business_columns"]}
    assert mapping["补助标准"] == "subsidy_standard"
    assert mapping["甲"] == "labor_age_range"
    assert all(
        any(c["field"] == "person.age" for c in item["rule"]["eligibility"]["all"])
        for item in result["items"]
    )
