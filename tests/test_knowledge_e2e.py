# -*- coding: utf-8 -*-
"""F-10 客户端侧 e2e：**KS 挂 / 401 / 403 / 503 时，claim 照常返回事件，teachings 只含本地**。

真 KS 版（真 PG + 隧道 + 白名单 + A 分享→B 命中→撤回消失）留给 I-01；这一份只钉住
"claim 的可用性与 KS 的可用性无关"——这是整个方案的地基：KS 是增强项，不是回消息的前置条件。

四种故障都用 ``tests/ks_double.py`` 注入，每个场景独立 home/Store（状态文件互不串味）。
判据每次都断言三件事：事件数与顺序不变、教材块 ``enabled`` 正确且只剩本地条目、
故障按错误矩阵落进本机状态文件（下次 claim 不再白试）。
"""
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from contextlib import redirect_stderr
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from bridge import claim, shared_teach, teach
from bridge.store import Store
from tests.ks_double import (
    DEFAULT_LABEL,
    DEFAULT_OPEN_ID,
    KSDouble,
    error_response,
    free_port,
)

NOW = 1000.0


class ClientSideE2E(unittest.TestCase):
    def setUp(self):
        self.double = KSDouble().start()
        self.addCleanup(self.double.stop)

    # -- 夹具 ---------------------------------------------------------------

    def scenario(self, *, port=None, knowledge=True, teach_entries=(('principle', '引用文件时给绝对路径'),),
                 events=(('om_1', '包装尺寸表在哪'),), reply_with=None):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        store = Store(home / 'state.sqlite3')
        self.addCleanup(store.close)
        store.register_consumer('win-main', 'other', NOW)
        (home / 'teach.json').write_text(json.dumps(
            {'schema': 1, 'enabled': True, 'chat_id': 'oc_self', 'max_entries': 200,
             'max_item_chars': 500, 'max_inject_chars': 4000}), encoding='utf-8')
        config = {'target_open_id': DEFAULT_OPEN_ID}
        if knowledge:
            config['knowledge'] = {'enabled': True,
                                   'port': self.double.port if port is None else port,
                                   'label': DEFAULT_LABEL, 'scopes': ['company']}
        (home / 'config.json').write_text(json.dumps(config), encoding='utf-8')
        for index, (kind, text) in enumerate(teach_entries):
            teach.append(home, teach.new_entry(kind, text, 'om_t%d' % index, NOW))
        with store._transaction() as db:
            for offset, (mid, text) in enumerate(events):
                db.execute("INSERT INTO inbox(id,state,received_at,chat_id,sender_id,sender_type,text) "
                           "VALUES(?,'completed',?,'oc_self',?,'user',?)", (mid, NOW + offset, DEFAULT_OPEN_ID, text))
                db.execute("""INSERT INTO events(kind,dedupe_key,payload,created_at,state,next_due)
                              VALUES('message',?,?,?,'pending',?)""",
                           ('message:' + mid,
                            json.dumps({'message_id': mid, 'chat_id': 'oc_self',
                                        'personal': True, 'sender_type': 'user', 'chat_type': 'p2p', 'sender_id': DEFAULT_OPEN_ID, 'text': text},
                                       ensure_ascii=False),
                            NOW + offset, NOW + offset))
        if reply_with is not None:
            self.double.respond_with(reply_with)
        claimed = store.claim_events('win-main', NOW, limit=50, lease_seconds=600)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            views = claim.attach_teachings(store, home, claimed, NOW)
        logs = [json.loads(line) for line in stderr.getvalue().splitlines() if line.strip()]
        return store, home, views, logs

    def assert_local_only(self, views):
        """事件都在，教材只剩本地：块 enabled=True、没有 ks: 条目、used_ids 不含远端。"""
        self.assertTrue(views)
        for view in views:
            block = view['payload']['teachings']
            self.assertTrue(block['enabled'])
            self.assertEqual([entry['text'] for entry in block['charter']
                              if not entry['id'].startswith('ks:')],
                             ['引用文件时给绝对路径'])
            self.assertFalse([entry['id'] for entry in block['charter'] + block['notes']
                              if entry['id'].startswith('ks:')])
            self.assertFalse([ident for ident in block['used_ids']
                              if ident.startswith('ks:')])

    def state(self, home):
        return shared_teach.read_state(home)

    # -- 四种故障 -----------------------------------------------------------

    def test_e2e_claim_returns_events_when_ks_down(self):
        # 用一个没人监听的端口 = 连接被拒（隧道断了就是这个表现）
        self.double.stop()
        _store, home, views, logs = self.scenario(port=free_port())
        self.assertEqual(len(views), 1)
        self.assert_local_only(views)
        self.assertEqual(logs[0]['retrieve_state'], 'degraded')
        self.assertEqual(logs[0]['degraded_reason'], 'connect')
        self.assertEqual(self.state(home)['consecutive_failures'], 1)

    def test_claim_returns_events_on_401(self):
        _store, home, views, logs = self.scenario(
            reply_with=error_response(401, 'unauthorized'))
        self.assertEqual(len(views), 1)
        self.assert_local_only(views)
        self.assertEqual(logs[0]['retrieve_state'], 'unauthorized')
        state = self.state(home)
        self.assertIsNotNone(state['unauthorized_until_ms'])
        self.assertEqual(state['last_error_code'], 'unauthorized')
        self.assertEqual(state['consecutive_failures'], 0)  # 配置问题不计熔断

    def test_claim_returns_events_on_403(self):
        _store, home, views, logs = self.scenario(
            reply_with=error_response(403, 'not_allowed'))
        self.assertEqual(len(views), 1)
        self.assert_local_only(views)
        self.assertEqual(logs[0]['retrieve_state'], 'not_allowed')
        state = self.state(home)
        self.assertIsNotNone(state['not_allowed_until_ms'])
        self.assertEqual(state['last_error_code'], 'not_allowed')

    def test_claim_returns_events_on_503(self):
        _store, home, views, logs = self.scenario(
            reply_with=error_response(503, 'unavailable'))
        self.assertEqual(len(views), 1)
        self.assert_local_only(views)
        self.assertEqual(logs[0]['retrieve_state'], 'degraded')
        self.assertEqual(logs[0]['degraded_reason'], 'unavailable')
        self.assertEqual(self.state(home)['consecutive_failures'], 1)  # 5xx 计熔断

    # -- 其余两条地基判据 ---------------------------------------------------

    def test_knowledge_disabled_keeps_old_behaviour(self):
        """没有 knowledge 段：本地教材照给、一个 socket 不开、一行 claim 日志不打。"""
        _store, _home, views, logs = self.scenario(knowledge=False)
        block = views[0]['payload']['teachings']
        self.assertTrue(block['enabled'])
        self.assertEqual([entry['text'] for entry in block['charter']],
                         ['引用文件时给绝对路径'])
        self.assertEqual(block['used_ids'], ['t-0001'])
        self.assertEqual(logs, [])  # 关闭时与旧版输出一致

    def test_local_notes_survive_ks_outage(self):
        self.double.stop()
        _store, _home, views, _logs = self.scenario(
            port=free_port(),
            teach_entries=(('principle', '引用文件时给绝对路径'),
                           ('pointer', '预算表在共享盘的 Finance/2026 目录')))
        block = views[0]['payload']['teachings']
        self.assertEqual([entry['text'] for entry in block['notes']],
                         ['预算表在共享盘的 Finance/2026 目录'])  # 本地资料照给

    def test_401_stops_remote_on_the_next_claim(self):
        self.double.respond_with(error_response(401, 'unauthorized'))
        store, home, _views, _logs = self.scenario(
            events=(('om_1', '包装尺寸表在哪'),))
        requests_before = len(self.double.requests)
        # 下一轮（新进程语义：只读盘上的状态文件）不再发 retrieve
        with store._transaction() as db:
            db.execute("INSERT INTO inbox(id,state,received_at,chat_id,sender_id,sender_type,text) "
                       "VALUES(?,'completed',?,'oc_self',?,'user',?)", ('om_2', NOW + 1, DEFAULT_OPEN_ID, '另一条问题：包装尺寸'))
            db.execute("""INSERT INTO events(kind,dedupe_key,payload,created_at,state,next_due)
                          VALUES('message',?,?,?,'pending',?)""",
                       ('message:om_2', json.dumps({'message_id': 'om_2', 'chat_id': 'oc_self',
                                                    'personal': True, 'sender_type': 'user', 'chat_type': 'p2p', 'sender_id': DEFAULT_OPEN_ID,
                                                    'text': '另一条问题：包装尺寸'}),
                        NOW + 1, NOW + 1))
        claimed = store.claim_events('win-main', NOW + 1, limit=50, lease_seconds=600)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            views = claim.attach_teachings(store, home, claimed, NOW + 1)
        logs = [json.loads(line) for line in stderr.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(views), 1)
        self.assertEqual(views[0]['payload']['teachings']['charter'][0]['text'],
                         '引用文件时给绝对路径')
        self.assertEqual(logs[0]['retrieve_state'], 'disabled')
        self.assertEqual([item for item in self.double.requests[requests_before:]
                          if item.path.startswith('/v1/retrieve')], [])


# ===========================================================================
# I-01：**真 KS** 端到端（本地 PG + 真 knowledge-server 子进程）
#
# 与上面那组"客户端侧"的分工：上面用假 KS 钉客户端行为（任何机器都能跑）；
# 这里起真服务端，钉**两端接起来才对**的那条链：A 分享 → B 命中（带 source）→
# PG 里能看到第二个 origin 的注入 → C 非白名单 403 → A 撤回后 B 不再命中 → 停 KS 后 claim 照常。
#
# 基础设施（缺就 skip，不假装通过）：
#   * PG：优先 `KS_E2E_DSN` / `TEST_DSN`；否则自动用本机 docker 容器 `ksdev-pg`
#     （`KS_E2E_CONTAINER` 可改），专用库 `ks_client_e2e` 每次会话重建；
#   * 服务端：`knowledge/bin/knowledge-server`（缺了用 go 现编），端口 `KS_E2E_PORT`（默认 18490）。
# **只用本地临时库/容器，绝不连线上 8477 或线上库。**
# ===========================================================================

REAL_KS_PORT = int(os.environ.get('KS_E2E_PORT') or 18490)
E2E_A = 'ou_e2eaaaaaaaaaaaaaaaaaaaaaaaa'
E2E_A_LABEL = 'e2e-label-a'
E2E_A_NAME = '测试甲'
E2E_B = 'ou_e2eabbbbbbbbbbbbbbbbbbbbbbbb'
E2E_B_LABEL = 'e2e-label-b'
E2E_C = 'ou_e2eacccccccccccccccccccccccc'
E2E_C_LABEL = 'e2e-label-c'
#: 目标条目的 token 必须过 KS 的 df 剪枝（丢弃 df > 0.5·N 的高频词）。库里只有 1 条时
#: 每个 token 的 df 都 = N，全部被剪 ⇒ 什么都检索不到。所以 seed 3 条（目标 + 2 条干扰）。
E2E_TARGET_TEXT = '包装尺寸表在共享盘第三层目录，尺寸以毫米为单位。'
E2E_TARGET_QUERY = '包装尺寸表在哪'
E2E_FILLERS = ('上架素材先走运营确认再给设计出图。',
               '发票抬头按合同主体填写，报销走财务系统。')


def _repo_root():
    return Path(__file__).resolve().parents[1]


def _port_is_free(port):
    """端口上**没有在听的人**才算空闲。

    不用 ``bind()`` 判：上一轮 KS 退出后端口会留 TIME_WAIT，bind 会误报"被占用"，
    而真正要防的是"已经有个 KS 在跑"——那用 connect 探一下最准。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        try:
            sock.connect(('127.0.0.1', port))
            return False
        except OSError:
            return True


def _tail(path, lines=20):
    try:
        text = Path(path).read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return '（读不到 KS 日志 %s）' % path
    return '\n'.join(text[-lines:])


def _resolve_pg():
    """返回 ``(dsn, container, database)``；没有可用 PG 返回 ``(None, None, None)``。"""
    explicit = os.environ.get('KS_E2E_DSN') or os.environ.get('TEST_DSN')
    if explicit:
        return explicit, None, None
    if not shutil.which('docker'):
        return None, None, None
    container = os.environ.get('KS_E2E_CONTAINER') or 'ksdev-pg'
    probe = subprocess.run(['docker', 'port', container, '5432/tcp'],
                           capture_output=True, text=True, timeout=20)
    if probe.returncode != 0 or not probe.stdout.strip():
        return None, None, None
    port = probe.stdout.strip().splitlines()[0].rsplit(':', 1)[-1]
    password = os.environ.get('KS_E2E_PG_PASSWORD') or 'dev'
    # 专用库名（不叫 ks_e2e）：避免和 BE 的 go test/其它车道共用同名库时互相清空
    database = os.environ.get('KS_E2E_DB') or 'ks_client_e2e'
    return ('postgres://postgres:%s@127.0.0.1:%s/%s?sslmode=disable'
            % (password, port, database)), container, database


def _psql_command(dsn, container, database):
    """返回"在这套 PG 上执行一条 SQL"的命令前缀（容器内走 docker exec）。"""
    if container:
        return ['docker', 'exec', container, 'psql', '-U', 'postgres', '-d', database, '-Atc']
    binary = shutil.which('psql')
    if not binary:
        return None
    return [binary, dsn, '-Atc']


def _reset_database(dsn, container, database):
    """每次会话重建库/清 schema：I-01 断言依赖 rev 与"库里只有这几条"。"""
    if container:
        subprocess.run(['docker', 'exec', container, 'psql', '-U', 'postgres', '-c',
                        'DROP DATABASE IF EXISTS "%s"' % database],
                       capture_output=True, text=True, timeout=60, check=True)
        subprocess.run(['docker', 'exec', container, 'psql', '-U', 'postgres', '-c',
                        'CREATE DATABASE "%s"' % database],
                       capture_output=True, text=True, timeout=60, check=True)
        return
    command = _psql_command(dsn, container, database)
    if command is None:
        return  # 没有 psql 就信任"外部库是空的"（调用方负责）
    subprocess.run(command[:-1] + ['DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;'],
                   capture_output=True, text=True, timeout=60)


def _build_server_if_needed():
    binary = _repo_root() / 'knowledge' / 'bin' / 'knowledge-server'
    if binary.is_file():
        return binary
    go = shutil.which('go') or str(Path.home() / '.local' / 'bin' / 'go')
    env = dict(os.environ, CGO_ENABLED='0')
    done = subprocess.run([go, 'build', '-o', str(binary), './cmd/knowledge-server'],
                          cwd=str(_repo_root() / 'knowledge'), env=env,
                          capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, '构建 knowledge-server 失败：\n%s' % done.stderr[-4000:]
    return binary


class RealKS(object):
    """一个跑在本地回环端口上的真 KS 子进程 + 它的 PG。"""

    def __init__(self, proc, port, dsn, container, database, log_path, workdir):
        self.proc = proc
        self.port = port
        self.dsn = dsn
        self.container = container
        self.database = database
        self.log_path = log_path
        self.workdir = workdir
        self._stopped = False

    def url(self, path='/healthz'):
        return 'http://127.0.0.1:%d%s' % (self.port, path)

    def sql(self, statement):
        """在 KS 的 PG 上跑一条 SQL，返回 TSV 行（``-Atc``）。"""
        command = _psql_command(self.dsn, self.container, self.database)
        if command is None:
            pytest.skip('本机没有 psql，无法直连 KS 的 PG 做断言')
        done = subprocess.run(command + [statement], capture_output=True, text=True, timeout=30)
        assert done.returncode == 0, 'psql 失败：\n%s' % done.stderr[-2000:]
        return [line for line in done.stdout.splitlines() if line.strip()]

    def healthz(self):
        with urllib.request.urlopen(self.url('/healthz'), timeout=5) as response:
            return json.loads(response.read().decode('utf-8'))

    def stop(self):
        if self._stopped:
            return
        self._stopped = True
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)


def _wait_health(proc, port, log_path, timeout=30.0):
    deadline = time.monotonic() + timeout
    missing = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError('KS 启动即退出（exit=%s）：\n%s'
                                 % (proc.returncode, _tail(log_path)))
        try:
            with urllib.request.urlopen('http://127.0.0.1:%d/healthz' % port,
                                        timeout=2) as response:
                payload = json.loads(response.read().decode('utf-8'))
            if payload.get('db_ok') and payload.get('api') == shared_teach.API_VERSION:
                return payload
        except (OSError, ValueError) as error:  # 还没起来：继续等
            missing = error
        time.sleep(0.2)
    raise AssertionError('KS 在 %ss 内没起来（最后错误：%s）：\n%s'
                         % (int(timeout), missing, _tail(log_path)))


@pytest.fixture(scope='session')
def real_ks():
    if not _port_is_free(REAL_KS_PORT):
        pytest.skip('I-01 端口 %d 被占用（先停掉手工起的 KS 再跑）' % REAL_KS_PORT)
    dsn, container, database = _resolve_pg()
    if dsn is None:
        pytest.skip('I-01 需要本地 PG：设置 KS_E2E_DSN/TEST_DSN，或运行 docker 容器 ksdev-pg')
    binary = _build_server_if_needed()
    _reset_database(dsn, container, database)

    workdir = Path(tempfile.mkdtemp(prefix='ks-e2e-'))
    whitelist = workdir / 'allowed-open-ids'
    whitelist.write_text(
        '%s %s %s\n%s %s 测试乙\n' % (E2E_A, E2E_A_LABEL, E2E_A_NAME, E2E_B, E2E_B_LABEL),
        encoding='utf-8')
    (workdir / 'backup').mkdir(parents=True, exist_ok=True)
    log_path = workdir / 'ks.log'
    env = dict(os.environ)
    env.update({'KS_LISTEN': '127.0.0.1:%d' % REAL_KS_PORT, 'KS_DB_DSN': dsn,
                'KS_ALLOWED_OPEN_IDS_FILE': str(whitelist),
                'KS_BACKUP_DIR': str(workdir / 'backup'),
                'KS_LOG_LEVEL': 'info', 'KS_TENANT_KEY': 'e2e-test',
                'KS_RATE_LIMIT': '200'})
    log = log_path.open('wb')
    proc = subprocess.Popen([str(binary)], env=env, stdout=log, stderr=subprocess.STDOUT)
    server = RealKS(proc, REAL_KS_PORT, dsn, container, database, log_path, workdir)
    try:
        payload = _wait_health(proc, REAL_KS_PORT, log_path)
        assert payload['norm_impl_hash'] == shared_teach.NORM_IMPL_HASH, (
            'KS 的 norm_impl_hash 与客户端常量不一致：%r vs %r（语料/二进制不同步）'
            % (payload['norm_impl_hash'], shared_teach.NORM_IMPL_HASH))
        assert payload['allowed_open_ids'] == 2
        assert payload['company_entries'] == 0
        print('\n[I-01] KS 起来了：%s（log=%s）' % (server.url(), log_path))
        yield server
    finally:
        server.stop()
        log.close()


def _e2e_home(base, open_id, label, port, *, teach_enabled=True, local_entries=()):
    home = Path(tempfile.mkdtemp(dir=str(base)))
    (home / 'config.json').write_text(json.dumps({
        'target_open_id': open_id,
        'knowledge': {'enabled': True, 'port': port, 'label': label,
                      'scopes': ['company']}}), encoding='utf-8')
    if teach_enabled:
        (home / 'teach.json').write_text(json.dumps(
            {'schema': 1, 'enabled': True, 'chat_id': 'oc_self', 'max_entries': 200,
             'max_item_chars': 500, 'max_inject_chars': 4000}), encoding='utf-8')
    for index, (kind, text) in enumerate(local_entries):
        teach.append(home, teach.new_entry(kind, text, 'om_t%d' % index, NOW))
    return home


def _claim(home, message_id, text, now=NOW):
    """模拟一次短命 claim 进程：开 Store → 领事件 → attach_teachings → 关 Store。"""
    store = Store(home / 'state.sqlite3')
    try:
        store.register_consumer('win-main', 'other', now)
        owner = json.loads((home / 'config.json').read_text())['target_open_id']
        with store._transaction() as db:
            db.execute("INSERT INTO inbox(id,state,received_at,chat_id,sender_id,sender_type,text) "
                       "VALUES(?,'completed',?,'oc_self',?,'user',?)", (message_id, now, owner, text))
            db.execute("""INSERT INTO events(kind,dedupe_key,payload,created_at,state,next_due)
                          VALUES('message',?,?,?,'pending',?)""",
                       ('message:' + message_id,
                        json.dumps({'message_id': message_id, 'chat_id': 'oc_self',
                                    'personal': True, 'sender_type': 'user', 'chat_type': 'p2p', 'sender_id': owner, 'text': text},
                                   ensure_ascii=False), now, now))
        claimed = store.claim_events('win-main', now, limit=50, lease_seconds=600)
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            views = claim.attach_teachings(store, home, claimed, now)
        logs = [json.loads(line) for line in stderr.getvalue().splitlines() if line.strip()]
        return views, logs
    finally:
        store.close()


def _ks_ids(block):
    return [entry['id'] for entry in (block.get('charter') or []) + (block.get('notes') or [])
            if isinstance(entry.get('id'), str) and entry['id'].startswith('ks:')]


def test_real_ks_full_company_share_flow(real_ks):
    """I-01 主链：分享 → 另一台机命中（含 source）→ 两个 origin 的 usage → 403 → 撤回消失 → 停 KS 仍可 claim。"""
    base = Path(tempfile.mkdtemp(prefix='ks-homes-'))
    home_a = _e2e_home(base, E2E_A, E2E_A_LABEL, real_ks.port)
    home_b = _e2e_home(base, E2E_B, E2E_B_LABEL, real_ks.port)
    home_c = _e2e_home(base, E2E_C, E2E_C_LABEL, real_ks.port)

    # ---- 1) A 分享目标条目（带来源）+ 2 条干扰条目（过 df 剪枝）----
    shared = shared_teach.share_teaching(
        home_a, kind='fact', text=E2E_TARGET_TEXT, name='包装尺寸表',
        scope='company', expose='say',
        source={'kind': 'feishu_doc', 'ref': 'doc-e2e-1', 'title': '新品上架 SOP'})
    assert shared['state'] == 'ok', shared
    assert shared['id'].startswith('k-') and shared['deduped'] is False
    assert shared['owner_name'] == E2E_A_NAME  # owner 名称来自白名单，不是客户端自报
    target_id = shared['id']
    for index, text in enumerate(E2E_FILLERS):
        filler = shared_teach.share_teaching(home_a, kind='fact', text=text,
                                             name='干扰 %d' % index, scope='company',
                                             expose='say')
        assert filler['state'] == 'ok', filler
    assert real_ks.sql("select count(*) from teaching where status='active'") == ['3']

    # ---- 2) A 自己 claim 一次（产生 origin A 的注入计量）----
    a_views, a_logs = _claim(home_a, 'om_a1', E2E_TARGET_QUERY)
    assert a_logs[0]['retrieve_state'] == 'ok', a_logs[0]
    assert 'ks:' + target_id in _ks_ids(a_views[0]['payload']['teachings'])
    assert a_logs[0]['usage_applied'] >= 1, a_logs[0]
    print('\n[I-01] A claim 日志：' + json.dumps(
        {key: a_logs[0].get(key) for key in ('retrieve_state', 'queries_n', 'remote_notes_n',
                                             'ks_prefix_n', 'usage_attempted', 'usage_applied',
                                             'usage_pending_n', 'rev')}, ensure_ascii=False))

    # ---- 3) B（另一台机）claim：payload.teachings.notes 里出现 ks: id + source ----
    b_views, b_logs = _claim(home_b, 'om_b1', E2E_TARGET_QUERY)
    block = b_views[0]['payload']['teachings']
    remote = [entry for entry in block['notes'] if entry['id'].startswith('ks:')]
    assert len(remote) == 1, block
    got = remote[0]
    assert got['id'] == 'ks:' + target_id
    assert got['scope'] == 'company'
    assert got['source'] == {'kind': 'feishu_doc', 'ref': 'doc-e2e-1',
                             'title': '新品上架 SOP'}
    assert got['text'] == '包装尺寸表在共享盘第三层目录,尺寸以毫米为单位。'
    assert got['id'] in block['used_ids']
    assert b_logs[0]['usage_applied'] >= 1, b_logs[0]
    print('[I-01] B claim 日志：' + json.dumps(
        {key: b_logs[0].get(key) for key in ('retrieve_state', 'queries_n', 'remote_notes_n',
                                             'ks_prefix_n', 'usage_attempted', 'usage_applied',
                                             'usage_pending_n', 'rev')}, ensure_ascii=False))

    # ---- 4) KS 的 teaching_usage 出现第二个 origin（两个 actor 都注入过）----
    rows = real_ks.sql("select actor_open_id, count(*) from teaching_usage "
                       "where phase='injected' group by actor_open_id order by actor_open_id")
    print('\n[I-01] teaching_usage（actor | 注入条数）：')
    for row in rows:
        print('  ' + row)
    actors = [row.split('|')[0] for row in rows]
    assert E2E_A in actors and E2E_B in actors, rows
    assert len(actors) >= 2  # 复利口径的"双向性"：两个 open_id 都产生过 injected

    # ---- 5) C 不在白名单：403 not_allowed，claim 照常返回但只剩本地 ----
    c_views, c_logs = _claim(home_c, 'om_c1', E2E_TARGET_QUERY)
    assert c_logs[0]['retrieve_state'] == 'not_allowed', c_logs[0]
    assert c_views and _ks_ids(c_views[0]['payload']['teachings']) == []
    assert c_views[0]['payload']['teachings']['enabled'] is True
    assert shared_teach.read_state(home_c)['not_allowed_until_ms'] is not None

    # ---- 6) A 撤回 → B 再 claim 不再命中（撤回即时生效）----
    revoked = shared_teach.revoke_teaching(home_a, target_id)
    assert revoked['state'] == 'ok' and revoked['revoked_at_ms'], revoked
    b2_views, b2_logs = _claim(home_b, 'om_b2', E2E_TARGET_QUERY)
    assert b2_logs[0]['retrieve_state'] == 'ok', b2_logs[0]
    assert _ks_ids(b2_views[0]['payload']['teachings']) == []
    assert real_ks.sql("select count(*) from teaching_usage t where t.teaching_id='%s'" % target_id) \
        == ['2']  # A、B 各一次注入；撤回不回溯历史

    # ---- 7) 停 KS → B 仍能 claim（教材只剩本地）----
    real_ks.stop()
    b3_views, b3_logs = _claim(home_b, 'om_b3', E2E_TARGET_QUERY)
    assert len(b3_views) == 1
    third = b3_views[0]['payload']['teachings']
    assert third['enabled'] is True
    assert _ks_ids(third) == []
    assert b3_logs[0]['retrieve_state'] == 'degraded', b3_logs[0]
