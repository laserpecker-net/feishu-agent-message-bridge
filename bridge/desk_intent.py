"""把工作台指令识别为 (op, value)；只分类，不执行任何动作。"""

import re

_DATE = r"(?:今天|明天|后天|下周[一二三四五六日天]|(?:周|星期|礼拜)[一二三四五六日天]|\d{4}-\d{2}-\d{2})"
_PERIOD = r"(?:凌晨|早上|早晨|上午|中午|下午|傍晚|晚上)"
_NUM = r"(?:\d{1,2}|[零〇一二两三四五六七八九十]{1,3})"
_MINUTE = r"(?:整|半|一刻|三刻|\d{1,2}\s*分|[零〇一二两三四五六七八九十]{1,3}\s*分)"
_WHEN_RE = re.compile(
    r"(" + _DATE + r")\s*(?:(?:(?:" + _PERIOD + r")\s*)?" + _NUM
    + r"\s*点(?:\s*" + _MINUTE + r")?|\d{1,2}:\d{2})"
)
_TIME_ONLY_RE = re.compile(
    r"(?:(?:" + _PERIOD + r")\s*" + _NUM + r"\s*点(?:\s*" + _MINUTE
    + r")?|\d{1,2}:\d{2})"
)
_STATUS = {"这件事进展如何", "现在到哪一步了", "这件事怎么样了", "进展如何", "查看进度",
           "进度", "查进度", "进展", "怎么样了", "到哪一步了", "现在什么情况", "下一步做什么", "现在进度如何"}
_NOTE_RE = re.compile(r"^备注\s*[：:]\s*(.+)$", re.S)
_ALIAS_RE = re.compile(r"^改名(?:为|成)\s*([^，,。；;！!？?\s]+)\s*[。.!！]?$")
_REMIND_RE = re.compile(r"提醒\s*(?:一下|下)?\s*我")
_NEG_REMIND_RE = re.compile(
    r"(?:不|别|勿|甭|没|未|无需|无须|不必|不用|不要|禁止|请勿|暂不|先不|先别|别再)"
    r"(?:(?:需要|需|用|要|必|得|再|先|有|必要)){0,2}\s*"
    r"提醒\s*(?:一下|下)?\s*我"
)
_COND_RE = re.compile(r"如果|要是|假如|倘若|一旦|万一|如若|若是|除非")
_UNCERTAIN_RE = re.compile(
    r"可能|也许|或许|大概|估计|好像|似乎|应该|要不要|是否|能否|能不能"
    r"|可不可以|需不需要|不确定|不一定|看情况|吗|好吗|行吗|可以吗|好不好"
)
_REPORTED_RE = re.compile(
    r"[\u4e00-\u9fff]{1,3}说(?=提醒|今天|明天|后天|下周|周[一二三四五六日天]|上午|下午|晚上|中午|早上|凌晨|傍晚|要|会|不|已经|自己|[，,：:])"
    r"|转述|转告|告诉|让我|叫你")
_ACTION_RE = re.compile(
    r"催|(?:发|发送|转发|推送|通知|联系|回复|@)(?:到|至|给|去)?\s*"
    r"(?:原群|群里|群聊|群|大家|同事|领导|客户|对方|他|她)"
    r"|(?:发|发送|转发|推送)(?:到|至|给|去)\s*(?!我)[\u4e00-\u9fff]{1,4}"
    r"|(?:发|发送|转发|推送)(?:一)?(?:条|个)?\s*(?:消息|通知)"
    r"|通过|批准|驳回|重派|转派|改派|取消|删除|清空|关闭|归档|移除|拉黑|指派|转交"
)
_DRAFT_RE = re.compile(
    r"(?:起草|草拟|撰写|写(?:一)?(?:份|个|条|封)?|拟(?:一)?(?:份|个)?|整理成|拟好)"
    r"[^。！？!?]{0,24}(?:回复|答复|回信|草稿)"
    r"|(?:回复|答复|回信|草稿)[^。！？!?]{0,8}(?:给我看|给我确认|供我确认)"
    r"|打(?:一)?(?:个|份)?\s*草稿"
)

def parse(text):
    """返回 (op, value)；op 只会是 status/watch/draft/note/alias/assist 或空串。"""
    if not isinstance(text, str):
        return ("", "")
    source = text.strip()
    if not source:
        return ("", "")
    matched = _NOTE_RE.match(source)
    if matched and matched.group(1).strip():
        return ("note", matched.group(1).strip())
    matched = _ALIAS_RE.match(source)
    if matched:
        return ("alias", matched.group(1).strip())
    if source.rstrip("？?。.!！ \t") in _STATUS:
        return ("status", "")
    if source.endswith(("?", "？")):
        return ("", "")
    if re.search(r"(?:不要|不用|不必|别|先不|无需|别再).{0,5}(?:起草|整理成|拟|写)", source):
        return ("", "")
    if _has_blocked(source):
        return ("", "")
    when = _find_watch(source)
    if when is not None:
        return ("watch", when)
    if (_DRAFT_RE.search(source) and not _COND_RE.search(source)
            and not _UNCERTAIN_RE.search(source) and not _REPORTED_RE.search(source)):
        return ("draft", source)
    if (re.match(r"^(?:请|麻烦)?(?:帮我|给我|为我|请你)(?:分析|整理|列|准备|生成|做|写|制定|设计)", source)
            and not re.search(r"如果|可能|要不要|转发|代发|发送|通知|联系|发布|审批|付款|转账|部署|上线|不要|不用|别", source)):
        return ("assist", source)
    return ("", "")

def _find_watch(text):
    if not _REMIND_RE.search(text):
        return None
    if _NEG_REMIND_RE.search(text) or _COND_RE.search(text):
        return None
    if _UNCERTAIN_RE.search(text) or _REPORTED_RE.search(text):
        return None
    for matched in re.finditer("提醒", text):
        if re.match(r"\s*(?:一下|下)?\s*我", text[matched.end():]) is None:
            return None
    matched = _WHEN_RE.search(text) or _TIME_ONLY_RE.search(text)
    return matched.group(0).strip() if matched else None

def _has_blocked(text):
    for matched in _ACTION_RE.finditer(text):
        if not _negated(text, matched.start()):
            return True
    return False

def _negated(text, position):
    prefix = text[max(0, position - 10):position]
    return re.search(
        r"(?:不要|不用|不必|无需|无须|禁止|请勿|别|甭|勿|不|暂不|先不|先别|别再)"
        r"[^，,。；;！!？?]{0,4}$",
        prefix,
    ) is not None
