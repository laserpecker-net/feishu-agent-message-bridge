"""2026-12-21 真机事故回归：主人回「做」，任务却从未批准、最后卡片过期。

事故链：
1. 群消息起新卡（open）；同一轮消费者给来源消息回填 `task.id=旧任务, state=running`；
2. `record_task_step`/`_apply_task_step` 只看消息映射、无视显式 id，把 `running` 写进新卡；
3. 主人回「做」时 `approval_queue` 为空 → 被当普通消息交给模型；模型只在正文说“批准 #38”；
4. `recover_tasks` 把无批准记录的 running 重开，30 分钟后卡片过期 → “未完成”。

这里钉住：open 只能由批准改状态；跨任务 id 的更新整条丢弃；批准后能正常派 work。
"""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from bridge.service import Service
from bridge.store import Store


class IncidentCases(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(str(Path(self.temp.name) / 'state.sqlite3'))
        self.now = time.time()

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def queue_message(self, mid, now, chat_id='oc_group'):
        self.store.begin_scan('live', 1000, 2000)
        self.store.ingest_search_page('live', [mid], None, now)
        job = self.store.claim_message('details', now, 10)
        payload = {'message_id': mid, 'chat_id': chat_id, 'sender_id': 'ou_owner',
                   'text': '广告同事让排查 Meta leads'}
        self.assertTrue(self.store.complete_details(
            mid, job['attempt_id'], now + 1,
            {'version': 'v1', 'chat_id': chat_id, 'sender_id': 'ou_owner',
             'sender_type': 'user', 'text': '广告同事让排查 Meta leads', 'raw_json': '{}'},
            state='external_queued',
            event={'kind': 'message', 'dedupe_key': 'message:' + mid, 'payload': payload}))
        return payload

    def claim(self, now, consumer='dsh-main', lease=600):
        self.store.register_consumer(consumer, 'dsh', now)
        events = self.store.claim_events(consumer, now, limit=5, lease_seconds=lease)
        return events[0]

    def reply(self, event, now, text='先看一下', task=None):
        return self.store.complete_external_reply(
            'dsh-main', event['id'], now, text, 'u' * 40,
            claim_token=event['claim_token'], task=task)

    def service(self):
        service = object.__new__(Service)
        service.store = self.store
        service.config = {'target_open_id': 'ou_owner', 'worker': {}}
        service.home = Path(self.temp.name)
        (service.home / "config.json").write_text(json.dumps(service.config))
        service.transport = SimpleNamespace(owner_open_ids=lambda: ['ou_owner'])
        service._teach_reply = lambda *args, **kwargs: None
        return service

    def approval_message(self, text='做'):
        return {
            'message_id': 'om_do', 'chat_id': 'oc_self', 'msg_type': 'text',
            'body': {'content': json.dumps({'text': '@_user_1 ' + text}, ensure_ascii=False)},
            'sender': {'id': 'ou_owner', 'sender_type': 'user'},
            'parent_id': None, 'root_id': None,
        }

    # --- 事故复现 -----------------------------------------------------------
    def test_origin_reply_targeting_old_task_does_not_corrupt_new_card(self):
        now = self.now
        old = self.store.draft_task('oc_group', '旧的在办任务', now - 100)
        self.store.approve_task(old['id'], approval_mid='om_old_card', approval_kind='quoted',
                                hints_text='做', now=now - 99, needs=['local-files'])
        self.queue_message('om_origin', now)
        new = self.store.draft_task('oc_group', '新卡：排查 Meta leads', now + 1,
                                    origin_mid='om_origin', message_id='om_origin',
                                    card='排查 Meta leads', needs=['external-system', 'production'])
        event = self.claim(now + 2)
        # 事故里的消费者输出：想回填旧任务，却挂在来源消息（已属于新卡）上
        result = self.reply(event, now + 3, '收到，我先看',
                            task={'id': old['id'], 'state': 'running', 'note': '旧任务进展'})
        self.assertTrue(result['ok'])
        card = self.store.get_task(new['id'])
        self.assertEqual(card['state'], 'open', '新卡不能被旧任务的 running 打开')
        self.assertEqual(card['steps'], [], '跨任务更新应整条丢弃，不应记到新卡')
        self.assertEqual([item['id'] for item in self.store.approval_queue()], [new['id']])
        self.assertEqual(self.store.get_task(old['id'])['state'], 'running')
        # 主人回「做」：必须被桥的结构化审批接住（不是交给模型）
        service = self.service()
        self.assertTrue(service.try_task_approval(self.approval_message('做'), now + 10, 'oc_self'))
        approved = self.store.get_task(new['id'])
        self.assertEqual(approved['state'], 'running')
        self.assertEqual(approved['approval_mid'], 'om_do')
        self.assertEqual(approved['approval_kind'], 'unique_pending')
        self.assertTrue(any('做' in str(item.get('text') or '') for item in approved['hints']))
        work = self.store.connection.execute(
            "SELECT * FROM events WHERE kind='work' AND dedupe_key=?",
            ('work:' + new['id'],)).fetchone()
        self.assertIsNotNone(work, '批准必须同时派 work 事件')
        self.assertEqual(work['scope'], 'owner', 'external-system/production 留给人/面板')

    def test_open_card_cannot_be_closed_as_done_by_consumer_reply(self):
        now = self.now
        self.queue_message('om_origin', now)
        task = self.store.draft_task('oc_a', '待批卡', now, message_id='om_origin')
        event = self.claim(now + 2)
        self.reply(event, now + 3, '好了', task={'state': 'done', 'note': '想直接结案'})
        card = self.store.get_task(task['id'])
        self.assertEqual(card['state'], 'open')
        self.assertEqual([item['id'] for item in self.store.approval_queue()], [task['id']])

    def test_failed_origin_reply_does_not_fail_an_unapproved_card(self):
        now = self.now
        self.queue_message('om_origin', now)
        task = self.store.draft_task('oc_a', '待批卡', now, message_id='om_origin')
        event = self.claim(now + 2)
        state = self.store.fail_event('dsh-main', event['id'], now + 3, 'AgentFailed',
                                      claim_token=event['claim_token'], permanent=True)
        self.assertEqual(state, 'dead')
        card = self.store.get_task(task['id'])
        self.assertEqual(card['state'], 'open', '来源消息失败不能把未批准的卡判失败')
        self.assertEqual(card['steps'][0]['outcome'], 'failed')
        self.assertEqual([item['id'] for item in self.store.approval_queue()], [task['id']])

    def test_terminal_task_ignores_late_task_step(self):
        now = self.now
        self.queue_message('om_origin', now)
        task = self.store.draft_task('oc_a', '已结案', now, message_id='om_origin')
        self.store.approve_task(task['id'], approval_mid='om_card', approval_kind='quoted',
                                hints_text='做', now=now + 1)
        self.store.set_task_state(task['id'], 'done', now + 2)
        before = self.store.get_task(task['id'])
        result = self.store.record_task_step('om_origin', now + 3,
                                             {'state': 'running', 'note': '迟到回填'}, 'sent')
        self.assertIsNone(result)
        after = self.store.get_task(task['id'])
        self.assertEqual(after['state'], 'done')
        self.assertEqual(after['steps'], before['steps'])

    def test_reply_running_on_approved_task_still_works(self):
        now = self.now
        self.queue_message('om_origin', now)
        task = self.store.draft_task('oc_a', '已批准的多步活', now, message_id='om_origin')
        self.store.approve_task(task['id'], approval_mid='om_card', approval_kind='quoted',
                                hints_text='做', now=now + 1, needs=['local-files'])
        event = self.claim(now + 2)
        result = self.reply(event, now + 3, '第一步', task={'state': 'running', 'note': '第一步'})
        self.assertTrue(result['ok'])
        ledger = self.store.get_task(task['id'])
        self.assertEqual(ledger['state'], 'running')
        self.assertEqual(ledger['steps'][0]['note'], '第一步')

    def test_private_decisions_do_not_announce_or_echo(self):
        for n, (decision, quote) in enumerate([('做',True),('不做',True),('做',False),('不做',False)]):
            mid = 'om_card_' + str(n)
            now = self.now + n
            task = self.store.draft_task('oc_group','验收模拟',now,message_id=mid,needs=['browser'])
            message = self.approval_message(decision + '，私人备注 XYZ')
            message.update(parent_id=mid if quote else None, message_id='om_do%d' % n)
            self.assertTrue(self.service().try_task_approval(message, now+1, 'oc_self'))
            self.assertEqual(self.store.get_task(task['id'])['state'],
                             'running' if decision == '做' else 'cancelled')
        self.assertEqual(self.store.connection.execute('SELECT count(*) FROM outbox').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()


def test_prompt_has_approval_guardrail():
    from agent_prompt import TASK_PROTOCOL
    assert '审批护栏' in TASK_PROTOCOL
    assert '不要**用 task.state=running' in TASK_PROTOCOL
    assert 'open 任务的状态更新会被丢弃' in TASK_PROTOCOL
    assert '不要只在正文里声称' in TASK_PROTOCOL
    assert '留给人/面板接手' in TASK_PROTOCOL
