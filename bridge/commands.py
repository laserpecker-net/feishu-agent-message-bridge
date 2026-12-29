"""精确命令表：**飞书里能对桥说的话，只有这张表里列出的那几个词**。

每个命令都像 Linux 命令一样有一条**中文 usage**（``用法`` 字段）：
``[]`` 是可选参数、``<>`` 是必填参数。说明书、GUIDE、终端 ``feishu-bridge commands``
全部从这一张表生成——**命令词只在这里定义一次**（主干是 ``COMMANDS``，旧写法在 ``aliases``）。

为什么是确定性字符串匹配（``match``）而不是让模型猜：命令与聊天的边界必须是一条直线。
「停一下」这类口语**不是命令**，只回一句引导语，绝不执行（2026-11-17 主人拍板）。

2026-12-02 圆桌（3 个视角）后改名，目的是"字面看得懂"：
``执行`` 拆成 ``批准``/``重试``（一词两义会串队列）、``记住：``→``记下``（冒号会吞掉自然说法）、
``撤回``→``忘掉``（与 IM"撤回消息"撞词）、``清单``→``记忆``（与任务清单混）、``help``→``帮助``。
**旧词全部保留为别名**（肌肉记忆/旧文档零成本），但判定逻辑只有这一份。
"""

import re

from . import hold

#: 提到某人时飞书塞进正文的占位符。
_MENTION = re.compile(r'@_user_\d+')

#: 句末标点容错：用户自然会打问号/感叹号（含全角）。只剥**一个**，不改变正文。
_SPEAKABLE_END = '。！!.？?～~'

#: 命令原文 → 一条命令的六件事。**键就是主人要逐字发的那个词**。
#:
#: ``usage`` 是中文版 Linux usage（命令 + 两个空格 + 占位符；``[]`` 可选、``<>`` 必填）；``what``/``when``/``example``
#: 是给说明书用的日常话；``aliases`` 是旧写法（只做**机械等价**：同一动作的旧词，
#: 不做语义近似——「停一下」「记一下」这类永远不算命令）。
COMMANDS = {
    '帮助': {
        'verb': 'help',
        'usage': '帮助',
        'what': '再看一遍这份说明书。',
        'when': '忘了某个命令怎么用，或者想确认我现在按什么规矩办事。',
        'example': '`帮助`',
        'aliases': ('help', 'HELP', '说明书'),
    },
    '状态': {
        'verb': 'status',
        'usage': '状态',
        'what': '报一下我在不在跑、有没有下班、哪几张卡等你批（带卡号）。',
        'when': '你不确定我是不是还活着，或者想不起来有几件事卡在你这里时。',
        'example': '`状态`',
        'aliases': (),
    },
    '批准': {
        'verb': 'approve',
        'usage': '批准  [任务卡片编号]',
        'what': '批准等你点头的卡，把它推到「开始干」；卡号就是 `状态` 里 `#` 后面那个数，不写 = 只有一张时直接批。',
        'when': '你收到卡片、看完觉得没问题，又不想打字回「做」时。',
        'example': '`批准`（只有一张）；`批准 12`（状态里 `#12` 那张）',
        'aliases': ('执行',),
    },
    '重试': {
        'verb': 'retry',
        'usage': '重试  [任务卡片编号]',
        'what': '把一张卡住的活再派一次；卡号同 `状态` 里的 `#N`，不写 = 只有一张时直接重试。',
        'when': '卡片上说"卡住了/要重试"，你把挡着的东西处理好之后。',
        'example': '`重试`（只有一张）；`重试 7`（状态里 `#7` 那张卡住的活）',
        'aliases': (),
    },
    '记下': {
        'verb': 'remember',
        'usage': '记下  <需要记忆的内容>',
        'what': '记一条长期规矩（尖括号里是内容，空格后面直接写）。',
        'when': '你希望我以后都按这个来，比如汇报口径、称呼、忌讳。',
        'example': '`记下 汇报先给结论`',
        'aliases': ('记住',),
    },
    '忘掉': {
        'verb': 'revert',
        'usage': '忘掉  [记忆条目名称]',
        'what': '忘掉最近记的一条；给了名称就忘掉那一条（历史留着不删）。',
        'when': '你发现我记错了，或者那条规矩不再适用。',
        'example': '`忘掉`（最近一条）；`忘掉 汇报先给结论`（按名称）',
        'aliases': ('撤回',),
    },
    '知识': {
        'verb': 'knowledge_list',
        'usage': '知识  [条数]',
        'what': '列出已经入库（公司共享库）的知识，带来源；默认最新 10 条，最多 50 条。',
        'when': '你想确认"这条到底进没进库"、或者看看最近都存了什么时。',
        'example': '`知识`（最新 10 条）；`知识 30`（最新 30 条）',
        'aliases': (),
    },
    '取消': {
        'verb': 'cancel',
        'usage': '取消  <任务卡片编号>',
        'what': '放弃一张卡：待批的不批了，卡住的也不再重试（历史留在那里，不删）。',
        'when': '这件事不做了、或者是你误发的；过期后它会自己作废，不必等。',
        'example': '`取消 12`',
        'aliases': (),
    },
    '进度': {
        'verb': 'progress',
        'usage': '进度  [任务卡片编号]',
        'what': '看一件事干到哪了：状态、最后一句回执、有没有在等你。不带卡号时列最近 5 张在干的活。',
        'when': '长活跑了一阵没动静，想确认它还在动而不是卡死时。',
        'example': '`进度`（最近在干的 5 张）；`进度 12`（只看 #12）',
        'aliases': (),
    },
    '记忆': {
        'verb': 'list',
        'usage': '记忆  [页码]',
        'what': '列出可引用条目和仅供参考的数量。',
        'when': '你想知道我到底记住了哪些规矩。',
        'example': '`记忆`',
        'aliases': ('清单',),
    },
    '上班': {
        'verb': 'release',
        'usage': '上班',
        'what': '恢复接待：重新开始收消息、回话。',
        'when': '你下班前发过「下班」，现在回来了。',
        'example': '`上班`',
        'aliases': (),
    },
    '下班': {
        'verb': 'hold',
        'usage': '下班',
        'what': '停止收消息、不再回话；这段时间群里的事我不补。',
        'when': '你要去开会、下班、休假，不想我在这期间插话时。',
        'example': '`下班`',
        'aliases': (),
    },
}

# 个人工作台也由同一张命令表派发。缺参数只显示用法，绝不猜记录号。
_DESK = (
    ('今日重点', '[页码]', '按优先级看需要你处理的事。', '每天开始工作时。', '今天有什么事', ('今天有什么事', '今天有什么事情需要我关注', '工作台')),
    ('查证', '关键词', '查本人 KM、经验和当前任务。受限资料只提示命中。', '核对出处。', '查证 对账', ()),
    ('复盘', '卡号', '看交付和验收记录'),
    ('跟进', '[日期] 事项', '建个人跟进项，不通知他人。', '等待外部结果时。', '跟进 明天 核对退款', ('帮我跟进',)),
    ('经验', '[编号]', '查私人经验、来源和反馈。', '查看或纠正可复用的方法。', '经验 E1', ('我的经验',)),
    ('经验清单', '[页码]', '翻看生效和待确认的经验'),
    ('验收', '卡号', '签收本轮结果'),
    ('办结退回', '卡号', '关闭已处理的退回意见，保留记录'),
    ('退回', '卡号 原因', '标注需修改，不会重新执行'),
    ('更新跟进', 'F编号 进展', '记录新进展'),
    ('完成跟进', 'F编号', '结束跟进'),
    ('记经验', '主题｜做法', '起草本机经验'),
    ('沉淀', '卡号 主题[｜做法]', '从任务提炼经验'),
    ('确认经验', 'E编号', '启用草稿'),
    ('纠正经验', 'E编号 新做法', '停用旧版并生成草稿'),
    ('停用经验', 'E编号', '停用做法或取消草稿'),
    ('经验反馈', 'E编号 有用或无用 [说明]', '评价复用效果'),
)
for _word, _usage, _what, *_extra in _DESK:
    _when, _example, _aliases = _extra or ('查看工作台或复盘后的下一步。', _word, ())
    COMMANDS[_word] = dict(verb='desk', usage=(_word + '  ' + _usage).rstrip(),
                           what=_what, when=_when, example=_example, aliases=_aliases)

#: 带**必填载荷**的命令前缀（载荷 = 空格/冒号后面的内容，不能为空）。
PREFIX_COMMANDS = ('记下', '记住')

#: 说明书里按这个顺序列命令：先高频，最后帮助（Linux 的 help 也放最后）。
ADVERTISED = ('状态', '批准', '重试', '取消', '进度', '记下', '忘掉', '记忆', '知识', '上班', '下班',
              *(row[0] for row in _DESK if len(row) > 3), '帮助')

#: 「批准」「重试」之外的旧写法里允许的作用域词（``执行 待批 2`` 这类向后兼容）。
_EXECUTE_SCOPES = ('待批', '批准', '卡', '卡住', 'blocked', '重试', '接着干')

#: 看得出在喊它、但不是精确命令的说法（只回引导语，绝不执行）。
#: 这里**不允许**出现任何"决定词"（做/不做/取消…）：那是审批答复，同词两义会因节流窗口产生两种结局。
NEAR_MISS = frozenset((
    'stop', 'pause', 'resume', 'on', 'off',
    '停一下', '停下', '暂停', '停', '继续', '恢复', '停下来',
    '下班了', '上班了', '下班吧', '上班吧', '下班了吗',
    '帮助一下', '说明', '怎么用', '状态呢', '状态如何', '现在什么状态',
    '记忆呢', '清单呢', '忘记', '忘掉一下', '撤回一下', '撤回刚才那条',
    '记一下', '记下一下', '记住一下', '记住了',
))


def _clean(text):
    """去掉 @ 占位符与首尾空白；句末只允许**一个**标点（含全角问号/感叹号）。"""
    value = _MENTION.sub('', text or '').strip()
    if value and value[-1] in _SPEAKABLE_END:
        value = value[:-1].strip()
    return value


def _alias_index():
    """旧写法 → 主词（``aliases`` 与主词都在同一张表里，不另起判定逻辑）。"""
    index = {}
    for word, entry in COMMANDS.items():
        for alias in entry.get('aliases') or ():
            index[alias] = word
    return index


def _remember_payload(value):
    """``记下 <内容>`` / ``记下<内容>`` / 旧 ``记住：<内容>`` → 内容（空则 None）。"""
    for word in PREFIX_COMMANDS:
        if not value.startswith(word):
            continue
        rest = value[len(word):]
        if rest.startswith((':', '：')):
            rest = rest[1:]
        rest = rest.strip()
        return rest or None
    return None


def _approval_payload(value, word):
    """``批准 2`` / ``批准`` / 旧 ``执行 待批 2`` → ``(动词, 参数)``。

    新词各有唯一宾语：``批准`` 只指待批卡、``重试`` 只指卡住的活（编号不会串队列）。
    旧 ``执行`` 保持原有兼容语义（待批优先），因为它只是别名、不参与广告。
    """
    rest = value[len(word):].strip()
    if word == '执行':
        if not rest:
            return ('execute', None)
        if rest.isdigit():
            return ('execute', rest)
    if not rest:
        return ('approve' if word == '批准' else 'retry', None)
    if rest.isdigit():
        return ('approve' if word == '批准' else 'retry', rest)
    head, _, tail = rest.partition(' ')
    head, tail = head.strip(), tail.strip()
    if head in _EXECUTE_SCOPES:
        if tail and not tail.isdigit():
            return None
        scope = '待批' if head in ('待批', '批准', '卡') else '卡住'
        return ('execute', '%s %s' % (scope, tail) if tail else scope)
    return None


def match(text):
    """是命令就返回 ``(动词, 参数)``，否则 ``None``。

    判定顺序（每一步都是确定性字符串比较）：
    1. 带必填载荷的 ``记下 …`` / ``记住：…``；
    2. ``批准`` / ``重试``（可带编号；旧 ``执行`` 另有一条向后兼容路径）；
    3. 主词或别名**逐字相等**（``状态`` / ``记忆`` / ``忘掉`` / ``清单`` / ``help`` …）。
    """
    value = _clean(text)
    if not value:
        return None
    head, _, tail = value.partition(' ')
    word = _alias_index().get(head, head)
    # 不带卡号的「复盘」仍走原先的教材复盘，避免抢走日常问句。
    if word == '复盘' and not re.fullmatch(r'#?[0-9]+', tail.strip()):
        return None
    if COMMANDS.get(word, {}).get('verb') == 'desk':
        # 自然问句只做整句匹配。保留经验正文和跟进内容末尾的标点。
        if not tail or word != '今日重点' or head == word:
            raw = _MENTION.sub('', text or '').strip().partition(' ')[2].strip()
            return 'desk', (word, raw if word in ('记经验', '沉淀', '纠正经验', '跟进',
                                                 '更新跟进', '退回', '经验反馈') else tail.strip())
    payload = _remember_payload(value)
    if payload is not None:
        return ('remember', payload)
    for word in ('批准', '重试'):
        if value == word or value.startswith(word + ' '):
            return _approval_payload(value, word)
    # 旧写法「执行 …」：只做**等价的向后兼容**，不再广告（新词见「批准」「重试」）。
    if value == '执行' or value.startswith('执行 '):
        return _approval_payload(value, '执行')
    # 「取消 <卡号>」：必填卡号；「进度 [卡号]」：可选。
    if value == '取消':
        return None
    if value.startswith('取消 '):
        rest = value[len('取消'):].strip()
        return ('cancel', rest) if rest.isdigit() else None
    if value == '进度':
        return ('progress', None)
    if value.startswith('进度 '):
        rest = value[len('进度'):].strip()
        return ('progress', rest) if rest.isdigit() else None
    if value.startswith('记忆 ') and value[3:].strip().isdecimal():
        return ('list', value[3:].strip())
    # 「知识 <条数>」：可选参数（不给就最新 10 条）。
    if value == '知识':
        return ('knowledge_list', None)
    if value.startswith('知识 '):
        rest = value[len('知识'):].strip()
        if rest.isdigit():
            return ('knowledge_list', rest)
        return None
    # 「忘掉 <名称>」：可选参数（LM 语义：给名称就按名称，不给就是最近一条）。
    for word in ('忘掉', '撤回'):
        if value == word:
            return ('revert', None)
        if value.startswith(word + ' '):
            name = value[len(word):].strip()
            return ('revert', name) if name else ('revert', None)
    lowered = value.lower()
    word = value if value in COMMANDS else _alias_index().get(value)
    if word is None:
        word = _alias_index().get(lowered) or (lowered if lowered in COMMANDS else None)
    if word is not None:
        entry = COMMANDS[word]
        if entry['verb'] == 'remember':
            # 「记住」不带内容 → 不算命令（否则"记住"两个字会吞掉一句闲聊）。
            return None
        return (entry['verb'], None)
    return None


def looks_like_command(text):
    """是不是"在喊它但不精确"。只用于回引导语；返回 True 不代表要执行任何东西。"""
    value = _clean(text)
    if not value:
        return False
    lowered = value.lower()
    if lowered in NEAR_MISS or value in NEAR_MISS:
        return True
    prefixes = ('下班', '上班', '状态', '记忆', '忘掉', '记下', '记住', '帮助', 'help', '执行',
                '批准', '重试', '清单', '撤回')
    for word in prefixes:
        if (value.startswith(word) or lowered.startswith(word)) and len(value) <= 24:
            return True
    return False


def guide():
    """不精确时的回答（终端与飞书同一份，**从 ADVERTISED 生成**）。"""
    words = []
    for word in ADVERTISED:
        words.append(COMMANDS[word]['usage'])
    return ('没听懂。命令要精确，一个字不差（用法：[]=可选，<>=必填）：\n'
            + ' / '.join(words)
            + '\n比如「批准 2」批第 2 张卡；记东西用「记下 汇报先给结论」')


#: 兼容旧名字（有些调用方/测试直接引用 GUIDE）。
GUIDE = guide()


def table_lines():
    """说明书里的命令表：每条命令**以 usage 开头**，再写做什么/什么时候用/示例。

    2026-12-02 改版（主人要求）：每个命令像 Linux 命令一样有一条中文 usage，
    ``[]`` 可选、``<>`` 必填；说明书、终端 ``feishu-bridge commands`` 都用这一份。
    """
    lines = []
    for word in ADVERTISED:
        entry = COMMANDS[word]
        lines.append('- ' + entry['usage'])
        lines.append('  做什么：' + entry['what'])
        lines.append('  什么时候用：' + entry['when'])
        lines.append('  示例：' + entry['example'])
    return lines
