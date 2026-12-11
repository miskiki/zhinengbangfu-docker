"""Policy validity checks shared by candidate selection and review.

中文说明：候选筛选与复核共用的政策有效期判断工具。
"""

from datetime import date, datetime, timedelta, timezone
import re


def policy_reference_date() -> date:
    """返回政策判断所用的“今天”（北京时间）。

    固定使用 UTC+8，避免服务器时区不同导致跨日边界判定不一致。
    """
    return datetime.now(timezone(timedelta(hours=8))).date()


def _boundary(value, *, end=False):
    """把政策起止日期解析为 date；无法识别时抛 ValueError。

    输入支持 datetime/date、常见中文或数字日期文本以及“长期有效”等空值标记；
    end=True 表示作为截止日期解析，此时只有年份的文本取该年 12 月 31 日。
    """
    # 空值及“长期/不限”等约定俗成的表述视为不设边界，交由调用方按“无限期”处理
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
    # 只给年份时按区间处理：起始取 1 月 1 日，截止取 12 月 31 日，避免把整年误判为无效
    if re.fullmatch(r"\d{4}年?", text):
        return date(int(text[:4]), 12 if end else 1, 31 if end else 1)
    raise ValueError("Unrecognized policy date")


def policy_is_effective(valid_from, valid_to, as_of: date) -> bool:
    """判断政策在 as_of 当天是否处于有效期内。

    valid_from/valid_to 可为空表示不限；任一日期格式无法识别时保守返回 False。
    """
    try:
        start, end = _boundary(valid_from), _boundary(valid_to, end=True)
    except ValueError:
        # 日期无法解析时按“不可确认有效”处理，宁可漏选也不误用过期政策
        return False
    return (start is None or start <= as_of) and (end is None or as_of <= end)
