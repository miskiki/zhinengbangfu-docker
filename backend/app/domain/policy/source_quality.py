"""Conservative source checks and traceable fragments for policy review."""

import re
import unicodedata


def source_fragments(target: str, conditions: str, content: str) -> list[dict]:
    """Deduplicate only whole clauses; preserve their source columns and wording."""
    unique = {}
    for field, value in (("适用对象", target), ("资格条件", conditions), ("政策内容", content)):
        for clause in re.findall(r"[^。；;\n]+[。；;]?", value or ""):
            clause = clause.strip()
            key = re.sub(r"\s+", "", unicodedata.normalize("NFKC", clause)).rstrip("。;")
            if key:
                fragment = unique.setdefault(key, {"text": clause, "sources": []})
                if field not in fragment["sources"]:
                    fragment["sources"].append(field)
    return list(unique.values())


def priority_policy(title: str, category: str = "") -> bool:
    return category == "健康帮扶" or bool(re.search(r"医保|医疗保险|医疗救助|残疾|寄宿|职业技能鉴定", title))


def source_issues(title: str, target: str, conditions: str, content: str) -> list[str]:
    source = f"{target} {conditions} {content}"
    issues = []
    if "困难残疾人生活补贴" in title and not (
        re.search(r"低保|最低生活保障", source) and re.search(r"持证|残疾人?证", source)
    ):
        issues.append("原文摘录缺少困难认定或持证条件，请关联适用的正式条款。")
    if "职业技能鉴定补贴" in title and not re.search(r"初次.{0,14}(?:鉴定|认定)", source):
        issues.append("缺少初次鉴定条款；若正文为培训补贴，请校正措施名称与类型。")
    if not conditions.strip() or conditions.strip() in {"详见政策内容与主管部门核验条件", "符合条件", "按规定执行"}:
        issues.append("资格条件栏未给出可核验条件，请复核正文或补充依据。")
    return issues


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
    rows = []

    def walk(node: dict, path: str) -> None:
        field = node.get("field")
        if field:
            pattern = EVIDENCE_TERMS.get(field)
            candidates = [f for f in fragments if pattern and re.search(pattern, f["text"])]
            rows.append({
                "path": path, "field": field, "label": node.get("label") or field,
                "operator": node.get("op"), "value": {k: node[k] for k in ("value", "min", "max") if k in node},
                "source_candidates": candidates,
            })
        for op, label in (("all", "同时满足"), ("any", "满足任一")):
            for n, child in enumerate(node.get(op) or [], 1):
                walk(child, f"{path} / {label}[{n}]")
        if node.get("not"):
            walk(node["not"], f"{path} / 否定")

    for group, label in (("eligibility", "资格"), ("exclusions", "排除")):
        if rule.get(group):
            walk(rule[group], label)
    return rows
