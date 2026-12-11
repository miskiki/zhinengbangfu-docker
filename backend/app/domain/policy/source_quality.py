"""Conservative source checks and traceable fragments for policy review.

中文说明：提供政策原文的保守校核与可追溯片段抽取，供规则编译、导出复核共用。
宁可多报“待核”也不放过缺项，所有片段都保留来源列，便于经办人回查原文。
"""

import re
import unicodedata


def source_fragments(target: str, conditions: str, content: str) -> list[dict]:
    """Deduplicate only whole clauses; preserve their source columns and wording.
    说明：按句号、分号、换行切句并保留原句措辞；同一句子出现在多个来源列时合并为一条片段。
    """
    unique = {}
    for field, value in (("适用对象", target), ("资格条件", conditions), ("政策内容", content)):
        for clause in re.findall(r"[^。；;\n]+[。；;]?", value or ""):
            clause = clause.strip()
            key = re.sub(r"\s+", "", unicodedata.normalize("NFKC", clause)).rstrip("。;")
            if key:
                # 去重键先做 NFKC 归一化并去掉空白与句末标点，避免仅标点差异的句子被重复收录。
                fragment = unique.setdefault(key, {"text": clause, "sources": []})
                if field not in fragment["sources"]:
                    fragment["sources"].append(field)
    return list(unique.values())


def priority_policy(title: str, category: str = "") -> bool:
    """判断该政策是否属于需优先复核的高风险类别（健康帮扶或标题含医保、残疾等关键词）。"""
    return category == "健康帮扶" or bool(re.search(r"医保|医疗保险|医疗救助|残疾|寄宿|职业技能鉴定", title))


def source_issues(title: str, target: str, conditions: str, content: str) -> list[str]:
    """列出原文摘录的缺项问题；仅在关键条件确实缺失时返回提示，供人工复核。"""
    source = f"{target} {conditions} {content}"
    issues = []
    if "困难残疾人生活补贴" in title and not (
        re.search(r"低保|最低生活保障", source) and re.search(r"持证|残疾人?证", source)
    ):
        issues.append("原文摘录缺少困难认定或持证条件，请关联适用的正式条款。")
    if "职业技能鉴定补贴" in title and not re.search(r"初次.{0,14}(?:鉴定|认定)", source):
        issues.append("缺少初次鉴定条款；若正文为培训补贴，请校正措施名称与类型。")
    # 资格条件为空或只写“符合条件”“按规定执行”等套话时，视为来源不可核验。
    if not conditions.strip() or conditions.strip() in {"详见政策内容与主管部门核验条件", "符合条件", "按规定执行"}:
        issues.append("资格条件栏未给出可核验条件，请复核正文或补充依据。")
    return issues


# 字段到原文证据正则的映射：导出复核时用它判断某条件能否在原句中定位到依据。
EVIDENCE_TERMS = {
    "person.receives_dibao": r"低保|最低生活保障",
    "person.disability_certified": r"持证|残疾人?证",
    "person.health_status": r"残疾|患病|健康状况",
    "person.boarding": r"寄宿|走读",
    "person.is_student": r"在校|就读|在籍",
    "person.education_stage": r"义务教育|小学|初中|高中|中职|高职",
    "person.employee_medicare": r"职工(?:基本)?(?:医保|医疗保险)",
    "person.resident_medicare": r"居民(?:基本)?(?:医保|医疗保险)",
    "person.skill_subsidy_audience": r"五类人员|脱贫劳动力|农村转移就业",
    "person.first_skill_assessment": r"初次.{0,14}(?:鉴定|认定)",
    "person.skill_assessment_certificate": r"证书",
    "person.vocational_student": r"职业院校",
    "person.preemployment_training": r"劳动预备制",
}


def describe_conditions(rule: dict, fragments: list[dict]) -> list[dict]:
    """把规则条件树展开为可导出的行列表，并为每个字段匹配原文候选片段。"""
    rows = []

    def walk(node: dict, path: str) -> None:
        """递归遍历单个条件节点，按 path 记录其在 all/any/not 结构中的位置。"""
        field = node.get("field")
        if field:
            pattern = EVIDENCE_TERMS.get(field)
            # 只有配置了证据正则且原句命中时才作为候选出处，避免给出无关原文误导复核。
            candidates = [f for f in fragments if pattern and re.search(pattern, f["text"])]
            rows.append({
                "path": path, "field": field, "label": node.get("label") or field,
                "operator": node.get("op"), "value": {k: node[k] for k in ("value", "min", "max") if k in node},
                "source_candidates": candidates,
            })
        # 递归展开“同时满足/满足任一”分组，路径用于在导出表中定位条件层级。
        for op, label in (("all", "同时满足"), ("any", "满足任一")):
            for n, child in enumerate(node.get(op) or [], 1):
                walk(child, f"{path} / {label}[{n}]")
        if node.get("not"):
            walk(node["not"], f"{path} / 否定")

    for group, label in (("eligibility", "资格"), ("exclusions", "排除")):
        if rule.get(group):
            walk(rule[group], label)
    return rows
