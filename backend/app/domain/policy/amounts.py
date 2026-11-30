"""Render money separately from the denominator used by the policy."""

import re


def format_policy_amount(amount: dict) -> str:
    if amount.get("reviewed_display_text"):
        return str(amount["reviewed_display_text"])
    value = amount.get("standard_value")
    standard = "" if value is None else str(value).strip()
    if not standard or standard in ("None", "null", "-"):
        return str(amount.get("display_text") or "查阅政策原文")
    unit = str(amount.get("unit") or "").strip()
    cycle = str(amount.get("cycle") or "").strip()
    cap = str(amount.get("max_limit") or "").strip()

    display = standard
    if re.fullmatch(r"\d+(?:\.\d+)?", standard) and unit:
        unit = unit.replace("元/", "").replace("元／", "").strip()
        display = f"{standard}元" if unit == "元" or not unit else f"{standard}元/{unit}"
    if cycle and cycle not in ("无", "None", "null", "-") and len(display) <= 40 and cycle not in display and not (cycle == "年" and "学年" in display):
        display = f"{display}/{cycle}"
    if cap and cap not in ("None", "0", "-") and re.fullmatch(r"\d+(?:\.\d+)?", cap):
        display = f"{display}（最高限额 {cap} 元）"
    return display
