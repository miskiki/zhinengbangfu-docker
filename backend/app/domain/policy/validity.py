"""Policy validity checks shared by candidate selection and review."""

from datetime import date, datetime, timedelta, timezone
import re


def policy_reference_date() -> date:
    return datetime.now(timezone(timedelta(hours=8))).date()


def _boundary(value, *, end=False):
    if value is None or str(value).strip() in ("", "-", "长期", "长期有效", "无", "不限", "未明确"):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    match = re.fullmatch(r"(\d{4})[-/年.](\d{1,2})[-/月.](\d{1,2})(?:日|[ T]00:00:00)?", text)
    if match:
        return date(*(int(part) for part in match.groups()))
    if re.fullmatch(r"\d{4}年?", text):
        return date(int(text[:4]), 12 if end else 1, 31 if end else 1)
    raise ValueError("Unrecognized policy date")


def policy_is_effective(valid_from, valid_to, as_of: date) -> bool:
    try:
        start, end = _boundary(valid_from), _boundary(valid_to, end=True)
    except ValueError:
        return False
    return (start is None or start <= as_of) and (end is None or as_of <= end)
