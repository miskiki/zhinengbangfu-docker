"""Render money separately from the denominator used by the policy.

中文说明：把金额标准与单位、周期、最高限额分开渲染，避免金额和分母（如按年、按亩）混淆。
"""

import re


def format_policy_amount(amount: dict) -> str:
    """把政策金额字典渲染为中文展示文本。

    输入为含 standard_value/unit/cycle/max_limit/display_text 等键的字典，输出展示字符串；
    优先返回已校订文案，金额缺失时回退到原文提示，避免展示空值或占位符。
    """
    # 已人工校订的展示文案优先级最高，直接返回，避免后续规则再次拼接
    if amount.get("reviewed_display_text"):
        return str(amount["reviewed_display_text"])
    value = amount.get("standard_value")
    standard = "" if value is None else str(value).strip()
    # 标准值为空或只是占位符时回退到原始展示文案，避免前端出现 None 之类的脏数据
    if not standard or standard in ("None", "null", "-"):
        return str(amount.get("display_text") or "查阅政策原文")
    unit = str(amount.get("unit") or "").strip()
    cycle = str(amount.get("cycle") or "").strip()
    cap = str(amount.get("max_limit") or "").strip()

    display = standard
    # 仅当标准值是纯数字时才拼接“元/单位”，防止“按亩补助”等文字被重复加单位
    if re.fullmatch(r"\d+(?:\.\d+)?", standard) and unit:
        unit = unit.replace("元/", "").replace("元／", "").strip()
        display = f"{standard}元" if unit == "元" or not unit else f"{standard}元/{unit}"
    # 周期仅在展示文本不太长且尚未包含时追加；“学年”与“年”要区分，避免拼出重复周期
    if cycle and cycle not in ("无", "None", "null", "-") and len(display) <= 40 and cycle not in display and not (cycle == "年" and "学年" in display):
        display = f"{display}/{cycle}"
    # 最高限额仅在为纯数字时追加，避免把 None、0 或文字描述当成限额展示
    if cap and cap not in ("None", "0", "-") and re.fullmatch(r"\d+(?:\.\d+)?", cap):
        display = f"{display}（最高限额 {cap} 元）"
    return display
