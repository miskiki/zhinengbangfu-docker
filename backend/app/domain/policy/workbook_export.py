"""Export the same policy versions and conditions used by matching."""

import io
import json

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

from app.domain.policy.amounts import format_policy_amount
from app.domain.policy.qualification_rules import effective_matching_rule
from app.domain.policy.source_quality import describe_conditions, source_fragments, source_issues
from app.domain.policy.validity import policy_is_effective


def policy_quality_preview(measure, version, rule_version) -> dict:
    target, conditions, content = (version.target_groups_text or "", version.conditions_text or "", version.content_text or "")
    rule = effective_matching_rule(rule_version.rule_json if rule_version else {}, measure.canonical_name, version)
    fragments = source_fragments(target, conditions, content)
    return {
        "issues": source_issues(measure.canonical_name, target, conditions, content),
        "blocks_match": bool(rule.get("source_blockers")),
        "blockers": rule.get("source_blockers") or [],
        "review_evidence": rule.get("source_review_evidence") or "",
        "review_note": getattr(rule_version, "review_note", "") or "",
        "fragments": fragments,
        "conditions": describe_conditions(rule, fragments),
    }


def _append(sheet, values):
    cells = []
    for value in values:
        if isinstance(value, str):
            cell = WriteOnlyCell(sheet, value=ILLEGAL_CHARACTERS_RE.sub("", value)[:32767])
            cell.data_type = "s"
            cells.append(cell)
        else:
            cells.append(value)
    sheet.append(cells)


def export_policy_workbook(records, as_of) -> bytes:
    book = Workbook(write_only=True)
    readme = book.create_sheet("说明")
    available = book.create_sheet("可用政策")
    review = book.create_sheet("待核政策")
    terms = book.create_sheet("执行条件与出处")
    header = [
        "措施编号", "版本编号", "规则编号", "政策名称", "分类", "地区", "有效起", "有效止",
        "适用对象", "资格条件", "政策内容", "补贴标准", "办理流程", "实施部门",
        "文件依据", "来源文件", "工作表或段落", "行号或段号", "来源编号", "审核状态", "校核说明",
        "复核依据与建议", "审核备注",
    ]
    for sheet in (available, review, terms):
        sheet.freeze_panes = "E2"
    _append(available, header)
    _append(review, header)
    _append(terms, ["版本编号", "政策名称", "逻辑路径", "执行条件", "字段", "比较方式", "判定值",
                    "来源编号", "来源列", "候选原句", "证据状态"])
    _append(readme, ["用途", "首批重点政策提取结果。以导出当天的版本和审核记录为准。"])
    _append(readme, ["导出日期", as_of.isoformat()])
    _append(readme, ["可用政策", "已发布、有效、规则已审批，且通过本批自动来源校核。"])
    _append(readme, ["待核政策", "保留原表内容及具体缺项，供补齐正式依据和复核。"])
    _append(readme, ["原句说明", "候选原句由规则字段定位，需对照原文件核实其语义与适用版本。"])
    for measure, version, rule_version, ref, document in records:
        preview = policy_quality_preview(measure, version, rule_version)
        issues = list(dict.fromkeys([*preview["issues"], *preview["blockers"]]))
        if version.status != "PUBLISHED" or not policy_is_effective(version.valid_from, version.valid_to, as_of):
            issues.append("该版本未发布或不在有效期。")
        if not rule_version or rule_version.status != "APPROVED":
            issues.append("资格规则尚未审批。")
        if not any(term["field"] != "family.region" for term in preview["conditions"]):
            issues.append("规则缺少可执行的资格条件。")
        locator = (ref.locator_json or {}) if ref else {}
        if not locator.get("file_name") or not locator.get("row_number"):
            issues.append("缺少可追溯的原文件定位。")
        scope = version.workflow_spec or {}
        _append(review if issues else available, [
            measure.measure_id, version.version_id, rule_version.rule_version_id if rule_version else None,
            measure.canonical_name, measure.category_1, version.region_text, version.valid_from, version.valid_to,
            version.target_groups_text, version.conditions_text, version.content_text, format_policy_amount(version.amount_spec or {}),
            scope.get("application_workflow"), scope.get("implement_department"), document.title if document else None,
            locator.get("file_name"), locator.get("sheet"), locator.get("row_number"), ref.source_ref_id if ref else None,
            rule_version.status if rule_version else "PENDING_REVIEW", "；".join(issues),
            preview["review_evidence"], preview["review_note"],
        ])
        for condition in preview["conditions"]:
            candidates = condition["source_candidates"] or [None]
            for fragment in candidates:
                _append(terms, [
                    version.version_id, measure.canonical_name, condition["path"], condition["label"], condition["field"],
                    condition["operator"], json.dumps(condition["value"], ensure_ascii=False), ref.source_ref_id if ref else None,
                    "、".join(fragment["sources"]) if fragment else None, fragment["text"] if fragment else None,
                    "候选原文" if fragment else "尚未自动定位",
                ])
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()
