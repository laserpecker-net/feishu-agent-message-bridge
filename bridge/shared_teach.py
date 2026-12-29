"""共享教材（KS）客户端访问层：身份头、三个端点、本机状态读取。

**进程边界**（``KS-PROTOCOL.md`` §0）：只有 ``feishu-bridge events claim`` 与几个一次性
CLI 命令会调 KS；bridge 常驻服务与 consumer 都不直连。所以这里没有连接池、没有结果缓存
（PROTOCOL §4：v1 无缓存）——一次调用开一次连接、用完就关。claim 路径例外：为守住
700ms 的**绝对**截止线，会起一条 DNS 解析线程（信号量限 1）和一条到点 ``shutdown``
socket 的定时线程（每次调用最多 1 条，``finally`` 取消并回收）。

**HTTP 写接口（share/revoke/list/report）归本文件**：``bridge/cli.py`` 只做交互、确认与
退出码（0/2/4），不自己拼请求；超时、重试、错误分类只有这一处实现（两套 socket/分类 =
改一处忘一处）。

三条硬约束（改这个文件前先读）：

1. **绝不抛异常**。claim 是回消息的必经路径，KS 挂掉/回话离谱都不能让 claim 失败：
   每个公开函数都返回一个带 ``state`` 的字典，调用方按 state 决定"纯本地/停用/重放"。
   ``state`` 的枚举见 ``KS-PROTOCOL.md`` §9（``disabled/ok/degraded/circuit_open/
   unauthorized/not_allowed/api_mismatch/hash_mismatch/norm_mismatch``），
   另加本层自用的 ``bad_response``（坏 JSON/坏信封）。
2. **关闭时零 socket**。``config.json`` 里没有 ``knowledge`` 段（或 ``enabled`` 不是 ``true``）
   时，本模块的函数在读配置处就返回 ``disabled``，不构造 ``HTTPConnection``、不解析地址。
   判据是 ``tests/test_knowledge_client.py::test_knowledge_disabled_zero_socket``。
3. **身份只在请求头里**（SPEC §4.1）：``X-KS-Open-Id`` + ``X-KS-Label``，没有 token、没有口令；
   open_id 从 ``config.target_open_id``（as_user）或 ``identity.owner_open_ids``（as_bot，
   且必须唯一）取，label 取 ``knowledge.label``，缺省是 hostname 的短哈希。
   **请求体里不许出现任何身份字段**（SPEC §5.0 ``identity_in_body``）。

超时是协议常量，不是可调参数（PROTOCOL §1）::

    retrieve  connect 100ms / read 400ms / 硬上限 500ms
    usage     connect  50ms / read 150ms / 硬上限 200ms
    healthz   connect 300ms / read 200ms / 硬上限 500ms

claim 路径另外受一条**总截止线**约束：retrieve、计量重放、usage、probe 共用
``CLAIM_DEADLINE_MS``（700ms），每次调用只能取剩余预算，不能把它撑大。

降级/熔断/半开/重放（PROTOCOL §3/§5/§9）**不在本文件**：F-06 在 ``bridge/`` 里加状态文件
读写与退避，本层只负责"这一次调用结果是什么"，并把 ``counts_failure`` / ``retry_after_ms``
这类判定原料交出去（判定表只此一份，避免两处各自解释 401/403/429）。
"""

import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import re
import socket
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlencode

import teach_tokens

#: 协议主版本（SPEC §5.1 的 ``api``）。不符则 fail-closed 纯本地（PROTOCOL §5）。
API_VERSION = '1'
#: 文本归一化算法版本（SPEC §6.1）。
HASH_ALGO = 'nfkc-v1'
#: 一致性语料基线：``sha256("\n".join(sorted(语料每行 text)))``（SPEC §6.4）。
#: 权威值是 ``tests/corpus/norm_impl_hash.txt``（由 ``tools/gen_token_corpus.py`` 生成）；
#: 这里放一份是因为 release 里不带 tests/。**改语料必须同步这一行**——
#: ``tests/test_claim_teachings.py::test_norm_baseline_matches_the_corpus`` 会红。
NORM_IMPL_HASH = '85c0f0813c5fc82ac0629e61a7fb11a42abf77919f4b9920e1a89a6564efc6f8'

DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 8477
#: 请求体自检上限（PROTOCOL §6.5）：超了不发，返回 ``too_large``。
MAX_BODY_BYTES = 60 * 1024
#: 响应体自检上限：任何接口都不该回超过 4 MiB；超了按坏响应降级，不能无限读进内存。
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
#: 单次读取块大小。``HTTPResponse.read()`` 内部会一直 recv，慢速滴流只要每块都有进展
#: 就能绕过 ``socket.settimeout``；这里改用 ``read1`` 一次只取"已经到"的一块，块与块
#: 之间检查绝对截止线。
READ_CHUNK_BYTES = 64 * 1024
#: 一次 claim 最多 12 条 query（PROTOCOL §7），第 13 条起只走本地。
MAX_QUERIES = 12
#: ``local_hashes`` 请求级上限（SPEC §5.2）。
MAX_LOCAL_HASHES = 500

#: (connect, read, hard) 秒。硬上限是**总额**，不是每段。
TIMEOUT_RETRIEVE = (0.100, 0.400, 0.500)
TIMEOUT_USAGE = (0.050, 0.150, 0.200)
TIMEOUT_PROBE = (0.300, 0.200, 0.500)
#: 写操作（share / revoke）的超时：PROTOCOL §1 的 S1=200/6000、S2=200/4000。
TIMEOUT_TEACHING = (0.200, 6.000, 6.200)
TIMEOUT_REVOKE = (0.200, 4.000, 4.200)
#: 读接口（shared list / report）：协议没单列，取同量级（200/5000）。
TIMEOUT_QUERY = (0.200, 5.000, 5.200)
#: 列表是**大响应**（200 条带正文）：WSL2 NAT + tailnet 实测 ~12s，5s/8s 会随机超时。
#: 只给"翻页读全"这条 Bulk 路径用，不放大 retrieve/usage/probe（它们在 claim 热路径上）。
TIMEOUT_QUERY_BULK = (0.200, 25.000, 30.000)
#: 非回环（WSL2 NAT + tailnet）单页取多少条：200 条带正文实测 12–20s，
#: 100 条约 6–8s，翻两页反而更稳（单页越大越容易撞硬上限）。
REMOTE_PAGE_LIMIT = 100
#: 上面这些是**本机回环（SSH 隧道）**的预算：connect 100–300ms 就够。
#: 但 2026-12-01 起 KS 也走 tailnet 直连（KS 入口在另一台机器上），一次往返实测 0.8–1.7s，
#: 200ms 的 connect 会**每次必然超时**——表现是 `list_teachings` 一直 degraded，而 `curl healthz`
#: 却是 200。所以非回环地址要放大：这层差异只在这里判一次，调用方不用各自记。
REMOTE_MIN_CONNECT = 3.0
REMOTE_MIN_HARD = 8.0


def timeouts_for(host, timeouts):
    """按目标地址挑超时：回环用原值；非回环（tailnet/内网/域名）至少 3s 连、8s 总额。"""
    connect, read, hard = timeouts
    if _is_loopback(host):
        return connect, read, hard
    return (max(connect, REMOTE_MIN_CONNECT), max(read, REMOTE_MIN_HARD - REMOTE_MIN_CONNECT),
            max(hard, REMOTE_MIN_HARD))


def _is_loopback(host):
    name = str(host or '').strip().lower()
    return name in ('localhost', '127.0.0.1', '::1', '[::1]') or name.startswith('127.')


#: 只对**写操作**重试（PROTOCOL §1）：2 次，退避 200/500ms（revoke 300/1000ms）。
TEACHING_RETRY_DELAYS_S = (0.2, 0.5)
REVOKE_RETRY_DELAYS_S = (0.3, 1.0)

#: claim 的**唯一总预算**（毫秒）：一次 claim 里所有 KS 远端调用（retrieve、计量重放、
#: usage、probe）共享这条单调时钟截止线。地址远近不再给第二档预算——700ms 是 CONTRACTS
#: §1193 的硬上限，慢链路只能降级回纯本地，不能把整条 claim 拖长。
CLAIM_DEADLINE_MS = 700


def claim_deadline(now=None):
    """一次 claim 的单调时钟截止线（秒）。"""
    return (time.monotonic() if now is None else now) + CLAIM_DEADLINE_MS / 1000.0


def remaining_ms(deadline):
    """距截止线还剩多少毫秒；``None`` 表示没有截止线（管理写请求/兼容调用）。"""
    if deadline is None:
        return None
    return int((deadline - time.monotonic()) * 1000)


#: ``budget_ms``：≤8 条 query 给 300，9–12 条给 320（必须 < read 400，PROTOCOL §1）。
BUDGET_SMALL = 300
BUDGET_LARGE = 320
MAX_BUDGET_MS = 320

#: non-goal 的检索参数（SPEC §5.2 默认值；客户端 v1 不暴露这些旋钮）。
NOTE_KINDS = ('fact', 'pointer', 'lesson')
NOTE_LIMIT = 8
NOTES_MAX_CHARS = 3400
CHARTER_KINDS = ('principle', 'style')
CHARTER_MIN_CONFIDENCE = 0.7
CHARTER_LIMIT = 5
CHARTER_MAX_CHARS = 600

#: 所有可能的 ``state``（PROTOCOL §9 + 本层的 ``bad_response``）。
STATES = ('disabled', 'ok', 'degraded', 'circuit_open', 'unauthorized', 'not_allowed',
          'api_mismatch', 'hash_mismatch', 'norm_mismatch', 'bad_response')

#: 401/403/429 的停用时长（PROTOCOL §3）。本层只给建议值，落盘由 F-06 做。
RETRY_AFTER_MS = {'unauthorized': 24 * 3600 * 1000, 'not_allowed': 15 * 60 * 1000,
                  'rate_limited': 1000}

_OPEN_ID = re.compile(r'^ou_[A-Za-z0-9]{8,64}$')
_LABEL = re.compile(r'^[A-Za-z0-9._-]{1,32}$')
#: ``local_hashes`` / ``text_hash[:32]`` 的形状（小写 32 hex）。
_HASH32 = re.compile(r'^[0-9a-f]{32}$')
#: 允许写进 ``X-KS-Client-Req-Id`` 的字符（PROTOCOL §7：≤64，只进日志）。
_REQ_ID_SAFE = re.compile(r'[^A-Za-z0-9._-]+')

#: ``knowledge status.what_leaves`` 的逐条离机清单（PLAN §11，事实只写在这里）。
WHAT_LEAVES = (
    {'data': '@ 消息正文（归一化后 ≤500 字，去掉 @_user_N 与 chat_id）',
     'sent_default': '开启共享时每轮前 12 条', 'stored': '不落库、不记日志',
     'retention': '—', 'who': '无（KS 只在内存里用）'},
    {'data': '显式分享的教材正文 + 来源',
     'sent_default': '仅本人执行 teach share 时', 'stored': 'teaching.text/source_json',
     'retention': 'active 永久；撤回后 90 天清正文', 'who': '白名单内成员（按 scope）'},
    {'data': '归属人 open_id',
     'sent_default': '是（权限判定必需）', 'stored': 'teaching.owner_open_id / usage.actor_open_id',
     'retention': '条目永久 / usage 400 天', 'who': '报告只出聚合；明细需云主机 root 离线查'},
    {'data': '机器指纹 origin',
     'sent_default': '否（服务端由 open_id+label 派生）', 'stored': 'sha256(open_id|label)[:12]',
     'retention': '同 usage', 'who': '同上'},
    {'data': '本地 event id',
     'sent_default': '否（只发伪名）', 'stored': 'sha256(home_pepper‖event_id)',
     'retention': '400 天', 'who': '无（不可反推）'},
)


# ---------------------------------------------------------------------------
# 配置与身份（关闭时零 socket 的入口就在这一段）
# ---------------------------------------------------------------------------


def state_file_path(home):
    """本机状态文件（PROTOCOL §9）。**只存计数与时间戳**，不存 state。"""
    return Path(home) / 'knowledge-state.json'


def _read_json_file(path):
    """读 JSON 文件；读不到/坏 JSON 返回 ``(None, 原因)``，绝不抛。"""
    try:
        raw = Path(path).read_text(encoding='utf-8')
    except OSError as error:
        return None, '%s: %s' % (type(error).__name__, str(error)[:160])
    try:
        return json.loads(raw), None
    except ValueError as error:
        return None, '不是合法 JSON：%s' % str(error)[:160]


def _default_label():
    """缺省 label = hostname 的短哈希（IMPL §11.1）。

    为什么不是 hostname 本身：hostname 会带空格、中文、超 32 字，而 KS 侧校验
    ``^[A-Za-z0-9._-]{1,32}$``；哈希之后形状恒定，且同一台机器每次算出来一样。
    """
    name = socket.gethostname() or ''
    return hashlib.sha256(('ks-label|' + name).encode('utf-8')).hexdigest()[:8]


def _resolve_identity(data):
    """从 config 里解析 ``(open_id, label, errors)``。

    顺序（IMPL §11.1）：``target_open_id`` 优先；as_bot 才落到 ``identity.owner_open_ids``，
    且**必须唯一**——多个 owner 时猜哪个都会让本机以别人的名义写出条目。
    """
    errors = []
    target = data.get('target_open_id')
    open_id = None
    if isinstance(target, str) and target:
        if _OPEN_ID.match(target):
            open_id = target
        else:
            errors.append('target_open_id=%r 不是用户 open_id（应以 ou_ 开头）' % target[:40])
    if open_id is None:
        block = data.get('identity')
        block = block if isinstance(block, dict) else {}
        owners = block.get('owner_open_ids')
        owners = owners if isinstance(owners, list) else []
        valid = []
        for value in owners:
            if isinstance(value, str) and _OPEN_ID.match(value) and value not in valid:
                valid.append(value)
        if len(valid) == 1:
            open_id = valid[0]
        elif len(valid) > 1:
            errors.append('identity.owner_open_ids 有 %d 个，无法确定本机是谁：请显式给 target_open_id'
                          % len(valid))
    if open_id is None and not errors:
        errors.append('config.json 里没有 target_open_id，身份段也没有唯一 owner：无法确定是谁')
    return open_id, errors


def config(home):
    """``home/config.json`` 的共享教材配置 + 身份来源。**缺省 = 关闭**，绝不抛。

    返回键：``enabled/host/port/scopes/send_query_text/label/open_id/home/error``。
    ``error`` 非空表示"想开但配置坏了"——这类情况必须让 ``knowledge status`` 看得见
    （AGENTS §1：配置读不到时不许静默空转），所以它不会退化成"悄悄用默认值"；
    同时 ``enabled`` 一律回 ``False``：一个用不了的配置不算"开着"。

    ``knowledge.enabled`` 不是 ``true`` 时**不校验其它键**：功能关着的时候，旧机器上残留的
    坏 port/label 不该让人以为有东西在用（关闭态必须与旧版逐字节相同）。
    """
    path = Path(home) / 'config.json'
    report = {'enabled': False, 'host': DEFAULT_HOST, 'port': DEFAULT_PORT,
              'scopes': ['company'], 'send_query_text': True, 'label': None,
              'open_id': None, 'home': str(home), 'error': None}
    if not path.exists():
        # 没有 config.json = 这台机器还没安装桥的配置：共享教材按关闭处理，不是错误。
        report['label'] = _default_label()
        return report
    data, why = _read_json_file(path)
    if not isinstance(data, dict):
        report['error'] = 'config.json 读不出来（%s）：共享教材按关闭处理' % (why or path)
        return report
    if 'knowledge' not in data:
        report['label'] = _default_label()  # 关闭也要能回答 "我是谁"（knowledge whoami）
        report['open_id'], _errors = _resolve_identity(data)
        return report
    block = data.get('knowledge')
    if not isinstance(block, dict):
        report['error'] = 'config.json 的 knowledge 段不是对象：按关闭处理'
        return report

    def fail(message):
        report['enabled'] = False
        report['error'] = message
        return report

    enabled = block.get('enabled', False)
    if not isinstance(enabled, bool):
        return fail('knowledge.enabled 必须是 true/false，当前是 %r' % (enabled,))
    if not enabled:
        # 关闭态：不校验其它键，但身份/标签能读就带上（`knowledge whoami` 要能用）。
        report['open_id'], _errors = _resolve_identity(data)
        label = block.get('label')
        report['label'] = (label if isinstance(label, str) and _LABEL.match(label)
                           else _default_label())
        return report

    host = block.get('host', DEFAULT_HOST)
    if not isinstance(host, str) or not host.strip():
        return fail('knowledge.host 必须是非空字符串')

    port = block.get('port', DEFAULT_PORT)
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        return fail('knowledge.port 必须是 1..65535 的整数，当前是 %r' % (port,))

    scopes = block.get('scopes', ['company'])
    if not isinstance(scopes, list) or not scopes or \
            any(not isinstance(item, str) or item != 'company' for item in scopes):
        return fail('knowledge.scopes 目前只支持 ["company"]，当前是 %r' % (scopes,))

    send_query_text = block.get('send_query_text', True)
    if not isinstance(send_query_text, bool):
        return fail('knowledge.send_query_text 必须是 true/false')

    open_id, identity_errors = _resolve_identity(data)
    if identity_errors:
        return fail('；'.join(identity_errors))

    label = block.get('label')
    if label is None:
        label = _default_label()
    if not isinstance(label, str) or not _LABEL.match(label):
        return fail('knowledge.label 必须匹配 ^[A-Za-z0-9._-]{1,32}$，当前是 %r' % (label,))

    report.update({'enabled': True, 'host': host.strip(), 'port': port,
                   'scopes': list(scopes), 'send_query_text': send_query_text,
                   'open_id': open_id, 'label': label})
    return report


def enabled(home):
    """共享教材是否已开启且配置可用。关闭/配置坏都返回 ``False``。"""
    report = config(home)
    return bool(report['enabled'] and not report['error'])


def endpoint(cfg):
    return 'http://%s:%d' % (cfg['host'], cfg['port'])


def identity_headers(open_id, label, client_req_id=None):
    """构造身份头；open_id/label 任一不合格式就返回 ``{}``（宁可不发，也不发半个身份）。"""
    if not isinstance(open_id, str) or not _OPEN_ID.match(open_id):
        return {}
    if not isinstance(label, str) or not _LABEL.match(label):
        return {}
    headers = {'X-KS-Open-Id': open_id, 'X-KS-Label': label}
    ref = make_client_req_id_value(client_req_id)
    if ref:
        headers['X-KS-Client-Req-Id'] = ref
    return headers


def make_client_req_id_value(value):
    """把调用方给的关联 id 清洗成 protocol 允许的形状（≤64，只进日志）。"""
    if not isinstance(value, str) or not value.strip():
        return None
    cleaned = _REQ_ID_SAFE.sub('-', value.strip())[:64].strip('-')
    return cleaned or None


def make_client_req_id(open_id, phase, event_ref='', attempt=1):
    """``<open_id8>-<event_ref>-<phase>-<attempt>``（PROTOCOL §7 的关联头示例）。"""
    head = (open_id or '')[:8] if isinstance(open_id, str) else ''
    head = _REQ_ID_SAFE.sub('', head) or 'noid'
    ref = _REQ_ID_SAFE.sub('', str(event_ref or ''))[:24] or '-'
    phase = _REQ_ID_SAFE.sub('', str(phase or 'x'))[:16] or 'x'
    try:
        attempt = int(attempt)
    except (TypeError, ValueError):
        attempt = 1
    return make_client_req_id_value('%s-%s-%s-%d' % (head, ref, phase, attempt)) or 'noid'


def headers(home, client_req_id=None):
    """本机配置算出的身份头；身份不可用时返回 ``{}``。"""
    cfg = config(home)
    return identity_headers(cfg['open_id'], cfg['label'], client_req_id)


# ---------------------------------------------------------------------------
# 单次 HTTP 调用（唯一开 socket 的地方）
# ---------------------------------------------------------------------------


def _result(state='ok'):
    """一个公开函数的返回骨架。字段只增不减（PROTOCOL §6 契约演进）。"""
    return {'state': state, 'error_code': None, 'counts_failure': False,
            'deadline_exhausted': False,
            'retry_after_ms': None, 'http_status': None, 'sent': False,
            'elapsed_ms': 0, 'req_id': None, 'api': None, 'rev': None,
            'hash_algo': None, 'norm_impl_hash': None, 'usage_suppressed': False,
            'contract_violations': 0, 'local_reject': False}


#: 有截止线时 DNS 解析必须可中断：每次最多一个解析线程，且用非阻塞信号量占位。
#: DNS 卡住时后续 claim 直接判超时，不会再起第二个线程（线程数有上界）；解析恢复后
#: 信号量释放，下一轮 claim 自然恢复，不需要重启进程。
_DNS_SLOT = threading.BoundedSemaphore(1)


def _is_ip_literal(host):
    """是否是 IPv4/IPv6 字面量（字面量不查 DNS，直接算 sockaddr）。"""
    try:
        socket.inet_pton(socket.AF_INET, host)
        return True
    except OSError:
        pass
    try:
        socket.inet_pton(socket.AF_INET6, host.strip('[]'))
        return True
    except OSError:
        return False


class _ResolverBusy(socket.timeout):
    pass


def _resolve_with_deadline(host, port, deadline):
    """在截止线内解析 ``host``，返回 ``getaddrinfo`` 的地址列表。

    只用**一个**后台线程：拿不到槽位（上一次解析还没回来）立刻按超时返回，绝不排队、
    再起线程。线程只做 ``getaddrinfo``，不碰 Store、不写任何文件。
    """
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise socket.timeout('claim deadline hit before dns')
    if _is_ip_literal(host):
        address = host.strip('[]')
        family = socket.AF_INET6 if ':' in address else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 0, '', (address, port))]
    if not _DNS_SLOT.acquire(blocking=False):
        raise _ResolverBusy('dns resolution already in flight')
    box = []

    def run():
        try:
            box.append(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM))
        except BaseException as error:  # noqa: BLE001 - 结果原样交回主线程
            box.append(error)
        finally:
            _DNS_SLOT.release()

    worker = threading.Thread(target=run, name='ks-dns', daemon=True)
    try:
        worker.start()
    except Exception:
        _DNS_SLOT.release()
        raise
    worker.join(max(0.0, deadline - time.monotonic()))
    if worker.is_alive():
        raise socket.timeout('dns deadline hit')
    if not box:
        raise socket.timeout('dns returned no result')
    value = box[0]
    if isinstance(value, BaseException):
        raise value
    return value


def _connect_with_deadline(host, port, connect_timeout, deadline):
    """在截止线内解析并连接；返回已连接的 socket（``HTTPConnection.sock``）。"""
    last_error = None
    for family, socktype, proto, _name, address in _resolve_with_deadline(host, port, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout('claim deadline hit before connect')
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(max(0.001, min(connect_timeout, remaining)))
            sock.connect(address)
            return sock
        except OSError as error:
            last_error = error
            try:
                sock.close()
            except OSError:
                pass
    raise last_error or socket.timeout('no usable address before deadline')


class _DeadlineShutdown:
    """绝对截止线的兜底：到点 ``shutdown`` 已连接的 socket，打断阻塞中的 recv/send。

    ``socket.settimeout`` 只是**单次系统调用**的上限。服务端每 100ms 滴一个响应头/
    正文字节时，每次 recv 都有进展，超时永远不会触发，``getresponse()`` / ``read()``
    就能把 700ms 的 claim 拖成任意长。这里用一条有界定时线程，到点直接
    ``shutdown(SHUT_RDWR)``；``close()`` 在 finally 取消并 join 回收（每个请求最多一条）。
    """

    def __init__(self, sock, deadline):
        self._sock = sock
        self.fired = threading.Event()
        self._timer = None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            self.fired.set()
            return
        timer = threading.Timer(remaining, self._fire)
        timer.name = 'ks-deadline'
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _fire(self):
        self.fired.set()
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def close(self):
        timer = self._timer
        self._timer = None
        if timer is not None:
            timer.cancel()
            timer.join()


class _ResponseTooLarge(Exception):
    """响应体超过 ``MAX_RESPONSE_BYTES``：按坏响应降级，不再继续读。"""


def _read_response_body(response, sock, read_timeout, deadline):
    """按块读响应体，块与块之间检查绝对截止线和大小上限。

    不能直接 ``response.read()``：它内部会一直 recv，慢速滴流每块都有进展就能无限续命。
    ``read1`` 只取"当前已经到"的一块，把预算检查放回主循环。
    """
    chunks = []
    total = 0
    # HTTP/1.0 的最后一次 read1 可以同时关闭响应和底层描述符。
    # 此后不能再 settimeout，也不能把尚欠 Content-Length 的 EOF 当作确认。
    while not response.isclosed():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout('hard deadline hit while reading body')
        sock.settimeout(max(0.001, min(read_timeout, remaining)))
        chunk = response.read1(READ_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise _ResponseTooLarge('response body > %d bytes' % MAX_RESPONSE_BYTES)
        chunks.append(chunk)
    if response.length:
        raise http.client.IncompleteRead(b''.join(chunks), response.length)
    return b''.join(chunks)


def _deadline_reached(deadline):
    """这次超时是否撞在 claim 的 700ms 线上（不是协议自己的 read 超时）。"""
    return bool(deadline is not None and time.monotonic() >= deadline - 0.02)


def _call(cfg, method, path, payload, timeouts, extra_headers=None, deadline=None):
    """发一次请求，返回 ``{sent, http_status, json, raw, error, elapsed_ms, req_id}``。

    ``error`` 是 ``(kind, detail)``：``too_large_local`` / ``too_large_remote`` / ``timeout`` /
    ``connect`` / ``transport`` / ``bad_json``。其它异常一律归到 ``transport``——本函数不抛。

    ``deadline``（单调时钟秒）给 claim 用：解析、连接、发送、读取全部共用这一条线，
    connect/read 超时都再取 ``min(协议值, 剩余)``；到点立刻返回，不再排下一跳。
    ``None`` 保留管理写/读请求原来的行为（不改变 share/revoke/list/report 的预算）。

    无论有没有 claim 截止线，协议硬上限（``timeouts[2]``）都是**绝对**的：到点由
    :class:`_DeadlineShutdown` shutdown socket，慢速滴流不能靠"每次 recv 都有进展"续命。
    """
    result = {'sent': False, 'http_status': None, 'json': None, 'raw': b'',
              'error': None, 'elapsed_ms': 0, 'req_id': None, 'deadline_exhausted': False}
    started = time.monotonic()
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    if data is not None and len(data) > MAX_BODY_BYTES:
        result['error'] = ('too_large_local',
                           'body %d bytes > %d（发送前自检，PROTOCOL §6.5）'
                           % (len(data), MAX_BODY_BYTES))
        return result
    if deadline is not None and deadline - started <= 0:
        result['error'] = ('timeout', 'claim deadline exhausted before send')
        result['deadline_exhausted'] = True
        return result
    timeouts = timeouts_for(cfg.get('host'), timeouts)
    if deadline is not None:
        remaining = max(0.001, deadline - started)
        timeouts = tuple(min(value, remaining) for value in timeouts)
    request_headers = {'Content-Type': 'application/json; charset=utf-8',
                       'Accept': 'application/json'}
    request_headers.update(extra_headers or {})
    connect_timeout, read_timeout, hard_timeout = timeouts
    # 本次调用的绝对截止线：协议硬上限与 claim 总预算取更早者。
    cutoff = started + hard_timeout
    connection = None
    sock = None
    guard = None
    try:
        # 先在有截止线的解析/连接里拿到 socket，再交给 HTTPConnection：避免它内部
        # 再走一次不受预算约束的 getaddrinfo（DNS 也受同一条线约束）。
        connection = http.client.HTTPConnection(cfg['host'], cfg['port'],
                                                timeout=connect_timeout)
        sock = _connect_with_deadline(cfg['host'], cfg['port'], connect_timeout, cutoff)
        connection.sock = sock
        guard = _DeadlineShutdown(sock, cutoff)
        if guard.fired.is_set():
            raise socket.timeout('hard deadline hit before send')
        remaining = cutoff - time.monotonic()
        if remaining <= 0:
            raise socket.timeout('hard deadline hit before send')
        sock.settimeout(max(0.001, min(read_timeout, remaining)))
        # 只有真的开始发请求才算 sent；连接建立后到点没发出去，不能记成 KS 的失败。
        result['sent'] = True
        connection.request(method, path, body=data, headers=request_headers)
        remaining = cutoff - time.monotonic()
        if remaining <= 0:
            raise socket.timeout('hard deadline hit before read')
        sock.settimeout(max(0.001, min(read_timeout, remaining)))
        response = connection.getresponse()
        # HTTP/1.0 的 getresponse 会把 connection.sock 置空（响应 fp 还活着），
        # 所以后面一律用我们自己持有的 sock，不能再用 connection.sock。
        if guard.fired.is_set():
            raise socket.timeout('hard deadline hit while reading headers')
        raw = _read_response_body(response, sock, read_timeout, cutoff)
        if guard.fired.is_set():
            raise socket.timeout('hard deadline hit while reading body')
        result['http_status'] = response.status
        result['raw'] = raw
        result['req_id'] = response.getheader('X-KS-Req-Id')
        if raw:
            try:
                result['json'] = json.loads(raw.decode('utf-8'))
            except (ValueError, UnicodeDecodeError) as error:
                result['error'] = ('bad_json', '%s: %s' % (type(error).__name__,
                                                          str(error)[:120]))
    except _ResponseTooLarge as error:
        result['error'] = ('too_large_remote', str(error))
    except socket.timeout as error:
        result['resolver_busy'] = isinstance(error, _ResolverBusy)
        result['error'] = ('timeout', str(error)[:120] or 'read timeout')
        result['deadline_exhausted'] = _deadline_reached(deadline)
    except ConnectionRefusedError as error:
        result['error'] = ('connect', str(error)[:120] or 'connection refused')
    except (OSError, http.client.HTTPException, ValueError) as error:
        if guard is not None and guard.fired.is_set():
            # 到点 shutdown 会让阻塞读抛 ENOTCONN/RemoteDisconnected 等，统一算超时。
            result['error'] = ('timeout', 'hard deadline hit: %s' % type(error).__name__)
        else:
            result['error'] = ('transport', '%s: %s' % (type(error).__name__,
                                                       str(error)[:120]))
        result['deadline_exhausted'] = _deadline_reached(deadline)
    finally:
        if guard is not None:
            guard.close()
        if connection is not None:
            try:
                connection.close()
            except Exception:  # noqa: BLE001 - 关连接失败不该影响判定
                pass
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        result['elapsed_ms'] = int((time.monotonic() - started) * 1000)
    return result


def _error_envelope_code(payload):
    """``{"ok":false,"error":{"code":...}}`` 里的 code；不是错误信封返回 ``None``。"""
    if not isinstance(payload, dict):
        return None
    if payload.get('ok') is not False:
        return None
    error = payload.get('error')
    if isinstance(error, dict) and isinstance(error.get('code'), str) and error['code']:
        return error['code']
    return 'bad_request'


_SERVER_CODE_BY_STATUS = {400: 'bad_request', 401: 'unauthorized', 403: 'not_allowed',
                          404: 'not_found', 409: 'conflict', 413: 'too_large',
                          429: 'rate_limited', 500: 'internal', 503: 'unavailable'}


def _classify_http(status, code=None):
    """HTTP 状态 + 错误码 → ``(state, error_code, counts_failure, retry_after_ms)``。

    这张表是 PROTOCOL §3 错误矩阵的**唯一**实现：调用方拿判定结果落状态文件，
    不要各自再解释一遍 401/403/429（两处解释 = 总有一天两处不一致）。
    """
    code = code or _SERVER_CODE_BY_STATUS.get(status) or 'http_%d' % status
    if status == 401:
        return 'unauthorized', code, False, RETRY_AFTER_MS['unauthorized']
    if status == 403:
        return 'not_allowed', code, False, RETRY_AFTER_MS['not_allowed']
    if status == 429:
        return 'degraded', code, False, RETRY_AFTER_MS['rate_limited']
    if status == 400 and code == 'hash_algo_mismatch':
        return 'hash_mismatch', code, False, None
    if 500 <= status <= 599:
        return 'degraded', code, True, None
    if 400 <= status <= 499:
        return 'degraded', code, False, None
    return 'bad_response', code, False, None


def _apply_call_common(result, call):
    """把"发没发、花了多久、KS 的 req_id"抄进公开结果（成功/失败都要）。"""
    result['sent'] = call['sent']
    result['elapsed_ms'] = call['elapsed_ms']
    result['req_id'] = call['req_id']
    result['deadline_exhausted'] = bool(call.get('deadline_exhausted'))
    return result


def _apply_call_failure(result, call):
    """把 ``_call`` 的失败翻译成公开结果（纯本地，不抛）。"""
    kind, detail = call['error']
    _apply_call_common(result, call)
    if kind == 'bad_json':
        result['state'] = 'bad_response'
        result['error_code'] = 'bad_json'
        result['counts_failure'] = True
        result['http_status'] = call['http_status']
        result['detail'] = detail
        return result
    if kind == 'too_large_local':
        result['state'] = 'degraded'
        result['error_code'] = 'too_large'
        result['counts_failure'] = False
        result['detail'] = detail
        return result
    if kind == 'too_large_remote':
        # 服务端回了超过 4 MiB 的正文：按坏响应降级，并计一次 KS 失败（不是本地参数问题）。
        result['state'] = 'degraded'
        result['error_code'] = 'too_large'
        result['counts_failure'] = True
        result['detail'] = detail
        return result
    result['state'] = 'degraded'
    result['error_code'] = 'timeout' if kind == 'timeout' else (
        'connect' if kind == 'connect' else 'transport')
    result['counts_failure'] = not (call.get('resolver_busy') or (
        call.get('deadline_exhausted') and not call.get('sent')))
    result['detail'] = detail
    return result


def _check_envelope(result, call, *, fail_closed_on_api=True, ok_statuses=(200,),
                    require_api=True):
    """HTTP 层与版本协商的公共判定；返回 ``True`` 表示可以继续解析业务字段。

    ``require_api``：只有 ``/v1/retrieve`` 的响应**必须**带 ``api``（版本协商要在热路径判）；
    ``/v1/usage`` / ``/healthz`` 没有这个字段（SPEC §5.3/§5.1），缺了不算契约违约——
    把"字段不存在"记成违约，等于让 ``contract_violations`` 长期红着、失去回归价值。
    """
    status = call['http_status']
    payload = call['json']
    if status not in ok_statuses:
        code = _error_envelope_code(payload)
        state, error_code, counts, retry_after = _classify_http(status, code)
        result['state'] = state
        result['error_code'] = error_code
        result['counts_failure'] = counts
        result['retry_after_ms'] = retry_after
        result['http_status'] = status
        if isinstance(payload, dict) and isinstance(payload.get('error'), dict):
            message = payload['error'].get('message')
            if isinstance(message, str) and message:
                result['detail'] = message[:160]
        return False
    code = _error_envelope_code(payload)
    if code is not None:
        result['state'] = 'bad_response'
        result['error_code'] = code
        result['http_status'] = status
        return False
    result['http_status'] = status
    if not isinstance(payload, dict):
        result['state'] = 'bad_response'
        result['error_code'] = 'bad_response'
        result['counts_failure'] = True
        return False
    api = payload.get('api')
    if isinstance(api, str):
        result['api'] = api
        if api != API_VERSION and fail_closed_on_api:
            result['state'] = 'api_mismatch'
            result['error_code'] = 'api_mismatch'
            return False
    elif require_api:
        result['contract_violations'] += 1  # retrieve 的 api 必填；缺了按"结构不完整"记一笔但继续
    hash_algo = payload.get('hash_algo')
    if isinstance(hash_algo, str):
        result['hash_algo'] = hash_algo
        if hash_algo != HASH_ALGO:
            result['state'] = 'hash_mismatch'
            result['error_code'] = 'hash_algo_mismatch'
            return False
    norm_hash = payload.get('norm_impl_hash')
    if isinstance(norm_hash, str):
        result['norm_impl_hash'] = norm_hash
    return True


def _apply_version_baseline(result, norm_baseline):
    """``norm_impl_hash`` 与本机基线不等 → 继续检索但停报 usage（PROTOCOL §5）。"""
    seen = result.get('norm_impl_hash')
    if isinstance(norm_baseline, str) and isinstance(seen, str) and seen != norm_baseline:
        result['usage_suppressed'] = True


# ---------------------------------------------------------------------------
# /v1/retrieve
# ---------------------------------------------------------------------------


def _sanitize_local_hashes(values):
    out = []
    seen = set()
    for value in values or ():
        if not isinstance(value, str) or not _HASH32.match(value) or value in seen:
            continue
        seen.add(value)
        out.append(value)
        if len(out) >= MAX_LOCAL_HASHES:
            break
    return out


#: ASCII 连写扫描：``IndexTokens`` 在 ``tokens`` 之外额外产出的那部分（SPEC §6.2）。
#: 这里只用来判"有没有可检索的词"，**不产出 token 列表**（indexTokens 全仓只有 Go 一处实现）。
_ASCII_COMPOUND_RUN = re.compile(r'[a-z0-9_.-]+')


def _has_searchable_token(normalized):
    """与 KS 的 ``tokenTooShort`` 同口径：``IndexTokens(normalize(text))`` 里有 rune>1 的词。

    只按 ``tokens()`` 判会把 "a b" / "钱 价" 这类"全是单字词"的 query 发出去——服务端立刻回
    ``too_short``，白占 12 条配额里的一格。反过来 "a-b" 因为 ASCII 连写 ``ab``（rune=2）
    是可检索的，不能误杀。两条都以服务端口径为准（``internal/search.tokenTooShort``）。
    """
    for token in teach_tokens.tokens(normalized):
        if len(token) > 1:
            return True
    lowered = normalized.lower()
    for run in _ASCII_COMPOUND_RUN.findall(lowered):
        if '-' not in run and '.' not in run:
            continue  # 没有分隔符的纯词：tokens() 已经覆盖过
        compact = run.replace('-', '').replace('.', '')
        if len(compact) > 1:  # IndexTokens 的 ASCII 连写：'a-b' → 'ab'
            return True
    return False


def is_too_short_query(normalized):
    """这一条 query 该不该发：``too_short`` 的预筛（与服务端同一口径，PROTOCOL §7）。"""
    return not _has_searchable_token(normalized)


def _build_queries(items, send_query_text=True):
    """``items`` → ``(queries, refs, truncated_n, short_n)``。

    只取前 ``MAX_QUERIES`` 条**可查的**事件（claim 顺序），后面的一律不再算作截断——
    截断计数是"本来能查、因为上限没查"的条数，日志里要能解释。
    """
    queries, refs, truncated, short = [], [], 0, 0
    for item in items or ():
        if not isinstance(item, dict):
            continue
        event_ref = item.get('event_ref')
        if not isinstance(event_ref, str) or not event_ref:
            continue
        text = item.get('text') if isinstance(item.get('text'), str) else ''
        if is_too_short_query(teach_tokens.normalize(text)):
            short += 1
            continue
        if len(queries) >= MAX_QUERIES:
            truncated += 1
            continue
        query = {'event_ref': event_ref[:64]}
        if send_query_text:
            query['text'] = teach_tokens.normalize(text)
        queries.append(query)
        refs.append(query['event_ref'])
    return queries, refs, truncated, short


def _parse_item(raw):
    """单条远端条目 → ``(item, violations)``。坏一条只丢这一条（PROTOCOL §3）。"""
    if not isinstance(raw, dict):
        return None, 1
    ident = raw.get('id')
    text = raw.get('text')
    if not isinstance(ident, str) or not ident:
        return None, 1
    if not isinstance(text, str) or not text:
        return None, 1
    item = {'id': ident, 'text': text}
    for key in ('kind', 'expose', 'name', 'scope', 'text_hash'):
        value = raw.get(key)
        if isinstance(value, str):
            item[key] = value
    for key in ('confidence', 'score'):
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            item[key] = float(value)
    value = raw.get('at_ms')
    if isinstance(value, int) and not isinstance(value, bool):
        item['at_ms'] = value
    source = raw.get('source')
    if isinstance(source, dict):
        item['source'] = {key: source[key] for key in ('kind', 'ref', 'title', 'url')
                          if isinstance(source.get(key), str)}
    return item, 0


def _parse_results(payload, result):
    """``results`` 的容错解析；坏条目计数进 ``contract_violations``。"""
    raw_results = payload.get('results')
    if raw_results is None:
        result['contract_violations'] += 1
        return
    if not isinstance(raw_results, dict):
        result['contract_violations'] += 1
        return
    for event_ref, block in raw_results.items():
        if not isinstance(event_ref, str) or not event_ref or not isinstance(block, dict):
            result['contract_violations'] += 1
            continue
        entry = {'charter': [], 'notes': []}
        for key in ('charter', 'notes'):
            items = block.get(key)
            if items is None:
                continue
            if not isinstance(items, list):
                result['contract_violations'] += 1
                continue
            for raw in items:
                item, violations = _parse_item(raw)
                result['contract_violations'] += violations
                if item is not None:
                    entry[key].append(item)
        reason = block.get('reason')
        if isinstance(reason, str) and reason:
            entry['reason'] = reason
        result['results'][event_ref] = entry
    exhausted = payload.get('budget_exhausted')
    if isinstance(exhausted, list):
        result['budget_exhausted'] = [ref for ref in exhausted if isinstance(ref, str)]


def fetch_remote(home, items, chat_type='p2p', budget_ms=None, local_hashes=None,
                 norm_baseline=None, client_req_id=None, deadline=None):
    """一次批量远端检索（``POST /v1/retrieve``）。**不抛异常**，按 ``state`` 判定。

    参数：``items=[{event_ref, text}]``（claim 顺序，只取前 12 条可查的）；
    ``local_hashes`` 是**请求级**的 32 hex 列表（≤500，调用方按 at_ms DESC 排好），
    ``norm_baseline`` 是本机语料基线，不等时只把 ``usage_suppressed`` 置起来。

    返回键：``state/results/budget_exhausted/queries_n/queries_truncated_n/queries_short_n/
    budget_ms/sent/elapsed_ms/rev/contract_violations/usage_suppressed/…``。
    """
    result = _result()
    result.update({'results': {}, 'budget_exhausted': [], 'queries_n': 0,
                   'queries_truncated_n': 0, 'queries_short_n': 0,
                   'queries': [], 'budget_ms': BUDGET_SMALL})
    try:
        cfg = config(home)
        result['endpoint'] = endpoint(cfg)
        if not cfg['enabled'] or cfg['error']:
            result['state'] = 'disabled'
            result['error_code'] = 'config' if cfg['error'] else 'disabled'
            if cfg['error']:
                result['detail'] = cfg['error']
            return result
        from . import company, personal
        policy = personal.config(home)
        if "company_required" in policy or (Path(home) / "workspace.enabled").is_file():
            if (not company.consent(policy, 'query', home) or not cfg['send_query_text']
                    or not personal.allowed(policy,'reuse') or cfg['open_id'] != policy.get('target_open_id')
                    or (policy['knowledge'].get('console') or {}).get('sync_paused')):
                result['state'] = 'disabled'
                return result
        queries, refs, truncated, short = _build_queries(items, cfg['send_query_text'])
        result['queries'] = refs
        result['queries_n'] = len(queries)
        result['queries_truncated_n'] = truncated
        result['queries_short_n'] = short
        if not queries:
            return result  # 没有可查的 query：不发请求（也不该为一个空批量付 500ms）
        chosen_budget = BUDGET_SMALL if len(queries) <= 8 else BUDGET_LARGE
        if isinstance(budget_ms, int) and not isinstance(budget_ms, bool):
            chosen_budget = min(int(budget_ms), MAX_BUDGET_MS)
        result['budget_ms'] = chosen_budget
        payload = {
            'hash_algo': HASH_ALGO,
            'chat_type': chat_type if isinstance(chat_type, str) and chat_type else 'p2p',
            'budget_ms': chosen_budget,
            'note_kinds': list(NOTE_KINDS),
            'note_limit': NOTE_LIMIT,
            'notes_max_chars': NOTES_MAX_CHARS,
            'charter': {'kinds': list(CHARTER_KINDS),
                        'min_confidence': CHARTER_MIN_CONFIDENCE,
                        'limit': CHARTER_LIMIT, 'max_chars': CHARTER_MAX_CHARS},
            'local_hashes': _sanitize_local_hashes(local_hashes),
            'queries': queries,
        }
        extra = identity_headers(cfg['open_id'], cfg['label'], client_req_id)
        call = _call(cfg, 'POST', '/v1/retrieve', payload, TIMEOUT_RETRIEVE, extra,
                     deadline=deadline)
        _apply_call_common(result, call)
        if call['error']:
            return _apply_call_failure(result, call)
        if not _check_envelope(result, call):
            return result
        _parse_results(call['json'], result)
        rev = call['json'].get('rev')
        if isinstance(rev, int) and not isinstance(rev, bool):
            result['rev'] = rev
        _apply_version_baseline(result, norm_baseline)
        return result
    except Exception as error:  # noqa: BLE001 - 客户端 bug 也不能让 claim 失败
        result['state'] = 'degraded'
        result['error_code'] = 'exception'
        result['counts_failure'] = True
        result['detail'] = '%s: %s' % (type(error).__name__, str(error)[:160])
        return result


# ---------------------------------------------------------------------------
# /v1/usage
# ---------------------------------------------------------------------------


def _usage_events(events):
    """``{ref: [ids]}`` 或 ``[{event_ref, teaching_ids}]`` → 规整后的列表。"""
    items = events.items() if isinstance(events, dict) else (events or ())
    out = []
    for item in items:
        if isinstance(item, tuple) and len(item) == 2:
            event_ref, ids = item
        elif isinstance(item, dict):
            event_ref, ids = item.get('event_ref'), item.get('teaching_ids')
        else:
            continue
        if not isinstance(event_ref, str) or not event_ref:
            continue
        cleaned = []
        for value in (ids or ()):
            if isinstance(value, str) and value and value not in cleaned:
                cleaned.append(value)
        out.append({'event_ref': event_ref[:64], 'teaching_ids': cleaned})
    return out


def report_usage(home, events, phase='injected', client_req_id=None, deadline=None):
    """``POST /v1/usage``（整体替换集合，幂等）。**HTTP 200 即成功**，``applied`` 仅观测。

    ``events`` 可以是 ``{'<event_ref>': [teaching_id, ...]}`` 或 ``[{event_ref, teaching_ids}]``。
    ``teaching_ids`` 只放**真正注入过的远端条目**（调用方负责剥掉 ``ks:`` 前缀）。
    """
    result = _result()
    result.update({'applied': 0, 'rejected': 0, 'phase': phase, 'events_n': 0})
    try:
        cfg = config(home)
        result['endpoint'] = endpoint(cfg)
        if not cfg['enabled'] or cfg['error']:
            result['state'] = 'disabled'
            result['error_code'] = 'config' if cfg['error'] else 'disabled'
            if cfg['error']:
                result['detail'] = cfg['error']
            return result
        normalized = _usage_events(events)
        result['events_n'] = len(normalized)
        if not normalized:
            return result
        payload = {'phase': phase if isinstance(phase, str) and phase else 'injected',
                   'events': normalized}
        extra = identity_headers(cfg['open_id'], cfg['label'], client_req_id)
        call = _call(cfg, 'POST', '/v1/usage', payload, TIMEOUT_USAGE, extra,
                     deadline=deadline)
        _apply_call_common(result, call)
        if call['error']:
            return _apply_call_failure(result, call)
        if not _check_envelope(result, call, fail_closed_on_api=True, require_api=False):
            return result
        payload = call['json']
        for key in ('applied', 'rejected'):
            value = payload.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                result[key] = value
            # 缺字段取默认值（PROTOCOL §6：缺可选字段取默认），**不记契约违约**：
            # contract_violations 只对 retrieve 计数（C-01 审计 D1 的裁定）。
        return result
    except Exception as error:  # noqa: BLE001
        result['state'] = 'degraded'
        result['error_code'] = 'exception'
        result['counts_failure'] = True
        result['detail'] = '%s: %s' % (type(error).__name__, str(error)[:160])
        return result


# ---------------------------------------------------------------------------
# /healthz（探针）
# ---------------------------------------------------------------------------

_HEALTH_STR_FIELDS = ('version', 'api', 'code_hash', 'norm_impl_hash', 'hash_algo')
_HEALTH_INT_FIELDS = ('rev', 'schema', 'company_entries', 'allowed_open_ids', 'uptime_s',
                      'wal_size_bytes', 'usage_rejected_total')


def probe(home, send_open_id=True, client_req_id=None, deadline=None):
    """``GET /healthz``：探活 + （带 ``X-KS-Open-Id`` 时）读 ``you_allowed``。

    这是 403 之后判断"是否已回白名单"的唯一手段（PROTOCOL §3），也是稳态 1 次/小时的
    可得率分母。**不抛异常**；``state='ok'`` 当且仅当 HTTP 200 且信封不是错误。
    """
    result = _result()
    result.update({'probe_ok': False, 'health': {}, 'you_allowed': None})
    try:
        cfg = config(home)
        result['endpoint'] = endpoint(cfg)
        if not cfg['enabled'] or cfg['error']:
            result['state'] = 'disabled'
            result['error_code'] = 'config' if cfg['error'] else 'disabled'
            if cfg['error']:
                result['detail'] = cfg['error']
            return result
        extra = {}
        if send_open_id:
            # 必须走 identity_headers：服务端要求 **(open_id,label) 同时命中**。
            # 以前只拼了 X-KS-Open-Id → `you_allowed` 永远拿不到 true → 403 之后
            # "是否已回白名单"永远判不出来，自动恢复只能靠 15 分钟一次的必 403 撞回来
            # （2026-12-01 圆桌 P0）。
            extra = identity_headers(cfg.get('open_id'), cfg.get('label'),
                                     client_req_id=client_req_id)
        if not extra:
            ref = make_client_req_id_value(client_req_id)
            if ref:
                extra['X-KS-Client-Req-Id'] = ref
        call = _call(cfg, 'GET', '/healthz', None, TIMEOUT_PROBE, extra,
                     deadline=deadline)
        _apply_call_common(result, call)
        if call['error']:
            return _apply_call_failure(result, call)
        if not _check_envelope(result, call, fail_closed_on_api=False, require_api=False):
            return result
        payload = call['json']
        health = {}
        for key in _HEALTH_STR_FIELDS:
            if isinstance(payload.get(key), str):
                health[key] = payload[key]
        for key in _HEALTH_INT_FIELDS:
            value = payload.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                health[key] = value
        if isinstance(payload.get('db_ok'), bool):
            health['db_ok'] = payload['db_ok']
        result['health'] = health
        if isinstance(payload.get('you_allowed'), bool):
            result['you_allowed'] = payload['you_allowed']
        result['state'] = 'ok'
        result['probe_ok'] = True
        return result
    except Exception as error:  # noqa: BLE001
        result['state'] = 'degraded'
        result['error_code'] = 'exception'
        result['counts_failure'] = True
        result['detail'] = '%s: %s' % (type(error).__name__, str(error)[:160])
        return result


# ---------------------------------------------------------------------------
# 写接口：share / revoke，读接口：shared list / report（PROTOCOL §1 S1/S2、SPEC §5.4–§5.8）
# ---------------------------------------------------------------------------

#: 分享/写入的参数上限（SPEC §5.4；发送前在本地判一遍，见 :func:`validate_share_request`）。
TEACHING_TEXT_MAX_CHARS = 500
TEACHING_NAME_MAX_CHARS = 16
SOURCE_TITLE_MAX_CHARS = 40
SOURCE_URL_MAX_CHARS = 512
TEACHING_KINDS = ('principle', 'style', 'feedback', 'fact', 'pointer', 'lesson')

#: 写操作最多重试几次（PROTOCOL §1：只对写操作重试；4xx 一律不重试，5xx/传输才重试）。
TEACHING_RETRIES = 2


def validate_share_request(*, text, name=None, kind=None, scope='company', expose='say',
                           source=None):
    """``POST /v1/teachings`` 的**发送前**本地校验；返回错误列表（空 = 可以发）。

    为什么必须在本地判：这些字段不合法时 KS 一定回 400，而我们的失败路径会把请求写进
    ``teach_pending.jsonl`` 等重放——同 payload 重放一辈子都是 400，队列里养一条永远发不出去的
    毒行。所以调用方（CLI）拿到非空列表就按"参数错误"退出 2，**不落 pending**。
    口径与 SPEC §5.4 一致：text/name 按 normalize 后长度算；source.title ≤40、url ≤512 且 http(s)。
    """
    errors = []
    raw_text = text if isinstance(text, str) else ''
    normalized = teach_tokens.normalize(raw_text)
    if not normalized:
        errors.append('正文为空')
    else:
        # 长度按"归一化后、**截断前**"算，与服务端 NormalizeLen 同口径。
        # 只看原文长度会漏掉 NFKC 膨胀（`㍿`→`株式会社`）：原文 480 字、归一化 520 字时
        # `normalize()` 会**静默截断**再发送，云端存半截正文且没有任何告警（2026-12-01 圆桌 A4）。
        full_len = len(teach_tokens.normalize_untruncated(raw_text))
        if full_len > TEACHING_TEXT_MAX_CHARS:
            errors.append('正文超过 %d 字（归一化后 %d 字；服务端不会静默截断，请自己删减）'
                          % (TEACHING_TEXT_MAX_CHARS, full_len))
    if name is not None:
        fixed = teach_tokens.normalize(name if isinstance(name, str) else '')
        if not fixed:
            errors.append('名称不能为空')
        elif len(fixed) > TEACHING_NAME_MAX_CHARS:
            errors.append('名称超过 %d 字（归一化后 %d 字）'
                          % (TEACHING_NAME_MAX_CHARS, len(fixed)))
    if kind is not None and kind not in TEACHING_KINDS:
        errors.append('kind 非法：%r（只认 %s）' % (kind, '/'.join(TEACHING_KINDS)))
    if expose not in ('say', 'know'):
        errors.append('expose 非法：%r（只认 say/know）' % (expose,))
    if scope != 'company':
        errors.append('scope 非法：%r（v1 只支持 company）' % (scope,))
    if source is not None:
        if not isinstance(source, dict):
            errors.append('source 必须是对象')
        else:
            title = source.get('title')
            if title is not None:
                if not isinstance(title, str):
                    errors.append('source.title 必须是字符串')
                elif len(title) > SOURCE_TITLE_MAX_CHARS:
                    # 服务端用**原文** rune 数（validateSource 不 normalize）。
                    errors.append('source.title 超过 %d 字（原文 %d 字）'
                                  % (SOURCE_TITLE_MAX_CHARS, len(title)))
            url = source.get('url')
            if url is not None:
                if not isinstance(url, str) or not url.startswith(('http://', 'https://')):
                    errors.append('source.url 必须以 http:// 或 https:// 开头')
                elif len(url) > SOURCE_URL_MAX_CHARS:
                    errors.append('source.url 超过 %d 字符（当前 %d）'
                                  % (SOURCE_URL_MAX_CHARS, len(url)))
    return errors


def _retryable(call):
    """可重试 = 传输层失败或 5xx。400/401/403/404/409/413/429 都是"别重试"（PROTOCOL §3）。"""
    if isinstance(call.get('error'), tuple) and call['error']:
        return call['error'][0] in ('timeout', 'connect', 'transport')
    status = call.get('http_status') or 0
    return status >= 500


def _copy_versions(result, payload):
    api = payload.get('api')
    if isinstance(api, str):
        result['api'] = api
    rev = payload.get('rev')
    if isinstance(rev, int) and not isinstance(rev, bool):
        result['rev'] = rev
    for key in ('hash_algo', 'norm_impl_hash'):
        value = payload.get(key)
        if isinstance(value, str):
            result[key] = value


def _request_json(home, method, path, payload, timeouts, retry_delays=(),
                  client_req_id=None, ok_statuses=(200,)):
    """一次 JSON 请求（带可选的写操作重试）。**不抛异常**，结果里带 ``body``。

    重试只发生在"传输失败或 5xx"上，且退避序列是协议给的（share 200/500ms、revoke 300/1000ms）；
    4xx 不重试是硬规矩——把 400 重试两遍只会让命令多卡 700ms 再给出同一个错误。
    """
    result = _result()
    result['body'] = None
    try:
        cfg = config(home)
        result['endpoint'] = endpoint(cfg)
        if not cfg['enabled'] or cfg['error']:
            result['state'] = 'disabled'
            result['error_code'] = 'config' if cfg['error'] else 'disabled'
            if cfg['error']:
                result['detail'] = cfg['error']
            return result
        extra = identity_headers(cfg['open_id'], cfg['label'], client_req_id)
        delays = [max(0.0, float(value)) for value in (retry_delays or ())]
        attempt = 0
        while True:
            call = _call(cfg, method, path, payload, timeouts, extra)
            attempt += 1
            _apply_call_common(result, call)
            if call['error']:
                _apply_call_failure(result, call)
            elif call['http_status'] not in ok_statuses:
                _check_envelope(result, call, fail_closed_on_api=False,
                                ok_statuses=ok_statuses)
            else:
                body = call['json']
                code = _error_envelope_code(body)
                if not isinstance(body, dict):
                    result['state'] = 'bad_response'
                    result['error_code'] = 'bad_response'
                    result['counts_failure'] = True
                elif code is not None:
                    result['state'] = 'bad_response'
                    result['error_code'] = code
                else:
                    result['state'] = 'ok'
                    result['http_status'] = call['http_status']
                    result['body'] = body
                    _copy_versions(result, body)
                    # 任何成功调用（list/report/share/revoke）都算"KS 真的能用"：
                    # 以前只有 retrieve/usage/probe 写 `last_ok_ms`，于是"从没检索过的机器"
                    # 永远算"从未成功过"、doctor 永远 warn（2026-12-01 圆桌）。记账失败不影响返回。
                    try:
                        record_outcome(home, result, kind='retrieve')
                    except Exception:  # noqa: BLE001
                        pass
                    return result
            if attempt > TEACHING_RETRIES or not delays or not _retryable(call):
                return result
            time.sleep(delays.pop(0))
    except Exception as error:  # noqa: BLE001 - CLI 命令失败也要给人话，不要栈
        result['state'] = 'degraded'
        result['error_code'] = 'exception'
        result['detail'] = '%s: %s' % (type(error).__name__, str(error)[:160])
        return result


def share_teaching(home, *, kind, text, name=None, scope='company', expose='say',
                   confidence=1.0, source=None, client_req_id=None):
    """``POST /v1/teachings``：把一条教材分享到公司库（owner 强制 = 请求头的 open_id）。

    请求体**不带任何身份字段**（``owner_name`` 也不带：KS 从白名单取，带了只会有两个来源）。
    返回键：``state/id/deduped/created/http_status/owner_name/owner_open_id/body/…``。
    """
    problems = validate_share_request(text=text, name=name, kind=kind, scope=scope,
                                      expose=expose, source=source)
    if problems:
        # 本地拒绝：一个字节都不发，也不进重放队列（同 payload 重放永远 400）。
        result = _result('degraded')
        result['error_code'] = 'invalid_field_request'
        result['local_reject'] = True
        result['detail'] = '；'.join(problems)
        return result
    body = {'scope': scope if isinstance(scope, str) else 'company',
            'kind': kind, 'text': teach_tokens.normalize(text),
            'expose': expose if expose in ('say', 'know') else 'say',
            'confidence': float(confidence if isinstance(confidence, (int, float))
                               and not isinstance(confidence, bool) else 1.0)}
    if isinstance(name, str) and name:
        body['name'] = teach_tokens.normalize(name)
    if isinstance(source, dict) and source:
        # source_json 是 opaque JSON（§4.6）：只跳过 None/不可序列化的值，
        # **不能再按"字符串才算"过滤**——否则嵌套的 source.quality 会被静默丢掉。
        cleaned_source = {}
        for key, value in source.items():
            if value is None:
                continue
            try:
                json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError):
                continue
            cleaned_source[key] = value
        if cleaned_source:
            body['source'] = cleaned_source
    result = _request_json(home, 'POST', '/v1/teachings', body, TIMEOUT_TEACHING,
                           TEACHING_RETRY_DELAYS_S, client_req_id,
                           ok_statuses=(200, 201))
    payload = result.get('body') if isinstance(result.get('body'), dict) else {}
    ident = payload.get('id')
    result['id'] = ident if isinstance(ident, str) else None
    result['deduped'] = payload.get('deduped') is True
    result['created'] = result['state'] == 'ok' and result.get('http_status') == 201
    owner_name = payload.get('owner_name')
    result['owner_name'] = owner_name if isinstance(owner_name, str) else ''
    owner_open_id = payload.get('owner_open_id')
    result['owner_open_id'] = owner_open_id if isinstance(owner_open_id, str) else ''
    return result


def revoke_teaching(home, teaching_id, client_req_id=None):
    """``POST /v1/teachings/{id}/revoke``：撤回一条共享条目（幂等；已在撤回态返回同一时间戳）。"""
    result = _result()
    if not isinstance(teaching_id, str) or not teaching_id.strip():
        result['state'] = 'bad_response'
        result['error_code'] = 'bad_request'
        return result
    path = '/v1/teachings/%s/revoke' % quote(teaching_id.strip(), safe='')
    result = _request_json(home, 'POST', path, None, TIMEOUT_REVOKE,
                           REVOKE_RETRY_DELAYS_S, client_req_id)
    payload = result.get('body') if isinstance(result.get('body'), dict) else {}
    value = payload.get('revoked_at_ms')
    result['revoked_at_ms'] = value if isinstance(value, int) and not isinstance(value, bool) else None
    return result


def list_teachings(home, scope='company', limit=50, after=None, client_req_id=None):
    """``GET /v1/teachings``：共享库的条目视图（给 ``teach shared list`` 用）。"""
    result = _result()
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(200, limit))
    params = {'scope': scope if isinstance(scope, str) else 'company', 'limit': limit}
    if isinstance(after, str) and after:
        params['after'] = after
    # 大响应：非回环（tailnet）走 Bulk 预算；回环保持原值（隧道时代 5s 足够）。
    _cfg = config(home)
    _timeouts = TIMEOUT_QUERY if _is_loopback(_cfg.get('host')) else TIMEOUT_QUERY_BULK
    result = _request_json(home, 'GET', '/v1/teachings?' + urlencode(params), None,
                           _timeouts, (), client_req_id)
    payload = result.get('body') if isinstance(result.get('body'), dict) else {}
    items = payload.get('teachings')
    result['teachings'] = [item for item in items if isinstance(item, dict)] \
        if isinstance(items, list) else []
    value = payload.get('next_after')
    result['next_after'] = value if isinstance(value, str) else None
    has_more = payload.get('has_more')
    result['has_more'] = has_more if isinstance(has_more, bool) else bool(result['next_after'])
    total = payload.get('total')
    result['total'] = total if isinstance(total, int) and not isinstance(total, bool) else None
    return result


def list_all_teachings(home, scope='company', max_pages=50, page_limit=200,
                       client_req_id=None):
    """翻页把共享库读全（最多 ``max_pages`` 页）。返回 ``(items, pages, truncated)``。

    为什么需要它：列表单页上限 200，而云端可能远不止 200 条；只读第一页会让"同文去重"
    和 ROI 的"新颖度"把旧条目当成不存在（重复推荐）。服务端 2026-12-01 起返回
    ``next_after``/``has_more``，这里按游标翻到没有下一页为止。
    """
    items, pages, after, truncated = [], 0, None, False
    try:
        page_limit = int(page_limit)
    except (TypeError, ValueError):
        page_limit = 200
    if not _is_loopback(config(home).get('host')):
        page_limit = min(page_limit, REMOTE_PAGE_LIMIT)
    while pages < max(1, int(max_pages)):
        result = list_teachings(home, scope=scope, limit=page_limit, after=after,
                                client_req_id=client_req_id)
        if result.get('state') != 'ok':
            if pages == 0:
                # **第一页就失败必须抛**：返回空列表会被当成"云端库是空的"，
                # 于是同文去重全部漏判 → 重复推荐/重复写入（静默降级，AGENTS §1）。
                raise RuntimeError('读共享库失败（%s）：%s'
                                   % (result.get('error_code') or result.get('state'),
                                      str(result.get('detail') or '')[:120]))
            truncated = True      # 中途失败：已拿到的还能用，但要告诉调用方"不全"
            break
        items.extend(result.get('teachings') or ())
        pages += 1
        after = result.get('next_after')
        if not after or not result.get('has_more'):
            break
    else:
        truncated = True
    return items, pages, truncated


def report(home, days=30, client_req_id=None):
    """``GET /v1/report``：六数三信号（``days`` 按 UTC 日切，响应带 ``tz``）。"""
    result = _result()
    try:
        days = int(days)
    except (TypeError, ValueError):
        days = 30
    days = max(1, min(365, days))   # 与服务端 metrics 的 365 天上限一致
    result = _request_json(home, 'GET', '/v1/report?' + urlencode({'days': days}), None,
                           TIMEOUT_QUERY, (), client_req_id)
    payload = result.get('body') if isinstance(result.get('body'), dict) else {}
    result['days'] = payload.get('days') if isinstance(payload.get('days'), int) else days
    result['tz'] = payload.get('tz') if isinstance(payload.get('tz'), str) else 'UTC'
    result['numbers'] = payload.get('numbers') if isinstance(payload.get('numbers'), dict) else {}
    result['signals'] = payload.get('signals') if isinstance(payload.get('signals'), dict) else {}
    result['recent'] = [item for item in payload.get('recent') or () if isinstance(item, dict)] \
        if isinstance(payload.get('recent'), list) else []
    return result


# ---------------------------------------------------------------------------
# 本机状态文件（knowledge-state.json）：只存计数与时间戳
# ---------------------------------------------------------------------------

#: 状态文件里的三类字段。**没有 ``state``**：state 由 :func:`derive_state` 从计数派生
#: （PROTOCOL §9）。盘上多写一份 state，就等于给同一事实两个答案。
_STATE_COUNTER_FIELDS = ('consecutive_failures', 'usage_lost_total',
                         'omitted_local_notes_last_round')
_STATE_STAMP_FIELDS = ('degraded_until_ms', 'not_allowed_until_ms', 'unauthorized_until_ms',
                       'rate_limited_until_ms', 'last_ok_ms', 'last_probe_ms',
                       # pending 重放的 60s 节流（PROTOCOL §4）：短命进程没有内存可记，只能落盘。
                       'last_replay_ms')
_STATE_FLAG_FIELDS = ('usage_suppressed', 'probe_ok', 'clock_skew_detected', 'hash_mismatch')
_STATE_TEXT_FIELDS = ('last_error_code', 'api_seen', 'norm_hash_seen', 'rev_seen')

_CLOCK_BACKWARDS_MS = 300 * 1000
_UNTIL_FIELDS = ('degraded_until_ms', 'not_allowed_until_ms', 'unauthorized_until_ms',
                 'rate_limited_until_ms')

#: 退避序列：连续失败第 3/4/5/6+ 次各用一档，600s 封顶（PROTOCOL §2C）。
BACKOFF_STEPS_MS = (60 * 1000, 120 * 1000, 300 * 1000, 600 * 1000)
#: 连续失败到这个数才熔断：第 1、2 次只是"本轮纯本地"，下一轮照常试。
CIRCUIT_FAILURE_THRESHOLD = 3
#: 半开：到期后首个 claim 兼任探针，read 降到 250ms、budget_ms 降到 150（PROTOCOL §2C）。
HALF_OPEN_READ_TIMEOUT = 0.250
HALF_OPEN_BUDGET_MS = 150
#: 探针间隔：稳态 1 次/小时（可得率的分母）；非 ok 60s；等白名单 15 分钟（PROTOCOL §2C/§3）。
PROBE_STEADY_MS = 3600 * 1000
PROBE_UNHEALTHY_MS = 60 * 1000
PROBE_NOT_ALLOWED_MS = 15 * 60 * 1000
#: 状态文件写锁的等待上限：拿不到就跳过本次计数（宁可少记一次，也不卡住 claim）。
STATE_LOCK_TIMEOUT_MS = 200
#: 半开 flock 单飞的等待上限：拿不到说明另一个 claim 正在试（PROTOCOL §2C），本轮纯本地。
CLAIM_LOCK_TIMEOUT_MS = 10

_NEXT_ACTION = {
    'ok': '正常（远端可用）',
    'disabled': '未开启共享教材：config.json 里没有 knowledge.enabled=true',
    'degraded': 'KS/隧道不可达：先看 8477 与隧道，下一轮 claim 会自动重试',
    'circuit_open': '等隧道恢复（熔断退避中，到期后首个 claim 自动半开重试）',
    'unauthorized': '本机身份没被接受：核对 open_id/label 是否在 allowed-open-ids（改完 reload）',
    'not_allowed': '找管理员把 (open_id,label) 加进白名单（每 15 分钟自动探一次）',
    'api_mismatch': '客户端与 KS 协议版本不一致：升级客户端',
    'hash_mismatch': '文本归一化版本不一致（hash_algo）：升级客户端',
    'norm_mismatch': '语料基线不一致（norm_impl_hash）：升级客户端；期间只检索、不报计量',
    'bad_response': 'KS 回话不符合契约：看 knowledge status 的 last_error_code 与 KS 日志',
}


def state_lock_path(home):
    return Path(home) / 'knowledge-state.lock'


def claim_lock_path(home):
    """半开单飞用的锁：和状态文件锁分开，否则持锁发 HTTP 会把状态写入卡住 500ms。"""
    return Path(home) / 'knowledge-claim.lock'


def _default_state():
    """PROTOCOL §9 的字段全集 + 默认值。写盘与读盘共用这一份形状。"""
    state = {key: 0 for key in _STATE_COUNTER_FIELDS}
    state.update({key: None for key in _STATE_STAMP_FIELDS})
    state.update({key: False for key in _STATE_FLAG_FIELDS})
    state.update({key: None for key in _STATE_TEXT_FIELDS})
    return state


def _coerce_state(raw):
    """把盘上的原始 dict 逐字段校验成 :func:`_default_state` 的形状（坏值取默认）。"""
    state = _default_state()
    if not isinstance(raw, dict):
        return state
    for key in _STATE_COUNTER_FIELDS:
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            state[key] = value
    for key in _STATE_STAMP_FIELDS:
        value = raw.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            state[key] = value
    for key in _STATE_FLAG_FIELDS:
        if isinstance(raw.get(key), bool):
            state[key] = raw[key]
    for key in _STATE_TEXT_FIELDS:
        value = raw.get(key)
        if isinstance(value, str):
            state[key] = value
    return state


def _state_view(state):
    """给调用方看的视图：在字段全集之外补 path/present（这两个**不写盘**）。"""
    view = dict(state)
    view['path'] = state.get('path')
    view['present'] = bool(state.get('present'))
    return view


def _read_state_raw(home):
    data, _why = _read_json_file(state_file_path(home))
    return data if isinstance(data, dict) else None


def read_state(home):
    """读 ``knowledge-state.json``（缺失/坏文件 → 全默认值）。**只读，不写**。"""
    raw = _read_state_raw(home)
    state = _coerce_state(raw)
    state['path'] = str(state_file_path(home))
    state['present'] = raw is not None
    return _state_view(state)


@contextlib.contextmanager
def file_lock(path, timeout_ms):
    """跨进程排他锁（flock）。``yield`` 一个 bool：拿不到锁就是 ``False``，不等待超时。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        deadline = time.monotonic() + max(0, int(timeout_ms)) / 1000.0
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.005)
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(handle, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(handle)


@contextlib.contextmanager
def claim_lock(home, timeout_ms=CLAIM_LOCK_TIMEOUT_MS):
    """半开单飞（PROTOCOL §2C）：``yield`` 是否拿到锁；拿不到说明另一个 claim 正在试。

    10ms 拿不到就放弃本轮远端——短命进程没有排队的意义，等锁会让 claim 白付延迟。
    """
    with file_lock(claim_lock_path(home), timeout_ms) as acquired:
        yield acquired


def _atomic_write_json(path, value):
    """pid 唯一临时文件 + ``os.replace`` + 0600（沿用 ``cli._atomic_json`` 的做法）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name('.%s.%s.tmp' % (path.name, os.getpid()))
    try:
        temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True),
                        encoding='utf-8')
        temp.chmod(0o600)
        temp.replace(path)
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


def _now_ms(now_ms=None):
    if isinstance(now_ms, int) and not isinstance(now_ms, bool):
        return now_ms
    return int(time.time() * 1000)


def _clock_went_backwards(state, now_ms):
    """墙钟回拨检测（PROTOCOL §9）：``now < last_ok_ms - 300s`` 说明 until 已不可信。"""
    last_ok = state.get('last_ok_ms')
    return isinstance(last_ok, int) and now_ms < last_ok - _CLOCK_BACKWARDS_MS


def derive_state(state, now_ms):
    """计数/时间戳 → ``(state, until_ms)``。判定顺序就是 PROTOCOL §9 的优先级。"""
    if _clock_went_backwards(state, now_ms):
        return 'degraded', None
    unauthorized = state.get('unauthorized_until_ms')
    if isinstance(unauthorized, int) and unauthorized > now_ms:
        return 'unauthorized', unauthorized
    not_allowed = state.get('not_allowed_until_ms')
    if isinstance(not_allowed, int) and not_allowed > now_ms:
        return 'not_allowed', not_allowed
    degraded = state.get('degraded_until_ms')
    if isinstance(degraded, int) and degraded > now_ms:
        return 'circuit_open', degraded
    api_seen = state.get('api_seen')
    if isinstance(api_seen, str) and api_seen and api_seen != API_VERSION:
        return 'api_mismatch', None
    if state.get('hash_mismatch'):
        return 'hash_mismatch', None
    if state.get('usage_suppressed'):
        return 'norm_mismatch', None
    if int(state.get('consecutive_failures') or 0) > 0:
        return 'degraded', None
    return 'ok', None


def _next_action(state_name, state):
    if state_name == 'ok':
        return _NEXT_ACTION['ok']
    # 503 说明隧道是通的、问题是数据库：退避/熔断状态下也先让人去看 PG（PROTOCOL §3）。
    if state_name in ('degraded', 'circuit_open') and \
            state.get('last_error_code') == 'unavailable':
        return '等数据库恢复（KS 自己回了 503 unavailable，隧道是通的）'
    if state_name == 'degraded' and state.get('last_error_code') == 'rate_limited':
        return '被限流了（429）：本轮纯本地，1 秒后再试即可'
    return _NEXT_ACTION.get(state_name, _NEXT_ACTION['bad_response'])


def backoff_ms(consecutive_failures):
    """连续失败次数 → 本次熔断时长（0 表示还没到熔断门槛）。"""
    try:
        count = int(consecutive_failures)
    except (TypeError, ValueError):
        return 0
    if count < CIRCUIT_FAILURE_THRESHOLD:
        return 0
    return BACKOFF_STEPS_MS[min(count - CIRCUIT_FAILURE_THRESHOLD,
                                len(BACKOFF_STEPS_MS) - 1)]


# ---------------------------------------------------------------------------
# 写计数：record_outcome（唯一落盘入口）
# ---------------------------------------------------------------------------


def _bump_failure(state, result, now):
    """一次"计熔断"的失败：累计次数；到门槛就按退避档位设 ``degraded_until_ms``。"""
    state['consecutive_failures'] = int(state.get('consecutive_failures') or 0) + 1
    step = backoff_ms(state['consecutive_failures'])
    if step:
        state['degraded_until_ms'] = now + step


def _apply_until(state, result, now):
    """把 ``retry_after_ms`` 落成对应的 until 字段（401/403/429 的停用）。"""
    retry_after = result.get('retry_after_ms')
    if not isinstance(retry_after, int) or isinstance(retry_after, bool) or retry_after <= 0:
        return
    name = result.get('state')
    code = result.get('error_code')
    if name == 'unauthorized':
        state['unauthorized_until_ms'] = now + retry_after
    elif name == 'not_allowed':
        state['not_allowed_until_ms'] = now + retry_after
    elif code == 'rate_limited':
        state['rate_limited_until_ms'] = now + retry_after


def _apply_observations(state, result):
    """把响应里观察到的版本/语料基线记下来（只记字符串，不解释）。"""
    code = result.get('error_code')
    if isinstance(code, str) and code:
        state['last_error_code'] = code
    api = result.get('api')
    if isinstance(api, str) and api:
        state['api_seen'] = api
    rev = result.get('rev')
    if isinstance(rev, int) and not isinstance(rev, bool):
        state['rev_seen'] = str(rev)
    norm_hash = result.get('norm_impl_hash')
    if isinstance(norm_hash, str) and norm_hash:
        state['norm_hash_seen'] = norm_hash
    if result.get('usage_suppressed') is True:
        state['usage_suppressed'] = True
    if result.get('state') == 'hash_mismatch':
        state['hash_mismatch'] = True


def record_outcome(home, result, kind='retrieve', now_ms=None):
    """把一次 KS 调用的结果落成计数/时间戳。**唯一写状态文件的入口**，不抛异常。

    ``kind``：``retrieve`` / ``usage`` / ``probe``。三个语义差别只有一处：
    只有 ``probe`` 会更新 ``last_probe_ms`` / ``probe_ok``，并用 ``you_allowed=true``
    清掉 403 的停用（"已经回白名单"）；retrieve/usage 成功只清熔断与失败计数。

    成功与失败的定义来自调用结果本身（``state == 'ok'``）；判定表在 :func:`_classify_http`，
    这里不重新解释 401/403/429，只按 ``retry_after_ms`` 落盘。
    """
    try:
        cfg = config(home)
        if not cfg['enabled'] or cfg['error']:
            return read_state(home)  # 关闭/配置坏：不写盘（也没有盘上的状态可信）
        result = result if isinstance(result, dict) else {}
        name = result.get('state')
        now = _now_ms(now_ms)
        with file_lock(state_lock_path(home), STATE_LOCK_TIMEOUT_MS) as acquired:
            if not acquired:
                return read_state(home)  # 另一个进程正在写：跳过本次计数，不卡 claim
            state = _coerce_state(_read_state_raw(home))
            if _clock_went_backwards(state, now):
                # 墙钟回拨：各 until 已不可信，全部清零，从"正常 + 一次重试"重新开始。
                for key in _UNTIL_FIELDS:
                    state[key] = None
                state['clock_skew_detected'] = True
                state['consecutive_failures'] = 0
            _apply_observations(state, result)
            if kind == 'probe':
                state['last_probe_ms'] = now
                state['probe_ok'] = bool(result.get('probe_ok'))
                if name == 'ok':
                    state['consecutive_failures'] = 0
                    state['degraded_until_ms'] = None
                    if result.get('you_allowed') is True:
                        state['not_allowed_until_ms'] = None
                elif result.get('counts_failure'):
                    _bump_failure(state, result, now)
                _apply_until(state, result, now)
            elif name == 'ok':
                state['consecutive_failures'] = 0
                state['degraded_until_ms'] = None
                state['last_ok_ms'] = now
                state['hash_mismatch'] = False
                state['usage_suppressed'] = bool(result.get('usage_suppressed'))
            else:
                if result.get('counts_failure'):
                    _bump_failure(state, result, now)
                _apply_until(state, result, now)
            _atomic_write_json(state_file_path(home), state)
            state['path'] = str(state_file_path(home))
            state['present'] = True
            return _state_view(state)
    except Exception as error:  # noqa: BLE001 - 记账失败绝不能影响 claim
        state = read_state(home)
        state['record_error'] = '%s: %s' % (type(error).__name__, str(error)[:120])
        return state


def add_usage_lost(home, count, now_ms=None):
    """``usage_lost_total += count``（只由 F-07 的 pending TTL 到期调用一次）。"""
    try:
        count = int(count)
    except (TypeError, ValueError):
        return read_state(home)
    if count <= 0:
        return read_state(home)

    def mutate(state):
        state['usage_lost_total'] = int(state.get('usage_lost_total') or 0) + count

    return _mutate_state(home, mutate, _now_ms(now_ms))


def note_replay(home, now_ms=None):
    """记一次"尝试重放 pending"的时间（60s 节流用；失败也要记，否则每轮 claim 都白试）。"""
    now = _now_ms(now_ms)

    def mutate(state):
        state['last_replay_ms'] = now

    return _mutate_state(home, mutate, now)


def set_omitted_local_notes(home, count, now_ms=None):
    """记录"上一轮本地被预算挤掉的资料条数"（``knowledge status`` 第二问）。"""
    try:
        count = max(0, int(count))
    except (TypeError, ValueError):
        return read_state(home)

    def mutate(state):
        state['omitted_local_notes_last_round'] = count

    return _mutate_state(home, mutate, _now_ms(now_ms))


def _mutate_state(home, mutate, now):
    """通用的"读-改-写"（record_outcome 之外的少量计数）。不抛，拿不到锁就跳过。"""
    try:
        with file_lock(state_lock_path(home), STATE_LOCK_TIMEOUT_MS) as acquired:
            if not acquired:
                return read_state(home)
            state = _coerce_state(_read_state_raw(home))
            mutate(state)
            _atomic_write_json(state_file_path(home), state)
            state['path'] = str(state_file_path(home))
            state['present'] = True
            return _state_view(state)
    except Exception as error:  # noqa: BLE001
        state = read_state(home)
        state['record_error'] = '%s: %s' % (type(error).__name__, str(error)[:120])
        return state


# ---------------------------------------------------------------------------
# 读决策：gate（这一轮要不要连远端 / 半开给多少预算）与 probe_due
# ---------------------------------------------------------------------------


def probe_due(home, now_ms=None):
    """这一轮 claim 该不该顺带探一次 ``/healthz``（PROTOCOL §2C：没有独立定时器）。"""
    now = _now_ms(now_ms)
    state = read_state(home)
    name, _until = derive_state(state, now)
    if name == 'ok':
        interval = PROBE_STEADY_MS
    elif name == 'not_allowed':
        interval = PROBE_NOT_ALLOWED_MS  # §3：403 期间每 15 分钟用 healthz 判是否回白名单
    else:
        interval = PROBE_UNHEALTHY_MS
    last = state.get('last_probe_ms')
    return not isinstance(last, int) or now - last >= interval


def gate(home, now_ms=None):
    """这一轮能不能连远端、半开时用多大预算。**只读状态，不写盘、不开 socket**。

    返回：``allow_remote / state / reason / until_ms / half_open / read_timeout /
    budget_ms / usage_suppressed / probe_due / needs_lock / consecutive_failures``。

    ``reason`` 是给日志用的短枚举，调用方（F-03 claim）**不要**再自己解释 state
    决定发不发远端——两处决定，总有一天一两处不一致。
    """
    report = {'allow_remote': False, 'state': 'disabled', 'reason': 'disabled',
              'until_ms': None, 'half_open': False,
              'read_timeout': TIMEOUT_RETRIEVE[1], 'budget_ms': None,
              'usage_suppressed': False, 'probe_due': False, 'needs_lock': False,
              'needs_usage': True, 'consecutive_failures': 0, 'endpoint': None}
    try:
        cfg = config(home)
        report['endpoint'] = endpoint(cfg)
        if cfg['error']:
            report['reason'] = 'config'
            return report
        if not cfg['enabled']:
            return report
        now = _now_ms(now_ms)
        state = read_state(home)
        report['consecutive_failures'] = int(state.get('consecutive_failures') or 0)
        report['usage_suppressed'] = bool(state.get('usage_suppressed'))
        report['probe_due'] = probe_due(home, now)
        name, until = derive_state(state, now)
        report['state'] = name
        report['until_ms'] = until
        rate_limited = state.get('rate_limited_until_ms')
        if isinstance(rate_limited, int) and rate_limited > now:
            report['state'] = 'degraded'
            report['until_ms'] = rate_limited
            report['reason'] = 'rate_limited'
            return report
        if name == 'unauthorized':
            report['reason'] = 'unauthorized'
            return report
        if name == 'not_allowed':
            report['reason'] = 'not_allowed'
            return report
        if name == 'circuit_open':
            report['reason'] = 'circuit_open'
            return report
        if name == 'api_mismatch':
            report['reason'] = 'api_mismatch'
            return report
        if name == 'hash_mismatch':
            report['reason'] = 'hash_mismatch'
            return report
        # 到达这里：可以连远端。
        failures = report['consecutive_failures']
        if failures >= CIRCUIT_FAILURE_THRESHOLD:
            # 熔断已到期（否则上面就 return 了）：本轮兼任探针，降预算 + 单飞。
            report['half_open'] = True
            report['needs_lock'] = True
            report['read_timeout'] = HALF_OPEN_READ_TIMEOUT
            report['budget_ms'] = HALF_OPEN_BUDGET_MS
            report['reason'] = 'half_open'
        elif name == 'norm_mismatch':
            report['reason'] = 'norm_mismatch'  # 继续检索，但停报 usage
        elif failures:
            report['reason'] = 'retry'
        else:
            report['reason'] = 'ok'
        report['allow_remote'] = True
        report['needs_usage'] = not report['usage_suppressed']
        return report
    except Exception as error:  # noqa: BLE001
        report['reason'] = 'exception'
        report['detail'] = '%s: %s' % (type(error).__name__, str(error)[:120])
        return report


# ---------------------------------------------------------------------------
# knowledge status 的三问
# ---------------------------------------------------------------------------


def status(home, now_ms=None, pending_n=None):
    """``knowledge status`` 的三问一次答完（PROTOCOL §8）：

    1. 远端能不能用：``state/until_ms/probe_ok/last_ok_ms/last_ok_age_ms``；
    2. 本轮注入了什么、丢了多少计量：``omitted_local_notes_last_round/usage_lost_total/
       usage_suppressed``（``pending_n`` 由调用方从 F-07 的 pending 文件读出来传进来）；
    3. 下一步做什么：``next_action``。

    另外带 ``what_leaves``（离机数据清单，PLAN §11）与身份/端点展示。**不写盘、不开 socket**。
    """
    report = {'enabled': False, 'state': 'disabled', 'until_ms': None,
              'next_action': _NEXT_ACTION['disabled'], 'endpoint': None,
              'open_id': None, 'label': None, 'probe_ok': False,
              'last_ok_ms': None, 'last_ok_age_ms': None, 'last_probe_ms': None,
              'last_replay_ms': None,
              'consecutive_failures': 0, 'last_error_code': None,
              'usage_lost_total': 0, 'usage_suppressed': False,
              'omitted_local_notes_last_round': 0, 'pending_n': pending_n,
              'api_seen': None, 'norm_hash_seen': None, 'rev_seen': None,
              'clock_skew_detected': False, 'scopes': ['company'],
              'state_path': str(state_file_path(home)),
              'what_leaves': [dict(item) for item in WHAT_LEAVES],
              'config_error': None, 'half_open': False, 'record_error': None}
    try:
        cfg = config(home)
        report['enabled'] = bool(cfg['enabled'] and not cfg['error'])
        report['open_id'] = cfg['open_id']
        report['label'] = cfg['label']
        report['scopes'] = list(cfg['scopes'])
        report['endpoint'] = endpoint(cfg)
        if cfg['error']:
            report['config_error'] = cfg['error']
            report['next_action'] = '修 config.json：%s' % cfg['error']
            return report
        if not cfg['enabled']:
            return report
        state = read_state(home)
        now = _now_ms(now_ms)
        state_name, until_ms = derive_state(state, now)
        report['state'] = state_name
        report['until_ms'] = until_ms
        report['next_action'] = _next_action(state_name, state)
        report['probe_ok'] = bool(state.get('probe_ok'))
        report['last_ok_ms'] = state.get('last_ok_ms')
        if isinstance(report['last_ok_ms'], int):
            report['last_ok_age_ms'] = max(0, now - report['last_ok_ms'])
        report['last_probe_ms'] = state.get('last_probe_ms')
        report['last_replay_ms'] = state.get('last_replay_ms')
        report['consecutive_failures'] = int(state.get('consecutive_failures') or 0)
        report['last_error_code'] = state.get('last_error_code')
        report['usage_lost_total'] = int(state.get('usage_lost_total') or 0)
        report['usage_suppressed'] = bool(state.get('usage_suppressed'))
        report['omitted_local_notes_last_round'] = int(
            state.get('omitted_local_notes_last_round') or 0)
        report['api_seen'] = state.get('api_seen')
        report['norm_hash_seen'] = state.get('norm_hash_seen')
        report['rev_seen'] = state.get('rev_seen')
        report['record_error'] = state.get('record_error')
        report['clock_skew_detected'] = bool(_clock_went_backwards(state, now))
        report['half_open'] = (int(state.get('consecutive_failures') or 0)
                               >= CIRCUIT_FAILURE_THRESHOLD
                               and not isinstance(until_ms, int))
        if report['clock_skew_detected']:
            report['next_action'] = '系统时间被回拨过：各停用截止已不可信，等下一轮 claim 重新判定'
        return report
    except Exception as error:  # noqa: BLE001
        report['state'] = 'degraded'
        report['next_action'] = '读本机状态文件失败：%s' % str(error)[:120]
        return report


__all__ = ['API_VERSION', 'HASH_ALGO', 'DEFAULT_HOST', 'DEFAULT_PORT', 'MAX_BODY_BYTES',
           'MAX_RESPONSE_BYTES', 'MAX_QUERIES', 'MAX_LOCAL_HASHES',
           'TIMEOUT_RETRIEVE', 'TIMEOUT_USAGE',
           'TIMEOUT_PROBE', 'BUDGET_SMALL', 'BUDGET_LARGE', 'MAX_BUDGET_MS', 'STATES',
           'CLAIM_DEADLINE_MS', 'claim_deadline', 'remaining_ms',
           'WHAT_LEAVES', 'NORM_IMPL_HASH', 'BACKOFF_STEPS_MS', 'CIRCUIT_FAILURE_THRESHOLD',
           'HALF_OPEN_READ_TIMEOUT', 'HALF_OPEN_BUDGET_MS', 'PROBE_STEADY_MS',
           'PROBE_UNHEALTHY_MS', 'PROBE_NOT_ALLOWED_MS', 'STATE_LOCK_TIMEOUT_MS',
           'CLAIM_LOCK_TIMEOUT_MS', 'config', 'enabled', 'endpoint', 'identity_headers',
           'headers', 'make_client_req_id', 'make_client_req_id_value', 'fetch_remote',
           'report_usage', 'probe', 'status', 'read_state', 'derive_state', 'state_file_path',
           'state_lock_path', 'claim_lock_path', 'claim_lock', 'file_lock', 'gate',
           'probe_due',
           'record_outcome', 'add_usage_lost', 'set_omitted_local_notes', 'note_replay',
           'backoff_ms',
           'TIMEOUT_TEACHING', 'TIMEOUT_REVOKE', 'TIMEOUT_QUERY', 'TEACHING_RETRIES',
           'TEACHING_RETRY_DELAYS_S', 'REVOKE_RETRY_DELAYS_S', 'share_teaching',
           'revoke_teaching', 'list_teachings', 'report', 'validate_share_request',
           'is_too_short_query', 'TEACHING_TEXT_MAX_CHARS', 'TEACHING_NAME_MAX_CHARS',
           'SOURCE_TITLE_MAX_CHARS', 'SOURCE_URL_MAX_CHARS', 'TEACHING_KINDS']
