"""严格解析本地日期时间短语，返回 Unix 时间戳。"""

import re
from datetime import datetime, timedelta

_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}
_CN_DIGIT = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}

_PERIOD = r"(?:凌晨|早上|早晨|上午|中午|下午|傍晚|晚上)"
_NUM = r"(?:\d{1,2}|[零〇一二两三四五六七八九十]{1,3})"
_MINUTE = r"(?:整|半|一刻|三刻|\d{1,2}\s*分|[零〇一二两三四五六七八九十]{1,3}\s*分)"
_CLOCK = (
    r"(?:"
    + _PERIOD
    + r"\s*"
    + _NUM
    + r"\s*点(?:\s*"
    + _MINUTE
    + r")?"
    + r"|(?:[01]?\d|2[0-3]):[0-5]\d"
    + r")"
)
_DATE = (
    r"(?:今天|明天|后天|下周[一二三四五六日天]"
    r"|(?:周|星期|礼拜)[一二三四五六日天]|\d{4}-\d{2}-\d{2})"
)

_FULL_RE = re.compile(r"\s*(" + _DATE + r")\s*(?:" + _CLOCK + r")?\s*")
_TIME_ONLY_RE = re.compile(r"\s*" + _CLOCK + r"\s*")
_BARE_HOUR_RE = re.compile(r"\s*" + _DATE + r"\s*" + _NUM + r"\s*点\s*(?:" + _MINUTE + r")?\s*")
_ISO_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
_T24_RE = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")
_HM_RE = re.compile(r"(" + _PERIOD + r")\s*(" + _NUM + r")\s*点\s*(.*)")


def parse_due(when: str, now: float) -> float:
    """把严格本地时间短语转换为 Unix 时间戳；无法确定时抛出 ValueError。"""
    if not isinstance(when, str):
        raise ValueError("时间必须是字符串")
    text = when.strip()
    if not text:
        raise ValueError("时间不能为空")

    matched = _FULL_RE.fullmatch(text)
    if matched is None:
        if _TIME_ONLY_RE.fullmatch(text):
            raise ValueError("缺少日期：请给出今天、明天、后天、周几或具体日期")
        if _BARE_HOUR_RE.fullmatch(text):
            raise ValueError("时间不明确：请注明上午或下午，或改用 HH:MM 24小时制")
        raise ValueError("无法识别或含多余内容的时间：%s" % text)

    date_text = matched.group(1)
    clock_text = text[matched.end(1) :].strip()
    hour, minute = _parse_clock(clock_text) if clock_text else (9, 0)

    now_dt = datetime.fromtimestamp(now)
    today = now_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    day = _parse_date(date_text, today)
    target = day.replace(hour=hour, minute=minute)

    delta = (target - now_dt).total_seconds()
    if delta < 0:
        if not clock_text and target.date() == today.date():
            raise ValueError("今天默认09:00已过，请说明具体时间")
        raise ValueError("时间已过去：%s" % text)
    if (target.date() - now_dt.date()).days > 366:
        raise ValueError("时间超过366天：%s" % text)
    return target.timestamp()


def _parse_date(text: str, today: datetime) -> datetime:
    if text == "今天":
        return today
    if text == "明天":
        return today + timedelta(days=1)
    if text == "后天":
        return today + timedelta(days=2)
    if text.startswith("下周"):
        week_start = today - timedelta(days=today.weekday())
        return week_start + timedelta(days=7 + _WEEKDAY[text[2]])
    if text[0] in "周星期礼":
        week_start = today - timedelta(days=today.weekday())
        return week_start + timedelta(days=_WEEKDAY[text[-1]])
    matched = _ISO_RE.fullmatch(text)
    if matched is None:
        raise ValueError("日期无法识别：%s" % text)
    try:
        return datetime(int(matched.group(1)), int(matched.group(2)), int(matched.group(3)))
    except ValueError:
        raise ValueError("日期无效：%s" % text) from None


def _parse_clock(text: str):
    matched = _T24_RE.fullmatch(text)
    if matched is not None:
        return int(matched.group(1)), int(matched.group(2))
    matched = _HM_RE.fullmatch(text)
    if matched is None:
        raise ValueError("时刻无法识别：%s" % text)
    return (
        _to_24h(matched.group(1), _cn_number(matched.group(2)), text),
        _parse_minute(matched.group(3)),
    )


def _to_24h(period: str, hour: int, source: str) -> int:
    if not 1 <= hour <= 12:
        raise ValueError("小时无效：%s" % source)
    if period == "凌晨" and 1 <= hour <= 5:
        return hour
    if period in ("早上", "早晨", "上午") and 1 <= hour <= 11:
        return hour
    if period == "中午" and hour == 12:
        return 12
    if period == "下午" and 1 <= hour <= 11:
        return hour + 12
    if period == "傍晚" and 5 <= hour <= 7:
        return hour + 12
    if period == "晚上" and 6 <= hour <= 11:
        return hour + 12
    raise ValueError("时段与小时不匹配或存在歧义：%s" % source)


def _parse_minute(text: str) -> int:
    text = text.strip()
    if text in ("", "整"):
        return 0
    if text == "半":
        return 30
    if text == "一刻":
        return 15
    if text == "三刻":
        return 45
    if text.endswith("分"):
        text = text[:-1].strip()
    value = _cn_number(text)
    if not 0 <= value <= 59:
        raise ValueError("分钟无效：%s" % text)
    return value


def _cn_number(text: str) -> int:
    if text.isascii() and text.isdigit():
        return int(text)
    if len(text) == 2 and text[0] in "零〇":
        return _CN_DIGIT.get(text[1], -1)
    if "十" in text:
        left, _, right = text.partition("十")
        if len(left) > 1 or len(right) > 1:
            return -1
        if left:
            tens = _CN_DIGIT.get(left)
            if not tens:
                return -1
        else:
            tens = 1
        if right:
            if right in "零〇":
                return -1
            ones = _CN_DIGIT.get(right)
            if ones is None:
                return -1
        else:
            ones = 0
        return tens * 10 + ones
    if len(text) == 1:
        return _CN_DIGIT.get(text, -1)
    return -1
