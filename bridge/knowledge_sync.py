"""控制台同步。教学与缓存共用 teach.lock，队列使用独立锁，网络请求在两把锁外。

首次同步先全量对账。服务端 ID 优先，显示编号只用于本机选择。
逐页持久化快照，全部读完后将未确认的本地操作合并进缓存。
"""
import contextlib
import fcntl
import hashlib
import json
import sqlite3
import os
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import memory, teach as teach_log

STATE_FILE = 'knowledge-sync-state.json'
OUTBOX_FILE = 'knowledge-report.jsonl'
OUTBOX_LOCK = 'knowledge-report.lock'
SYNC_LOCK = 'knowledge-sync.lock'
QUARANTINE_FILE = 'knowledge-quarantine.jsonl'
DEFAULT_PORT = 8480
#: 单条决策连续被拒绝这么多次后进隔离区：失败要可见、要退避，但不能无限重试。
DECISION_MAX_ATTEMPTS = 5
TIMEOUT_SECONDS = 10.0
PAGE_LIMIT = 500
# 整页正文可能很大。下载与上报分开限量，慢连接在同一游标缩页。
DOWNLOAD_LIMIT = 50
#: 缓存格式版本：2 = 带稳定 client_ref/server_id 的合并结果。升级时只重建一次。
CACHE_SCHEMA = 2


# --------------------------------------------------------------------------- 路径与配置


def state_path(home):
    return os.path.join(str(home), STATE_FILE)


def outbox_path(home):
    return os.path.join(str(home), OUTBOX_FILE)


class DeviceConfig(dict):
    """Retain the source for last-mile checks without exposing a path in wire/config data."""


def read_config(home):
    """读 ``config.json`` 的 console 段；缺省 = 关闭（升级后不会突然开始同步）。"""
    try:
        with open(os.path.join(str(home), 'config.json'), 'r', encoding='utf-8') as handle:
            config = json.load(handle)
    except (OSError, ValueError):
        config = {}
    knowledge = config.get('knowledge') if isinstance(config.get('knowledge'), dict) else {}
    console = knowledge.get('console') if isinstance(knowledge.get('console'), dict) else {}
    device = DeviceConfig({
        **({'personal_pull': True} if console.get('personal_pull') or console.get('upload_paused') else {}),
        **({'upload_paused': True} if console.get('upload_paused') else {}),
        'enabled': bool(console.get('enabled')),
        'host': str(console.get('host') or ''),
        'port': int(console.get('port') or DEFAULT_PORT),
        'label': str(knowledge.get('label') or ''),
        'open_id': str(config.get('target_open_id') or ''),
    })
    device.home = home
    return device


def read_state(home):
    try:
        with open(state_path(home), 'r', encoding='utf-8') as handle:
            state = json.load(handle)
        if not isinstance(state, dict):
            raise ValueError('state 不是对象')
        return state
    except (OSError, ValueError):
        return {}


def write_state(home, state):
    path = state_path(home)
    directory = os.path.dirname(path) or '.'
    handle = tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=directory,
                                         prefix='.sync-state-', delete=False)
    try:
        json.dump(state, handle, ensure_ascii=False)
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        os.chmod(handle.name, 0o600)
        os.replace(handle.name, path)
    finally:
        if not handle.closed:
            handle.close()
        if os.path.exists(handle.name):
            os.unlink(handle.name)


# --------------------------------------------------------------------------- 需人工核实


def quarantine_path(home):
    return os.path.join(str(home), QUARANTINE_FILE)


def read_quarantine(home):
    """读隔离区：没有可靠对应关系的旧操作放这里，等人工核实（不发送、也不丢）。"""
    path = quarantine_path(home)
    if not os.path.exists(path):
        return []
    rows, seen = [], set()
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            lines = handle.read().splitlines()
    except OSError:
        return []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        key = (str(row.get('ref') or ''), str(row.get('action') or ''),
               str(row.get('reason') or ''))
        if key in seen:
            continue
        seen.add(key)
        rows.append(row)
    return rows


def _quarantine(home, ref, action, reason, now_ms, detail='', *, locked=False):
    """把一条无法安全映射的旧操作隔离并留痕；调用方必须已说明原因。"""
    record = {'ref': str(ref or ''), 'action': str(action or ''), 'reason': str(reason),
              'at_ms': int(now_ms), 'source': 'knowledge-sync'}
    if detail:
        record['detail'] = str(detail)
    known = {(str(row.get('ref') or ''), str(row.get('action') or ''),
              str(row.get('reason') or '')) for row in read_quarantine(home)}
    key = (record['ref'], record['action'], record['reason'])
    if key in known:
        return record
    with contextlib.nullcontext() if locked else _outbox_lock(home):
        path = quarantine_path(home)
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + '\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(path, 0o600)
    return record


# --------------------------------------------------------------------------- 稳定引用


def legacy_ref(entry, fallback=''):
    """旧数据没有 client_ref 时，给一个**确定**的稳定引用（重试/重放不换号）。

    绝不能用 ``t-0002`` 这种显示编号：它会随删一条/重排而指向别的条目。
    """
    seed = str(entry.get('message_id') or fallback or '')
    if not seed:
        seed = json.dumps([entry.get(k) for k in ('kind', 'text', 'at_ms', 'id')],
                          ensure_ascii=False)
    return 'local:legacy:' + hashlib.sha256(seed.encode('utf-8')).hexdigest()[:24]


def _is_display_ref(value):
    """旧的 ``local:t-0007`` 只可能是按显示编号拼出来的，必须换掉。"""
    text = str(value or '')
    if not text.startswith('local:t-'):
        return False
    return text[len('local:t-'):].isdigit()


def _stable_ref_value(value):
    """能直接当云端引用的值；显示号不是（它可能指向另一条）。"""
    text = str(value or '')
    if not text or _is_display_ref(text):
        return ''
    return text


def entry_refs(entry):
    """条目上记录的原始引用（可能还是旧显示号；判断可用性用 ``_stable_ref_value``）。"""
    client_ref = str(entry.get('client_ref') or '')
    server_id = str(entry.get('server_id') or '')
    if not client_ref and server_id:
        client_ref = server_id
    return client_ref, server_id


def find_cached_ref(home, key):
    """按缓存里的显示编号/消息 id/引用找一条记录（升级旧数据后仍能对上号）。"""
    for row in _read_cache_rows(home):
        if not isinstance(row, dict):
            continue
        if key in (row.get('id'), row.get('message_id'), row.get('client_ref'),
                   row.get('server_id')):
            return {'client_ref': str(row.get('client_ref') or ''),
                    'server_id': str(row.get('server_id') or '')}
    return None


# --------------------------------------------------------------------------- outbox


@contextlib.contextmanager
def _outbox_lock(home):
    """outbox 的跨进程锁；网络请求绝不放在锁内。"""
    path = os.path.join(str(home), OUTBOX_LOCK)
    handle = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        os.close(handle)


@contextlib.contextmanager
def _sync_lock(home):
    """一轮同步的独立非阻塞锁：并发的 tick 直接跳过，绝不占用 teach.lock 等网络。"""
    path = os.path.join(str(home), SYNC_LOCK)
    handle = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except BlockingIOError:
            locked = False
        yield locked
    finally:
        if locked:
            fcntl.flock(handle, fcntl.LOCK_UN)
        os.close(handle)


def _op_key(record):
    """旧行没有 op_id 时用内容算一个稳定键，回包重读队列后仍能精确对上。"""
    if not isinstance(record, dict):
        return ''
    if record.get('op_id'):
        return str(record['op_id'])
    material = {key: record.get(key) for key in
                ('client_ref', 'action', 'kind', 'text', 'name', 'at_ms')
                if record.get(key) is not None}
    return hashlib.sha256(json.dumps(material, ensure_ascii=False,
                                     sort_keys=True).encode('utf-8')).hexdigest()


def _read_outbox_unlocked(home):
    path = outbox_path(home)
    if not os.path.exists(path):
        return []
    records = []
    with open(path, 'r', encoding='utf-8') as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                records.append(record)
    return records


def enqueue_report(home, record):
    """把一条"需要上云"的记录追加到 outbox（只追加，发送成功才删）。

    每条记录分配独立的 ``op_id``：回包只删除本次提交的行，期间新教的不会被旧快照覆盖。
    """
    queued = dict(record)
    if not queued.get('client_ref'):
        # 旧调用方漏传引用时也不能发空字符串：用确定性的稳定引用兜底。
        queued['client_ref'] = legacy_ref(queued)
    queued.setdefault('op_id', uuid.uuid4().hex)
    line = json.dumps(queued, ensure_ascii=False)
    path = outbox_path(home)
    with _outbox_lock(home):
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write(line + '\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(path, 0o600)
    return queued


def _pending_add_match(home, entry):
    """本地 outbox 里同一句话还没有上报：它的引用就是这条操作的真实身份。

    这里允许引用是 ``local:t-0007``：它不是按显示号现拼的，而是那条**待发 add 自己的**
    线上身份（服务端之后按它去重），沿用它才能让 add 与 forget 指向同一个对象。
    """
    text = str(entry.get('text') or '')
    kind = str(entry.get('kind') or 'fact')
    if not text:
        return {}
    for row in read_outbox(home):
        if not isinstance(row, dict) or row.get('action'):
            continue
        if (row.get('text') == text and str(row.get('kind') or 'fact') == kind
                and row.get('client_ref')):
            return row
    return {}


def enqueue_decision(home, entry, action, now_ms=None):
    """把一条本机决策（忘掉/拒绝）排进同一个 outbox；按原始引用或 server_id 定位。

    ``entry`` 可以是缓存/日志里的字典，也可以是显示编号（会先去缓存里查原始引用）。
    绝不把 ``t-0001`` 拼成 ``local:t-0001``；只有显示号且没有本地/待发对应时，
    这条旧意图进隔离区等人工核实，不发出去也不静默丢掉。
    """
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    if not isinstance(entry, dict):
        key = str(entry)
        found = find_cached_ref(home, key) or teach_log.find_entry(home, key) or {}
        entry = dict(found, id=key)
    source = dict(entry)
    client_ref = _stable_ref_value(source.get('client_ref'))
    server_id = str(source.get('server_id') or '')
    if not client_ref and not server_id:
        # 日志/缓存里可能只记了显示编号或来源消息：再按它们查一次真实身份。
        for key in (source.get('id'), source.get('message_id')):
            if not key:
                continue
            found = find_cached_ref(home, key) or teach_log.find_entry(home, key)
            if not found:
                continue
            ref, sid = entry_refs(found)
            if _stable_ref_value(ref) or sid:
                client_ref, server_id = _stable_ref_value(ref), str(sid or '')
                break
    if not client_ref and not server_id:
        # 本机还有一条同文本的待发 add：沿用它的引用，add/forget 才能对上同一个对象。
        queued = _pending_add_match(home, source)
        if queued:
            client_ref = str(queued.get('client_ref') or '')
            server_id = str(queued.get('server_id') or '')
    if not client_ref and not server_id:
        _quarantine(home, source.get('id') or source.get('message_id') or source.get('text'),
                    action, 'unresolved_legacy_ref', now,
                    detail='只有显示编号/旧来源，找不到稳定 client_ref 或 server_id')
        return None
    if not client_ref:
        client_ref = server_id  # 服务端按 server_id 查找，拿它就是最稳的引用
    record = {'client_ref': client_ref, 'action': action}
    if server_id:
        record['server_id'] = server_id
    return enqueue_report(home, record)


def read_outbox(home):
    return _read_outbox_unlocked(home)


def _write_outbox_unlocked(home, records):
    path = outbox_path(home)
    if not records:
        if os.path.exists(path):
            os.unlink(path)
        return
    directory = os.path.dirname(path) or '.'
    handle = tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=directory,
                                         prefix='.report-', delete=False)
    try:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + '\n')
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        os.chmod(handle.name, 0o600)
        os.replace(handle.name, path)
    finally:
        if not handle.closed:
            handle.close()
        if os.path.exists(handle.name):
            os.unlink(handle.name)


def write_outbox(home, records):
    with _outbox_lock(home):
        _write_outbox_unlocked(home, records)


def drop_outbox_ops(home, keys):
    """在锁内重读当前 outbox，只删本次确认的 op_id；返回删除条数。"""
    wanted = {key for key in keys if key}
    if not wanted:
        return 0
    with _outbox_lock(home):
        current = _read_outbox_unlocked(home)
        remaining = [row for row in current if _op_key(row) not in wanted]
        removed = len(current) - len(remaining)
        if removed:
            _write_outbox_unlocked(home, remaining)
    return removed


# --------------------------------------------------------------------------- HTTP


def endpoint(config):
    host = config.get('host') or ''
    if not host:
        return ''
    if '://' in host:
        return '%s:%d' % (host.rstrip('/'), config.get('port') or DEFAULT_PORT)
    return 'http://%s:%d' % (host, config.get('port') or DEFAULT_PORT)


def _request(config, method, path, body=None):
    base = endpoint(config)
    if not base:
        return {'ok': False, 'error': 'no_endpoint'}
    data = None
    headers = {'X-KB-Open-Id': config.get('open_id') or '', 'X-KB-Label': config.get('label') or '',
               'X-KB-Caps': 'feishu_doc,web'}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode('utf-8')
        headers['Content-Type'] = 'application/json; charset=utf-8'
    url = urllib.parse.urlsplit(path)
    download = (method == 'GET' and body is None and url.path == '/v1/sync'
                and urllib.parse.parse_qs(url.query, keep_blank_values=True).get('tasks') == ['0'])
    if isinstance(config, DeviceConfig):
        current = read_config(config.home)
        if not current['enabled'] or current != config:
            return {'ok': False, 'error': 'device_policy_changed'}
        if current.get('upload_paused') and not download:
            return {'ok': False, 'error': 'upload_paused'}
    elif not download:
        # Provisioning has no saved device yet. It can check download access only.
        return {'ok': False, 'error': 'missing_device_policy'}
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode('utf-8'))
        if not isinstance(payload, dict) or payload.get('ok') is not True:
            return {'ok': False, 'error': 'invalid_response'}
        return {'ok': True, 'body': payload}
    except urllib.error.HTTPError as error:
        return {'ok': False, 'status': error.code, 'error': 'http_%d' % error.code}
    except (urllib.error.URLError, OSError, ValueError) as error:
        return {'ok': False, 'error': type(error).__name__}


# --------------------------------------------------------------------------- 缓存重写


def _read_cache_rows(home):
    path = str(teach_log.log_path(home))
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            lines = handle.read().splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _write_cache_rows(home, rows):
    path = str(teach_log.log_path(home))
    directory = os.path.dirname(path) or '.'
    handle = tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=directory,
                                         prefix='.teachings-', delete=False)
    try:
        for entry in rows:
            handle.write(json.dumps(entry, ensure_ascii=False) + '\n')
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        os.chmod(handle.name, 0o600)
        os.replace(handle.name, path)
    finally:
        if not handle.closed:
            handle.close()
        if os.path.exists(handle.name):
            os.unlink(handle.name)


def _index_cache(rows):
    by_server, by_ref, by_message = {}, {}, {}
    highest = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        server_id = str(row.get('server_id') or '')
        client_ref = str(row.get('client_ref') or '')
        message_id = row.get('message_id')
        if server_id:
            by_server.setdefault(server_id, row)
        if client_ref:
            by_ref.setdefault(client_ref, row)
        if isinstance(message_id, str) and message_id:
            by_message.setdefault(message_id, row)
        display = str(row.get('id') or '')
        if display.startswith('t-') and display[2:].isdigit():
            highest = max(highest, int(display[2:]))
    return by_server, by_ref, by_message, highest


def _cache_entry(item, display_id, client_ref, server_id, pending):
    entry = {
        'v': teach_log.SCHEMA,
        'op': 'add',
        'id': display_id,
        'kind': item.get('kind') or 'fact',
        'expose': item.get('expose') or 'know',
        'text': item.get('text') or '',
        'name': item.get('name') or '',
        'at_ms': int(item.get('created_ms') or item.get('updated_ms') or item.get('at_ms') or 0),
        'message_id': client_ref or ('srv:' + server_id),
        'client_ref': client_ref,
        'server_id': server_id,
        'rev': int(item.get('rev') or 0),
    }
    if pending:
        entry['pending_sync'] = True
        entry['owner'] = item.get('owner') or ''
    return entry


def rewrite_cache(home, items, forgotten=None):
    """服务端快照 ∪ 未上报记录 ∪ 本机日志 → ``teachings.jsonl``（原子写，持 teach.lock）。

    - 网络请求**不在**锁内；锁只包住"读当前缓存 + 换文件"；
    - 拿锁后**重新读 outbox**：本轮开始之后才入队的忘记意图也能压住旧快照；
    - 待同步的忘记意图（outbox）优先于旧快照，旧条目不会复活；
    - 显示编号只分配一次并保留，删除首条不会把后面的条目重排成 t-0001。
    """
    forgotten_refs = {str(ref) for ref in (forgotten or []) if ref}
    with teach_log._lock(home):  # 与 teach.py 共用同一把锁
        current = _read_cache_rows(home)
        _recover_intents(home, current, forgotten_refs)
        # 与入队互斥地重读：教学在 sync 进行中发生时，这一轮也不会漏掉它的决策。
        with _outbox_lock(home):
            pending_now = _read_outbox_unlocked(home)
        by_server, by_ref, by_message, highest = _index_cache(current)
        used = set()
        counter = highest
        # 已禁用的日志条目不许因为 outbox 里还留着旧 add 就重新出现在缓存里。
        disabled_refs, disabled_texts = set(), set()
        for entry in teach_log.entries(home):
            if entry.get('status') == 'active':
                continue
            ref, sid = entry_refs(entry)
            if ref:
                disabled_refs.add(ref)
            if sid:
                disabled_refs.add(sid)
            if entry.get('text'):
                disabled_texts.add((entry.get('kind') or 'fact', entry.get('text')))

        def allocate(preferred=''):
            nonlocal counter
            value = str(preferred or '')
            if value and value not in used:
                used.add(value)
                return value
            while True:
                counter += 1
                value = 't-%04d' % counter
                if value not in used:
                    used.add(value)
                    return value

        def prior_for(server_id, client_ref, message_id=''):
            row = by_server.get(server_id) if server_id else None
            if row is None and client_ref:
                row = by_ref.get(client_ref)
            if row is None and isinstance(message_id, str) and message_id:
                row = by_message.get(message_id)
            return row or {}

        forget_refs = set(forgotten_refs)
        pending_adds = []
        for row in pending_now:
            if not isinstance(row, dict):
                continue
            action = row.get('action')
            if action in ('forget', 'reject'):
                if row.get('client_ref'):
                    forget_refs.add(str(row['client_ref']))
                if row.get('server_id'):
                    forget_refs.add(str(row['server_id']))
            elif row.get('kind') and row.get('text'):
                pending_adds.append(row)


        entries = []
        seen = set()

        # 1) 服务端快照：按 server_id/原始引用去重，保留已有显示编号。
        server_items = [item for item in (items or []) if isinstance(item, dict)]
        server_items.sort(key=lambda item: (int(item.get('rev') or 0),
                                            str(item.get('id') or '')))
        for item in server_items:
            if item.get('state') not in ('private', 'shared'):
                continue
            text = item.get('text') or ''
            if not text:
                continue
            server_id = str(item.get('id') or '')
            client_ref = str(item.get('client_ref') or '')
            # 云端身份是 server_id；显示号引用不再往缓存/后续决策里带。
            client_ref = _stable_ref_value(client_ref) or server_id
            if client_ref in forget_refs or server_id in forget_refs:
                continue
            key = client_ref or ('srv:' + server_id)
            if key in seen:
                continue
            seen.add(key)
            prior = prior_for(server_id, client_ref)
            display = allocate(prior.get('id'))
            entry = _cache_entry(item, display, client_ref, server_id, False)
            if prior.get('message_id'):
                entry['message_id'] = prior['message_id']
            entries.append(entry)

        # 2) outbox 里还没送出去的教学：保留原始 client_ref（决定恢复后还能追踪）。
        for row in pending_adds:
            client_ref = str(row.get('client_ref') or '')
            if not client_ref or client_ref in forget_refs or client_ref in seen:
                continue
            if client_ref in disabled_refs or (
                    (row.get('kind') or 'fact', row.get('text')) in disabled_texts):
                continue  # 已禁用的旧条目：outbox 里留着只为收敛，不再出现在缓存里
            key = client_ref
            seen.add(key)
            prior = prior_for(str(row.get('server_id') or ''), client_ref,
                              row.get('message_id') or '')
            display = allocate(prior.get('id'))
            merged = dict(row, owner=prior.get('owner') or '', client_ref=client_ref,
                          server_id=str(row.get('server_id') or prior.get('server_id') or ''))
            entry = _cache_entry(merged, display, client_ref, merged['server_id'], True)
            if prior.get('message_id'):
                entry['message_id'] = prior['message_id']
            entries.append(entry)

        # 3) 本机日志里刚教、还没被服务端快照覆盖的条目：保住并发教学与崩溃前的写入。
        for entry in teach_log.entries(home):
            if entry.get('status') != 'active' or not (entry.get('text') or ''):
                continue
            client_ref, server_id = entry_refs(entry)
            client_ref = _stable_ref_value(client_ref) or str(server_id or '')
            prior = prior_for(server_id, client_ref, entry.get('message_id') or '')
            if not client_ref:
                client_ref = _stable_ref_value(prior.get('client_ref')) or legacy_ref(entry)
            if client_ref in seen or client_ref in forget_refs:
                continue
            # 之前已经有服务端 ID，但这次快照里没有：说明被拒绝/墓碑删了，不许从日志复活。
            if prior.get('server_id') or server_id:
                continue
            seen.add(client_ref)
            display = allocate(prior.get('id') or entry.get('id'))
            merged = dict(entry, client_ref=client_ref, server_id='')
            entries.append(_cache_entry(merged, display, client_ref, '', True))

        _write_cache_rows(home, entries)
    return len(entries)


# --------------------------------------------------------------------------- 升级旧数据


def _pending_upload(row, now):
    return {
        'client_ref': str(row.get('client_ref') or ''),
        'kind': row.get('kind') or 'fact',
        'expose': row.get('expose') or 'know',
        'name': row.get('name') or '',
        'text': row.get('text') or '',
        'state': 'private',
        'at_ms': int(row.get('at_ms') or now),
    }


def _recover_intents(home, rows, forgotten):
    """已持教学锁。日志落盘后若进程在排队前退出，先补队列再允许缓存换文件。"""
    if not any(row.get('sync_action') for row in rows):
        return
    queued = {(row.get('client_ref'), row.get('action') or 'add') for row in read_outbox(home)}
    isolated = {r['ref'] for r in read_quarantine(home)}
    entries = {row.get('id'): row for row in rows if row.get('op') == 'add'}
    for row in rows:
        action = row.get('sync_action')
        if not action:
            continue
        entry = entries.get(row.get('id'))
        if not entry:
            continue
        ref, sid = entry_refs(entry)
        if ((ref, action) in queued or ref in isolated or ref in forgotten or sid in forgotten):
            continue
        if action == 'add' and ref and not sid:
            enqueue_report(home, _pending_upload(entry, row.get('at_ms')))
        elif action == 'forget' and (sid or _stable_ref_value(ref)):
            enqueue_decision(home, entry, action, row.get('at_ms'))
        queued.add((ref, action))


def _remote_indexes(items):
    """服务端快照索引：server_id / client_ref 认全量，文本只用于 active 且唯一命中。"""
    by_server, by_ref, by_text = {}, {}, {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        server_id = str(item.get('id') or '')
        ref = str(item.get('client_ref') or '')
        if server_id:
            by_server.setdefault(server_id, item)
        if ref:
            by_ref.setdefault(ref, item)
        text = str(item.get('text') or '')
        if text and item.get('state') in ('private', 'shared'):
            by_text.setdefault((item.get('kind') or 'fact', text), []).append(item)
    return by_server, by_ref, by_text


def _remote_match(by_server, by_ref, by_text, server_id, ref, text, kind, allow_text=True):
    if server_id:
        return by_server.get(server_id)
    if ref and ref in by_ref and by_ref[ref].get('text') == text:
        return by_ref[ref]
    if allow_text and text:
        hits = by_text.get((kind or 'fact', text))
        if hits and len(hits) == 1:
            return hits[0]
    return None


def upgrade_once(home, state, now_ms, remote_items=None):
    """旧缓存升级：**先与首次全量快照对账**，再补身份；不猜、不改号、不丢操作。

    旧实现把 ``local:t-0001`` 这种展示号当云端引用，删除/重排后会指向错误条目；更糟的是
    在首次上报前把旧 outbox 引用换成新哈希，服务端的去重键就失效了（丢包重试会建两条）。
    现在的规则：

    - 有 server_id / 与服务端 client_ref 对上的旧条目，沿用服务端身份；
    - 旧 outbox 的引用**原样保留**，等回包按同一 client_ref 去重（它可能已经上报成功）；
    - 只有显示号、又找不到 server_id / 稳定引用 / 待发 add 的旧决策，进需人工核实隔离区；
    - 已经禁用的旧日志条目不再补进上报队列。
    """
    if int(state.get('cache_schema') or 0) >= CACHE_SCHEMA:
        return state, read_outbox(home)
    if remote_items is None:
        # 没有远端对账依据就保持旧数据：下一轮全量核对后再迁移，绝不按显示号猜。
        return state, read_outbox(home)

    now = int(now_ms)
    by_server, by_ref, by_text = _remote_indexes(remote_items)
    quarantined = []
    with teach_log._lock(home):
        with _outbox_lock(home):
            rows = [dict(row) for row in _read_cache_rows(home) if isinstance(row, dict)]
            pending = [row for row in _read_outbox_unlocked(home) if isinstance(row, dict)]
            log_entries = teach_log.entries(home)
            disabled_ids = {entry['id'] for entry in log_entries
                            if entry.get('status') != 'active'}
            # 缓存文件丢了但教材日志还在：把仍生效的本机条目也纳入这次重建。
            known_ids = {str(row.get('message_id') or '') for row in rows}
            known_texts = {(row.get('kind') or 'fact', row.get('text'))
                           for row in rows if row.get('text')}
            for entry in log_entries:
                if entry.get('status') != 'active' or not entry.get('text'):
                    continue
                if (str(entry.get('message_id') or '') in known_ids
                        or (entry.get('kind') or 'fact', entry.get('text')) in known_texts):
                    continue
                ref, server_id = entry_refs(entry)
                rows.append({'v': teach_log.SCHEMA, 'op': 'add', 'id': entry.get('id'),
                             'kind': entry.get('kind') or 'fact',
                             'expose': entry.get('expose') or 'know',
                             'text': entry.get('text') or '', 'name': entry.get('name') or '',
                             'at_ms': entry.get('at_ms') or now,
                             'message_id': entry.get('message_id'),
                             'client_ref': ref, 'server_id': server_id})

            # 待发 add 的引用就是同一句话在云端还没有回包时的真实身份（含旧显示号）。
            pending_adds = [row for row in pending if not row.get('action')
                            and row.get('client_ref')]
            pending_by_text = {}
            for row in pending_adds:
                key = (str(row.get('kind') or 'fact'), str(row.get('text') or ''))
                if key[1]:
                    pending_by_text.setdefault(key, row)

            identity = {}
            kept_rows = []
            for row in rows:
                if row.get('op') != 'add':
                    continue
                old_ref = str(row.get('client_ref') or '')
                server_id = str(row.get('server_id') or '')
                message_id = str(row.get('message_id') or '')
                text = str(row.get('text') or '')
                kind = row.get('kind') or 'fact'
                candidate = _stable_ref_value(old_ref) or server_id
                reliable = bool(candidate)
                remote = _remote_match(by_server, by_ref, by_text, server_id, old_ref,
                                       text, kind, allow_text=not reliable)
                if remote is not None:
                    server_id = str(remote.get('id') or '') or server_id
                    candidate = (_stable_ref_value(remote.get('client_ref'))
                                 or server_id or candidate)
                    reliable = True
                if not candidate and message_id.startswith(('local:', 'mine:', 'task:')):
                    candidate = _stable_ref_value(message_id)
                    reliable = bool(candidate)
                if not candidate:
                    queued = pending_by_text.get((kind, text))
                    if queued is not None:
                        candidate = str(queued.get('client_ref') or '')
                        reliable = bool(candidate)
                if not candidate:
                    candidate = legacy_ref(row)  # 从没上过云的本机条目：只在本机内稳定
                    reliable = False
                row['client_ref'] = candidate
                row['server_id'] = server_id
                row_id = str(row.get('id') or '')
                if row_id:
                    identity[row_id] = {'ref': candidate, 'server_id': server_id,
                                        'reliable': reliable}
                if row_id in disabled_ids or not text:
                    continue
                kept_rows.append(row)

            # 决策先映射到对账后的身份；对不上的进隔离区，绝不拿显示号直接发。
            forget_refs, decision_refs, decisions = set(), set(), []
            for row in pending:
                action = row.get('action')
                if action not in ('forget', 'reject'):
                    continue
                raw_ref = str(row.get('client_ref') or '')
                raw_server = str(row.get('server_id') or '')
                decision_refs.update({raw_ref, raw_server})
                if raw_server:
                    row['client_ref'] = _stable_ref_value(raw_ref) or raw_server
                    decisions.append(row)
                    forget_refs.update({row['client_ref'], raw_ref, raw_server})
                    continue
                if not raw_ref:
                    quarantined.append((row.get('message_id') or '', action,
                                        'unresolved_legacy_ref'))
                    continue
                if not _is_display_ref(raw_ref):
                    decisions.append(row)
                    forget_refs.add(raw_ref)
                    continue
                display = raw_ref[len('local:'):]
                local = identity.get(display)
                # 同号的远端记录本身不能证明旧显示号指向它，必须有本地来源。
                target_ref, target_sid = '', ''
                if local and local['reliable']:
                    target_ref, target_sid = local['ref'], local['server_id']
                    if not target_sid and raw_ref in by_ref:
                        quarantined.append((raw_ref, action, 'conflicting_legacy_ref'))
                        continue
                if not target_ref and not target_sid:
                    # 只有显示号 → 本地也许能对上条目，但它没有云端身份：不发，等人核实。
                    reason = ('local_only_legacy_ref' if local is not None
                              else 'unresolved_legacy_ref')
                    quarantined.append((raw_ref, action, reason))
                    continue
                row['client_ref'] = target_ref or target_sid
                if target_sid:
                    row['server_id'] = target_sid
                decisions.append(row)
                forget_refs.update({row['client_ref'], raw_ref, target_sid})

            # 待发 add：已经能对上服务端的不再重发；其余保持原引用等回包去重。
            add_rows, seen_adds = [], set()
            for row in pending_adds:
                old_ref = str(row.get('client_ref') or '')
                server_id = str(row.get('server_id') or '')
                candidate = _stable_ref_value(old_ref) or server_id
                remote = _remote_match(by_server, by_ref, by_text, server_id, old_ref,
                                       str(row.get('text') or ''), row.get('kind') or 'fact',
                                       allow_text=not _stable_ref_value(old_ref))
                if remote is not None:
                    # 服务端已经有这条（以同一 client_ref 或唯一文本对账）：重复上报会建两条。
                    continue
                if not candidate:
                    queued = pending_by_text.get((str(row.get('kind') or 'fact'),
                                                  str(row.get('text') or '')))
                    candidate = str((queued or {}).get('client_ref') or '')
                if not candidate:
                    candidate = legacy_ref(row)
                if candidate in seen_adds:
                    continue
                seen_adds.add(candidate)
                row['client_ref'] = candidate
                add_rows.append(row)

            # 本机条目补上报：已禁用/已忘记/已有服务端身份/已在待发的都不补。
            for row in kept_rows:
                candidate = str(row.get('client_ref') or '')
                display_ref = 'local:' + str(row.get('id') or '')
                if row.get('server_id') or not row.get('text'):
                    continue
                if (candidate in seen_adds or candidate in forget_refs
                        or display_ref in forget_refs
                        or candidate in decision_refs or display_ref in decision_refs):
                    continue
                record = _pending_upload(row, now)
                seen_adds.add(candidate)
                add_rows.append(record)

            for ref, action, reason in quarantined:
                _quarantine(home, ref, action, reason, now, locked=True,
                            detail='无法可靠对应本地记录和远端目标')
            merged = add_rows + decisions
            _write_outbox_unlocked(home, merged)
            _write_cache_rows(home, kept_rows)

    state = dict(state)
    state.update({'cache_schema': CACHE_SCHEMA, 'migrated_ms': now,
                  'needs_verification': len(read_quarantine(home))})
    write_state(home, state)
    return state, merged


# --------------------------------------------------------------------------- 上报


def _refs_from_reply(rows, key='client_ref'):
    refs = set()
    for row in rows or []:
        if isinstance(row, dict) and row.get(key):
            refs.add(str(row[key]))
    return refs


def _decision_failures(home, chunk, reasons, now):
    """记录失败次数；到上限后移出 outbox 进隔离区。返回 (重试数, 隔离行)。"""
    by_key = {}
    for row in chunk:
        ref = str(row.get('client_ref') or '')
        if ref in reasons:
            by_key[_op_key(row)] = reasons.get(ref) or 'rejected'
    if not by_key:
        return 0, []
    quarantined = []
    with _outbox_lock(home):
        current = _read_outbox_unlocked(home)
        keep = []
        for row in current:
            key = _op_key(row)
            if key not in by_key:
                keep.append(row)
                continue
            attempts = int(row.get('attempts') or 0) + 1
            updated = dict(row, attempts=attempts, last_reason=str(by_key[key]))
            if attempts >= DECISION_MAX_ATTEMPTS:
                _quarantine(home, updated.get('client_ref'), updated.get('action'),
                            'repeated_rejection', now, locked=True,
                            detail='最近拒绝原因 %s' % updated['last_reason'])
                quarantined.append(updated)
                continue
            keep.append(updated)
        _write_outbox_unlocked(home, keep)
    retry = len([row for row in keep if _op_key(row) in by_key])
    return retry, quarantined


def _ack_adds(home, chunk, accepted, terminal, now):
    """先保存回执中的远端 ID，再删本次已确认的操作。同正文跨设备去重可能返回另一台的记录。"""
    keys = {_op_key(row) for row in chunk if row.get('client_ref') in accepted}
    denied = {_op_key(row) for row in chunk if row.get('client_ref') in terminal}
    if not keys and not denied:
        return 0
    with teach_log._lock(home), _outbox_lock(home):
        rows = _read_cache_rows(home)
        for row in rows:
            sid = accepted.get(row.get('client_ref'))
            if sid and not row.get('server_id'):
                row['server_id'] = sid
        _write_cache_rows(home, rows)
        current = _read_outbox_unlocked(home)
        keep = []
        confirmed = 0
        for row in current:
            key = _op_key(row)
            ref = row.get('client_ref')
            if key in keys:
                confirmed += 1
                continue
            if key in denied or (ref in terminal and row.get('action') and not row.get('server_id')):
                _quarantine(home, ref, row.get('action') or 'add', 'add_rejected',
                            now, detail=terminal[ref], locked=True)
                continue
            keep.append(row)
            sid = accepted.get(ref)
            if row.get('action') and sid and not row.get('server_id'):
                row['server_id'] = sid
        _write_outbox_unlocked(home, keep)
        return confirmed


def _report_outbox(home, config, report, now):
    """分批上报。决策仅在响应完整且无逐条拒绝时确认，暂时失败始终留队。"""
    delivered_decisions = set()
    rejected_count = 0
    quarantined_rows = []
    pending = read_outbox(home)
    item_rows = [row for row in pending if isinstance(row, dict)
                 and not row.get('action') and row.get('kind') and row.get('text')]
    for start in range(0, len(item_rows), PAGE_LIMIT):
        chunk = item_rows[start:start + PAGE_LIMIT]
        result = _request(config, 'POST', '/v1/report', {'items': chunk})
        if not result.get('ok'):
            return delivered_decisions, result.get('error') or 'report_failed', \
                rejected_count, quarantined_rows
        body = result.get('body', {})
        if not isinstance(body.get('accepted'), list) or not isinstance(body.get('rejected'), list):
            return delivered_decisions, 'invalid_report', rejected_count, quarantined_rows
        rejected = _refs_from_reply(body['rejected'])
        accepted = {r['client_ref']: r['id'] for r in body['accepted']
                    if isinstance(r, dict) and r.get('client_ref') and r.get('id')
                    and r['client_ref'] not in rejected}
        rejected_count += sum(row.get('client_ref') not in accepted for row in chunk)
        terminal = {row['client_ref']: str(row.get('reason') or 'rejected')
                    for row in body['rejected'] if isinstance(row, dict)
                    and row.get('client_ref') and row.get('retryable') is False}
        report['reported'] += _ack_adds(home, chunk, accepted, terminal, now)

    # 某条新增尚未确认时，先保留对应决定。旧引用可能在服务端指向另一条记录。
    current = read_outbox(home)
    waiting = {row.get('client_ref') for row in current if not row.get('action')}
    decisions = [row for row in current if row.get('action')]
    decision_rows = [row for row in decisions
                     if row.get('server_id') or row.get('client_ref') not in waiting]
    for start in range(0, len(decision_rows), PAGE_LIMIT):
        chunk = decision_rows[start:start + PAGE_LIMIT]
        result = _request(config, 'POST', '/v1/report', {'decisions': chunk})
        if not result.get('ok'):
            return delivered_decisions, result.get('error') or 'report_failed', \
                rejected_count, quarantined_rows
        rejected_rows = result.get('body', {}).get('rejected')
        if not isinstance(rejected_rows, list) or any(
                not isinstance(row, dict) or not row.get('client_ref') for row in rejected_rows):
            return delivered_decisions, 'invalid_report', rejected_count, quarantined_rows
        rejected_refs = _refs_from_reply(rejected_rows)
        reasons = {row['client_ref']: str(row.get('reason') or 'rejected')
                   for row in rejected_rows if row.get('retryable') is not True}
        drop = set()
        for row in chunk:
            ref = str(row.get('client_ref') or '')
            if ref in rejected_refs:
                continue  # 拒绝保留：本地意图仍优先，下一次继续上报，不许静默复活。
            drop.add(_op_key(row))
            delivered_decisions.add(ref)
            if row.get('server_id'):
                delivered_decisions.add(row['server_id'])
        report['reported'] += drop_outbox_ops(home, drop)
        _, quarantined = _decision_failures(home, chunk, reasons, now)
        rejected_count += len(rejected_refs)
        quarantined_rows.extend(quarantined)
    return delivered_decisions, None, rejected_count, quarantined_rows


# --------------------------------------------------------------------------- 同步


def _apply_snapshot(state, items):
    snapshot = {row.get('id'): row for row in (state.get('snapshot') or [])
                if isinstance(row, dict) and row.get('id')}
    changed_max = 0
    for item in items or []:
        if not isinstance(item, dict):
            continue
        try:
            changed_max = max(changed_max, int(item.get('rev') or 0))
        except (TypeError, ValueError):
            pass
        if item.get('state') in ('private', 'shared'):
            snapshot[item.get('id')] = item
        else:
            snapshot.pop(item.get('id'), None)
    return snapshot, changed_max


def _download(home, config, state, report, now, after_rev=None, reset_snapshot=False):
    """翻页下载，直到服务端说没有更多；失败时返回 False 且缓存不动。

    水位只推进到**实际取到的最大 rev**，不直接用响应里的服务端 ``rev``：pending 条目
    占着 rev 却不下发，若把水位推到它后面，它转为可见时会被永久跳过。
    """
    after_rev = int(state.get('last_rev') or 0) if after_rev is None else int(after_rev)
    if reset_snapshot:
        if state.get('rebuilding_schema') == CACHE_SCHEMA and isinstance(state.get('snapshot'), list):
            after_rev = int(state.get('last_rev') or 0)
        else:
            state['snapshot'] = []
            state['last_rev'] = after_rev
            state['rebuilding_schema'] = CACHE_SCHEMA
    limit = DOWNLOAD_LIMIT
    total = 0
    while True:
        # tasks=0：同步客户端只取知识；任务由 knowledge_tasks 单独领（否则会把它抢走）。
        result = _request(config, 'GET',
                          '/v1/sync?after_rev=%d&limit=%d&tasks=0' % (after_rev, limit))
        if not result.get('ok'):
            if result.get('error') == 'TimeoutError' and limit > 10:
                limit = max(10, limit // 2)
                continue
            report.update({'ok': False, 'error': result.get('error') or 'sync_failed',
                           'rev': after_rev})
            state.update({'last_error': report['error'], 'last_attempt_ms': now,
                          'last_rev': after_rev})
            write_state(home, state)
            return False
        body = result.get('body', {})
        items = body.get('items')
        if (not isinstance(items, list) or not isinstance(body.get('has_more'), bool)
                or any(not isinstance(row, dict) or not row.get('id')
                       or not isinstance(row.get('rev'), int)
                       or row.get('state') not in ('private', 'shared', 'pending', 'rejected') for row in items)):
            report.update({'ok': False, 'error': 'invalid_snapshot', 'rev': after_rev})
            state.update({'last_error': report['error'], 'last_attempt_ms': now})
            write_state(home, state)
            return False
        total += len(items)
        snapshot, page_max = _apply_snapshot(state, items)
        state['snapshot'] = list(snapshot.values())
        has_more = bool(body.get('has_more'))
        if has_more:
            if page_max <= after_rev:
                # 没有推进却声称还有下一页：宁可报错，也不能跳过整页。
                report.update({'ok': False, 'error': 'pagination_stalled', 'rev': after_rev})
                state.update({'last_error': 'pagination_stalled', 'last_attempt_ms': now,
                              'last_rev': after_rev})
                write_state(home, state)
                return False
            after_rev = page_max
            state['last_rev'] = after_rev
            # 中途退出后下一轮从实际落盘的最大 rev 续读。
            write_state(home, state)
            continue
        state['last_rev'] = max(after_rev, page_max)
        if not total and not after_rev and not read_outbox(home):
            # 服务端一条都没有、本地也没有待发操作（可能全是还没下发的 pending）：
            # 没有可跳过的条目，按服务端水位记一次，避免空库时每轮都从 0 重扫。
            state['last_rev'] = max(state['last_rev'], int(body.get('rev') or 0))
        report['items'] = total
        state.pop('rebuilding_schema', None)
        return True


def _prune_forgotten(home, state):
    """服务端与本地都看不到的遗忘目标才收尾；只要还有本地条目就继续压住。"""
    forgotten = state.get('forgotten')
    if not isinstance(forgotten, dict):
        return
    visible = set()
    for item in state.get('snapshot') or []:
        if not isinstance(item, dict) or item.get('state') not in ('private', 'shared'):
            continue
        if item.get('client_ref'):
            visible.add(str(item['client_ref']))
        if item.get('id'):
            visible.add(str(item['id']))
    for row in _read_cache_rows(home):
        if row.get('client_ref'):
            visible.add(str(row['client_ref']))
        if row.get('server_id'):
            visible.add(str(row['server_id']))
    for entry in teach_log.entries(home):
        if entry.get('status') != 'active':
            continue
        client_ref, server_id = entry_refs(entry)
        if client_ref:
            visible.add(client_ref)
        if server_id:
            visible.add(server_id)
    for ref in list(forgotten):
        if ref not in visible:
            forgotten.pop(ref, None)


def sync_once(home, now_ms=None):
    """跑一轮：升级（先全量对账一次）→ 上报 → 拉取（翻页）→ 重写缓存。

    并发的另一轮同步直接跳过（非阻塞、独立文件锁），不会挡住教学，也不会互相覆盖状态。
    """
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    config = read_config(home)
    report = {'ok': True, 'enabled': bool(config['enabled']), 'reported': 0,
              'items': 0, 'rev': None, 'error': None, 'needs_verification': 0}
    if not config['enabled']:
        report['skipped'] = 'disabled'
        return report
    if not config['open_id'] or not config['label']:
        report.update({'ok': False, 'error': 'missing_identity'})
        return report
    with _sync_lock(home) as locked:
        if not locked:
            report['skipped'] = 'busy'
            return report
        return _sync_locked(home, now, config, report)


def _remember_forgotten(state, refs, now):
    forgotten = state.get('forgotten')
    if not isinstance(forgotten, dict):
        forgotten = {}
    for ref in refs:
        if ref:
            forgotten[str(ref)] = now
    state['forgotten'] = forgotten


def _sync_locked(home, now, config, report):
    state = read_state(home)

    # 上一轮失败过：60 秒内不再重试，避免每次 tick 都打日志、也避免把控制台打挂。
    last_error = state.get('last_error')
    last_attempt = int(state.get('last_attempt_ms') or 0)
    if last_error and now - last_attempt < 60_000:
        report.update({'ok': False, 'error': last_error, 'skipped': 'backoff'})
        return report

    if int(state.get('cache_schema') or 0) < CACHE_SCHEMA:
        # 第一次迁移必须先拿到服务端全量快照：旧引用可能已经上报成功，不先对账就会
        # 重新编号 → 服务端去重失效（丢包重试会建两条）或误删另一条。
        if not _download(home, config, state, report, now, after_rev=0, reset_snapshot=True):
            return report
        with teach_log._lock(home):
            _recover_intents(home, _read_cache_rows(home), state.get('forgotten') or {})
        state, _pending = upgrade_once(home, state, now, state.get('snapshot') or [])

    # A connection made from the personal workspace authorizes downloads only.
    # Keep local teaching intents intact. Explicit desk candidates have their own gate.
    if config.get('personal_pull'):
        delivered, report_error, rejected, quarantined = [], None, [], []
    else:
        delivered, report_error, rejected, quarantined = _report_outbox(home, config, report, now)
    suppressed = set(delivered)
    for row in quarantined:
        # 隔离 ≠ 解除压制：服务端条目若还在，本机也不能让它复活，等人工核实。
        if row.get('client_ref'):
            suppressed.add(str(row['client_ref']))
        if row.get('server_id'):
            suppressed.add(str(row['server_id']))
    if suppressed:
        _remember_forgotten(state, suppressed, now)
        write_state(home, state)
    failure = report_error or ('report_rejected' if rejected else None)
    if quarantined:
        report['needs_verification'] = len(read_quarantine(home))
        report['quarantined'] = len(quarantined)

    if not _download(home, config, state, report, now):
        return report

    _prune_forgotten(home, state)
    cached = rewrite_cache(home, list((state.get('snapshot') or [])),
                           forgotten=state.get('forgotten') or {})
    report['needs_verification'] = len(read_quarantine(home))
    state.update({'cached': cached, 'cache_schema': CACHE_SCHEMA})
    if failure:
        # 报告失败必须整体可见并退避：不能因为后面拉取成功就把 last_error 清掉。
        state.update({'last_error': failure, 'last_attempt_ms': now})
        report.update({'ok': False, 'error': failure,
                       'pending_reports': len(read_outbox(home))})
    else:
        state.update({'last_ok_ms': now, 'last_error': None})
    write_state(home, state)
    # Refresh only after the account snapshot and corresponding cache are both visible.
    try:
        memory.rebuild(home)
    except (OSError, sqlite3.Error) as error:
        report['index_error'] = type(error).__name__
    report.update({'rev': state.get('last_rev'), 'cached': cached})
    return report


def bootstrap(home, now_ms=None):
    """把本机现有的教材一次性灌进控制台（幂等，按原始 client_ref 去重）。"""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    config = read_config(home)
    if not config['enabled'] or config.get('personal_pull'):
        return {'ok': False, 'error': 'disabled'}
    with _sync_lock(home) as locked:
        if not locked:
            return {'ok': False, 'error': 'sync_busy'}
        state = read_state(home)
        if int(state.get('cache_schema') or 0) < CACHE_SCHEMA:
            # 与 sync 一样：迁移前先做全量对账，别让 bootstrap 成为绕过引用的侧门。
            probe = {'ok': True}
            if not _download(home, config, state, probe, now,
                             after_rev=0, reset_snapshot=True):
                return {'ok': False, 'error': probe.get('error') or 'sync_failed'}
            upgrade_once(home, state, now, state.get('snapshot') or [])
        return _bootstrap_locked(home, config, now)


def _bootstrap_locked(home, config, now):
    records = []
    for entry in teach_log.entries(home):
        if entry.get('status') != 'active':
            continue  # 已禁用/被归并的旧日志不许重新灌回服务端
        text = entry.get('text') or ''
        if not text:
            continue
        client_ref, server_id = entry_refs(entry)
        client_ref = _stable_ref_value(client_ref) or str(server_id or '')
        if not client_ref:
            for key in (entry.get('id'), entry.get('message_id')):
                if not key:
                    continue
                found = find_cached_ref(home, key)
                if found:
                    found_ref, found_server = entry_refs(dict(entry, **found))
                    client_ref = _stable_ref_value(found_ref) or str(found_server or '')
                    if client_ref:
                        break
        if not client_ref:
            client_ref = legacy_ref(entry)
        records.append({
            'client_ref': client_ref,
            'kind': entry.get('kind') or 'fact',
            'expose': entry.get('expose') or 'know',
            'name': entry.get('name') or '',
            'text': text,
            'state': 'private',
            'at_ms': int(entry.get('at_ms') or now),
        })
    if not records:
        return {'ok': True, 'sent': 0}
    # 控制台一次最多 500 条：按接口上限分批，积压超限不会整批重复失败。
    sent = 0
    accepted_total = 0
    for start in range(0, len(records), PAGE_LIMIT):
        chunk = records[start:start + PAGE_LIMIT]
        result = _request(config, 'POST', '/v1/bootstrap', {'items': chunk})
        if not result.get('ok'):
            return {'ok': False, 'error': result.get('error') or 'bootstrap_failed',
                    'sent': sent}
        sent += len(chunk)
        body = result.get('body', {})
        accepted = _refs_from_reply(body.get('accepted'))
        accepted_total += len(accepted)
        if body.get('rejected') != [] or accepted != {row['client_ref'] for row in chunk}:
            return {'ok': False, 'error': 'bootstrap_rejected', 'sent': sent,
                    'accepted': accepted_total}
    return {'ok': True, 'sent': sent, 'accepted': accepted_total}


def status(home):
    """给 ``feishu-bridge knowledge status`` 用：一眼看清同步是否在跑。"""
    config = read_config(home)
    state = read_state(home)
    pending = read_outbox(home)
    quarantine = read_quarantine(home)
    return {
        'enabled': bool(config['enabled']),
        'endpoint': endpoint(config) if config['enabled'] else None,
        'label': config['label'],
        'last_rev': state.get('last_rev'),
        'last_ok_ms': state.get('last_ok_ms'),
        'last_error': state.get('last_error'),
        'pending_reports': len(pending),
        'cached': state.get('cached'),
        # 没有可靠对应的旧操作：不发送、不丢弃，等人看到后处理。
        'needs_verification': quarantine[-50:],
    }
