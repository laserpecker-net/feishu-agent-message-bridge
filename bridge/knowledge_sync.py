"""控制台同步客户端：**唯一**写 ``<home>/teachings.jsonl`` 缓存的地方（2026-12-08 起）。

三件事，按顺序做，任何一步失败都不影响另外两步：

1. **上报**：把 ``<home>/knowledge-report.jsonl`` 里还没送出去的记录（聊天里教的话）POST 给控制台；
2. **拉取**：``GET /v1/sync?after_rev=N`` 拿"已确认"的条目（``pending`` 不下发）；
3. **重写缓存**：服务端快照 ∪ 还没送出去的本地记录 → ``teachings.jsonl``（原子写，与 teach.py 共用一把锁）。

为什么 cache 只能由这里写：两个写者 + 一个合并算法，迟早会出现"本地有、服务端没有"的幽灵条目
（spec §10.2）。``teach.py`` 现在只往 outbox 追加，不再直接改缓存。

失败语义：控制台不可达时**缓存原样不动**（宁可旧，不可空）；``last_rev`` 只在拉取成功后推进。
"""
import json
import os
import shutil
import tempfile
import time
import urllib.error
import urllib.request

from . import memory, teach as teach_log

STATE_FILE = 'knowledge-sync-state.json'
OUTBOX_FILE = 'knowledge-report.jsonl'
DEFAULT_PORT = 8480
TIMEOUT_SECONDS = 10.0
PAGE_LIMIT = 500


# --------------------------------------------------------------------------- 路径与配置


def state_path(home):
    return os.path.join(str(home), STATE_FILE)


def outbox_path(home):
    return os.path.join(str(home), OUTBOX_FILE)


def read_config(home):
    """读 ``config.json`` 的 console 段；缺省 = 关闭（升级后不会突然开始同步）。"""
    try:
        with open(os.path.join(str(home), 'config.json'), 'r', encoding='utf-8') as handle:
            config = json.load(handle)
    except (OSError, ValueError):
        config = {}
    knowledge = config.get('knowledge') if isinstance(config.get('knowledge'), dict) else {}
    console = knowledge.get('console') if isinstance(knowledge.get('console'), dict) else {}
    return {
        'enabled': bool(console.get('enabled')),
        'host': str(console.get('host') or ''),
        'port': int(console.get('port') or DEFAULT_PORT),
        'label': str(knowledge.get('label') or ''),
        'open_id': str(config.get('target_open_id') or ''),
    }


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


# --------------------------------------------------------------------------- outbox


def enqueue_report(home, record):
    """把一条"需要上云"的记录追加到 outbox（只追加，发送成功才删）。"""
    line = json.dumps(record, ensure_ascii=False)
    path = outbox_path(home)
    with open(path, 'a', encoding='utf-8') as handle:
        handle.write(line + '\n')
        handle.flush()
        os.fsync(handle.fileno())
    os.chmod(path, 0o600)


def enqueue_decision(home, entry_id, action):
    """把一条本机决策（忘掉/撤回）排进同一个 outbox；上报时按 decisions 发。

    为什么必须上报：控制台是正本，本地 disable 只是缓存删一行，下一次同步就会被快照"复活"。
    """
    enqueue_report(home, {'client_ref': 'local:' + str(entry_id), 'action': action})


def read_outbox(home):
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


def write_outbox(home, records):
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
    request = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            payload = json.loads(response.read().decode('utf-8'))
        return {'ok': True, 'body': payload if isinstance(payload, dict) else {}}
    except urllib.error.HTTPError as error:
        return {'ok': False, 'status': error.code, 'error': 'http_%d' % error.code}
    except (urllib.error.URLError, OSError, ValueError) as error:
        return {'ok': False, 'error': type(error).__name__}


# --------------------------------------------------------------------------- 缓存重写


def _cache_record(item, index, pending):
    """把一条快照条目转成 teachings.jsonl 的一行（格式与 teach.py 兼容）。"""
    client_ref = item.get('client_ref') or ''
    entry = {
        'v': teach_log.SCHEMA,
        'op': 'add',
        'id': 't-%04d' % index,
        'kind': item.get('kind') or 'fact',
        'expose': item.get('expose') or 'say',
        'text': item.get('text') or '',
        'name': item.get('name') or '',
        'at_ms': int(item.get('created_ms') or item.get('updated_ms') or 0),
        'message_id': client_ref or ('srv:' + str(item.get('id') or index)),
        'rev': int(item.get('rev') or 0),
        'server_id': item.get('id') or '',
    }
    if pending:
        entry['pending_sync'] = True
    return entry


def rewrite_cache(home, items, pending):
    """服务端快照 ∪ 未上报记录 → ``teachings.jsonl``（原子写，持 teach.lock）。"""
    entries = []
    seen = set()
    for item in items:
        if item.get('state') not in ('private', 'shared'):
            continue
        text = item.get('text') or ''
        if not text:
            continue
        key = (item.get('client_ref') or '') + '|' + text
        if key in seen:
            continue
        seen.add(key)
        entries.append(_cache_record(item, len(entries) + 1, False))
    for record in pending:
        key = (record.get('client_ref') or '') + '|' + (record.get('text') or '')
        if key in seen:
            continue
        seen.add(key)
        entries.append({
            'v': teach_log.SCHEMA,
            'op': 'add',
            'id': 't-%04d' % (len(entries) + 1),
            'kind': record.get('kind') or 'fact',
            'expose': record.get('expose') or 'say',
            'text': record.get('text') or '',
            'name': record.get('name') or '',
            'at_ms': int(record.get('at_ms') or 0),
            'message_id': record.get('client_ref') or ('local:%d' % len(entries)),
            'pending_sync': True,
        })
    path = teach_log.log_path(home)
    with teach_log._lock(home):  # 与 teach.py 共用同一把锁
        handle = tempfile.NamedTemporaryFile('w', encoding='utf-8',
                                             dir=os.path.dirname(path) or '.',
                                             prefix='.teachings-', delete=False)
        try:
            for entry in entries:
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
    try:
        memory.rebuild(home)
    except Exception:  # noqa: BLE001 - 索引坏了不该影响知识本身
        pass
    return len(entries)


# --------------------------------------------------------------------------- 同步


def sync_once(home, now_ms=None):
    """跑一轮：上报 → 拉取 → 重写缓存。返回可读报告（CLI 与日志用）。"""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    config = read_config(home)
    report = {'ok': True, 'enabled': bool(config['enabled']), 'reported': 0,
              'items': 0, 'rev': None, 'error': None}
    if not config['enabled']:
        report['skipped'] = 'disabled'
        return report
    if not config['open_id'] or not config['label']:
        report.update({'ok': False, 'error': 'missing_identity'})
        return report

    state = read_state(home)
    # 上一轮失败过：60 秒内不再重试，避免每次 tick 都打日志、也避免把控制台打挂。
    last_error = state.get('last_error')
    last_attempt = int(state.get('last_attempt_ms') or 0)
    if last_error and now - last_attempt < 60_000:
        report.update({'ok': False, 'error': last_error, 'skipped': 'backoff'})
        return report

    pending = read_outbox(home)
    if pending:
        items = [row for row in pending if row.get('kind') and row.get('text')]
        decisions = [row for row in pending if row.get('action')]
        body = {}
        if items:
            body['items'] = items
        if decisions:
            body['decisions'] = decisions
        result = _request(config, 'POST', '/v1/report', body) if body else {'ok': True, 'body': {}}
        if result.get('ok'):
            accepted = result.get('body', {}).get('accepted') or []
            rejected = result.get('body', {}).get('rejected') or []
            delivered = {row.get('client_ref') for row in accepted if isinstance(row, dict)}
            delivered |= {row.get('client_ref') for row in decisions}
            failed = {row.get('client_ref') for row in rejected if isinstance(row, dict)}
            remaining = [row for row in pending
                         if row.get('client_ref') not in delivered or row.get('client_ref') in failed]
            write_outbox(home, remaining)
            report['reported'] = len(pending) - len(remaining)
            pending = remaining
        else:
            report.update({'ok': False, 'error': result.get('error') or 'report_failed'})

    after_rev = int(state.get('last_rev') or 0)
    # tasks=0：同步客户端只取知识；任务由 knowledge_tasks 单独领（否则会把它抢走）。
    result = _request(config, 'GET',
                      '/v1/sync?after_rev=%d&limit=%d&tasks=0' % (after_rev, PAGE_LIMIT))
    if not result.get('ok'):
        report.update({'ok': False, 'error': result.get('error') or 'sync_failed',
                       'rev': after_rev})
        state.update({'last_error': report['error'], 'last_attempt_ms': now})
        write_state(home, state)
        return report

    body = result.get('body', {})
    items = body.get('items') or []
    # 增量条目合并进快照：按 id 去重，rejected 从快照里删掉。
    snapshot = {row.get('id'): row for row in (state.get('snapshot') or []) if isinstance(row, dict)}
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get('state') in ('private', 'shared'):
            snapshot[item.get('id')] = item
        else:
            snapshot.pop(item.get('id'), None)
    cached = rewrite_cache(home, list(snapshot.values()), pending)
    state.update({
        'last_rev': int(body.get('rev') or after_rev),
        'snapshot': list(snapshot.values()),
        'last_ok_ms': now,
        'last_error': None,
        'cached': cached,
    })
    write_state(home, state)
    report.update({'items': len(items), 'rev': state['last_rev'], 'cached': cached})
    return report


def bootstrap(home, now_ms=None):
    """把本机现有的教材一次性灌进控制台（幂等，按 client_ref 去重）。"""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    config = read_config(home)
    if not config['enabled']:
        return {'ok': False, 'error': 'disabled'}
    records = []
    for entry in teach_log.entries(home):
        if entry.get('disabled') or entry.get('superseded'):
            continue
        text = entry.get('text') or ''
        if not text:
            continue
        records.append({
            'client_ref': 'local:' + str(entry.get('id')),
            'kind': entry.get('kind') or 'fact',
            'expose': entry.get('expose') or 'say',
            'name': entry.get('name') or '',
            'text': text,
            'state': 'private',
            'at_ms': int(entry.get('at_ms') or now),
        })
    if not records:
        return {'ok': True, 'sent': 0}
    # 分批：一次 200 条，避免顶到控制台的请求体上限。
    sent = 0
    accepted_total = 0
    for start in range(0, len(records), 200):
        chunk = records[start:start + 200]
        result = _request(config, 'POST', '/v1/bootstrap', {'items': chunk})
        if not result.get('ok'):
            return {'ok': False, 'error': result.get('error') or 'bootstrap_failed',
                    'sent': sent}
        sent += len(chunk)
        accepted_total += len(result.get('body', {}).get('accepted') or [])
    return {'ok': True, 'sent': sent, 'accepted': accepted_total}


def status(home):
    """给 ``feishu-bridge knowledge status`` 用：一眼看清同步是否在跑。"""
    config = read_config(home)
    state = read_state(home)
    pending = read_outbox(home)
    return {
        'enabled': bool(config['enabled']),
        'endpoint': endpoint(config) if config['enabled'] else None,
        'label': config['label'],
        'last_rev': state.get('last_rev'),
        'last_ok_ms': state.get('last_ok_ms'),
        'last_error': state.get('last_error'),
        'pending_reports': len(pending),
        'cached': state.get('cached'),
    }
