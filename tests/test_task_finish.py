"""``feishu-bridge task finish``：把在办任务收尾（面板交付 / 干活端明确放弃）。

只认 running → done/failed；重复调用返回 changed:false；不存在的任务非零退出。
"""

import io
import json
import sys
import tempfile
import time
import unittest
import unittest.mock
from contextlib import redirect_stdout
from pathlib import Path

from bridge import cli
from bridge.store import Store


class TaskFinishCases(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        (self.home / 'config.json').write_text(json.dumps({'app_daily_reply_cap': 20}))
        self.store = Store(self.home / 'state.sqlite3')

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def running_task(self):
        task = self.store.draft_task('oc_a', '把三张表汇总成一张', 100, origin_mid='om_origin')
        result = self.store.approve_task(task['id'], approval_mid='om_dm_1',
                                         approval_kind='quoted', hints_text='做', now=101)
        self.assertTrue(result['ok'])
        return result['task']

    def run_cli(self, argv, stdin=''):
        full = ['feishu-bridge', '--home', str(self.home)] + argv
        out = io.StringIO()
        with unittest.mock.patch.object(sys, 'argv', full), \
                unittest.mock.patch('sys.stdin', io.StringIO(stdin)), \
                redirect_stdout(out):
            code = cli.main(str(self.home)) or 0
        return code, out.getvalue()

    def work_event(self):
        row = self.store.connection.execute(
            "SELECT state,error FROM events WHERE kind='work' ORDER BY id DESC LIMIT 1").fetchone()
        return dict(row) if row else None

    def test_finish_running_task_sets_done_and_keeps_note(self):
        task = self.running_task()
        code, out = self.run_cli(['task', 'finish', task['id'], '--body-file', '-'],
                                 '面板交付：产物在 panel-selftest.md')
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload['ok'])
        self.assertTrue(payload['changed'])
        self.assertEqual(payload['state'], 'done')
        after = self.store.get_task(task['id'])
        self.assertEqual(after['state'], 'done')
        self.assertIn('面板交付：产物在 panel-selftest.md',
                      [step['note'] for step in after['steps']])
        self.assertEqual(self.work_event()['state'], 'done',
                         '终态任务不能留下可领的 work 事件')

    def test_finish_blocked_task_after_human_takeover(self):
        """2026-12-17 回归：blocked（含 worker 退回给人）人工做完后 task finish 必须能结案。"""
        task = self.running_task()
        self.store.record_work_result(task['id'], state='blocked', now=102,
                                      note='卡住了', open_question='等你来')
        code, out = self.run_cli(['task', 'finish', task['id'], '--body-file', '-'], '人工做完了')
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload['changed'])
        self.assertEqual(payload['state'], 'done')
        self.assertEqual(payload['events_closed'], 1)
        self.assertEqual(self.store.get_task(task['id'])['state'], 'done')
        self.assertIsNone(self.store.get_task(task['id'])['open_question'])
        self.assertEqual(self.work_event()['state'], 'done')

    def test_finish_keep_event_leaves_ack_to_panel_report(self):
        task = self.running_task()
        code, out = self.run_cli(['task', 'finish', task['id'], '--keep-event',
                                  '--body-file', '-'], '面板交付')
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload['changed'])
        self.assertEqual(payload['events_closed'], 0)
        self.assertEqual(self.work_event()['state'], 'pending',
                         '--keep-event 给 report 的 ack 留口子')

    def test_cancel_closes_pending_work_event(self):
        task = self.running_task()
        code, out = self.run_cli(['task', 'cancel', task['id']])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['state'], 'cancelled')
        self.assertEqual(self.work_event()['state'], 'done',
                         '取消后不能还挂着可领事件')
        # 已完成的任务不能再被 cancel 翻成 cancelled
        done = self.store.draft_task('oc_a', '已完成的活', 200)
        self.store.approve_task(done['id'], approval_mid='om_d', approval_kind='command',
                                hints_text='', now=201)
        self.store.set_task_state(done['id'], 'done', 202)
        with self.assertRaises(SystemExit) as caught:
            self.run_cli(['task', 'cancel', done['id']])
        self.assertIn('已经结束', str(caught.exception))
        self.assertEqual(self.store.get_task(done['id'])['state'], 'done')

    def test_finish_can_mark_failed(self):
        task = self.running_task()
        code, out = self.run_cli(['task', 'finish', task['id'], '--state', 'failed',
                                  '--body-file', '-'], '跑不下去了')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['state'], 'failed')

    def test_finish_is_idempotent_on_finished_task(self):
        task = self.running_task()
        self.assertEqual(self.run_cli(['task', 'finish', task['id']])[0], 0)
        code, out = self.run_cli(['task', 'finish', task['id']])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload['ok'])
        self.assertFalse(payload['changed'])
        self.assertEqual(payload['reason'], 'not-running')

    def test_terminal_note_is_saved_once_on_replay(self):
        task = self.running_task()
        self.run_cli(['task', 'finish', task['id']])
        for _ in range(2):
            self.run_cli(['task', 'finish', task['id'], '--body-file', '-'], '补交说明')
        notes = [step.get('note') for step in self.store.get_task(task['id'])['steps']]
        self.assertEqual(notes.count('补交说明'), 1)

    def test_finish_unknown_task_exits_nonzero(self):
        with self.assertRaises(SystemExit) as caught:
            self.run_cli(['task', 'finish', 'tsk_missing'])
        self.assertIn('没有这个任务', str(caught.exception))

    # -- 产物登记（--artifacts-dir）-----------------------------------------
    def artifacts_dir(self):
        root = Path(self.temp.name) / 'space'
        (root / 'sub').mkdir(parents=True)
        (root / 'a.txt').write_text('alpha')
        (root / 'sub' / 'b.txt').write_text('beta')
        (root / '.hidden').write_text('nope')
        try:
            (root / 'link.txt').symlink_to(root / 'a.txt')
        except (OSError, NotImplementedError):
            pass
        return root

    def test_finish_records_artifacts_from_dir(self):
        task = self.running_task()
        root = self.artifacts_dir()
        code, out = self.run_cli(['task', 'finish', task['id'], '--artifacts-dir', str(root),
                                  '--body-file', '-'], '面板交付')
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload['changed'])
        self.assertEqual(payload['artifacts']['count'], 2)
        recorded = {item['path']: item for item in self.store.get_task(task['id'])['artifacts']}
        self.assertEqual(set(recorded), {'a.txt', 'sub/b.txt'},
                         '隐藏文件与符号链接都不该进产物清单')
        self.assertEqual(recorded['a.txt']['bytes'], 5)
        self.assertIn('sha256', recorded['a.txt'])

    def test_finish_rejects_missing_artifacts_dir(self):
        task = self.running_task()
        with self.assertRaises(SystemExit) as caught:
            self.run_cli(['task', 'finish', task['id'],
                          '--artifacts-dir', str(Path(self.temp.name) / 'nope')])
        self.assertIn('不是目录', str(caught.exception))
        self.assertEqual(self.store.get_task(task['id'])['state'], 'running')

    def test_storage_error_rolls_back_entire_finish(self):
        from unittest.mock import patch
        task = self.running_task()
        before = self.store.get_task(task['id'])
        with patch.object(self.store, '_close_work_events', side_effect=RuntimeError('failed')):
            with self.assertRaises(RuntimeError):
                self.store.finish_task(before, 'done', time.time(), note='note', artifacts=[{'path': 'out'}])
        self.assertEqual(before, self.store.get_task(task['id']))

    def test_finish_after_done_can_still_record_artifacts(self):
        task = self.running_task()
        self.assertEqual(self.run_cli(['task', 'finish', task['id']])[0], 0)
        root = self.artifacts_dir()
        code, out = self.run_cli(['task', 'finish', task['id'], '--artifacts-dir', str(root)])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertFalse(payload['changed'])
        self.assertEqual(payload['reason'], 'not-running')
        self.assertEqual(len(self.store.get_task(task['id'])['artifacts']), 2,
                         '已收尾的任务也允许补登产物')


if __name__ == '__main__':
    unittest.main()
