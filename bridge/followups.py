import re
from datetime import date, timedelta


_RELATIVE = {'今天': 0, '明天': 1, '后天': 2}
_STRICT_DATE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_DATE_LIKE = re.compile(
    r'^(?:'
    r'\d{4}[-/.]\d{1,2}[-/.]\d{1,2}'
    r'|\d{1,2}[-/.]\d{1,2}[-/.]\d{4}'
    r'|\d{8}'
    r'|\d{4}年\d{1,2}月\d{1,2}日?'
    r')'
)
_HINT = '日期格式错误，请使用 YYYY-MM-DD 格式的绝对日期'


def _is_date_like(word):
    return word.startswith(('今天', '明天', '后天')) or bool(_DATE_LIKE.match(word))


def parse_followup(text, today):
    text = (text or '').strip()
    if not text:
        raise ValueError('标题不能为空')

    parts = text.split(None, 1)
    first = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else ''

    due = ''
    if first in _RELATIVE:
        try:
            due = (today + timedelta(days=_RELATIVE[first])).isoformat()
        except OverflowError:
            raise ValueError('日期超出范围，请使用 YYYY-MM-DD 格式的绝对日期')
        title = rest
    elif _STRICT_DATE.match(first):
        try:
            due = date.fromisoformat(first).isoformat()
        except ValueError:
            raise ValueError(_HINT)
        title = rest
    elif _is_date_like(first):
        raise ValueError(_HINT)
    else:
        title = text

    if not title:
        raise ValueError('标题不能为空')
    if len(title) > 120:
        raise ValueError('标题不能超过 120 字')
    return due, title


def follow_lines(rows, today, limit=5):
    if limit <= 0:
        return []

    def sort_key(row):
        due = row['due']
        if not due:
            return 3, 0, row['id']
        day = date.fromisoformat(due)
        if day < today:
            return 0, day.toordinal(), row['id']
        if day == today:
            return 1, 0, row['id']
        return 2, day.toordinal(), row['id']

    result = []
    for row in sorted(rows, key=sort_key)[:limit]:
        due = row['due']
        if not due:
            when = '未定日期'
        else:
            day = date.fromisoformat(due)
            days = (today - day).days
            if days > 0:
                when = '逾期 %d 天' % days
            elif days == 0:
                when = '今天'
            else:
                when = due
        result.append('F%d · %s · %s' % (row['id'], when, row['title']))
    return result
