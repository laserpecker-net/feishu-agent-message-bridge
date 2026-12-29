# -*- coding: utf-8 -*-
"""F-07 契约测试：``bridge/knowledge_pending.py``（usage 的写前日志与重放）。

判据来源：``KS-PROTOCOL.md`` §4（幂等与"半成功"）、§2A-5/6（先 pending 再首发、重放节流）、
§11（契约测试名 ``test_usage_pending_survives_kill9_and_replays`` /
``test_usage_pending_deleted_on_200_even_applied0`` / ``test_usage_lost_counts_only_after_ttl``）。

这一块存在的唯一理由：``POST /v1/usage`` 只有 200ms，KS/隧道一抖就失败，而"注入了哪几条"
这个事实只在这一瞬间存在。所以判据全部围绕"盘上的那一行"：

- 先写盘再发；进程被杀，下一轮 claim 能补发（kill -9 的等价物是"append 之后不发"）；
- HTTP 200 即删（``applied=0`` 也删，``applied`` 只是观测）；
- 丢失计数只在 TTL 24h 到期时加一次，不回落也不重复；
- 60s 节流、budget/flock 拿不到就放弃本次重放（不排队、不阻塞 claim）。
"""
import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from bridge import knowledge_pending, shared_teach
from tests.ks_double import (
    DEFAULT_LABEL,
    DEFAULT_OPEN_ID,
    KSDouble,
    Response,
    error_response,
    free_port,
    usage_payload,
)

NOW = 1_800_000_000_000


class PendingCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.double = KSDouble().start()
        self.write_config()

    def tearDown(self):
        self.double.stop()
        self.temp.cleanup()

    def write_config(self, enabled=True, port=None):
        (self.home / 'config.json').write_text(json.dumps({
            'target_open_id': DEFAULT_OPEN_ID,
            'knowledge': {'enabled': bool(enabled),
                          'port': self.double.port if port is None else port,
                          'label': DEFAULT_LABEL, 'scopes': ['company']}}), encoding='utf-8')

    def pending(self):
        return knowledge_pending.pending_path(self.home)

    def raw_rows(self):
        if not self.pending().exists():
            return []
        return [json.loads(line) for line in
                self.pending().read_text(encoding='utf-8').splitlines() if line.strip()]

    def state(self):
        return shared_teach.read_state(self.home)


class AppendAndReadTests(PendingCase):
    def test_append_writes_one_0600_line_per_event_ref(self):
        row = knowledge_pending.append(self.home, 'e1', ['k-1', 'k-2'], now_ms=NOW)
        self.assertEqual(row['event_ref'], 'e1')
        self.assertEqual(row['teaching_ids'], ['k-1', 'k-2'])
        self.assertEqual(row['created_ms'], NOW)
        self.assertEqual(row['attempts'], 0)
        self.assertEqual(oct(self.pending().stat().st_mode & 0o777), '0o600')
        self.assertEqual(knowledge_pending.count(self.home), 1)

    def test_append_same_ref_replaces_instead_of_appending(self):
        """一行一个 event_ref：重复 append 同一 ref 是覆盖（否则重放会发出自相矛盾的计量）。"""
        knowledge_pending.append(self.home, 'e1', ['k-1'], now_ms=NOW)
        knowledge_pending.append(self.home, 'e1', ['k-2', 'k-3'], now_ms=NOW + 1)
        rows = knowledge_pending.read(self.home)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['teaching_ids'], ['k-2', 'k-3'])
        self.assertEqual(rows[0]['created_ms'], NOW + 1)

    def test_append_rejects_bad_event_ref(self):
        self.assertIsNone(knowledge_pending.append(self.home, '', ['k-1']))
        self.assertIsNone(knowledge_pending.append(self.home, None, ['k-1']))
        self.assertEqual(self.raw_rows(), [])

    def test_bad_lines_are_skipped(self):
        self.pending().write_text(
            '{"event_ref":"e1","teaching_ids":["k-1"],"created_ms":1}\n'
            'not json\n'
            '{"event_ref":""}\n'
            '{"event_ref":"e2","teaching_ids":["k-2"],"created_ms":2,"attempts":"x"}\n',
            encoding='utf-8')
        rows = knowledge_pending.read(self.home)
        self.assertEqual([row['event_ref'] for row in rows], ['e1', 'e2'])
        self.assertEqual(rows[1]['attempts'], 0)  # 坏 attempts 取默认

    def test_missing_file_is_empty(self):
        self.assertEqual(knowledge_pending.read(self.home), [])
        self.assertEqual(knowledge_pending.count(self.home), 0)


class ReplayTests(PendingCase):
    def test_usage_pending_survives_kill9_and_replays(self):
        """kill -9 的等价物：append 之后**没有**任何 HTTP 发出；下一次（新进程）重放。"""
        knowledge_pending.append(self.home, 'e1', ['k-1', 'k-2'], now_ms=NOW)
        # "进程被杀"：这里什么都不做，直接进入下一轮 claim 的重放
        result = knowledge_pending.replay(self.home, now_ms=NOW + 1000)
        self.assertTrue(result['attempted'])
        self.assertEqual(result['sent'], 1)
        self.assertEqual(result['dropped'], 1)
        self.assertEqual(knowledge_pending.count(self.home), 0)
        body = self.double.requests_for('/v1/usage')[0].json
        self.assertEqual(body['events'], [{'event_ref': 'e1',
                                           'teaching_ids': ['k-1', 'k-2']}])

    def test_usage_pending_deleted_on_200_even_applied0(self):
        """HTTP 200 即删：``applied=0``（重放命中既有集合）也必须删行。"""
        knowledge_pending.append(self.home, 'e1', ['k-1'], now_ms=NOW)
        self.double.respond_with(Response(status=200,
                                          json_body=usage_payload(applied=0, rejected=0)))
        result = knowledge_pending.replay(self.home, now_ms=NOW + 1000)
        self.assertTrue(result['attempted'])
        self.assertEqual(result['applied'], 0)
        self.assertEqual(result['dropped'], 1)
        self.assertEqual(knowledge_pending.count(self.home), 0)

    def test_replay_failure_keeps_rows_and_bumps_attempts(self):
        knowledge_pending.append(self.home, 'e1', ['k-1'], now_ms=NOW)
        self.double.respond_with(error_response(503, 'unavailable'))
        result = knowledge_pending.replay(self.home, now_ms=NOW + 1000)
        self.assertFalse(result['attempted'] is False)
        self.assertEqual(result['error'], 'unavailable')
        rows = knowledge_pending.read(self.home)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['attempts'], 1)
        # 失败也记节流时间：下一轮不要立刻再撞一次必失败的请求
        self.assertEqual(self.state()['last_replay_ms'], NOW + 1000)

    def test_drip_timeout_keeps_rows_and_is_not_counted_as_success(self):
        """慢速滴流的 usage 被绝对截止线切断：HTTP 200 不算数，盘上的行必须保留。"""
        knowledge_pending.append(self.home, 'e1', ['k-1'], now_ms=NOW)
        self.double.respond_with(Response(status=200, json_body=usage_payload(),
                                          drip_ms=15, chunk_bytes=1,
                                          drip_headers=False, drip_body=True))
        started = time.monotonic()
        result = knowledge_pending.replay(self.home, now_ms=NOW + 1000,
                                          deadline=time.monotonic() + 0.35)
        elapsed = time.monotonic() - started
        self.assertTrue(result['attempted'])
        self.assertEqual(result['error'], 'timeout')
        self.assertEqual(result['dropped'], 0)
        self.assertEqual(knowledge_pending.count(self.home), 1)
        self.assertEqual(knowledge_pending.read(self.home)[0]['attempts'], 1)
        self.assertLess(elapsed, 0.7)

    def test_throttled_within_60s(self):
        knowledge_pending.append(self.home, 'e1', ['k-1'], now_ms=NOW)
        knowledge_pending.replay(self.home, now_ms=NOW)
        knowledge_pending.append(self.home, 'e2', ['k-2'], now_ms=NOW + 1)
        result = knowledge_pending.replay(self.home, now_ms=NOW + 59_000)
        self.assertEqual(result['skipped'], 'throttled')
        self.assertFalse(result['attempted'])
        self.assertEqual(knowledge_pending.count(self.home), 1)

    def test_replays_again_after_60s(self):
        knowledge_pending.append(self.home, 'e1', ['k-1'], now_ms=NOW)
        knowledge_pending.replay(self.home, now_ms=NOW)
        knowledge_pending.append(self.home, 'e2', ['k-2'], now_ms=NOW + 1)
        result = knowledge_pending.replay(self.home, now_ms=NOW + 60_001)
        self.assertTrue(result['attempted'])
        self.assertEqual(result['sent'], 1)
        self.assertEqual(knowledge_pending.count(self.home), 0)

    def test_budget_below_200ms_skips(self):
        knowledge_pending.append(self.home, 'e1', ['k-1'], now_ms=NOW)
        result = knowledge_pending.replay(self.home, now_ms=NOW, budget_ms=199)
        self.assertEqual(result['skipped'], 'budget')
        self.assertEqual(self.double.requests, [])
        self.assertEqual(knowledge_pending.count(self.home), 1)

    def test_flock_contention_skips_without_waiting(self):
        knowledge_pending.append(self.home, 'e1', ['k-1'], now_ms=NOW)
        with shared_teach.file_lock(knowledge_pending.lock_path(self.home), 0) as acquired:
            self.assertTrue(acquired)
            result = knowledge_pending.replay(self.home, now_ms=NOW)
        self.assertEqual(result['skipped'], 'locked')
        self.assertEqual(self.double.requests, [])
        self.assertEqual(knowledge_pending.count(self.home), 1)

    def test_empty_pending_is_a_no_op(self):
        result = knowledge_pending.replay(self.home, now_ms=NOW)
        self.assertEqual(result['skipped'], 'empty')
        self.assertEqual(self.double.requests, [])

    def test_batch_is_capped(self):
        for index in range(knowledge_pending.MAX_BATCH + 5):
            knowledge_pending.append(self.home, 'e%d' % index, ['k-%d' % index],
                                     now_ms=NOW)
        result = knowledge_pending.replay(self.home, now_ms=NOW)
        self.assertEqual(result['sent'], knowledge_pending.MAX_BATCH)
        self.assertEqual(knowledge_pending.count(self.home), 5)

    def test_disabled_knowledge_keeps_rows(self):
        self.write_config(enabled=False)
        knowledge_pending.append(self.home, 'e1', ['k-1'], now_ms=NOW)
        result = knowledge_pending.replay(self.home, now_ms=NOW)
        self.assertEqual(result['error'], 'disabled')
        self.assertEqual(knowledge_pending.count(self.home), 1)
        self.assertEqual(self.double.requests, [])

    def test_connection_refused_keeps_rows(self):
        knowledge_pending.append(self.home, 'e1', ['k-1'], now_ms=NOW)
        self.write_config(port=free_port())
        result = knowledge_pending.replay(self.home, now_ms=NOW)
        self.assertEqual(result['error'], 'connect')
        self.assertEqual(knowledge_pending.count(self.home), 1)


class TtlTests(PendingCase):
    def test_usage_lost_counts_only_after_ttl(self):
        """失败/积压**不立刻**计数；只有过了 TTL 才把注入条数记成丢失（只加一次）。"""
        knowledge_pending.append(self.home, 'e1', ['k-1', 'k-2'], now_ms=NOW)
        self.assertEqual(self.state()['usage_lost_total'], 0)  # 还没到期：不计数
        before = knowledge_pending.expire(self.home, now_ms=NOW + knowledge_pending.TTL_MS)
        self.assertEqual(before, {'dropped': 0, 'lost': 0})
        result = knowledge_pending.expire(self.home, now_ms=NOW + knowledge_pending.TTL_MS + 1)
        self.assertEqual(result, {'dropped': 1, 'lost': 2})
        self.assertEqual(self.state()['usage_lost_total'], 2)
        self.assertEqual(knowledge_pending.count(self.home), 0)
        # 再跑一次不会重复计数
        again = knowledge_pending.expire(self.home, now_ms=NOW + knowledge_pending.TTL_MS + 2)
        self.assertEqual(again, {'dropped': 0, 'lost': 0})
        self.assertEqual(self.state()['usage_lost_total'], 2)

    def test_replay_expires_old_rows_before_sending(self):
        knowledge_pending.append(self.home, 'old', ['k-old'], now_ms=NOW)
        knowledge_pending.append(self.home, 'new', ['k-new'], now_ms=NOW)
        result = knowledge_pending.replay(self.home, now_ms=NOW + knowledge_pending.TTL_MS + 1)
        # 两行同一 created_ms，都已过期：先过期再判断有没有可发的，不会把过期行发出去。
        self.assertEqual(result['sent'], 0)
        self.assertEqual(result['lost'], 2)
        self.assertEqual(self.state()['usage_lost_total'], 2)
        self.assertEqual(knowledge_pending.count(self.home), 0)
        self.assertEqual(self.double.requests_for('/v1/usage'), [])


class ReplayStateTests(PendingCase):
    def test_note_replay_is_recorded_in_state_file(self):
        self.assertIsNone(self.state()['last_replay_ms'])
        shared_teach.note_replay(self.home, now_ms=NOW)
        self.assertEqual(self.state()['last_replay_ms'], NOW)

    def test_status_exposes_last_replay_ms(self):
        shared_teach.note_replay(self.home, now_ms=NOW)
        report = shared_teach.status(self.home, now_ms=NOW)
        self.assertEqual(report['last_replay_ms'], NOW)


class ConcurrencyAndInterruptTests(PendingCase):
    """F-13：并发 append/drop、被 kill -9 等价物、空文件 unlink 校验。"""

    def test_concurrent_append_same_ref_keeps_one_row(self):
        import threading
        errors = []

        def writer(index):
            try:
                knowledge_pending.append(self.home, 'same-ref',
                                         ['k-%d' % index], now_ms=NOW + index)
            except Exception as error:  # noqa: BLE001
                errors.append(error)

        threads = [threading.Thread(target=writer, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        rows = self.raw_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['event_ref'], 'same-ref')

    def test_concurrent_append_different_refs_keeps_every_row(self):
        import threading

        def writer(index):
            knowledge_pending.append(self.home, 'ref-%d' % index, ['k-%d' % index],
                                     now_ms=NOW + index)

        threads = [threading.Thread(target=writer, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(row['event_ref'] for row in self.raw_rows()),
                         ['ref-%d' % index for index in range(8)])

    def test_concurrent_drop_does_not_lose_other_process_rows(self):
        import threading
        knowledge_pending.append(self.home, 'mine', ['k-1'], now_ms=NOW)

        def dropper():
            knowledge_pending.drop(self.home, ['mine'])

        thread = threading.Thread(target=dropper)
        thread.start()
        for index in range(5):
            knowledge_pending.append(self.home, 'other-%d' % index, ['k-%d' % index],
                                     now_ms=NOW + index)
        thread.join()
        refs = {row['event_ref'] for row in self.raw_rows()}
        self.assertNotIn('mine', refs)
        self.assertEqual(refs, {'other-%d' % index for index in range(5)})

    def test_kill9_window_row_survives_with_attempts_zero_then_clears_on_drop(self):
        # kill -9 等价物：append 之后进程退出（不 drop）。下一轮 claim 的 drop 必须能清掉。
        knowledge_pending.append(self.home, 'evt', ['k-1', 'k-2'], now_ms=NOW)
        rows = self.raw_rows()
        self.assertEqual(rows[0]['attempts'], 0)
        report = knowledge_pending.drop_with_report(self.home, ['evt'])
        self.assertEqual(report['removed'], 1)
        self.assertEqual(report['remaining'], 0)
        self.assertFalse(self.pending().exists())
        self.assertEqual(knowledge_pending.count(self.home), 0)

    def test_drop_reports_remaining_when_unlink_is_refused(self):
        knowledge_pending.append(self.home, 'evt', ['k-1'], now_ms=NOW)
        real_unlink = Path.unlink

        def fake_unlink(path, *args, **kwargs):
            if path.name == knowledge_pending.PENDING_NAME:
                raise OSError('busy')
            return real_unlink(path, *args, **kwargs)

        with unittest.mock.patch.object(Path, 'unlink', fake_unlink):
            report = knowledge_pending.drop_with_report(self.home, ['evt'])
        self.assertEqual(report['removed'], 0)
        self.assertEqual(report['remaining'], 1)
        self.assertIn('busy', report['error'] or '')
        # 恢复正常后能清掉（不是永久 stuck）
        self.assertEqual(knowledge_pending.drop(self.home, ['evt']), 1)
        self.assertEqual(knowledge_pending.count(self.home), 0)

    def test_drop_retries_when_file_is_resurrected_once(self):
        knowledge_pending.append(self.home, 'evt', ['k-1'], now_ms=NOW)
        real_rewrite = knowledge_pending._rewrite
        calls = {'n': 0}

        def flaky_rewrite(home, rows):
            calls['n'] += 1
            if calls['n'] == 1:
                return  # 模拟"读旧内容后覆盖文件"的竞争者：第一次写丢失
            return real_rewrite(home, rows)

        with unittest.mock.patch.object(knowledge_pending, '_rewrite', flaky_rewrite):
            report = knowledge_pending.drop_with_report(self.home, ['evt'])
        self.assertEqual(report['remaining'], 0)
        self.assertEqual(report['removed'], 1)
        self.assertGreaterEqual(calls['n'], 2)


class StatusExplanationTests(PendingCase):
    def test_status_explains_pending_rows(self):
        import argparse
        from bridge import cli
        knowledge_pending.append(self.home, 'evt', ['k-1', 'k-2'], now_ms=NOW)
        self.double.respond_with(Response(status=200, json_body={
            'ok': True, 'version': '1', 'api': '1', 'code_hash': 'c0de',
            'norm_impl_hash': '85c0f0813c5fc82ac0629e61a7fb11a42abf77919f4b9920e1a89a6564efc6f8',
            'hash_algo': 'nfkc-v1', 'schema': 1, 'rev': 5, 'company_entries': 231,
            'allowed_open_ids': 2, 'you_allowed': True}))
        import io
        from contextlib import redirect_stdout
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli._knowledge_status(self.home, argparse.Namespace(json=False))
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn('待重放 1 行', text)
        self.assertIn('为什么还没删', text)
        self.assertIn('下次重放', text)
        self.assertIn(knowledge_pending.PENDING_NAME, text)


class LockFallbackTests(unittest.TestCase):
    """拿不到锁时 drop 必须放弃（下一次再来），而不是拿旧快照覆盖别人的 append。"""

    def setUp(self):
        import tempfile
        from pathlib import Path
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        from bridge import host  # noqa: F401
        self.home = Path(self.temp.name)

    def test_drop_reports_lock_timeout_without_touching_the_file(self):
        from unittest import mock
        from bridge import knowledge_pending as pending
        pending.append(self.home, 'mine', ['k-1'], now_ms=1)
        before = pending.read(self.home)
        with mock.patch.object(pending.shared_teach, 'file_lock') as fake_lock:
            fake_lock.return_value.__enter__ = lambda self_: False
            fake_lock.return_value.__exit__ = lambda self_, *args: False
            result = pending.drop_with_report(self.home, ['mine'])
        self.assertEqual(result['error'], 'lock_timeout')
        self.assertEqual(pending.read(self.home), before)
