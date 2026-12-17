"""清理历史任务与消息（tools/clean-history.py）的判据。

主人 2026-12-17 要求清账；这里钉住口径，防止"清理"变成误删在办任务/最近消息：
- 终态任务及子表删；open/running/blocked 保留；
- 早于窗口的 inbox/outbox/events 删；在办任务关联的消息/事件保留；
- 最近窗口内的消息保留（24h 回填会重新捞回来）；
- 删完 inbox/outbox 的 BEFORE DELETE 触发器仍在（不变量不能被清账工具弄丢）。
"""
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from bridge.store import Store

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / 'tools' / 'clean-history.py'


class CleanHistoryCases(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.db = self.home / 'state.sqlite3'
        self.store = Store(str(self.db))
        self.now = time.time()
        self.old = self.now - 2 * 86400
        self.recent = self.now - 3600

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def inbox(self, mid, received_at, state='completed', text='x'):
        self.store.connection.execute(
            "INSERT INTO inbox(id,state,received_at,chat_id,text,raw_json) VALUES (?,?,?,?,?,'{}')",
            (mid, state, received_at, 'oc_group', text))
        return mid

    def make_task(self, state, origin, needs=('local-files',)):
        task = self.store.draft_task('oc_group', '任务 ' + origin, self.old,
                                     origin_mid=origin, message_id=origin,
                                     card='做点事', needs=list(needs))
        self.store.card_no_for(task['id'])
        if state == 'done':
            self.store.approve_task(task['id'], approval_mid='om_card_' + origin,
                                    approval_kind='command', hints_text='', now=self.old)
            self.store.set_task_state(task['id'], 'done', self.old + 1)
        else:
            self.store.approve_task(task['id'], approval_mid='om_card_' + origin,
                                    approval_kind='command', hints_text='', now=self.old)
        return task

    def run_tool(self, *extra):
        result = subprocess.run(
            [sys.executable, str(TOOL), '--db', str(self.db), '--json'] + list(extra),
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_dry_run_does_not_write(self):
        old_mid = self.inbox('om_old', self.old)
        self.make_task('done', old_mid)
        report = self.run_tool()
        self.assertEqual(report['mode'], 'dry-run')
        self.assertEqual(report['delete']['delete_tasks'], 1)
        self.assertEqual(self.store.connection.execute('SELECT COUNT(*) FROM tasks').fetchone()[0], 1)
        self.assertEqual(self.store.connection.execute('SELECT COUNT(*) FROM inbox').fetchone()[0], 1)

    def test_apply_cleans_terminal_and_old_but_keeps_active_and_recent(self):
        # 在办任务：来源消息故意做旧，验证"在办关联记录不受年龄限制"
        active_mid = self.inbox('om_active', self.old, state='completed')
        active = self.make_task('running', active_mid)
        active_event = self.store.connection.execute(
            "SELECT id FROM events WHERE kind='work' AND dedupe_key LIKE ?",
            ('work:%s%%' % active['id'],)).fetchone()['id']
        # 终态任务：work 事件保持"最近"时间，但任务已终态，仍应删
        done_mid = self.inbox('om_done', self.recent)
        done = self.make_task('done', done_mid)
        done_event = self.store.connection.execute(
            "SELECT id FROM events WHERE kind='work' AND dedupe_key LIKE ?",
            ('work:%s%%' % done['id'],)).fetchone()['id']
        # 最近消息（不在办）：保留；旧消息：删
        recent_mid = self.inbox('om_recent', self.recent, state='ignored')
        old_mid = self.inbox('om_old', self.old, state='needs_attention')
        # 把在办任务的 work 事件做旧、终态任务的 work 事件做新
        self.store.connection.execute('UPDATE events SET created_at=? WHERE id=?', (self.old, active_event))
        self.store.connection.execute('UPDATE events SET created_at=? WHERE id=?', (self.recent, done_event))
        # 旧/最近各一条 message 事件；active 的旧 message 事件必须保留
        for kind, key, mid, when in (
                ('message', 'message:' + old_mid, old_mid, self.old),
                ('message', 'message:' + recent_mid, recent_mid, self.recent),
                ('message', 'message:' + active_mid, active_mid, self.old)):
            self.store.connection.execute(
                "INSERT INTO events(kind,dedupe_key,payload,created_at,state,scope) "
                "VALUES (?,?,?,?, 'done','')",
                (kind, key, json.dumps({'message_id': mid}), when))
        # outbox：旧、最近、在办旧各一条
        self.store.append_outbox(old_mid, 'say', 'old', now=self.old)
        self.store.append_outbox(recent_mid, 'say', 'recent', now=self.recent)
        self.store.append_outbox(active_mid, 'say', 'active-old', now=self.old)
        # 旧 inbox/outbox 之外，再留一条旧主动消息（inbox_id NULL）
        self.store.connection.execute(
            "INSERT INTO outbox(inbox_id,chat_id,seq,kind,body,body_hash,uuid,created_at,state) "
            "VALUES (NULL,'oc_group',1,'say','proactive','h','proactive:old',?,'sent')", (self.old,))
        before_outbox = self.store.connection.execute('SELECT COUNT(*) FROM outbox').fetchone()[0]

        report = self.run_tool('--apply', '--older-than-days', '1')
        self.assertEqual(report['mode'], 'apply')
        self.assertTrue(Path(report['backup']).is_file())
        self.assertEqual(report['active_tasks_kept'], [active['id']])

        con = self.store.connection
        self.assertEqual([row[0] for row in con.execute('SELECT id FROM tasks')], [active['id']])
        self.assertEqual([row[0] for row in con.execute('SELECT task_id FROM task_messages')],
                         [active['id']])
        self.assertEqual([row[0] for row in con.execute('SELECT message_id FROM task_messages')],
                         [active_mid])
        self.assertEqual([row[0] for row in con.execute('SELECT task_id FROM cards')], [active['id']])
        # om_done 是最近 24h 的消息：任务虽删，消息本身留在最近窗口（避免回填重复回复）
        self.assertEqual({row[0] for row in con.execute('SELECT id FROM inbox')},
                         {active_mid, recent_mid, done_mid})
        left_outbox = {row[0] for row in con.execute('SELECT inbox_id FROM outbox')}
        self.assertEqual(left_outbox, {active_mid, recent_mid},
                         '旧主动消息（inbox_id NULL）也删；在办/最近保留')
        self.assertEqual(before_outbox, 4)
        # 事件：在办 work + 在办旧 message + 最近 message 保留；终态 work、旧 message 删除
        keys = {row[0] for row in con.execute('SELECT dedupe_key FROM events')}
        self.assertIn('work:' + active['id'], keys)
        self.assertIn('message:' + active_mid, keys)
        self.assertIn('message:' + recent_mid, keys)
        self.assertNotIn('work:' + done['id'], keys)
        self.assertNotIn('message:' + old_mid, keys)
        # 触发器必须还在
        triggers = {row[0] for row in con.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'")}
        self.assertTrue({'inbox_keep_ids', 'outbox_keep_rows'} <= triggers)
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute('DELETE FROM inbox WHERE id=?', (recent_mid,))
        with self.assertRaises(sqlite3.IntegrityError):
            con.execute('DELETE FROM outbox')

    def test_apply_with_nothing_to_clean_is_idempotent(self):
        recent_mid = self.inbox('om_only', self.recent)
        self.make_task('running', recent_mid)
        first = self.run_tool('--apply', '--older-than-days', '1')
        self.assertEqual(first['after']['tasks'], 1)
        second = self.run_tool('--apply', '--older-than-days', '1')
        self.assertEqual(second['after']['tasks'], 1)
        self.assertEqual(second['after']['inbox'], 1)
        self.assertEqual(second['after']['events'], 1)


if __name__ == '__main__':
    unittest.main()
