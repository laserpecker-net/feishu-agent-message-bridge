"""答得慢要先应一声、报一句进度、然后按静默续报（2026-11-19 真机：4 分钟群里一片安静）。

判据仍然全在"别吵"上：快答不发、总条数有上限、回复进了队列就不再补话。
2026-11-30 把"只报一次"改成"静默续报"（借 dsh-im 的静默心跳）：回话预算只有 240 秒，
60 秒才出声等于整段路程只有一声；续报里带上已经过去多久，人才能分清"慢"和"卡死"。
"""
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import consumer_runtime
from bridge import report as report_module
from bridge import workbench


TOKEN = 'a1b2c3d4e5f60718293a4b5c6d7e8f90'


class Recorder:
    """假 `call`：记下每一次 CLI 调用（argv + body），按命令返回可用的结果。"""

    def __init__(self, reply_ok=True):
        self.calls = []
        self.reply_ok = reply_ok

    def __call__(self, argv, body=None):
        self.calls.append((list(argv), body))
        head = argv[0]
        if head == 'say':
            return {'ok': True, 'inbox_id': 'om_x', 'row_id': len(self.calls)}
        if head == 'reply':
            return {'ok': self.reply_ok}
        if head == 'fail':
            return {'ok': True}
        return {'ok': True}

    def bodies(self, head):
        return [body for argv, body in self.calls if argv[0] == head]


def event(payload=None, event_id=1, token=TOKEN):
    return {'id': event_id, 'claim_token': token, 'kind': 'message',
            'created_at': time.time(),
            'payload': payload if payload is not None else
            {'message_id': 'om_x', 'chat_id': 'oc_x', 'text': '你好', 'chat_type': 'group'}}


class FastAnswerTests(unittest.TestCase):
    def test_fast_answer_never_pings(self):
        recorder = Recorder()
        notice = consumer_runtime.SlowNotice(recorder, 'c', event(),
                                             ack_seconds=0.30).start()
        time.sleep(0.05)
        self.assertTrue(notice.finished(), '提醒线程必须在答完后退出')
        self.assertEqual(recorder.calls, [], '15 秒内答完不该多发一个字')

    def test_answer_before_the_deadline_sends_nothing(self):
        recorder = Recorder()
        notice = consumer_runtime.SlowNotice(recorder, 'c', event(),
                                             ack_seconds=10.0).start()
        time.sleep(0.1)
        notice.finished()
        self.assertEqual(recorder.bodies('say'), [])


class AckTests(unittest.TestCase):
    def test_one_ack_when_slow(self):
        recorder = Recorder()
        notice = consumer_runtime.SlowNotice(recorder, 'c', event(),
                                             ack_seconds=0.05, progress_seconds=30.0).start()
        self.assertTrue(_wait_for(lambda: recorder.calls, 2.0), '慢答复必须应一声')
        notice.finished()
        argv, body = recorder.calls[0]
        self.assertEqual(argv[0], 'say')
        self.assertIn('--uuid', argv)
        self.assertEqual(argv[argv.index('--uuid') + 1], 'ack:om_x')
        self.assertEqual(argv[argv.index('--event') + 1], '1')
        self.assertEqual(argv[argv.index('--claim-token') + 1], TOKEN)
        self.assertEqual(body, consumer_runtime.SLOW_ACK_TEXT)
        self.assertEqual(len(recorder.calls), 1, '只说一声，不重复')

    def test_no_ack_when_the_reply_is_already_queued(self):
        recorder = Recorder()
        notice = consumer_runtime.SlowNotice(recorder, 'c', event(), ack_seconds=0.2).start()
        notice.finished()          # 回复已进 outbox，等价于"答完了"
        time.sleep(0.35)
        self.assertEqual(recorder.calls, [])


class ProgressTests(unittest.TestCase):
    def test_ack_then_exactly_one_progress_with_the_last_step(self):
        recorder = Recorder()
        workbench.STEP_BOARD.clear()
        workbench.note_step('调用工具 bash')
        try:
            notice = consumer_runtime.SlowNotice(recorder, 'c', event(),
                                                 ack_seconds=0.05, progress_seconds=0.15).start()
            self.assertTrue(_wait_for(lambda: len(recorder.calls) >= 2, 3.0), '到点要报一次进度')
            time.sleep(0.2)
            notice.finished()
        finally:
            workbench.STEP_BOARD.clear()
        said = recorder.bodies('say')
        self.assertEqual(len(said), 2, 'ack + progress，各一次')
        self.assertEqual(recorder.calls[1][0][recorder.calls[1][0].index('--uuid') + 1],
                         'progress:om_x')
        self.assertIn('卡在', said[1])
        self.assertIn('调用工具 bash', said[1])

    def test_progress_has_a_human_fallback_step(self):
        recorder = Recorder()
        workbench.STEP_BOARD.clear()
        notice = consumer_runtime.SlowNotice(recorder, 'c', event(),
                                             ack_seconds=0.02, progress_seconds=0.05).start()
        self.assertTrue(_wait_for(lambda: len(recorder.calls) >= 2, 3.0))
        notice.finished()
        self.assertIn(consumer_runtime.SLOW_PROGRESS_FALLBACK, recorder.bodies('say')[1])


class HeartbeatTests(unittest.TestCase):
    """续报：静默计时、带已过去多久、总条数封顶、答完立刻闭嘴。"""

    def test_heartbeat_repeats_with_elapsed_minutes_and_then_stops_at_the_cap(self):
        recorder = Recorder()
        workbench.STEP_BOARD.clear()
        workbench.note_step('调用工具 bash')
        try:
            notice = consumer_runtime.SlowNotice(recorder, 'c', event(),
                                                 ack_seconds=0.02, progress_seconds=0.04,
                                                 heartbeat_seconds=0.04, max_notices=3).start()
            self.assertTrue(_wait_for(lambda: len(recorder.calls) >= 3, 3.0), '续报要按上限补齐')
            time.sleep(0.3)
            notice.finished()
        finally:
            workbench.STEP_BOARD.clear()
        said = recorder.bodies('say')
        self.assertEqual(len(said), 3, 'ack + progress + 一句续报，到顶就安静')
        argv = recorder.calls[2][0]
        self.assertEqual(argv[argv.index('--uuid') + 1], 'heartbeat:om_x:1')
        self.assertIn('调用工具 bash', said[2])
        self.assertIn('分钟', said[2])

    def test_heartbeat_stops_as_soon_as_the_answer_lands(self):
        recorder = Recorder()
        notice = consumer_runtime.SlowNotice(recorder, 'c', event(),
                                             ack_seconds=0.02, progress_seconds=0.04,
                                             heartbeat_seconds=0.20, max_notices=5).start()
        self.assertTrue(_wait_for(lambda: len(recorder.calls) >= 2, 3.0))
        notice.finished()
        time.sleep(0.5)
        self.assertEqual(len(recorder.calls), 2, '答完之后不许再补话')

    def test_each_heartbeat_has_its_own_stable_uuid(self):
        def run():
            recorder = Recorder()
            notice = consumer_runtime.SlowNotice(recorder, 'c', event(),
                                                 ack_seconds=0.02, progress_seconds=0.04,
                                                 heartbeat_seconds=0.04, max_notices=4).start()
            self.assertTrue(_wait_for(lambda: len(recorder.calls) >= 4, 3.0))
            notice.finished()
            return [argv[argv.index('--uuid') + 1] for argv, _ in recorder.calls]
        first, second = run(), run()
        self.assertEqual(first, second, '同一条来源消息的重放必须用同一组键')
        self.assertEqual(first[0], 'ack:om_x')
        self.assertEqual(first[1], 'progress:om_x')
        self.assertEqual(first[2:], ['heartbeat:om_x:1', 'heartbeat:om_x:2'])

    def test_heartbeat_cadence_covers_the_whole_budget(self):
        """条数上限不是随手值：它必须覆盖整个回话预算，否则长预算的后半段又变回一片安静。

        预算改成自适应（`answer_budget`，最多 `ANSWER_MAX_SECONDS`）之后，"最多 4 条"就不再
        成立——420 秒里最后一句停在 180 秒，剩 4 分钟又是沉默。这条不等式是两边的契约。
        """
        self.assertLessEqual(consumer_runtime.SLOW_PROGRESS_SECONDS,
                             consumer_runtime.ANSWER_MAX_SECONDS / 4,
                             '第一句进度必须出现在预算的前四分之一内')
        heartbeats = consumer_runtime.SLOW_MAX_NOTICES - 2  # 减去 ack 与第一句进度
        last = consumer_runtime.SLOW_PROGRESS_SECONDS + heartbeats * consumer_runtime.SLOW_HEARTBEAT_SECONDS
        self.assertGreaterEqual(last + consumer_runtime.SLOW_HEARTBEAT_SECONDS,
                                consumer_runtime.ANSWER_MAX_SECONDS,
                                '最后一句之后到预算末尾的间隔不能超过一个心跳')
        self.assertLessEqual(consumer_runtime.AGENT_TIMEOUT_SECONDS,
                             consumer_runtime.ANSWER_MAX_SECONDS,
                             '基线 240 秒只是缺省值，自适应上限必须不小于它')


class IdempotenceTests(unittest.TestCase):
    def test_uuid_is_stable_so_a_replay_does_not_speak_twice(self):
        records = []
        for _ in range(2):
            recorder = Recorder()
            notice = consumer_runtime.SlowNotice(recorder, 'c', event(),
                                                 ack_seconds=0.02, progress_seconds=30.0).start()
            self.assertTrue(_wait_for(lambda: recorder.calls, 2.0))
            notice.finished()
            argv = recorder.calls[0][0]
            records.append(argv[argv.index('--uuid') + 1])
        self.assertEqual(records[0], records[1], '重放必须用同一个键，桥才会去重')
        self.assertEqual(records[0], 'ack:om_x')

    def test_no_message_without_a_source_message(self):
        recorder = Recorder()
        notice = consumer_runtime.SlowNotice(recorder, 'c', event({'chat_id': 'oc_x'}),
                                             ack_seconds=0.02).start()
        time.sleep(0.1)
        notice.finished()
        self.assertEqual(recorder.calls, [])


class ThreadDisciplineTests(unittest.TestCase):
    def test_finished_joins_the_thread(self):
        recorder = Recorder()
        notice = consumer_runtime.SlowNotice(recorder, 'c', event(), ack_seconds=30.0).start()
        self.assertTrue(notice.finished())
        self.assertFalse([t for t in threading.enumerate() if t.name == 'slow-notice'])

    def test_process_finishes_the_notice_even_when_the_adapter_explodes(self):
        # 适配器炸了：运行时自己收尾（fail + 私聊通知），不会把异常抛给主循环；
        # 但提醒线程必须被收掉，否则它会在线程泄漏判据里变红。
        recorder = Recorder()
        both = _event_call(recorder)

        def explode(*_args, **_kwargs):
            raise RuntimeError('adapter down')

        with tempfile.TemporaryDirectory() as tmp:
            consumer_runtime.process(both, 'c', Path(tmp), event(), explode, threading.Event())
        self.assertIn('fail', [argv[0] for argv, _ in recorder.calls])
        self.assertFalse([t for t in threading.enumerate() if t.name == 'slow-notice'],
                         '失败路径也不许留下线程')
        self.assertEqual(recorder.bodies('say'), [], '失败得这么快，不该先应一声')

    def test_process_never_pings_when_the_reply_lands_immediately(self):
        recorder = Recorder()
        both = _event_call(recorder)
        with tempfile.TemporaryDirectory() as tmp:
            consumer_runtime.process(both, 'c', Path(tmp), event(),
                                     lambda *_: json.dumps({'answer': '好'}), threading.Event())
        self.assertEqual(recorder.bodies('say'), [], '快答不发回执')
        self.assertEqual(len(recorder.bodies('reply')), 1)


class WordingTests(unittest.TestCase):
    def test_both_messages_are_plain_language(self):
        # 与卡片/回写共用同一份禁用词表（bridge/report.speakable），不另写一份判据。
        report_module.speakable(consumer_runtime.SLOW_ACK_TEXT)
        report_module.speakable(consumer_runtime.SLOW_PROGRESS_TEXT % '调用工具 bash')
        report_module.speakable(consumer_runtime.SLOW_HEARTBEAT_TEXT % (3, '调用工具 bash'))
        report_module.speakable(consumer_runtime.SLOW_PROGRESS_FALLBACK)


def _event_call(recorder, reply_timeout=3600):
    """把 `list` / `status` 这两条协议查询也答上，其余交给 Recorder。

    注意 `reply_timeout` 要给得足够大：运行时要求"剩余时间 > 240 秒 + 3 条命令的预算"
    才肯开跑（否则判 InsufficientTime），而事件窗口本身只有 240 秒时永远算不过。
    """
    event_row = {'id': 1, 'consumer': 'c', 'claim_token': TOKEN,
                 'state': 'leased', 'lease_until': time.time() + 600}

    def call(argv, body=None):
        if argv[0] == 'list':
            return {'events': [event_row]}
        if argv[0] == 'status':
            return {'external': {'reply_timeout_seconds': reply_timeout}}
        return recorder(argv, body)

    return call


def _wait_for(predicate, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


if __name__ == '__main__':
    unittest.main()
