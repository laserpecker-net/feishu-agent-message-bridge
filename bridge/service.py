import fcntl
import hashlib
import json
import logging
from . import personal as controls
from logging.handlers import RotatingFileHandler
from pathlib import Path
import os
import shutil
import signal
import tempfile
import threading
import time

from .reply import owner_name_at, render_reply
from .store import Store, reply_uuid

#: 附件登记里的摘要必须是 64 位十六进制（与 consumer_safety 的判定同一形状）。
_SHA256_RE = __import__('re').compile(r'^[0-9a-f]{64}$')


def _path_key(path):
    """比较两个路径用：先归一，再在 Windows 上按大小写不敏感折叠。

    为什么不能直接比字符串（2026-11-20 真机踩过的同类事故）：WSL2 上同一个目录可以写成
    ``/mnt/c/work`` 与 ``C:\\work``，DrvFs 还不区分大小写。字形不同就判"不在允许根下"，
    结果是**该发的文件被永久拒发**（fail_outbox(permanent=True) 不重试）。
    """
    key = os.path.normcase(os.path.realpath(str(path)))
    return key
from . import commands as command_table
from . import help as help_manual
from . import desk, experience, hold
from . import teach as teach_log
from . import inbound as inbound_files
from .identity import build_identity
from .transport import (Transport, TransportError, mentioned, message_text, message_version,
                        verify_reply_reason)

#: Worker 线程名 = 「进程起来之后应该活着的东西」的**唯一**答案。
#: 验收脚本（`dist/wsl2/wsl/verify.sh`）从这一行读，而不是自己抄一份名单：抄一份就会在
#: worker 增减时让「旧包验新代码」假红（2026-11-05 真机：旧 verify.sh 断言 4 个、代码只有 3 个）。
WORKER_NAMES = ('collector', 'details', 'sender', 'knowledge')

# P1-02/P1-03: the collector must be able to recover its search window and must never
# pin itself to a poisoned cursor forever.
WINDOW_DEFAULT_MS = 86400000
WINDOW_FLOOR_MS = 600000
#: 飞书搜索的时间区间只到**秒**（`transport.search` 用 ISO 秒；真机 2026-11-06：带毫秒会被
#: 直接拒）。所以区间短于 1 秒时，两端截断成同一个时刻，请求必被拒——而"拒了但边界看着合法"
#: 就是死循环：每一拍拿同一对边界问、每一拍被拒，消息一条也搜不到。
MIN_SCAN_SPAN_MS = 1000
WINDOW_GROWTH_SUCCESSES = 5
MAX_SCAN_FAILURES = 5


def atomic_json(path, value):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2))
    temp.chmod(0o600)
    temp.replace(path)


def _release_from(path):
    parts = list(Path(path).resolve().parts)
    for index in range(len(parts) - 2):
        if parts[index] == 'releases' and parts[index + 2] == 'bridge':
            return parts[index + 1]
    return None


# Resolved once at import: the launcher imports the package through the `current` symlink,
# so resolving `__file__` on every call would report a *newly installed* release while the
# process still runs the old code — `status.update_pending` would then never fire.
_LOADED_RELEASE = _release_from(__file__)


def running_release(path=None):
    """P2-22: identify the release directory this module was installed from, if any."""
    if path is None:
        return _LOADED_RELEASE
    return _release_from(path)


def _usable_bounds(scan):
    """游标能不能直接拿去问：至少 1 秒宽（否则截到秒后两端同一时刻，飞书必拒）。"""
    start, end = scan.get('start_ms'), scan.get('end_ms')
    return (isinstance(start, int) and isinstance(end, int)
            and end - start >= MIN_SCAN_SPAN_MS)


def scan_bounds(epoch, position, target, width, origin=None):
    floor = max(epoch, origin or epoch)
    start = max(floor, position - min(300000, width // 2))
    # P2-11: a backward wall-clock jump can put the watermark ahead of "now"; without this
    # clamp begin_scan would receive end < start and fail on every single tick.
    # 但回拨幅度不得超过 epoch：挂起/首次激活的时间下界是硬边界，扫描不许越过它去
    # 回补关闭窗口（否则 release 之后仍会把下班期间的消息捞回来）。
    if start >= target:
        start = max(floor, target - max(1000, width // 2))
    end = min(target, start + width)
    if end <= start:
        end = start + 1000
    return start, end


#: 「这个会话发不出去」的记账键（meta，不是 config.json）。
#:
#: 2026-12-07 真机：跨租户**外部群**里以用户身份发消息被平台拒（``access denied ... restricted
#: by tenant policy``）；同一天 13 个**内部**群、几百条发送全部成功，只有那个外部群一条都发不出去。
#: 这类拒绝是**环境事实**，不是攒几次就能好的：继续重试只会得到一串 ``needs_attention`` 和
#: 一串"没能发出去"的提醒。所以记进 meta（观测结果），人用 ``feishu-bridge chats --allow`` 清掉
#: （飞书侧放开之后）。放 config.json 会把它伪装成"人的意愿"，而且每次都要重启才生效。
SEND_DENIED_KEY = 'send_denied_chats'


def send_denied_chats(store):
    """这个桥记录过的「发送被平台拒绝」会话集合（读不出/形状不对一律当空集）。"""
    raw = store.meta(SEND_DENIED_KEY) or []
    if not isinstance(raw, (list, tuple)):
        return set()
    return {item for item in raw if isinstance(item, str) and item.startswith('oc_')}


def looks_like_send_denial(error):
    """这条错误是不是"平台不让发"（权限/租户策略），而不是网络抖动或限流。

    只认平台的原话：``access denied`` / ``permission denied``。**不认** rate_limit、
    不认超时——那些重试是有意义的，把它们当永久拒绝会让一次抖动永久闭嘴。
    """
    message = str(error or '').lower()
    return 'access denied' in message or 'permission denied' in message


def self_chat_ids(config):
    """Chats where the owner's own @-mentions are treated as commands (opt-in).

    Only explicit `oc_...` chat IDs are accepted; anything else is ignored so a typo
    cannot silently turn on self-message handling for every chat.
    """
    value = config.get('self_chat_ids') if isinstance(config, dict) else None
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return set()
    return {item for item in value if isinstance(item, str) and item.startswith('oc_')}


class Service:
    def __init__(self, home, config):
        self.home, self.config = Path(home), dict(config)
        self.stop = threading.Event()
        self.authenticated = threading.Event()
        self.store = Store(self.home / 'state.sqlite3')
        # 身份由工厂按 config.identity.mode 实例化（一台机器一种身份，见设计稿 §5）
        self.transport = build_identity(self.config, self.stop)
        self.identity = {}
        self.health_lock = threading.Lock()
        self.health = {'started_at': time.time(), 'last_search_at': 0, 'last_inventory_at': 0, 'errors': {}}
        self.threads = []
        self._external = {}
        self._external_key = None
        # 挂起开关：状态文件按 mtime+size 缓存；控制通道每 30s 轮询一次自聊会话。
        self._hold = {}
        self._hold_key = None
        self._was_held = False
        self._control_last = 0.0
        self._control_seen = {}
        self._control_order = []
        self._control_lock = threading.Lock()
        # 命令引导语的节流：同一个私聊里最短 5 分钟提醒一次，不刷屏。
        self._guide_at = {}
        # 私聊通道：没写过 teach.json 就默认开通（会话自己认），所以要记住上次尝试的时间。
        self._self_channel_try_at = 0.0
        self._p2p_ok = None
        self._p2p_checked_at = 0.0
        # 入站附件的清理节奏（每小时一次；入站目录按天保留，见 bridge/inbound.py）。
        self._inbound_clean_at = 0.0
        # 授权探测缓存（能力快照与教材通道共用一次子进程，见 capability_snapshot）
        self._scopes = None
        self._scopes_error = ''
        self._scopes_at = 0.0

    def error(self, stage, error):
        message = '%s: %s' % (type(error).__name__, str(error)[:700])
        logging.warning('%s %s', stage, message)
        with self.health_lock:
            self.health['errors'][stage] = {'at': time.time(), 'message': message}
        if isinstance(error, TransportError) and error.kind == 'authorization':
            self.authenticated.clear()

    def success(self, stage, timestamp=None):
        with self.health_lock:
            self.health['errors'].pop(stage, None)
            if timestamp:
                self.health[timestamp] = time.time()

    def enabled(self):
        try:
            current = json.loads((self.home / 'config.json').read_text())
            return (current.get('sending_enabled') is True and controls.allowed(current, 'receive')
                    and current.get('target_open_id') == self.config['target_open_id'])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            # P2-10: a broken/torn config must never silently kill a worker thread.
            return False

    # --- 挂起开关（hold / release）------------------------------------------
    # 语义与验收见 docs/bridge-hold-switch-requirements.md。要点：挂起期间零采集、零入队、
    # 零回复；恢复时把 service_epoch_ms 前移到恢复时刻，让关闭窗口永久不参与回溯。
    def hold_state(self):
        """读取 home/hold.json（mtime+size 缓存）。缺失或损坏时 fail-open。"""
        path = self.home / hold.HOLD_FILE
        try:
            stat = path.stat()
        except OSError:
            self._hold, self._hold_key = {'active': False}, None
            return self._hold
        key = (stat.st_mtime_ns, stat.st_size)
        if self._hold_key != key:
            try:
                loaded = json.loads(path.read_text())
            except (OSError, ValueError):
                loaded = None
            if not isinstance(loaded, dict):
                logging.warning('hold state unreadable; failing open (bridge keeps running)')
                loaded = {'active': False}
            self._hold, self._hold_key = loaded, key
        return self._hold

    def held(self):
        return bool(self.hold_state().get('active'))

    def sync_hold(self, now):
        """应用挂起状态迁移：进入→作废全部积压；退出→前移时间下界并清残留。"""
        state = self.hold_state()
        if state.get('active'):
            since = hold._as_int(state.get('since_ms')) or int(now * 1000)
            if since > (self.store.meta('hold_entry_applied_ms') or 0):
                dropped = self.store.drop_pending(now, error='Bridge held')
                total = (self.store.meta('hold_dropped_total') or 0) + dropped
                self.store.set_meta('hold_dropped_total', total)
                self.store.set_meta('hold_dropped_current', dropped)
                self.store.set_meta('hold_entry_applied_ms', since)
                self.store.set_meta('hold_since_ms', since)
                # 指令游标从挂起时刻开始，重启后不会把历史里的"上班"捞出来误恢复。
                self.store.set_meta('control_cursor_ms', state.get('control_at_ms') or since)
                logging.info('hold engaged since=%s dropped=%s', hold.clock(since), dropped)
                self._hold = dict(state)
            return
        release = hold._as_int(state.get('last_release_at_ms')) or 0
        if release > (self.store.meta('hold_release_applied_ms') or 0):
            dropped = self.store.drop_pending(now, error='Bridge held')
            total = (self.store.meta('hold_dropped_total') or 0) + dropped
            self.store.set_meta('hold_dropped_total', total)
            self.store.set_meta('hold_dropped_current',
                                (self.store.meta('hold_dropped_current') or 0) + dropped)
            self.store.apply_release_floor(release)
            self.store.set_meta('hold_release_applied_ms', release)
            logging.info('hold released at=%s dropped_extra=%s', hold.clock(release), dropped)

    def enter_hold(self, by, now, reason=None, *, chat_id=None, mid=None, created=None):
        state = hold.read_state(self.home)
        if state.get('active'):
            return '已在挂起中（自 %s）。' % hold.clock(state.get('since_ms'))
        payload = dict(hold.default_state())
        payload.update({'active': True, 'since_ms': int(now * 1000), 'by': by, 'reason': reason,
                        'control_chat_id': chat_id, 'control_mid': mid, 'control_at_ms': created})
        hold.write_state(self.home, payload)
        self._hold_key = None
        self.sync_hold(now)
        return hold.hold_notice(payload)

    def release_hold(self, by, now, *, mid=None, created=None):
        state = hold.read_state(self.home)
        if not state.get('active'):
            return '未处于挂起状态。'
        state.update({'active': False, 'last_release_at_ms': int(now * 1000), 'released_by': by, 'control_mid': mid,
                      'control_at_ms': created})
        hold.write_state(self.home, state)
        self._hold_key = None
        self.sync_hold(now)
        dropped = self.store.meta('hold_dropped_current') or 0
        return hold.release_notice(dropped, since=state.get('since_ms'))

    def control_tick(self, now):
        """正常时轮询白名单。挂起时也检查教材私聊和进入挂起的本人会话。"""
        chats = sorted(self.control_chat_ids() if self.held() else self_chat_ids(self.config))
        if not chats:
            return
        interval = self.config_seconds('hold_control_poll_seconds', 30)
        if now - self._control_last < interval:
            return
        self._control_last = now
        end_ms = int(now * 1000)
        cursor = self.store.meta('control_cursor_ms') or 0
        start_ms = int(cursor) if cursor and self.held() else max(int(cursor), end_ms - 300000)
        failed = False
        advanced = end_ms
        for chat in chats:
            try:
                # 新登记私聊的推送可能比上一轮轮询晚到，先从这次挂起的起点核对。
                channel = self.store.meta('hold_owner_channel') or {}
                first = (self.held() and chat == channel.get('chat')
                         and channel.get('since') == self.hold_state().get('since_ms')
                         and self.store.meta('hold_owner_checked') != channel)
                lower = min(start_ms, channel['since']) if first and channel.get('since') else start_ms
                messages, complete = self.transport.chat_messages(chat, lower, end_ms)
                if first and complete:
                    self.store.set_meta('hold_owner_checked', channel)
            except Exception as error:
                failed = True
                self.error('control', error)
                continue
            for message in messages:
                try:
                    self.handle_control_message(message, now)
                except Exception as error:
                    self.error('control', error)
            if not complete:
                # 只读到一部分：游标停在已读到的位置，下一拍从这里继续，不能推到窗口末尾。
                read_to = max([int(message.get('create_time') or 0) for message in messages] or [0])
                advanced = min(advanced, read_to or start_ms)
                logging.warning('control window incomplete chat=%s read=%d', chat, len(messages))
        if not failed:
            self.store.set_meta('control_cursor_ms', advanced)
            self.success('control')

    def send_manual(self, chat_id, mid, now):
        """把说明书按序发出去：同一消息 id 一组 say，``seq`` 递增，重放不重发。

        走 ``store.announce``——与批准回执同一条发送路径（出口仍然唯一），
        只是它不要求"注册成消费者"：桥自己说一句说明书，不该在 consumer 列表里多一个幽灵。
        """
        pieces = help_manual.chunks()
        for index, body in enumerate(pieces, 1):
            self.store.announce(now, body, inbox_id=mid, uuid='help:%s:%d' % (mid, index))
        logging.info('help manual queued mid=%s chunks=%d', mid, len(pieces))

    #: 「命令要精确」的提醒在同一个私聊里的最短间隔（秒）。
    GUIDE_INTERVAL = 300.0

    def _guide_ready(self, chat_id, now):
        last = self._guide_at.get(chat_id) or 0
        if now - last < self.GUIDE_INTERVAL:
            return False
        self._guide_at[chat_id] = now
        return True

    def status_line(self, now):
        """「状态」命令的回执：只说主人能看懂的三件事。"""
        state = hold.read_state(self.home)
        if state.get('active'):
            head = '我已下班（自 %s）。' % hold.clock(state.get('since_ms'))
        else:
            head = '我在正常接待。'
        queue = self.store.approval_queue()
        if queue:
            listing = '\n'.join(
                '  #%s %s（等你 %d 分钟）' % (
                    item.get('card_no'), (item.get('title') or '')[:40],
                    max(0, int((now - item.get('created_at') or now) / 60)))
                for item in queue)
            pending = '- 等你批的卡（%d 张，回「批准 卡号」）：\n%s' % (len(queue), listing)
        else:
            pending = '- 等你批的卡：0 张'
        blocked = self.store.blocked_queue()
        if blocked:
            listing = '\n'.join(
                '  #%s %s' % (item.get('card_no'), (item.get('title') or '')[:40])
                for item in blocked)
            pending += '\n- 卡住的活（%d 张，回「重试 卡号」重派）：\n%s' % (len(blocked), listing)
        last = self.health.get('last_search_at') or 0
        age = '%d 分钟前' % max(0, int((now - last) / 60)) if last else '还没扫过'
        return '%s\n%s\n- 最近一次扫描：%s' % (head, pending, age)

    def _max_attempts(self):
        """重派上限（``worker.max_attempts``，默认 3）：到顶就把活标成没做成，不反复撞墙。"""
        block = (self.config or {}).get('worker') or {}
        try:
            return max(1, int(block.get('max_attempts') or 3))
        except (TypeError, ValueError):
            return 3

    def _pending_listing(self, queue, head):
        """卡片清单（带**固定卡号** ``#N``）——``状态`` 与「批准/重试」用同一份。"""
        lines = [head]
        for item in queue:
            lines.append('#%s %s' % (item.get('card_no'), (item.get('title') or '')[:40]))
        return '\n'.join(lines)

    @staticmethod
    def _execute_scope(payload):
        """把命令参数解析成 ``(scope, 卡号)``。

        新词是两个动作两个宾语（2026-12-02）：``批准`` 只指待批卡、``重试`` 只指卡住的活，
        参数是**卡号**（固定正整数）。这里只做"参数长什么样"的解析：

        * ``批准`` / ``重试``       → scope=None（作用域由命令词给）、卡号=None
        * ``批准 12``               → (None, 12)
        * 旧写法 ``执行`` / ``执行 12`` / ``执行 待批 12`` / ``执行 卡住 12``
          → 为向后兼容保留：不带作用域时"有待批就指待批、没有才指卡住的"，带作用域则明确
        * 带作用域但不带卡号（``执行 待批``）→ 只列那一个队列
        """
        if payload is None:
            return None, None
        text = str(payload).strip()
        if not text:
            return None, None
        first, _, rest = text.partition(' ')
        first, rest = first.strip(), rest.strip()
        if first in ('待批', '批准', '卡'):
            return 'pending', (int(rest) if rest.isdigit() else None)
        if first in ('卡住', 'blocked', '重试', '接着干'):
            return 'blocked', (int(rest) if rest.isdigit() else None)
        return None, (int(first) if first.isdigit() else None)

    def _run_execute(self, payload, mid, now, text, scope_hint=None, chat_id=None):
        """``执行``：批准一张待批的卡，或把一张卡住的活重派一次（编号与 ``状态`` 同源）。

        两个队列的编号各自从 1 开始，所以**必须能区分**：以前只要有待批卡就永远走批准分支，
        而六条失败文案都在承诺"回我「重试」，我再试一次"——主人照做时批掉的是别人的卡
        （2026-11-30 圆桌 P1）。现在的规则：

        * 只有一个队列有货 → 裸 ``执行`` 照旧办那一个（老行为不变）；
        * 两个都有货 → 裸 ``执行`` 只列两段并给出精确写法，不替主人猜；
        * 带作用域的写法（``执行 待批 2`` / ``执行 卡住 1``）永远照写；
        * 带数字的老写法：有待批就指待批，没有才指卡住的（向后兼容）。
        """
        # 回执挂载点：有 inbox 行就挂那条消息；没有（CLI/测试直接调命令）就按会话发。
        target_scope = ({'inbox_id': mid} if self.store.message_row(mid)
                        else ({'chat_id': chat_id} if chat_id else {'inbox_id': mid}))
        scope, wanted = self._execute_scope(payload)
        if scope_hint is not None:
            # 「批准」只批待批卡、「重试」只管卡住的活：宾语由命令词决定。
            # 两种写法（中文作用域词 / 内部 canonical 名）都接受，避免调用点各传一套。
            scope = {'待批': 'pending', '卡住': 'blocked'}.get(scope_hint, scope_hint)
        queue = self.store.approval_queue()
        blocked = self.store.blocked_queue()
        by_no = {}
        for item in queue:
            by_no[int(item.get('card_no') or 0)] = ('pending', item)
        for item in blocked:
            by_no.setdefault(int(item.get('card_no') or 0), ('blocked', item))

        def listing(head, items):
            return self._pending_listing(items, head)

        def card_of(no):
            return by_no.get(int(no))

        # ---- 带卡号：按**固定卡号**定位（不是列表序号，新卡进来也不会指错）----
        if wanted is not None:
            found = card_of(wanted)
            if found is None:
                self.store.announce(
                    now,
                    '没有卡号 #%d 的卡片（可能已经批过/作废了）。发「状态」看现在有哪些。' % wanted,
                    **target_scope, uuid='cmd:%s:exec:missing:%d' % (mid, wanted))
                return
            found_scope, target = found
            if scope is not None and found_scope != scope:
                # 提示用的是**这张卡真正属于的队列**对应的词（不是刚才发错的那个词）
                want = '批准' if found_scope == 'pending' else '重试'
                actual = '等你批的卡' if found_scope == 'pending' else '卡住的活'
                self.store.announce(
                    now, '#%d 是%s（不是待批卡），要用「%s %d」。' % (wanted, actual, want, wanted),
                    **target_scope, uuid='cmd:%s:exec:scope:%d' % (mid, wanted))
                return
            self._execute_card(found_scope, target, mid, now, text, wanted, target_scope=target_scope)
            return

        # ---- 不带卡号 ----
        if scope is not None:
            pool = queue if scope == 'pending' else blocked
            label = '等你批的卡' if scope == 'pending' else '卡住的活'
            if not pool:
                self.store.announce(now, '现在没有%s。' % label, **target_scope,
                                    uuid='cmd:%s:exec:none:%s' % (mid, scope))
                return
            if len(pool) > 1:
                verb = '批准' if scope == 'pending' else '重试'
                self.store.announce(
                    now,
                    listing('有 %d 张%s，要指定卡号：' % (len(pool), label), pool)
                    + '\n发「%s 卡号」这样。' % verb,
                    **target_scope, uuid='cmd:%s:exec:pick:%s' % (mid, scope))
                return
            self._execute_card(scope, pool[0], mid, now, text,
                               int(pool[0].get('card_no') or 0), target_scope=target_scope)
            return

        # 旧 `执行`（无作用域）：只有一个队列有货就直接办，否则两段都列出来。
        total = len(queue) + len(blocked)
        if total == 0:
            self.store.announce(now, '现在没有等你批的卡，也没有卡住的活。', **target_scope,
                                uuid='cmd:%s:exec:none' % mid)
            return
        if total > 1:
            parts = []
            if queue:
                parts.append(listing('有 %d 张等你批（回「批准 卡号」）：' % len(queue), queue))
            if blocked:
                parts.append(listing('还有 %d 张卡住的活（回「重试 卡号」我再试）：' % len(blocked),
                                     blocked))
            self.store.announce(now, '\n'.join(parts), **target_scope,
                                uuid='cmd:%s:exec:both' % mid)
            return
        if queue:
            self._execute_card('pending', queue[0], mid, now, text,
                               int(queue[0].get('card_no') or 0), target_scope=target_scope)
        else:
            self._execute_card('blocked', blocked[0], mid, now, text,
                               int(blocked[0].get('card_no') or 0), target_scope=target_scope)

    def _execute_card(self, scope, target, mid, now, text, card_no, target_scope=None):
        """对**一张确定的卡**执行：批准（pending）或重派（blocked）。卡号只用于回执文案。"""
        target_scope = dict(target_scope or {'inbox_id': mid})
        title = (target.get('title') or '')[:40]
        from .boundary import worker_capabilities
        if scope == 'pending':
            result = self.store.approve_task(target['id'], approval_mid=mid, approval_kind='command',
                                             capabilities=worker_capabilities(self.config),
                                             hints_text=(text or '批准'), now=now)
            if result.get('applied'):
                body = '已批准 #%d：%s。' % (card_no, title)
            elif result.get('duplicate'):
                body = '#%d 已经执行过了：%s' % (card_no, title)
            else:
                body = '#%d 已经不在等你批了：%s' % (card_no, title)
            self.store.announce(now, body, **target_scope, uuid='cmd:%s:approve:%d' % (mid, card_no))
            return
        result = self.store.redispatch_blocked(target['id'], now=now,
                                               max_attempts=self._max_attempts(),
                                               capabilities=worker_capabilities(self.config))
        if result.get('exhausted'):
            body = '#%d 已经试满 %d 次还是卡住，我先把它标成没做成：%s' % (
                card_no, self._max_attempts(), title)
        elif result.get('applied'):
            # attempts 含首次派活：第 1 次重派时 attempts=2，文案说"重派第 1 次"更自然。
            retries = max(1, int(result.get('attempt') or 2) - 1)
            body = '又派了一次 #%d：%s（重派第 %d 次）。' % (card_no, title, retries)
        else:
            body = '#%d 已经不在卡住的状态了：%s' % (card_no, title)
        self.store.announce(now, body, **target_scope, uuid='cmd:%s:retry:%d' % (mid, card_no))

    def _desk_command(self, mid, attempt, fields, command):
        """Fence the receipt and every desk change by the same live details lease."""
        with self.store._transaction() as db:
            now = time.time()
            if self.held() or not self.store.complete_details(
                    mid, attempt, now, fields, state='ignored', error='command:desk'):
                return False
            db.execute('SAVEPOINT desk_action')
            try:
                if command[0] == '本人核查':
                    from . import discovery
                    reply = discovery.from_private(self, db, command[1], mid, fields, now)
                else:
                    reply = desk.respond(self.store, db, self.home, fields['sender_id'], fields['chat_id'],
                                         command, mid, now, fields['create_ms'])
            except ValueError as error:
                db.execute('ROLLBACK TO desk_action')
                reply = str(error)
            db.execute('RELEASE desk_action')
            receipt = self.store.announce(now, reply, inbox_id=mid, uuid='cmd:%s:desk' % mid)
            if not receipt.get('ok') or receipt.get('duplicate'):
                raise RuntimeError('工作记录回执未成功入队')
            return True

    def run_command(self, verb, payload, chat_id, mid, now, text=None, *, original=None):
        """执行一条精确命令；回执走 ``store.announce``（出口仍然唯一）。

        ``text`` 是主人原话（``执行 2`` 这类要整段进 hints，账本上不能只有编号）。

        命令是**确定性**的：动词已经由 :func:`bridge.commands.match` 判定，这里只做动作，
        不做任何"猜主人想要什么"的事。失败只记日志并回一句人话，绝不影响 details 线程。
        """
        if self.held() and verb not in ('hold', 'release'):
            return
        # 回执挂在触发它的那条消息下（有 inbox 行时）；没有（例如测试直接调命令）就按会话发，
        # 免得 announce 因为找不到挂载点而整条丢掉。
        scope = {'inbox_id': mid} if self.store.message_row(mid) else {'chat_id': chat_id}

        def say(body):
            self.store.announce(now, body, uuid='cmd:%s:%s' % (mid, verb), **scope)

        try:
            if verb == 'help':
                self.send_manual(chat_id, mid, now)
            elif verb in ('hold', 'release'):
                # 控制回执不能进被挂起的业务发送队列。
                self._switch(verb, original or {'message_id': mid, 'chat_id': chat_id}, now)
            elif verb == 'execute':
                self._run_execute(payload, mid, now, text, chat_id=chat_id)
            elif verb in ('approve', 'retry'):
                # 2026-12-02 起：批准/重试 是**两个词两个宾语**（卡号是固定编号，不串队列）。
                self._run_execute(payload, mid, now, text, chat_id=chat_id,
                                  scope_hint='待批' if verb == 'approve' else '卡住')
            elif verb == 'status':
                say(self.status_line(now))
            elif verb == 'cancel':
                say(self._cancel_card(payload, now, mid))
            elif verb == 'progress':
                say(self._card_progress(payload, now))
            elif verb == 'knowledge_list':
                say(self._knowledge_listing(payload))
            elif verb == 'list':
                page = experience.page_number(payload)
                from . import km
                rows, issue = km.catalog(self.home)
                active = [entry for entry in rows if km.speakable(entry)]
                start = (page-1)*10
                lines = ['可展示的生效记忆 · 共 %d 条 · 第 %d 页' % (len(active),page)]
                if len(rows) > len(active):
                    lines.append('另有 %d 条仅供参考，可在本人工作台查看。' % (len(rows)-len(active)))
                if issue:
                    lines.append(issue)
                for index, entry in enumerate(active[start:start+10], start+1):
                    lines.append('%d. %s' % (index, desk.short_text(entry['text'],120)))
                if len(lines) == 1:
                    lines.append('本页没有生效的记忆条目可展示。')
                if len(active) > start + 10:
                    lines.append('下一页请发「记忆 %d」，按主题找可发「查证 关键词」。' % (page+1))
                say('\n'.join(lines))
            elif verb == 'revert':
                entry = None
                if payload:
                    # 「忘掉 记忆条目名称」：按名称/编号定位（编号只在内部用，名称见回执）
                    entry_id = teach_log.live_entry_id(self.home, str(payload).strip())
                    if entry_id:
                        entry = teach_log.disable(self.home, entry_id)
                        entry = dict(entry or {}, id=entry_id) if entry is not None else None
                        if entry is not None and 'text' not in entry:
                            for item in teach_log.entries(self.home):
                                if item.get('id') == entry_id:
                                    entry = dict(item, **entry)
                                    break
                else:
                    entry = teach_log.forget_last(self.home)
                if entry and entry.get('text'):
                    say('本机已忘掉「%s」。如已同步，控制台和团队库的撤回结果请在控制台核对。'
                        % (entry['text'][:30] if entry.get('expose') == 'say' else '已指定的受限条目'))
                elif payload:
                    say('没找到名称是「%s」的记忆条目；发「记忆」看看现在有哪些。' % str(payload).strip())
                else:
                    say('没有可忘掉的记忆条目。')
            elif verb == 'remember':
                result = teach_log.add_from_model(self.home, 'principle', payload, mid,
                                                  at_ms=int(now * 1000))
                entry = result['entry']
                if result.get('duplicate'):
                    say('这条已经记过了：%s' % entry['text'])
                else:
                    say('记下了（%s）：%s\n觉得不对，发「忘掉」。' % (entry.get('id'), entry['text']))
        except Exception as error:  # noqa: BLE001 - 一条命令失败不该拖垮 details 线程
            self.error('command', error)
            logging.warning('command failed verb=%s mid=%s: %s', verb, mid, error)
            # 用户发了命令却一个字都收不到，等于"静默丢失"（2026-11-30 圆桌 P2）。
            try:
                say('这条命令我没办成（%s）；再发一次，或者发「帮助」看用法。'
                    % type(error).__name__)
            except Exception:  # noqa: BLE001 - 回执也失败就只能留日志
                logging.warning('command failure notice failed verb=%s mid=%s', verb, mid)

    def _cancel_card(self, payload, now, mid):
        """`取消 <卡号>`：把一张卡/一件事结束掉（不删历史，账本记 cancelled）。"""
        try:
            number = int(str(payload).strip())
        except (TypeError, ValueError):
            return '「取消」后面要跟卡号，例如「取消 12」；不知道卡号就发「状态」。'
        target = self.store.task_by_card_no(number)
        if target is None:
            return '没有卡号 #%d 的卡片。' % number
        state = target.get('state')
        title = (target.get('title') or '')[:40]
        if state in ('done', 'failed', 'cancelled'):
            return '#%d 已经结束了（当前：%s）：%s' % (number, state, title)
        result = self.store.set_task_state(target['id'], 'cancelled', now,
                                           open_question=None)
        if result is None:
            return '#%d 现在没法取消（当前：%s）：%s' % (number, state, title)
        self.store.close_task_work_events(target['id'], now, 'task cancelled by owner')
        try:
            self.store.note_task(target['id'], '本人取消（卡号 #%d）' % number, now)
        except Exception:  # noqa: BLE001 - 备注失败不影响取消本身
            pass
        return '已取消 #%d：%s。它不会再被批/重试，历史留着。' % (number, title)

    def _card_progress(self, payload, now):
        """`进度 [卡号]`：一件事干到哪了（不查不存在的卡号，也不猜）。"""
        want = None
        if payload:
            try:
                want = int(str(payload).strip())
            except (TypeError, ValueError):
                return '「进度」后面只能跟卡号，例如「进度 12」。'
            target = self.store.task_by_card_no(want)
            if target is None:
                return '没有卡号 #%d 的卡片。' % want
            return self._render_progress([target], now)
        active = [task for task in self.store.tasks()
                  if task.get('state') in ('open', 'running', 'blocked')]
        if not active:
            return '现在没有在办的活。'
        # 最近 5 张：按 updated_at 倒序（在动的排前面）
        active.sort(key=lambda task: -(task.get('updated_at') or 0))
        return self._render_progress(active[:5], now)

    def _render_progress(self, tasks, now):
        lines = []
        for task in tasks:
            number = (self.store.card_no_for(task['id'])
                      if hasattr(self.store, 'card_no_for') else '?')
            state = task.get('state')
            title = ' '.join((task.get('title') or '').split())
            if len(title) > 120:
                title = title[:119] + '…'
            steps = task.get('steps') or []
            last = steps[-1] if steps else None
            tail = ''
            if isinstance(last, dict) and not (state == 'done' and task.get('artifacts')):
                note = (last.get('note') or last.get('outcome') or '').strip()
                note = ' '.join(note.removeprefix('结论：%s。' % state).split())
                if note:
                    tail = ' · 最近：' + (note if len(note) <= 60 else note[:59] + '…')
            question = (task.get('open_question') or '').strip()
            if question:
                tail += ' · 等你：' + question[:60]
            label = {'open': '等你批准', 'blocked': '需要补充信息', 'done': '已完成',
                     'cancelled': '已取消', 'failed': '执行失败'}.get(state, '待核实')
            progress = self.store.work_progress(task['id'], now)
            if state == 'running':
                if task.get('human_work'):
                    label = '已由人工接手'
                elif progress['scope'] == 'owner':
                    label = '等待人工接手'
                elif progress['live']:
                    label = '执行中'
                    age = max(0, int(now - (progress['claimed_at'] or now)))
                    tail += ' · 已执行 ' + ('%d 秒' % age if age < 60 else '%d 分钟' % (age // 60))
                elif progress['state'] == 'pending':
                    label = '排队中'
                else:
                    label = '等待确认执行状态'
            delivery = progress['delivery']
            if delivery and state != 'cancelled':
                if delivery & {'dropped', 'needs_attention', 'outcome_unknown', 'dead'}:
                    tail += ' · 结果投递需核实，请先确认是否收到'
                elif delivery <= {'sent', 'reply_verified'}:
                    files = len(task.get('artifacts') or [])
                    if files > progress['files_queued']:
                        tail += ' · 摘要已发送，%d 个文件未排队回传' % (files - progress['files_queued'])
                    elif state == 'done' and 'summary_queued' in progress and desk.delivery_issue(task, progress):
                        tail += ' · ' + desk.delivery_issue(task, progress)
                    elif progress['files_queued']:
                        tail += ' · 结果已发送，含 %d 个附件' % progress['files_queued']
                    else:
                        tail += ' · 结果已发送'
                else:
                    tail += ' · 结果待发送'
            elif state == 'done' and progress.get('local'):
                tail += ' · ' + (desk.delivery_issue(task, progress) or '结果已在本机工作台')
            elif state == 'done':
                tail += ' · 缺少本轮投递记录'
            lines.append('#%s [%s] %s%s' % (number, label, title, tail))
        return ('任务进度' if len(tasks) == 1 and tasks[0].get('state') in ('done', 'failed', 'cancelled')
                else '在办的事') + '：\n' + '\n'.join(lines)

    #: 聊天里一次最多列这么多条（多了会刷屏，而且单页请求更快）。
    KNOWLEDGE_LIST_MAX = 50
    KNOWLEDGE_LIST_DEFAULT = 10

    def _knowledge_listing(self, payload):
        """`知识 [条数]`：列出共享库里已经入库的知识（带来源），一条一行。"""
        from . import shared_teach
        try:
            wanted = int(str(payload).strip()) if payload else self.KNOWLEDGE_LIST_DEFAULT
        except (TypeError, ValueError):
            return '「知识」后面只能跟条数，例如「知识 20」。'
        wanted = max(1, min(self.KNOWLEDGE_LIST_MAX, wanted))
        result = shared_teach.list_teachings(self.home, limit=wanted)
        state = result.get('state')
        if state == 'disabled':
            return ('共享库没开（本机 config.json 里没有 knowledge.enabled=true）；'
                    '本机记忆请发「记忆」。')
        if state != 'ok':
            return ('暂时读不到共享库（%s）。稍后重试；本机记忆仍可发「记忆」看。'
                    % (result.get('error_code') or state))
        items = result.get('teachings') or []
        if not items:
            return '共享库现在还是空的。'
        from .km import speakable
        lines = ['共享库本页 %d 条。' % len(items)]
        restricted = 0
        for index, item in enumerate(items, 1):
            if not speakable(item):
                restricted += 1
                continue
            source = item.get('source') if isinstance(item.get('source'), dict) else {}
            origin = str(source.get('title') or source.get('ref') or '').strip()
            text = ' '.join(str(item.get('text') or '').split())[:60]
            lines.append('%d. [%s] %s%s' % (
                index, item.get('kind') or '?', text,
                ('　来源：《%s》' % origin) if origin else ''))
        if restricted:
            lines.append('%d 条仅供内部参考，未展示原文。' % restricted)
        more = result.get('has_more')
        lines.append('—— 还有更多：%s' % ('发「知识 %d」看更多' % min(self.KNOWLEDGE_LIST_MAX, len(items) * 3)
                                          if more else '已经到底了'))
        return '\n'.join(lines)

    def route_self_chat(self, message, now):
        """教材私聊里的一条消息怎么处理——**唯一入口**（details 在生成事件之前调用）。

        返回 ``None`` = 已处理（图片退回、引用答复），不该产生事件；
        返回 ``dict`` = 交给事件管道：``{"text":…, "self_intent":"infer"}``。

        2026-11-06 本人第二次拍板：**连命令词、`问：`/`做：`、`原则：` 这些协议信号也不要了**——
        "让用模型去判断是什么指令，而不是协议信号和规则"。所以这里只剩两类结构性判断：

        1. 准入（会话是这个私聊、发送者是本人、@ 了本人、`create_time` 晚于启用时刻、回放去重）
           —— 这不是语言判断，是"这条算不算数、归谁"的账本判断；
        2. 引用回复了我发的那条求助 —— 这是**结构信号**（飞书给了 parent_id），不是语义判断；
           答复必须走这条，否则分不清他在答哪一条（2026-11-05 事故，见 docs/HISTORY.md §24）。

        其余全部 ``self_intent=infer``：由模型判它是教材、派活、提问、吐槽，还是"查清单/撤回/复盘"
        这类操作，并自己动手（写教材用答复 JSON 的 ``teach`` 字段；清单/撤回/复盘用
        ``feishu-bridge teach list|show|revert|reflect``，prompt 里给了这些命令）。
        """
        chat_id = teach_log.enabled_chat(self.home)
        if not chat_id or message.get('chat_id') != chat_id:
            return None
        mid = message.get('message_id')
        text = message_text(message)
        try:
            create_ms = int(message.get('create_time'))
        except (TypeError, ValueError):
            create_ms = int(now * 1000)
        if create_ms < int(teach_log.read_config(self.home).get('enabled_at_ms') or 0):
            return None
        if teach_log.already_handled(self.home, mid):
            # 换成统一入口时第一次扫描会回放窗口：处理过的消息不再回执，也不重复落盘。
            logging.info('teach replay skipped mid=%s', mid)
            return None
        if message.get('msg_type') not in ('text', 'post'):
            self._teach_reply(message, '这条收不了：教材只认文字（图片、文件、语音读不出意思）。'
                                       '把要教的换成文字再发。')
            return None
        if self.try_answer_question(message, now, chat_id):
            return None
        if self.try_task_approval(message, now, chat_id):
            return None
        logging.info('teach infer mid=%s', mid)
        return {'text': teach_log.clean_text(text) or text, 'self_intent': 'infer'}

    def try_answer_question(self, message, now, chat_id):
        """本人**引用回复** bridge 的求助 = 他的答复：落教材、回执、把原来那条消息重新排上。

        只有引用回复才认答复（结构性信号，不猜）；没引用的消息一律交给正常分流，
        既不当答复、也不吞掉。待答求助 30 分钟过期（`teach_log.ASK_TTL_MS`）。

        不能唤醒已经结束的消费进程（它按事件粒度启停），所以答完之后重放一个新事件，
        带 `owner_answer`；同一个问题重放一次（dedupe_key 固定），重复回答是幂等的。
        """
        mid = message.get('message_id')
        if message.get('msg_type') not in ('text', 'post'):
            return False
        parent_id = message.get('parent_id')
        if not parent_id:
            # 没引用 = 不知道它在答哪个问题，就**不当答复**：交给正常分流。
            # 2026-11-05 晚的事故就是在这里吞消息：两条求助挂着时，任何新的私聊消息都被一句
            # 「对不上号」顶回去、既不落教材也不进事件管道——本人发「帮我打开 UU APP」什么也没发生。
            # 判据：私聊里的消息永远要么被处理、要么被明确回执，绝不允许"当成答复"然后消失。
            return False
        # 引用了某条消息：只认「引用的是我正在等的那条求助」。引用别的消息说明他在说别的事，
        # 不能顺手当成答案（猜错了会写进一条错的教材，而且会把原消息答歪）。
        matched = teach_log.question_for_parent(self.home, parent_id)
        if matched is None or matched.get('chat_id') != chat_id:
            return False
        pending = [record for record in teach_log.pending_questions(self.home)
                   if record.get('chat_id') == chat_id]
        if not pending:
            return False
        try:
            create_ms = int(message.get('create_time'))
        except (TypeError, ValueError):
            create_ms = int(now * 1000)
        answer_text = message_text(message)
        if not answer_text.strip():
            self._teach_reply(message, '这条我没读出文字内容，没法当答复；把要教的写成一句话再发一次。')
            return True
        logged = teach_log.answer_question(self.home, matched['qid'], answer_text, mid,
                                           at_ms=create_ms)
        if logged.get('duplicate'):
            logging.info('teach answer duplicate qid=%s mid=%s', matched['qid'], mid)
            return True
        replayed, reason = self._replay_question(matched, answer_text, now)
        lines = ['收到你的答复：%s' % answer_text.strip()[:80]]
        if replayed:
            lines.append('· 已经去回原来那条消息了（重放了带本人答复的事件）。')
        else:
            lines.append('· 原来那条消息这次没能重新排上：%s。答过的内容我记着了，'
                         '下次有人再问就按你说的办。' % reason)
        lines.append(teach_log.PERMISSION_LINE)
        self._teach_reply(message, '\n'.join(lines))
        logging.info('teach answer qid=%s mid=%s replayed=%s', matched['qid'], mid, replayed)
        return True

    def _replay_question(self, question, answer_text, now):
        """把问答结论送回原来那条消息：重放一个带 owner_answer 的 message 事件。"""
        event = self.store.get_event(int(question['event_id']))
        payload = None
        if event is not None:
            try:
                payload = json.loads(event['payload'])
            except (TypeError, ValueError):
                payload = None
        if not isinstance(payload, dict):
            return False, '原始事件已经不在库里了'
        target = payload.get('message_id')
        try:
            cap = int(self.config.get('app_daily_reply_cap', 20))
        except (TypeError, ValueError):
            cap = 20
        row = self.store.message_row(target) if isinstance(target, str) else None
        if row is not None and self.store.app_reply_blocked(row, now, daily_cap=cap):
            self.store.set_meta('teach_followup_blocked_total',
                                (self.store.meta('teach_followup_blocked_total') or 0) + 1)
            return False, 'app 每日回复配额用完了（%d 条/天）' % cap
        followup = dict(payload, owner_answer=answer_text)
        dedupe = 'followup:%s:%s' % (target, question['qid'])
        try:
            # 返回 False 表示同 dedupe_key 的事件已经在库里——那正是幂等，不算失败。
            self.store.emit_event('message', dedupe, followup, now)
        except ValueError as error:
            return False, '重放被状态库拒绝：%s' % error
        return True, None


    # ---- 任务卡与审批（S2）--------------------------------------------------
    #: 待批卡的判定：``open`` 且没有 ``approval_mid``。已经批过的 open 不会停在 open，
    #: 这条过滤是为了挡"批完又被 reopen"的中间态——那种情况下卡不该再被批一次。
    def _asked_again_recently(self, task_id, now):
        """这张卡十分钟内是否已经追问过（含糊答复只追问一次，见 approval.ASK_AGAIN_THROTTLE_SECONDS）。"""
        from . import approval

        try:
            last = float(self.store.meta('ask_again:%s' % task_id, 0) or 0)
        except (TypeError, ValueError):
            return False
        return last > 0 and (now - last) < approval.ASK_AGAIN_THROTTLE_SECONDS

    def _mark_asked_again(self, task_id, now):
        self.store.set_meta('ask_again:%s' % task_id, now)

    def pending_cards(self):
        """等主人批的卡。**编号与列表只有 `store.approval_queue` 一个来源**：

        以前这里自己 `ORDER BY updated_at DESC` 还另做了一次 `approval_mid` 过滤，
        于是 ``状态`` 列出的第 N 张和 ``执行 N`` 认的第 N 张可能不是同一张（圆桌 P0-2）。
        """
        return self.store.approval_queue(limit=50)

    def try_task_approval(self, message, now, chat_id):
        """主人对任务卡的答复：三态 + 两档判据 → 改账本 → 回群说一句。

        返回 True = 这条消息已经按审批处理完，不再进事件管道（也不会被当教材学走）。

        为什么这里只调 ``approval.judge``：三态、拒绝词、两档判据（``quoted`` /
        ``unique_pending``）都只在 ``bridge/approval.py`` 定义一次；服务只负责"找到他批的是
        哪张卡"和"把结果说出来"。同一个判断写两遍，下一站一定是两份语义各自演化。
        """
        from . import approval

        if message.get('msg_type') not in ('text', 'post'):
            return False
        mid = message.get('message_id')
        if not isinstance(mid, str) or not mid:
            return False
        text = message_text(message)
        quoted = message.get('parent_id')
        cards = self.pending_cards()
        task = None
        if isinstance(quoted, str) and quoted:
            candidate = self.store.task_by_message(quoted)
            # 引用的必须是"这张卡自己"（或这条任务上的消息），且这张卡还在等批。
            if (candidate is not None and candidate.get('state') == 'open'
                    and not candidate.get('approval_mid')):
                task = candidate
        elif cards and approval.has_decision_word(text):
            # 没有引用：先要求"话里有决定词"，否则主人随口说「帮我查下天气」会被判成批准。
            # 只有一张时这就是批准；有好多张时判据会返回 ambiguous——那就回一句"引用哪一张"，
            # 而不是把消息静默交给模型（那等于他批了、谁也没动）。
            task = cards[0]
        if task is None:
            return False
        sender = message.get('sender') or {}
        decision = approval.judge(
            text=text, sender_id=sender.get('id'),
            owner_id=self.config.get('target_open_id'),
            owner_ids=self.transport.owner_open_ids(),
            chat_type='p2p',
            quoted_mid=quoted if isinstance(quoted, str) else None,
            card_mid=quoted if isinstance(quoted, str) else None,
            pending_count=len(cards),
            sender_is_app=(sender.get('sender_type') == 'app'))
        verdict = decision['verdict']
        if verdict == 'ignore':
            return False
        if verdict == 'ask_again':
            # 两种"没判出态度"的说法给不同追问：空答复是"没写内容"，含糊答复是"没表态"。
            # 引用只证明在答这张卡，不证明同意做（2026-11-17 收紧，见 docs/HISTORY.md）。
            if decision.get('reason') == 'no_decision_word':
                if self._asked_again_recently(task['id'], now):
                    # 十分钟内已经追过一次：交回正常分流，别为了同一张卡连追两条。
                    return False
                self._mark_asked_again(task['id'], now)
                self._teach_reply(
                    message,
                    '这句我没看出你要不要做，不敢动手。要我做就回「做」（要改就写「做，但…」），'
                    '不做就回「不做」。')
            else:
                self._teach_reply(message, '这条我没读出内容，没法当答复。要批就说「做」，不批就说「不做」。')
            return True
        if verdict == 'ambiguous':
            self._teach_reply(
                message,
                '现在有 %d 张卡在等你点头，光说一句我分不清是哪一张：请**引用那张卡**再回我。'
                % len(cards))
            return True
        if verdict == 'approve':
            from .boundary import worker_capabilities
            result = self.store.approve_task(
                task['id'], approval_mid=mid, approval_kind=decision['kind'],
                capabilities=worker_capabilities(self.config),
                hints_text=decision['hints'], now=now)
            if result.get('ok'):
                self._announce_card(task, 'approve', decision['hints'],
                                    duplicate=result.get('duplicate'))
                logging.info('task approved id=%s kind=%s mid=%s', task['id'],
                             decision['kind'], mid)
            else:
                self._teach_reply(message, '这张卡现在不是"等批准"状态了（可能已经批过或作废），我没改账本。')
            return True
        result = self.store.reject_task(task['id'], approval_mid=mid, now=now)
        if result.get('ok'):
            self._announce_card(task, 'reject', decision['hints'],
                                duplicate=result.get('duplicate'))
            logging.info('task rejected id=%s mid=%s', task['id'], mid)
        else:
            self._teach_reply(message, '这张卡现在不是"等批准"状态了，我没改账本。')
        return True

    def _announce_card(self, task, verdict, hints, duplicate=False):
        """把"批了/不批"说回群里（挂在提出这条活的原始消息下）。说错话比不说更糟，所以：
        先 announce 进 outbox（sender 统一发），失败只记日志，回滚账本不是选项——
        账本记录的是"主人批了"，那句话发不出去是通道问题，不是批准无效。"""
        from .boundary import worker_capabilities
        said = ' '.join((hints or '').split())[:120]
        if verdict == 'approve':
            # “批准”不等于“自动干活端会干”：needs 有 browser/feishu/external-system/credentials/
            # external-send/production/judgment 的卡会派成 owner 组（留给人/面板）。以前这里一律
            # 说“我按卡上的步骤去办”，2026-12-21 真机让主人以为已经在自动执行。
            scope = self.store.scope_for_needs(
                task.get('needs') or [], worker_capabilities(self.config))
            if scope == 'owner':
                body = ('主人批了这张卡：「%s」。这活超出自动干活端，留给你本人/DSH 面板接手；'
                        '办完回这里。' % said)
            else:
                body = '主人批了这张卡：「%s」。我按卡上的步骤去办，办完回这里。' % said
        else:
            body = '主人说这张不办：「%s」。不做了。' % said
        self._say_to_task(task, body, verdict)

    def _say_to_task(self, task, body, scope):
        try:
            result = self.store.announce(
                time.time(), body,
                inbox_id=task.get('origin_mid') or None,
                chat_id=None if task.get('origin_mid') else task.get('chat_id'),
                uuid='bridge-task-%s-%s' % (task['id'], scope))
            if not result.get('ok'):
                logging.warning('task announce rejected id=%s reason=%s', task['id'],
                                result.get('reason'))
        except Exception:  # noqa: BLE001 - 说话失败不能让账本回滚
            logging.exception('task announce failed id=%s', task['id'])

    def expire_task_cards(self, now):
        """过点没批的卡作废，并在群里说一句（每拍调一次，幂等：作废后不再是 open）。"""
        from . import approval

        def announce(task):
            if task.get('desk_local'):
                return
            self._say_to_task(task, '这张卡过了 %d 分钟没人点头，我作废了。要办的话重新 @ 我说一遍。'
                              % int(approval.CARD_TTL_SECONDS / 60), 'expired')

        try:
            expired = approval.expire_cards(self.store, now, announce=announce)
        except Exception:  # noqa: BLE001 - 清理失败不能让服务停
            logging.exception('task card expiry failed')
            return 0
        if expired:
            logging.info('expired %d task card(s)', len(expired))
        return len(expired)

    def _teach_reply(self, message, body):
        try:
            self.transport.reply(message, body, reply_uuid(message.get('message_id'), 'teach'))
        except Exception as error:  # noqa: BLE001 - 回执失败不该让教材本身回滚
            self.error('teach', error)

    def replyable_chats(self):
        """允许回复的会话：已确认在册的群 + 教材私聊。

        教材私聊是 p2p，永远不在 inventory 的群清单里；只按"群清单"判会把私聊的每一条回复
        都当成「群已不在清单」——真机 16:08 就这么丢掉了一条已经生成好的回答（needs_attention）。
        """
        chats = {group['chat_id'] for group in self.store.groups() if group.get('present')}
        teach_chat = teach_log.enabled_chat(self.home)
        if teach_chat:
            chats.add(teach_chat)
        return chats

    def control_chat_ids(self):
        state = self.hold_state()
        chats = set(self.transport.control_chat_ids(
            self.config, teach_chat=teach_log.enabled_chat(self.home)))
        if state.get('active'):
            if state.get('control_chat_id'):
                chats.add(state['control_chat_id'])
            hint = self.store.meta('hold_owner_channel') or {}
            if hint.get('chat') and hint.get('since') == state.get('since_ms'):
                chats.add(hint['chat'])
        return chats

    def _control_verb(self, message):
        sender = message.get('sender') or {}
        if (message.get('deleted') or sender.get('sender_type') != 'user'
                or not self.transport.is_owner(sender.get('id'))
                or message.get('chat_id') not in self.control_chat_ids()):
            return None
        matched = command_table.match(message_text(message))
        return matched[0] if matched and matched[0] in ('hold', 'release') else None

    def is_control_message(self, message):
        return self._control_verb(message) is not None

    def handle_control_message(self, message, now):
        verb = self._control_verb(message)
        return self._switch(verb, message, now) if verb else False

    def _switch(self, verb, message, now):
        mid = message.get('message_id')
        if verb not in ('hold', 'release') or not isinstance(mid, str) or not mid.startswith('om_'):
            return False
        with self._control_lock:
            if mid in self._control_seen or mid == self.hold_state().get('control_mid'):
                return True
            created = hold._as_int(message.get('create_time', int(now * 1000)))
            # 比指令的创建时间。两条指令可能在同一轮轮询前已经发出。
            state = self.hold_state()
            floor = hold._as_int(state.get('control_at_ms')) or max(
                state.get('since_ms') or 0, state.get('last_release_at_ms') or 0)
            if created is None or created < floor:
                return False
            if verb == 'hold':
                notice = self.enter_hold('feishu', now, chat_id=message.get('chat_id'), mid=mid, created=created)
            else:
                notice = self.release_hold('feishu', now, mid=mid, created=created)
            self._control_seen[mid] = True
            self._control_order.append(mid)
            if len(self._control_order) > 500:
                self._control_seen.pop(self._control_order.pop(0), None)
        self.transport.reply(message, notice, reply_uuid(mid, 'control'))
        return True

    def external_config(self):
        """home/external.json 只提供外部消费者的回复超时（atomic, mtime-cached）。

        `enabled` 语义已删除：内置 analyst 删掉之后，外部消费者就是唯一的大脑，
        不存在"关掉 external 退回内置"这条路（见 docs/superpowers/specs 与 docs/HISTORY.md）。
        """
        path = self.home / 'external.json'
        try:
            stat = path.stat()
        except OSError:
            return {}
        key = (stat.st_mtime_ns, stat.st_size)
        if self._external_key != key:
            try:
                value = json.loads(path.read_text())
            except (OSError, ValueError):
                value = {}
            self._external = value if isinstance(value, dict) else {}
            self._external_key = key
        return self._external

    def external_reply_timeout(self):
        try:
            value = float(self.external_config().get('reply_timeout_seconds', 600))
        except (TypeError, ValueError):
            return 600.0
        return value if value > 0 else 600.0

    TASK_STEP_HISTORY = 5
    TASK_ARTIFACT_HISTORY = 10

    def task_summary(self, task):
        """给消费者看的最小账本：够它判断"这活做到哪了"，又不会把 payload 撑大。"""
        steps = task.get('steps') or []
        return {'id': task['id'], 'title': task['title'], 'state': task['state'],
                'steps': [{'n': step.get('n'), 'outcome': step.get('outcome'),
                           'note': (step.get('note') or '')[:200]}
                          for step in steps[-self.TASK_STEP_HISTORY:]],
                'artifacts': [item.get('path') for item in (task.get('artifacts') or [])
                              if isinstance(item, dict) and item.get('path')][:self.TASK_ARTIFACT_HISTORY],
                'open_question': task.get('open_question'),
                'updated_at': task.get('updated_at')}

    def task_context(self, message, mid, text, self_intent, now):
        """这条消息属于哪个任务：引用/回复了任务里的消息就挂上去，否则没有账。

        建任务的唯一入口是**任务卡**（``task draft``，主人批准后才 running）。这里不再
        "判出派活就自动建账"——那条旧路让账本里出现一堆没人批过的活，还会绕开审批线
        （2026-11-17 收掉，见 docs/plan-s2-tasks-approval.md PR-3）。

        返回 (task_meta, error)。task_meta 是写进事件载荷的那一段；error 非空表示建账失败
        （状态库写不进去时，消息照旧交出去，只在日志里留痕——账本不该拦消息）。
        """
        try:
            for candidate in (message.get('parent_id'), message.get('root_id')):
                if not isinstance(candidate, str) or not candidate:
                    continue
                existing = self.store.task_by_message(candidate)
                if existing is None:
                    continue
                if existing['state'] == 'cancelled':
                    # 取消是永久的：引用一条已取消任务的消息不能把它复活成待批/在办。
                    # 需要继续就新起草一张卡，旧账本保持 cancelled。
                    continue
                if not self.store.attach_task_message(existing['id'], mid, now,
                                                      chat_id=message.get('chat_id')):
                    continue
                if existing['state'] not in Store.TASK_ACTIVE_STATES:
                    # 引用一个 done/failed 的任务说话 = 本人要接着做（真机踩过：消费者在第 2 步
                    # 就报了 done，第 3 步的回复于是被"结案任务不吃新步骤"的守卫丢掉）。
                    # 重开账本继续记，而不是另开一个新任务——同一个活的步骤应该在一本账上。
                    # set_task_state('open') 会清掉上一轮的 approval_mid/kind，否则这张卡
                    # 既不在待批队列、也没有 work 事件（2026-12-17 走查）。
                    reopened = self.store.set_task_state(existing['id'], 'open', now)
                    existing = reopened or existing
                step = len(existing.get('steps') or []) + 1
                return {'id': existing['id'], 'title': existing['title'], 'step': step}, None
        except Exception as error:  # noqa: BLE001 - 账本是旁路，不能因为它丢消息
            return None, '%s: %s' % (type(error).__name__, str(error)[:200])
        return None, None

    #: 一次回传的文件上限（超过就不发：群里已经有路径了，人自己去取）。
    FILE_SEND_LIMIT_BYTES = 20 * 1024 * 1024

    def inbound_attachments(self, message, mid):
        """把这条消息（或它引用的那条消息）里的图片/文件下到本机，返回 ``(staged, error)``。

        三条边界：只在**该回的消息**上做（调用点已经保证）、失败不连累这条消息、
        真的下了什么就报什么——提示词里会带上 ``attachments_error``，人能看到残缺。

        引用消息也要看（2026-11-30 真机）：飞书里"发一个文件 → 引用它问一句"是最自然的用法，
        而这两件事是**两条消息**，附件在前一条上。只解析触发消息时，模型看到的是一句
        "这个 CSV 第二行是多少"，附件在哪它根本不知道。
        """
        try:
            found = inbound_files.attachments_of(message)
        except Exception as error:  # noqa: BLE001 - 解析失败按"没有附件"处理，但要留痕
            logging.warning('attachment parse failed mid=%s %s', mid, error)
            return [], ''
        source_mid, source = mid, message
        if not found:
            parent_mid = message.get('parent_id')
            if isinstance(parent_mid, str) and parent_mid.startswith('om_'):
                try:
                    parent = self.transport.get_message(parent_mid)
                except Exception as error:  # noqa: BLE001 - 取不到引用的消息不影响回答
                    logging.warning('quoted message fetch failed mid=%s parent=%s %s',
                                    mid, parent_mid, error)
                    parent = None
                if isinstance(parent, dict) and not parent.get('deleted'):
                    try:
                        quoted = inbound_files.attachments_of(parent)
                    except Exception:  # noqa: BLE001
                        quoted = []
                    if quoted:
                        found, source_mid = quoted, parent_mid
                        logging.info('quoted attachments mid=%s parent=%s count=%d',
                                     mid, parent_mid, len(quoted))
        if not found:
            return [], ''
        try:
            staged, problem = inbound_files.download_all(self.transport, self.home, source_mid,
                                                         found, directory_id=mid)
        except Exception as error:  # noqa: BLE001 - 下载链路炸了也不能让消息不回
            logging.warning('attachment download failed mid=%s %s', mid, error)
            return [], '附件下载失败：%s' % type(error).__name__
        if staged:
            logging.info('attachments staged mid=%s count=%d bytes=%d',
                         mid, len(staged), sum(item.get('bytes') or 0 for item in staged))
        if staged and source_mid != mid:
            for item in staged:
                item['quoted'] = True
        if problem:
            logging.info('attachments partial mid=%s %s', mid, problem)
        return staged, problem

    def cleanup_inbound(self, now=None):
        """清掉过期的入站附件目录（每小时最多一次）。失败只记日志。"""
        now = time.time() if now is None else float(now)
        if now - self._inbound_clean_at < 3600:
            return 0
        self._inbound_clean_at = now
        try:
            removed = inbound_files.cleanup(self.home, now=now)
        except Exception as error:  # noqa: BLE001 - 清理是旁路
            logging.warning('inbound cleanup failed: %s', error)
            return 0
        if removed:
            logging.info('inbound cleanup removed %d message dir(s)', removed)
        return removed

    def external_payload(self, message, mid, text=None, self_intent=None, task=None,
                         chat_type=None, attachments=None, attachments_error=None):
        """Everything an external session needs to answer, including the anchored context.

        ``chat_type`` 是"这条消息在群里还是私聊"（模型据此决定说话的口气，以及能不能不回）；
        ``mentions`` 把正文里的 ``@_user_1`` 占位符翻成人名——不给这张表，模型只能猜，
        真机踩过：它把占位符原样抄进了回复。
        """
        sender = message.get('sender', {})
        context, context_error = [], None
        try:
            context = self.transport.context(message)
        except Exception as error:
            context_error = '%s: %s' % (type(error).__name__, str(error)[:300])
            logging.warning('external context failed mid=%s %s', mid, context_error)
        payload = {'message_id': mid, 'chat_id': message.get('chat_id'),
                   # 本人发这条消息的本地时刻：模型据此把"1 小时后"算成绝对时间（提醒）。
                   # 给现成的人话时间而不是毫秒，是因为模型做毫秒加法容易错到别的日期。
                   'create_at': time.strftime('%Y-%m-%d %H:%M:%S',
                                              time.localtime(int(message['create_time']) / 1000)),
                   'sender_id': sender.get('id'), 'sender_type': sender.get('sender_type'),
                   'text': (text if isinstance(text, str) and text else message_text(message))[:16000],
                   'create_ms': int(message['create_time']),
                'thread_id': message.get('thread_id'), 'parent_id': message.get('parent_id'),
                   'context': context, 'context_error': context_error,
                   'reply': {'via': 'feishu-bridge events reply', 'uuid': reply_uuid(mid)}}
        if chat_type in ('group', 'p2p'):
            payload['chat_type'] = chat_type
        mentions = [{'key': item.get('key'), 'name': item.get('name')}
                    for item in (message.get('mentions') or [])
                    if isinstance(item, dict) and item.get('key')]
        if mentions:
            payload['mentions'] = mentions[:20]
        if attachments:
            # 已经下到本机的附件（路径是绝对路径，消费者只读得到、写不了）。
            payload['attachments'] = [
                # `quoted` 要带过去：提示词据此说"你引用的那条消息里"，不然模型会以为
                # 附件是**这条**消息带的（真机 2026-11-30 第一次跑就是这样丢的标记）。
                dict({'kind': item.get('kind'), 'name': item.get('name'),
                      'path': item.get('path'), 'bytes': item.get('bytes')},
                     **({'quoted': True} if item.get('quoted') else {}))
                for item in attachments if item.get('path')]
        if attachments_error:
            payload['attachments_error'] = str(attachments_error)[:500]
        if self_intent:
            payload['self_intent'] = self_intent
        if task:
            payload['task'] = task
        try:
            active = [self.task_summary(item)
                      for item in self.store.active_tasks(message.get('chat_id'))]
        except Exception:  # noqa: BLE001 - 账本读不出来时退化成"没有任务"，消息照旧
            active = []
        if active:
            payload['tasks'] = active
        return payload

    def config_seconds(self, name, default):
        try:
            return float(self.config.get(name, default))
        except (TypeError, ValueError):
            return float(default)

    def collector_watermark_lag(self, scan_name, epoch, now):
        scan = self.store.get_scan(scan_name) or {}
        watermark = scan.get('watermark_ms')
        if watermark is None:
            live = self.store.get_scan('live') or {}
            watermark = live.get('watermark_ms')
        if watermark is None:
            watermark = epoch
        return round((now * 1000 - watermark) / 1000, 1)

    def collector_health(self, scan_name, width, failures, last_success_at):
        try:
            epoch = self.store.meta('service_epoch_ms') or int(time.time() * 1000)
            snapshot = {'window_ms': width, 'watermark_lag_s': self.collector_watermark_lag(scan_name, epoch, time.time()),
                        'consecutive_failures': failures, 'last_success_at': last_success_at}
        except Exception:
            logging.exception('collector health snapshot failed')
            return
        with self.health_lock:
            self.health['collector'] = snapshot

    def knowledge(self):
        """独立单线程串行处理同步、链接和挖掘。慢请求期间不累积下一轮，也不占用采集线程。"""
        from . import knowledge_sync, knowledge_tasks, knowledge_mining, desk_flow
        stages = (('knowledge_sync', knowledge_sync.sync_once), ('knowledge_tasks', knowledge_tasks.run_once),
                  ('knowledge_mining', lambda home: knowledge_mining.service_tick(self)),
                  ('desk_km', lambda home: desk_flow.sync_one(self, time.time())))
        while not self.stop.is_set():
            if not self.authenticated.is_set() or self.held():
                self.stop.wait(1)
                continue
            for name, run in stages:
                if self.stop.is_set() or self.held() or not self.authenticated.is_set():
                    break
                try:
                    result = run(self.home)
                    if isinstance(result, dict) and result.get('ok') is False:
                        raise RuntimeError(result.get('error') or '处理失败')
                    self.success(name)
                except Exception as error:
                    self.error(name, error)
            self.stop.wait(max(5, self.config_seconds('knowledge_sync_seconds', 15)))

    def collector(self):
        next_identity = next_inventory = next_live = 0
        next_backfill = 0  # P2-14: run the 24h safety-net sweep as soon as the service starts.
        next_self = 0  # 教材私聊：启用教学之后才真正参与调度。
        failures = {'live': 0, 'backfill': 0, 'self': 0}
        last_success_at = None
        while not self.stop.is_set():
            now = time.time()
            scan_name = None
            try:
                if now >= next_identity:
                    next_identity = now + 60
                    self.identity = self.transport.identity()
                    self.authenticated.set()
                    if self.store.meta('service_epoch_ms') is None:
                        self.store.set_meta('service_epoch_ms', int(time.time() * 1000))
                    self.success('identity')
                if not self.authenticated.is_set():
                    self.stop.wait(2)
                    continue
                self.sync_hold(now)
                # 控制通道常驻：挂起时它是唯一活动；正常态也要跑，否则自聊里的纯文本
                # "下班"永远进不了 search（search 固定要求 @我 + 群聊）。
                if not controls.permits(self.home, 'receive', self.config.get('target_open_id')):
                    self.ensure_self_channel()
                    self.stop.wait(2)
                    continue
                self.control_tick(now)
                if self.held():
                    if not self._was_held:
                        self._was_held = True
                        logging.info('bridge held: collector idle, no search, no queue writes')
                    # 冻结所有扫描：不搜索就不可能入队，这是"零入队"的唯一可靠保证。
                    next_live = next_backfill = next_self = 0
                    self.stop.wait(1)
                    continue
                if self._was_held:
                    self._was_held = False
                    next_live = next_backfill = next_self = 0
                    logging.info('bridge resumed: collector active, off-window stays excluded')
                if now >= next_inventory:
                    next_inventory = now + 60
                    self.store.register_groups(self.transport.inventory(), time.time())
                    self.success('inventory', 'last_inventory_at')
                # Pick the most overdue scan so a struggling scan cannot starve the others.
                self.ensure_self_channel()
                self.sync_self_scan()
                due = []
                if now >= next_live:
                    due.append((next_live, 'live'))
                if now >= next_backfill:
                    due.append((next_backfill, 'backfill'))
                if teach_log.enabled_chat(self.home) and now >= next_self:
                    due.append((next_self, 'self'))
                if due:
                    scan_name = min(due)[1]
                if scan_name is None:
                    self.stop.wait(self.config_seconds('collector_poll_seconds', 0.5))
                    continue
                # Failure counts are per scan: a poisoned live cursor must not be reset merely
                # because backfill happened to fail five times in a row (and vice versa).
                try:
                    outcome = self.collect_scan(scan_name)
                except Exception as error:
                    failures[scan_name] += 1
                    count = failures[scan_name]
                    retryable = getattr(error, 'retryable', True)
                    kind = getattr(error, 'kind', None)
                    reset = ((isinstance(error, TransportError) and not retryable)
                             or count >= MAX_SCAN_FAILURES
                             or ('token' in str(error).lower() and kind != 'authorization'))
                    if reset:
                        self.store.reset_scan(scan_name)
                        failures[scan_name] = 0
                        logging.warning('search %s reset after failure: %s', scan_name, str(error)[:300])
                    self.error('collector', error)
                    width = max(WINDOW_FLOOR_MS, int(self.store.meta(scan_name + '_window_ms', WINDOW_DEFAULT_MS)))
                    if scan_name == 'live':
                        next_live = self.scan_retry_time(now, failures[scan_name])
                    elif scan_name == 'self':
                        next_self = self.scan_retry_time(now, failures[scan_name])
                    else:
                        next_backfill = self.scan_retry_time(now, failures[scan_name])
                else:
                    width = outcome['width']
                    if outcome.get('skipped'):
                        # 区间还没宽到能问（见 MIN_SCAN_SPAN_MS）：不是失败，别计失败次数，
                        # 隔一拍再来。
                        failures[scan_name] = 0
                        if scan_name == 'live':
                            next_live = now + 1
                        elif scan_name == 'self':
                            next_self = now + 1
                        else:
                            next_backfill = now + 1
                    elif outcome['notice'] is not None:
                        # A notice means the page was truncated: ingest what we got, shrink the
                        # configured window, drop the cursor and retry with backoff.
                        failures[scan_name] += 1
                        logging.warning('search %s incomplete notice=%s width=%sms', scan_name,
                                        str(outcome['notice'])[:250], width)
                        if scan_name == 'live':
                            next_live = self.scan_retry_time(now, failures[scan_name])
                        elif scan_name == 'self':
                            next_self = self.scan_retry_time(now, failures[scan_name])
                        else:
                            next_backfill = self.scan_retry_time(now, failures[scan_name])
                    else:
                        failures[scan_name] = 0
                        last_success_at = time.time()
                        if scan_name == 'live':
                            next_live = time.time() + self.config_seconds('live_interval_seconds', 3)
                        elif scan_name == 'self':
                            next_self = time.time() + self.config_seconds('self_scan_seconds', 10)
                        elif outcome['token'] is None:
                            self.store.set_meta('backfill_position_ms', outcome['end_ms'])
                            target = self.store.meta('backfill_target_ms', outcome['end_ms'])
                            if outcome['end_ms'] >= target:
                                self.store.set_meta('backfill_target_ms', None)
                                next_backfill = time.time() + self.config_seconds('backfill_sweep_seconds', 3600)
                            else:
                                next_backfill = time.time() + self.config_seconds('backfill_interval_seconds', 60)
                        else:
                            next_backfill = time.time() + self.config_seconds('backfill_interval_seconds', 60)
                self.collector_health(scan_name, width, failures[scan_name], last_success_at)
                self.stop.wait(self.config_seconds('collector_poll_seconds', 0.5))
            except Exception as error:
                self.error('collector', error)
                self.stop.wait(10)

    def scan_retry_time(self, now, failures):
        backoff = self.config_seconds('collector_max_backoff_seconds', 300)
        base = self.config_seconds('collector_backoff_seconds', 10)
        return now + min(backoff, base * max(1, 2 ** (failures - 1)))

    def p2p_readable(self):
        """私聊正文读得到吗。

        两种身份的判据不同（同一事实，两套权限体系）：
        * ``as_user``：需要 ``im:message.p2p_msg:get_as_user``（读用户自己的私聊正文）；
        * ``as_bot``：``im:message`` 就够——bot 能读**已知 chat_id、它自己参与的**私聊历史
          （``im +chat-messages-list --chat-id``）；它只是不能**枚举** p2p 会话
          （平台隐私限制，2026-12-01 真机核对）。
        结果按 5 分钟缓存：授权可以随时补，但不值得每一拍都去问一次。
        """
        now = time.time()
        if self._p2p_ok is not None and now - self._p2p_checked_at < 300:
            return self._p2p_ok
        try:
            # 身份差异由身份层决定（`p2p_history_scope`）：业务层不按身份写分支。
            needed = getattr(self.transport, 'p2p_history_scope', teach_log.P2P_READ_SCOPE)
            scopes, _error = self.scope_probe(now)
            granted = scopes if scopes is not None else self.transport.user_scopes()
            self._p2p_ok = needed in (granted or ())
        except Exception as error:  # noqa: BLE001 - 读不出授权就当读不到，别让通道误开
            logging.warning('self chat: 读不出授权范围（%s）', type(error).__name__)
            self._p2p_ok = False
        self._p2p_checked_at = now
        return self._p2p_ok

    def _maybe_register_bot_teach_chat(self, message, chat_id, teach_chat, groups):
        """as_bot 的"教材私聊"= owner 与 bot 的 DM：由**第一条来自 owner 的私聊消息**登记。

        为什么不能像 as_user 那样自动认会话：``--types p2p`` 只有 user token 能列，bot 侧被平台
        拒绝（"bot identity cannot list p2p chats"）。但 bot 收得到私聊事件、也读得了这个 chat
        的历史，所以"会话 id 从事件里学"是唯一可行且不越权的做法。
        """
        try:
            if teach_chat or not getattr(self.transport, 'teach_channel_from_events', False):
                return
            if teach_log.read_config(self.home):
                return      # 显式配置（含 teach disable）一律尊重
            if not isinstance(chat_id, str) or not chat_id or chat_id in groups:
                return      # 只认私聊；群聊不是教材私聊
            sender = message.get('sender') if isinstance(message.get('sender'), dict) else {}
            owner_ids = set()
            reader = getattr(self.transport, 'owner_open_ids', None)
            if callable(reader):
                owner_ids = set(reader() or ())
            if not owner_ids or sender.get('id') not in owner_ids:
                return
            if not self.p2p_readable():
                return
            teach_log.write_config(self.home, teach_log.default_channel(chat_id, int(time.time() * 1000)))
            # 会话换了/刚登记：把 self 扫描游标重置，**水位推到现在**（不是只清 active）。
            # 只清 active 会保留旧会话时代的水位，`teach_scan` 一直报"落后 N 天"
            # （2026-12-02 真机踩过：chat 换了但 watermark 还在 10 天前）。
            try:
                self.store.restart_scan('self', int(time.time() * 1000))
            except Exception:  # noqa: BLE001 - 重置失败不该阻断登记
                pass
            logging.info('bot teach channel enabled from owner DM: %s', chat_id)
        except Exception as error:  # noqa: BLE001 - 登记失败不该影响消息处理
            logging.warning('bot teach channel registration failed: %s', str(error)[:160])

    def ensure_self_channel(self):
        """默认开通私聊通道：没写过 teach.json 就自己认出本人会话并登记上去。

        以前这条路要求先 ``teach enable --chat <oc_…>``，可那个 chat_id 在飞书界面上
        根本看不到——用户没有任何能自己做对的动作，于是"默认关"对每个新机器都是死通道
        （同事机 2026-11-06：私聊里 @ 自己问黑五价格，一条都没进来，也没有任何地方报错）。
        所以：没有显式配置 = 默认开，会话由 ``p2p_target_id == 本人`` 算出来并落进 teach.json；
        显式 ``teach disable`` 一律尊重，服务不会把它按默认值重新打开。
        """
        if teach_log.read_config(self.home):
            return  # 显式配置（含 enabled:false、含坏配置）都不由默认值覆盖
        now = time.time()
        if self.store.meta('self_channel_first_try_ms') is None:
            # 记下"第一次尝试认会话"的时刻：区分"刚启动、马上就好"和"这个账号根本没有
            # 自己跟自己的会话"（后者要告诉人去飞书里发一条，干等下去永远好不了）。
            self.store.set_meta('self_channel_first_try_ms', int(now * 1000))
        if now - self._self_channel_try_at < 60:
            return
        self._self_channel_try_at = now
        if getattr(self.transport, 'teach_channel_from_events', False):
            # 教材私聊由入站私聊事件登记（见 `_maybe_register_bot_teach_chat`），这里不探测。
            return
        if not self.p2p_readable():
            logging.warning('self chat channel stays off: token 缺 im:message.p2p_msg:get_as_user，'
                            '补齐后会自动开通（teach status 也会一直显示未开通）')
            return
        try:
            chat_id = self.transport.self_chat_id()
        except Exception as error:  # noqa: BLE001 - 认不出就下一分钟再试，别写半个登记
            logging.warning('self chat channel: 认不出本人会话（%s）', str(error)[:200])
            return
        teach_log.write_config(self.home, teach_log.default_channel(chat_id, int(now * 1000)))
        logging.info('self chat channel enabled by default: %s', chat_id)

    def sync_self_scan(self):
        """教材私聊扫描只在教学启用期间存在：停用就清掉游标。

        注册交给 `collect_scan` 的首次分支（那里有 `scan_bounds` 与 origin 夹取，是唯一一份
        窗口算法）。这里如果再算一遍起点，就会出现"两个地方算同一个窗口"——第一次真机跑
        就是这么炸的：注册时 start==end，飞书直接拒（start_time must be earlier than end_time）。
        """
        if teach_log.enabled_chat(self.home):
            return
        scan = self.store.get_scan('self')
        if scan is not None and scan.get('active'):
            self.store.reset_scan('self')
            logging.info('self scan removed (teaching disabled)')

    def collect_scan(self, scan_name):
        """Run exactly one search page. Returns ids/cursor/notice; raises on transport failure."""
        chat_id = teach_log.enabled_chat(self.home) if scan_name == 'self' else None
        if scan_name == 'self' and not chat_id:
            self.sync_self_scan()
            return {'notice': None, 'width': 0, 'token': None, 'end_ms': 0, 'skipped': True}
        epoch = self.store.meta('service_epoch_ms') or 0
        width = max(WINDOW_FLOOR_MS, int(self.store.meta(scan_name + '_window_ms', WINDOW_DEFAULT_MS)))
        scan = self.store.get_scan(scan_name)
        if not scan or not scan.get('active') or not _usable_bounds(scan):
            # 坏游标（start >= end，例如旧版本注册时写坏的）必须当场重算：否则每一拍都会拿同一对
            # 非法边界去问飞书，日志里只剩 WARNING，扫描看着"在跑"其实一条也搜不到。
            target = int(time.time() * 1000)
            if scan_name == 'self':
                # 教材私聊：起点不早于「启用教学」那一刻，绝不回填启用之前的私聊历史。
                origin_ms = max(epoch, int(teach_log.read_config(self.home).get('enabled_at_ms') or 0))
                start, end = scan_bounds(epoch, target, target, width, origin_ms)
            elif scan_name == 'backfill':
                saved_target = self.store.meta('backfill_target_ms')
                if saved_target is None:
                    saved_target = target
                    self.store.set_meta('backfill_target_ms', saved_target)
                    self.store.set_meta('backfill_position_ms', max(epoch, saved_target - WINDOW_DEFAULT_MS))
                origin = max(epoch, saved_target - WINDOW_DEFAULT_MS)
                position = self.store.meta('backfill_position_ms', origin)
                start, end = scan_bounds(epoch, position, saved_target, width, origin)
            else:
                position = (scan or {}).get('watermark_ms', epoch)
                start, end = scan_bounds(epoch, position, target, width)
            if end - start < MIN_SCAN_SPAN_MS:
                # 刚启用教学的那几拍：可用区间只有几百毫秒（下界是"启用那一刻"），截到秒就是
                # 同一个时刻。这一拍不注册、也不搜——等时间自己走出一秒以上，绝不为了凑宽度
                # 回填启用之前的私聊历史。
                return {'notice': None, 'width': width, 'token': None, 'end_ms': end,
                        'skipped': True}
            self.store.begin_scan(scan_name, start, end)
            scan = self.store.get_scan(scan_name)
        # 推送型身份（as_bot 的长连接）没有"@我"的搜索接口，但它能按窗口对账：
        # 这里只问"这个身份有没有对账能力"，**不判断模式**（能力在实现类里）。
        collector_capability = getattr(self.transport, 'collect', None)
        reconciled = (collector_capability(scan_name, scan['start_ms'], scan['end_ms'])
                      if (chat_id is None and collector_capability is not None) else None)
        if reconciled is not None:
            result = reconciled
        elif chat_id is not None and not getattr(self.transport, 'search_supported', True):
            # as_bot 没有搜索接口：教材私聊按 chat_id 读窗口消息（推送型身份唯一能对账的方式）。
            # 以前这里直接调 `search()` → 每拍都抛 protocol，水位永不前进，doctor 一直报
            # "教材私聊的扫描落后 N 天"（2026-12-02 真机发现）。
            messages, complete = self.transport.chat_messages(chat_id, scan['start_ms'],
                                                              scan['end_ms'])
            ids = []
            for message in messages:
                mid = message.get('message_id') if isinstance(message, dict) else None
                if isinstance(mid, str) and mid and mid not in ids:
                    ids.append(mid)
            if not complete:
                # 一页读不完：按 notice 分支处理（缩小窗口、丢游标、下一拍重试）。
                self.store.ingest_partial_ids(scan_name, ids, time.time())
                width = max(WINDOW_FLOOR_MS, width // 2)
                self.store.set_meta(scan_name + '_window_ms', width)
                self.store.set_meta(scan_name + '_window_successes', 0)
                self.store.reset_scan(scan_name)
                return {'notice': 'window_too_large', 'width': width, 'token': None,
                        'end_ms': scan['end_ms']}
            result = {'ids': ids, 'next_token': None, 'notice': None}
        else:
            result = self.transport.search(scan['start_ms'], scan['end_ms'], scan.get('page_token'),
                                           chat_id=chat_id)
        ids, token, notice = list(result['ids']), result['next_token'], result.get('notice')
        if notice is not None:
            if ids:
                self.store.ingest_partial_ids(scan_name, ids, time.time())
            width = max(WINDOW_FLOOR_MS, width // 2)
            self.store.set_meta(scan_name + '_window_ms', width)
            self.store.set_meta(scan_name + '_window_successes', 0)
            self.store.reset_scan(scan_name)
            return {'notice': notice, 'width': width, 'token': token, 'end_ms': scan['end_ms']}
        self.store.ingest_search_page(scan_name, ids, token, time.time())
        if token is None:
            successes = self.store.meta(scan_name + '_window_successes', 0) + 1
            if successes >= WINDOW_GROWTH_SUCCESSES:
                width = min(WINDOW_DEFAULT_MS, width * 2)
                self.store.set_meta(scan_name + '_window_ms', width)
                self.store.set_meta(scan_name + '_window_successes', 0)
                logging.info('search %s window recovered to %sms', scan_name, width)
            else:
                self.store.set_meta(scan_name + '_window_successes', successes)
        self.success('collector', 'last_search_at')
        logging.info('search %s hits=%s more=%s', scan_name, len(ids), bool(token))
        return {'notice': None, 'width': width, 'token': token, 'end_ms': scan['end_ms']}

    def details(self):
        while not self.stop.is_set():
            if (not self.authenticated.is_set() or self.held()
                    or not controls.permits(self.home, 'receive', self.config.get('target_open_id'))):
                self.stop.wait(2)
                continue
            job = None
            try:
                job = self.store.claim_message('details', time.time(), 150)
                if not job:
                    group = self.store.next_group_probe(time.time())
                    if group:
                        try:
                            self.transport.probe_group(group['chat_id'])
                            self.store.group_access(group['chat_id'], True, None, time.time())
                        except TransportError as error:
                            self.store.group_access(group['chat_id'], False, str(error), time.time())
                            self.error('group_probe', error)
                    self.stop.wait(1)
                    continue
                mid = job.get('message_id') or job.get('id')
                message = self.transport.get_message(mid)
                sender = message.get('sender', {})
                chat_id = message.get('chat_id')
                teach_chat = teach_log.enabled_chat(self.home)
                self_chat = chat_id in self_chat_ids(self.config) or (teach_chat and chat_id == teach_chat)
                groups = {g['chat_id'] for g in self.store.groups() if g.get('present')}
                # as_bot：把 owner 的私聊会话登记成教材私聊（bot 无法枚举 p2p 会话，只能从事件学）。
                self._maybe_register_bot_teach_chat(message, chat_id, teach_chat, groups)
                if chat_id not in groups and not self_chat:
                    self.store.register_groups(self.transport.inventory(), time.time())
                    groups = {g['chat_id'] for g in self.store.groups() if g.get('present')}
                reason = None
                if message.get('deleted'):
                    reason = 'recalled'
                elif not self.transport.is_mentioned(message):
                    reason = 'not_personal_mention'
                elif (self.transport.needs_self_guard and not self_chat
                      and sender.get('id') == self.config['target_open_id']):
                    # 自聊只豁免回环过滤。仍须通过启用时间、消息类型和投递检查。
                    reason = 'own_message'
                elif sender.get('sender_type') == 'app' and self.config.get('reply_to_bots') is False:
                    # 别的机器人 @ 本人：不是人发的，回了就是 AI 互刷（真机上一条机器人长回复就能
                    # 把每日回复配额刷光，还会堆出一串 needs_attention / 死事件）。
                    # 默认保持旧行为（回复）；用 `feishu-bridge bots --disable` 显式关掉。
                    reason = 'bot_message'
                elif sender.get('sender_type') not in ('user', 'app'):
                    reason = 'unsupported_sender'
                elif int(message['create_time']) < (self.store.meta('service_epoch_ms') or 0):
                    reason = 'before_service_activation'
                elif chat_id in send_denied_chats(self.store):
                    # 这个会话平台不让发（外部群）。照旧入库（`ignored` 里查得到原话），
                    # 但不再产事件：入队只会得到一条永远发不出去的回复 + 一条"没能发出去"的提醒。
                    reason = 'send_denied_chat'
                elif chat_id not in groups and not self_chat:
                    reason = 'not_joined_group'
                fields = {'chat_id': message.get('chat_id'), 'parent_id': message.get('parent_id'),
                          'root_id': message.get('root_id'), 'thread_id': message.get('thread_id'),
                          'create_ms': int(message['create_time']), 'version': message_version(message),
                          'raw_json': json.dumps(message, ensure_ascii=False), 'text': message_text(message)[:16000],
                          'sender_type': sender.get('sender_type'), 'sender_id': sender.get('id')}
                # 私聊里的精确命令：**只认 bridge/commands.py 那张表**（确定性字符串匹配），
                # 不走模型推断；群里一律不执行（命令是主人对桥说话，不是群成员对桥说话）。
                # 命令通道：as_user=白名单自聊群；as_bot=主人与机器人的私聊（身份层判定）
                private_chat = self.transport.command_chat_ok(
                    chat_id, self_chat_ids=self_chat_ids(self.config),
                    chat_type=message.get('chat_type'), known_group=chat_id in groups)
                is_owner = (self.transport.is_owner(sender.get('id'))
                            and sender.get('sender_type') != 'app'
                            and not message.get('deleted'))
                # 本人通道可能也从推送或对账进来。只有已核实的本人才能进入私聊意图判读。
                if reason is None and teach_chat and chat_id == teach_chat and not is_owner:
                    reason = 'not_channel_owner'
                # 迟到的推送/回溯不能让挂起窗口里的命令在恢复后生效。
                if (reason == 'before_service_activation' or
                        int(message['create_time']) < (self.store.meta('hold_release_applied_ms') or 0)):
                    self.store.complete_details(mid, job['attempt_id'], time.time(), fields,
                                                state='ignored', error='before_service_activation')
                    continue
                command = command_table.match(message_text(message)) if (private_chat and is_owner) else None
                personal = (private_chat and is_owner and reason is None and self_chat
                            and chat_id not in groups and message.get('chat_type') != 'group'
                            and sender.get('sender_type') == 'user')
                if personal and command is None:
                    from . import desk_language
                    from . import discovery
                    words = teach_log.clean_text(fields['text'])
                    natural = desk_language.classify(words)
                    if natural:
                        command = ('desk', ('对话', (natural, fields.get('parent_id'))))
                    elif discovery.requested(words):
                        command = ('desk', ('本人核查', words))
                if command is not None and command[0] == 'desk':
                    if personal:
                        if not self._desk_command(mid, job['attempt_id'], fields, command[1]):
                            continue
                    else:
                        self.store.complete_details(mid, job['attempt_id'], time.time(), fields,
                                                    state='ignored', error=reason or 'not_personal_desk')
                    self.success('details')
                    continue
                if command is not None:
                    verb, payload = command
                    self.store.complete_details(mid, job['attempt_id'], time.time(), fields,
                                                state='ignored', error='command:%s' % verb)
                    self.run_command(verb, payload, chat_id, mid, time.time(),
                                     text=message_text(message), original=message)
                    self.store.group_access(chat_id, True, None, time.time())
                    self.success('details')
                    self.stop.wait(0.2)
                    continue
                if (private_chat and is_owner
                        and command_table.looks_like_command(message_text(message))
                        and self._guide_ready(chat_id, time.time())):
                    # 近似说法（停一下/继续/下班了）一律不执行，但也不许静默：回一句命令要精确。
                    # 有节流，免得同一句话反复发变成刷屏。
                    self.store.complete_details(mid, job['attempt_id'], time.time(), fields,
                                                state='ignored', error='command_unclear')
                    self.store.announce(time.time(), command_table.guide(), inbox_id=mid,
                                        uuid='guide:%s' % mid)
                    self.store.group_access(chat_id, True, None, time.time())
                    self.success('details')
                    self.stop.wait(0.2)
                    continue
                if self.is_control_message(message):
                    # 控制指令不是业务消息：先落成终态 ignored（否则挂起动作里的清队会把它
                    # 改成 dropped），再执行开关，绝不交给大脑。
                    self.store.complete_details(mid, job['attempt_id'], time.time(), fields,
                                                state='ignored', error='control_command')
                    self.handle_control_message(message, time.time())
                    self.stop.wait(0.2)
                    continue
                quoted_task = None
                if reason is None:
                    try:
                        for candidate in (message.get('parent_id'), message.get('root_id')):
                            quoted_task = (self.store.task_by_message(candidate)
                                           if isinstance(candidate, str) and candidate else None)
                            if quoted_task is not None:
                                break
                    except Exception as error:  # noqa: BLE001 - 账本查询失败按"没在谈任务"处理
                        logging.warning('task lookup failed mid=%s %s', mid, error)
                if reason is None and teach_chat and chat_id == teach_chat and quoted_task is not None:
                    # 引用任务里的消息：先问一句"这是不是批准"，不是才原样交给事件管道继续这个活。
                    # 这条分支必须在这里，不能只放在 route_self_chat 里——那个函数只处理
                    # "没引用任何东西"的私聊消息（详情管道在引用任务时根本不走它，见下）。
                    if self.try_task_approval(message, time.time(), chat_id):
                        self.store.complete_details(mid, job['attempt_id'], time.time(), fields,
                                                    state='ignored', error='task_approval')
                        self.store.group_access(chat_id, True, None, time.time())
                        self.success('details')
                        self.stop.wait(0.2)
                        continue
                    self_intent = None
                elif reason is None and teach_chat and chat_id == teach_chat:
                    # 教材私聊的唯一处理点：教材/指令就地办掉，提问/派活按原样交给事件管道。
                    override = self.route_self_chat(message, time.time())
                    if override is None:
                        self.store.complete_details(mid, job['attempt_id'], time.time(), fields,
                                                    state='ignored', error='teach_channel')
                        self.store.group_access(chat_id, True, None, time.time())
                        self.success('details')
                        self.stop.wait(0.2)
                        continue
                    fields['text'] = (override.get('text') or fields.get('text', ''))[:16000]
                    self_intent = override.get('self_intent')
                else:
                    self_intent = None
                # 唯一的大脑是外部消费者：只要这条消息该回，就写成事件交给它。
                # 没有内置 analyst 兜底——消费者不在线时消息停在 external_queued，doctor 报
                # consumer_offline，而不是让另一条能力不同的路替它答（HISTORY §14）。
                state = 'ignored' if reason else 'external_queued'
                event = None
                if reason is None:
                    attachments, attachments_error = self.inbound_attachments(message, mid)
                    text_for_model = fields.get('text')
                    if attachments:
                        # `message_text()` 对图片/文件消息给的占位符是"当前未读取附件内容"。
                        # 既然已经下到本机了还带着这句话，模型会同时看到"没读到"和"这是真实文件"
                        # 两个相反的事实（2026-11-30 review）。这里只说事实：附件在下面。
                        text_for_model = inbound_files.replace_placeholder(text_for_model)
                    task_meta, task_error = self.task_context(message, mid, text_for_model,
                                                             self_intent, time.time())
                    if task_error:
                        logging.warning('task ledger failed mid=%s %s', mid, task_error)
                    # 群/私聊只有一处判据：这个会话在不在群清单里（inventory 是唯一事实源）。
                    # 不能用 self_chat——它是"允许自己 @ 自己"的白名单，群里 @ 自己派活时它为真，
                    # 却仍是一条群消息（v7 的 chat_type 就是这么被写成 p2p 的，群规矩整段失效）。
                    event = {'kind': 'message', 'dedupe_key': 'message:' + mid,
                             'payload': self.external_payload(message, mid,
                                                             text=text_for_model,
                                                             self_intent=self_intent,
                                                             task=task_meta,
                                                             chat_type='group' if chat_id in groups else 'p2p',
                                                             attachments=attachments,
                                                             attachments_error=attachments_error)}
                    if personal:
                        event['payload']['personal'] = True
                if self.store.complete_details(mid, job['attempt_id'], time.time(), fields,
                                               state=state, error=reason, event=event):
                    self.store.group_access(message['chat_id'], True, None, time.time())
                self.success('details')
            except Exception as error:
                self.error('details', error)
                if job:
                    # P2-05: bound details retries exactly like analysis (8 attempts), otherwise a
                    # deterministic retryable error polls the rate-limited CLI forever.
                    permanent = ((isinstance(error, TransportError) and not error.retryable
                                  and error.kind != 'authorization')
                                 or job.get('attempts', 0) >= 8)
                    try:
                        self.store.retry_message(job.get('message_id') or job.get('id'),
                                                 job['attempt_id'], time.time(), str(error),
                                                 60, permanent)
                    except Exception as retry_error:  # noqa: BLE001 - 二次失败只记日志，绝不让线程死
                        logging.warning('details retry bookkeeping failed mid=%s %s', job.get('message_id'),
                                        retry_error)
                self.stop.wait(2)

    def sender(self):
        """唯一出口：按 outbox 行发。reply 要回读校验，say/retract 发出去即成功。"""
        while not self.stop.is_set():
            if not self.authenticated.is_set() or not self.enabled() or self.held():
                self.stop.wait(2)
                continue
            outgoing = None
            try:
                outgoing = self.store.claim_outbox(time.time(), 120)
                if not outgoing:
                    self.stop.wait(1)
                    continue
                if self.held():
                    # 认领瞬间刚切到挂起：放回队列（恢复时的清队会把它作废，不会补发）。
                    self.store.fail_outbox(outgoing['row_id'], outgoing['attempt_id'],
                                           time.time(), 'Bridge held', 30)
                    continue
                handler = {'reply': self.send_reply_row, 'say': self.send_say_row,
                           'retract': self.send_retract_row,
                           'file': self.send_file_row}.get(outgoing['kind'])
                if handler is None:
                    self.store.fail_outbox(outgoing['row_id'], outgoing['attempt_id'],
                                           time.time(), 'Unsupported outbox kind', 0, True)
                    continue
                handler(outgoing)
                self.success('sender')
                self.stop.wait(1)
            except Exception as error:
                self.error('sender', error)
                if outgoing and looks_like_send_denial(error):
                    # 平台不让在这个会话发消息：重试无意义，且每次重试都会换一条提醒。
                    # 记下会话（此后 details 直接判 `send_denied_chat`）+ 把本行收口成 dropped
                    # （不产生待办：这条内容已经不可能发出，人要做的是"去群里手动回"）。
                    try:
                        chat_id = outgoing.get('chat_id') or ''
                        first = self.mark_send_denied(chat_id, error)
                        # 按会话收口（连当前这一行一起）：同群其它待发行同样永远发不出去。
                        self.store.drop_chat_undeliverable(chat_id, time.time(), str(error))
                        if first:
                            self.notify_owner(
                                '「%s」这个会话我发不出去（飞书侧拒绝：权限或租户策略）。'
                                '以后这个群的消息我只记录、不再尝试回复，请你在飞书里手动回。'
                                '要恢复自动回复：feishu-bridge chats --allow %s'
                                % (self._chat_label(chat_id), chat_id),
                                key='send-denied:%s' % chat_id)
                    except Exception as bookkeeping_error:  # noqa: BLE001 - 记账失败不能打死发送线程
                        logging.warning('send-denied bookkeeping failed row=%s %s',
                                        outgoing.get('row_id'), bookkeeping_error)
                    self.stop.wait(2)
                    continue
                if outgoing:
                    permanent = isinstance(error, TransportError) and not error.retryable and error.kind != 'authorization'
                    try:
                        self.store.fail_outbox(outgoing['row_id'], outgoing['attempt_id'],
                                               time.time(), str(error), 60, permanent)
                    except Exception as bookkeeping_error:  # noqa: BLE001
                        logging.warning('sender bookkeeping failed row=%s %s', outgoing.get('row_id'),
                                        bookkeeping_error)
                    # 发不出去且已经交给人工时必须**告诉本人**一次：2026-12-02 真机事故是
                    # 命令回执被平台拒收（uuid 超长）后静静躺在 needs_attention，主人半小时
                    # 只看到"没反应"。按行去重，不会刷屏。
                    self._notify_lost_message(outgoing, error)
                self.stop.wait(2)

    def _notify_lost_message(self, outgoing, error):
        """一行出站内容彻底发不出去（进 needs_attention）时，给本人私聊说一声。"""
        try:
            row = self.store.get_outbox(outgoing['row_id'])
            if not row or row.get('state') != 'needs_attention':
                return
            reason = str(error)[:120]
            kind = '回执' if outgoing.get('kind') == 'say' else '回复'
            self.notify_owner(
                '有一条%s没能发出去（%s）：%s。发「帮助」看能做什么，或稍后重试。'
                % (kind, outgoing.get('kind'), reason),
                key='outbox-lost:%s' % outgoing.get('uuid'))
        except Exception as failure:  # noqa: BLE001 - 通知失败不能影响发送线程
            logging.warning('lost-message notice failed row=%s %s',
                            outgoing.get('row_id'), failure)

    def send_reply_row(self, outgoing):
        """kind='reply'：终回复。发出去后还要回读校验，校验通过才置 inbox completed。"""
        # v8：outbox 行号、来源消息 id、目标会话是三个标识符，不许再合成一个 mid。
        row_id, attempt = outgoing['row_id'], outgoing['attempt_id']
        inbox_id = outgoing.get('inbox_id')
        if not inbox_id:
            self.store.fail_outbox(row_id, attempt, time.time(),
                                   'Reply row has no source message', 0, True)
            return
        job = self.store.get_message(inbox_id)
        if job is None:
            self.store.fail_outbox(row_id, attempt, time.time(),
                                   'Source message vanished from inbox', 0, True)
            return
        original = json.loads(job['raw_json'])
        if outgoing['mode'] == 'send':
            fresh = self.transport.get_message(inbox_id)
            if fresh.get('deleted') or message_version(fresh) != job['version']:
                # 来源被撤回/改写：这条回复本来就不该发出去。落明确终态，**不产生待办**——
                # 消息都没了，人也没有可做的事（挂在待人工只会让 doctor 永远 warn）。
                self.store.drop_outbox(row_id, attempt, time.time(),
                                       'Source message recalled or edited; reply dropped',
                                       'source recalled; nothing to send')
                return
            if original['chat_id'] not in self.replyable_chats():
                self.store.fail_outbox(row_id, attempt, time.time(), 'Group no longer in confirmed inventory', 0, True)
                return
            reply_id = self.transport.reply(
                fresh, outgoing['body'], self.store.safe_outbox_uuid(outgoing['uuid']),
                before_send=self.send_guard(outgoing))
            if not self.store.outbox_sent(row_id, attempt, time.time(), reply_id):
                logging.error('outbox_sent rejected row=%s attempt=%s', row_id, attempt)
            logging.info('reply sent %s -> %s', inbox_id, reply_id)
            return
        reply = self.transport.get_message(outgoing['reply_id'])
        # as_user 校验本人 open_id；as_bot 校验 app_id——身份层给，不在这里分支。
        reason = verify_reply_reason(reply, original, outgoing['body'], self.transport.self_sender_id())
        if reason:
            # 回读是**只读复核**：正文/线程/@ 的不一致可能只是飞书那边的短暂同步延迟
            # （2026-12-01 真机：4 条回复当时判"mismatch"，十几小时后重新读回**完全一致**）。
            # 这类原因重读几次不会造成重复消息，所以先按可重试处理，到 verify_attempts 上限
            # （8 次）才交给人工；撤回/错会话/身份不符是真终态，直接判死。
            transient = reason.startswith(('Reply readback mismatch',
                                          'Reply mentions mismatch',
                                          'Reply thread mismatch'))
            # 原因分种类写进 error：正文被改 / @ 的对象不对 / 挂错了消息，运维一眼能分开。
            # 重试间隔 1 秒 × 最多 8 次 ≈ 8 秒内自行收敛；真对不上的才交给人工。
            self.store.fail_outbox(row_id, attempt, time.time(), reason,
                                   1 if transient else 0, not transient)
            return
        if not self.store.outbox_verified(row_id, attempt, time.time()):
            logging.error('outbox_verified rejected row=%s attempt=%s', row_id, attempt)
        logging.info('reply verified %s -> %s', inbox_id, outgoing['reply_id'])

    def _artifact_roots(self):
        """允许外发的根：``<home>/work`` + 配置里的 ``worker.work_root``。

        为什么必须两个：Windows（cmd-interop）上 ``worker.work_root`` **必须**配到
        ``/mnt/<盘符>/…``（否则 cmd.exe 拒绝以 UNC 为 cwd），那时产物根本不在
        ``<home>/work`` 下面。只认 home 会让 Windows 上"所有文件都被拒发"——
        这正是"平台不同、语义必须相同"要挡住的那类差异。
        """
        roots = [str(self.home / 'work')]
        block = self.config.get('worker') if isinstance(self.config, dict) else None
        configured = (block or {}).get('work_root') if isinstance(block, dict) else None
        if isinstance(configured, str) and configured.strip():
            candidate = os.path.expanduser(configured.strip())
            if os.path.isabs(candidate):
                roots.append(candidate)
                # cmd-interop 上配置可能写成 Windows 形态（`C:\work\demo`），而干活的
                # workbench 会把它换算成 `/mnt/c/work/demo` 再建目录。两种写法指的是同一个
                # 目录，所以两个形态都认——否则"生产者按 /mnt 写、消费者按 C:\ 判"会全部拒发。
                from . import workbench as workbench_module
                mapped = str(workbench_module._interop_posix_path(candidate))
                if os.path.isabs(mapped) and mapped != candidate:
                    roots.append(mapped)
            else:
                # 相对路径在 service 与干活端进程里会按**各自的 cwd** 展开，两边不一致时
                # 结果是"全部拒发"。宁可不认这个根，也不能让它悄悄改变含义。
                logging.warning('worker.work_root 不是绝对路径，忽略：%r', configured)
        safe = []
        for root in roots:
            real = os.path.realpath(root)
            if real in (os.sep, os.path.realpath(str(self.home))):
                logging.warning('拒绝把 %s 当作附件允许根（太宽）', real)
                continue
            safe.append(real)
        return safe

    def _artifact_problem(self, attach):
        """发送前的附件校验：返回空串=可以发，否则是"为什么不发"。

        为什么必须在这里再校验一次（dsh-im 的产物 provenance）：库里存的是**路径**，
        而真正发送发生在另一个时刻/另一个进程。路径可以在中间被换掉、被删掉、被换成链接。
        只认三件事：在本机 work 根下的普通文件、大小对得上、摘要对得上。
        """
        path = attach.get('path')
        try:
            resolved = os.path.realpath(str(path))
        except OSError as error:
            return '附件路径无效：%s' % error
        roots = self._artifact_roots()
        inside = False
        target_key = _path_key(resolved)
        for root in roots:
            try:
                if (os.path.commonpath([_path_key(root), target_key])
                        == _path_key(root)):
                    inside = True
                    break
            except ValueError:  # 不同盘符（Windows）会抛：那就肯定不在这个根下
                continue
        if not inside:
            return '附件不在允许的工作根下（%s），拒绝外发' % ' / '.join(roots)
        if os.path.islink(str(path)):
            return '附件是符号链接，拒绝外发'
        try:
            info = os.stat(resolved)
        except OSError:
            return '附件已经不在了'
        if not os.path.isfile(resolved):
            return '附件不是普通文件'
        expected = attach.get('bytes')
        if not isinstance(expected, int) or expected <= 0:
            return '附件登记里没有大小，拒绝外发（没法校验）'
        if info.st_size != expected:
            return '附件大小与登记时不一致（%d → %d）' % (expected, info.st_size)
        if info.st_size > self.FILE_SEND_LIMIT_BYTES:
            return '附件超过回传上限（%.1f MB）' % (info.st_size / (1024.0 * 1024.0))
        digest = attach.get('sha256')
        if not isinstance(digest, str) or not _SHA256_RE.match(digest):
            return '附件登记里没有有效摘要，拒绝外发（没法校验）'
        if digest:
            actual = hashlib.sha256()
            try:
                with open(resolved, 'rb') as stream:
                    for chunk in iter(lambda: stream.read(1 << 20), b''):
                        actual.update(chunk)
            except OSError as error:
                return '附件读不出来：%s' % error
            if actual.hexdigest() != digest:
                return '附件内容与登记时不一致（摘要不符）'
        return ''

    def _apologize_missing_file(self, outgoing, attach, problem):
        """文件没发出去时补一句（同一 inbox 挂一句 say）。失败只记日志，不再递归排队。"""
        try:
            scope = outgoing.get('inbox_id')
            body = ('有个文件没能发上来（%s）：%s。文件还在本机，路径见上面那句汇总。'
                    % (attach.get('name') or '未命名', problem))
            if scope:
                self.store.announce(time.time(), body, inbox_id=scope,
                                    uuid='file-skip:%s' % outgoing['uuid'])
        except Exception as error:  # noqa: BLE001 - 补话失败不能连累 sender 主循环
            logging.warning('file apology failed row=%s %s', outgoing.get('row_id'), error)

    def send_file_row(self, outgoing):
        """kind='file'：把本机文件发成飞书文件消息。

        与回读校验的分工：文件消息读回来只能证明"有那么一条文件消息"，证明不了字节，
        所以**发送前**做摘要/大小校验（`_artifact_problem`），发送后只记回执。
        """
        row_id, attempt = outgoing['row_id'], outgoing['attempt_id']
        try:
            attach = json.loads(outgoing.get('attach') or '{}')
        except ValueError:
            attach = {}
        if not isinstance(attach, dict):
            attach = {}
        problem = self._artifact_problem(attach)
        if problem:
            # 明确失败、**不重试**：文件变了/没了就不许发；群里已经有路径，人可以自己去取。
            self.store.fail_outbox(row_id, attempt, time.time(), problem, 0, True)
            logging.warning('file row refused row=%s %s', row_id, problem)
            # 摘要那句已经说明回传队列中的文件数：少发了就必须说一声，
            # 否则群里那份承诺永远不兑现，而且没人知道（2026-11-30 review P2-7）。
            self._apologize_missing_file(outgoing, attach, problem)
            return
        # 必须先过 send_guard：它校验租约并写 first_send_at。少了这一步，`fail_outbox` 就
        # 分不出"还没发出去（可重试）"和"可能已经发出去了（不许重试）"，一次网络超时会让
        # 这一行每 60 秒重试一次、永不收敛，而 claim_outbox 的前驱门禁还会把同一消息后面
        # 的行（摘要、进度、第二条回复）全堵死。
        self.send_guard(outgoing)()
        message_id = self.transport.send_file(
            outgoing['chat_id'], attach['path'],
            dedupe_key=self.store.safe_outbox_uuid(outgoing['uuid']))
        if not self.store.outbox_file_sent(row_id, attempt, time.time(), message_id):
            logging.error('outbox_file_sent rejected row=%s attempt=%s', row_id, attempt)
            return
        logging.info('file sent row=%s bytes=%s name=%s',
                     row_id, attach.get('bytes'), attach.get('name'))

    def send_say_row(self, outgoing):
        """kind='say'：补充说明。有来源消息就回到那条下面，没有就发到会话里。

        与 reply 的差别：不参与回读校验（没有「对方到底看没看见」这回事），也不改 inbox 状态——
        ``outbox_marked()`` 只写 outbox。失败由 ``fail_outbox()`` 按 kind 走 retry_wait/needs_attention。
        """
        row_id, attempt = outgoing['row_id'], outgoing['attempt_id']
        inbox_id, chat_id = outgoing.get('inbox_id'), outgoing.get('chat_id')
        if inbox_id:
            job = self.store.get_message(inbox_id)
            if job is None:
                self.store.fail_outbox(row_id, attempt, time.time(),
                                       'Say source message vanished from inbox', 0, True)
                return
            original = json.loads(job['raw_json'])
            message_id = self.transport.reply(
                original, outgoing['body'],
                self.store.safe_outbox_uuid(outgoing['uuid']),
                before_send=self.send_guard(outgoing))
        else:
            if not chat_id:
                self.store.fail_outbox(row_id, attempt, time.time(),
                                       'Proactive say has no target chat', 0, True)
                return
            # 主动消息没有 reply 的发射前钩子：自己校验租约并打 dispatch 标记。
            self.send_guard(outgoing)()
            message_id = self.transport.send_text(
                chat_id, outgoing['body'],
                dedupe_uuid=self.store.safe_outbox_uuid(outgoing['uuid']))
        if not self.store.outbox_marked(row_id, attempt, time.time(), message_id):
            logging.error('outbox_marked rejected row=%s attempt=%s', row_id, attempt)
        logging.info('say sent row=%s -> %s', row_id, message_id)

    def send_retract_row(self, outgoing):
        """kind='retract'：撤回本桥发出去的那条。撤回失败只落 needs_attention，绝不回一句解释
        （那会再排一条出站，撤回失败 → 再失败 → 递归）。"""
        row_id, attempt = outgoing['row_id'], outgoing['attempt_id']
        target_message_id = outgoing.get('target_mid')
        if not target_message_id:
            self.store.fail_outbox(row_id, attempt, time.time(),
                                   'Retract row has no target message', 0, True)
            return
        target = self.store.get_outbox_by_message_id(target_message_id)
        if target is None:
            self.store.fail_outbox(row_id, attempt, time.time(),
                                   'Retract target is not a message this bridge sent', 0, True)
            return
        self.send_guard(outgoing)()
        self.transport.delete_message(target_message_id)
        if not self.store.outbox_retracted(row_id, attempt, time.time(),
                                           target_row_id=target['row_id']):
            logging.error('outbox_retracted rejected row=%s attempt=%s', row_id, attempt)
        logging.info('retract sent row=%s -> %s', row_id, target_message_id)

    def send_guard(self, outgoing):
        def validate():
            now = time.time()
            if self.stop.is_set() or self.held() or not self.authenticated.is_set() or not self.enabled():
                raise TransportError('Sending paused/stopping or authentication unavailable', 'send_guard')
            row_id = outgoing['row_id']
            current = self.store.get_outbox(row_id)
            # P1-01: the 3300s idempotency window only applies once a request was actually
            # dispatched, so a pre-dispatch abort can never turn into outcome_unknown.
            if (not current or current['state'] != 'send_started'
                    or current['attempt_id'] != outgoing['attempt_id']
                    or not current['lease_until'] or current['lease_until'] - now <= 36
                    or (current['kind'] in ('reply', 'say') and current['first_send_at'] is not None
                        and now - current['first_send_at'] >= 3300)):
                raise TransportError('Stale send attempt or idempotency safety window expired', 'send_guard')
            from . import km_delivery
            if any(current.get(field) != outgoing.get(field) for field in
                   ('kind', 'body', 'attach', 'chat_id', 'inbox_id')):
                raise TransportError('发送内容或接收目标已变化', 'send_guard', retryable=False)
            if (current['kind'] == 'file' or current.get('attach')) and not controls.permits(
                    self.home, 'attachments', self.config.get('target_open_id')):
                raise TransportError('当前未允许飞书附件外发', 'send_guard', retryable=False)
            km_delivery.validate(self, current)
            # Stamp dispatch right before the real subprocess request starts.
            if not self.store.mark_send_dispatched(row_id, outgoing['attempt_id'], now):
                raise TransportError('Stale send attempt; dispatch marker was rejected', 'send_guard')
        return validate

    def self_channel_waited_s(self):
        """从第一次尝试认本人会话到现在过了几秒（没试过就是 None）。"""
        first = self.store.meta('self_channel_first_try_ms')
        if not isinstance(first, int):
            return None
        return max(0.0, time.time() - first / 1000.0)

    def teach_channel_status(self):
        """教材私聊的采集状态：它和群消息是同一个管道，所以健康度也要一起报出来。

        没有这个字段时，"教学看着开着但私聊没人回"只能靠人翻日志（HISTORY §10.2 的 ④）。
        """
        chat_id = teach_log.enabled_chat(self.home)
        if not chat_id:
            # 没写过配置 = 默认开通，所以"没开"必须带原因（缺权限 / 还没认出来 / 明确关掉）。
            config = teach_log.read_config(self.home)
            # 授权判定与能力快照共用同一次探测（`scope_probe`），不各起一次子进程。
            if getattr(self.transport, 'teach_channel_from_events', False):
                # bot 的私聊通道靠"owner 先发一条私聊"登记；这不是缺权限，别报 no_p2p_scope。
                reason = 'waiting_first_dm'
            else:
                scopes = self.scope_probe()[0]
                reason = teach_log.channel_reason(config, scopes, self.self_channel_waited_s())
            status = {'enabled': False, 'reason': reason}
            if reason in ('detecting', 'no_p2p_scope'):
                status['default_on'] = True
            return status
        epoch = self.store.meta('service_epoch_ms') or 0
        # 不报 scan.active：一个窗口搜完它就是 0，那是正常节奏不是故障（健康看落后多少秒）。
        return {'enabled': True,
                'watermark_lag_s': self.collector_watermark_lag('self', epoch, time.time())}

    # --- 能力快照（bridge/capabilities.py 是唯一判定处，这里只负责探测与缓存）----
    #: 授权探测的缓存秒数：``auth status --json`` 是一次子进程，不值得每个心跳都问一遍。
    CAPABILITY_PROBE_SECONDS = 300
    #: 探测**失败**时缩短到 60 秒，让"CLI 一时起不来"能在下一分钟自己恢复。
    #: "已经实测通过"的能力证据在这么久内不再重新下载/重测（1 小时）。
    EVIDENCE_TTL_SECONDS = 3600
    CAPABILITY_PROBE_ERROR_SECONDS = 60

    #: bot 证据探测的取样窗口（天）：最近这么久内的消息/回复可以当"权限确实有"的证据。
    BOT_PROBE_WINDOW_DAYS = 30
    #: bot 证据探测最多看几条消息（够找到一条带资源的就行，别把整库扫一遍）。
    BOT_PROBE_SAMPLE = 50

    def _bot_scope_probe(self, now):
        """bot 模式的能力证据：用**只读真实调用**得出"应用权限确实有"。

        为什么不能像 user 那样读 scope 清单：lark-cli 的 `auth status` 对 bot 只回
        ``status: ready``（没有 scope 列表），`auth check` 又只查用户 token。于是 bot 模式
        以前只能判 ``degraded``（不知道）——而 `capabilities.can()` 只认 `verified`，
        结果是"同一台机器换成 bot 身份，附件回传/入站附件被静默判不能"。

        证据规则（全部只读，失败即不记）：
        * `inventory()` 成功 → 有 ``im:chat:readonly``；
        * 读一条最近收到的消息成功 → 有 ``im:message``；
        * 从一条带附件的消息**真下载一次** → 有 ``im:resource``（上传与下载是同一个权限）；
        * 最近确有 ``reply_verified`` 的回复 → 有 ``im:message:send_as_bot``。
        """
        granted, missing = set(), set()
        evidence = {}

        def note_denied(scope, failure):
            """只有平台**明确拒绝**（authorization）才算"测过且没有"；网络错误只算没测到。"""
            if isinstance(failure, TransportError) and getattr(failure, 'kind', '') == 'authorization':
                missing.add(scope)
                return 'denied'
            return type(failure).__name__

        reader = getattr(self.transport, 'inventory', None)
        if callable(reader):
            try:
                chats = reader()
                if isinstance(chats, list):
                    granted.add('im:chat:readonly')
                    evidence['chats'] = len(chats)
            except Exception as failure:  # noqa: BLE001 - 探测失败只影响判定，不影响主流程
                evidence['chats'] = note_denied('im:chat:readonly', failure)
        try:
            samples = self.store.probe_recent_messages(now, days=self.BOT_PROBE_WINDOW_DAYS,
                                                      limit=self.BOT_PROBE_SAMPLE)
        except Exception as failure:  # noqa: BLE001
            samples = []
            evidence['samples'] = type(failure).__name__
        message_id = samples[0]['id'] if samples else None
        if message_id:
            try:
                self.transport.get_message(message_id)
                granted.add('im:message')
                evidence['read_message'] = 'ok'
            except Exception as failure:  # noqa: BLE001
                evidence['read_message'] = note_denied('im:message', failure)
        if 'im:resource' not in granted:
            from . import inbound as inbound_module
            # 已验证过的能力在 EVIDENCE_TTL 内不重复真下载：探测每 300s 一次，
            # 每次下载一个历史附件是长期 IO/配额成本（2026-12-01 圆桌 P2）。
            prior = getattr(self, '_evidence_verified', {})
            known_at = prior.get('im:resource')
            if known_at and now - known_at < self.EVIDENCE_TTL_SECONDS:
                granted.add('im:resource')
                evidence['download'] = 'cached'
                samples = []
            for sample in samples:
                try:
                    payload = json.loads(sample.get('raw_json') or '{}')
                except ValueError:
                    continue
                found = inbound_module.attachments_of(payload)
                if not found:
                    continue
                item = found[0]
                probe_dir = tempfile.mkdtemp(prefix='capability-probe-')
                try:
                    self.transport.download_resource(sample['id'], item['key'], item['kind'],
                                                     Path(probe_dir), 'probe')
                    granted.add('im:resource')
                    evidence['download'] = item['kind']
                    evidence.setdefault('verified_at', {})['im:resource'] = now
                except Exception as failure:  # noqa: BLE001
                    evidence['download'] = note_denied('im:resource', failure)
                finally:
                    shutil.rmtree(probe_dir, ignore_errors=True)
                break
        try:
            if self.store.has_recent_sent_reply(now, days=self.BOT_PROBE_WINDOW_DAYS):
                granted.add('im:message:send_as_bot')
                evidence['sent_reply'] = True
        except Exception as failure:  # noqa: BLE001
            evidence['sent_reply'] = type(failure).__name__
        verified = dict(getattr(self, '_evidence_verified', {}))
        verified.update(evidence.get('verified_at') or {})
        if 'im:resource' in granted and 'im:resource' not in verified:
            verified['im:resource'] = now
        self._evidence_verified = verified
        self._scopes_evidence = evidence
        self._scopes_missing = missing
        return granted or None

    def scope_probe(self, now=None):
        """实测到的授权集合（带缓存）：``(scopes, error)``，读不到时 ``scopes=None``。

        同一份探测同时服务能力快照与教材通道判定——以前两处各起一次子进程，
        "缺哪个 scope"就有两个答案。
        """
        now = time.time() if now is None else now
        ttl = self.CAPABILITY_PROBE_ERROR_SECONDS if self._scopes_error else self.CAPABILITY_PROBE_SECONDS
        if self._scopes_at and now - self._scopes_at < ttl:
            return self._scopes, self._scopes_error
        from .identity import identity_mode
        try:
            # identity-branch: 两种身份的**权限体系**不同（用户 token scope vs 应用权限），
            # 探测方式必然不同；业务语义（能不能回复/发文件）仍由同一张能力表判定。
            if identity_mode(self.config) == 'bot':
                # bot 没有 scope 清单可读：用只读调用换证据（见 `_bot_scope_probe`）。
                scopes, error = self._bot_scope_probe(now), ''
                if not scopes:
                    error = 'bot-permission-probe-inconclusive'
            else:
                reader = getattr(self.transport, 'granted_scopes', None)
                if not callable(reader):
                    reader = getattr(self.transport, 'user_scopes', None)
                if not callable(reader):
                    self._scopes, self._scopes_error, self._scopes_at = (
                        None, 'identity-has-no-scope-probe', now)
                    return self._scopes, self._scopes_error
                scopes, error = reader(), ''
        except Exception as failure:  # noqa: BLE001 - 探测失败只降级，不能让心跳线程挂掉
            scopes, error = None, type(failure).__name__
        if not hasattr(self, '_scopes_missing') or scopes is None:
            self._scopes_missing = set()
        self._scopes, self._scopes_error, self._scopes_at = scopes, error, now
        return scopes, error

    def capability_snapshot(self, now=None):
        """本机能力快照（写进 ``status.json.capabilities``，`doctor` 直接读它）。

        判定全在 ``bridge/capabilities.py``：这里不做任何"大概能行"的判断，只把探测结果
        交出去。探测失败记成 ``degraded/probe-failed`` 而不是 ``verified``——宁可说不知道。
        """
        from . import capabilities as capability_model
        now = time.time() if now is None else now
        scopes, error = self.scope_probe(now)
        from .identity import identity_mode
        return capability_model.snapshot(scopes=scopes, mode=identity_mode(self.config),
                                         now=now, probe_error=error,
                                         missing=getattr(self, '_scopes_missing', set()))

    def _pending_approval_status(self):
        """等批的卡有几张、最久等了多久：status/doctor 要能看见"活卡在等人"。"""
        try:
            cards = self.pending_cards()
        except Exception:  # noqa: BLE001 - 状态写不进去时退化成空，不阻塞心跳
            return {'count': 0, 'oldest_seconds': 0}
        now = time.time()
        oldest = 0.0
        for task in cards:
            try:
                oldest = max(oldest, now - float(task.get('created_at') or now))
            except (TypeError, ValueError):
                continue
        return {'count': len(cards), 'oldest_seconds': int(oldest)}

    def write_status(self):
        self.store.recover(time.time())
        with self.health_lock:
            health = json.loads(json.dumps(self.health))
        state = self.hold_state()
        active = bool(state.get('active'))
        health.update(pid=os.getpid(), heartbeat_at=time.time(), authenticated=self.authenticated.is_set(),
                      sending_enabled=self.enabled(), identity=self.identity,
                      workers={t.name: t.is_alive() for t in self.threads},
                      external_mode=True,
                      stats=self.store.stats(), service_epoch_ms=self.store.meta('service_epoch_ms'),
                      running_release=running_release(),
                      # 挂起不是故障：mode 让 status/doctor 能区分"下班"与"坏了"。
                      mode='held' if active else ('running' if controls.permits(
                          self.home, 'receive', self.config.get('target_open_id')) else 'local'),
                      held=active,
                      held_since=state.get('since_ms'),
                      held_by=state.get('by'),
                      held_reason=state.get('reason'),
                      last_release_at=state.get('last_release_at_ms'),
                      dropped_during_hold=self.store.meta('hold_dropped_current') or 0,
                      dropped_total=self.store.meta('hold_dropped_total') or 0,
                      pending_approval=self._pending_approval_status(),
                      capabilities=self.capability_snapshot(),
                      control_channel='polling' if self_chat_ids(self.config) else 'unconfigured',
                      send_denied_chats=sorted(send_denied_chats(self.store)),
                      teach_channel=self.teach_channel_status())
        atomic_json(self.home / 'status.json', health)

    def mark_send_denied(self, chat_id, reason):
        """记下「这个会话发不出去」；返回是否**第一次**记（决定要不要提醒人）。"""
        if not isinstance(chat_id, str) or not chat_id.startswith('oc_'):
            return False
        denied = send_denied_chats(self.store)
        if chat_id in denied:
            return False
        denied.add(chat_id)
        self.store.set_meta(SEND_DENIED_KEY, sorted(denied))
        logging.warning('send denied for chat %s：%s', chat_id, str(reason)[:200])
        return True

    def _chat_label(self, chat_id):
        """会话叫什么：群册里查名字，查不到就退回 id（提醒里给人看，不猜）。"""
        try:
            for group in self.store.groups():
                if group.get('chat_id') == chat_id:
                    return group.get('name') or chat_id
        except Exception:  # noqa: BLE001 - 只是取个名字
            pass
        return chat_id

    def notify_owner(self, body, key):
        """给本人私聊说一句：去重 + 每小时上限 + **绝不抛错**。

        与 ``feishu-bridge notify`` 同一套闸门（``bridge/notify.py`` 是唯一实现），
        区别只是发送用服务进程已经在用的 transport（不再起一个 CLI）。
        """
        try:
            from . import notify as notify_module
            state = notify_module.read_state(self.home)
            decision, reason = notify_module.decide(state, key, cap=notify_module.MAX_PER_HOUR)
            if decision != 'send':
                logging.info('owner notify skipped (%s): %s', decision, reason)
                return False
            owner = self.config.get('target_open_id')
            if not owner:
                return False
            text = render_reply(body, self.config.get('signature'),
                                owner=owner_name_at(self.home),
                                self_open_id=self.config.get('target_open_id'))
            result = self.transport.send_dm(owner, text)
            chat_id = result.get('chat_id') if isinstance(result, dict) else None
            atomic_json(notify_module.state_path(self.home),
                        notify_module.record(state, key, chat_id=chat_id))
            return True
        except Exception as error:  # noqa: BLE001 - 通知是旁路，失败只记日志
            logging.warning('owner notify failed key=%s %s', key, error)
            return False

    def fire_reminders(self):
        """暂停时保留 pending，重新启用后按实际时间标注延迟。"""
        from . import remind as reminder
        if self.held() or not self.enabled():
            return
        now = time.time()
        now_ms = int(now * 1000)
        for row in self.store.due_reminders(now_ms):
            body = render_reply(reminder.body_for(row, now_ms), self.config.get('signature'),
                                owner=owner_name_at(self.home),
                                self_open_id=self.config.get('target_open_id'))
            self.store.queue_reminder(row['id'], body, now)
        # 投递不确定时只提示核对，不重新发送提醒正文。
        for row in self.store.failed_reminders():
            if self.held() or not self.enabled():
                return
            if self.notify_owner('提醒 #%s 未能确认送达，请用 remind status 核对。' % row['id'],
                                 'remind-failed:%s' % row['id']):
                self.store.reminder_notified(row['id'])

    def close(self, timeout=5.0):
        """停 → join → **断言线程真的退出** → 关库。幂等。

        顺序不能反：库被关掉时若还有 worker 在跑 SQL，轻则 ProgrammingError，
        重则（共用连接时）损坏 libsqlite3 的堆。所以先停、再等、确认死了才关。

        ``timeout`` 是**总预算**（不是每个线程各一份）：launchd 的退出超时只有 60 秒，
        四个线程各等 15 秒就会在关库中途被 SIGKILL。
        """
        self.stop.set()
        deadline = time.monotonic() + max(0.0, timeout)
        for thread in self.threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        alive = [thread.name for thread in self.threads if thread.is_alive()]
        if alive:
            raise RuntimeError('worker threads still alive at shutdown: %s' % ', '.join(alive))
        self.store.close()

    def run(self):
        owner = self.config.get('target_open_id')
        if self.store.meta('workspace_owner', owner) != owner:
            raise RuntimeError('账号与本机账本不一致，请恢复原账号配置。')
        if self.store.recover_reminders():
            logging.warning('旧版提醒的投递结果未知，请用 remind status 核实')
        if (self.home / 'workspace.enabled').is_file():
            from . import desk_server
            desk_server.start(self)
        for name in WORKER_NAMES:
            thread = threading.Thread(target=getattr(self, name), name=name, daemon=True)
            self.threads.append(thread)
            thread.start()
        heartbeat = max(0.01, self.config_seconds('heartbeat_seconds', 3))
        try:
            while not self.stop.wait(heartbeat):
                try:
                    if not self.held():
                        self.store.expire_external(time.time(), self.external_reply_timeout())
                        self.store.emit_attention_events(time.time())
                        # 停滞窗口不能借用"回话超时"：一条 >10 分钟的编码活跑着时 updated_at
                        # 没人刷，会被这里判死并翻回 open，跑完的结论就再也没地方落（圆桌 P0）。
                        # 干活端现在每 60 秒刷一次心跳；这里再给一个足够宽的窗口兜底。
                        recovered = self.store.recover_tasks(
                            time.time(), max(self.external_reply_timeout(), 1800))
                        if recovered:
                            # 只记日志不够：至少让状态文件里能看到"这一拍恢复了几个任务"。
                            logging.warning('recover_tasks: %d 个停滞任务已重新排队（已清 approval_mid）',
                                            recovered)
                        try:
                            stale = self.store.escalate_stale_work(time.time())
                            if stale:
                                logging.warning('escalate_stale_work: %d 个机器没接的活已改成留给人', stale)
                        except Exception:  # noqa: BLE001 - 升级失败不能拖垮主循环
                            logging.exception('escalate_stale_work failed; service continues')
                        self.expire_task_cards(time.time())
                        # 挂起期间不响：恢复后这一批会带着"晚了多少分钟"补发（见 remind.body_for）。
                        self.fire_reminders()
                        self.cleanup_inbound()
                        if self.authenticated.is_set():
                            from . import desk_flow
                            desk_flow.wake(self, time.time())
                except Exception:
                    logging.exception('external event sweep failed; service continues')
                try:
                    self.write_status()
                except Exception:
                    # P2-10: one failed status write (disk full, torn config) must not crash-loop
                    # the whole service; keep recovering queues and try again on the next beat.
                    logging.exception('status cycle failed; service continues')
                    self.stop.wait(min(3, heartbeat))
        finally:
            self.close(timeout=40)


def foreground(home):
    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)
    os.umask(0o077)
    lock = (home / 'service.lock').open('w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit('A bridge process already owns this state directory')
    handler = RotatingFileHandler(str(home / 'bridge.log'), maxBytes=2_000_000, backupCount=3, encoding='utf-8')
    logging.basicConfig(level=logging.INFO, handlers=[handler], format='%(asctime)s %(levelname)s %(message)s')
    config = json.loads((home / 'config.json').read_text())
    service = Service(home, config)
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: service.stop.set())
    logging.info('service starting pid=%s', os.getpid())
    try:
        service.run()
    finally:
        logging.info('service stopped')
        lock.close()
