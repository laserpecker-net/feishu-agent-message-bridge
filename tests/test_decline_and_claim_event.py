"""取消只关闭派发，不代表本人发言。"""
import json
import tempfile
import time
import unittest
from pathlib import Path

from bridge.store import Store


class DeclineAndClaimEventCases(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.store = Store(self.home / 'state.sqlite3')
        self.now = time.time()
        self.store.register_consumer('human-cli', 'codex', self.now, role='worker')

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def seed_message(self, mid='om_origin', chat='oc_group', text='把三个 csv 汇总'):
        self.store.connection.execute(
            "INSERT INTO inbox(id,state,received_at,chat_id,text,raw_json) VALUES (?,?,?,?,?,'{}')",
            (mid, 'done', self.now, chat, text))

    def make_task(self, origin='om_origin', chat='oc_group', title='汇总 csv'):
        self.seed_message(origin, chat)
        return self.store.draft_task(chat, title, self.now, origin_mid=origin,
                                     message_id=origin, card='汇总那三个 csv。\n\n做完你会看到：一张表')

    def approve(self, task):
        result = self.store.approve_task(task['id'], approval_mid='om_card',
                                         approval_kind='command', hints_text='', now=self.now)
        self.assertTrue(result['ok'] and result['applied'])
        return result

    def work_events(self):
        return [dict(row) for row in self.store.connection.execute(
            "SELECT * FROM events WHERE kind='work' ORDER BY id").fetchall()]

    def outbox(self):
        return [dict(row) for row in self.store.connection.execute(
            'SELECT * FROM outbox ORDER BY row_id').fetchall()]

    # -- claim --event ------------------------------------------------------
    def test_claim_by_event_id_claims_exactly_that_one(self):
        first = self.make_task(title='第一件')
        second = self.make_task(origin='om_origin2', title='第二件')
        self.approve(first)
        self.approve(second)
        events = self.work_events()
        self.assertEqual(len(events), 2)
        target = events[1]['id']

        claimed = self.store.claim_events('human-cli', self.now, limit=5, kind='work',
                                          event_id=target)
        self.assertEqual([row['id'] for row in claimed], [target])
        self.assertTrue(claimed[0]['claim_token'])
        states = {row['id']: row['state'] for row in self.work_events()}
        self.assertEqual(states[events[0]['id']], 'pending', '没点名的那条不许被顺带领走')

    def test_claim_by_event_id_ignores_panel_grace(self):
        task = self.make_task()
        self.approve(task)
        event = self.work_events()[0]
        self.store.register_consumer('dsh-panel', 'dsh', self.now, role='panel')
        # 面板在线时 worker 会被宽限，但点名领取必须立刻生效（否则人干等）
        claimed = self.store.claim_events('human-cli', self.now, limit=5, kind='work',
                                          event_id=event['id'], panel_grace_seconds=999)
        self.assertEqual([row['id'] for row in claimed], [event['id']])

    def test_claim_by_event_id_returns_empty_when_already_leased(self):
        task = self.make_task()
        self.approve(task)
        event = self.work_events()[0]
        first = self.store.claim_events('human-cli', self.now, limit=1, kind='work',
                                        event_id=event['id'])
        self.assertEqual(len(first), 1)
        again = self.store.claim_events('human-cli', self.now, limit=1, kind='work',
                                        event_id=event['id'])
        self.assertEqual(again, [])

    # -- task decline -------------------------------------------------------
    def test_decline_cancels_and_closes_event(self):
        task = self.make_task()
        self.approve(task)
        event = self.work_events()[0]
        self.assertEqual(event['state'], 'pending')

        result = self.store.decline_task(task['id'], self.now, reason='正在忙')
        self.assertTrue(result['ok'])
        self.assertFalse(result['already'])
        self.assertEqual(result['state'], 'cancelled')
        self.assertTrue(result['event_closed'], '拒绝必须把 work 事件关掉，否则下一轮又被领走')
        self.assertFalse(result['message_queued'])

        self.assertEqual(self.store.get_task(task['id'])['state'], 'cancelled')
        self.assertEqual(self.work_events()[0]['state'], 'done')
        self.assertEqual(self.outbox(), [])
        # 拒绝原因进账本 steps（不是黑盒）
        steps = self.store.get_task(task['id'])['steps']
        self.assertTrue(any('正在忙' in json.dumps(step, ensure_ascii=False) for step in steps))

    def test_decline_is_idempotent(self):
        task = self.make_task()
        self.approve(task)
        first = self.store.decline_task(task['id'], self.now)
        second = self.store.decline_task(task['id'], self.now)
        self.assertTrue(first['ok'])
        self.assertTrue(second['already'])
        self.assertEqual(self.outbox(), [])

    def test_decline_same_chat_never_announces(self):
        first = self.make_task(title='第一件')
        second = self.make_task(origin='om_origin2', title='第二件')
        self.approve(first)
        self.approve(second)
        self.store.decline_task(first['id'], self.now)
        result = self.store.decline_task(second['id'], self.now)
        self.assertTrue(result['event_closed'], '节流只影响"回话"，不许影响"关事件"')
        self.assertFalse(result['message_queued'], '同群另一条也不代发')

    def test_decline_never_notifies(self):
        task = self.make_task()
        self.approve(task)
        result = self.store.decline_task(task['id'], self.now)
        self.assertTrue(result['ok'])
        self.assertFalse(result['message_queued'])
        self.assertEqual(self.outbox(), [])


if __name__ == '__main__':
    unittest.main()
