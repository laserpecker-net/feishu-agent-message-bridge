"""outbox v11 → v12 迁移（产物回传的 schema 变更）。

判据能直接重跑：``python3 -m pytest tests/test_outbox_v12_migration.py -q``

为什么要单独钉：这是**不可逆**的一步（旧 release 读到 ``user_version=12`` 会拒绝启动），
而且它重写的是"已经发出去的话"的账本。三条必须成立：

1. 迁移前后**行数、状态分布、uuid 全都不变**（账本不能被改写）；
2. 新形状真的能用：``kind='file'`` 能插、``attach`` 列在、触发器/索引都回来了；
3. 失败必须**整体回滚**（``--inject-fault``），不能留下半个库。
"""
import importlib.util
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bridge.store import OUTBOX_V8_DDL, Store, _split_statements  # noqa: E402

NOW = time.time()


def load_tool():
    spec = importlib.util.spec_from_file_location(
        'migrate_outbox_v12', ROOT / 'tools' / 'migrate-outbox-v12.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_v13_tool():
    spec = importlib.util.spec_from_file_location(
        'migrate_tasks_v13', ROOT / 'tools' / 'migrate-tasks-v13.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def build_v11_database(path, rows=3, states=None):
    """造一个**真实**的 v11 库：先用当前代码建全库，再把 outbox 退回 v8 形状并写 v11。

    为什么不用手搓最小 schema：``Store`` 打开时会校验/建全套表，最小库会被"缺列"挡住，
    那测的就不是迁移而是"我搓的库像不像"。这里从真库往下退，形状最接近升级前的生产库。
    """
    store = Store(path)
    try:
        store.connection.execute(
            "INSERT INTO inbox(id,state,received_at,chat_id,text,raw_json) "
            "VALUES ('m1','reply_queued',?,'oc_x','q','{}')", (NOW,))
        store.connection.execute(
            "INSERT INTO inbox(id,state,received_at,chat_id,text,raw_json) "
            "VALUES ('m2','external_queued',?,'oc_y','q','{}')", (NOW,))
        store.connection.commit()
    finally:
        store.close()
    db = sqlite3.connect(str(path), isolation_level=None)
    try:
        db.execute('PRAGMA foreign_keys=OFF')
        db.execute('DROP TRIGGER IF EXISTS outbox_keep_rows')
        db.execute('DROP TRIGGER IF EXISTS outbox_immutable')
        db.execute('DROP INDEX IF EXISTS outbox_seq')
        db.execute('DROP INDEX IF EXISTS outbox_due')
        db.execute('ALTER TABLE outbox RENAME TO outbox_v12')
        for statement in _split_statements(OUTBOX_V8_DDL):
            db.execute(statement)
        db.execute('DROP TABLE outbox_v12')
        states = states or {}
        for index in range(rows):
            kind = 'reply' if index % 2 == 0 else 'say'
            inbox = 'm1' if index % 2 == 0 else None
            chat = 'oc_x' if inbox else 'oc_y'
            db.execute(
                'INSERT INTO outbox(inbox_id,chat_id,seq,kind,body,body_hash,uuid,'
                'created_at,state,next_due,reply_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                (inbox, chat, index + 1, kind, 'body-%d' % index, 'hash-%d' % index,
                 'uuid-%d' % index, NOW, states.get(index, 'reply_verified'),
                 NOW, 'om_x' if index == 0 else None))
        db.execute('PRAGMA user_version=11')
        db.execute('PRAGMA foreign_keys=ON')
        return {'rows': db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],
                'states': dict(db.execute('SELECT state,COUNT(*) FROM outbox GROUP BY state')),
                'uuids': sorted(row[0] for row in db.execute('SELECT uuid FROM outbox'))}
    finally:
        db.close()


def outbox_snapshot(path):
    db = sqlite3.connect(str(path))
    try:
        return {'version': db.execute('PRAGMA user_version').fetchone()[0],
                'rows': db.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],
                'states': dict(db.execute('SELECT state,COUNT(*) FROM outbox GROUP BY state')),
                'uuids': sorted(row[0] for row in db.execute('SELECT uuid FROM outbox')),
                'columns': [row[1] for row in db.execute('PRAGMA table_info(outbox)')]}
    finally:
        db.close()


class MigrationCases(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / 'state.sqlite3'
        self.tool = load_tool()

    def test_migration_preserves_the_ledger_and_enables_file_rows(self):
        before = build_v11_database(self.path)
        self.assertEqual(self.tool.main(['--db', str(self.path)]), 0)
        after = outbox_snapshot(self.path)
        self.assertEqual(after['version'], 12)
        self.assertIn('attach', after['columns'])
        self.assertEqual(after['rows'], before['rows'], '迁移不许丢行')
        self.assertEqual(after['states'], before['states'], '迁移不许改状态分布')
        self.assertEqual(after['uuids'], before['uuids'], '幂等键不许变（变了会重发）')
        # 新形状真的能用：file 行能写、attach 能读回来
        # v12 之后还要跑 v13（能力边界）：下界门禁现在也挡 v12。
        v13_tool = load_v13_tool()
        self.assertEqual(v13_tool.main(['--db', str(self.path)]), 0)
        store = Store(self.path)
        try:
            space = Path(self.folder.name) / 'work' / 'tsk_1' / 'space'
            space.mkdir(parents=True)
            artifact = space / 'report.csv'
            artifact.write_text('a,b\n')
            store.register_consumer('dsh-worker', 'dsh', NOW, role='worker')
            result = store.publish_file(
                'dsh-worker', NOW,
                {'path': str(artifact), 'name': 'report.csv', 'bytes': 4,
                 'sha256': '0' * 64},
                'file-uuid-1', chat_id='oc_y')
            self.assertTrue(result['ok'], result)
            row = store.connection.execute(
                "SELECT kind,attach FROM outbox WHERE uuid='file-uuid-1'").fetchone()
            self.assertEqual(row['kind'], 'file')
            self.assertEqual(json.loads(row['attach'])['name'], 'report.csv')
        finally:
            store.close()

    def test_fault_during_migration_rolls_back_to_v11(self):
        before = build_v11_database(self.path)
        self.assertEqual(self.tool.main(['--db', str(self.path), '--inject-fault']), 1)
        after = outbox_snapshot(self.path)
        self.assertEqual(after['version'], 11, '失败必须整体回滚')
        self.assertEqual(after['rows'], before['rows'])
        self.assertNotIn('attach', after['columns'])

    def test_already_migrated_database_is_refused(self):
        build_v11_database(self.path)
        self.assertEqual(self.tool.main(['--db', str(self.path)]), 0)
        self.assertEqual(self.tool.main(['--db', str(self.path)]), 1)

    def test_wrong_version_is_refused_with_next_step(self):
        db = sqlite3.connect(str(self.path), isolation_level=None)
        db.execute('CREATE TABLE outbox (row_id INTEGER PRIMARY KEY)')
        db.execute('PRAGMA user_version=9')
        db.close()
        self.assertEqual(self.tool.main(['--db', str(self.path)]), 1)

    def test_missing_database_exits_two(self):
        self.assertEqual(self.tool.main(['--db', str(Path(self.folder.name) / 'nope.db')]), 2)

    def test_inflight_rows_need_park_and_never_become_queued(self):
        build_v11_database(self.path, states={0: 'send_started', 1: 'verifying'})
        self.assertEqual(self.tool.main(['--db', str(self.path)]), 1, '在途行必须显式处理')
        self.assertEqual(self.tool.main(['--db', str(self.path), '--park-inflight']), 0)
        db = sqlite3.connect(str(self.path))
        try:
            states = dict(db.execute('SELECT row_id,state FROM outbox').fetchall())
        finally:
            db.close()
        self.assertEqual(states[1], 'needs_attention', '在途的行只能停成人工核对')
        self.assertEqual(states[2], 'needs_attention')
        self.assertNotIn('queued', states.values(), '绝不能退回 queued（可能重复发）')

    def test_dry_run_does_not_touch_the_database(self):
        build_v11_database(self.path)
        before = outbox_snapshot(self.path)
        self.assertEqual(self.tool.main(['--db', str(self.path), '--dry-run']), 0)
        self.assertEqual(outbox_snapshot(self.path), before)

    def test_verify_reports_a_healthy_v12_database(self):
        build_v11_database(self.path)
        self.assertEqual(self.tool.main(['--db', str(self.path)]), 0)
        checks = self.tool.verify(str(self.path))
        self.assertEqual(checks['user_version'], 12)
        self.assertTrue(checks['attach_column'])
        self.assertTrue(checks['kind_allows_file'])
        self.assertEqual(checks['integrity_check'], 'ok')
        self.assertEqual(sorted(checks['triggers']), ['outbox_immutable', 'outbox_keep_rows'])


class SchemaGateCases(unittest.TestCase):
    """v11 库（也就是**升级前的生产库**）必须被下界门禁挡住并指名迁移工具。"""

    def test_v11_database_is_refused_with_the_migration_command(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / 'state.sqlite3'
        build_v11_database(path)
        with self.assertRaises(RuntimeError) as caught:
            Store(path)
        message = str(caught.exception)
        self.assertIn('migrate-outbox-v12', message)
        self.assertIn('不能', message)  # 提醒"不能回滚到旧 release"

    def test_fresh_database_is_born_at_v12(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / 'state.sqlite3'
        store = Store(path)
        try:
            columns = [row['name'] for row in store.connection.execute('PRAGMA table_info(outbox)')]
            self.assertIn('attach', columns)
            self.assertEqual(store.connection.execute('PRAGMA user_version').fetchone()[0],
                             Store.SCHEMA_VERSION)
        finally:
            store.close()


if __name__ == '__main__':
    unittest.main()
