# -*- coding: utf-8 -*-
"""I-14 知识性分 K 的判据（KS-INGEST §4.7，公式照抄）。

K = 0.35·命题性 + 0.30·具体性 + 0.20·可复用性 + 0.15·非琐碎（clamp 0..1）
tier：high(K≥0.7 且 S′≥0.6) / normal(0.45–0.7) / borderline(0.40–0.45) / low(<0.40)

纯规则、确定性、无网络；这份测试同时钉 accept 的 K 闸门（低分拒绝/--force/边界复核）。
"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from bridge import knowledge_quality as kq  # noqa: E402
from bridge.knowledge_miner import assign_buckets  # noqa: E402
from tools import review_candidates as review  # noqa: E402


class ScoreExamplesTests(unittest.TestCase):
    def test_flow_and_pointer_examples_are_high(self):
        flow = kq.score_k('报销审批走财务系统：先在 OA 提申请，再把发票交到财务窗口。',
                          '报销审批', s_prime=0.7)
        self.assertEqual(flow['tier'], 'high')
        self.assertGreaterEqual(flow['k'], 0.7)
        pointer = kq.score_k('见《接口规范》文档第 3 节，字段定义以那里为准。',
                             '接口规范', s_prime=0.7)
        self.assertEqual(pointer['tier'], 'high')
        caliber = kq.score_k('归因按付费点击优先。', '归因口径', s_prime=0.8)
        self.assertGreaterEqual(caliber['k'], 0.7)

    def test_greeting_and_one_shot_are_low(self):
        self.assertLess(kq.score_k('宝哥中午吃饭吗')['k'], 0.4)
        self.assertEqual(kq.score_k('宝哥中午吃饭吗')['tier'], 'low')
        one_shot = kq.score_k('数一下 docs 有几个 md')
        self.assertLess(one_shot['k'], 0.4)
        self.assertEqual(one_shot['tier'], 'low')

    def test_product_fact_example_is_high(self):
        result = kq.score_k('LX2 空净款含烟雾净化器', 'LX2空净款', s_prime=0.7)
        self.assertEqual(result['tier'], 'high')
        self.assertGreaterEqual(result['k'], 0.7)

    def test_fullwidth_url_empty_and_determinism(self):
        fullwidth = kq.score_k('ＡＢＣ　端口　３０％　超过阈值要报警')
        self.assertIsInstance(fullwidth['k'], float)
        self.assertEqual(kq.score_k('https://example.test/a')['tier'], 'low')
        empty = kq.score_k('')
        self.assertEqual(empty['k'], 0.0)
        self.assertEqual(empty['parts']['proposition'], 0.0)
        first = kq.score_k('归因数据分三层：点击、订单、结算；规则是每层只做一件事。')
        second = kq.score_k('归因数据分三层：点击、订单、结算；规则是每层只做一件事。')
        self.assertEqual(first, second)

    def test_tier_boundaries(self):
        self.assertEqual(kq.tier_of(0.70, 0.60), 'high')
        self.assertEqual(kq.tier_of(0.70, 0.59), 'normal')
        self.assertEqual(kq.tier_of(0.70, None), 'normal')
        self.assertEqual(kq.tier_of(0.45, 0.9), 'normal')
        self.assertEqual(kq.tier_of(0.44, 0.9), 'borderline')
        self.assertEqual(kq.tier_of(0.40, 0.9), 'borderline')
        self.assertEqual(kq.tier_of(0.399, 0.9), 'low')

    def test_apply_scores_writes_rows(self):
        rows = [{'text': '报销审批走财务系统：先在 OA 提申请，再交发票。', 'name': '报销',
                 'value_score': 0.8}]
        kq.apply_scores(rows)
        self.assertIn('knowledge_score', rows[0])
        self.assertIn('k_parts', rows[0])
        self.assertIn('quality_tier', rows[0])
        self.assertEqual(rows[0]['quality_tier'], 'high')


class AcceptKnowledgeGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / 'repo'
        self.home = root / 'home'
        self.home.mkdir()
        (self.repo / 'var' / 'candidates').mkdir(parents=True)
        self.path = self.repo / 'var' / 'candidates' / 'ks-test.jsonl'

    def row(self, ident, text, k, tier, s_prime=0.6):
        row = {'id': ident, 'name': ident, 'text': text, 'kind': 'fact', 'expose': 'know',
               'confidence': 0.9, 'status': 'pending', 'ks_id': None,
               'evidence_refs': ['evt#0'], 'created_ms': 1,
               'value_score': s_prime, 'knowledge_score': k, 'quality_tier': tier,
               'k_parts': {'proposition': 1.0, 'specificity': 1.0, 'reusability': 1.0,
                           'nontrivial': 1.0}}
        return row

    def write(self, rows):
        for row in rows:
            assign_buckets([row])
            row['knowledge_score'] = row.get('_k', row['knowledge_score'])
        self.path.write_text('\n'.join(json.dumps(row, ensure_ascii=False) for row in rows) + '\n',
                             encoding='utf-8')
        return self.path

    def write_simple(self, rows):
        self.path.write_text('\n'.join(json.dumps(row, ensure_ascii=False) for row in rows) + '\n',
                             encoding='utf-8')
        return self.path

    def run_review(self, argv, isatty=False):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(review, 'REPO', self.repo), \
                patch.object(review.sys.stdin, 'isatty', return_value=isatty), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                code = review.main(['--home', str(self.home)] + list(argv)) or 0
            except SystemExit as exit_error:
                code = exit_error.code if isinstance(exit_error.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def seed(self, *rows):
        for row in rows:
            assign_buckets([row])
            row['bucket'] = 'recommended'
            row['bucket_reason'] = 'quota_top'
        self.write_simple(rows)
        return rows

    def test_low_k_accept_is_refused_then_force_passes(self):
        row = self.row('低分', '数一下 docs 有几个 md', 0.2, 'low')
        self.seed(row)
        row['knowledge_score'] = 0.2
        row['quality_tier'] = 'low'
        self.write_simple([row])
        calls = []

        def fake_share(home, **kwargs):
            calls.append(kwargs)
            return {'state': 'ok', 'id': 'k-1', 'deduped': False, 'owner_name': '示例成员'}

        with patch.object(review.shared_teach, 'share_teaching', fake_share):
            code, _out, err = self.run_review(['--file', str(self.path), 'accept', '1', '--yes'])
            self.assertEqual(code, 2)
            self.assertIn('知识性分过低', err)
            self.assertEqual(calls, [])
            code2, out2, _err2 = self.run_review(
                ['--file', str(self.path), 'accept', '1', '--force', '--yes'])
        self.assertEqual(code2, 0, out2)
        self.assertEqual(len(calls), 1)
        self.assertLessEqual(calls[0]['confidence'], 0.5)
        self.assertEqual(calls[0]['source']['quality']['tier'], 'low')
        self.assertEqual(calls[0]['source']['quality']['k'], 0.2)

    def test_borderline_needs_review_flag_and_model_approval(self):
        row = self.row('边界', '归因窗口按最近 7 天统计。', 0.42, 'borderline')
        self.seed(row)
        row['knowledge_score'] = 0.42
        row['quality_tier'] = 'borderline'
        self.write_simple([row])
        with patch.object(review.shared_teach, 'share_teaching',
                          side_effect=AssertionError('不该写库')):
            code, _out, err = self.run_review(['--file', str(self.path), 'accept', '1', '--yes'])
        self.assertEqual(code, 2)
        self.assertIn('边界', err)

        approved = [{'approve': True, 'reason': '可复用口径'}]
        calls = []

        def fake_share(home, **kwargs):
            calls.append(kwargs)
            return {'state': 'ok', 'id': 'k-2', 'deduped': False, 'owner_name': '示例成员'}

        with patch.dict(os.environ, {'MINER_LLM_BASE': 'http://llm.invalid/v1',
                                     'MINER_LLM_KEY': 'fake-key'}), \
                patch.object(review.miner, 'call_llm_messages', return_value=approved), \
                patch.object(review.shared_teach, 'share_teaching', fake_share):
            code2, out2, _err2 = self.run_review(
                ['--file', str(self.path), 'accept', '1', '--review-borderline', '--yes'])
        self.assertEqual(code2, 0, out2)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['source']['quality']['tier'], 'borderline')

    def test_borderline_without_model_key_is_refused(self):
        row = self.row('边界', '归因窗口按最近 7 天统计。', 0.42, 'borderline')
        self.seed(row)
        row['knowledge_score'] = 0.42
        row['quality_tier'] = 'borderline'
        self.write_simple([row])
        env = {key: os.environ[key] for key in ('MINER_LLM_BASE', 'MINER_LLM_KEY')
               if key in os.environ}
        cleared = {key: '' for key in ('MINER_LLM_BASE', 'MINER_LLM_KEY')}
        with patch.dict(os.environ, cleared), \
                patch.object(review.shared_teach, 'share_teaching',
                             side_effect=AssertionError('不该写库')):
            code, _out, err = self.run_review(
                ['--file', str(self.path), 'accept', '1', '--review-borderline', '--yes'])
        self.assertEqual(code, 2)
        self.assertIn('复核不可用', err)

    def test_list_filters_by_min_knowledge_and_tier(self):
        high = self.row('高分', '报销流程：先在 OA 提申请。', 0.8, 'high')
        low = self.row('低分', '数一下 docs 有几个 md', 0.2, 'low')
        self.seed(high, low)
        high['knowledge_score'] = 0.8
        high['quality_tier'] = 'high'
        low['knowledge_score'] = 0.2
        low['quality_tier'] = 'low'
        self.write_simple([high, low])
        code, out, _err = self.run_review(
            ['--file', str(self.path), 'list', '--include-backlog', '--min-knowledge', '0.6'])
        self.assertEqual(code, 0)
        self.assertIn('高分', out)
        self.assertNotIn('低分', out)
        code2, out2, _err2 = self.run_review(
            ['--file', str(self.path), 'list', '--include-backlog', '--tier', 'low'])
        self.assertEqual(code2, 0)
        self.assertIn('低分', out2)
        self.assertNotIn('高分', out2)


if __name__ == '__main__':
    unittest.main()
