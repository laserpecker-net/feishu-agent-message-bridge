"""把"活干成什么样"翻译成人能看懂的话：**群里一句**，必要时**私聊一份交接单**。

为什么单独一个模块：这些字是主人每天真正会读到的产品界面。写成散落在 ``worker.py``
各处的 f-string，第一次改文案就会有第二份说法，第二次就没人知道哪句是准的。

三条规矩：

* **只在这里定义**：各种结局的群里那句话、拦截后那句"接着干"、成功摘要模板、长度上限；
  ``worker.py`` 只负责把它们交给 outbox（§出口唯一）。
* **说人话**：不出现系统词（借用卡片的 ``BANNED_WORDS`` 同一份表，不复制），
  ``speakable()`` 在测试里当门禁。
* **长度有上限**：群里那条 ≤ ``GROUP_LIMIT``，超了就剪并且**说清完整版在哪**；
  私聊交接单按 ``help.chunk_text`` 那套规则分条（规则只有一处）。
"""
import re
from pathlib import Path

from . import help as help_module
from .approval import BANNED_WORDS

#: 群里那一句的上限：手机上一屏能读完，超了就要剪。
GROUP_LIMIT = 800
#: 私聊交接单单条上限（与说明书同一套分条规则）。
DM_LIMIT = help_module.MAX_CHARS

#: 回话端被沙箱拦住 / 判断这是"要动手的活"时该对主人说的那句（提示词与失败路径共用一处）。
ROLE_OFFLOAD_LINE = '这件事得派给干活端，我这就派／要我发卡给你批吗？'

BLOCKED_KINDS = frozenset(('lock_conflict', 'credential_missing', 'cli_unavailable',
                          'workdir', 'policy_violation', 'tool_unverified', 'stalled', 'incomplete'))

#: 每种结局**一句话**：主语是"这件活"，不是"系统"。键与 ``WorkResult.kind`` 一致。
KIND_LINES = {
    # `done` 不是"失败"，但它是 `WorkResult.kind` 的取值之一；写在这里是为了让
    # `set(KIND_LINES) == set(RESULT_KINDS)` 这条断言成立（圆桌 P1-5）。
    'done': '干完了',
    'incomplete': '还没有完成所需的交付',
    'timeout': '超时了',
    'stalled': '卡住不动了',
    'no_final': '机器好像睡过去了，我没干完',
    'lock_conflict': '那个会话你正开着，我不敢动',
    'credential_missing': '我这边的登录好像过期了',
    'cli_unavailable': '我这边工具起不来',
    'workdir': '这个活的工作目录开不出来',
    'tool_unverified': '工具调用记录不完整，已停止，执行结果待核对',
    'policy_violation': '有个动作被沙箱规则拦了，活没干下去',
    'error': '干到一半出错了',
}

#: 被拦住时那句"接着干"：统一用命令「重试」（2026-12-02 起；旧词「执行」仍可用）。
QUESTIONS = {
    'incomplete': '请先补齐所需资料或核对交付条件，再重试。',
    'lock_conflict': '把那个会话关掉之后，回我「重试」，我再试一次。',
    'credential_missing': '把登录修好之后，回我「重试」，我再试一次。',
    'cli_unavailable': '把工具修好之后，回我「重试」，我再试一次。',
    'workdir': '把挡着的东西挪开之后，回我「重试」，我再试一次。',
    'stalled': '这多半是它自己卡住了（不是活太大）；回我「重试」，我再试一次。',
    'tool_unverified': '请先核对是否已有部分产物。可把长内容拆成小段，或要求只给文字结论后重试。无需增加权限。',
    'policy_violation': '请改用允许的操作后重试。重试仍受原有权限限制。',
}


def line_for(kind):
    """某个结局的一句话。未知结局按 ``error`` 说，不编新说法。"""
    return KIND_LINES.get(kind or '', KIND_LINES['error'])


def question_for(kind):
    """被拦住之后请人回什么。不是"卡住"的结局没有提问。"""
    return QUESTIONS.get(kind or '')


#: 禁词里那些"看起来像内部标识符"的（拉丁字母 / `state=`），模型自由文本里出现时摘掉；
#: 中文那几个（账本/审计/迁移/验收/幂等/链路）是人话，替换掉只会让人看不懂。
_IDENTIFIER_WORDS = tuple(word for word in BANNED_WORDS if not word.isascii() or word.isascii()
                          and (word.isascii()))


def _identifier_only():
    return tuple(word for word in BANNED_WORDS
                 if word.replace('=', '').replace('_', '').isascii())


def strip_identifiers(text):
    """把模型自由文本里的**拉丁内部标识符**摘掉（``outbox``/``approval``/``schema``/``state=``…）。

    不抛错、不改中文：模型在结论里写「迁移完成、审计通过」是正常表述，把它替换成「…」只会
    让人看不懂；真正的禁词门禁留给模板（``speakable``）。这一道只解决"模板门禁套在自由文本上
    导致整条消息发不出去"的问题（2026-11-30 圆桌 P1-7）。
    """
    if not isinstance(text, str):
        return ''
    cleaned = text
    for word in BANNED_WORDS:
        if word.replace('=', '').replace('_', '').isascii():
            cleaned = re.sub(re.escape(word), '', cleaned, flags=re.IGNORECASE)
    return re.sub(r'[ \t]{2,}', ' ', cleaned).strip()


def speakable(body):
    """这句能不能直接发给人看：出现系统词就抛错（测试与调用方共用这一道）。"""
    found = [word for word in BANNED_WORDS if word in body]
    if found:
        raise ValueError('这段文案里有系统词：%s' % '、'.join(found))
    return body.strip()


def _trim(text, limit):
    text = (text or '').strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def _size(count):
    """字节数说成人话：1.2 KB / 3.4 MB。产物清单里给人看的是这个。"""
    try:
        count = float(count or 0)
    except (TypeError, ValueError):
        return '大小未知'
    if count < 1024:
        return '%d B' % int(count)
    if count < 1024 * 1024:
        return '%.1f KB' % (count / 1024.0)
    return '%.1f MB' % (count / (1024.0 * 1024.0))


def group_done(*, answer, artifacts=(), duration_seconds=0, space=None, skipped_links=0,
               files_out=0, files_skipped=0):
    """成功：群里那句结论 + **产物在哪、多大**。

    这台机器上**不假设有 git**（主人 2026-11-19 定）：同事机没有 git，所以我们不建工作树、
    不提交，产物就是文件。回执里只报产物路径与大小，**任何地方都不出现提交号**。
    """
    lines = ['任务已执行，%d 个文件未排队回传。' % int(files_skipped)
             if files_skipped else '这件活干完了。']
    body = (answer or '').strip()
    if space:
        body = body.replace(str(space).rstrip('/\\') + '/', '').replace(str(space), '工作目录')
    body = strip_identifiers(body)
    if body:
        lines += ['', body]
    if duration_seconds:
        amount = ('%d 秒' % max(1, round(duration_seconds)) if duration_seconds < 60
                  else '%d 分钟' % round(duration_seconds / 60.0))
        lines += ['', '执行用时约%s。' % amount]
    if space and not files_out and artifacts:
        lines.append('文件保存在工作目录 `%s/space`。' % Path(space).parent.name)
    items = list(artifacts or ())
    if items:
        shown = []
        for item in items[:8]:
            if isinstance(item, dict):
                shown.append('`space/%s`（%s）' % (item.get('path', '?'), _size(item.get('bytes'))))
            else:
                shown.append('`%s`' % item)
        more = '' if len(items) <= 8 else '，另外还有 %d 个没列' % (len(items) - 8)
        lines.append('产物：' + '、'.join(shown) + more)
    else:
        lines.append('跑完了，但没有产出文件。')
    if files_out:
        # 文件是**另一条**出站消息（一个附件一行 outbox），先说一句让人知道后面还有东西。
        lines.append('已排队回传 %d 个文件，将在本对话中单独发送。' % int(files_out))
    if skipped_links:
        # 不许静默少报：链接不算产物，但"有几个没算"要让人知道（详情在交接单/账本里）。
        lines.append('另外有 %d 个符号链接没算产物。' % int(skipped_links))
    return _trim('\n'.join(lines), GROUP_LIMIT)


def group_failure(*, kind, last_step=None, dm_sent=False, handoff_path=None):
    """失败：群里那句人话 + 卡在哪 + 完整交接单在哪。"""
    lines = ['这件活没干完：%s%s。' % (line_for(kind),
                                 '，卡在「%s」' % last_step if last_step else '')]
    if dm_sent:
        lines += ['', '完整交接单已经私聊给你：需求原话、做过哪几步、产物在哪、工作空间，'
                      '以及接着跑的命令。']
    elif handoff_path:
        lines += ['', '完整交接单在 `%s`（我这边没找到能给你发私聊的窗口，所以没发出去）。'
                  % handoff_path]
    return _trim('\n'.join(lines), GROUP_LIMIT)


def group_blocked(*, kind, dm_sent=False, handoff_path=None, detail=None):
    """被拦住：群里那句人话 + 需要人做的那一件事。"""
    lines = ['这件活我没法动：%s。' % line_for(kind)]
    if kind == 'incomplete' and detail:
        lines.append(strip_identifiers(detail)[:240])
    question = question_for(kind)
    if question:
        lines.append(question)
    if dm_sent:
        lines += ['', '完整交接单已经私聊给你。']
    elif handoff_path:
        lines += ['', '完整交接单在 `%s`（我这边没找到能给你发私聊的窗口，所以没发出去）。'
                  % handoff_path]
    return _trim('\n'.join(lines), GROUP_LIMIT)


def dm_messages(handoff):
    """私聊那条：交接单全文，按说明书的同一套规则分条（多条时带「（第 i/n 条）」）。"""
    if handoff is None:
        return []
    # 交接单里既有主人的原话、也有模型的进度描述：只摘拉丁标识符，**不**再过模板门禁
    # （模板门禁在文件末尾对 KIND_LINES/QUESTIONS 做，模型自由文本不该被它拦死）。
    body = strip_identifiers(handoff.as_markdown())
    return help_module.chunk_text(body, DM_LIMIT)


def dm_chat_for(store, task):
    """私聊发到哪：**批准这条活的那条私聊消息所在的会话**。

    为什么用它而不是猜一个"主人私聊"：批卡只可能在主人私聊里发生（引用回复/唯一待批/执行
    三条路都要求本人 + 私聊，见 ``bridge/approval.py``）。所以 ``approval_mid`` 指的那条消息
    所在会话，天然就是"能跟他说上话"的那个窗口。
    """
    mid = (task or {}).get('approval_mid')
    if not isinstance(mid, str) or not mid:
        return None
    row = store.message_row(mid)
    chat_id = (row or {}).get('chat_id')
    return chat_id if isinstance(chat_id, str) and chat_id else None


def result_uuids(task_id, attempt):
    """一次结论的幂等键：群一条，私聊一条（多条分条按序号）。

    ``attempt`` 进键里：同一件活重派（``blocked`` 之后回「重试」）会产出新结论，
    不能被当成"上次那条"给幂等掉；而同一次结论重放则必须原样认出来。
    """
    attempt = int(attempt or 1)
    prefix = 'work-result:%s:a%d' % (task_id, attempt)
    return {'group': prefix + ':group', 'dm': prefix + ':dm'}


def _validate_templates():
    """模板门禁：**只约束我们自己的模板**，在 import 时跑一次。

    为什么不放在每次拼文案时（2026-11-30 圆桌 P1-8）：把禁词表套在"模板 + 模型自由文本"
    的组合上，模型在结论里写一个「迁移」就抛 ValueError → worker 把干完的活记成 failed、
    群里那句永远发不出去。禁词表本来约束的就是我们自己的用词，不是模型的。
    """
    for kind, line in KIND_LINES.items():
        speakable(line)
    for kind, question in QUESTIONS.items():
        speakable(question)


_validate_templates()
