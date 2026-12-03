"""圆桌评审 §2.1 待办项的判据（2026-11-30 第二轮修复）。

覆盖：`执行` 二义性、决定词/近似命令、提交阶段预算与失败通知、`current_event` 精确定位、
提醒彻底失败的通知、KS 墓碑与去重闸门、ROI 假缺口/可复算/题干过滤、verify.sh 的 release_match。
"""
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import consumer_runtime
from bridge import commands, report
from bridge.store import Store

ROOT = Path(__file__).resolve().parents[1]


class ExecuteScopeTests(unittest.TestCase):
    """`执行` 两个队列必须能分开指（否则"回我执行"批错卡）。"""

    def test_scope_parser(self):
        parse = __import__('bridge.service', fromlist=['Service']).Service._execute_scope
        self.assertEqual(parse(None), (None, None))
        self.assertEqual(parse('2'), (None, 2))
        self.assertEqual(parse('待批 2'), ('pending', 2))
        self.assertEqual(parse('卡住 1'), ('blocked', 1))
        self.assertEqual(parse('卡住'), ('blocked', None))
        self.assertEqual(parse('banana'), (None, None))

    def test_help_text_mentions_both_scopes(self):
        # 2026-12-02 起两个队列是**两个词**：批准（待批卡）/ 重试（卡住的活），
        # 参数是**固定卡号**（状态里的 #N），不是会挪位的列表序号。
        self.assertIn('#12', commands.COMMANDS['批准']['example'])
        self.assertIn('#7', commands.COMMANDS['重试']['example'])


class DecisionWordTests(unittest.TestCase):
    """决定词不能同时出现在"近似命令"里：否则同一个词两种结局。"""

    def test_no_decision_word_is_a_near_miss(self):
        from bridge import approval
        self.assertEqual(set(commands.NEAR_MISS) & set(approval.REJECT_WORDS), set())
        self.assertFalse(commands.looks_like_command('取消'))
        self.assertEqual(approval.parse_answer('取消')[0], 'reject')


class SubmitBudgetTests(unittest.TestCase):
    def test_reserve_covers_only_the_reply_path(self):
        self.assertEqual(consumer_runtime.SUBMIT_RESERVE_COMMANDS, 3)
        self.assertIn('teach', consumer_runtime.OPTIONAL_ACTION_KEYS)
        self.assertIn('task_card', consumer_runtime.OPTIONAL_ACTION_KEYS)

    def test_skipped_actions_are_announced_in_the_receipt(self):
        receipt = consumer_runtime.action_receipts({'actions_skipped': 2})
        self.assertTrue(any('时间不够' in line for line in receipt), receipt)


class CurrentEventTests(unittest.TestCase):
    """积压超过 200 条时也要能确认"租约还是我的"。"""

    def test_precise_lookup_is_used_when_the_window_misses(self):
        token = 'a' * 32
        event = {'id': 4242, 'claim_token': token}
        row = {'id': 4242, 'consumer': 'c', 'claim_token': token, 'state': 'leased',
               'lease_until': time.time() + 60}
        calls = []

        def call(argv, body=None):
            calls.append(argv)
            if '--event' in argv:
                return {'events': [row]}
            return {'events': []}          # 窗口里没有

        self.assertIsNotNone(consumer_runtime.current_event(call, 'c', event))
        self.assertTrue(any('--event' in argv for argv in calls), '要用 --event 精确问一次')

    def test_old_cli_without_event_flag_degrades(self):
        event = {'id': 4242, 'claim_token': 'a' * 32}

        def call(argv, body=None):
            if '--event' in argv:
                raise RuntimeError('unrecognized arguments')
            return {'events': []}

        self.assertIsNone(consumer_runtime.current_event(call, 'c', event))


class ReminderFailureTests(unittest.TestCase):
    def test_owner_is_notified_when_a_reminder_dies(self):
        source = (ROOT / 'bridge' / 'service.py').read_text(encoding='utf-8')
        self.assertIn('self.notify_owner(', source)
        self.assertIn('remind-failed:', source)


class KSLedgerTests(unittest.TestCase):
    """--replace 撤批后必须能重建（墓碑），去重闸门两形参都要认。"""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.repo = Path(self.folder.name)
        (self.repo / 'var').mkdir()

    def test_tombstone_overrides_the_old_accepted_entry(self):
        from bridge import knowledge_miner as km
        row = {'source_ref': 'doc-1', 'name': '报销', 'kind': 'fact', 'text': '报销流程',
               'source_doc': {'token': 'doc-1'}}
        km.append_ledger(self.repo, row, 'k-old', deduped=False)
        entry = km.read_ledger(self.repo)[-1]
        km.append_ledger_tombstone(self.repo, entry, reason='import-replace')
        latest = km.read_ledger(self.repo)[-1]
        self.assertEqual(latest['ks_id'], 'k-old')
        self.assertIn('revoked_at_ms', latest)

    def test_review_accept_treats_a_tombstone_as_rebuild(self):
        source = (ROOT / 'tools' / 'review_candidates.py').read_text(encoding='utf-8')
        self.assertIn("latest.get('revoked_at_ms')", source)

    def test_dedupe_gate_accepts_hash_or_text(self):
        from bridge import knowledge_miner as km
        text = '报销审批流程：先在 OA 提申请。'
        hashed = km.text_hash(text)
        self.assertEqual(km._as_hash(hashed), hashed)
        self.assertEqual(km._as_hash(text), hashed)


class RoiHonestyTests(unittest.TestCase):
    """ROI 不许基于假缺口，且产物要能解释/复算。"""

    def test_absent_refs_with_budget_exhausted_are_unknown_not_gaps(self):
        roi = _load_roi()
        calls = []

        def fake_fetch(home, items, budget_ms=320, client_req_id=None):
            calls.append(items)
            return {'state': 'ok',
                    'results': {'q0': {'charter': [], 'notes': []}},
                    'budget_exhausted': ['q1']}

        with mock.patch.object(roi.shared_teach, 'fetch_remote', fake_fetch):
            info = roi.retrieve_gaps(Path('/tmp'), ['问题一 报销 审批', '问题二 发票 抬头'])
        self.assertEqual(info['gaps'], ['问题一 报销 审批'])
        self.assertEqual(info['unknown'], ['问题二 发票 抬头'])

    def test_too_short_reason_is_unknown(self):
        roi = _load_roi()

        def fake_fetch(home, items, budget_ms=320, client_req_id=None):
            return {'state': 'ok',
                    'results': {'q0': {'charter': [], 'notes': [], 'reason': 'too_short'}},
                    'budget_exhausted': []}

        with mock.patch.object(roi.shared_teach, 'fetch_remote', fake_fetch):
            info = roi.retrieve_gaps(Path('/tmp'), ['太短的一句'])
        self.assertEqual(info['gaps'], [])
        self.assertEqual(info['unknown'], ['太短的一句'])

    def test_questions_with_secrets_are_filtered_before_leaving_the_machine(self):
        roi = _load_roi()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'q.txt'
            path.write_text('报销审批流程怎么走\n我的密钥 AKIAZZZZZZZZZZZZZZZZ\n', encoding='utf-8')
            stats = {}
            questions = roi.load_questions(Path('/tmp'), Path('/tmp/x'), questions_file=path,
                                           stats=stats)
        self.assertEqual(len(questions), 1)
        self.assertEqual(stats.get('filtered'), 1)

    def test_records_carry_factors_and_units(self):
        source = (ROOT / 'tools' / 'ingest_roi.py').read_text(encoding='utf-8')
        self.assertIn("'factors': source.get('factors')", source)
        self.assertIn("'units'", source)
        self.assertIn('ks_entries_hash', source)


class VerifyScriptTests(unittest.TestCase):
    def test_release_match_reads_the_installation_receipt(self):
        source = (ROOT / 'dist' / 'wsl2' / 'wsl' / 'verify.sh').read_text(encoding='utf-8')
        self.assertIn('installation.json', source)
        self.assertNotIn("d.get('installed_release')", source)


def _load_roi():
    import importlib.util
    spec = importlib.util.spec_from_file_location('ingest_roi_t', ROOT / 'tools' / 'ingest_roi.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


if __name__ == '__main__':
    unittest.main()
