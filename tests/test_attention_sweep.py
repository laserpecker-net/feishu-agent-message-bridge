"""清账工具：把挂久了的待人工项按既有出口关掉（不手写 SQL）。"""
import importlib.util
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bridge.store import Store


def load_tool():
    spec = importlib.util.spec_from_file_location(
        'attention_sweep', ROOT / 'tools' / 'attention-sweep.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def seed(database, *, old_days=10, young_days=0.1):
    """造三类待人工项：消息、出站、dead 事件，各一新一旧。"""
    now = time.time()
    store = Store(str(database))
    try:
        for name, age in (('om_old', old_days), ('om_new', young_days)):
            store.connection.execute(
                "INSERT INTO inbox(id,state,received_at,chat_id,text,raw_json,error)"
                " VALUES (?,?,?,'oc_x','q','{}','boom')",
                (name, 'needs_attention', now - age * 86400))
        rows = []
        for index, (name, age) in enumerate((('om_old', old_days), ('om_new', young_days))):
            # outbox 的内容列不可变（触发器），所以**插入时就写成待人工 + 老时间**。
            cursor = store.connection.execute(
                # inbox_id 留空：关一条**主动消息**的 outbox 行不该连带关掉别的消息
                # （有关联时会连带关来源，那是 close_outbox 的既有语义，这里不测它）。
                "INSERT INTO outbox(inbox_id,chat_id,seq,kind,body,body_hash,uuid,created_at,"
                "state,next_due,error) VALUES (NULL,'oc_x',1,'say','s','h',?,?,'needs_attention',0,'boom')",
                ('sweep-uuid-%d' % index, now - age * 86400))
            rows.append(cursor.lastrowid)
        for index, age in enumerate((old_days, young_days)):
            store.connection.execute(
                "INSERT INTO events(kind,dedupe_key,payload,created_at,state,error)"
                " VALUES ('attention',?, '{}', ?, 'dead', 'gone')",
                ('att:%d' % index, now - age * 86400))
        store.connection.commit()
        return {'old_outbox': rows[0], 'new_outbox': rows[1]}
    finally:
        store.close()


class SweepTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.database = Path(folder.name) / 'state.sqlite3'
        self.tool = load_tool()
        self.ids = seed(self.database)

    def run_tool(self, argv):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.tool.main(['--db', str(self.database)] + argv)
        return code, out.getvalue()

    def attention(self):
        store = Store(str(self.database))
        try:
            return store.attention_items()
        finally:
            store.close()

    def test_dry_run_reports_only_and_touches_nothing(self):
        before = self.attention()
        code, out = self.run_tool(['--older-than-days', '3'])
        self.assertEqual(code, 0)
        self.assertIn('将关闭 3 条', out)
        self.assertEqual(self.attention(), before, '不加 --apply 不许改库')

    def test_apply_closes_only_the_old_items_and_keeps_the_fresh_ones(self):
        code, out = self.run_tool(['--older-than-days', '3', '--apply'])
        self.assertEqual(code, 0, out)
        remaining = self.attention()
        self.assertEqual([row['id'] for row in remaining['inbox']], ['om_new'])
        self.assertEqual([row['row_id'] for row in remaining['outbox']], [self.ids['new_outbox']])
        self.assertEqual(len(remaining['events']), 1, '新 near-dead 事件要留着')
        # 关单不伪造回复：不许新增 outbox 行
        store = Store(str(self.database))
        try:
            count = store.connection.execute('SELECT COUNT(*) FROM outbox').fetchone()[0]
        finally:
            store.close()
        self.assertEqual(count, 2, '关单只改状态，不写新行')

    def test_it_backs_up_before_writing(self):
        code, out = self.run_tool(['--apply', '--older-than-days', '3'])
        self.assertEqual(code, 0, out)
        backups = list(Path(self.database).parent.glob('state.sqlite3.sweep-*'))
        self.assertTrue(backups, '--apply 必须留一份备份')
        self.assertEqual(backups[0].stat().st_mode & 0o777, 0o600)

    def test_kind_filter_and_cap(self):
        code, out = self.run_tool(['--apply', '--older-than-days', '3',
                                   '--kind', '出站', '--cap', '1'])
        self.assertEqual(code, 0, out)
        remaining = self.attention()
        self.assertEqual(sorted(row['id'] for row in remaining['inbox']), ['om_new', 'om_old'],
                         '限定类别时不许动消息')
        self.assertEqual(len(remaining['outbox']), 1, '--cap 1 只关一条出站')

    def test_it_is_rerunnable(self):
        self.run_tool(['--apply', '--older-than-days', '3'])
        code, out = self.run_tool(['--apply', '--older-than-days', '3'])
        self.assertEqual(code, 0)
        self.assertIn('没有超过', out, '第二遍应该无事可做')

    def test_missing_database_exits_two(self):
        missing = Path(self.database).parent / 'nope.sqlite3'
        import contextlib
        import io
        with contextlib.redirect_stderr(io.StringIO()):
            code = self.tool.main(['--db', str(missing)])
        self.assertEqual(code, 2)


if __name__ == '__main__':
    unittest.main()
