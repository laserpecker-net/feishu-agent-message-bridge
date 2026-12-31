#!/usr/bin/env python3
"""Shared, copyable Feishu event-consumer protocol runtime (POSIX Python 3.9+).

Copy this file together with ``consumer_safety.py``. The runtime owns the bridge
protocol (claim / journal / reply / fail / recovery) and the last-line safety
guard: every answer passes ``consumer_safety.finalize_answer`` before it is
persisted and submitted, so key or password material never reaches Feishu.

Answer contract: your ``build_agent()`` callable returns the final reply text and
this runtime sends that string verbatim (it never parses it), so parsing is the
adapter's job. If the underlying agent replies with a JSON object
``{"answer": "..."}``, do not parse it by hand — call
``consumer_safety.finalize_reply()`` (or ``extract_answer()``), which accepts a bare
object, a fenced code block, or prose followed by the object. It fails closed on an
unpaired brace, on a reply over 256 KiB unless the whole text is one JSON object, on
two different outermost ``answer`` values (ambiguous JSON must not decide what gets
sent), and on a missing, non-string or blank answer.

Escalation: the same JSON may carry ``"ask_owner": {"question": "…", "needs":
"fact|decision|access"}``. That is the Agent saying "I cannot answer this without the
owner", and it is delivered to the owner as a **private** message (``feishu-bridge
notify``) right after the in-thread reply, never instead of it. The runtime also
sends a private notice when it gives up on an event (timeout / adapter failure), so
"nobody ever knew" stops being a failure mode. Both go through the bridge's dedupe
and hourly cap (``bridge/notify.py``), so a burst of 15 mentions cannot turn into 15
private messages.

Task ledger (L1): the event payload may also carry ``task`` (this message started
one) and ``tasks`` (the chat's compact ledgers, newest first). The answer JSON may
carry ``"task": {"id", "state", "note", "artifacts", "open_question"}``; the runtime
forwards the normalised update as ``--task-*`` flags on ``events reply`` and journals
it next to ``ask_owner``, so a crash-recovery replay submits the same update (the
bridge is idempotent by event identity). A task update never triggers a private
message of its own: only ``ask_owner`` does.

Native Windows is rejected before any event is claimed (POSIX flock, process
groups): run this consumer in WSL2/Linux or macOS, or use the HTTP gateway with
skills/feishu-bridge-consumer-remote.
"""

import argparse
import inspect
import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import uuid

try:  # POSIX-only runtime; native Windows is rejected before claiming anything.
    import fcntl
except ImportError:  # pragma: no cover - exercised only on native Windows
    fcntl = None

from consumer_safety import capabilities_report, finalize_reply, require_posix_runtime


# 仅在模块加载时解析一次。运行中 current 改向不能改变本进程上报的版本。
_LOADED_ROOT = Path(__file__).resolve().parent
_LOADED_RELEASE = _LOADED_ROOT.name if _LOADED_ROOT.parent.name == 'releases' else None
POLL_SECONDS = 2
LEASE_SECONDS = 600
# The Agent adapter must enforce its own timeout and cancel child processes.
#: **基线**预算（不是硬上限）：真正用多少秒由 :func:`answer_budget` 按事件剩余窗口算。
AGENT_TIMEOUT_SECONDS = 240
#: 自适应预算的上下限。窗口宽裕时最多给 420 秒——240 秒硬砍会把"查了三个文档还没说完"的
#: 回答直接扔掉（dsh-im 的做法也是先把预算按真实窗口放宽，再谈超时后补发）。
ANSWER_MIN_SECONDS = 120.0
ANSWER_MAX_SECONDS = 420.0
#: 超时后最多再换几次窗口（"延迟交付"）。总尝试 = 1 + 这个数。
#: 3 次 × 约 7 分钟 ≈ 20 分钟；再多就不值得了——那时候本人更该看到"没答上"而不是无限等。
MAX_TIMEOUT_RETRIES = 2
#: 同一条回复提交连续失败多少次就放弃（journal 会一直排在最前，否则会饿死整台消费者）。
MAX_SUBMIT_FAILURES = 3

#: 提交阶段**回复本身**要留的命令预算（list/status 各一次 + reply）。其余动作（教材/提醒/
#: 卡片/派活）是可选的收尾，时间不够时按下面的 `_skip_optional_actions` 跳过——不能拿它们
#: 去抬高开跑门槛，否则"窗口只剩 250 秒"会被直接判来不及（2026-11-30 圆桌 P1）。
SUBMIT_RESERVE_COMMANDS = 3

#: 提交阶段的**可选**动作：时间不够就先保回复，这些另找机会（也会在回执里说一声）。
OPTIONAL_ACTION_KEYS = ('teach', 'teach_revert', 'remind', 'remind_cancel',
                        'task_card', 'direct_work')

#: 回话端的静默看门狗（秒）：连续这么久没有任何进展事件就判它卡住，0 = 关。
#: 与干活端的 `workbench.STALL_SECONDS` 是同一套语义，只是回话预算小、阈值也小。
ANSWER_IDLE_SECONDS = 180.0
COMMAND_TIMEOUT_SECONDS = 20
WORKSPACE_ENV = 'FEISHU_CONSUMER_WORKSPACE'
#: 收到之后多久还没答完，就先应一声（快问快答不打扰：15 秒内答完就一句话都不多发）。
SLOW_ACK_SECONDS = 15.0
#: 再多久报第一句进度。**60 秒**而不是 180：回话预算只有 240 秒（`AGENT_TIMEOUT_SECONDS`），
#: 180 秒才出声等于整段路程只有一声，人还是以为它挂了（2026-11-19 真机四分钟安静那次就是）。
SLOW_PROGRESS_SECONDS = 60.0
#: 之后每隔多久续报一句（同一条消息上"原地刷新"只有在能改消息的渠道才有；这里是纯文本，
#: 只能再发一句，所以靠"少而准"：一句里带已经过去多久、卡在哪一步）。
SLOW_HEARTBEAT_SECONDS = 60.0
#: **一共最多说几条**（含"收到"那一句）。上限存在的理由和 `bridge/notify.py` 一样：
#: 宁可少说一条，也不能把群刷成进度条。条数必须与预算匹配：15 + (N-1)×60 ≥
#: `ANSWER_MAX_SECONDS` 附近，否则长预算的后半段又变成一片安静（测试钉住这条不等式）。
SLOW_MAX_NOTICES = 7
#: 两句都走 outbox（唯一出口），文案是人话（禁系统词，见 bridge/report.speakable 同一份表）。
SLOW_ACK_TEXT = '收到，我先看一下，稍等'
SLOW_PROGRESS_TEXT = '还在看，卡在「%s」，有结果我马上回'
#: 续报：把"已经过去多久"说出来，人才能判断是慢还是卡死。
SLOW_HEARTBEAT_TEXT = '还在看（%d 分钟），卡在「%s」，有结果我马上回'
SLOW_PROGRESS_FALLBACK = '等模型回话'


def _bridge_workbench():
    """延迟导入：`bridge` 只在跑回话端时存在（模板复制出去时不必须）。"""
    try:
        from bridge import workbench
    except ImportError:  # pragma: no cover - 模板复制场景
        return None
    return workbench


class SlowNotice:
    """答得慢的时候：先应一声，报一句进度，然后**按静默续报**（dsh-im 的静默心跳）。

    为什么要有它：2026-11-19 真机，主人 17:26 发消息、17:30 才收到回复，中间群里四分钟
    一片安静——他以为桥挂了。事实是它在真查东西。**沉默和死亡在群里长得一模一样。**

    三条边界（前三者都是为了"别吵"）：

    * 15 秒内答完 → 一个多余的字都不发（快问快答不能被"收到"污染）；
    * 每条提醒之间的等待都是"静默计时"：一有动静（``finished()``）立刻退出，不追赶补发；
    * **总条数有上限**（``SLOW_MAX_NOTICES``，含"收到"那句），到顶就安静等结果；
    * reply 已经进 outbox 之后绝不再补话。

    能改消息的渠道可以"原地刷新"同一条进度；这里是纯文本，只能续发。所以续报里带上
    "已经过去多久"——人靠这个判断"是慢还是卡死"，比再发一句"还在看"有用。
    """

    def __init__(self, call, name, event, *, ack_seconds=None, progress_seconds=None,
                 heartbeat_seconds=None, max_notices=None,
                 text_ack=None, text_progress=None, text_heartbeat=None):
        self.call = call
        self.name = name
        self.event = event
        self.ack_seconds = SLOW_ACK_SECONDS if ack_seconds is None else ack_seconds
        self.progress_seconds = SLOW_PROGRESS_SECONDS if progress_seconds is None else progress_seconds
        self.heartbeat_seconds = SLOW_HEARTBEAT_SECONDS if heartbeat_seconds is None else heartbeat_seconds
        self.max_notices = SLOW_MAX_NOTICES if max_notices is None else max_notices
        self.text_ack = SLOW_ACK_TEXT if text_ack is None else text_ack
        self.text_progress = SLOW_PROGRESS_TEXT if text_progress is None else text_progress
        self.text_heartbeat = SLOW_HEARTBEAT_TEXT if text_heartbeat is None else text_heartbeat
        payload = event.get('payload') if isinstance(event.get('payload'), dict) else {}
        self.inbox_id = payload.get('message_id')
        self._done = threading.Event()
        self._thread = None
        self._started = time.monotonic()

    # ---- 生命周期 -------------------------------------------------------
    def start(self):
        if not isinstance(self.inbox_id, str) or not self.inbox_id:
            return self  # 没有来源消息就不发：挂不到原消息下的"收到"没有意义
        if self.ack_seconds <= 0:
            return self
        self._thread = threading.Thread(target=self._run, name='slow-notice', daemon=True)
        self._thread.start()
        return self

    def finished(self):
        """答完了（或者放弃了）：取消后续所有提醒，并**等线程真的退出**（不留线程泄漏）。"""
        self._done.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        return not (thread is not None and thread.is_alive())

    # ---- 内部 -----------------------------------------------------------
    def _wait(self, seconds):
        """等 seconds；返回 True 表示"到点了还没答完"。"""
        return not self._done.wait(max(0.0, seconds))

    def _run(self):
        if not self._wait(self.ack_seconds):
            return
        if not self._say('ack:%s' % self.inbox_id, self.text_ack):
            return
        sent = 1  # 已经说出去几条（含"收到"）
        if not self._wait(max(0.0, self.progress_seconds - self.ack_seconds)):
            return
        if not self._say('progress:%s' % self.inbox_id, self.text_progress % self._step()):
            return
        sent += 1
        index = 0
        while sent < self.max_notices:
            if not self._wait(self.heartbeat_seconds):
                return
            index += 1
            if not self._say('heartbeat:%s:%d' % (self.inbox_id, index),
                             self.text_heartbeat % (self._minutes(), self._step())):
                return
            sent += 1

    def _step(self):
        """进度里的"卡在哪一步"：读工作台黑板；取不到就用一句人话兜底。"""
        workbench = _bridge_workbench()
        return workbench.last_step_text(SLOW_PROGRESS_FALLBACK) if workbench else SLOW_PROGRESS_FALLBACK

    def _minutes(self):
        """已经过去多少分钟（至少 1：第一声续报不该说"0 分钟"）。"""
        return max(1, int(round((time.monotonic() - self._started) / 60.0)))

    def _say(self, external_uuid, text):
        """发一条 `say`（走 outbox）。发不出去只返回 False，绝不抛给主流程。"""
        try:
            result = self.call(['say', '--consumer', self.name, '--event', str(self.event['id']),
                                '--claim-token', self.event['claim_token'],
                                '--uuid', external_uuid], body=text)
        except Exception:  # noqa: BLE001 - 提醒失败不能连累正在生成的那条回复
            return False
        return isinstance(result, dict) and result.get('ok') is True

WORKSPACE_ENV = 'FEISHU_CONSUMER_WORKSPACE'


def default_home():
    """Works inside the bridge repo or as a copied template."""
    try:
        from bridge import host
        return host.default_home()
    except Exception:
        if sys.platform == 'darwin':
            return Path.home() / 'Library/Application Support/FeishuPersonalAgent'
        return Path.home() / '.feishu-personal-agent'


def resolve_workspace(value):
    """Validate the optional Agent workspace; the agent may search, execute and edit there."""
    if not value:
        return None
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise SystemExit('--workspace 必须是绝对路径：%s' % value)
    if not path.is_dir():
        raise SystemExit('--workspace 目录不存在：%s' % path)
    return str(path.resolve())


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with os.fdopen(os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as file:
            json.dump(value, file, ensure_ascii=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(str(temporary), str(path))
        directory = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary.exists():
            temporary.unlink()


def _read_json(path):
    """读一个 JSON 对象文件；缺失/坏 JSON/非对象 → None（调用方各自决定失败语义）。"""
    try:
        value = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def read_config(home):
    """读 bridge 的 config.json；读不到/不是对象返回 None（调用方各自决定失败语义）。"""
    return _read_json(Path(home) / 'config.json')


def owner_name_at(home):
    """这台机器**当前登录的飞书账号**姓名（正文自称用）；取不到返回 None → 中性自称。

    唯一的身份来源是 bridge 写在 `status.json` 里的 `identity`（bridge 用 `target_open_id`
    校验过、每轮心跳刷新）。**读法只在 `agent_prompt.owner_name_from_status` 一处实现**，
    这里只是消费者侧的入口名——bridge 的回复署名（`{owner}` 占位符）用的是同一份实现，
    两边不会各读一份，也就不会出现"正文对了、署名没对"的第二次分叉。
    """
    from agent_prompt import owner_name_from_status
    return owner_name_from_status(home)


def runtime_gate(home, identity):
    """判断"现在该不该继续领事件"，返回原因字符串或 None。

    这三个门禁原先在 `bridge/consumer.py:Consumer.enabled()` 与 service 的持有状态里各写一份；
    引擎 A 退役后统一在这里，任何适配器（cursor/dsh/codex/agentkit）都走同一条路：

    * ``sending_disabled``：`feishu-bridge pause` 之后不领事件（旧引擎的语义，别丢）。
    * ``identity_changed``：进程启动后 `target_open_id` 被改过 → 立刻停手，避免"继续用旧身份回复"。
    * ``held``：`feishu-bridge hold` 期间一概不领（挂起语义是"置之不问"，不是"排队等恢复"）。
    * ``config_unreadable``：配置读不到时失败关闭（宁可不动，也不拿默认值去回消息）。
    """
    config = read_config(home)
    if config is None:
        return 'config_unreadable'
    from bridge import personal
    if not config.get('sending_enabled') or not personal.allowed(config, 'receive'):
        return 'sending_disabled'
    if config.get('target_open_id') != identity:
        return 'identity_changed'
    try:
        hold = json.loads((Path(home) / 'hold.json').read_text())
    except (OSError, ValueError):
        hold = {}
    if isinstance(hold, dict) and hold.get('active'):
        return 'held'
    return None


def identity_at_start(home):
    """进程启动时的目标身份；之后 config 里变了就视为"被改过"。"""
    try:
        return json.loads((Path(home) / 'config.json').read_text()).get('target_open_id')
    except (OSError, ValueError):
        return None


#: bridge 的顶层命令（会被拼成 `feishu-bridge <cmd> --home …` 而不是 `events <cmd>`）。
#: 漏一个就会拼成 `events remind add` 并以非零退出，
#: 表现是"回复说提醒设好了、库里一条没有"——同一个坑踩过两次（2026-11-06 的 teach add、同日的
#: remind add），所以 `tests/test_consumer_runtime.py` 钉住这张表与运行时会发的命令一致。
TOP_LEVEL_COMMANDS = ('notify', 'teach', 'remind', 'task')


def command(binary, home, args, body=None):
    # `notify` 与 `teach` 是 bridge 的顶层命令（不是 events 子命令）；两个入口共用这一个 callable，
    # 适配器和运行时才能用同一份超时/错误处理去发私聊、写教材。
    # 2026-11-06 踩过：只把 notify 放进白名单，`teach add` 被拼成 `events teach add`，
    # 每次都以非零退出静默失败——模型说"记下了"，教材一个字没写。
    head = [] if args and args[0] in TOP_LEVEL_COMMANDS else ['events']
    argv = [str(binary)] + head + ['--home', str(home)] + args
    result = subprocess.run(argv, input=body, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, timeout=COMMAND_TIMEOUT_SECONDS,
                            stdin=None if body is not None else subprocess.DEVNULL)
    if result.returncode:
        # Never log stderr: an external command may echo message content.
        raise RuntimeError('Bridge event command failed')
    response = json.loads(result.stdout)
    if not isinstance(response, dict):
        raise ValueError('Invalid bridge response')
    return response


def current_event(call, name, event):
    """Never use an old claim token after another consumer has reclaimed it.

    先看最近 200 条（一次调用、常见情况都在这），**扫不到再按 id 精确定位**：
    积压超过 200 条时，刚领到的那条可能排在窗口外，只按列表判断会把它误判成
    "别人的/丢了租约"→ 已生成的答案被丢弃并重新生成，还不发任何通知（2026-11-30 圆桌 P1）。
    """
    def matches(row):
        if not (row.get('id') == event['id'] and row.get('consumer') == name and
                row.get('claim_token') == event['claim_token']):
            return None
        if row.get('state') == 'done':
            return row
        if row.get('state') == 'leased' and row.get('lease_until', 0) > time.time():
            return row
        return None

    listing = call(['list', '--consumer', name, '--limit', '200'])
    for row in listing.get('events', []):
        found = matches(row)
        if found is not None:
            return found
    # 窗口外：按 id 精确问一次（旧 bridge 不认 --event 时这一步会报错，按"没找到"处理）
    try:
        precise = call(['list', '--consumer', name, '--event', str(event['id'])])
    except Exception:  # noqa: BLE001 - 老 CLI 没这个参数：退回"只用窗口"的老行为
        return None
    for row in precise.get('events', []):
        found = matches(row)
        if found is not None:
            return found
    return None  # Bounded lookup fails closed.


def attempt_path(state, event):
    event_id, token = event['id'], event['claim_token']
    if (isinstance(event_id, bool) or not isinstance(event_id, int) or event_id <= 0 or
            not isinstance(token, str) or len(token) != 32 or
            any(char not in '0123456789abcdef' for char in token)):
        raise ValueError('Invalid event identity')
    return state / str(event_id) / token / 'attempt.json'


def answer_budget(remaining):
    """这次回话能用多少秒：窗口剩余减掉三条命令的预算，再夹在 ``[MIN, MAX]`` 之间。

    为什么不再用固定的 240 秒（借 dsh-im 的"预算跟着真实窗口走"）：
    * 窗口宽裕时（默认 600 秒），240 秒会**主动**把还来得及答完的活砍掉；
    * 窗口紧张时（消息在队列里等了很久），固定的 240 秒又会撑到窗口外，交不出回复。
    同一段代码两头都不对——所以预算必须是"剩余窗口的函数"，不是一个常数。
    """
    room = float(remaining) - SUBMIT_RESERVE_COMMANDS * COMMAND_TIMEOUT_SECONDS
    return max(ANSWER_MIN_SECONDS, min(ANSWER_MAX_SECONDS, room))


def _ask(generate, payload, event, stop_event, budget):
    """把预算交给适配器；**老签名的适配器照旧能用**（它是给别人抄的模板，不能一刀切）。

    为什么用签名探测而不是 try/except TypeError：适配器内部抛的 TypeError 会被误当成
    "它不支持新参数"而静默降级——那种 bug 极其难查。
    """
    try:
        parameters = inspect.signature(generate).parameters
    except (TypeError, ValueError):  # 内建/包装对象没有签名：按老签名调
        return generate(payload, event, stop_event)
    if 'timeout' in parameters:
        return generate(payload, event, stop_event, timeout=budget,
                        idle_timeout=ANSWER_IDLE_SECONDS)
    return generate(payload, event, stop_event)


def remaining_seconds(call, event, current):
    """这条事件还剩多少秒可用：外部回复超时窗口与租约的较小者。

    以前这里还看 ``external.enabled``（"外部接管开关"）：开关删掉后消费者不能再读它，
    否则每条消息都会算出 0 秒 → 立刻以 ``InsufficientTime`` 失败（真机踩过，HISTORY §14）。
    现在只有一个事实：``reply_timeout_seconds``。
    """
    external = call(['status']).get('external', {})
    timeout = external.get('reply_timeout_seconds')
    if (isinstance(timeout, bool) or not isinstance(timeout, int) or
            not 60 <= timeout <= 86400):
        raise ValueError('Invalid external reply timeout')
    window = float(event['created_at']) + timeout
    # 事件已经 `done`（回复已提交、只是 journal 没写 receipt）时 `lease_until` 是 NULL；
    # 以前直接 float(None) → TypeError 逃出主循环 → 进程崩溃重启循环，一条新消息都不再处理
    # （2026-12-01 圆桌 P0）。
    lease_value = current.get('lease_until')
    if not isinstance(lease_value, (int, float)):
        return 0.0
    lease = float(lease_value)
    left = min(window, lease) - time.time()
    if left > 0:
        return left
    # 窗口已经过去，但**这条事件是重试**（刚领到的新租约）：把租约剩余时间当新窗口。
    # 这就是"延迟交付"：答案晚一点到，总比从来没有强（2026-12-01）。
    # 不这样做的话，重试第一秒就会算出负数 → 立刻 InsufficientTime → 白重试一次。
    retry_left = lease - time.time()
    return retry_left if retry_left > 0 else left


def escalation_body(ask, answer, payload):
    """本人私聊里看到的求助正文：问题一句话在前，上下文和"我先回了什么"在后。

    收件人是本人，不是提问方——所以他需要的是"谁问了什么、卡在哪、我回了什么"，
    而不是完整的对话抄送。
    """
    text = payload.get('text') if isinstance(payload, dict) else ''
    excerpt = ' '.join(str(text or '').split())[:200]
    said = ' '.join(str(answer or '').split())[:200]
    label = {'fact': '缺事实', 'decision': '缺决定', 'access': '缺权限',
             'ambiguity': '指令不清楚', 'uncertainty': '我拿不准'}.get(ask.get('needs'), '需要你确认')
    return '\n'.join(['【需要你出手】' + ask['question'], '',
                      '· 有人问到：' + (excerpt or '（消息无正文）'),
                      '· 我先回的：' + (said or '（没回）'),
                      '· 类型：' + label, '',
                      '要教我下次怎么办：**引用回复我这条**，写 A/B/C 或你自己的话。'
                      '（没引用我分不清你在答哪一条，30 分钟后这条就作废，不影响别的消息。）'])


def _action(call, argv, failure, fallback):
    """跑一个写盘动作，把"调用炸了"和"命令说没成"都折成 {ok: False, reason}。

    四个动作（记教材/撤教材/设提醒/撤提醒）的差别只有命令与失败说法，流程本身一模一样；
    分开写四遍的话，以后加第五个动作就会有人漏掉某种失败路径。
    """
    try:
        result = call(argv)
    except Exception:  # noqa: BLE001 - 写盘失败不能弄坏回复，原因进回执
        return {'ok': False, 'reason': failure}
    if not isinstance(result, dict) or result.get('ok') is not True:
        reason = result.get('reason') if isinstance(result, dict) else None
        return {'ok': False, 'reason': reason or fallback}
    return result


def add_teaching(call, event, teach):
    """把"模型判出这是教材"落盘（`teach add`，按来源消息 id 幂等）。

    为什么由运行时调 CLI 而不是让模型自己敲命令：写盘规矩（类型、长度、条数上限、幂等）
    只能有一份实现，在 `bridge/teach.py` 里；模型只提供 kind 与正文。
    返回值直接进回执：成功带条目号与档位，失败带原因——回执由这里说，模型正文不说。
    """
    payload = event.get('payload') if isinstance(event.get('payload'), dict) else {}
    message_id = payload.get('message_id') or event.get('dedupe_key')
    if not isinstance(message_id, str) or not message_id.startswith('om_'):
        return {'ok': False, 'reason': '没有来源消息 id，写不了'}
    argv = ['teach', 'add', '--kind', teach['kind'], '--text', teach['text'],
            '--message-id', message_id]
    if teach.get('name'):
        argv += ['--name', teach['name']]
    return _action(call, argv, '写入命令失败', '写入失败')


def revert_teaching(call, event, target):
    """撤回一条教材（`teach revert <id>` 或 `--last`），结果进回执。"""
    argv = ['teach', 'revert', '--last'] if target == 'last' else ['teach', 'revert', str(target)]
    return _action(call, argv, '撤回命令失败', '撤回失败')


def set_reminder(call, event, remind):
    """登记一条提醒（`remind add`，按来源消息 id 幂等），结果进回执。

    提醒落在 bridge 的库里、由服务心跳发出，而不是"在这个会话里睡一觉再发"：
    消费者会话随时会超时/重启，睡在进程里的定时器一定丢。
    """
    payload = event.get('payload') if isinstance(event.get('payload'), dict) else {}
    chat_id = payload.get('chat_id')
    message_id = payload.get('message_id') or event.get('dedupe_key')
    if not isinstance(chat_id, str) or not chat_id:
        return {'ok': False, 'reason': '这条消息没有会话 id，发不了提醒'}
    if not isinstance(message_id, str) or not message_id.startswith('om_'):
        return {'ok': False, 'reason': '没有来源消息 id，设不了提醒'}
    argv = ['remind', 'add', '--at', remind['at'], '--text', remind['text'],
            '--chat', chat_id, '--message-id', message_id]
    if remind.get('name'):
        argv += ['--name', remind['name']]
    return _action(call, argv, '提醒命令失败', '提醒没设上')


def cancel_reminder(call, event, key):
    """取消一条还没发的提醒（`remind cancel <名称或编号>`），结果进回执。"""
    return _action(call, ['remind', 'cancel', str(key)], '取消命令失败', '没有可取消的提醒')


def _clip(text, limit=40):
    text = ' '.join(str(text or '').split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def reply_body(reply):
    """本人派活时只复述目标，接单、执行和发送状态必须来自实际回执。"""
    if 'direct_work' in (reply.get('dropped') or []):
        return '这次没有直接执行任务。'
    work = reply.get('direct_work')
    if isinstance(work, dict) and work.get('summary'):
        # 目标在卡片解析时已有长度上限。再次硬截断会把金额或文件名截成另一个值。
        return '收到，任务是' + ' '.join(work['summary'].split()).rstrip('。') + '。'
    return reply['answer']


def action_receipts(record):
    """把这条消息真正做了什么，翻译成本人看得懂的几行（追加在回复正文末尾）。

    四要素里有两项只有写盘之后才知道：记在哪（档位 + 条目号）、怎么撤回（口令带条目号）。
    所以成败都由这几行说，模型正文不再承诺"记下了"——两处都说的结果，必有一处是假话。
    """
    lines = []
    dropped = record.get('dropped') or []
    if record.get('actions_skipped'):
        # 时间不够时跳过的可选动作也要说出来：宁可少做，不可假装做了。
        lines.append('· 本轮时间不够，记忆、提醒和任务等附加操作未执行。')
    if 'teach' in dropped:
        lines.append('· 没记上：判断出的记忆类型或正文不合规 —— 这句没生效。')
    elif record.get('teach'):
        teach_result = record.get('teach_result') or {}
        entry_id = teach_result.get('id')
        if teach_result.get('ok') and entry_id:
            name = teach_result.get('name') or entry_id
            lines.append('· 记在「%s」· %s ｜ 觉得不对，照平时那样 @ 我，说「忘掉 %s」'
                         % (teach_result.get('label') or '记忆', name, name))
        else:
            lines.append('· 没记上：%s —— 这句没生效，要重试就把这句话再发一遍。'
                         % _clip(teach_result.get('reason') or '写入失败', 60))
    if 'remind' in dropped:
        lines.append('· 提醒没设上：时间或内容没看懂 —— 这句没生效。')
    elif record.get('remind'):
        remind_result = record.get('remind_result') or {}
        if remind_result.get('ok'):
            lines.append('· 提醒设好了：%s（%s）｜ 不想提醒了，@ 我说「取消 %s」'
                         % (remind_result.get('fire_at') or '到点',
                            remind_result.get('when') or '',
                            remind_result.get('name') or _clip(remind_result.get('text'))))
        else:
            lines.append('· 提醒没设上：%s —— 要设就再说了个准确的时间。'
                         % (remind_result.get('reason') or '原因不明'))
    if 'remind_cancel' in dropped:
        lines.append('· 没取消：要取消哪条提醒我没看懂。')
    elif record.get('remind_cancel'):
        cancel_result = record.get('cancel_result') or {}
        if cancel_result.get('ok'):
            lines.append('· 提醒撤了：「%s」（原定 %s）—— 到点不响了。'
                         % (cancel_result.get('name') or _clip(cancel_result.get('text')),
                            cancel_result.get('fire_at') or '某个时间'))
        else:
            lines.append('· 没撤掉：%s' % (cancel_result.get('reason') or '原因不明'))
    if 'direct_work' in dropped:
        if record.get('task_card'):
            lines.append('· 同一请求同时要求审批和直接执行，已按审批流程处理。')
        else:
            lines.append('· 派活信息未通过校验。请确认操作对象、交付物和完成条件。')
    elif record.get('direct_work'):
        direct_result = record.get('direct_work_result') or {}
        if direct_result.get('ok'):
            number = direct_result.get('card_no')
            if direct_result.get('duplicate'):
                lines.append('· 这条请求已有任务记录，未重复创建。')
            elif not direct_result.get('work_queued') or not number:
                lines.append('· 已记录请求，尚未确认派发。')
            elif direct_result.get('work_scope') == 'worker':
                lines.append('· 任务 #%s 已排队，完成后会在这里回复。发「进度 %s」可查询。' % (number, number))
            else:
                lines.append('· 任务 #%s 需要人工接手，尚未自动执行。发「进度 %s」可查询。' % (number, number))
        else:
            lines.append('· 没派出去，请在工作台核对原因，暂未开始。')
    if 'task_card' in dropped:
        lines.append('· 卡片没起草：五段没写全或步骤过多 —— 这件事没发去请人批。')
    elif record.get('task_card'):
        card_result = record.get('task_card_result') or {}
        if card_result.get('ok'):
            lines.append('· 已登记，请等待负责人确认。')
        else:
            lines.append('· 任务登记未确认，暂未安排执行。')
    if 'teach_revert' in dropped:
        lines.append('· 没撤掉：撤回目标不合规 —— 那条记忆还在生效。')
    elif record.get('teach_revert'):
        revert_result = record.get('revert_result') or {}
        if revert_result.get('ok') and revert_result.get('id'):
            lines.append('· 撤了「%s」（%s：%s）—— 以后不按它办。'
                         % (revert_result.get('name') or revert_result['id'],
                            revert_result.get('label') or '记忆', _clip(revert_result.get('text'))))
        else:
            lines.append('· 没撤掉：%s' % _clip(revert_result.get('reason') or '那条记忆还在生效', 60))
    return lines


def escalate(call, event, ask, answer):
    """把求助发给本人私聊；同一事件只发一次（去重键 = 事件 id）。"""
    return call(['notify', '--dedupe-key', 'event:%s' % event['id'],
                 '--question-event', str(event['id']),
                 '--needs', str(ask.get('needs') or 'fact')],
                body=escalation_body(ask, answer, event.get('payload')))


def dispatch_direct(call, event, work):
    """把答复里的 ``direct_work`` 交给桥：建账并按 owner_direct 批准，回执附在答复里。"""
    payload = event.get('payload') if isinstance(event.get('payload'), dict) else {}
    chat_id = payload.get('chat_id')
    mid = payload.get('message_id')
    if not isinstance(chat_id, str) or not chat_id or not isinstance(mid, str) or not mid:
        return {'ok': False, 'error': 'payload has no chat_id/message_id'}
    try:
        return call(['task', 'direct', '--chat', chat_id, '--origin-mid', mid],
                    body=json.dumps(work, ensure_ascii=False))
    except Exception as error:  # noqa: BLE001 - 派活失败不能连累已发出的回复
        return {'ok': False, 'error': '%s: %s' % (type(error).__name__, str(error)[:200])}


def draft_card(call, event, card):
    """把答复里的 ``task_card`` 交给桥去起草：建账 + 私聊卡片 + 登记待答。

    为什么在"回复已提交"之后做：正文是主人/群友马上要看到的东西，卡片只是请求批准；
    起草失败最多是"这件事没请他批"，绝不能让已经写好的回复作废。失败记进 journal，
    不重试（重试会在私聊里发第二张卡）——真没发出去，回复末尾的 ``dropped`` 已经说了。
    """
    payload = event.get('payload') if isinstance(event.get('payload'), dict) else {}
    chat_id = payload.get('chat_id')
    mid = payload.get('message_id')
    if not isinstance(chat_id, str) or not chat_id or not isinstance(mid, str) or not mid:
        return {'ok': False, 'error': 'payload has no chat_id/message_id'}
    try:
        return call(['task', 'draft', '--chat', chat_id, '--origin-mid', mid,
                     '--question-event', str(event['id'])],
                    body=json.dumps(card, ensure_ascii=False))
    except Exception as error:  # noqa: BLE001 - 起草失败不能连累已发出的回复
        return {'ok': False, 'error': '%s: %s' % (type(error).__name__, str(error)[:200])}


def _timeout_counter_path(state, event_id):
    return Path(state) / 'timeouts' / ('%s.json' % int(event_id))


def _bump_timeout_count(state, event_id):
    """按 event id 累加"超时次数"（跨 claim_token 稳定）。返回累加后的值。"""
    path = _timeout_counter_path(state, event_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        current = int(json.loads(path.read_text()).get('count') or 0)
    except (OSError, ValueError, TypeError):
        current = 0
    current += 1
    atomic_json(path, {'event_id': int(event_id), 'count': current})
    return current


def _is_timeout(error):
    """这个异常是不是"时间不够"（`consumer_safety.AgentTimeout`）？

    只认类型、不匹配字符串：适配器可能包一层，但类型会跟着走。
    """
    try:
        from consumer_safety import AgentTimeout
    except Exception:  # noqa: BLE001 - 老副本没有这个类型：退回字符串判据
        text = ('%s' % (error,)).lower()
        return 'timed out' in text or 'stalled' in text
    return isinstance(error, AgentTimeout)


def _late_notice(call, event, attempt):
    """超时重试时说一句"还在想"（私聊本人，走 notify 的去重与小时上限）。"""
    try:
        call(['notify', '--dedupe-key', 'late:%s:%d' % (event['id'], attempt)],
             body='这条比平时想得久，我换个窗口接着想（第 %d 次重试）；想好了直接回你，不用再问。'
                  % attempt)
    except Exception:  # noqa: BLE001 - 进度通知失败不能影响重试
        pass


def notice_failure(call, event, reason):
    """答不上来时提醒本人；这类通知是尽力而为，失败不能影响 fail 本身。"""
    payload = event.get('payload') if isinstance(event.get('payload'), dict) else {}
    excerpt = ' '.join(str(payload.get('text') or '').split())[:200]
    # 教材私聊里没有第二套规则兜底了（2026-11-06）：判读只有模型这一条路，失败就把话说清楚，
    # 让他重说一遍——bridge 不再替他"猜一个候选"塞进槽里等确认。
    if payload.get('self_intent') == 'infer':
        hint = '把这句话再发一遍就行（这次重新判）。'
    else:
        hint = '要给我提示：**引用回复我这条**，或者直接在群里回那条消息；我拿到你说的再处理。'
    body = '\n'.join(['【没能答上】有人 @ 你，这条我没答完（' + reason + '）。', '',
                       '· 原话：' + (excerpt or '（消息无正文）'), '', hint])
    try:
        call(['notify', '--dedupe-key', 'fail:%s:%s' % (event['id'], reason)], body=body)
        return True
    except Exception:  # noqa: BLE001 - 通知失败绝不能让事件本身卡住
        return False


def reply_arguments(name, event, task):
    """拼 `events reply` 的参数；台账更新只带真的出现了的开关。

    字段的取舍与校验已经在 ``consumer_safety.normalize_task_update`` 里做完，这里只负责
    "有就带上、没有就不带"，不再解释一遍语义——同一件事有两处判断，早晚会分叉。
    """
    argv = ['reply', '--consumer', name, '--event', str(event['id']),
            '--claim-token', event['claim_token']]
    if not isinstance(task, dict):
        return argv
    for key, flag in (('id', '--task-id'), ('state', '--task-state'),
                      ('note', '--task-note'), ('open_question', '--task-question')):
        value = task.get(key)
        if isinstance(value, str) and value:
            argv += [flag, value]
    artifacts = task.get('artifacts')
    if isinstance(artifacts, list) and artifacts:
        argv += ['--task-artifacts-json', json.dumps(artifacts, ensure_ascii=False)]
    return argv


def process(call, name, state, event, generate, stop_event):
    """处理一条事件：外面只包一层"答得慢就先应一声"，其余逻辑原样在 ``_process``。

    提醒的生命周期必须包住整个处理（包括失败、放弃、异常退出）：线程在 ``finally`` 里
    一定被收掉——``tests/conftest.py`` 会把任何残留线程判红，这是本仓的线程纪律。
    """
    notice = SlowNotice(call, name, event).start()
    try:
        return _process(call, name, state, event, generate, stop_event, notice)
    finally:
        notice.finished()


def _process(call, name, state, event, generate, stop_event, notice=None):
    path = attempt_path(state, event)
    if path.exists():
        record = json.loads(path.read_text())
        if record.get('event_id') != event['id'] or record.get('claim_token') != event['claim_token']:
            raise ValueError('Journal identity mismatch')
    else:
        record = {'event_id': event['id'], 'claim_token': event['claim_token']}
        atomic_json(path, record)
    if record.get('receipt') or record.get('abandoned'):
        return
    current = current_event(call, name, event)
    if current is None:
        record['abandoned'] = True
        atomic_json(path, record)
        return
    if 'answer' not in record:
        if current['state'] == 'done':
            record['abandoned'] = True
            atomic_json(path, record)
            return
        if stop_event.is_set():
            return  # Keep this live claim for restart; do not mark it abandoned.
        remaining = remaining_seconds(call, event, current)
        budget = answer_budget(remaining)
        # 门槛用**最小**预算算：只要还能给到 ANSWER_MIN_SECONDS，就值得试一把（答一句比不回强）。
        if (current['state'] != 'leased'
                or remaining <= ANSWER_MIN_SECONDS + SUBMIT_RESERVE_COMMANDS * COMMAND_TIMEOUT_SECONDS):
            call(['fail', '--consumer', name, '--event', str(event['id']),
                  '--claim-token', event['claim_token'], '--error', 'InsufficientTime'])
            record['abandoned'] = True
            atomic_json(path, record)
            notice_failure(call, event, 'InsufficientTime')
            return
        payload = event.get('payload')
        if event.get('kind') != 'message' or not isinstance(payload, dict):
            raise ValueError('Expected a message payload')
        try:
            # 只有群消息可以"不回"：私聊对本人沉默等于失联（见 finalize_reply 的 allow_skip）。
            allow_skip = payload.get('chat_type') == 'group'
            reply = finalize_reply(_ask(generate, payload, event, stop_event, budget),
                                   allow_skip=allow_skip, source=payload.get("text"))
            # 教材只从"主人的私聊判读"这一条入口学：其他来源（群里、别人、转发）一律丢弃。
            # 写教材是**长期行为污染**，比多发一句话危险得多（圆桌 P0-1）。
            if payload.get('self_intent') != 'infer':
                # 注意循环变量别叫 name：`name` 是本进程的消费者名，被覆盖后
                # `current_event(call, name, …)` 会认不出自己的租约（真被这个坑咬过一次）。
                for field in ('teach', 'teach_revert'):
                    if reply.get(field) is not None:
                        reply[field] = None
                        reply.setdefault('dropped', []).append(field)
            if isinstance(payload, dict) and payload.get('self_intent') == 'infer':
                # 教材私聊里这条回复本身就是给本人看的：再发一条私聊求助只是同一件事说两遍。
                # 要问的话，模型直接写在正文里（见 agent_prompt 的判读段）。
                reply['ask_owner'] = None
        except Exception as error:
            if stop_event.is_set():
                return  # Adapter cancellation is not an Agent failure.
            if _is_timeout(error):
                # **延迟交付**：时间不够 ≠ 答不了。换一个新窗口再想一次（最多 MAX_TIMEOUT_RETRIES 次），
                # 每次重试都是新租约 → `remaining_seconds` 按租约给新窗口（见上）。
                # 不给本人发"没能答上"——他只会收到一条"还在想"的进度，然后要么等到答案、
                # 要么在重试用尽时收到一次明确的失败说明。
                # 计数必须**按 event id** 存：journal 目录名含 claim_token，重试会换新目录，
                # 记在 record 里永远从 0 数到 1，`MAX_TIMEOUT_RETRIES` 与"losing"分支都不可达
                # （2026-12-01 圆桌 P1）。
                timeouts = _bump_timeout_count(state, event['id'])
                record['timeouts'] = timeouts
                atomic_json(path, record)
                exhausted = timeouts > MAX_TIMEOUT_RETRIES
                if exhausted:
                    logging.warning('event %s timed out %d times; giving up', event['id'], timeouts)
                    if current_event(call, name, event) is not None:
                        call(['fail', '--consumer', name, '--event', str(event['id']),
                              '--claim-token', event['claim_token'],
                              '--error', 'AgentTimeout', '--permanent'])
                    notice_failure(call, event, 'AgentTimeout')
                    record['abandoned'] = True
                    atomic_json(path, record)
                    return
                logging.info('event %s timed out (attempt %d/%d); retrying with a fresh window',
                             event['id'], timeouts, MAX_TIMEOUT_RETRIES + 1)
                _late_notice(call, event, timeouts)
                if current_event(call, name, event) is not None:
                    call(['fail', '--consumer', name, '--event', str(event['id']),
                          '--claim-token', event['claim_token'],
                          '--error', 'AgentTimeout', '--retry-delay', '2'])
                return
            if current_event(call, name, event) is not None:
                call(['fail', '--consumer', name, '--event', str(event['id']),
                      '--claim-token', event['claim_token'], '--error', 'AgentFailed'])
            record['abandoned'] = True
            atomic_json(path, record)
            notice_failure(call, event, 'AgentFailed')
            return
        # 正文、私聊求助和台账更新一起落盘：崩溃恢复后既不会重新生成，也不会把同一个问题
        # 问两遍，更不会漏报这一步的任务状态（reply 是幂等的，重复提交只得到 duplicate）。
        record['answer'] = reply_body(reply)
        if reply.get('skip'):
            record['skip'] = reply['skip']
        record['ask_owner'] = reply.get('ask_owner')
        record['task'] = reply.get('task')
        record['task_card'] = reply.get('task_card')
        record['direct_work'] = reply.get('direct_work')
        record['teach'] = reply.get('teach')
        record['teach_revert'] = reply.get('teach_revert')
        record['remind'] = reply.get('remind')
        record['remind_cancel'] = reply.get('remind_cancel')
        record['dropped'] = reply.get('dropped') or []
        atomic_json(path, record)
    if stop_event.is_set():
        return  # Saved answer is recovered after restart if this claim is still valid.
    current = current_event(call, name, event)
    if current is None:
        record['abandoned'] = True
        atomic_json(path, record)
        return
    if current['state'] == 'done':
        # 事件已经 done：说明桥那边**已经接受过**这条回复，只是 journal 的 receipt 没落盘。
        # 不要算窗口（lease_until 是 NULL）、也不要补做可选动作（会重复记教材/提醒）；
        # 但可以**幂等补提交一次**拿到 duplicate 回执，证明"确实已经在队列里"。
        record.pop('submit_error', None)
        if record.get('receipt') is None and record.get('answer'):
            try:
                retry = call(reply_arguments(name, event, record.get('task')),
                             body=record['answer'])
                record['receipt'] = retry if isinstance(retry, dict) else {'ok': True}
            except Exception as error:  # noqa: BLE001 - 补提交失败就只记 recovered
                record['receipt'] = {'ok': True, 'recovered': True,
                                     'note': type(error).__name__}
        elif record.get('receipt') is None:
            record['receipt'] = {'ok': True, 'recovered': True}
        atomic_json(path, record)
        return
    if current['state'] == 'leased' and remaining_seconds(call, event, current) <= COMMAND_TIMEOUT_SECONDS:
        # Keep the answer; a late reply must fail closed, and no new token is borrowed.
        return
    # 可选动作按实际条数预留：剩的时间不够就跑回复，别让"教材/提醒"把答复挤掉。
    optional = [key for key in OPTIONAL_ACTION_KEYS if record.get(key)]
    # 只有真的有可选动作时才多问一次窗口（否则每轮多一次 CLI 调用，纯浪费）
    remaining_now = remaining_seconds(call, event, current) if optional else None
    if optional and remaining_now <= (len(optional) + 1) * COMMAND_TIMEOUT_SECONDS:
        record['actions_skipped'] = len(optional)
        if not record.get('actions_skipped_noted'):
            record['actions_skipped_noted'] = True
            record.setdefault('dropped', []).append('side_actions')
        atomic_json(path, record)
    skip_actions = bool(record.get('actions_skipped'))
    if record.get('skip'):
        # 「这条不用回」的收尾和回复一样只有一条实现：bridge 那边把事件 done、消息记 ignored，
        # 一个消息都不发。跳过不产生回执，也不需要署名。
        results = record.get('skip_result')
        if results is None:
            results = call(['skip', '--consumer', name, '--event', str(event['id']),
                            '--claim-token', event['claim_token'],
                            '--reason', record['skip']])
            if results.get('ok') is True:
                record['skip_result'] = results      # 只缓存成功
                atomic_json(path, record)
        if results.get('ok') is not True:
            # 失败不要缓存（以前连 {'ok': False} 一起落盘 → 之后每次都直接 raise，skip 永久卡死）
            notice_failure(call, event, 'SkipRejected')
            record['abandoned'] = True
            atomic_json(path, record)
            return
        record['receipt'] = results
        atomic_json(path, record)
        return
    # 先把动作做完、拿到条目号，再发回复：回执里的"记在哪、怎么撤"只有写盘之后才知道。
    # 反过来（先回后写）就只能在正文里承诺"记下了"，而写失败时那句已经发出去了。
    # 两个动作各自幂等（记按来源消息 id、撤按条目 id 或 last），崩在中途重放不会做两遍。
    if record.get('teach_revert') and 'revert_result' not in record and not skip_actions:
        record['revert_result'] = revert_teaching(call, event, record['teach_revert'])
        atomic_json(path, record)
    if record.get('remind_cancel') and 'cancel_result' not in record and not skip_actions:
        record['cancel_result'] = cancel_reminder(call, event, record['remind_cancel'])
        atomic_json(path, record)
    if record.get('teach') and 'teach_result' not in record and not skip_actions:
        record['teach_result'] = add_teaching(call, event, record['teach'])
        atomic_json(path, record)
    # 回执单独传，不拼进正文：bridge 负责把署名放在正文和回执之间（落款不能夹在附注中间）。
    # 走文件而不是 argv：正文因为同样的理由只从 stdin/文件读，回执里有教材名称，也不该进 ps。
    if record.get('remind') and 'remind_result' not in record and not skip_actions:
        record['remind_result'] = set_reminder(call, event, record['remind'])
        atomic_json(path, record)
    if record.get('direct_work') and 'direct_work_result' not in record and not skip_actions:
        # 主人自己下的写活：免批准但必须走干活端。派失败不抛错（回复照发，回执里说明），
        # 否则一件"没派出去"的活会把已经写好的答复也拖下水。
        record['direct_work_result'] = dispatch_direct(call, event, record['direct_work'])
        atomic_json(path, record)
    if record.get('task_card') and 'task_card_result' not in record and not skip_actions:
        # 和教材/提醒同理：起草结果要出现在回执里（"卡已发你私聊"），所以必须在发回复之前做完。
        # 起草失败不抛错（draft_card 自己咽下），回复照发——卡片是请求批准，不是回复本身。
        record['task_card_result'] = draft_card(call, event, record['task_card'])
        atomic_json(path, record)
    receipts = action_receipts(record)
    argv = reply_arguments(name, event, record.get('task'))
    if (event.get('payload') or {}).get('chat_type') == 'group':
        action = 'answer'
        for field, outcome in [('direct_work','direct'), ('task_card','card')]:
            if record.get(field) or field in (record.get('dropped') or []):
                action = outcome if (record.get(field + '_result') or {}).get('ok') else 'unconfirmed'
                break
        if action == 'answer' and record.get('ask_owner'):
            action = 'clarify'
        argv += ['--route-outcome', action]
    if receipts:
        receipt_path = attempt_path(state, event).with_suffix('.receipt')
        receipt_path.write_text('\n'.join(receipts) + '\n')
        argv += ['--receipt-file', str(receipt_path)]
    try:
        receipt = call(argv, body=record['answer'])
    except Exception as error:  # noqa: BLE001 - 提交失败必须让人知道，不能只留一行循环日志
        # **不标 abandoned**：提交结果未知时要保留答案与租约等重试（journal 里的 answer 还在）。
        # 通知走 notify 的去重（同一事件只发一次），所以重试不会刷屏。
        try:
            notice_failure(call, event, 'ReplySubmitFailed')
        except Exception:  # noqa: BLE001
            pass
        failures = int(record.get('submit_failures') or 0) + 1
        record['submit_failures'] = failures
        record['submit_error'] = type(error).__name__
        atomic_json(path, record)
        if failures >= MAX_SUBMIT_FAILURES:
            # 一直提交不上去：交给人工并**放弃这条**，否则主循环永远先处理它 → 后续消息全饿死。
            try:
                notice_failure(call, event, 'ReplySubmitFailed')
            except Exception:  # noqa: BLE001
                pass
            record['abandoned'] = True
            atomic_json(path, record)
            logging.error('event %s 提交连续失败 %d 次，已放弃', event['id'], failures)
            return
        raise
    if receipt.get('ok') is not True:
        try:
            notice_failure(call, event, 'ReplyRejected')
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError('Bridge did not accept the reply')
    if notice is not None:
        # 回复已经进队列：从现在起不再补"收到/还在看"，否则人先看到回执、又看到一句迟到的话。
        notice.finished()
    if record.get('ask_owner') and not record.get('task_card_result', {}).get('ok') and not record.get('escalated'):
        # 回复已经提交成功，再私聊求助；求助失败只记一笔，不能把已发出的回复算成失败。
        try:
            record['escalated'] = escalate(call, event, record['ask_owner'], record['answer'])
        except Exception:  # noqa: BLE001 - 同理：私聊是尽力而为
            record['escalated'] = {'ok': False}
    record['receipt'] = receipt  # duplicate=true is a normal idempotent receipt.
    atomic_json(path, record)
    # reply atomically marks the message event done. Do not ack it.


def main(build_agent, default_consumer=None, default_kind='other'):
    require_posix_runtime()  # before argparse/default_home touches the filesystem
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--consumer', required=default_consumer is None, default=default_consumer,
                        help='Unique name for this Agent')
    parser.add_argument('--kind', choices=('dsh', 'codex', 'other'), default=default_kind)
    parser.add_argument('--home', type=Path, default=default_home())
    parser.add_argument('--workspace', default=os.environ.get(WORKSPACE_ENV) or None,
                        help='Agent 工作空间（绝对路径）：可检索、执行并修改该目录，默认用私有临时目录')
    parser.add_argument('--check', action='store_true',
                        help='Validate the Agent adapter without registering or claiming')
    args = parser.parse_args()
    workspace = resolve_workspace(args.workspace)
    if workspace:
        os.environ[WORKSPACE_ENV] = workspace
    else:
        os.environ.pop(WORKSPACE_ENV, None)
    generate = build_agent(args.home)  # Fail before register/claim until this Agent is implemented.
    if not callable(generate):
        raise TypeError('build_agent() must return a callable')
    if args.check:
        report = capabilities_report('replier')
        print('Agent adapter is callable; no bridge event was claimed%s; capabilities=%s'
              % ('; workspace=%s' % workspace if workspace else '',
                 json.dumps(report['capabilities'], ensure_ascii=False)))
        return
    binary = args.home / 'bin/feishu-bridge'
    identity = identity_at_start(args.home)
    if identity is None:
        # 没有可读的 config.json 就没有"该以谁的身份回复"：与其在门禁里空转刷日志，
        # 不如立刻失败并告诉人下一步（安装没跑、home 指错、配置文件坏了）。
        raise SystemExit('读不到 %s 里的 target_open_id：先运行 install.py 完成安装，'
                         '或用 --home 指向正确的 bridge home' % (args.home / 'config.json'))
    state = args.home / 'consumer-state' / args.consumer
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    state.chmod(0o700)
    lock_path = state / 'consumer.lock'
    stop_event = threading.Event()

    def stop(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    if fcntl is None:  # Defensive: require_posix_runtime() already rejects native Windows.
        raise SystemExit('fcntl is required: run this consumer in WSL2/Linux or macOS')
    with lock_path.open('a') as lock:
        lock_path.chmod(0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        def call(argv, body=None):
            return command(binary, args.home, argv, body)

        call(['register', '--consumer', args.consumer, '--kind', args.kind]
             + (['--release', _LOADED_RELEASE] if _LOADED_RELEASE else []))
        gated = None
        while not stop_event.is_set():
            reason = runtime_gate(args.home, identity)
            if reason:
                if reason != gated:  # 只在门禁切换时说一次，别刷日志
                    print('consumer gated: ' + reason, flush=True)
                    gated = reason
                stop_event.wait(POLL_SECONDS)
                continue
            gated = None
            try:
                pending = None
                for path in sorted(state.glob('*/*/attempt.json')):
                    saved = json.loads(path.read_text())
                    if not saved.get('receipt') and not saved.get('abandoned'):
                        pending = path
                        break
                if pending is not None:
                    record = json.loads(pending.read_text())
                    listing = call(['list', '--consumer', args.consumer, '--limit', '200'])
                    event = next((e for e in listing.get('events', [])
                                  if e.get('id') == record['event_id'] and
                                  e.get('claim_token') == record['claim_token']), None)
                    if event is None:
                        record['abandoned'] = True
                        atomic_json(pending, record)
                    else:
                        process(call, args.consumer, state, event, generate, stop_event)
                else:
                    # A claim may have committed even if its CLI response was lost.
                    # Recover our unjournaled lease before claiming anything new.
                    owned = call(['list', '--consumer', args.consumer, '--state', 'leased', '--limit', '200'])
                    leases = [event for event in owned.get('events', [])
                              if event.get('kind') == 'message' and event.get('state') == 'leased' and
                              event.get('consumer') == args.consumer and
                              event.get('lease_until', 0) > time.time()]
                    if leases:
                        process(call, args.consumer, state, leases[-1], generate, stop_event)
                    else:
                        result = call(['claim', '--consumer', args.consumer, '--kind', 'message',
                                       '--limit', '1', '--lease', str(LEASE_SECONDS)])
                        for event in result.get('events', []):
                            process(call, args.consumer, state, event, generate, stop_event)
            except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
                # Log only the exception type. Inspect bridge status for queue state.
                print('consumer loop error: ' + type(error).__name__, flush=True)
            if not stop_event.is_set():
                time.sleep(POLL_SECONDS)
