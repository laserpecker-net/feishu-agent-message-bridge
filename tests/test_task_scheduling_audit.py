"""2026-12-17 任务调度走查回归：恢复/升级/过期/收尾/可见性。

这些用例钉住的是“状态机组合起来”才会出的问题（单元各自都绿）：
- recover 留下旧 work 事件 → 重批后两条可领；
- worker 离线时 recover → escalate → expire 同一拍把已批准任务作废；
- 人工接手后事件 done、任务仍 running → 面板/doctor 看不见；
- 同一条来源消息重放不再叠第二张卡。
"""
import contextlib
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from bridge import approval, cli
from bridge.store import Store


class RecoveryAndExpiryCases(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.store = Store(self.home / 'state.sqlite3')
        self.now = time.time()
        self.store.register_consumer('dsh-worker', 'dsh', self.now, role='worker')
        self.store.register_consumer('dsh-manual', 'dsh', self.now, role='worker')
        self.store.connection.execute(
            "INSERT INTO inbox(id,state,received_at,chat_id,text,raw_json) VALUES "
            "('om_src','done',?,'oc_group','把表汇总','{}')", (self.now,))

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def make_task(self, needs):
        task = self.store.draft_task('oc_group', '把表汇总', self.now,
                                     origin_mid='om_src', message_id='om_src',
                                     card='把表汇总', needs=needs)
        self.store.approve_task(task['id'], approval_mid='om_card',
                                approval_kind='command', hints_text='做', now=self.now)
        return task

    def events(self, task_id):
        return [dict(row) for row in self.store.connection.execute(
            "SELECT id,state,scope,dedupe_key,attempts FROM events WHERE kind='work' "
            "AND dedupe_key LIKE ? ORDER BY id", ('work:%s%%' % task_id,)).fetchall()]

    def test_deadline_and_expiry_use_current_card_in_transaction(self):
        draft = self.store.draft_task('oc_group', 'deadline', self.now)
        end = self.now + approval.CARD_TTL_SECONDS
        decision = dict(approval_mid='om_yes', approval_kind='command', hints_text='做')
        self.assertTrue(self.store.approve_task(draft['id'], now=end, **decision)['expired'])
        self.assertTrue(self.store.reject_task(draft['id'], now=end, approval_mid='om_no')['expired'])
        self.assertTrue(self.store.approve_task(draft['id'], now=end-1, **decision)['applied'])
        self.assertIsNone(self.store.expire_card(draft, end, approval.CARD_TTL_SECONDS))
        self.assertEqual(self.store.get_task(draft['id'])['state'], 'running')

    def test_recovery_closes_old_event_and_reapproval_has_one_claimable(self):
        task = self.make_task(['local-files'])
        claimed = self.store.claim_events('dsh-worker', self.now, limit=1, kind='work')
        self.assertEqual(len(claimed), 1)
        stale = self.now + 7200
        self.assertEqual(self.store.recover_tasks(stale, lease_seconds=1800), 1)
        old = self.events(task['id'])
        self.assertEqual(old[0]['state'], 'done', '回收必须收口旧的 leased 事件')
        self.assertEqual(self.store.get_task(task['id'])['state'], 'open')

        result = self.store.approve_task(task['id'], approval_mid='om_card2',
                                         approval_kind='command', hints_text='再试',
                                         now=stale + 1)
        self.assertTrue(result['applied'])
        rows = self.events(task['id'])
        self.assertEqual(len(rows), 2)
        self.assertEqual([row['state'] for row in rows], ['done', 'pending'])
        claimable = self.store.claim_events('dsh-worker', stale + 2, limit=5, kind='work')
        self.assertEqual([row['id'] for row in claimable], [rows[-1]['id']],
                         '重批后只能有一条可领事件，旧事件不能复活')
        self.assertTrue(claimable[0]['dedupe_key'].endswith(':3'))

    def test_offline_worker_order_escalates_to_human_not_cancel(self):
        """模拟服务心跳顺序：recover → escalate → expire。已批准的活不能被当成过期卡作废。"""
        task = self.make_task(['local-files'])
        later = self.now + 1801
        self.assertEqual(self.store.recover_tasks(later, lease_seconds=1800), 0,
                         'pending 的 worker 活还没人领，不是 recover 的职责')
        self.assertEqual(self.store.escalate_stale_work(later), 1)
        self.assertEqual(approval.expire_cards(self.store, later), [])
        after = self.store.get_task(task['id'])
        self.assertEqual(after['state'], 'running',
                         '离线 worker 的已批准活应留给人，不能被 card_expired 作废')
        event = self.events(task['id'])[0]
        self.assertEqual((event['state'], event['scope']), ('pending', 'owner'))
        notes = [step.get('note') or '' for step in after['steps']]
        self.assertTrue(any('留给人' in note for note in notes))
        self.assertFalse(any('card_expired' in note for note in notes))

    def test_escalate_ignores_terminal_task_and_closes_its_event(self):
        task = self.make_task(['local-files'])
        # 模拟旧 bug/人工 cancel 留下的状态：任务 cancelled，事件仍 pending worker。
        self.store.set_task_state(task['id'], 'cancelled', self.now)
        self.assertEqual(self.store.escalate_stale_work(self.now + 7200), 0)
        event = self.events(task['id'])[0]
        self.assertEqual(event['state'], 'done', '终态任务的遗留事件不能再升级/发群消息')
        notes = [step.get('note') or '' for step in self.store.get_task(task['id'])['steps']]
        self.assertFalse(any('机器' in note and '没接' in note for note in notes))

    def test_old_panel_handoff_needs_latest_event_and_matching_approval_clock(self):
        task = self.make_task([])
        event = self.events(task['id'])[0]
        db = self.store.connection
        db.execute("UPDATE events SET state='done',consumer='dsh-manual',acked_at=? WHERE id=?",
                   (self.now + 1, event['id']))
        db.execute("UPDATE tasks SET attempts=4,approval_kind='panel' WHERE id=?", (task['id'],))
        db.execute('DROP TABLE task_takeovers')
        self.store.close()
        self.store = Store(self.home / 'state.sqlite3')
        self.assertEqual(self.store.get_task(task['id'])['human_work']['accepted_by'], 'dsh-manual')
        db = self.store.connection
        db.execute('DROP TABLE task_takeovers')
        db.execute("UPDATE tasks SET started_at=?,approved_at=? WHERE id=?",
                   (self.now + 2, self.now + 2, task['id']))
        self.store.close()
        self.store = Store(self.home / 'state.sqlite3')
        self.assertNotIn('human_work', self.store.get_task(task['id']))

    def test_old_panel_event_ack_after_upgrade_uses_same_round_match(self):
        task = self.make_task([])
        self.store.connection.execute("UPDATE tasks SET attempts=4,approval_kind='panel' WHERE id=?",
                                      (task['id'],))
        event = self.store.claim_events('dsh-manual', self.now, limit=1, kind='work',
                                        event_id=self.events(task['id'])[0]['id'])[0]
        self.assertTrue(self.store.ack_event('dsh-manual', event['id'], self.now, claim_token=event['claim_token']))
        self.assertEqual(self.store.get_task(task['id'])['human_work']['accepted_by'], 'dsh-manual')
        self.assertEqual(self.store.recover_tasks(self.now + 90000), 0)

    def test_panel_ack_of_returned_task_is_manual_until_finish(self):
        task = self.make_task(['local-files'])
        self.store.release_to_owner(task['id'], self.now, reason='需人工处理', no_actions_taken=True)
        self.store.register_consumer('panel', 'dsh', self.now, role='panel')
        event = self.store.claim_events('panel', self.now, limit=1, kind='work',
                                        event_id=self.events(task['id'])[0]['id'])[0]
        self.assertTrue(self.store.ack_event('panel', event['id'], self.now, claim_token=event['claim_token']))
        current = self.store.get_task(task['id'])
        self.assertEqual(current['human_work']['accepted_by'], 'panel')
        self.assertEqual(cli._work_backlog(self.home)['human_work']['count'], 1)
        self.store.finish_task(current, 'done', self.now + 1)
        self.assertEqual(cli._work_backlog(self.home)['human_work']['count'], 0)

    def test_doctor_sees_running_task_without_pending_work(self):
        # owner 任务 → 精确领取 → ack；任务保持 running（人已接手但未 finish），事件已 done。
        task = self.make_task([])
        event = self.store.claim_events('dsh-manual', self.now, limit=1, kind='work',
                                        event_id=self.events(task['id'])[0]['id'])
        token = event[0]['claim_token']
        self.assertTrue(self.store.ack_event('dsh-manual', event[0]['id'], self.now,
                                             claim_token=token))
        self.store.prune_expired(self.now + 900000, include_done=True)
        self.assertIsNone(self.store.get_event(event[0]['id']))
        current = self.store.get_task(task['id'])['human_work']
        self.assertEqual(current['accepted_by'], 'dsh-manual')
        self.assertEqual(self.store.recover_tasks(self.now + 90000), 0)
        self.store.close()
        backlog = cli._work_backlog(self.home)
        self.assertIsNotNone(backlog)
        self.assertEqual(backlog['orphan_running']['count'], 0)
        self.assertEqual(backlog['human_work']['count'], 1)
        checks = cli._doctor_checks({'pid': 1, 'heartbeat_age_seconds': 1.0}, {}, {}, True,
                                    home=self.home)
        line = [item for item in checks if item['name'] == 'human_work']
        self.assertEqual(len(line), 1)
        self.assertEqual(line[0]['status'], 'ok')
        self.assertIn('task finish', line[0]['detail'])
        self.store = Store(self.home / 'state.sqlite3')


class DraftDuplicateCases(unittest.TestCase):
    def test_same_origin_message_never_drafts_two_cards(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            (home / 'config.json').write_text(json.dumps(
                {'target_open_id': 'ou_owner', 'sending_enabled': True}))
            store = Store(str(home / 'state.sqlite3'))
            payload = {'summary': '整理三月销售明细', 'why_me': '要动数据',
                       'steps': ['导出表格'], 'touches': ['只读'], 'done_when': '一份汇总',
                       'needs': ['local-files']}

            class Args:
                chat = 'oc_a'
                origin_mid = 'om_same'
                title = None
                body_file = None
                question_event = None
                signature = None

            out = io.StringIO()
            with mock.patch('bridge.cli._send_owner_notice',
                            return_value={'ok': True, 'sent': True,
                                          'message_id': 'om_card_1', 'chat_id': 'oc_a'}):
                with mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))):
                    with contextlib.redirect_stdout(out):
                        first_code = cli._task_draft(home, store, Args(), 1796200000.0)
                first = json.loads(out.getvalue())
                out.seek(0)
                out.truncate(0)
                with mock.patch.object(sys, 'stdin', io.StringIO(json.dumps(payload))):
                    with contextlib.redirect_stdout(out):
                        second_code = cli._task_draft(home, store, Args(), 1796200001.0)
                second = json.loads(out.getvalue())
            try:
                self.assertEqual((first_code, second_code), (0, 0))
                self.assertTrue(second['duplicate'])
                self.assertEqual(second['task']['id'], first['task']['id'])
                self.assertEqual(store.connection.execute(
                    'SELECT COUNT(*) FROM tasks').fetchone()[0], 1)
                self.assertEqual(store.connection.execute(
                    'SELECT COUNT(*) FROM cards').fetchone()[0], 1)
                # needs 从 JSON 走到账本，没有在中间丢
                self.assertEqual(store.get_task(first['task']['id'])['needs'], ['local-files'])
            finally:
                store.close()


if __name__ == '__main__':
    unittest.main()


class TaskContextReopenCases(unittest.TestCase):
    """引用一条任务消息：done/failed 可续记（重开必须清旧批准），cancelled 永久不可复活。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.store = Store(self.home / 'state.sqlite3')
        self.now = time.time()
        self.store.connection.execute(
            "INSERT INTO inbox(id,state,received_at,chat_id,text,raw_json) VALUES "
            "('om_origin','done',?,'oc_group','把表汇总','{}')", (self.now,))
        self.task = self.store.draft_task('oc_group', '把表汇总', self.now,
                                          origin_mid='om_origin', message_id='om_origin',
                                          card='把表汇总')
        self.store.approve_task(self.task['id'], approval_mid='om_card',
                                approval_kind='quoted', hints_text='做', now=self.now)
        # task_context 只依赖 store；不用起整个 Service。
        from bridge.service import Service
        self.service = object.__new__(Service)
        self.service.store = self.store

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_quoting_done_task_reopens_it_visible_for_approval(self):
        self.store.set_task_state(self.task['id'], 'done', self.now + 1)
        meta, error = self.service.task_context(
            {'parent_id': 'om_origin', 'chat_id': 'oc_group'}, 'om_more',
            '继续补一项', None, self.now + 2)
        self.assertIsNone(error)
        self.assertEqual(meta['id'], self.task['id'])
        reopened = self.store.get_task(self.task['id'])
        self.assertEqual(reopened['state'], 'open')
        self.assertIsNone(reopened['approval_mid'])
        self.assertIsNone(reopened['approval_kind'])
        self.assertIn(self.task['id'], [item['id'] for item in self.store.approval_queue()])
        self.assertEqual(self.store.task_by_message('om_more')['id'], self.task['id'])

    def test_quoting_cancelled_task_does_not_resurrect_it(self):
        self.store.set_task_state(self.task['id'], 'cancelled', self.now + 1)
        meta, error = self.service.task_context(
            {'parent_id': 'om_origin', 'chat_id': 'oc_group'}, 'om_more',
            '继续补一项', None, self.now + 2)
        self.assertIsNone(error)
        self.assertIsNone(meta, '取消是永久的；需要继续就新起草一张卡')
        self.assertEqual(self.store.get_task(self.task['id'])['state'], 'cancelled')
        self.assertIsNone(self.store.task_by_message('om_more'))
