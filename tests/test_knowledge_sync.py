"""控制台同步（bridge/knowledge_sync.py）的单元测试：不连真控制台，用本地假服务。"""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from bridge import knowledge_sync, teach


class FakeConsole:
    """最小假控制台：记录请求，按预设返回。"""

    def __init__(self):
        self.requests = []
        self.sync_items = []
        self.rev = 0
        self.fail_sync = False
        self.fail_report = False
        self.accept_report = True
        console = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, payload):
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                console.requests.append(('GET', self.path))
                if console.fail_sync:
                    self._send(500, {'ok': False})
                    return
                self._send(200, {'ok': True, 'rev': console.rev, 'items': console.sync_items,
                                 'has_more': False})

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length) or b'{}')
                console.requests.append(('POST', self.path, body))
                if self.path == '/v1/report' and console.fail_report:
                    self._send(500, {'ok': False})
                    return
                accepted = [{'client_ref': row.get('client_ref'), 'id': 'srv-' + str(index)}
                            for index, row in enumerate(body.get('items') or [])]
                if not console.accept_report:
                    accepted = []
                self._send(200, {'ok': True, 'accepted': accepted, 'rejected': []})

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def console():
    fake = FakeConsole()
    yield fake
    fake.close()


def make_home(tmp_path, console, enabled=True):
    config = {
        'target_open_id': 'ou_test',
        'knowledge': {
            'label': 'test-mac',
            'console': {'enabled': enabled, 'host': '127.0.0.1', 'port': console.port},
        },
    }
    (tmp_path / 'config.json').write_text(json.dumps(config), encoding='utf-8')
    return tmp_path


def read_cache(home):
    path = home / 'teachings.jsonl'
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def test_disabled_does_nothing(tmp_path, console):
    home = make_home(tmp_path, console, enabled=False)
    report = knowledge_sync.sync_once(home)
    assert report['ok'] is True
    assert report['skipped'] == 'disabled'
    assert console.requests == []
    assert read_cache(home) == []


def test_sync_pulls_confirmed_items_into_cache(tmp_path, console):
    home = make_home(tmp_path, console)
    console.rev = 7
    console.sync_items = [
        {'id': 'srv-1', 'rev': 5, 'kind': 'fact', 'expose': 'say', 'name': '名字',
         'text': '正文一', 'state': 'private', 'client_ref': 'local:t-0001', 'created_ms': 1000},
        {'id': 'srv-2', 'rev': 6, 'kind': 'principle', 'expose': 'say', 'name': '原则',
         'text': '正文二', 'state': 'shared', 'client_ref': '', 'created_ms': 2000},
        {'id': 'srv-3', 'rev': 7, 'kind': 'fact', 'expose': 'say', 'name': '待确认',
         'text': '不该下发', 'state': 'pending', 'created_ms': 3000},
    ]
    report = knowledge_sync.sync_once(home)
    assert report['ok'] is True
    assert report['rev'] == 7
    cache = read_cache(home)
    texts = [row['text'] for row in cache]
    assert '正文一' in texts and '正文二' in texts
    assert '不该下发' not in texts
    state = json.loads((home / 'knowledge-sync-state.json').read_text())
    assert state['last_rev'] == 7


def test_rejected_tombstone_removes_item(tmp_path, console):
    home = make_home(tmp_path, console)
    console.rev = 1
    console.sync_items = [{'id': 'srv-1', 'rev': 1, 'kind': 'fact', 'expose': 'say',
                           'name': 'n', 'text': '会被忘掉', 'state': 'private', 'created_ms': 1}]
    knowledge_sync.sync_once(home)
    assert [row['text'] for row in read_cache(home)] == ['会被忘掉']
    # 同一条变成 rejected：增量里带墓碑，缓存里要消失
    console.rev = 2
    console.sync_items = [{'id': 'srv-1', 'rev': 2, 'kind': 'fact', 'expose': 'say',
                           'name': 'n', 'text': '会被忘掉', 'state': 'rejected', 'created_ms': 1}]
    knowledge_sync.sync_once(home)
    assert read_cache(home) == []


def test_teach_enqueues_and_sync_delivers(tmp_path, console):
    home = make_home(tmp_path, console)
    result = teach.add_from_model(home, 'principle', '以后先给结论', 'om_1')
    assert result['entry']['text'] == '以后先给结论'
    assert (home / 'knowledge-report.jsonl').exists()
    queued = knowledge_sync.read_outbox(home)
    assert len(queued) == 1 and queued[0]['client_ref'].startswith('local:')

    report = knowledge_sync.sync_once(home)
    assert report['reported'] == 1
    assert knowledge_sync.read_outbox(home) == []
    posts = [row for row in console.requests if row[0] == 'POST']
    assert posts and posts[0][1] == '/v1/report'


def test_forget_is_reported_as_decision(tmp_path, console):
    home = make_home(tmp_path, console)
    # 首次同步完成后再教学。仿真控制台与生产一致，上报回执和增量指向同一条目。
    assert knowledge_sync.sync_once(home)['ok']
    result = teach.add_from_model(home, 'fact', '会被忘掉的一条', 'om_f1')
    console.sync_items = [dict(result['entry'], id='srv-0', state='private', rev=1)]
    knowledge_sync.sync_once(home)
    console.requests.clear()
    teach.disable(home, result['entry']['id'])
    queued = knowledge_sync.read_outbox(home)
    assert queued and queued[-1]['action'] == 'forget'
    assert queued[-1]['server_id'] == 'srv-0'
    report = knowledge_sync.sync_once(home)
    assert report['ok'] is True
    posts = [row for row in console.requests if row[0] == 'POST']
    assert posts and posts[0][1] == '/v1/report'
    assert posts[0][2]['decisions'][0]['action'] == 'forget'
    assert knowledge_sync.read_outbox(home) == []


def test_console_down_keeps_cache_and_outbox(tmp_path, console):
    home = make_home(tmp_path, console)
    console.rev = 1
    console.sync_items = [{'id': 'srv-1', 'rev': 1, 'kind': 'fact', 'expose': 'say',
                           'name': 'n', 'text': '已有知识', 'state': 'private', 'created_ms': 1}]
    knowledge_sync.sync_once(home)
    before = read_cache(home)

    teach.add_from_model(home, 'principle', '新的原则', 'om_2')
    console.fail_sync = True
    console.fail_report = True
    report = knowledge_sync.sync_once(home)
    assert report['ok'] is False
    # 缓存里"已有的"不能丢；本地刚教的仍在本机生效（teach.py 先落盘再上报），
    # 同时它在 outbox 里等下一轮重试。
    texts = [row['text'] for row in read_cache(home)]
    assert [row['text'] for row in before] == ['已有知识']
    assert '已有知识' in texts and '新的原则' in texts
    assert len(knowledge_sync.read_outbox(home)) == 1
    state = json.loads((home / 'knowledge-sync-state.json').read_text())
    assert state['last_rev'] == 1
    assert state['last_error']


def test_bootstrap_posts_local_entries(tmp_path, console):
    home = make_home(tmp_path, console)
    teach.add_from_model(home, 'principle', '第一条', 'om_1')
    teach.add_from_model(home, 'fact', '第二条', 'om_2')
    # 清掉 outbox，模拟"只做 bootstrap"
    knowledge_sync.write_outbox(home, [])
    result = knowledge_sync.bootstrap(home)
    assert result['ok'] is True and result['sent'] == 2
    posts = [row for row in console.requests if row[0] == 'POST']
    assert posts and posts[0][1] == '/v1/bootstrap'
    refs = [row['client_ref'] for row in posts[0][2]['items']]
    assert len(set(refs)) == 2


def test_missing_identity_is_reported(tmp_path, console):
    home = make_home(tmp_path, console)
    config = json.loads((home / 'config.json').read_text())
    config['target_open_id'] = ''
    (home / 'config.json').write_text(json.dumps(config))
    report = knowledge_sync.sync_once(home)
    assert report['ok'] is False and report['error'] == 'missing_identity'


def test_status_reports_state(tmp_path, console):
    home = make_home(tmp_path, console)
    console.rev = 3
    knowledge_sync.sync_once(home)
    status = knowledge_sync.status(home)
    assert status['enabled'] is True
    assert status['last_rev'] == 3
    assert status['endpoint'].endswith(str(console.port))
