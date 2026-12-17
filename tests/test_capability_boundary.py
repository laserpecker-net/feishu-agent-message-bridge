"""能力边界（2026-12-09）：needs 决定派给 worker 还是留给人；超纲可退回。

边界规则（主人拍板）：**能力不明确 = 边界外**。所以：
- 没有 needs → scope=owner（留给人）；
- needs 里有未知标签/不在能力清单 → scope=owner；
- needs 全部在能力清单内 → scope=worker。
"""
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from bridge import store as store_module
from bridge.store import Store


class CapabilityBoundaryCases(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.store = Store(self.home / 'state.sqlite3')
        self.now = time.time()
        self.store.register_consumer('dsh-worker', 'dsh', self.now, role='worker')

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def seed(self, mid='om_origin', chat='oc_group', text='把三个 csv 汇总'):
        self.store.connection.execute(
            "INSERT INTO inbox(id,state,received_at,chat_id,text,raw_json) VALUES (?,?,?,?,?,'{}')",
            (mid, 'done', self.now, chat, text))

    def make_task(self, needs=None, origin='om_origin', title='汇总 csv'):
        self.seed(origin)
        return self.store.draft_task('oc_group', title, self.now, origin_mid=origin,
                                     message_id=origin, card='汇总那三个 csv。',
                                     needs=needs)

    def approve(self, task, capabilities=None):
        return self.store.approve_task(task['id'], approval_mid='om_card',
                                       approval_kind='command', hints_text='', now=self.now,
                                       capabilities=capabilities)

    def query(self, sql, *args):
        return [dict(row) for row in self.store.connection.execute(sql, args).fetchall()]

    # -- 路由 ---------------------------------------------------------------
    def test_no_needs_goes_to_owner(self):
        task = self.make_task()
        self.approve(task)
        events = self.query("SELECT scope FROM events WHERE kind='work'")
        self.assertEqual(events[0]['scope'], 'owner', '能力不明确必须留给人')

    def test_inside_needs_goes_to_worker(self):
        task = self.make_task(needs=['local-files', 'report'])
        self.approve(task)
        events = self.query("SELECT scope FROM events WHERE kind='work'")
        self.assertEqual(events[0]['scope'], 'worker')

    def test_unknown_or_outside_needs_goes_to_owner(self):
        task = self.make_task(needs=['external-login', 'browser'])
        self.approve(task)
        self.assertEqual(self.query("SELECT scope FROM events WHERE kind='work'")[0]['scope'],
                         'owner')
        # 未知标签同样按边界外算（未知 = 不知道 = 边界外）
        task2 = self.make_task(origin='om_origin2', needs=['magic'])
        self.approve(task2)
        scopes = {row['scope'] for row in self.query("SELECT scope FROM events WHERE kind='work'")}
        self.assertEqual(scopes, {'owner'})

    def test_mixed_known_and_unknown_needs_is_not_stripped_at_storage(self):
        """2026-12-17 回归：draft 曾把 ['docs','magic'] 存成 ['docs']，批准后误派给 worker。"""
        task = self.make_task(needs=['docs', 'magic'])
        self.assertEqual(task['needs'], ['docs', 'magic'],
                         '未知标签必须留在账本里，否则边界判断看不到它')
        self.approve(task)
        row = self.query("SELECT scope FROM events WHERE kind='work'")[0]
        self.assertEqual(row['scope'], 'owner')
        self.assertEqual(self.store.get_task(task['id'])['needs'], ['docs', 'magic'])

    def test_capabilities_override_shrinks_boundary(self):
        task = self.make_task(needs=['docs'])
        # 这台 worker 只被允许处理 tests → docs 超纲
        self.approve(task, capabilities=['tests'])
        self.assertEqual(self.query("SELECT scope FROM events WHERE kind='work'")[0]['scope'],
                         'owner')

    # -- 领取过滤 -----------------------------------------------------------
    def test_worker_cannot_claim_owner_scope(self):
        task = self.make_task(needs=['judgment'])
        self.approve(task)
        claimed = self.store.claim_events('dsh-worker', self.now, limit=5, kind='work')
        self.assertEqual(claimed, [], '边界外的活不许被自动干活端领走')
        pending = self.query("SELECT state,scope FROM events WHERE kind='work'")
        self.assertEqual(pending[0]['state'], 'pending')
        self.assertEqual(pending[0]['scope'], 'owner')

    def test_exact_claim_can_take_owner_scope(self):
        task = self.make_task(needs=['judgment'])
        self.approve(task)
        event = self.query("SELECT id FROM events WHERE kind='work'")[0]
        claimed = self.store.claim_events('dsh-worker', self.now, limit=1, kind='work',
                                          event_id=event['id'])
        self.assertEqual([row['id'] for row in claimed], [event['id']],
                         '人工精确领取是主人接手，不受边界限制')

    # -- 退回 ---------------------------------------------------------------
    def test_release_requires_self_attestation(self):
        task = self.make_task(needs=['local-files'])
        self.approve(task)
        with self.assertRaises(ValueError):
            self.store.release_to_owner(task['id'], self.now, reason='做不了')

    def test_release_returns_task_to_owner_and_records_memory(self):
        task = self.make_task(needs=['local-files'])
        self.approve(task)
        claimed = self.store.claim_events('dsh-worker', self.now, limit=1, kind='work')
        self.assertEqual(len(claimed), 1)
        result = self.store.release_to_owner(task['id'], self.now,
                                             reason='要登录 BI 查数，我没有账号',
                                             needs=['external-system'],
                                             no_actions_taken=True)
        self.assertTrue(result['released'])
        event = self.query("SELECT state,scope,error FROM events WHERE kind='work'")[0]
        self.assertEqual(event['state'], 'pending')
        self.assertEqual(event['scope'], 'owner')
        self.assertIn('beyond capability', event['error'])
        task_row = self.store.get_task(task['id'])
        self.assertEqual(task_row['state'], 'blocked')
        self.assertIn('external-system', task_row['needs'])
        self.assertIn('BI', task_row['open_question'])
        memory = (self.home / 'worker-boundary.jsonl').read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(memory), 1)
        record = json.loads(memory[0])
        self.assertIn('external-system', record['needs'])
        # 退回也要回一句（走 outbox，不绕过发送层）
        outbox = self.query("SELECT body FROM outbox WHERE uuid LIKE 'task-release:%'")
        self.assertTrue(outbox)
        self.assertIn('超出我能力', outbox[0]['body'])

    # -- 迁移 ---------------------------------------------------------------
    def test_migration_adds_needs_and_scope_on_v12_db(self):
        old = Path(self.temp.name) / 'old.sqlite3'
        db = sqlite3.connect(str(old))
        db.executescript('''
            CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, state TEXT, chat_id TEXT,
                origin_mid TEXT, steps TEXT, artifacts TEXT, hints TEXT, card TEXT,
                open_question TEXT, attempts INTEGER, created_at REAL, updated_at REAL);
            CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT,
                dedupe_key TEXT UNIQUE, payload TEXT, created_at REAL, state TEXT,
                attempts INTEGER, lease_until REAL, consumer TEXT, claim_token TEXT,
                claimed_at REAL, acked_at REAL, next_due REAL, error TEXT, used_ids TEXT);
            PRAGMA user_version=12;
        ''')
        db.commit()
        db.close()
        conn = sqlite3.connect(str(old))
        conn.row_factory = sqlite3.Row
        store_module.migrate_tasks_to_v13(conn)
        task_cols = {row['name'] for row in conn.execute('PRAGMA table_info(tasks)')}
        event_cols = {row['name'] for row in conn.execute('PRAGMA table_info(events)')}
        version = conn.execute('PRAGMA user_version').fetchone()[0]
        conn.close()
        self.assertIn('needs', task_cols)
        self.assertIn('scope', event_cols)
        self.assertEqual(version, 13)


if __name__ == '__main__':
    unittest.main()


class BoundaryRegressionCases(unittest.TestCase):
    """2026-12-09 圆桌发现的问题，逐条钉回来。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.store = Store(self.home / 'state.sqlite3')
        self.now = time.time()
        self.store.register_consumer('dsh-worker', 'dsh', self.now, role='worker')

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def seed(self, mid='om_origin'):
        self.store.connection.execute(
            "INSERT OR IGNORE INTO inbox(id,state,received_at,chat_id,text,raw_json) "
            "VALUES (?,?,?,?,?,'{}')", (mid, 'done', self.now, 'oc_group', '把三个 csv 汇总'))

    def task(self, needs=None, mid='om_origin'):
        self.seed(mid)
        return self.store.draft_task('oc_group', '汇总 csv', self.now, origin_mid=mid,
                                     message_id=mid, card='汇总那三个 csv。', needs=needs)

    def events(self, task_id):
        return [dict(row) for row in self.store.connection.execute(
            "SELECT id,state,scope,attempts,dedupe_key FROM events WHERE kind='work' "
            "AND dedupe_key LIKE ? ORDER BY id", ('work:%s%%' % task_id,)).fetchall()]

    def test_mixed_unknown_tag_is_outside_boundary(self):
        # 回归：['docs','magic'] 曾被归一化丢成 ['docs'] → 误判 worker（fail-open）
        self.assertEqual(Store.scope_for_needs(['docs', 'magic']), 'owner')
        self.assertEqual(Store.scope_for_needs(['docs']), 'worker')

    def test_redispatch_recomputes_scope_and_closes_leftovers(self):
        task = self.task(needs=None)
        self.store.approve_task(task['id'], approval_mid='om_card', approval_kind='command',
                                hints_text='', now=self.now)
        self.store.record_work_result(task['id'], state='blocked', now=self.now, note='卡住了')
        before = self.events(task['id'])
        self.assertEqual([row['scope'] for row in before], ['owner'])
        result = self.store.redispatch_blocked(task['id'], now=self.now)
        self.assertTrue(result['applied'])
        rows = self.events(task['id'])
        # 旧事件收口、新事件仍然 owner（重试不能绕过能力边界）
        self.assertEqual(rows[0]['state'], 'done')
        self.assertEqual(rows[-1]['scope'], 'owner')
        self.assertEqual(rows[-1]['state'], 'pending')

    def test_redispatch_honors_configured_capabilities(self):
        # 本机只允许 tests；local-files 的活首次按默认边界派给 worker，重派时必须落回 owner。
        task = self.task(needs=['local-files'])
        self.store.approve_task(task['id'], approval_mid='om_card', approval_kind='command',
                                hints_text='', now=self.now)
        self.assertEqual(len(self.store.claim_events('dsh-worker', self.now, limit=1,
                                                    kind='work')), 1)
        self.store.record_work_result(task['id'], state='blocked', now=self.now, note='卡住了')
        result = self.store.redispatch_blocked(task['id'], now=self.now,
                                               capabilities=['tests'])
        self.assertTrue(result['applied'])
        rows = self.events(task['id'])
        self.assertEqual(rows[-1]['scope'], 'owner',
                         '重派不能绕过 worker.capabilities 配置')

    def test_decline_closes_latest_event_after_redispatch(self):
        task = self.task(needs=None)
        self.store.approve_task(task['id'], approval_mid='om_card', approval_kind='command',
                                hints_text='', now=self.now)
        self.store.record_work_result(task['id'], state='blocked', now=self.now, note='卡住了')
        self.store.redispatch_blocked(task['id'], now=self.now)
        result = self.store.decline_task(task['id'], self.now)
        self.assertTrue(result['event_closed'])
        rows = self.events(task['id'])
        self.assertEqual(rows[-1]['state'], 'done', '拒绝必须关掉**最新**那条事件')
        self.assertEqual(rows[0]['state'], 'done', '老事件也不许被复活')

    def test_release_keeps_existing_needs_and_only_runs_on_running(self):
        task = self.task(needs=['local-files'])
        self.store.approve_task(task['id'], approval_mid='om_card', approval_kind='command',
                                hints_text='', now=self.now)
        # 先 approve 时 scope 判 worker；claim 再退回
        self.store.claim_events('dsh-worker', self.now, limit=1, kind='work')
        released = self.store.release_to_owner(task['id'], self.now, reason='要登录 BI',
                                               needs=['external-system'], no_actions_taken=True)
        self.assertTrue(released['released'])
        row = self.store.get_task(task['id'])
        self.assertIn('local-files', row['needs'], '原有 needs 不许丢')
        self.assertIn('external-system', row['needs'])
        # 已 blocked 的任务不能再 release 一次
        again = self.store.release_to_owner(task['id'], self.now, reason='再来一次',
                                           no_actions_taken=True)
        self.assertFalse(again['released'])


class MigrationBackfillCases(unittest.TestCase):
    def test_pending_work_events_become_owner_on_migration(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / 'old.sqlite3'
        db = sqlite3.connect(str(path))
        db.executescript('''
            CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, state TEXT, chat_id TEXT,
                origin_mid TEXT, steps TEXT, artifacts TEXT, hints TEXT, card TEXT,
                open_question TEXT, attempts INTEGER, created_at REAL, updated_at REAL);
            CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT,
                dedupe_key TEXT UNIQUE, payload TEXT, created_at REAL, state TEXT,
                attempts INTEGER, lease_until REAL, consumer TEXT, claim_token TEXT,
                claimed_at REAL, acked_at REAL, next_due REAL, error TEXT, used_ids TEXT);
            INSERT INTO events(kind,dedupe_key,payload,created_at,state,attempts)
                VALUES ('work','work:tsk_x','{"task_id":"tsk_x"}',1,'pending',1);
            INSERT INTO events(kind,dedupe_key,payload,created_at,state,attempts)
                VALUES ('message','m1','{}',1,'done',1);
            PRAGMA user_version=12;
        ''')
        db.commit()
        db.close()
        conn = sqlite3.connect(str(path))
        conn.row_factory = sqlite3.Row
        store_module.migrate_tasks_to_v13(conn)
        rows = {row['dedupe_key']: row['scope'] for row in conn.execute('SELECT * FROM events')}
        conn.close()
        self.assertEqual(rows['work:tsk_x'], 'owner', '遗留 pending work 必须收成 owner')


class OwnerWorkLifecycleCases(unittest.TestCase):
    """圆桌高优先级：owner 组（留给人）不是"停滞"；worker 组卡住要升级给人；panel 角色也受 scope 约束。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.store = Store(self.home / 'state.sqlite3')
        self.now = time.time()
        self.store.register_consumer('dsh-worker', 'dsh', self.now, role='worker')
        self.store.register_consumer('dsh-panel', 'dsh', self.now, role='panel')

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def seed(self, mid='om_origin'):
        self.store.connection.execute(
            "INSERT OR IGNORE INTO inbox(id,state,received_at,chat_id,text,raw_json) "
            "VALUES (?,?,?,?,?,'{}')", (mid, 'done', self.now, 'oc_group', '汇总 csv'))

    def task(self, needs, mid='om_origin'):
        self.seed(mid)
        task = self.store.draft_task('oc_group', '汇总 csv', self.now, origin_mid=mid,
                                     message_id=mid, card='汇总那三个 csv。', needs=needs)
        self.store.approve_task(task['id'], approval_mid='om_card', approval_kind='command',
                                hints_text='', now=self.now)
        return task

    def test_recover_skips_owner_work_but_recovers_worker_work(self):
        owner = self.task(needs=[])
        worker = self.task(needs=['local-files'], mid='om_origin2')
        # 只有"worker 已经领走（leased）后进程失联"才算需回收的停滞；pending 的 worker 活
        # 交给 escalate_stale_work 改成留给人。这里先领走（关掉面板宽限以便直接领）。
        claimed = self.store.claim_events('dsh-worker', self.now, limit=5, kind='work',
                                          panel_grace_seconds=0)
        self.assertEqual(len(claimed), 1, '应只领到 worker 组那条')
        stale = self.now + 7200  # 超过 1800s 宽限
        recovered = self.store.recover_tasks(stale, lease_seconds=1800)
        self.assertEqual(recovered, 1, '只有 worker 组的活该被回收')
        self.assertEqual(self.store.get_task(owner['id'])['state'],
                         'running', '留给人做的活不是停滞，不许翻回 open')
        self.assertIn(self.store.get_task(worker['id'])['state'], ('open', 'blocked'))
        rows = [dict(row) for row in self.store.connection.execute(
            "SELECT state,scope FROM events WHERE kind='work' AND dedupe_key LIKE ?",
            ('work:%s%%' % worker['id'],)).fetchall()]
        self.assertEqual(rows[0]['state'], 'done', '回收必须收口旧的 leased 事件')

    def test_pending_worker_work_is_not_recovered_but_escalated(self):
        task = self.task(needs=['local-files'])
        stale = self.now + 7200
        self.assertEqual(self.store.recover_tasks(stale, lease_seconds=1800), 0,
                         'pending 的 worker 活还没人领，不是"进程被杀"，不能翻回 open')
        self.assertEqual(self.store.get_task(task['id'])['state'], 'running')
        self.assertEqual(self.store.escalate_stale_work(stale), 1)
        row = dict(self.store.connection.execute(
            "SELECT state,scope FROM events WHERE kind='work'").fetchone())
        self.assertEqual((row['state'], row['scope']), ('pending', 'owner'))

    def test_escalate_stale_worker_work_to_owner(self):
        task = self.task(needs=['local-files'])
        # 把它做旧（模拟 worker 一直没接）
        self.store.connection.execute("UPDATE events SET created_at=? WHERE kind='work'",
                                      (self.now - 7200,))
        changed = self.store.escalate_stale_work(self.now)
        self.assertEqual(changed, 1)
        event = dict(self.store.connection.execute(
            "SELECT state,scope FROM events WHERE kind='work'").fetchone())
        self.assertEqual((event['state'], event['scope']), ('pending', 'owner'))
        outbox = [dict(row) for row in self.store.connection.execute(
            "SELECT body FROM outbox WHERE uuid LIKE 'work-stale:%'").fetchall()]
        self.assertTrue(outbox)
        self.assertIn('机器那边没接', outbox[0]['body'])
        steps = self.store.get_task(task['id'])['steps']
        self.assertTrue(any('留给人' in json.dumps(step, ensure_ascii=False) for step in steps))

    def test_panel_role_cannot_claim_owner_work(self):
        self.task(needs=[])
        self.assertEqual(self.store.claim_events('dsh-panel', self.now, kind='work'), [])
        event = self.store.connection.execute("SELECT id FROM events WHERE kind='work'").fetchone()
        self.assertEqual(len(self.store.claim_events('dsh-panel', self.now, kind='work',
                                                     event_id=event['id'])), 1,
                         '人工精确领取是主人接手，不受 scope 限制')
