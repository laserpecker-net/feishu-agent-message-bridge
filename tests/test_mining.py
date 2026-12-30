# -*- coding: utf-8 -*-
"""M-01 知识挖掘 + 人审工具的判据（KS-MINING §3/§8）。

两条底线：**只挖主人相关问答**、**机密/隐私整条丢弃**；再加一条：**不允许自动写 KS**
（accept 是唯一出口，且必须人执行）。

夹具是 6 条合成事件：正常问答 / 含手机号 / 含 sk- / 含报价 / 群聊他人 / 无 reply。
全部用一眼假的占位值（`ou_test…`、`13800138000`、`sk-abcdefgh`），避免门禁文件自己带真值。
"""
import io
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from bridge.store import Store  # noqa: E402
from bridge import knowledge_miner as core  # noqa: E402
from bridge.knowledge_miner import assign_buckets  # noqa: E402
from bridge.knowledge_quality import apply_scores as apply_knowledge_scores  # noqa: E402
from tests.company_double import FakeCompany, installed  # noqa: E402
from tools import mine_teachings as miner  # noqa: E402
from tools import review_candidates as review  # noqa: E402

OWNER = 'ou_testowner0000000000000000'      # 含字母，不是 32-hex，卫生门禁放行
OTHER = 'ou_testother00000000000000000'
CHAT_P2P = 'oc_testp2p000000000000000000'
CHAT_GROUP = 'oc_testgroup00000000000000000'

NORMAL_Q = '公司报销审批走哪个系统提交材料'
NORMAL_A = '报销审批走财务系统：先在 OA 提申请，再把发票交到财务窗口，一般两个工作日到账。'
CANDIDATE_TEXT = '报销审批走财务系统：先在 OA 提申请，再把发票交到财务窗口。'


class MiningFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.home = root / 'home'
        self.home.mkdir()
        (self.home / 'config.json').write_text(
            json.dumps({'target_open_id': OWNER}), encoding='utf-8')
        from bridge import teach
        teach.write_config(self.home, teach.default_channel(CHAT_P2P, 1))
        self.db_path = self.home / 'state.sqlite3'
        self.repo = root / 'repo'
        self.repo.mkdir()
        self.now = time.time()
        self.store = Store(self.db_path)
        self.addCleanup(self.store.close)
        self.event_ids = self.seed_events()
        # 授权 fixture：所有矿工用例默认 authorized；拒绝路径单独把 allowed 置 False。
        self.company = FakeCompany(permitted=True, content='[]')
        company_context = installed(self.company)
        company_context.__enter__()
        self.addCleanup(company_context.__exit__, None, None, None)

    # -- 造数 ---------------------------------------------------------------

    def add_event(self, mid, text, *, sender, chat_type='p2p', chat_id=CHAT_P2P,
                  answer=None, acked_at=None):
        reply = None
        if answer is not None:
            uuid = 'uuid-%s' % mid
            with self.store._transaction() as db:
                db.execute("""INSERT INTO outbox(uuid, chat_id, kind, body, created_at)
                              VALUES(?,?,?,?,?)""", (uuid, chat_id, 'reply', answer, self.now))
            reply = {'via': 'dsh', 'uuid': uuid}
        payload = {'message_id': mid, 'chat_id': chat_id, 'sender_id': sender,
                   'sender_type': 'user', 'text': text, 'chat_type': chat_type}
        if reply is not None:
            payload['reply'] = reply
        with self.store._transaction() as db:
            cursor = db.execute("""INSERT INTO events(kind, dedupe_key, payload, created_at,
                                                      state, acked_at)
                                   VALUES('message', ?, ?, ?, 'done', ?)""",
                                ('message:' + mid, json.dumps(payload, ensure_ascii=False),
                                 self.now, acked_at if acked_at is not None else self.now))
            return cursor.lastrowid

    def seed_events(self):
        ids = {}
        ids['normal'] = self.add_event('om_normal', NORMAL_Q, sender=OWNER, answer=NORMAL_A)
        ids['phone'] = self.add_event('om_phone', '这个对接人电话是多少来着', sender=OWNER,
                                      answer='他的手机号是 13800138000，有事直接打。')
        ids['secret'] = self.add_event('om_secret', '接口调试用的 key 是多少', sender=OWNER,
                                       answer='sk-abcdefgh')
        ids['biz'] = self.add_event('om_biz', '这份报价单按几折算给客户', sender=OWNER,
                                    answer='按报价的折扣走，底价不能让。')
        ids['group_other'] = self.add_event('om_group', '帮我看看这个包装尺寸对不对',
                                            sender=OTHER, chat_type='group',
                                            chat_id=CHAT_GROUP, answer='尺寸按毫米单位填。')
        ids['no_reply'] = self.add_event('om_noreply', '明天几点的会', sender=OWNER,
                                         answer=None)
        return ids

    def mine(self, **kwargs):
        options = dict(days=30, dry_run=False, repo=self.repo)
        options.update(kwargs)
        return miner.mine(self.db_path, self.home, **options)


class FilterAndPipelineTests(MiningFixture):
    def fake_llm(self, evidence_id):
        calls = []

        def call(home, pairs, timeout=None):
            calls.append(pairs)
            return [{'name': '报销审批路径',
                     'text': CANDIDATE_TEXT,
                     'kind': 'pointer', 'expose': 'know', 'confidence': 0.8,
                     'evidence_event_ids': [evidence_id],
                     'reason': '流程可复用'}]

        call.calls = calls
        return call

    def test_mine_filters_and_counts(self):
        fake = self.fake_llm(self.event_ids['normal'])
        with patch.object(core, 'call_llm', fake):
            stats, candidates = self.mine()
        self.assertEqual(stats['scanned'], 6)
        self.assertEqual(stats['owner_questions'], 5)
        self.assertEqual(stats['eligible_pairs'], 1)
        skipped = stats['skipped']
        self.assertEqual(skipped['pii'], 1)
        self.assertEqual(skipped['hard_secret'], 1)
        self.assertEqual(skipped['sensitive_biz'], 1)
        self.assertEqual(skipped['group_other'], 1)
        self.assertEqual(skipped['no_reply'], 1)
        self.assertEqual(skipped['sender_not_owner'], 0)
        self.assertEqual(stats['candidates'], 1)
        self.assertEqual(len(candidates), 1)
        self.assertTrue(fake.calls, '正常问答必须被送去提炼')
        self.assertEqual([pair['event_id'] for pair in fake.calls[0]], [self.event_ids['normal']])
        row = candidates[0]
        self.assertEqual(row['status'], 'pending')
        # 生成器落盘前必须用同一个打分函数打上价值分（KS-INGEST §4.3）
        self.assertIn('value_score', row)
        self.assertIn('score_parts', row)
        self.assertTrue(0.0 <= row['value_score'] <= 1.0)
        self.assertIn('value_tiers', stats)
        # §4.7：生成器落盘时也要算 K
        self.assertIn('knowledge_score', row)
        self.assertIn('k_parts', row)
        self.assertIn('quality_tier', row)
        self.assertEqual(row['kind'], 'pointer')
        self.assertEqual(row['expose'], 'know')
        self.assertEqual(row['evidence_event_ids'], [self.event_ids['normal']])
        self.assertEqual(row['source_message_ids'], ['om_normal'])
        self.assertTrue(row['id'].startswith('c-'))
        output = Path(stats['output'])
        self.assertTrue(output.is_file())
        self.assertEqual(oct(output.stat().st_mode & 0o777), '0o600')
        # 证据 event 必须真的能在库里查到（KS-MINING §8.3）
        with sqlite3.connect(self.db_path) as connection:
            hit = connection.execute('SELECT COUNT(*) FROM events WHERE id IN (%s)'
                                     % ','.join('?' for _ in row['evidence_event_ids']),
                                     row['evidence_event_ids']).fetchone()[0]
        self.assertEqual(hit, 1)

    def test_candidate_file_has_zero_filter_hits(self):
        with patch.object(core, 'call_llm', self.fake_llm(self.event_ids['normal'])):
            stats, _candidates = self.mine()
        lines = Path(stats['output']).read_text(encoding='utf-8').splitlines()
        self.assertTrue(lines)
        for line in lines:
            row = json.loads(line)
            self.assertEqual(miner.filter_hits(row['name'] + '\n' + row['text']), [],
                             '候选文件里出现了机密/隐私命中：%r' % row['id'])

    def test_candidate_filtered_text_is_dropped_even_if_model_returns_it(self):
        """模型把"报价"写进候选：候选层再扫一遍必须丢掉（不能只靠 Q&A 层）。"""
        bad = self.fake_llm(self.event_ids['normal'])

        def dirty(home, pairs, timeout=None):
            return [{'name': '报价口径', 'text': '给客户的报价按底价的九折执行，不要外传。',
                     'kind': 'fact', 'expose': 'know', 'confidence': 0.9,
                     'evidence_event_ids': [self.event_ids['normal']], 'reason': 'x'}]

        with patch.object(core, 'call_llm', dirty):
            stats, candidates = self.mine()
        self.assertEqual(candidates, [])
        self.assertEqual(stats['candidates'], 0)
        self.assertEqual(stats['dropped_candidates']['invalid'], 1)
        self.assertEqual(stats['dropped_candidates']['filtered'], 1)
        bad  # 保持引用，说明两种输出都覆盖了

    def test_dry_run_makes_no_model_call_and_writes_nothing(self):
        stats, candidates = self.mine(dry_run=True)
        self.assertEqual(self.company.complete_calls, [])
        self.assertEqual(candidates, [])
        self.assertEqual(stats['dry_run'], True)
        self.assertEqual(stats['candidates'], 0)
        self.assertIsNone(stats['output'])
        self.assertEqual(stats['skipped']['pii'], 1)
        self.assertEqual(stats['skipped']['hard_secret'], 1)
        self.assertFalse((self.repo / 'var').exists(), 'dry-run 不该创建任何目录/文件')

    def test_company_failure_is_reported_without_leaking_raw_error(self):
        self.company.error = ValueError('模型未配置：请让管理员在 company 侧启用 mining')
        stats, candidates = self.mine()
        self.assertEqual(candidates, [])
        self.assertEqual(stats['state'], 'error')
        self.assertIn('模型未配置', stats['error'])
        self.assertEqual(len(self.company.complete_calls), 1)
        self.assertEqual(self.company.complete_calls[0]['purpose'], 'mining')

    def test_unauthorized_does_not_scan_or_call_model(self):
        self.company.allowed = False
        stats, candidates = self.mine()
        self.assertEqual(stats['state'], 'unauthorized')
        self.assertEqual(stats['scanned'], 0)
        self.assertEqual(candidates, [])
        self.assertEqual(self.company.complete_calls, [])
        self.assertIn('未授权', stats['error'])
        self.assertIn((str(self.home), 'mining'), self.company.permitted_calls)

    def test_mine_routes_through_company_complete_with_mining_purpose(self):
        self.company.content = json.dumps([{
            'name': '报销审批路径', 'text': CANDIDATE_TEXT, 'kind': 'pointer',
            'expose': 'know', 'confidence': 0.8,
            'evidence_event_ids': [self.event_ids['normal']], 'reason': '流程可复用'}], ensure_ascii=False)
        stats, candidates = self.mine()
        self.assertEqual(stats['state'], 'ok')
        self.assertEqual(len(candidates), 1)
        self.assertEqual(len(self.company.complete_calls), 1)
        call = self.company.complete_calls[0]
        self.assertEqual(call['purpose'], 'mining')
        self.assertEqual(call['home'], str(self.home))
        self.assertEqual(call['messages'][0]['role'], 'system')
        self.assertIn('event_id', call['messages'][1]['content'])

    def test_owner_group_question_is_skipped_unless_include_group(self):
        self.add_event('om_owner_group', '群里问一下这个流程该找谁审批', sender=OWNER,
                       chat_type='group', chat_id=CHAT_GROUP, answer='找财务审批。')
        stats, _candidates = self.mine(dry_run=True)
        self.assertEqual(stats['skipped']['group_not_allowed'], 1)
        stats2, _candidates2 = self.mine(dry_run=True, include_group=True)
        self.assertEqual(stats2['skipped']['group_not_allowed'], 0)
        self.assertEqual(stats2['eligible_pairs'], 2)

    def test_llm_output_without_evidence_is_dropped(self):
        def no_evidence(home, pairs, timeout=None):
            return [{'name': '报销流程', 'text': CANDIDATE_TEXT, 'kind': 'pointer',
                     'expose': 'know', 'confidence': 0.8,
                     'evidence_event_ids': [999999], 'reason': '编的'}]

        with patch.object(core, 'call_llm', no_evidence):
            stats, candidates = self.mine()
        self.assertEqual(candidates, [])
        self.assertEqual(stats['dropped_candidates']['invalid'], 1)


class CandidateFileTests(MiningFixture):
    def write_candidate(self, **overrides):
        row = {'id': 'c-test-0001', 'name': '报销审批路径', 'text': CANDIDATE_TEXT,
               'kind': 'pointer', 'expose': 'know', 'confidence': 0.8,
               'evidence_event_ids': [self.event_ids['normal']],
               'source_message_ids': ['om_normal'], 'source_chat_ids': [CHAT_P2P],
               'created_ms': int(self.now * 1000), 'status': 'pending', 'ks_id': None,
               'reason': '流程可复用', 'model': 'test'}
        row.update(overrides)
        assign_buckets([row])  # D1：候选必须先过闸门/打分/分桶，accept 才收
        apply_knowledge_scores([row])  # §4.7 K 闸门
        path = self.repo / 'var' / 'candidates' / 'ks-mine-20260101.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(row, ensure_ascii=False) + '\n', encoding='utf-8')
        return path, row

    def run_review(self, path, argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with patch.object(review, 'REPO', self.repo), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                code = review.main(['--file', str(path), '--home', str(self.home),
                                    '--db', str(self.db_path)] + list(argv)) or 0
            except SystemExit as exit_error:
                code = exit_error.code if isinstance(exit_error.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def test_accept_uses_shared_teach_and_writes_back(self):
        path, _row = self.write_candidate()
        calls = []

        def fake_share(home, **kwargs):
            calls.append(kwargs)
            return {'state': 'ok', 'id': 'k-mined-1', 'deduped': False,
                    'owner_name': '示例成员'}

        with patch.object(review.shared_teach, 'share_teaching', fake_share):
            code, out, _err = self.run_review(path, ['accept', '1', '--yes'])
        self.assertEqual(code, 0, out)
        self.assertEqual(len(calls), 1)
        kwargs = calls[0]
        self.assertEqual(kwargs['kind'], 'pointer')
        self.assertEqual(kwargs['name'], '报销审批路径')
        self.assertEqual(kwargs['text'], CANDIDATE_TEXT)
        self.assertEqual(kwargs['scope'], 'company')
        self.assertEqual(kwargs['expose'], 'know')
        self.assertEqual(kwargs['source']['kind'], 'feishu_msg')
        self.assertEqual(kwargs['source']['ref'], 'om_normal')
        row = json.loads(Path(path).read_text(encoding='utf-8').splitlines()[0])
        self.assertEqual(row['status'], 'accepted')
        self.assertEqual(row['ks_id'], 'k-mined-1')
        # 再 accept 一次不许重复写
        with patch.object(review.shared_teach, 'share_teaching', fake_share):
            code2, out2, _err2 = self.run_review(path, ['accept', '1', '--yes'])
        self.assertEqual(code2, 0)
        self.assertEqual(len(calls), 1, '已经 accept 过的候选不许重复写 KS')

    def test_accept_requires_yes_on_non_tty(self):
        path, _row = self.write_candidate()
        with patch.object(review.sys.stdin, 'isatty', return_value=False):
            code, _out, err = self.run_review(path, ['accept', '1'])
        self.assertEqual(code, 2)
        self.assertIn('--yes', err)

    def test_accept_refuses_candidate_with_sensitive_text(self):
        path, _row = self.write_candidate(text='给客户的报价按底价的九折执行，不要外传。')
        calls = []
        with patch.object(review.shared_teach, 'share_teaching',
                          side_effect=lambda home, **kwargs: calls.append(kwargs)):
            code, _out, err = self.run_review(path, ['accept', '1', '--yes'])
        self.assertEqual(code, 2)
        self.assertIn('闸门', err)  # "底价"命中成本类硬闸门（D1-1）
        self.assertEqual(calls, [])

    def test_reject_writes_reason(self):
        path, _row = self.write_candidate()
        code, out, _err = self.run_review(path, ['reject', '1', '--reason', '一次性问题'])
        self.assertEqual(code, 0, out)
        row = json.loads(Path(path).read_text(encoding='utf-8').splitlines()[0])
        self.assertEqual(row['status'], 'rejected')
        self.assertIn('一次性问题', row['reason'])

    def test_list_and_show(self):
        path, _row = self.write_candidate()
        code, out, _err = self.run_review(path, ['list', '--pending'])
        self.assertEqual(code, 0)
        self.assertIn('报销审批路径', out)
        code2, out2, _err2 = self.run_review(path, ['show', '1'])
        self.assertEqual(code2, 0)
        self.assertIn('证据原文', out2)
        self.assertIn(NORMAL_Q, out2)  # show 是本地终端人审，允许看原文


class ReviewFileSelectionTests(unittest.TestCase):
    """M-02：候选文件默认选择（多文件必须显式 --file）+ accept 前打印目标 + --all 批量。"""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / 'repo'
        self.home = root / 'home'
        self.home.mkdir()
        (self.repo / 'var' / 'candidates').mkdir(parents=True)

    def write_file(self, name, rows):
        assign_buckets(rows)  # D1：候选先过闸门/打分/分桶
        apply_knowledge_scores(rows)  # §4.7 K 闸门
        path = self.repo / 'var' / 'candidates' / name
        path.write_text('\n'.join(json.dumps(row, ensure_ascii=False) for row in rows) + '\n',
                        encoding='utf-8')
        return path

    def row(self, name='报销流程', text=None, **overrides):
        item = {'id': 'c-test', 'name': name,
                'text': text or '报销审批走财务系统：先在 OA 提申请，再把发票交到财务窗口。',
                'kind': 'fact', 'expose': 'know', 'confidence': 0.8,
                'evidence_event_ids': [], 'evidence_refs': ['evt#0'],
                'source_message_ids': ['om_test'], 'created_ms': 1,
                'status': 'pending', 'ks_id': None, 'reason': '流程'}
        item.update(overrides)
        return item

    def run_review(self, argv, isatty=False):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with patch.object(review, 'REPO', self.repo), \
                patch.object(review.sys.stdin, 'isatty', return_value=isatty), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                code = review.main(['--home', str(self.home)] + list(argv)) or 0
            except SystemExit as exit_error:
                code = exit_error.code if isinstance(exit_error.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def test_multiple_candidate_files_require_explicit_file(self):
        self.write_file('ks-mine-20260101.jsonl', [self.row()])
        self.write_file('ks-sheet-20260101.jsonl', [self.row('LX2套装')])
        code, _out, err = self.run_review(['list'])
        self.assertEqual(code, 2)
        self.assertIn('--file', err)
        self.assertIn('ks-mine-20260101.jsonl', err)
        self.assertIn('ks-sheet-20260101.jsonl', err)

    def test_single_candidate_file_is_auto_selected(self):
        self.write_file('ks-sheet-20260101.jsonl', [self.row('LX2套装')])
        code, out, _err = self.run_review(['list'])
        self.assertEqual(code, 0)
        self.assertIn('目标文件：', out)
        self.assertIn('ks-sheet-20260101.jsonl', out)

    def test_no_candidate_files_is_an_error(self):
        code, _out, err = self.run_review(['list'])
        self.assertEqual(code, 2)
        self.assertIn('找不到候选文件', err)

    def test_accept_prints_target_file_and_count(self):
        path = self.write_file('ks-sheet-20260101.jsonl',
                               [self.row('A'),
                                self.row('B', text='发票抬头按合同主体填写，跨月报销要附说明。')])
        calls = []

        def fake_share(home, **kwargs):
            calls.append(kwargs)
            return {'state': 'ok', 'id': 'k-1', 'deduped': False, 'owner_name': '示例成员'}

        with patch.object(review.shared_teach, 'share_teaching', fake_share):
            code, out, _err = self.run_review(['accept', '1', '--yes'])
        self.assertEqual(code, 0, out)
        self.assertIn('目标文件：', out)
        self.assertIn('共 2 条候选', out)
        self.assertEqual(len(calls), 1)
        rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(rows[0]['status'], 'accepted')
        self.assertEqual(rows[1]['status'], 'pending')

    def test_accept_all_writes_every_pending(self):
        path = self.write_file('ks-sheet-20260101.jsonl',
                               [self.row('A'), self.row('B', status='rejected'),
                                self.row('C', text='发票抬头按合同主体填写，跨月报销要附说明。')])
        calls = []

        def fake_share(home, **kwargs):
            calls.append(kwargs)
            return {'state': 'ok', 'id': 'k-%d' % len(calls), 'deduped': False,
                    'owner_name': '示例成员'}

        with patch.object(review.shared_teach, 'share_teaching', fake_share):
            code, out, _err = self.run_review(['accept', '--all', '--yes'])
        self.assertEqual(code, 0, out)
        self.assertEqual(len(calls), 2, '只应接受 pending 的两条')
        rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual([row['status'] for row in rows],
                         ['accepted', 'rejected', 'accepted'])

    def test_accept_all_requires_yes_on_non_tty(self):
        self.write_file('ks-sheet-20260101.jsonl', [self.row('A')])
        calls = []
        with patch.object(review.shared_teach, 'share_teaching',
                          side_effect=lambda home, **kwargs: calls.append(kwargs)):
            code, _out, err = self.run_review(['accept', '--all'], isatty=False)
        self.assertEqual(code, 2)
        self.assertIn('--yes', err)
        self.assertEqual(calls, [])

    def test_accept_all_skips_blocked_rows(self):
        # D1-1：blocked 行 `accept --all` 永不写入；同批推荐行照常写。
        path = self.write_file('ks-sheet-20260101.jsonl',
                               [self.row('A'), self.row('B', text='联系电话 13800138000')])
        calls = []

        def fake_share(home, **kwargs):
            calls.append(kwargs['name'])
            return {'state': 'ok', 'id': 'k-%d' % len(calls), 'deduped': False,
                    'owner_name': '示例成员'}

        with patch.object(review.shared_teach, 'share_teaching', fake_share):
            code, out, _err = self.run_review(['accept', '--all', '--yes'])
        self.assertEqual(code, 0, out)
        self.assertEqual(len(calls), 1)
        rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(rows[0]['status'], 'accepted')
        # 没被 accept 的 blocked 行：bucket 是 blocked，但 status 仍是 pending（可重判）
        self.assertEqual(rows[1]['bucket'], 'blocked')
        self.assertEqual(rows[1].get('status', 'pending'), 'pending')

    def test_accept_needs_index_or_all(self):
        self.write_file('ks-sheet-20260101.jsonl', [self.row('A')])
        code, _out, err = self.run_review(['accept', '--yes'])
        self.assertEqual(code, 2)
        self.assertIn('--all', err)


    def test_accept_payload_quality_includes_roi_snapshot(self):
        row = self.row('报销流程')
        row['source_doc'] = {'token': 'doc-1', 'title': '文档'}
        self.write_file('ks-sheet-20260101.jsonl', [row])
        roi_dir = self.repo / 'var' / 'roi'
        roi_dir.mkdir(parents=True)
        (roi_dir / 'latest.json').write_text(json.dumps({
            'profile_hash': 'abc123def456', 'generated_ms': 1,
            'sources': [{'id': 'queue:文档', 'type': 'doc', 'title': '文档',
                         'ref': 'doc-1', 'value': 0.4, 'cost': 0.2, 'roi': 2.0,
                         'tier': 'A', 'computed_at': 123, 'profile_hash': 'abc123def456'}]}),
            encoding='utf-8')
        calls = []

        def fake_share(home, **kwargs):
            calls.append(kwargs)
            return {'state': 'ok', 'id': 'k-1', 'deduped': False, 'owner_name': '示例成员'}

        with patch.object(review.shared_teach, 'share_teaching', fake_share):
            code, out, _err = self.run_review(['accept', '1', '--yes'])
        self.assertEqual(code, 0, out)
        quality = calls[0]['source']['quality']
        self.assertEqual(set(quality), {'s_prime', 'bucket', 'formula_ver', 'k', 'tier',
                                'k_parts', 'roi'})
        self.assertEqual(quality['roi'], {'value': 0.4, 'cost': 0.2, 'roi': 2.0, 'tier': 'A',
                                          'computed_at': 123,
                                          'profile_hash': 'abc123def456'})
        self.assertIsInstance(quality['s_prime'], float)

    def test_accept_quality_roi_null_when_no_latest_file(self):
        row = self.row('报销流程')
        row['source_doc'] = {'token': 'doc-1', 'title': '文档'}
        self.write_file('ks-sheet-20260101.jsonl', [row])
        calls = []

        def fake_share(home, **kwargs):
            calls.append(kwargs)
            return {'state': 'ok', 'id': 'k-1', 'deduped': False, 'owner_name': '示例成员'}

        with patch.object(review.shared_teach, 'share_teaching', fake_share):
            code, _out, _err = self.run_review(['accept', '1', '--yes'])
        self.assertEqual(code, 0)
        self.assertIsNone(calls[0]['source']['quality']['roi'])

    def test_accept_no_roi_flag_writes_null_roi(self):
        row = self.row('报销流程')
        row['source_doc'] = {'token': 'doc-1', 'title': '文档'}
        self.write_file('ks-sheet-20260101.jsonl', [row])
        roi_dir = self.repo / 'var' / 'roi'
        roi_dir.mkdir(parents=True)
        (roi_dir / 'latest.json').write_text(json.dumps({
            'sources': [{'id': 'q', 'ref': 'doc-1', 'value': 1, 'cost': 1, 'roi': 1,
                         'tier': 'B', 'computed_at': 1, 'profile_hash': 'x'}]}),
            encoding='utf-8')
        calls = []

        def fake_share(home, **kwargs):
            calls.append(kwargs)
            return {'state': 'ok', 'id': 'k-1', 'deduped': False, 'owner_name': '示例成员'}

        with patch.object(review.shared_teach, 'share_teaching', fake_share):
            code, _out, _err = self.run_review(['accept', '1', '--no-roi', '--yes'])
        self.assertEqual(code, 0)
        self.assertIsNone(calls[0]['source']['quality']['roi'])


class CompanyChannelTests(unittest.TestCase):
    """模型通道只剩 company.complete：不接受任意 base/key，未知 purpose 直接拒绝。"""

    def test_complete_rejects_unknown_purpose_before_calling_company(self):
        from bridge import knowledge_miner as km
        with tempfile.TemporaryDirectory() as folder:
            fake = FakeCompany()
            with installed(fake):
                with self.assertRaises(ValueError):
                    km.complete(folder, 'import', [{'role': 'user', 'content': 'x'}])
        self.assertEqual(fake.complete_calls, [])

    def test_cli_has_no_base_url_or_key_flags(self):
        from tools import mine_teachings as cli
        for flag in ('--base-url', '--api-key-env', '--model'):
            with self.assertRaises(SystemExit):
                cli.parse_args([flag, 'x'])

    def test_mine_signature_has_no_credential_or_endpoint_parameters(self):
        import inspect
        from bridge import knowledge_miner as km
        parameters = set(inspect.signature(km.mine).parameters)
        self.assertFalse(parameters & {'base_url', 'api_key', 'model'})

    def test_permitted_fails_closed_without_company_module(self):
        import bridge
        import sys
        from bridge import knowledge_miner as km
        with tempfile.TemporaryDirectory() as folder:
            old_module = sys.modules.pop('bridge.company', None)
            old_attr = getattr(bridge, 'company', None)
            had_attr = hasattr(bridge, 'company')
            if had_attr:
                delattr(bridge, 'company')
            try:
                self.assertFalse(km.permitted(folder, 'mining'))
            finally:
                if old_module is not None:
                    sys.modules['bridge.company'] = old_module
                if had_attr:
                    bridge.company = old_attr


class CandidateMergeTests(unittest.TestCase):
    """同日重导/重挖不许把已 accept 的回填冲掉（圆桌 A1）。"""

    def test_rewriting_a_day_file_keeps_accepted_status(self):
        from bridge import knowledge_miner as km
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'ks-mine-20261201.jsonl'
            first = [{'text': '甲', 'text_hash': 'h1', 'source_doc': {'ref': 'doc:1'},
                      'status': 'pending'}]
            km._write_candidates(path, first)
            # 模拟 accept 回填
            rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
            rows[0].update({'status': 'accepted', 'ks_id': 'k-abc'})
            path.write_text('\n'.join(json.dumps(row, ensure_ascii=False) for row in rows) + '\n',
                            encoding='utf-8')
            # 同一天重新挖出同一条（pending）→ 合并后必须还是 accepted + ks_id
            km._write_candidates(path, [{'text': '甲', 'text_hash': 'h1',
                                         'source_doc': {'ref': 'doc:1'},
                                         'status': 'pending'}])
            merged = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
            self.assertEqual(merged[0]['status'], 'accepted')
            self.assertEqual(merged[0]['ks_id'], 'k-abc')

    def test_a_brand_new_candidate_is_not_forced_to_accepted(self):
        from bridge import knowledge_miner as km
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'ks-mine-20261201.jsonl'
            km._write_candidates(path, [{'text': '甲', 'text_hash': 'h1',
                                         'source_doc': {'ref': 'doc:1'}, 'status': 'pending'}])
            km._write_candidates(path, [{'text': '乙', 'text_hash': 'h2',
                                         'source_doc': {'ref': 'doc:1'}, 'status': 'pending'}])
            merged = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
            self.assertEqual(merged[0]['status'], 'pending')
