# -*- coding: utf-8 -*-
"""I-11 源性价比（ROI）的判据（KS-INGEST §4.5，公式照抄）。

覆盖：六项因子取值、缺口频次加权、Demand 重叠门槛、Novelty（hash/Jaccard）、Quality 结构分、
ROI=Value/max(0.05,Cost)、A≥2/B 1–2/C<1、按 ROI 排序、--dry-run 零写、缺 queue 不崩、--explain。
"""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from tools import ingest_roi as roi  # noqa: E402
from tests.ks_double import DEFAULT_LABEL, DEFAULT_OPEN_ID, KSDouble, Response, retrieve_payload  # noqa: E402


class FormulaTests(unittest.TestCase):
    def test_value_cost_roi_tiers(self):
        factors = {'gap': 0.5, 'demand': 0.4, 'novelty': 0.8, 'quality': 0.7,
                   'llm': 0.2, 'review': 0.1, 'risk': 0.0}
        value = roi.value_of(factors)
        cost = roi.cost_of(factors)
        self.assertAlmostEqual(value, 0.40 * 0.5 + 0.25 * 0.4 + 0.20 * 0.8 + 0.15 * 0.7,
                               places=6)
        self.assertAlmostEqual(cost, 0.50 * 0.2 + 0.30 * 0.1 + 0.20 * 0.0, places=6)
        self.assertAlmostEqual(roi.roi_of(factors), value / max(0.05, cost), places=6)
        self.assertEqual(roi.tier_of(2.0), 'A')
        self.assertEqual(roi.tier_of(1.0), 'B')
        self.assertEqual(roi.tier_of(0.99), 'C')
        self.assertEqual(roi.advice_of('A'), '立刻做')

    def test_gap_coverage_is_frequency_weighted_and_capped(self):
        weights = roi.gap_weights(['A B', 'A C'])  # token 归一化后小写：a=2, b=1, c=1
        self.assertEqual(weights, {'a': 2, 'b': 1, 'c': 1})
        self.assertAlmostEqual(roi.gap_coverage({'a'}, weights), 0.5)
        self.assertAlmostEqual(roi.gap_coverage({'b', 'c'}, weights), 0.5)
        self.assertAlmostEqual(roi.gap_coverage({'a', 'b', 'c', 'z'}, weights), 1.0)
        self.assertEqual(roi.gap_coverage(set(), weights), 0.0)
        self.assertEqual(roi.gap_coverage({'a'}, {}), 0.0)

    def test_demand_requires_two_token_overlap(self):
        questions = ['报销 审批 流程', '发票 抬头 填写', '无关 内容']
        tokens = roi.token_set('报销 审批 流程')
        self.assertAlmostEqual(roi.demand_ratio(tokens, questions), 1 / 3.0)
        self.assertAlmostEqual(roi.demand_ratio(roi.token_set('报销'), questions), 0.0)

    def test_novelty_hash_and_jaccard(self):
        text = '归因数据分三层：点击、订单、结算。'
        self.assertEqual(roi.novelty_of([text], [], ks_hashes=set()), 1.0)
        hashes = {roi.teach_tokens.text_hash(roi.teach_tokens.normalize(text))}
        self.assertEqual(roi.novelty_of([text], [], ks_hashes=hashes), 0.0)
        # 与 KS 条目完全同 token：Jaccard=1 → Novelty=0
        self.assertEqual(roi.novelty_of([text], [text]), 0.0)
        unrelated = roi.novelty_of([text], ['完全不同的另一段内容'])
        self.assertGreater(unrelated, 0.0)

    def test_quality_structure_points(self):
        self.assertAlmostEqual(roi.quality_of(has_title=True, avg_block_chars=500,
                                              recommended_ratio=0.2), 1.0)
        self.assertAlmostEqual(roi.quality_of(has_title=False, avg_block_chars=50,
                                              recommended_ratio=0.0), 0.0)
        self.assertAlmostEqual(roi.quality_of(has_title=True, avg_block_chars=50,
                                              recommended_ratio=0.0), 0.4)


class SourceBuildingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / 'repo'
        (self.repo / 'var' / 'candidates').mkdir(parents=True)

    def write_candidates(self, name, rows):
        path = self.repo / 'var' / 'candidates' / name
        path.write_text('\n'.join(json.dumps(row, ensure_ascii=False) for row in rows) + '\n',
                        encoding='utf-8')

    def candidate(self, ident, text, bucket='backlog', status='pending'):
        return {'id': ident, 'name': ident, 'text': text, 'kind': 'fact',
                'bucket': bucket, 'status': status, 'source_doc': {'token': 'doc-1', 'title': '文档'}}

    def test_candidate_and_backlog_sources_sorted_by_roi(self):
        self.write_candidates('ks-doc-a.jsonl', [
            self.candidate('a1', '报销审批流程：先在 OA 提申请，再把发票交到财务。', 'recommended'),
            self.candidate('a2', '发票抬头按合同主体填写。'),
        ])
        self.write_candidates('ks-doc-b.jsonl', [
            self.candidate('b1', '完全无关的机器保养注意事项。'),
        ])
        weights = roi.gap_weights(['报销 审批 流程 发票'])
        questions = ['报销审批流程怎么走', '发票抬头怎么填', '报销审批流程']
        sources = roi.candidate_sources(self.repo, gap_weight=weights, questions=questions,
                                        ks_texts=[], ks_hashes=set())
        by_id = {source['id']: source for source in sources}
        self.assertIn('candidates:ks-doc-a.jsonl', by_id)
        self.assertIn('backlog:all', by_id)
        ordered = sorted(sources, key=lambda item: -item['roi'])
        self.assertEqual(ordered[0]['id'], 'candidates:ks-doc-a.jsonl')
        for source in sources:
            self.assertIn(source['tier'], ('A', 'B', 'C'))
            self.assertAlmostEqual(source['roi'],
                                   source['value'] / max(0.05, source['cost']), places=2)

    def test_blocked_rows_raise_risk_and_zero_novelty_when_accepted(self):
        self.write_candidates('ks-doc-b.jsonl', [
            self.candidate('b1', '毛利用于内部核算。', 'blocked'),
            self.candidate('b2', '已上云的条目。', 'recommended', status='accepted'),
        ])
        sources = roi.candidate_sources(self.repo, gap_weight={}, questions=[],
                                        ks_texts=[], ks_hashes=set())
        source = [item for item in sources if item['id'] == 'candidates:ks-doc-b.jsonl'][0]
        self.assertGreater(source['factors']['risk'], 0.0)
        self.assertEqual(source['pending'], 0)

    def test_queue_sources_with_fake_lark(self):
        queue = [{'type': 'doc', 'url': 'https://example.test/docx/d1', 'title': '归因文档'},
                 {'type': 'sheet', 'url': 'https://example.test/sheets/s1', 'title': '套装表'},
                 {'type': 'doc', 'url': 'https://example.test/docx/d2', 'title': 'PII 文档'}]
        (self.repo / 'var' / 'ingest-queue.json').write_text(
            json.dumps(queue, ensure_ascii=False), encoding='utf-8')

        def fake_doc(url, lark_binary=None):
            if url.endswith('d2'):
                return '联系电话 13800138000，归因细节。', 'PII 文档', 'doc-d2'
            return '归因数据分三层：点击、订单、结算。' * 40, '归因文档', 'doc-d1'

        def fake_sheet(url, lark_binary=None):
            return 200, 20, ['Global', 'US'], '套装表', 'sheet-s1'

        with patch.object(roi, 'fetch_doc_text', fake_doc), \
                patch.object(roi, 'fetch_sheet_shape', fake_sheet):
            sources = roi.queue_sources(self.repo, gap_weight={}, questions=[],
                                        ks_texts=[], skipped=[])
        by_type = {source['type']: source for source in sources}
        self.assertEqual(set(by_type), {'doc', 'sheet'})
        self.assertEqual(by_type['sheet']['chunks'],
                         int(math.ceil(200 * 20 * roi.SHEET_CHARS_PER_CELL / 1200.0)))
        pii = [source for source in sources if source['id'].endswith('PII 文档')][0]
        self.assertAlmostEqual(pii['factors']['risk'], 0.5)


import math  # noqa: E402  (放在类后，避免与上面的 import 区混在一起)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.home = root / 'home'
        self.home.mkdir()
        self.repo = root / 'repo'
        (self.repo / 'var' / 'candidates').mkdir(parents=True)
        self.double = KSDouble().start()
        self.addCleanup(self.double.stop)
        (self.home / 'config.json').write_text(json.dumps({
            'target_open_id': DEFAULT_OPEN_ID,
            'knowledge': {'enabled': True, 'port': self.double.port,
                          'label': DEFAULT_LABEL, 'scopes': ['company']},
        }), encoding='utf-8')
        self.questions = root / 'questions.txt'
        self.questions.write_text('报销审批流程怎么走\n发票抬头怎么填\n', encoding='utf-8')
        row = {'id': 'a1', 'name': '报销', 'text': '报销审批流程：先在 OA 提申请，再把发票交到财务。',
               'kind': 'fact', 'bucket': 'recommended', 'status': 'pending',
               'source_doc': {'token': 'doc-1', 'title': '文档'}}
        (self.repo / 'var' / 'candidates' / 'ks-doc-a.jsonl').write_text(
            json.dumps(row, ensure_ascii=False) + '\n', encoding='utf-8')

    def _script(self, gaps=True):
        retrieve = Response(status=200, json_body=retrieve_payload(queries=()))
        listing = Response(status=200, json_body={
            'ok': True, 'teachings': [{'id': 'k-1', 'kind': 'fact',
                                       'text': '完全无关的旧条目。'}]})
        self.double.script(retrieve, listing)

    def run_cli(self, argv):
        out = io.StringIO()
        with redirect_stdout(out):
            code = roi.main(['--home', str(self.home), '--repo', str(self.repo)] + list(argv))
        return code, out.getvalue()

    def test_dry_run_writes_nothing_and_prints_table(self):
        self._script()
        code, out = self.run_cli(['--questions', str(self.questions), '--dry-run', '--top', '5'])
        self.assertEqual(code, 0, out)
        self.assertIn('缺口画像：真实提问 2 条 → 零命中 2 条', out)
        self.assertIn('ROI', out)
        self.assertIn('candidates:ks-doc-a.jsonl', out)
        self.assertFalse((self.repo / 'var' / 'roi').exists(), '--dry-run 不许写文件')

    def test_missing_queue_file_is_skipped(self):
        self._script()
        code, out = self.run_cli(['--questions', str(self.questions), '--dry-run'])
        self.assertEqual(code, 0, out)
        self.assertIn('源', out)  # 只有候选源，不因缺 ingest-queue.json 崩

    def test_explain_prints_factor_decomposition(self):
        self._script()
        code, out = self.run_cli(['--questions', str(self.questions), '--dry-run',
                                  '--explain', 'ks-doc-a.jsonl'])
        self.assertEqual(code, 0, out)
        self.assertIn('Value gap', out)
        self.assertIn('Cost  llm', out)
        self.assertIn('ROI=', out)

    def test_ks_unavailable_is_a_clean_error(self):
        self.double.respond_with(Response(status=500, json_body={
            'ok': False, 'error': {'code': 'internal', 'message': 'down'}}))
        code, _out = self.run_cli(['--questions', str(self.questions), '--dry-run'])
        self.assertEqual(code, 2)


if __name__ == '__main__':
    unittest.main()


class WriteFilesTests(CliTests):
    def test_default_run_writes_ingest_and_latest_with_profile_hash(self):
        self._script()
        code, out = self.run_cli(['--questions', str(self.questions), '--top', '5'])
        self.assertEqual(code, 0, out)
        out_dir = self.repo / 'var' / 'roi'
        ingest = sorted(out_dir.glob('ingest-*.json'))
        self.assertEqual(len(ingest), 1)
        latest = out_dir / 'latest.json'
        self.assertTrue(latest.is_file())
        self.assertEqual(ingest[0].read_text(encoding='utf-8'),
                         latest.read_text(encoding='utf-8'))
        payload = json.loads(latest.read_text(encoding='utf-8'))
        self.assertRegex(payload['profile_hash'], r'^[0-9a-f]{12}$')
        # 只存散列，不存问题原文
        body = latest.read_text(encoding='utf-8')
        for question in ('报销审批流程怎么走', '发票抬头怎么填'):
            self.assertNotIn(question, body)
        required = {'id', 'type', 'title', 'value', 'cost', 'roi', 'tier',
                    'computed_at', 'profile_hash'}
        for source in payload['sources']:
            self.assertTrue(required <= set(source), source.get('id'))
            self.assertEqual(source['profile_hash'], payload['profile_hash'])
            self.assertRegex(source['profile_hash'], r'^[0-9a-f]{12}$')

    def test_profile_hash_is_sha256_prefix_of_sorted_gap_questions(self):
        import hashlib
        gaps = ['问题二', '问题一']
        expected = hashlib.sha256('问题一\n问题二'.encode('utf-8')).hexdigest()[:12]
        self.assertEqual(roi.profile_hash_of(gaps), roi.profile_hash_of(['问题一', '问题二']))
        self.assertRegex(roi.profile_hash_of(gaps), r'^[0-9a-f]{12}$')
        self.assertEqual(roi.profile_hash_of(gaps), expected)

    def test_no_write_flag_does_not_write(self):
        self._script()
        code, out = self.run_cli(['--questions', str(self.questions), '--no-write'])
        self.assertEqual(code, 0, out)
        self.assertFalse((self.repo / 'var' / 'roi').exists())
