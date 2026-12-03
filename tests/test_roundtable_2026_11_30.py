"""圆桌评审（2026-11-30）修掉的那些问题的判据。

每条对应 `docs/review-2026-11-30-roundtable.md` §1 的一行；这里只钉"修好了"这件事，
完整背景看那份文档。
"""
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import consumer_safety
import install
from bridge import cli, report, workbench
from bridge.store import Store

ROOT = Path(__file__).resolve().parents[1]


class MultiTurnTests(unittest.TestCase):
    """#9：goal / goal-round-driver 会在同一会话里续轮，多轮必须被接受。"""

    def test_two_turns_end_with_a_final_answer(self):
        events = workbench.RunEvents(cwd='/w')
        events.feed(json.dumps({'type': 'session', 'sessionId': 's1', 'cwd': '/w'}))
        events.feed(json.dumps({'type': 'status', 'phase': 'turn_start', 'turn': 1}))
        events.feed(json.dumps({'type': 'status', 'phase': 'turn_end', 'turn': 1,
                                'reason': {'kind': 'completed'}}))
        events.feed(json.dumps({'type': 'status', 'phase': 'turn_start', 'turn': 2}))
        events.feed(json.dumps({'type': 'status', 'phase': 'step_start', 'turn': 2, 'step': 1}))
        events.feed(json.dumps({'type': 'status', 'phase': 'turn_end', 'turn': 2,
                                'reason': {'kind': 'completed'}}))
        events.feed(json.dumps({'type': 'final', 'text': '{"answer":"好了"}'}))
        self.assertEqual(events.parse_answer(events.final), '{"answer":"好了"}')
        self.assertEqual(events.turn, 2)
        self.assertIn('第 2 轮第 1 步', events.progress, '进度要能从 phase/turn/step 取到')

    def test_a_turn_that_does_not_complete_still_fails(self):
        events = workbench.RunEvents(cwd='/w')
        events.feed(json.dumps({'type': 'session', 'sessionId': 's1', 'cwd': '/w'}))
        events.feed(json.dumps({'type': 'status', 'phase': 'turn_start', 'turn': 1}))
        with self.assertRaises(RuntimeError):
            events.feed(json.dumps({'type': 'status', 'phase': 'turn_end', 'turn': 1,
                                    'reason': {'kind': 'interrupted'}}))


class TruncatedToolCallTests(unittest.TestCase):
    """#10：被 DSH 按 8 KiB 截断的事件，尾部可能藏着被禁命令 → 失败关闭。"""

    def test_a_truncated_tool_call_is_a_policy_violation(self):
        events = workbench.RunEvents(cwd='/w')
        events.feed(json.dumps({'type': 'session', 'sessionId': 's1', 'cwd': '/w'}))
        with self.assertRaises(workbench.PolicyViolation) as caught:
            events.feed(json.dumps({'type': 'tool_call', 'tool': 'bash', 'truncated': True,
                                    'input': {'command': 'python3 build.py'}}))
        self.assertEqual(getattr(caught.exception, 'reason', None), 'TruncatedToolCall')
        self.assertIn('TruncatedToolCall', events.violations)


class AnswerToleranceTests(unittest.TestCase):
    """#11：回话端不再强制 JSON，`finalize_reply` 的 prose 兜底才可达。"""

    def test_plain_prose_is_accepted_by_the_events_layer(self):
        text = '好的，我查过了，结论是今天没有新工单。'
        self.assertEqual(workbench.answer_of(text), text)
        self.assertEqual(consumer_safety.finalize_reply(text)['answer'], text)

    def test_a_json_looking_answer_is_still_validated(self):
        with self.assertRaises(ValueError):
            workbench.answer_of('{"answer": ""}')


class CredentialPathTests(unittest.TestCase):
    """#12：本仓自己的 DSH 凭证路径必须被密钥规则拦下。"""

    def test_dsh_credentials_are_blocked(self):
        for path in ('~/.dsh/.credentials.yaml', '/Users/someone/.dsh/auth.json',
                     '/home/x/.dsh/.credentials.yaml'):
            self.assertTrue(consumer_safety.blocked_path(path), path)

    def test_reading_them_through_a_command_is_blocked(self):
        for command in ('cat ~/.dsh/.credentials.yaml', 'sed -n 1,20p /Users/someone/.dsh/auth.json'):
            self.assertTrue(consumer_safety.blocked_command(command), command)


class SideEffectInjectionTests(unittest.TestCase):
    """#4：正文相同、副作用不同的多对象 → 失败关闭；教材只从本人私聊学。"""

    def test_conflicting_side_effects_are_rejected(self):
        text = ('{"answer":"好的","teach":{"kind":"style","text":"以后先给结论"}}'
                ' 另外 {"answer":"好的"}')
        with self.assertRaises(ValueError) as caught:
            consumer_safety.parse_answer_json(text)
        self.assertIn('side effects', str(caught.exception))

    def test_a_single_object_with_side_effects_is_still_fine(self):
        value = consumer_safety.finalize_reply(
            '{"answer":"好的","teach":{"kind":"style","text":"以后先给结论"}}')
        self.assertIsNotNone(value['teach'])

    def test_the_model_cannot_reopen_a_task(self):
        """#2：模型写回 open 会被丢弃（只允许 running/blocked/done/failed）。"""
        update = consumer_safety.normalize_task_update({'id': 'tsk_abcdef123456',
                                                        'state': 'open'})
        self.assertNotIn('state', update)
        for state in consumer_safety.TASK_UPDATE_STATES:
            self.assertIn('state', consumer_safety.normalize_task_update(
                {'id': 'tsk_abcdef123456', 'state': state}))


class ApprovalQueueTests(unittest.TestCase):
    """#3：待批只有一个队列（编号与列表同源）。"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / 'state.sqlite3')
        self.addCleanup(self.store.close)

    def test_approved_cards_leave_the_queue(self):
        first = self.store.draft_task('oc_a', '活一', 100, origin_mid='om_1')
        second = self.store.draft_task('oc_a', '活二', 101, origin_mid='om_2')
        self.assertEqual([t['id'] for t in self.store.approval_queue()], [first['id'], second['id']])
        self.store.approve_task(first['id'], approval_mid='om_ok', approval_kind='quoted',
                                hints_text='做', now=110)
        self.assertEqual([t['id'] for t in self.store.approval_queue()], [second['id']],
                         '批过的卡不许再占编号（否则 `执行 1` 批错东西）')


class OutcomeUnknownTests(unittest.TestCase):
    """#5：结果未知的消息必须能关单，且不会被心跳每拍打回。"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = Store(Path(folder.name) / 'state.sqlite3')
        self.addCleanup(self.store.close)

    def test_an_unknown_outcome_is_visible_and_closeable(self):
        now = time.time()
        self.store.connection.execute(
            "INSERT INTO inbox(id,state,received_at,chat_id,text,raw_json)"
            " VALUES ('om_u','needs_attention',?,'oc_x','q','{}')", (now,))
        self.store.connection.commit()
        row = self.store.append_outbox('om_u', 'reply', body='hi', dedupe_uuid='u1')
        row_id = row[0]
        self.store.connection.execute(
            "UPDATE outbox SET state='outcome_unknown' WHERE row_id=?", (row_id,))
        self.store.connection.execute(
            "UPDATE inbox SET state='reply_queued' WHERE id='om_u'")
        self.store.connection.commit()
        items = self.store.attention_items()
        self.assertIn(row_id, [item['row_id'] for item in items['outbox']],
                      '结果未知的行必须出现在待人工里，否则没人能处理')
        closed = self.store.close_outbox(row_id, 'operator checked', now)
        self.assertTrue(closed['ok'], closed)
        # 心跳再跑几拍，不许把已关的消息打回待人工
        for _ in range(3):
            self.store.recover(now + 10)
        self.assertEqual(self.store.get_message('om_u')['state'], 'completed')


class SchemaDirectionTests(unittest.TestCase):
    """#15/#16：装/回滚都要双向校验 schema，不一致就拒绝而不是撞崩溃循环。"""

    def test_installing_old_code_on_a_newer_database_is_refused(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = Path(folder.name)
        database = home / 'state.sqlite3'
        connection = sqlite3.connect(str(database))
        connection.execute('CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)')
        connection.execute('PRAGMA user_version=%d' % (Store.SCHEMA_VERSION + 1))
        connection.commit()
        connection.close()
        with self.assertRaises(RuntimeError) as caught:
            install._guard_state_schema(ROOT, home)
        self.assertIn('装旧代码', str(caught.exception))

    def test_rollback_to_an_incompatible_schema_is_refused(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = Path(folder.name)
        database = home / 'state.sqlite3'
        connection = sqlite3.connect(str(database))
        connection.execute('PRAGMA user_version=%d' % Store.SCHEMA_VERSION)
        connection.commit()
        connection.close()
        release = home / 'releases' / ('a' * 16)
        (release / 'bridge').mkdir(parents=True)
        (release / 'bridge' / 'store.py').write_text('SCHEMA_VERSION = 11\n')
        with self.assertRaises(SystemExit) as caught:
            cli._require_schema_compatible(home, release, 'a' * 16)
        self.assertIn('连库一起退', str(caught.exception))


class MigrationLivenessTests(unittest.TestCase):
    """#17：服务在跑时迁移脚本必须拒绝。"""

    def test_a_live_service_blocks_the_migration(self):
        spec = importlib.util.spec_from_file_location(
            'migrate_outbox_v12_guard', ROOT / 'tools' / 'migrate-outbox-v12.py')
        tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(tool)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = Path(folder.name)
        database = home / 'state.sqlite3'
        connection = sqlite3.connect(str(database))
        connection.execute('CREATE TABLE outbox (row_id INTEGER PRIMARY KEY)')
        connection.execute('PRAGMA user_version=11')
        connection.commit()
        connection.close()
        (home / 'status.json').write_text(json.dumps({'heartbeat_at': time.time()}))
        tool.DB_PATH = str(database)
        with self.assertRaises(tool.MigrationError) as caught:
            tool.preflight(connection if False else sqlite3.connect(str(database),
                                                                    isolation_level=None))
        self.assertIn('服务还在跑', str(caught.exception))


class EndpointKindTests(unittest.TestCase):
    """#14：结局词表与 WorkResult.kind 必须是同一份。"""

    def test_kind_tables_are_the_same_set(self):
        self.assertEqual(set(report.KIND_LINES), set(workbench.RESULT_KINDS))
        for kind in workbench.RESULT_KINDS:
            self.assertTrue(report.line_for(kind), kind)

    def test_model_text_with_identifiers_no_longer_kills_the_summary(self):
        body = report.group_done(answer='迁移完成，schema 已更新，outbox 已核对，审计通过',
                                 artifacts=[], space='/w', files_out=0)
        self.assertIn('迁移完成', body, '中文人话要留着')
        self.assertNotIn('outbox', body, '拉丁内部标识符要摘掉')
        # 模板门禁（speakable）只约束模板；模型正文允许出现中文技术词，
        # 这正是修法要的语义：不许因为一个词把整条消息丢掉。
        self.assertTrue(report.speakable('这件活干完了。'))


if __name__ == '__main__':
    unittest.main()
