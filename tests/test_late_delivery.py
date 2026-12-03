"""延迟交付（2026-12-01）：时间不够时换新窗口再想，答案晚点到，而不是"没能答上"。

判据能直接重跑：``python3 -m pytest tests/test_late_delivery.py -q``。
"""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import consumer_runtime
import consumer_safety
from bridge.store import Store  # noqa: E402

TOKEN = 'a1b2c3d4e5f60718293a4b5c6d7e8f90'


def event_row(created_at, lease_until, state='leased', attempts=1):
    return {'id': 7, 'consumer': 'c', 'claim_token': TOKEN, 'state': state,
            'lease_until': lease_until, 'created_at': created_at, 'attempts': attempts}


class RemainingSecondsTests(unittest.TestCase):
    """窗口过期但租约是新的（= 重试）：用租约剩余时间当新窗口。"""

    def call(self, timeout=600):
        def call(argv, body=None):
            if argv[0] == 'status':
                return {'external': {'reply_timeout_seconds': timeout}}
            return {'ok': True}
        return call

    def test_first_attempt_uses_the_message_window(self):
        now = time.time()
        current = {'lease_until': now + 900}
        event = {'created_at': now - 10}
        left = consumer_runtime.remaining_seconds(self.call(), event, current)
        self.assertAlmostEqual(left, 590, delta=3)

    def test_a_retry_gets_a_fresh_window_instead_of_a_negative_one(self):
        now = time.time()
        # 消息窗口（created_at + 600）早就过了，但重试刚领到一个新租约
        event = {'created_at': now - 3600}
        current = {'lease_until': now + 600}
        left = consumer_runtime.remaining_seconds(self.call(), event, current)
        self.assertGreater(left, 500, '重试必须能算出正数的新窗口，否则立刻 InsufficientTime')
        self.assertLessEqual(left, 600)


class TimeoutClassificationTests(unittest.TestCase):
    def test_agent_timeout_is_its_own_type(self):
        self.assertTrue(issubclass(consumer_safety.AgentTimeout, RuntimeError))
        self.assertTrue(consumer_runtime._is_timeout(consumer_safety.AgentTimeout('x')))
        self.assertFalse(consumer_runtime._is_timeout(RuntimeError('something else')))

    def test_workbench_raises_agent_timeout(self):
        sys.path.insert(0, str(ROOT))
        from bridge import workbench
        source = (ROOT / 'bridge' / 'workbench.py').read_text(encoding='utf-8')
        self.assertIn("raise _AgentTimeout('DSH generation timed out')", source)
        self.assertIn("raise _AgentTimeout('DSH generation stalled", source)


class ProcessRetryTests(unittest.TestCase):
    """第一次超时：不发"没能答上"、按可重试失败；重试成功则正常提交答案。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        self.calls = []

    def bridge(self, events=None):
        events = events or {}

        def call(argv, body=None):
            self.calls.append((argv, body))
            if argv[0] == 'status':
                return {'external': {'reply_timeout_seconds': 600}}
            if argv[0] == 'list':
                return {'events': [events.get('row')] if events.get('row') else []}
            if argv[0] == 'reply':
                return {'ok': True}
            return {'ok': True}
        return call

    def payload(self):
        return {'message_id': 'om_1', 'chat_id': 'oc_1', 'text': '帮我看看这个', 'chat_type': 'group'}

    def test_timeout_retries_instead_of_failing_and_saying_it_could_not_answer(self):
        now = time.time()
        row = event_row(now - 10, now + 500)
        call = self.bridge({'row': row})
        event = {'id': 7, 'claim_token': TOKEN, 'kind': 'message',
                 'created_at': now - 10, 'payload': self.payload()}

        def generate(*args, **kwargs):
            raise consumer_safety.AgentTimeout('DSH generation timed out')

        consumer_runtime.process(call, 'c', self.state, event, generate, threading.Event())
        verbs = [argv[0] for argv, _ in self.calls]
        self.assertIn('fail', verbs, '超时要以 fail 收尾（可重试），不能什么都不做')
        fail = [argv for argv, _ in self.calls if argv[0] == 'fail'][0]
        self.assertEqual(fail[fail.index('--error') + 1], 'AgentTimeout')
        self.assertIn('--retry-delay', fail)
        self.assertNotIn('--permanent', fail, '第一次超时不许判死')
        self.assertNotIn('reply', verbs, '超时这一轮没有答案')
        notices = [body for argv, body in self.calls if argv[0] == 'notify']
        self.assertTrue(notice_received(notices), '要说一句"还在想"（而不是"没能答上"）')
        self.assertFalse(any('没能答上' in (body or '') for body in notices),
                         '超时不是"答不了"，不许发那条假警报')

    def test_a_later_attempt_delivers_the_answer_normally(self):
        now = time.time()
        row = event_row(now - 3600, now + 600)   # 窗口早过期，这是重试的新租约
        call = self.bridge({'row': row})
        event = {'id': 7, 'claim_token': TOKEN, 'kind': 'message',
                 'created_at': now - 3600, 'payload': self.payload()}
        consumer_runtime.process(call, 'c', self.state, event,
                                 lambda *a, **k: json.dumps({'answer': '想了很久，答案是 42'}),
                                 threading.Event())
        replies = [argv for argv, _ in self.calls if argv[0] == 'reply']
        self.assertEqual(len(replies), 1, '重试成功必须真的把答案发出去')
        bodies = [body for argv, body in self.calls if argv[0] == 'reply']
        self.assertEqual(bodies[0], '想了很久，答案是 42')

    def test_repeated_timeouts_end_with_one_clear_failure_notice(self):
        now = time.time()
        row = event_row(now - 10, now + 500)
        call = self.bridge({'row': row})
        event = {'id': 7, 'claim_token': TOKEN, 'kind': 'message',
                 'created_at': now - 10, 'payload': self.payload()}

        def generate(*args, **kwargs):
            raise consumer_safety.AgentTimeout('DSH generation timed out')

        # 反复处理同一条事件：前 MAX_TIMEOUT_RETRIES 次可重试，之后判死并说一次清楚的话
        for _ in range(consumer_runtime.MAX_TIMEOUT_RETRIES + 1):
            consumer_runtime.process(call, 'c', self.state, event, generate, threading.Event())
        fails = [argv for argv, _ in self.calls if argv[0] == 'fail']
        self.assertGreaterEqual(len(fails), consumer_runtime.MAX_TIMEOUT_RETRIES + 1)
        self.assertIn('--permanent', fails[-1], '重试用尽后必须判死')
        final_notices = [body for argv, body in self.calls
                         if argv[0] == 'notify' and '没能答上' in (body or '')]
        self.assertEqual(len(final_notices), 1, '只在最后说一次"没能答上"')


def notice_received(notices):
    return any('还在想' in (body or '') or '想得久' in (body or '') for body in notices)


if __name__ == '__main__':
    unittest.main()


class CrashRecoveryTests(unittest.TestCase):
    """圆桌 2026-12-01 P0：崩溃恢复重放不许把消费者打死（lease_until=NULL）。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        self.calls = []

    def test_a_done_event_with_no_lease_does_not_crash(self):
        now = time.time()
        row = {'id': 7, 'consumer': 'c', 'claim_token': TOKEN, 'state': 'done',
               'lease_until': None, 'created_at': now - 10}
        submitted = []

        def call(argv, body=None):
            self.calls.append(argv[0])
            if argv[0] == 'list':
                return {'events': [row]}
            if argv[0] == 'status':
                return {'external': {'reply_timeout_seconds': 600}}
            if argv[0] == 'reply':
                submitted.append(body)
                return {'ok': True, 'duplicate': True}
            return {'ok': True}

        event = {'id': 7, 'claim_token': TOKEN, 'kind': 'message',
                 'created_at': now - 10,
                 'payload': {'message_id': 'om_1', 'chat_id': 'oc_1', 'text': 'hi',
                             'chat_type': 'group'}}
        # 之前 journal 里已有答案与可选动作（模拟"提交成功但 receipt 没落盘"）
        consumer_runtime.atomic_json(
            consumer_runtime.attempt_path(self.state, event),
            {'event_id': 7, 'claim_token': TOKEN, 'answer': '好的',
             'teach': {'kind': 'fact', 'text': 'x'}})
        consumer_runtime.process(call, 'c', self.state, event,
                                 lambda *a, **k: json.dumps({'answer': '好的'}),
                                 threading.Event())
        record = json.loads(consumer_runtime.attempt_path(self.state, event).read_text())
        self.assertEqual(record['receipt'].get('duplicate'), True)
        self.assertEqual(len(submitted), 1, '幂等补提交一次拿回执，不重复发')

    def test_timeout_count_is_stable_across_claim_tokens(self):
        paths = [consumer_runtime._timeout_counter_path(self.state, 7) for _ in range(2)]
        self.assertEqual(paths[0], paths[1])
        first = consumer_runtime._bump_timeout_count(self.state, 7)
        second = consumer_runtime._bump_timeout_count(self.state, 7)
        self.assertEqual((first, second), (1, 2))
