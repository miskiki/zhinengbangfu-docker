"""Export the same policy versions and conditions used by matching.

中文说明：把匹配实际使用的政策版本与执行条件导出为 Excel，导出结果与线上口径保持一致。
"""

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
    """汇总单个政策版本的质量问题、阻断项、原文片段与条件证据，供导出分表使用。"""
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
    """向工作表追加一行；字符串统一清洗非法字符并按 Excel 单元格上限截断。"""
    cells = []
    for value in values:
        if isinstance(value, str):
        # Excel 不允许控制字符且单元格最长 32767 字符，超限会直接导致文件损坏或写入失败。
            cell = WriteOnlyCell(sheet, value=ILLEGAL_CHARACTERS_RE.sub("", value)[:32767])
            # 显式标记为字符串，防止以“=”开头的政策文本被当成公式执行。
            cell.data_type = "s"
            cells.append(cell)
        else:
            cells.append(value)
    sheet.append(cells)


def export_policy_workbook(records, as_of) -> bytes:
    """导出政策工作簿字节流：可用政策、待核政策与执行条件出处三个分表。"""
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
    # 冻结前四列，方便在长表中横向滚动时始终看到措施/版本/规则/政策名称。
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
        # 发布状态、有效期、规则审批、可执行条件与原文定位任一缺失，都归入“待核政策”。
        if version.status != "PUBLISHED" or not policy_is_effective(version.valid_from, version.valid_to, as_of):
            issues.append("该版本未发布或不在有效期。")
        if not rule_version or rule_version.status != "APPROVED":
            issues.append("资格规则尚未审批。")
        # 仅有属地条件视为没有实质资格条件，说明规则尚未真正编译出来。
        if not any(term["field"] != "family.region" for term in preview["conditions"]):
            issues.append("规则缺少可执行的资格条件。")
        locator = (ref.locator_json or {}) if ref else {}
        # 缺少来源文件或行号即无法回溯原文，复核人员无法核验条款。
        if not locator.get("file_name") or not locator.get("row_number"):
            issues.append("缺少可追溯的原文件定位。")
        scope = version.workflow_spec or {}
        # 按是否存在问题分流到两个工作表，问题汇总写入“校核说明”列。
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
            # 一个条件可能匹配多个原文片段，逐条展开便于复核人员对照原文。
            candidates = condition["source_candidates"] or [None]
            for fragment in candidates:
                _append(terms, [
                    version.version_id, measure.canonical_name, condition["path"], condition["label"], condition["field"],
                    condition["operator"], json.dumps(condition["value"], ensure_ascii=False), ref.source_ref_id if ref else None,
                # 未定位到原文时仍输出一行并标注状态，提示该条件需要人工补充依据。
                    "、".join(fragment["sources"]) if fragment else None, fragment["text"] if fragment else None,
                    "候选原文" if fragment else "尚未自动定位",
                ])
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()
