# -*- coding: utf-8 -*-
"""D1 v2 闸门/配额/去重/排序分/账本 的判据（KS-INGEST §4.3 v2，2026-11-30 圆桌定稿）。

这组测试钉的是**客户端决策**，不是数字巧合：
- 硬闸门（blocked）先于打分：密钥/PII/成本毛利薪酬/客户名单/佣金/返点/分成比例/结佣；
- 每批推荐 = Top-N 配额（N=min(20,max(5,ceil(0.1·pending)))），其余 backlog；
- 去重：同文→duplicate；自由文本近似且同 topic_key→near_duplicate；表格行只判同文；
- 排序分只有三项：S′=0.45·可执行性+0.35·具体性+0.20·新近度，且带 formula_ver；
- accept 幂等账本 + 版本校验 + reconcile 对账。
"""

import io
import json
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from bridge import knowledge_miner as core  # noqa: E402
from bridge.knowledge_quality import apply_scores as apply_knowledge_scores  # noqa: E402
from bridge.knowledge_quality import apply_scores as apply_knowledge_scores  # noqa: E402
from tools import candidate_score as score  # noqa: E402
from tools import review_candidates as review  # noqa: E402

NOW = 1_800_000_000_000
DAY = 86400000
COMMAND = '撤回教材用 teach unshare --yes --scope company，参数是 KS 条目 id。'
VAGUE = '有些事情要注意一下，具体情况具体分析。'
DOC_TEXT = '归因数据分三层：点击、订单、结算；规则是每层只做一件事。'


def row(ident, name, text, *, evidence=1, created_days=1, kind='fact',
        source_doc=None, ks_id=None, status='pending', topic_key=None):
    item = {'id': ident, 'name': name, 'text': text, 'kind': kind, 'expose': 'know',
            'confidence': 0.8, 'status': status, 'ks_id': ks_id,
            'evidence_refs': ['evt#%d' % index for index in range(evidence)],
            'evidence_event_ids': [], 'created_ms': NOW - created_days * DAY,
            'reason': '流程', 'source_message_ids': ['om_%s' % ident]}
    if source_doc:
        item['source_doc'] = source_doc
    if topic_key:
        item['topic_key'] = topic_key
    return item


def scored(rows, **kwargs):
    rows = json.loads(json.dumps(rows))
    stats = core.assign_buckets(rows, now_ms=NOW, **kwargs)
    return rows, stats


class GateTests(unittest.TestCase):
    def test_blocked_variants_are_never_scored(self):
        blocked_texts = [
            '接口 key 是 sk-abcdefgh，别外传。',                  # 密钥
            '他的手机号 13800138000，有事直接打。',                # PII
            '这个产品成本 500，毛利 300。',                       # 成本/毛利
            '客服的薪酬与年终奖标准见附表。',                      # 薪酬
            '客户名单和联系方式都在这个表里。',                    # 客户名单
            '佣金按 3% 结算，返点另算。',                          # 佣金/返点
            '分成比例按 4:6，结佣以对账单为准。',                  # 分成比例/结佣
            '这份资料机密，不可外传。',                            # 机密
        ]
        rows = [row('b%d' % index, '条目%d' % index, text)
                for index, text in enumerate(blocked_texts)]
        rows, stats = scored(rows)
        self.assertEqual(stats['blocked'], len(blocked_texts))
        for item in rows:
            # 闸门只写**派生视图**（bucket/blocked_reason），不改审核生命周期 status：
            # 否则一次误判就是永久标记（2026-12-01 圆桌 P0）。
            self.assertEqual(item['bucket'], 'blocked')
            self.assertEqual(item.get('status', 'pending'), 'pending')
            self.assertEqual(item['status'] if 'status' in item else 'pending', 'pending')
            self.assertTrue(item.get('blocked_reason'))
            self.assertNotIn('value_score', item, 'blocked 不许有排序分')
            self.assertNotIn('score_parts', item)

    def test_price_is_not_blocked(self):
        rows, stats = scored([row('s1', '套装', '套装包含 LX2 主机，市场 US，参考在售价 $1599。')])
        self.assertEqual(stats['blocked'], 0)
        self.assertEqual(rows[0]['bucket'], 'recommended')


class BucketAndQuotaTests(unittest.TestCase):
    def test_formula_is_three_terms_and_versioned(self):
        rows, _stats = scored([row('c1', '撤回命令', COMMAND)])
        self.assertEqual(rows[0]['formula_ver'], score.FORMULA_VER)
        self.assertEqual(set(rows[0]['score_parts']), {'exec', 'spec', 'rec'})
        self.assertGreater(rows[0]['score_parts']['exec'], 0.0)

    def test_command_outranks_vague(self):
        rows, _stats = scored([row('cmd', '撤回命令', COMMAND),
                               row('vague', '泛泛提醒', VAGUE)])
        by_id = {item['id']: item for item in rows}
        self.assertGreater(by_id['cmd']['value_score'], by_id['vague']['value_score'])

    def test_quota_top_n_and_backlog(self):
        rows = [row('q%02d' % index, '条目%02d' % index,
                    '步骤 %d：先打开面板，再运行 --check 参数。' % index)
                for index in range(10)]
        rows, stats = scored(rows)
        self.assertEqual(stats['quota_n'], 5)  # ceil(0.1*10)=1 → max(5,1)=5
        self.assertEqual(stats['recommended'], 5)
        self.assertEqual(stats['backlog'], 5)
        self.assertEqual(sum(1 for item in rows if item['bucket'] == 'recommended'), 5)
        for item in rows:
            self.assertIn(item['bucket'], ('recommended', 'backlog'))

    def test_quota_scales_and_caps(self):
        rows = [row('q%03d' % index, '条目%03d' % index, '第 %d 步：运行 --check。' % index)
                for index in range(250)]
        _rows, stats = scored(rows)
        self.assertEqual(stats['quota_n'], 20)  # min(20, ceil(0.1*250)=25) = 20
        self.assertEqual(stats['recommended'], 20)
        self.assertEqual(stats['backlog'], 230)


class DedupeTests(unittest.TestCase):
    def test_same_text_is_duplicate(self):
        rows, stats = scored([row('d1', '同名', DOC_TEXT), row('d2', '同名2', DOC_TEXT)])
        self.assertEqual(rows[0]['bucket'], 'recommended')
        self.assertEqual(rows[1]['bucket'], 'duplicate')
        self.assertEqual(stats['duplicate'], 1)

    def test_near_duplicate_free_text_same_topic(self):
        rows, stats = scored([
            row('n1', '撤回方式', '撤回教材用 teach unshare --yes，先确认条目 id。'),
            row('n2', '撤回方式', '撤回教材用 teach unshare --yes，请先确认条目 id。'),
        ])
        self.assertEqual(rows[0]['bucket'], 'recommended')
        self.assertEqual(rows[1]['bucket'], 'near_duplicate')
        self.assertEqual(stats['near_duplicate'], 1)

    def test_near_duplicate_requires_same_topic(self):
        rows, _stats = scored([
            row('t1', '撤回方式', '撤回教材用 teach unshare --yes，先确认条目 id。'),
            row('t2', '安装方式', '撤回教材用 teach unshare --yes，请先确认条目 id。'),
        ])
        self.assertNotEqual(rows[1]['bucket'], 'near_duplicate')

    def test_structured_rows_only_hash_dup(self):
        sheet = {'token': 'sheet1', 'title': '套装表', 'sheet': 'US'}
        rows, _stats = scored([
            row('s1', 'A', '套装包含 LX2 主机。市场：US；参考在售价：$1599。', source_doc=sheet),
            row('s2', 'B', '套装包含 LX2 主机+滑台。市场：US；参考在售价：$1999。', source_doc=sheet),
            row('s3', 'C', '套装包含 LX2 主机+滑台。市场：US；参考在售价：$1999。', source_doc=sheet),
        ])
        self.assertEqual([item['bucket'] for item in rows],
                         ['recommended', 'recommended', 'duplicate'])

    def test_known_hashes_and_cloud_texts_mark_duplicate(self):
        rows, stats = scored([row('k1', '已有', DOC_TEXT)],
                             ks_texts=[DOC_TEXT])
        self.assertEqual(rows[0]['bucket'], 'duplicate')
        self.assertEqual(stats['duplicate'], 1)

    def test_scoring_is_idempotent(self):
        rows, _stats = scored([row('i1', '撤回命令', COMMAND), row('i2', '泛泛', VAGUE)])
        snapshot = [(item['id'], item.get('value_score'), item.get('bucket'),
                     item.get('formula_ver')) for item in rows]
        again, _ = scored(rows)
        self.assertEqual(snapshot, [(item['id'], item.get('value_score'),
                                     item.get('bucket'), item.get('formula_ver'))
                                    for item in again])


class ReviewGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / 'repo'
        self.home = root / 'home'
        self.home.mkdir()
        (self.repo / 'var' / 'candidates').mkdir(parents=True)
        self.path = self.repo / 'var' / 'candidates' / 'ks-test-20260101.jsonl'

    def write_rows(self, rows, score_first=True):
        if score_first:
            core.assign_buckets(rows)
            apply_knowledge_scores(rows)
            apply_knowledge_scores(rows)
        self.path.write_text('\n'.join(json.dumps(item, ensure_ascii=False)
                                       for item in rows) + '\n', encoding='utf-8')
        return self.path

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

    def test_list_defaults_to_recommended_only(self):
        rows = [row('a', '推荐1', COMMAND),
                row('b', '泛泛', VAGUE),
                row('c', '重复', COMMAND),        # 同文 → duplicate
                row('d', '敏感', '佣金按 3% 结算。')]  # blocked
        self.write_rows(rows)
        code, out, _err = self.run_review(['--file', str(self.path), 'list', '--pending'])
        self.assertEqual(code, 0)
        self.assertIn('默认只显示 recommended', out)
        self.assertNotIn('敏感', out)
        self.assertNotIn('重复', out)
        code2, out2, _err2 = self.run_review(
            ['--file', str(self.path), 'list', '--include-backlog', '--include-blocked'])
        self.assertEqual(code2, 0)
        self.assertIn('敏感', out2)
        self.assertIn('backlog', out2.lower())

    def test_accept_refuses_blocked_and_stale_version(self):
        blocked = row('b', '敏感', '返点按 3% 结佣。')
        stale = row('s', '旧版', COMMAND)
        self.write_rows([blocked], score_first=True)
        code, _out, err = self.run_review(['--file', str(self.path), 'accept', '1', '--yes'])
        self.assertEqual(code, 2)
        self.assertIn('闸门', err)

        stale.pop('value_score', None)
        stale.pop('formula_ver', None)
        self.write_rows([stale], score_first=False)
        code2, _out2, err2 = self.run_review(
            ['--file', str(self.path), 'accept', '1', '--yes'])
        self.assertEqual(code2, 2)
        self.assertIn('--recompute', err2)

    def test_accept_backlog_needs_include_backlog(self):
        rows = [row('r%02d' % index, '条目%02d' % index,
                    '步骤 %d：先打开面板，再运行 --check。' % index)
                for index in range(10)]
        self.write_rows(rows)
        backlog_index = next(index for index, item in enumerate(rows, 1)
                             if item['bucket'] == 'backlog')
        calls = []

        def fake_share(home, **kwargs):
            calls.append(kwargs)
            return {'state': 'ok', 'id': 'k-1', 'deduped': False, 'owner_name': '示例成员'}

        with patch.object(review.shared_teach, 'share_teaching', fake_share):
            code, _out, err = self.run_review(
                ['--file', str(self.path), 'accept', str(backlog_index), '--yes'])
            self.assertEqual(code, 2)
            self.assertIn('--include-backlog', err)
            self.assertEqual(calls, [])
            code2, out2, _err2 = self.run_review(
                ['--file', str(self.path), 'accept', str(backlog_index),
                 '--include-backlog', '--yes'])
            self.assertEqual(code2, 0, out2)
            self.assertEqual(len(calls), 1)

    def test_accept_all_writes_recommended_only_and_ledger_is_idempotent(self):
        rows = [row('a', '推荐1', COMMAND),
                row('b', '推荐2', DOC_TEXT)]
        self.write_rows(rows)
        calls = []

        def fake_share(home, **kwargs):
            calls.append(kwargs)
            return {'state': 'ok', 'id': 'k-%d' % len(calls), 'deduped': False,
                    'owner_name': '示例成员'}

        with patch.object(review.shared_teach, 'share_teaching', fake_share):
            code, out, _err = self.run_review(['--file', str(self.path), 'accept', '--all', '--yes'])
            self.assertEqual(code, 0, out)
            self.assertEqual(len(calls), 2)
            ledger = self.repo / 'var' / 'knowledge-ledger.jsonl'
            self.assertTrue(ledger.is_file())
            entries = [json.loads(line) for line in ledger.read_text(encoding='utf-8').splitlines()]
            self.assertEqual(len(entries), 2)
            # 幂等：再次 accept（即使本地文件仍在 pending）必须查账本、不再发 HTTP
            for item in rows:
                item['status'] = 'pending'
                item.pop('ks_id', None)
            self.path.write_text('\n'.join(json.dumps(item, ensure_ascii=False)
                                           for item in rows) + '\n', encoding='utf-8')
            code2, out2, _err2 = self.run_review(['--file', str(self.path), 'accept', '1', '--yes'])
            self.assertEqual(code2, 0, out2)
            self.assertEqual(len(calls), 2, '账本命中时不许重复写 KS')
            self.assertIn('账本', out2)

    def test_ledger_records_source_batch_and_snapshot(self):
        batch = 'sheet:tok:Global'
        rows = [row('a', '推荐1', COMMAND)]
        rows[0]['source_batch'] = batch
        rows[0]['source_doc'] = {'token': 'tok', 'sheet': 'Global', 'batch': batch}
        self.write_rows(rows)
        share = {'state': 'ok', 'id': 'k-1', 'deduped': False, 'owner_name': '示例成员'}
        with patch.object(review.shared_teach, 'share_teaching', return_value=share):
            code, _out, _err = self.run_review(['--file', str(self.path), 'accept', '1', '--yes'])
        self.assertEqual(code, 0)
        entry = json.loads((self.repo / 'var' / 'knowledge-ledger.jsonl')
                           .read_text(encoding='utf-8').splitlines()[0])
        self.assertEqual(entry['source_batch'], batch)
        self.assertEqual(entry['snapshot']['text'], COMMAND)
        self.assertEqual(entry['source_ref'], 'doc:tok:Global')

    def test_reconcile_explains_difference(self):
        rows = [row('a', '推荐1', COMMAND, status='accepted', ks_id='k-1')]
        self.write_rows(rows, score_first=False)
        ledger = self.repo / 'var' / 'knowledge-ledger.jsonl'
        ledger.write_text(json.dumps({'source_ref': 'msg:om_a', 'text_hash': 'x',
                                      'ks_id': 'k-1', 'deduped': False}) + '\n', encoding='utf-8')
        probe = {'state': 'ok', 'health': {'company_entries': 3}}
        with patch.object(review.shared_teach, 'probe', return_value=probe):
            code, out, _err = self.run_review(['reconcile'])
        self.assertEqual(code, 0)
        self.assertIn('本地 accepted 1', out)
        self.assertIn('云端 company_entries：3', out)
        self.assertIn('+2', out)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / 'repo'
        (self.repo / 'var' / 'candidates').mkdir(parents=True)

    def write(self, rows, name='ks-test-20260101.jsonl'):
        path = self.repo / 'var' / 'candidates' / name
        path.write_text('\n'.join(json.dumps(item, ensure_ascii=False)
                                  for item in rows) + '\n', encoding='utf-8')
        return path

    def test_the_same_text_in_two_files_is_only_kept_once(self):
        """跨文件同文去重：先出现的文件赢，后面的判 duplicate（闸门真生效）。"""
        first = self.write([row('a', '撤回', COMMAND)], name='ks-20260101.jsonl')
        second = self.write([row('b', '撤回', COMMAND)], name='ks-20260102.jsonl')
        with redirect_stdout(io.StringIO()):
            self.assertEqual(score.main(['--repo', str(self.repo), '--now-ms', str(NOW),
                                         '--recompute']), 0)
        rows_first = [json.loads(line) for line in first.read_text(encoding='utf-8').splitlines()]
        rows_second = [json.loads(line) for line in second.read_text(encoding='utf-8').splitlines()]
        self.assertNotEqual(rows_first[0]['bucket'], 'duplicate', '先出现的留下')
        self.assertEqual(rows_second[0]['bucket'], 'duplicate', '后出现的判重')

    def test_report_does_not_write_and_recompute_does(self):
        path = self.write([row('a', '撤回', COMMAND), row('b', '敏感', '佣金 3% 返点 2%')])
        out = io.StringIO()
        with redirect_stdout(out):
            code = score.main(['--repo', str(self.repo), '--now-ms', str(NOW), '--report'])
        self.assertEqual(code, 0)
        self.assertIn('只报告未写回', out.getvalue())
        self.assertNotIn('formula_ver', path.read_text(encoding='utf-8'))
        with redirect_stdout(io.StringIO()):
            code2 = score.main(['--repo', str(self.repo), '--now-ms', str(NOW), '--recompute'])
        self.assertEqual(code2, 0)
        rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
        self.assertTrue(all(item['formula_ver'] == score.FORMULA_VER for item in rows))
        # 这两行是**不同**文本：跨文件去重修好后也不能把它们当重复。
        # （修复过的两个 bug：known_hashes 被二次哈希 → 去重空转；以及把"含自己的全局
        #  hash 集合"传进去 → 每行都跟自个儿重复。）
        self.assertEqual([item['bucket'] for item in rows], ['recommended', 'blocked'])
        self.assertIn('blocked 1', out.getvalue())


if __name__ == '__main__':
    unittest.main()
