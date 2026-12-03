"""能力快照：这台机器**现在到底能不能做某件事**，带状态、原因和**做不了时怎么办**（借 dsh-im）。

为什么要有这一层：能力判断以前散在每处调用前自己拼条件——教学私聊自己比 `user_scopes()`、
上传文件没有实现但也没人明确说"不支持"、`doctor` 只能从"某条链路超时"反推权限缺失。
散着写的结果是同一条事实有三个说法，缺权限时的报错出现在最晚、最难观察的地方。

四条规矩（照抄 dsh-im 的语义，改成本仓的规模）：

* **不许乐观**：拿不到证据时是 ``permission-required`` / ``degraded``，**不是** ``verified``；
  只有"这台机器刚刚实测到的 scope 里确实有它"才算 ``verified``。
* **四种状态，一种都不省**：``verified`` 能做；``permission-required`` 缺平台授权（人可以做一步）；
  ``degraded`` 现在判断不了（探测失败/该身份模式没有这项探测）；``unavailable`` 我们没实现
  （**写在这里就是公开声明"别指望它"**，不许在别处靠 if 假装支持）。
* **明确降级**：每一项都写 ``fallback``——做不到时用户实际得到什么。没有 fallback 的能力
  说明我们还没想清楚，不该留在表里。
* **平台事实也要写**：``platform`` 记录"平台那边到底行不行"和证据（哪条命令、哪个版本）。
  「平台能做但我们没做」和「平台就不行」是两种完全不同的债，混在一起就会永远没人还。

本模块是纯函数：不读文件、不起子进程、不碰 Store。探测（`auth status --json`）由调用方做，
把结果（scope 集合或失败）传进来——这样测试不需要真登录。
"""

#: 快照结构版本。``status.json.capabilities.schema_version`` 读到的就是它。
SCHEMA_VERSION = 1

#: 四种状态。顺序即"从最好到最没用"，``summary`` 按这个顺序计数。
STATES = ('verified', 'permission-required', 'degraded', 'unavailable')

#: 状态之外的第二个维度：这项能力是不是"桥必须有的"。
#: required=True 的能力缺了，桥的主干（回话/采集）就不成立，`doctor` 判 fail。
REQUIRED = 'required'
OPTIONAL = 'optional'

#: 稳定原因码。人看的是 detail，机器看的是 reason——测试与排障都按它匹配，不按中文文案。
REASON_OK = 'ok'
REASON_MISSING_SCOPE = 'missing-scope'
REASON_NOT_IMPLEMENTED = 'not-implemented'
REASON_PROBE_FAILED = 'probe-failed'
REASON_NOT_PROBED = 'not-probed'

#: 能力表。字段含义：``name`` / ``kind`` / ``implemented``（本仓写了没有）/ ``scopes``（要哪些授权）/
#: ``detail``（人话）/ ``platform``（平台侧事实 + 证据）/ ``fallback``（做不到时用户看到什么）。
#:
#: scope 来自 `bridge/identity/user.py` 里真实调用到的接口，不是照抄平台文档：
#: ``im:message.send_as_user`` 发/回消息、``search:message`` 搜消息、``im:chat:read`` 列群、
#: ``im:message`` 读单条与撤回、``im:message.group_msg:get_as_user`` 读群上下文、
#: ``im:message.p2p_msg:get_as_user`` 读私聊正文（教材通道，2026-11-06 真机踩到缺它）。
#:
#: 平台事实的证据都在本机可复跑：``lark-cli im --help``（1.0.98）与 `dsh --version`（0.2.2-rc.4）。
#: 「没实现」的几项不是遗漏：写进表里就是为了让 `status`/`doctor` 明确说"不支持 + 替代是什么"，
#: 而不是等人试到失败才发现（dsh-im 把这叫"明确降级"）。
CAPABILITIES = (
    {'name': 'reply', 'kind': REQUIRED, 'implemented': True,
     'scopes': ('im:message.send_as_user',),
     'bot_scopes': ('im:message:send_as_bot',),
     'detail': '回复来源消息（挂在原消息下）',
     'platform': 'lark-cli `im +messages-reply`（user/bot）',
     'fallback': None},
    {'name': 'send_dm', 'kind': REQUIRED, 'implemented': True,
     'scopes': ('im:message.send_as_user',),
     'bot_scopes': ('im:message:send_as_bot',),
     'detail': '私聊本人（任务卡、交接单、求助）',
     'platform': 'lark-cli `im +messages-send --user-id`（user/bot）',
     'fallback': None},
    {'name': 'search_messages', 'kind': REQUIRED, 'implemented': True,
     'scopes': ('search:message',),
     # as_bot 没有"@我"的服务端搜索：群消息由长连接投递，缺口按会话窗口对账
     # （`BotIdentity.collect` → `chat_messages`）。语义仍是"按时间窗拿到消息"，所以要的权限
     # 是读消息 + 读群清单，而不是 search:message。
     'bot_scopes': ('im:message', 'im:chat:readonly'),
     'detail': '按时间窗搜消息（采集就是它）',
     'platform': 'lark-cli `im +messages-search`（user）；as_bot 走会话窗口对账（无服务端搜索）',
     'fallback': None},
    {'name': 'list_chats', 'kind': REQUIRED, 'implemented': True,
     'scopes': ('im:chat:read',),
     'bot_scopes': ('im:chat:readonly',),
     'detail': '列群清单（巡检与状态）',
     'platform': 'lark-cli `im +chat-list`（user/bot）',
     'fallback': None},
    {'name': 'read_group_context', 'kind': REQUIRED, 'implemented': True,
     'scopes': ('im:message', 'im:message.group_msg:get_as_user'),
     'bot_scopes': ('im:message',),
     'detail': '读群上下文窗口（答问题要用）',
     'platform': 'lark-cli `im +chat-messages-list`（user/bot）',
     'fallback': None},
    {'name': 'read_message', 'kind': OPTIONAL, 'implemented': True,
     'scopes': ('im:message',),
     'bot_scopes': ('im:message',),
     'detail': '按 id 读单条消息（回读校验要用）',
     'platform': 'lark-cli `im +messages-mget`（user/bot）',
     'fallback': None},
    {'name': 'read_p2p', 'kind': OPTIONAL, 'implemented': True,
     'scopes': ('im:message.p2p_msg:get_as_user',),
     # 2026-12-01 真机核对：as_bot **能**读私聊正文，但只能读"它自己参与的、且已知 chat_id"
     # 的会话（`im +chat-messages-list --chat-id`，`im:message` 就够）；它**不能枚举** p2p
     # 会话（`--types p2p` 被平台明确拒绝："To protect user privacy, bot identity cannot list
     # p2p chats"）。以前整条标成 bot_unsupported 是过度概括：bot 的私聊（owner ↔ bot）是能读的。
     'bot_scopes': ('im:message',),
     'detail': '读私聊正文（教材通道；as_bot 只读已知 chat_id 的自己参与的私聊，不能列 p2p 会话）',
     'platform': 'lark-cli `im +chat-messages-list`（user: --user-id / bot: --chat-id）',
     'fallback': '教材私聊不开通；私聊消息仍以事件形式进来，群里的问答不受影响'},
    {'name': 'recall_message', 'kind': OPTIONAL, 'implemented': True,
     'scopes': ('im:message',),
     'detail': '撤回自己发的消息（进度条收尾）',
     'platform': 'lark-cli `im` 删除接口（user/bot）',
     'fallback': '进度消息留在群里（不撤回）'},
    {'name': 'topic_route', 'kind': OPTIONAL, 'implemented': True,
     'scopes': (),
     'detail': '按话题路由与在话题内回复（不额外要授权）',
     'platform': 'lark-cli `+messages-reply --reply-in-thread`（user/bot）',
     'fallback': None},
    {'name': 'upload_file', 'kind': OPTIONAL, 'implemented': True,
     'scopes': ('im:resource',),
     'bot_scopes': ('im:resource',),
     'detail': '把本机文件传成飞书附件（干活端的产物回传）',
     'platform': 'lark-cli 1.0.98 `+messages-send --file`（user/bot），路径须为 cwd 相对路径；'
                 '会带 `--idempotency-key`，重试不会发成两条',
     'fallback': '缺权限/上传失败时群里只给本机路径与大小（**不承诺发文件**）'},
    {'name': 'inbound_attachment', 'kind': OPTIONAL, 'implemented': True,
     # 下载**消息里的**资源要 im:resource（与上传同一个权限）：只声明 im:message 会让
     # 只有消息权限的机器上"能力说能做、每次下载 403"——Windows 同事机就是这种最小授权。
     'scopes': ('im:resource',),
     'bot_scopes': ('im:resource',),
     'detail': '把别人发来的图片/文件下到本机，让模型真的能读',
     'platform': 'lark-cli 1.0.98 `im +messages-resources-download`（user/bot），'
                 '只写进 `<bridge home>/inbound/<消息 id>/`，文件名由我们重写',
     'fallback': '下载失败时提示词里明说"这条消息有附件没读到"，不假装看过'},
    {'name': 'message_edit', 'kind': OPTIONAL, 'implemented': False,
     'scopes': (),
     'detail': '原地刷新一条已发出的消息（流式回答/原地进度）',
     'platform': '**平台限制**：lark-cli 明确写 `+messages-edit` 是 **bot only**'
                 '（编辑接口不接受 user token），个人账号做不到',
     'fallback': '纯文本只能续发：所以心跳有总条数上限（`SLOW_MAX_NOTICES`）'},
    {'name': 'card_stream', 'kind': OPTIONAL, 'implemented': False,
     'scopes': (),
     'detail': '边跑边刷新的飞书卡片（实时过程）',
     'platform': '平台能做（`im.v1.message.patch`），但 lark-cli 没有卡片命令，只能走 raw api',
     'fallback': '用 outbox 文本 + `say` 心跳续报过程'},
    {'name': 'interactive_card', 'kind': OPTIONAL, 'implemented': False,
     'scopes': (),
     'detail': '带按钮的交互卡片（点一下就批准）',
     'platform': '卡片回调要应用级事件订阅；个人账号收不到卡片回调',
     'fallback': '纯文本四档批准（引用回复 / 唯一待批 / `执行` / 本人直派）'},
    {'name': 'voice_reply', 'kind': OPTIONAL, 'implemented': False,
     'scopes': (),
     'detail': '语音消息收与发',
     'platform': 'lark-cli `+messages-send --audio`（需 Opus）',
     'fallback': '只处理文字与文件；语音消息当普通消息读不到内容'},
)

#: 名字 → 表项。查询用，顺序仍以 ``CAPABILITIES`` 为准。
SPEC = {item['name']: {'required': item['kind'] == REQUIRED,
                       'implemented': item['implemented'],
                       'scopes': tuple(item['scopes']),
                       # bot 侧的应用权限名（两边名字不同）；没填 = 我们不知道 → 快照说"不知道"。
                       'bot_scopes': tuple(item['bot_scopes']) if 'bot_scopes' in item else None,
                       'bot_unsupported': item.get('bot_unsupported'),
                       'detail': item['detail'],
                       'platform': item['platform'],
                       'fallback': item['fallback']}
        for item in CAPABILITIES}

#: 桥的主干需要哪些 scope：必需能力的 scope 并集。
#:
#: **这是唯一事实**：`identity.Identity` 的启动门禁（缺 scope 直接不启动）与 `doctor`
#: 都从这里取。以前那句 ``needed = {...}`` 写在 `identity/user.py` 里，改一处要改两处。
REQUIRED_SCOPES = frozenset(scope for name, spec in SPEC.items() if spec['required']
                            for scope in spec['scopes'])

#: 必需能力的名字（按表顺序）。
REQUIRED_NAMES = tuple(name for name, spec in SPEC.items() if spec['required'])

#: 本仓没实现的能力（公开声明；测试按它断言表里不许偷偷改口）。
UNIMPLEMENTED = tuple(name for name, spec in SPEC.items() if not spec['implemented'])


def _entry(name, spec, scopes, mode, probe_error, missing=None):
    """单项能力的状态。判断顺序就是"证据从强到弱"，不跳步。"""
    entry = {'required': spec['required'], 'platform': spec['platform'],
             'fallback': spec['fallback']}
    if not spec['implemented']:
        entry.update(state='unavailable', reason=REASON_NOT_IMPLEMENTED,
                     detail='%s：本仓没有实现（不是权限问题）' % spec['detail'])
        return entry
    if not spec['scopes']:
        # 不需要额外授权、代码路径已在：没有别的证据可要，判 verified 不算乐观。
        entry.update(state='verified', reason=REASON_OK, detail=spec['detail'])
        return entry
    if mode != 'user':
        # as_bot：**先看这条能力在 bot 侧是否成立**（平台事实），再按**应用权限**判定。
        # 两边权限名不同（`im:message.send_as_user` vs `im:message:send_as_bot`），所以
        # 每个条目自带 `bot_scopes`；没填 = 我们不知道 bot 侧要什么 → degraded（说不知道，不猜）。
        if spec.get('bot_unsupported'):
            entry.update(state='unavailable', reason=REASON_NOT_IMPLEMENTED,
                         detail='%s：%s' % (spec['detail'], spec['bot_unsupported']))
            return entry
        bot_wanted = spec.get('bot_scopes')
        if not bot_wanted:
            entry.update(state='degraded', reason=REASON_NOT_PROBED,
                         detail='%s：as_bot 的权限名未登记，未判定' % spec['detail'])
            return entry
        if probe_error:
            entry.update(state='degraded', reason=REASON_PROBE_FAILED,
                         detail='%s：读不到应用权限（%s）' % (spec['detail'], probe_error))
            return entry
        if scopes is None:
            entry.update(state='degraded', reason=REASON_PROBE_FAILED,
                         detail='%s：没有应用权限的探测结果' % spec['detail'])
            return entry
        # 只有"**测过**且确认没有"才说缺（`missing`）；没测过的说不知道（degraded）。
        absent = sorted(scope for scope in bot_wanted
                        if missing and scope in missing)
        if absent:
            entry.update(state='permission-required', reason=REASON_MISSING_SCOPE,
                         detail='%s：缺应用权限 %s（在开放平台为应用开通）'
                                % (spec['detail'], ', '.join(absent)))
            return entry
        if not all(scope in scopes for scope in bot_wanted):
            entry.update(state='degraded', reason=REASON_NOT_PROBED,
                         detail='%s：没有探测到该权限的证据（未判定）' % spec['detail'])
            return entry
        entry.update(state='verified', reason=REASON_OK, detail=spec['detail'])
        return entry
    if probe_error:
        entry.update(state='degraded', reason=REASON_PROBE_FAILED,
                     detail='%s：读不到授权（%s）' % (spec['detail'], probe_error))
        return entry
    if scopes is None:
        entry.update(state='degraded', reason=REASON_PROBE_FAILED,
                     detail='%s：没有探测结果' % spec['detail'])
        return entry
    missing = sorted(scope for scope in spec['scopes'] if scope not in scopes)
    if missing:
        entry.update(state='permission-required', reason=REASON_MISSING_SCOPE,
                     detail='%s：缺 %s' % (spec['detail'], ', '.join(missing)))
        return entry
    entry.update(state='verified', reason=REASON_OK, detail=spec['detail'])
    return entry


def snapshot(scopes=None, mode='user', now=None, probe_error=None, missing=None):
    """生成一份能力快照（快照即事实：同一时刻的所有能力状态一次给全）。

    ``scopes``：实测到的授权集合；``None`` 表示没探测到。``mode``：``user`` / ``bot``。
    ``probe_error``：探测失败的短原因（写进 detail，不吞）。``now``：秒级时间戳，测试注入。
    ``missing``：**测过且确认没有**的权限（只有这种才判 permission-required；没测过一律 degraded）。

    ``source`` 说明这份快照的证据等级：``probe``（有实测 scope）或 ``static``（不依赖 scope 的
    实现声明 / 没探测到）。让读的人一眼知道"能信到哪一步"。
    """
    capabilities, summary = {}, dict((state, 0) for state in STATES)
    for item in CAPABILITIES:
        name = item['name']
        entry = _entry(name, SPEC[name], scopes, mode, probe_error, missing)
        capabilities[name] = entry
        summary[entry['state']] = summary.get(entry['state'], 0) + 1
    source = 'probe' if (scopes is not None and not probe_error) else 'static'
    return {'schema_version': SCHEMA_VERSION,
            'observed_at': int(now if now is not None else 0),
            'identity_mode': mode,
            'source': source,
            'summary': summary,
            'capabilities': capabilities}


def read_snapshot(home):
    """从 ``<home>/status.json`` 读能力快照；读不到/旧版本（没有这个字段）→ ``None``。

    为什么要从文件读而不是自己探测：**能力快照的唯一生产者是服务进程**（它才有 lark-cli 与
    身份）。干活端是另一个进程，它只该消费同一个答案，而不是自己起一次探测得出第二份结论。
    """
    import json
    from pathlib import Path
    try:
        status = json.loads((Path(str(home)) / 'status.json').read_text())
    except (OSError, ValueError):
        return None
    snapshot = status.get('capabilities') if isinstance(status, dict) else None
    return snapshot if isinstance(snapshot, dict) else None


def can(home, name):
    """``<home>`` 这台机器现在能不能做 ``name``：只认 ``verified``。

    ``degraded``（还没探测出来）不算能——干活端据此决定"发不发文件"，宁可少发一次，
    也不要每件活都先撞一次权限墙。
    """
    return state_of(read_snapshot(home), name) == 'verified'


def state_of(snap, name):
    """某项能力的状态；快照里没有它 → None（不猜）。"""
    capabilities = (snap or {}).get('capabilities')
    if not isinstance(capabilities, dict):
        return None
    entry = capabilities.get(name)
    return entry.get('state') if isinstance(entry, dict) else None


def gaps(snap):
    """**必需**能力里明确做不了的项：``[{name, state, reason, detail, fallback}]``。

    只认 ``permission-required`` 与 ``unavailable`` 两种确定结论——``degraded`` 是"不知道"，
    把它算成故障会让探测失败变成硬失败（那是另一个问题，由探测方自己报）。
    """
    found = []
    capabilities = (snap or {}).get('capabilities')
    if not isinstance(capabilities, dict):
        return found
    for name in REQUIRED_NAMES:
        entry = capabilities.get(name)
        if not isinstance(entry, dict):
            continue
        if entry.get('state') in ('permission-required', 'unavailable'):
            found.append({'name': name, 'state': entry.get('state'),
                          'reason': entry.get('reason'), 'detail': entry.get('detail'),
                          'fallback': entry.get('fallback')})
    return found


def format_lines(snap):
    """给人看的三行：缺什么、没实现什么、不知道什么。每项都带"替代是什么"。"""
    capabilities = (snap or {}).get('capabilities')
    if not isinstance(capabilities, dict):
        return ['能力快照缺失（旧版 release 未上报；升级后看 status.json 的 capabilities）']
    lines, buckets = [], {'permission-required': [], 'unavailable': [], 'degraded': []}
    for name in SPEC:
        entry = capabilities.get(name)
        if not isinstance(entry, dict):
            continue
        state = entry.get('state')
        if state not in buckets:
            continue
        text = '%s（%s）' % (name, entry.get('detail') or entry.get('reason'))
        if state != 'degraded' and entry.get('fallback'):
            text += '→ 替代：%s' % entry['fallback']
        buckets[state].append(text)
    if buckets['permission-required']:
        lines.append('缺授权：' + '；'.join(buckets['permission-required']))
    if buckets['unavailable']:
        lines.append('本仓未实现：' + '；'.join(buckets['unavailable']))
    if buckets['degraded']:
        lines.append('未判定：' + '；'.join(buckets['degraded']))
    if not lines:
        lines.append('全部能力 verified')
    return lines
