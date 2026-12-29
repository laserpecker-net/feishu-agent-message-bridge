"""设备同步 回归：引用稳定、回包不覆盖并发、分页不丢页、旧数据只升级一次。

全部用本地假控制台；不连真实账号，也不睡等网络。
"""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from bridge import knowledge_sync, teach


class RepairConsole:
    """按 device.go 语义的假控制台：按 client_ref 去重、决策按 server_id 优先查找。

    - 上报项：client_ref 已存在 → 复用既有条目（created=false），不建第二条；
    - 决策：server_id 优先且不回退；未命中拒绝「找不到这条」；已是 rejected 的条目
      重放视为成功（不返回 rejected，与 Go 端处理一致）；写失败仍返回「状态不允许」，
      但条目保持 active —— 客户端绝不能把这个字符串当终态。
    - GET /v1/sync：pending 不下发，但占用 rev（用来复现 pending 间隙）。
    """

    def __init__(self):
        self.items = []
        self.rev = 0
        self.requests = []
        self.reject_decisions = False
        self.decision_rejection = '状态不允许'
        self.reject_items = False
        self.on_report = None
        self.fail_sync_at = None
        self._failed = False
        console = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, payload):
                body = json.dumps(payload, ensure_ascii=False).encode()
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                query = parse_qs(urlparse(self.path).query)
                after = int((query.get('after_rev') or ['0'])[0])
                limit = int((query.get('limit') or ['500'])[0])
                console.requests.append(('GET', self.path))
                if (console.fail_sync_at is not None and after >= console.fail_sync_at
                        and not console._failed):
                    console._failed = True
                    self._send(500, {'ok': False})
                    return
                rows = [row for row in console.items
                        if int(row.get('rev') or 0) > after
                        and row.get('state') != 'pending']
                rows.sort(key=lambda row: int(row.get('rev') or 0))
                page = rows[:limit]
                self._send(200, {'ok': True, 'rev': console.rev, 'items': page,
                                 'has_more': len(page) == limit})

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length) or b'{}')
                console.requests.append(('POST', self.path, body))
                if self.path == '/v1/report' and console.on_report:
                    callback, console.on_report = console.on_report, None
                    callback()
                accepted, rejected = [], []
                for row in body.get('items') or []:
                    if console.reject_items:
                        rejected.append({'client_ref': row.get('client_ref'),
                                         'reason': '写入失败'})
                        continue
                    existing = console.find_item(client_ref=row.get('client_ref'))
                    if existing is not None:
                        accepted.append({'client_ref': row.get('client_ref'),
                                         'id': existing['id'], 'created': False})
                        continue
                    console.rev += 1
                    stored = dict(row, id='srv-%d' % console.rev, rev=console.rev,
                                  state=row.get('state') or 'private')
                    console.items.append(stored)
                    accepted.append({'client_ref': row.get('client_ref'),
                                     'id': stored['id'], 'created': True})
                for row in body.get('decisions') or []:
                    if console.reject_decisions:
                        # 条目保持 active：这正是“状态不允许”可能是瞬时写失败的场景。
                        rejected.append({'client_ref': row.get('client_ref'),
                                         'reason': console.decision_rejection})
                        continue
                    target = console.find_item(server_id=row.get('server_id'),
                                               client_ref=row.get('client_ref'),
                                               strict_server=bool(row.get('server_id')))
                    if target is None:
                        rejected.append({'client_ref': row.get('client_ref'),
                                         'reason': '找不到这条'})
                        continue
                    if target.get('state') == 'rejected':
                        continue  # 已终态：Go 端把回包前崩溃后的重放当成功
                    console.rev += 1
                    target['state'] = 'rejected'
                    target['rev'] = console.rev
                self._send(200, {'ok': True, 'accepted': accepted,
                                 'rejected': rejected})

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def find_item(self, server_id=None, client_ref=None, strict_server=False):
        if server_id:
            for row in self.items:
                if row.get('id') == server_id:
                    return row
            if strict_server:
                return None
        if client_ref:
            for row in self.items:
                if row.get('client_ref') == client_ref:
                    return row
        return None

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def console():
    fake = RepairConsole()
    yield fake
    fake.close()


def make_home(tmp_path, console):
    (tmp_path / 'config.json').write_text(json.dumps({
        'target_open_id': 'ou_test',
        'knowledge': {'label': 'test-mac',
                      'console': {'enabled': True, 'host': '127.0.0.1',
                                  'port': console.port}},
    }), encoding='utf-8')
    return tmp_path


def cache(home):
    path = home / 'teachings.jsonl'
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()
            if line.strip()]


def item(server_id, rev, ref, text, state='private'):
    return {'id': server_id, 'rev': rev, 'kind': 'fact', 'expose': 'say', 'name': text[:8],
            'text': text, 'state': state, 'client_ref': ref, 'created_ms': rev * 1000}


# --------------------------------------------------------------------------- F06


def test_forget_uses_cached_original_ref_not_display_number(tmp_path, console):
    """删掉首条后显示编号重排，忘掉第二条仍要指向它自己的原始引用。"""
    console.items = [item('srv-1', 1, 'ref-a', '第一条'), item('srv-2', 2, 'ref-b', '第二条')]
    console.rev = 2
    home = make_home(tmp_path, console)
    knowledge_sync.sync_once(home)
    assert [row['id'] for row in cache(home)] == ['t-0001', 't-0002']

    console.items.append(item('srv-1', 3, 'ref-a', '第一条', state='rejected'))
    console.rev = 3
    knowledge_sync.sync_once(home)
    rows = cache(home)
    assert [row['id'] for row in rows] == ['t-0002'], '删除首条不应把第二条重排成 t-0001'
    assert [row['text'] for row in rows] == ['第二条']

    teach.disable(home, 't-0002')
    queued = knowledge_sync.read_outbox(home)[-1]
    assert queued['action'] == 'forget'
    assert queued['client_ref'] == 'ref-b'
    assert not str(queued['client_ref']).startswith('local:t-')


def test_entry_without_client_ref_falls_back_to_server_id(tmp_path, console):
    console.items = [item('srv-x', 1, '', '服务端只有 ID')]
    console.rev = 1
    home = make_home(tmp_path, console)
    knowledge_sync.sync_once(home)
    teach.disable(home, 't-0001')
    queued = knowledge_sync.read_outbox(home)[-1]
    assert queued['client_ref'] == 'srv-x'
    assert queued['server_id'] == 'srv-x'
    assert 'local:t-' not in json.dumps(queued)


def test_new_teaching_gets_unique_stable_ref_independent_of_display_id(tmp_path):
    home = tmp_path
    first = teach.add_from_model(home, 'fact', '第一条', 'om_1')
    teach.disable(home, first['entry']['id'])
    second = teach.add_from_model(home, 'fact', '第二条', 'om_2')
    assert first['entry']['client_ref'].startswith('local:')
    assert second['entry']['client_ref'] != first['entry']['client_ref']
    assert 't-0002' not in second['entry']['client_ref']


def test_offline_forget_wins_over_stale_snapshot_until_tombstone(tmp_path, console):
    console.items = [item('srv-1', 1, 'ref-a', '旧快照')]
    console.rev = 1
    home = make_home(tmp_path, console)
    knowledge_sync.sync_once(home)
    teach.disable(home, cache(home)[0]['id'])

    # 控制台还没推进水位（仍下发旧 active 快照）：忘掉意图必须压住它，且回执后也不复活。
    report = knowledge_sync.sync_once(home)
    assert report['ok'] is True
    assert knowledge_sync.read_outbox(home) == []
    assert cache(home) == []
    knowledge_sync.sync_once(home)
    assert cache(home) == [], '决策送达后、墓碑到达前仍不能从旧快照复活'


def test_rejected_decision_stays_pending_and_keeps_entry_hidden(tmp_path, console):
    console.items = [item('srv-1', 1, 'ref-a', '不能复活')]
    console.rev = 1
    home = make_home(tmp_path, console)
    knowledge_sync.sync_once(home)
    teach.disable(home, cache(home)[0]['id'])
    console.reject_decisions = True

    report = knowledge_sync.sync_once(home)
    assert report['ok'] is False and report['error'] == 'report_rejected'
    queued = knowledge_sync.read_outbox(home)
    assert queued and queued[-1]['action'] == 'forget', '拒绝的决策不能静默丢掉'
    assert cache(home) == [], '拒绝后旧快照也不能复活条目'


# --------------------------------------------------------------------------- F07


def test_crash_replay_of_already_forgotten_decision_is_terminal(tmp_path, console):
    """服务端已处理（条目已是 rejected）：重放不返回 rejected，客户端收尾并继续压制旧快照。"""
    console.items = [item('srv-1', 1, 'ref-a', '已经忘掉')]
    console.rev = 1
    home = make_home(tmp_path, console)
    knowledge_sync.sync_once(home)
    teach.disable(home, cache(home)[0]['id'])
    assert any(row.get('action') == 'forget' for row in knowledge_sync.read_outbox(home))
    # 服务端其实已经处理了（回包前崩溃）：条目已 rejected，重放不返回 rejected。
    console.items[0]['state'] = 'rejected'
    console.rev += 1
    report = knowledge_sync.sync_once(home)
    assert report['ok'] is True
    assert knowledge_sync.read_outbox(home) == []
    assert cache(home) == []


def test_state_not_allowed_on_active_entry_is_not_success(tmp_path, console):
    """「状态不允许」只是失败原因：条目仍 active 时必须保留决策、可见、退避、不复活。"""
    console.items = [item('srv-1', 1, 'ref-a', '还在服务端')]
    console.rev = 1
    home = make_home(tmp_path, console)
    knowledge_sync.sync_once(home)
    teach.disable(home, cache(home)[0]['id'])
    console.reject_decisions = True
    console.decision_rejection = '状态不允许'

    report = knowledge_sync.sync_once(home)
    assert report['ok'] is False and report['error'] == 'report_rejected'
    queued = knowledge_sync.read_outbox(home)
    assert queued and queued[-1]['action'] == 'forget'
    assert queued[-1]['attempts'] == 1 and queued[-1]['last_reason'] == '状态不允许'
    assert cache(home) == [], '失败期间本地忘记意图仍要压住旧快照'
    state = json.loads((home / 'knowledge-sync-state.json').read_text())
    assert state['last_error'] == 'report_rejected' and state['last_attempt_ms']
    # 60 秒内退避，不再打控制台。
    before = len(console.requests)
    assert knowledge_sync.sync_once(home)['skipped'] == 'backoff'
    assert len(console.requests) == before


def test_repeated_rejection_quarantines_visible_and_still_suppresses(tmp_path, console):
    """连续失败到上限后进隔离区（可见、不无限重试），本地条目仍保持隐藏。"""
    console.items = [item('srv-1', 1, 'ref-a', '一直拒绝')]
    console.rev = 1
    home = make_home(tmp_path, console)
    knowledge_sync.sync_once(home)
    teach.disable(home, cache(home)[0]['id'])
    console.reject_decisions = True
    now = int(time.time() * 1000) + 10_000
    for attempt in range(knowledge_sync.DECISION_MAX_ATTEMPTS):
        report = knowledge_sync.sync_once(home, now_ms=now + attempt * 61_000)
        if attempt < knowledge_sync.DECISION_MAX_ATTEMPTS - 1:
            assert report['ok'] is False, '失败必须可见，不能当成功'
    assert knowledge_sync.read_outbox(home) == [], '超限后移出 outbox，不能无限重试'
    status = knowledge_sync.status(home)
    assert any(row['reason'] == 'repeated_rejection'
               for row in status['needs_verification'])
    assert cache(home) == [], '隔离不等于解除压制：服务端仍 active 也不能复活'



def test_report_ack_keeps_teaching_added_while_request_in_flight(tmp_path, console):
    home = make_home(tmp_path, console)
    first = teach.add_from_model(home, 'fact', '第一条', 'om_1')

    def teach_during_report():
        teach.add_from_model(home, 'fact', '上报途中新教的', 'om_2')

    console.on_report = teach_during_report
    report = knowledge_sync.sync_once(home)
    assert report['reported'] == 1
    remaining = knowledge_sync.read_outbox(home)
    assert len(remaining) == 1
    assert remaining[0]['text'] == '上报途中新教的'
    assert {row['text'] for row in cache(home)} >= {'第一条', '上报途中新教的'}

    console.on_report = None
    knowledge_sync.sync_once(home)
    assert knowledge_sync.read_outbox(home) == []
    assert first['entry']['text'] == '第一条'
    assert any(row['text'] == '上报途中新教的' for row in cache(home))


def test_report_batches_above_500_without_losing_tracking(tmp_path, console):
    home = make_home(tmp_path, console)
    for index in range(501):
        teach.add_from_model(home, 'fact', '积压 %d' % index, 'om_%d' % index)
    assert len(knowledge_sync.read_outbox(home)) == 501
    report = knowledge_sync.sync_once(home)
    posts = [row for row in console.requests if row[0] == 'POST']
    assert [len(row[2]['items']) for row in posts if 'items' in row[2]] == [500, 1]
    assert report['reported'] == 501
    assert knowledge_sync.read_outbox(home) == []


def test_rejected_item_is_kept_for_retry_not_counted_as_delivered(tmp_path, console):
    home = make_home(tmp_path, console)
    teach.add_from_model(home, 'fact', '会被局部拒绝', 'om_1')
    console.reject_items = True
    rejected = knowledge_sync.sync_once(home)
    assert rejected['ok'] is False and rejected['error'] == 'report_rejected'
    assert knowledge_sync.read_outbox(home), '局部拒绝不能当成功删掉'
    console.reject_items = False
    report = knowledge_sync.sync_once(home, now_ms=int(time.time() * 1000) + 61_000)
    assert report['reported'] == 1
    assert knowledge_sync.read_outbox(home) == []


# --------------------------------------------------------------------------- F08


@pytest.mark.parametrize('count', [499, 500, 501, 1001])
def test_download_paginates_every_page(tmp_path, console, count):
    console.items = [item('srv-%d' % index, index, 'ref-%d' % index, '知识 %d' % index)
                     for index in range(1, count + 1)]
    console.rev = count
    home = make_home(tmp_path, console)
    report = knowledge_sync.sync_once(home)
    assert report['ok'] is True
    rows = cache(home)
    assert len(rows) == count
    assert {row['text'] for row in rows} == {'知识 %d' % index for index in range(1, count + 1)}
    state = json.loads((home / 'knowledge-sync-state.json').read_text())
    assert state['last_rev'] == count


def test_last_page_tombstone_removes_expired_item(tmp_path, console):
    console.items = [item('srv-1', 1, 'ref-1', '会失效')]
    console.items += [item('srv-%d' % index, index, 'ref-%d' % index, '知识 %d' % index)
                      for index in range(2, 501)]
    console.items.append(item('srv-1', 501, 'ref-1', '会失效', state='rejected'))
    console.rev = 501
    home = make_home(tmp_path, console)
    knowledge_sync.sync_once(home)
    texts = {row['text'] for row in cache(home)}
    assert len(texts) == 499
    assert '会失效' not in texts, '末页拒绝标记不能被忽略'


def test_midway_download_failure_resumes_from_persisted_max_rev(tmp_path, console):
    console.items = [item('srv-%d' % index, index, 'ref-%d' % index, '知识 %d' % index)
                     for index in range(1, 502)]
    console.rev = 501
    console.fail_sync_at = 500
    home = make_home(tmp_path, console)
    first = knowledge_sync.sync_once(home)
    assert first['ok'] is False
    state = json.loads((home / 'knowledge-sync-state.json').read_text())
    assert state['last_rev'] == 500, '未读完的页不能把水位推到服务端最新'
    assert cache(home) == [], '下载失败时缓存原样不动'

    console.fail_sync_at = None
    console.requests.clear()
    second = knowledge_sync.sync_once(home, now_ms=int(state.get('last_attempt_ms') or 0) + 61000)
    assert second['ok'] is True
    assert 'after_rev=500&' in console.requests[0][1]
    assert len(cache(home)) == 501
    state = json.loads((home / 'knowledge-sync-state.json').read_text())
    assert state['last_rev'] == 501


def test_slow_snapshot_retries_same_cursor_with_smaller_pages(tmp_path, console, monkeypatch):
    home = make_home(tmp_path, console)
    console.items = [item('srv-%d' % n, n, 'ref-%d' % n, '知识 %d' % n) for n in range(1, 79)]
    console.rev = 78
    request = knowledge_sync._request
    seen = []

    def slow(config, method, path, body=None):
        params = parse_qs(urlparse(path).query)
        cursor, size = (int(params[k][0]) for k in ('after_rev', 'limit'))
        seen.append((cursor, size))
        if cursor == 50 and size > 25:
            return {'ok': False, 'error': 'TimeoutError'}
        return request(config, method, path, body)

    monkeypatch.setattr(knowledge_sync, '_request', slow)
    assert knowledge_sync.sync_once(home)['ok']
    assert seen[:4] == [(0, 50), (50, 50), (50, 25), (75, 25)]
    assert len(cache(home)) == 78
    assert 'rebuilding_schema' not in knowledge_sync.read_state(home)




# --------------------------------------------------------------------------- 旧数据迁移/对账


def test_upgrade_keeps_legacy_outbox_ref_when_it_may_already_be_sent(tmp_path):
    """旧的 outbox add 引用可能已经上报成功：对不上远端也必须原样保留，绝不重新编号。"""
    home = tmp_path
    (home / 'teachings.jsonl').write_text(json.dumps({
        'v': 1, 'op': 'add', 'id': 't-0001', 'kind': 'fact', 'expose': 'say',
        'text': '旧条目', 'name': '旧', 'at_ms': 1000, 'message_id': 'om_1',
    }, ensure_ascii=False) + '\n', encoding='utf-8')
    knowledge_sync.write_outbox(home, [
        {'client_ref': 'local:t-0001', 'kind': 'fact', 'expose': 'say', 'name': '旧',
         'text': '旧条目', 'state': 'private', 'at_ms': 1000},
        {'client_ref': 'local:t-0001', 'action': 'forget'},
    ])
    state = {}
    knowledge_sync.upgrade_once(home, state, 1000, remote_items=[])
    queued = knowledge_sync.read_outbox(home)
    assert [row['client_ref'] for row in queued] == ['local:t-0001', 'local:t-0001'], \
        'add 与决策必须保持同一个旧引用，重新编号会让服务端去重/删除都失效'


def test_upgrade_does_not_duplicate_already_accepted_legacy_add(tmp_path, console):
    """服务端已有同 client_ref 的条目（旧回包丢失）：升级对账后不再重发第二条。"""
    console.items = [item('srv-1', 1, 'local:t-0001', '回包丢失的条目')]
    console.rev = 1
    home = make_home(tmp_path, console)
    (home / 'teachings.jsonl').write_text(json.dumps({
        'v': 1, 'op': 'add', 'id': 't-0001', 'kind': 'fact', 'expose': 'say',
        'text': '回包丢失的条目', 'name': '丢', 'at_ms': 1000, 'message_id': 'om_1',
    }, ensure_ascii=False) + '\n', encoding='utf-8')
    knowledge_sync.write_outbox(home, [
        {'client_ref': 'local:t-0001', 'kind': 'fact', 'expose': 'say', 'name': '丢',
         'text': '回包丢失的条目', 'state': 'private', 'at_ms': 1000},
    ])
    report = knowledge_sync.sync_once(home)
    assert report['ok'] is True
    assert len(console.items) == 1, '对账命中后不能再建第二条'
    assert knowledge_sync.read_outbox(home) == []
    rows = cache(home)
    assert len(rows) == 1 and rows[0]['server_id'] == 'srv-1'


def test_pre_upgrade_forget_matches_first_upload_and_converges(tmp_path, console):
    """升级前忘记：add 与 forget 用同一旧引用，首次上报建一条后立刻忘掉，不复活、不重复。"""
    home = make_home(tmp_path, console)
    (home / 'teachings.jsonl').write_text(json.dumps({
        'v': 1, 'op': 'add', 'id': 't-0001', 'kind': 'fact', 'expose': 'say',
        'text': '离线教了又忘', 'name': '忘', 'at_ms': 1000, 'message_id': 'om_1',
    }, ensure_ascii=False) + '\n', encoding='utf-8')
    knowledge_sync.write_outbox(home, [
        {'client_ref': 'local:t-0001', 'kind': 'fact', 'expose': 'say', 'name': '忘',
         'text': '离线教了又忘', 'state': 'private', 'at_ms': 1000},
    ])
    teach.disable(home, 't-0001')  # 首次同步之前忘记
    queued = knowledge_sync.read_outbox(home)
    assert [row['client_ref'] for row in queued if row.get('action')] == ['local:t-0001']

    report = knowledge_sync.sync_once(home)
    assert report['ok'] is True
    assert len(console.items) == 1, '不能出现“忘掉后又在服务端建了第二条”'
    assert console.items[0]['state'] == 'rejected'
    assert knowledge_sync.read_outbox(home) == []
    assert cache(home) == []

    knowledge_sync.sync_once(home, now_ms=int(time.time() * 1000) + 61_000)
    assert len(console.items) == 1
    assert cache(home) == [], '墓碑到达后仍不能从旧快照复活'


def test_display_only_decision_without_correspondence_is_quarantined(tmp_path, console):
    """只有显示号、本地/远端都没有可靠对应：不发送、不丢弃，进需人工核实并展示。"""
    home = make_home(tmp_path, console)
    knowledge_sync.write_outbox(home, [
        {'client_ref': 'local:t-0009', 'action': 'forget'},
    ])
    report = knowledge_sync.sync_once(home)
    assert report['ok'] is True
    assert knowledge_sync.read_outbox(home) == []
    assert not [row for row in console.requests
                if row[0] == 'POST' and (row[2].get('decisions'))], '不能凭显示号发决策'
    status = knowledge_sync.status(home)
    assert any(row['ref'] == 'local:t-0009'
               and row['reason'] == 'unresolved_legacy_ref'
               for row in status['needs_verification'])


def test_disabled_old_log_is_not_reenqueued_during_upgrade(tmp_path, console):
    """已禁用的旧日志不许在迁移时重新进入上报队列。"""
    home = make_home(tmp_path, console)
    (home / 'teachings.jsonl').write_text('\n'.join(json.dumps(row, ensure_ascii=False) for row in [
        {'v': 1, 'op': 'add', 'id': 't-0001', 'kind': 'fact', 'expose': 'say',
         'text': '早就禁用', 'name': '禁', 'at_ms': 1000, 'message_id': 'om_1'},
        {'v': 1, 'op': 'disable', 'id': 't-0001', 'at_ms': 2000},
    ]) + '\n', encoding='utf-8')
    knowledge_sync.upgrade_once(home, {}, 3000, remote_items=[])
    assert knowledge_sync.read_outbox(home) == []
    assert cache(home) == []


# --------------------------------------------------------------------------- 并发 / pending 间隙


def test_concurrent_sync_round_is_skipped_without_blocking_teach(tmp_path, console):
    """第二轮同步拿不到独立锁就跳过；教学用另一把锁，不被网络或同步卡住。"""
    home = make_home(tmp_path, console)
    teach.add_from_model(home, 'fact', '第一轮会上报', 'om_1')
    started, release = threading.Event(), threading.Event()

    def hold_report():
        started.set()
        assert release.wait(5), '测试自己的回调超时'

    console.on_report = hold_report
    results = []
    worker = threading.Thread(target=lambda: results.append(knowledge_sync.sync_once(home)))
    worker.start()
    try:
        assert started.wait(5), '第一轮上报没有开始'
        report = knowledge_sync.sync_once(home)
        assert report.get('skipped') == 'busy' and report['ok'] is True
        # 同步在上报途中也不影响教学（teach.lock 没被 sync 锁占住）。
        second = teach.add_from_model(home, 'fact', '同步途中新教', 'om_2')
        assert second['duplicate'] is False
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive()
    assert results and results[0]['ok'] is True
    assert {row['text'] for row in cache(home)} >= {'第一轮会上报', '同步途中新教'}


def test_rewrite_cache_rereads_outbox_after_taking_teach_lock(tmp_path, console):
    """拿教学锁后必须重读 outbox：刚入队的忘记意图要能压住本轮快照。"""
    console.items = [item('srv-1', 1, 'ref-a', '会被忘掉')]
    console.rev = 1
    home = make_home(tmp_path, console)
    knowledge_sync.sync_once(home)
    assert [row['text'] for row in cache(home)] == ['会被忘掉']

    knowledge_sync.write_outbox(home, [{'client_ref': 'ref-a', 'action': 'forget'}])
    knowledge_sync.rewrite_cache(home, [item('srv-1', 1, 'ref-a', '会被忘掉')])
    assert cache(home) == [], 'rewrite_cache 不能继续用调用方手里的旧 pending 列表'


def test_pending_rev_is_not_skipped_when_it_becomes_visible(tmp_path, console):
    """pending 条目占 rev 但不下发：水位只到实际取到的 rev，转为可见后还能补回来。"""
    console.items = [item('srv-%d' % index, index, 'ref-%d' % index, '知识 %d' % index)
                     for index in range(1, 6)]
    console.items.append(item('srv-6', 6, 'ref-6', '晚到的知识', state='pending'))
    console.rev = 6
    home = make_home(tmp_path, console)
    report = knowledge_sync.sync_once(home)
    assert report['ok'] is True
    assert '晚到的知识' not in {row['text'] for row in cache(home)}
    state = json.loads((home / 'knowledge-sync-state.json').read_text())
    assert state['last_rev'] == 5, '不能把水位推过尚未下发的 rev'

    console.items[-1]['state'] = 'private'  # 服务端没有推进 rev，只是转为可见
    knowledge_sync.sync_once(home)
    assert '晚到的知识' in {row['text'] for row in cache(home)}
    state = json.loads((home / 'knowledge-sync-state.json').read_text())
    assert state['last_rev'] == 6


def test_new_teaching_and_disable_are_persisted_before_enqueue(tmp_path, monkeypatch):
    """教学/禁用先在自己的锁内落盘，再入上报队列（顺序可复跑）。"""
    home = tmp_path
    real_report = knowledge_sync.enqueue_report
    real_decision = knowledge_sync.enqueue_decision
    seen = []

    def checked_report(home_, record):
        if not record.get('action'):  # 决策内部也会走 enqueue_report，这里只看教学 add
            replay = teach._replay(home_)
            seen.append(('add', any(entry.get('client_ref') == record.get('client_ref')
                                    for entry in replay['entries'].values())))
        return real_report(home_, record)

    def checked_decision(home_, entry, action, now_ms=None):
        replay = teach._replay(home_)
        stored = replay['entries'].get(entry.get('id')) or {}
        seen.append(('forget', bool(stored.get('disabled'))))
        return real_decision(home_, entry, action, now_ms)

    monkeypatch.setattr(knowledge_sync, 'enqueue_report', checked_report)
    monkeypatch.setattr(knowledge_sync, 'enqueue_decision', checked_decision)
    added = teach.add_from_model(home, 'fact', '先落盘再入队', 'om_order')
    teach.disable(home, added['entry']['id'])
    assert seen == [('add', True), ('forget', True)]


def test_lost_ack_legacy_add_retries_same_ref_without_duplicate(tmp_path, console):
    """服务端已按旧引用接受但条目仍 pending（GET 不下发）、回包丢失：重试必须沿用同一引用。"""
    console.items = [item('srv-1', 1, 'local:t-0001', '回包丢失', state='pending')]
    console.rev = 1
    home = make_home(tmp_path, console)
    (home / 'teachings.jsonl').write_text(json.dumps({
        'v': 1, 'op': 'add', 'id': 't-0001', 'kind': 'fact', 'expose': 'say',
        'text': '回包丢失', 'name': '丢', 'at_ms': 1000, 'message_id': 'om_1',
    }, ensure_ascii=False) + '\n', encoding='utf-8')
    knowledge_sync.write_outbox(home, [
        {'client_ref': 'local:t-0001', 'kind': 'fact', 'expose': 'say', 'name': '丢',
         'text': '回包丢失', 'state': 'private', 'at_ms': 1000},
    ])
    report = knowledge_sync.sync_once(home)
    assert report['ok'] is True
    assert len(console.items) == 1, '沿用旧引用后服务端按 client_ref 去重，不能建第二条'
    assert knowledge_sync.read_outbox(home) == []


def test_surviving_old_log_matches_server_snapshot_by_text(tmp_path, console):
    """缓存丢过、只剩旧日志：首次全量对账按唯一文本认领服务端身份，不重复上报。"""
    console.items = [item('srv-1', 1, 'ref-a', '日志里还有')]
    console.rev = 1
    home = make_home(tmp_path, console)
    (home / 'teachings.jsonl').write_text(json.dumps({
        'v': 1, 'op': 'add', 'id': 't-0001', 'kind': 'fact', 'expose': 'say',
        'text': '日志里还有', 'name': '日', 'at_ms': 1000, 'message_id': 'om_log_only',
    }, ensure_ascii=False) + '\n', encoding='utf-8')
    report = knowledge_sync.sync_once(home)
    assert report['ok'] is True
    assert knowledge_sync.read_outbox(home) == []
    rows = cache(home)
    assert len(rows) == 1 and rows[0]['server_id'] == 'srv-1'
    assert [row for row in console.requests if row[0] == 'POST'] == []


def test_display_only_decision_cannot_target_remote_with_same_number(tmp_path, console):
    console.items = [item('srv-other', 1, 'local:t-0001', '另一台机器的记录')]
    home = make_home(tmp_path, console)
    knowledge_sync.write_outbox(home, [{'client_ref': 'local:t-0001', 'action': 'forget'}])
    assert knowledge_sync.sync_once(home)['needs_verification'] == 1
    assert console.items[0]['state'] == 'private'
    assert not [r for r in console.requests if r[0] == 'POST']


def test_retryable_and_incomplete_responses_do_not_discard_intent(tmp_path, monkeypatch):
    row = {'client_ref': 'r', 'server_id': 'srv', 'action': 'forget'}
    knowledge_sync.enqueue_report(tmp_path, row)
    body = {'ok': True, 'rejected': [dict(row, retryable=True)]}
    monkeypatch.setattr(knowledge_sync, '_request', lambda *a: {'ok': True, 'body': body})
    for i in range(knowledge_sync.DECISION_MAX_ATTEMPTS + 1):
        assert knowledge_sync._report_outbox(tmp_path, {}, {'reported': 0}, i)[2] == 1
    body.clear()
    assert knowledge_sync._report_outbox(tmp_path, {}, {'reported': 0}, 123)[1] == 'invalid_report'
    assert knowledge_sync.read_outbox(tmp_path)[0]['server_id'] == 'srv'
    assert not knowledge_sync.read_quarantine(tmp_path)


def test_accepted_duplicate_gets_server_id_for_queued_forget(tmp_path, monkeypatch):
    saved = teach.add_from_model(tmp_path, 'fact', '同一正文', 'om_source')['entry']
    teach.disable(tmp_path, saved['id'])
    calls = []

    def post(config, method, url, data):
        calls.append(data)
        return {'ok': True, 'body': {'accepted': [{'id': 'existing', 'client_ref': saved['client_ref']}],
                                     'rejected': []}}

    monkeypatch.setattr(knowledge_sync, '_request', post)
    knowledge_sync._report_outbox(tmp_path, {}, {'reported': 0}, 123)
    assert calls[1]['decisions'][0]['server_id'] == 'existing'
    assert not knowledge_sync.read_outbox(tmp_path)


def test_terminal_add_conflict_never_sends_dependent_forget(tmp_path, monkeypatch):
    saved = teach.add_from_model(tmp_path, 'fact', '引用冲突', 'om_collision')['entry']
    teach.disable(tmp_path, saved['id'])

    def post(config, method, url, data):
        assert 'decisions' not in data
        return {'ok': True, 'body': {'accepted': [], 'rejected': [
            {'client_ref': saved['client_ref'], 'reason': 'conflict', 'retryable': False}]}}

    monkeypatch.setattr(knowledge_sync, '_request', post)
    assert knowledge_sync._report_outbox(tmp_path, {}, {'reported': 0}, 100)[2] == 1
    assert not knowledge_sync.read_outbox(tmp_path)
    assert {r['action'] for r in knowledge_sync.read_quarantine(tmp_path)} == {'add', 'forget'}


def test_cache_commit_recovers_teach_and_forget_interrupted_before_enqueue(tmp_path, console, monkeypatch):
    home = make_home(tmp_path, console)
    knowledge_sync.sync_once(home)
    with monkeypatch.context() as m:
        m.setattr(teach, '_enqueue_sync', lambda *args: None)
        saved = teach.add_from_model(home, 'fact', '中断恢复', 'om_interrupt')['entry']
    knowledge_sync.sync_once(home)
    assert len(knowledge_sync.read_outbox(home)) == 1
    assert knowledge_sync.sync_once(home)['reported'] == 1
    assert teach.add_from_model(home, 'fact', '中断恢复', 'om_interrupt')['duplicate']
    with monkeypatch.context() as m:
        m.setattr(teach, '_enqueue_decision', lambda *args: None)
        teach.disable(home, saved['id'])
    knowledge_sync.sync_once(home)
    assert cache(home) == []
    assert knowledge_sync.sync_once(home)['reported'] == 1
    assert console.items[0]['state'] == 'rejected'
