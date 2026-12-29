# -*- coding: utf-8 -*-
"""C-01 飞书文档导入的判据（KS-MINING §8）。

底线与挖闲聊一致：**不自动写 KS**、**不回显/不落盘正文到统计**、**机密零容忍**；
再加一条文档特有的：**整篇命中敏感模式就拒绝导入**（不是"跳过命中段落"）。

lark-cli 与 LLM 都被 mock：测试不联网、不要求 lark 登录、不读任何真实文档。
"""
import inspect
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

from tools import import_doc  # noqa: E402
from tools import mine_teachings as miner  # noqa: E402
from tests.company_double import FakeCompany, installed  # noqa: E402

TOKEN = 'docTESTtoken0001'
HOST = 'example.test'
DOC_URL = 'https://%s/docx/%s' % (HOST, TOKEN)
CANDIDATE_TEXT = '报销审批走财务系统：先在 OA 提申请，再把发票交到财务窗口。'
NORMAL_DOC = (
    '# 报销与付款流程\n\n'
    '报销审批走财务系统：先在 OA 提申请，把发票交到财务窗口，一般两个工作日到账。\n\n'
    '付款申请需要合同编号与验收单，缺一不可；金额超过五万要走总经理审批。\n\n'
    '发票抬头按合同主体填写，报销单据当月提交，跨月要附说明。\n\n'
    + ('补充说明：所有单据按项目编号归档，便于季度对账。\n\n' * 20)
)


class DocFetchError(Exception):
    pass


def fake_fetch(text, *, token=TOKEN, title='报销与付款流程'):
    def fetch(doc, lark_binary=None, timeout=None):
        return {'token': token, 'title': title, 'text': text, 'identity': 'user'}
    return fetch


def llm_json(*, kind='pointer', text=CANDIDATE_TEXT, name='报销审批路径',
             expose='know', confidence=0.8, refs=None):
    """公司通道返回的 chat completion 文本：模型只输出 JSON 数组。"""
    return json.dumps([{'name': name, 'text': text, 'kind': kind, 'expose': expose,
                        'confidence': confidence,
                        'evidence_refs': refs or [TOKEN + '#0'],
                        'reason': '流程可复用'}], ensure_ascii=False)


class ImportCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / 'repo'
        self.repo.mkdir()
        self.home = root / 'home'
        self.home.mkdir()
        self.now = time.time()
        # 公司通道替身：只认 permitted/complete 新契约，不联网、不读独立凭据文件。
        self.company = FakeCompany(permitted=True, content='[]')
        company_context = installed(self.company)
        company_context.__enter__()
        self.addCleanup(company_context.__exit__, None, None, None)

    def run_import(self, doc=DOC_URL, **kwargs):
        options = dict(dry_run=False, repo=self.repo, now=self.now)
        options.update(kwargs)
        return import_doc.import_doc(doc, home=self.home, **options)


class FetchDocTests(ImportCase):
    """真调 `fetch_doc`（子进程），只用一个假 lark-cli 脚本——验证解析与 --as user 回退。"""

    def write_fake_lark(self, body):
        path = Path(self.temp.name) / 'fake-lark-cli'
        path.write_text('#!/usr/bin/python3\nimport json, sys\n' + body + '\n', encoding='utf-8')
        path.chmod(0o755)
        return str(path)

    def test_fetch_doc_parses_markdown_output(self):
        script = self.write_fake_lark(
            'sys.stdin = None\n'
            'print(json.dumps({"ok": True, "identity": "user", "data": {"document": {'
            '"document_id": "%s", "title": "报销与付款流程", '
            '"content": "# 标题\\n\\n正文第一行 <p>标签</p>\\n\\n报销走 OA。"}}}))'
            % TOKEN)
        fetched = import_doc.fetch_doc(TOKEN, lark_binary=script)
        self.assertEqual(fetched['token'], TOKEN)
        self.assertEqual(fetched['title'], '报销与付款流程')
        self.assertIn('报销走 OA。', fetched['text'])
        self.assertNotIn('<p>', fetched['text'])

    def test_fetch_doc_falls_back_to_user_identity(self):
        script = self.write_fake_lark(
            'if "--as" not in sys.argv:\n'
            '    sys.exit(1)\n'
            'print(json.dumps({"ok": True, "identity": "user", "data": {"document": {'
            '"document_id": "%s", "title": "t", "content": "正文"}}}))' % TOKEN)
        fetched = import_doc.fetch_doc(TOKEN, lark_binary=script)
        self.assertEqual(fetched['identity'], 'user')

    def test_fetch_doc_failure_does_not_echo_body(self):
        script = self.write_fake_lark('sys.exit(3)')
        with self.assertRaises(import_doc.DocError) as caught:
            import_doc.fetch_doc(TOKEN, lark_binary=script)
        self.assertIn('rc=3', str(caught.exception))


class NormalImportTests(ImportCase):
    def test_normal_doc_produces_candidate_with_doc_evidence(self):
        self.company.content = llm_json()
        with patch.object(import_doc, 'fetch_doc', fake_fetch(NORMAL_DOC)):
            stats, candidates = self.run_import()
        expected_chunks = len(import_doc.chunk_text(NORMAL_DOC))
        self.assertEqual(stats['chars'], len(NORMAL_DOC))
        self.assertEqual(stats['chunks'], expected_chunks)
        self.assertTrue(stats['eligible_chunks'])
        self.assertEqual(stats['candidates'], 1)
        self.assertTrue(self.company.complete_calls, '正常文档必须送去提炼')
        call = self.company.complete_calls[0]
        self.assertEqual(call['home'], str(self.home))
        self.assertEqual(call['purpose'], 'digest')
        self.assertEqual(call['messages'][-1]['role'], 'user')
        refs = candidates[0]['evidence_refs']
        self.assertEqual(len(refs), 1)
        self.assertTrue(refs[0].startswith(TOKEN + '#'), refs)
        self.assertEqual(candidates[0]['source_doc']['token'], TOKEN)
        self.assertEqual(candidates[0]['source_doc']['url'], DOC_URL)
        self.assertEqual(candidates[0]['status'], 'pending')
        output = Path(stats['output'])
        self.assertTrue(output.is_file())
        self.assertTrue(output.name.startswith('ks-doc-'))
        self.assertEqual(oct(output.stat().st_mode & 0o777), '0o600')
        for line in output.read_text(encoding='utf-8').splitlines():
            row = json.loads(line)
            self.assertEqual(miner.filter_hits(row['name'] + '\n' + row['text']), [])

    def test_candidate_text_with_sensitive_content_is_dropped_at_candidate_layer(self):
        self.company.content = llm_json(text='给客户的报价按底价的九折执行，不要外传。')
        with patch.object(import_doc, 'fetch_doc', fake_fetch(NORMAL_DOC)):
            stats, candidates = self.run_import()
        self.assertEqual(candidates, [])
        self.assertEqual(stats['dropped_candidates']['filtered'], 1)
        self.assertIsNone(stats['output'])

    def test_allow_rules_controls_principle_kind(self):
        self.company.content = llm_json(
            kind='principle', text='对外口径：价格一律以报价单为准，不在群里报底价。')
        with patch.object(import_doc, 'fetch_doc', fake_fetch(NORMAL_DOC)):
            stats, candidates = self.run_import()
        self.assertEqual(candidates, [], '默认不允许 principle')
        self.assertEqual(stats['dropped_candidates']['invalid'], 1)

        self.company.content = llm_json(
            kind='principle', text='对外统一口径：信息以合同文本为准。')
        with patch.object(import_doc, 'fetch_doc', fake_fetch(NORMAL_DOC)):
            stats2, candidates2 = self.run_import(allow_rules=True)
        self.assertEqual(len(candidates2), 1)
        self.assertEqual(candidates2[0]['kind'], 'principle')

    def test_stats_never_contain_document_body(self):
        marker = '这是一段只在正文里出现的标记文字'
        doc = '# 标题\n\n' + marker + '\n\n' + NORMAL_DOC
        self.company.content = llm_json()
        with patch.object(import_doc, 'fetch_doc', fake_fetch(doc)):
            stats, _candidates = self.run_import()
        payload = json.dumps(stats, ensure_ascii=False)
        self.assertNotIn(marker, payload)
        self.assertNotIn('报销审批走财务系统：先在 OA', payload)


class RejectionAndChunkingTests(ImportCase):
    def test_doc_with_phone_is_rejected_without_echoing_body(self):
        doc = NORMAL_DOC + '\n对接人手机号 13800138000，有事直接打。\n'
        with patch.object(import_doc, 'fetch_doc', fake_fetch(doc)):
            stats, candidates = self.run_import(dry_run=True)
        self.assertEqual(candidates, [])
        self.assertEqual(self.company.complete_calls, [], '拒绝的文档不许送去提炼')
        self.assertEqual(stats['rejected']['filters'], ['pii'])
        payload = json.dumps(stats, ensure_ascii=False)
        self.assertNotIn('13800138000', payload)
        self.assertNotIn('手机号', payload)

    def test_doc_with_price_is_rejected(self):
        doc = NORMAL_DOC + '\n这份报价按九折算，底价不能让。\n'
        with patch.object(import_doc, 'fetch_doc', fake_fetch(doc)):
            stats, candidates = self.run_import(dry_run=True)
        self.assertEqual(candidates, [])
        self.assertIn('sensitive_biz', stats['rejected']['filters'])

    def test_long_doc_is_chunked_and_dry_run_makes_no_llm_call(self):
        doc = ('公司流程说明：审批走 OA，单据按项目编号归档，便于季度对账。\n\n' * 300)
        with patch.object(import_doc, 'fetch_doc', fake_fetch(doc)):
            stats, candidates = self.run_import(dry_run=True)
        self.assertEqual(self.company.complete_calls, [])
        self.assertEqual(candidates, [])
        self.assertGreater(stats['chunks'], 5)
        self.assertEqual(stats['llm_calls'], 0)
        self.assertIsNone(stats['output'])
        self.assertFalse((self.repo / 'var').exists(), 'dry-run 不该创建候选目录')

    def test_unauthorized_is_disabled_and_does_not_read_doc(self):
        self.company.allowed = False
        with patch.object(import_doc, 'fetch_doc',
                          side_effect=AssertionError('未授权不许读文档')):
            stats, candidates = self.run_import()
        self.assertEqual(candidates, [])
        self.assertEqual(stats['state'], 'unauthorized')
        self.assertIn('未授权', stats['error'])
        self.assertEqual(self.company.complete_calls, [])

    def test_model_network_error_is_sanitized(self):
        secret = 'https://llm.invalid/v1?token=sk-live-secret'
        self.company.error = OSError('cannot connect to %s' % secret)
        with patch.object(import_doc, 'fetch_doc', fake_fetch(NORMAL_DOC)):
            stats, candidates = self.run_import()
        self.assertEqual(candidates, [])
        payload = json.dumps(stats, ensure_ascii=False)
        self.assertNotIn(secret, payload)
        self.assertNotIn('sk-live-secret', payload)
        self.assertIn('OSError', stats['error'])

    def test_chunk_text_has_overlap_and_respects_bounds(self):
        chunks = import_doc.chunk_text('a' * 2500, size=1200, overlap=100)
        self.assertEqual(len(chunks), 3)
        self.assertEqual([index for index, _ in chunks], [0, 1, 2])
        self.assertTrue(all(len(chunk) <= 1200 for _index, chunk in chunks))
        self.assertEqual(chunks[1][1][:100], chunks[0][1][-100:], '块间必须重叠 100 字')

    def test_per_chunk_filter_counts(self):
        chunks = [(0, '正常流程：审批走 OA，单据按项目编号归档，便于季度对账。' * 4),
                  (1, '本段说明：' * 15 + '对接人手机号 13800138000，有事直接打。'),
                  (2, '太短')]
        kept, dropped, warnings = import_doc.eligible_chunks(chunks)
        self.assertEqual([item['index'] for item in kept], [0])
        self.assertEqual(dropped['pii'], 1)
        self.assertEqual(dropped['too_short'], 1)
        self.assertEqual(warnings, {'sensitive_biz': 0})

    def test_parse_doc_arg_supports_url_and_bare_token(self):
        self.assertEqual(import_doc.parse_doc_arg(DOC_URL),
                         (DOC_URL, HOST, TOKEN))
        wiki = 'https://%s/wiki/%s?from=search' % (HOST, TOKEN)
        self.assertEqual(import_doc.parse_doc_arg(wiki), (wiki, HOST, TOKEN))
        self.assertEqual(import_doc.parse_doc_arg(TOKEN), (TOKEN, None, TOKEN))


class DocCandidateReviewTests(ImportCase):
    def write_doc_candidate(self, **overrides):
        row = {'id': 'c-doc-test-0001', 'name': '报销审批路径', 'text': CANDIDATE_TEXT,
               'kind': 'pointer', 'expose': 'know', 'confidence': 0.8,
               'evidence_refs': ['%s#0' % TOKEN], 'evidence_event_ids': [],
               'source_doc': {'token': TOKEN, 'title': '报销与付款流程', 'url': DOC_URL},
               'source_chat_ids': [], 'created_ms': int(self.now * 1000),
               'status': 'pending', 'ks_id': None, 'reason': '流程可复用', 'model': 'test'}
        row.update(overrides)
        from bridge.knowledge_miner import assign_buckets
        from bridge.knowledge_quality import apply_scores as apply_knowledge_scores
        assign_buckets([row])  # D1：先过闸门/排序分/分桶，accept 才收
        apply_knowledge_scores([row])  # §4.7：K 闸门
        path = self.repo / 'var' / 'candidates' / 'ks-doc-test-20260101.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(row, ensure_ascii=False) + '\n', encoding='utf-8')
        return path

    def run_review(self, path, argv):
        from tools import review_candidates as review
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with patch.object(review, 'REPO', self.repo), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                code = review.main(['--file', str(path), '--home', str(self.home)] + list(argv)) or 0
            except SystemExit as exit_error:
                code = exit_error.code if isinstance(exit_error.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def test_accept_writes_feishu_doc_source(self):
        path = self.write_doc_candidate()
        calls = []

        def fake_share(home, **kwargs):
            calls.append(kwargs)
            return {'state': 'ok', 'id': 'k-doc-1', 'deduped': False, 'owner_name': '示例成员'}

        from tools import review_candidates as review
        with patch.object(review.shared_teach, 'share_teaching', fake_share):
            code, out, _err = self.run_review(path, ['accept', '1', '--yes'])
        self.assertEqual(code, 0, out)
        kwargs = calls[0]
        source = kwargs['source']
        self.assertEqual({key: source[key] for key in ('kind', 'ref', 'title', 'url')},
                         {'kind': 'feishu_doc', 'ref': TOKEN,
                          'title': '报销审批路径', 'url': DOC_URL})
        # §4.6：质量分随条目入库（无 ROI 快照时 roi=null）
        self.assertIn('quality', source)
        self.assertEqual(source['quality']['formula_ver'], 'S2-2026-11-30')
        self.assertIn(source['quality']['bucket'], ('recommended', 'backlog'))
        self.assertIsNone(source['quality']['roi'])
        row = json.loads(Path(path).read_text(encoding='utf-8').splitlines()[0])
        self.assertEqual(row['status'], 'accepted')
        self.assertEqual(row['ks_id'], 'k-doc-1')

    def test_show_prints_doc_refs_not_whole_document(self):
        path = self.write_doc_candidate()
        code, out, _err = self.run_review(path, ['show', '1'])
        self.assertEqual(code, 0)
        self.assertIn('%s#0' % TOKEN, out)
        self.assertIn(DOC_URL, out)
        self.assertIn(CANDIDATE_TEXT, out)  # 候选正文本身是给人审的
        self.assertNotIn('报销审批走财务系统：先在 OA 提申请，再把发票交到财务窗口，一般两个工作日到账。',
                         out)  # 文档原文不整段回显


class CliEntryTests(ImportCase):
    def test_main_dry_run_prints_stats_and_returns_0(self):
        out = io.StringIO()
        with patch.object(import_doc, 'fetch_doc', fake_fetch(NORMAL_DOC)), \
                redirect_stdout(out):
            code = import_doc.main(['--doc', DOC_URL, '--dry-run', '--home', str(self.home)])
        self.assertEqual(code, 0)
        stats = json.loads(out.getvalue())
        self.assertTrue(stats['dry_run'])
        self.assertEqual(stats['doc_token'], TOKEN)
        self.assertGreater(stats['chunks'], 0)

    def test_main_rejected_doc_returns_2(self):
        doc = NORMAL_DOC + '\n手机号 13800138000\n'
        out = io.StringIO()
        with patch.object(import_doc, 'fetch_doc', fake_fetch(doc)), redirect_stdout(out):
            code = import_doc.main(['--doc', DOC_URL, '--dry-run', '--home', str(self.home)])
        self.assertEqual(code, 2)
        stats = json.loads(out.getvalue())
        self.assertEqual(stats['rejected']['filters'], ['pii'])

    def test_cli_has_no_endpoint_or_key_flags(self):
        for flag in ('--base-url', '--api-key-env', '--model'):
            with self.assertRaises(SystemExit):
                import_doc.parse_args(['--doc', DOC_URL, flag, 'x'])

    def test_import_signature_has_no_credential_parameters(self):
        parameters = set(inspect.signature(import_doc.import_doc).parameters)
        self.assertFalse(parameters & {'base_url', 'api_key', 'key', 'model'})


class AllowBizAndDenyTests(ImportCase):
    """C-03：``--allow-biz`` 只放宽业务词；``--deny-candidate-regex`` 在候选层做否定。"""

    BIZ_DOC = NORMAL_DOC + '\n毛利=平台售价-采购成本的差额，仅供参考。\n'

    def set_llm(self, text, kind='fact', refs=None):
        self.company.content = llm_json(name='预算流程', text=text, kind=kind,
                                        confidence=0.7, refs=refs or [TOKEN + '#0'])

    def test_allow_biz_releases_doc_level_business_words(self):
        with patch.object(import_doc, 'fetch_doc', fake_fetch(self.BIZ_DOC)):
            blocked, _candidates = self.run_import(dry_run=True)
            allowed, _candidates2 = self.run_import(dry_run=True, allow_biz=True)
        self.assertEqual(blocked['rejected']['filters'], ['sensitive_biz'])
        self.assertNotIn('rejected', allowed)
        self.assertGreaterEqual(allowed['warnings']['sensitive_biz'], 1)
        self.assertTrue(allowed['allow_biz'])
        # 拒绝时也不回显命中内容
        self.assertNotIn('毛利', json.dumps(blocked, ensure_ascii=False))

    def test_allow_biz_never_releases_hard_secret(self):
        doc = NORMAL_DOC + '\n调试 key: sk-abcdefgh\n'
        with patch.object(import_doc, 'fetch_doc', fake_fetch(doc)):
            stats, _candidates = self.run_import(dry_run=True, allow_biz=True)
        self.assertIn('hard_secret', stats['rejected']['filters'])
        payload = json.dumps(stats, ensure_ascii=False)
        self.assertNotIn('sk-abcdefgh', payload)

    def test_deny_candidate_regex_drops_and_counts(self):
        self.set_llm('佣金计佣权重按季度结算口径执行，详见附表。')
        with patch.object(import_doc, 'fetch_doc', fake_fetch(NORMAL_DOC)):
            blocked, _candidates = self.run_import(
                deny_candidate_patterns=[r'佣金|计佣', r'权重'])
            self.set_llm('佣金计佣权重按季度结算口径执行，详见附表。')
            allowed, _candidates2 = self.run_import()
        self.assertEqual(blocked['candidates'], 0)
        self.assertEqual(blocked['dropped_candidates']['denied'], 1)
        self.assertEqual(allowed['candidates'], 1)

    def test_deny_regex_counts_only_hits(self):
        self.set_llm('数据架构分为三层，每层只做一件事。')
        with patch.object(import_doc, 'fetch_doc', fake_fetch(NORMAL_DOC)):
            stats, candidates = self.run_import(deny_candidate_patterns=[r'佣金|计佣'])
        self.assertEqual(stats['dropped_candidates']['denied'], 0)
        self.assertEqual(len(candidates), 1)

    def test_exclude_heading_drops_whole_section(self):
        blocks = [
            {'heading': '第三章 佣金与建议权重', 'body': '本章只讲谈判与结算口径。' * 20},
            {'heading': '第四章 数据架构', 'body': '归因数据分三层：点击、订单、结算。' * 20},
        ]

        def fetch(doc, lark_binary=None, timeout=None):
            return {'token': TOKEN, 'title': '广告归因规则与口径说明',
                    'text': '\n\n'.join(block['body'] for block in blocks),
                    'blocks': blocks, 'identity': 'user'}

        self.set_llm('归因数据分三层：点击、订单、结算。', kind='fact',
                     refs=[TOKEN + '#0', TOKEN + '#1'])
        with patch.object(import_doc, 'fetch_doc', fetch):
            stats, candidates = self.run_import(dry_run=False,
                                                exclude_heading_patterns=[r'佣金|权重'])
        self.assertEqual(stats['excluded_heading_chunks'], 1)
        self.assertEqual(stats['llm_calls'], 1)  # 只剩"数据架构"那一节
        self.assertTrue(candidates)

    def test_chunk_level_allow_biz_keeps_chunk_with_warning(self):
        chunk = '本段说明：' * 20 + '毛利用于内部核算。'
        kept, dropped, warnings = import_doc.eligible_chunks(
            [(0, chunk)], allow_biz=True)
        self.assertEqual([item['index'] for item in kept], [0])
        self.assertEqual(dropped['sensitive_biz'], 0)
        self.assertEqual(warnings['sensitive_biz'], 1)
        kept2, dropped2, _warnings = import_doc.eligible_chunks([(0, chunk)])
        self.assertEqual(kept2, [])
        self.assertEqual(dropped2['sensitive_biz'], 1)

    def test_no_flags_behavior_unchanged_for_business_words(self):
        with patch.object(import_doc, 'fetch_doc', fake_fetch(self.BIZ_DOC)):
            stats, candidates = self.run_import(dry_run=True)
        self.assertEqual(stats['rejected']['filters'], ['sensitive_biz'])
        self.assertEqual(candidates, [])

    def test_main_allow_biz_dry_run_returns_0(self):
        out = io.StringIO()
        with patch.object(import_doc, 'fetch_doc', fake_fetch(self.BIZ_DOC)), \
                redirect_stdout(out):
            code = import_doc.main(['--doc', DOC_URL, '--dry-run', '--allow-biz',
                                    '--home', str(self.home),
                                    '--deny-candidate-regex', '佣金|计佣'])
        self.assertEqual(code, 0)
        stats = json.loads(out.getvalue())
        self.assertNotIn('rejected', stats)
        self.assertEqual(stats['deny_patterns'], 1)

    def test_bad_regex_is_an_error(self):
        stats, _candidates = self.run_import(dry_run=True,
                                             deny_candidate_patterns=['('])
        self.assertIn('error', stats)
        self.assertIn('正则', stats['error'])


class RedactPiiTests(ImportCase):
    """I-12 PII 打码（KS-INGEST §4.2.1）：PII 换占位，密钥/机密仍然整篇拒。"""

    PII_DOC = (NORMAL_DOC + '\n联系人邮箱 hr@example.test，手机 13800138000，'
               '身份证 11010119900307123X，卡号 6222021234567890123。\n')

    def test_without_flag_still_rejects_whole_doc(self):
        with patch.object(import_doc, 'fetch_doc', fake_fetch(self.PII_DOC)):
            stats, candidates = self.run_import(dry_run=True)
        self.assertEqual(stats['rejected']['filters'], ['pii'])
        self.assertEqual(candidates, [])
        self.assertNotIn('redacted', stats)

    def test_with_flag_passes_and_counts_redactions(self):
        with patch.object(import_doc, 'fetch_doc', fake_fetch(self.PII_DOC)):
            stats, candidates = self.run_import(dry_run=True, redact_pii=True)
        self.assertNotIn('rejected', stats)
        self.assertEqual(stats['redacted'],
                         {'email': 1, 'phone': 1, 'id': 1, 'card': 1, 'feishu_id': 0})
        self.assertGreater(stats['eligible_chunks'], 0)

    def test_prompt_and_candidates_never_see_raw_pii(self):
        self.company.content = llm_json()
        with patch.object(import_doc, 'fetch_doc', fake_fetch(self.PII_DOC)):
            stats, candidates = self.run_import(dry_run=False, redact_pii=True)
        self.assertNotIn('rejected', stats)
        prompt = self.company.complete_calls[0]['messages'][-1]['content']
        self.assertIn('<email>', prompt)
        self.assertIn('<phone>', prompt)
        self.assertIn('<id>', prompt)
        self.assertIn('<card>', prompt)
        for raw in ('hr@example.test', '13800138000', '11010119900307123X',
                    '6222021234567890123'):
            self.assertNotIn(raw, prompt)
        rows = [json.loads(line) for line in
                Path(stats['output']).read_text(encoding='utf-8').splitlines()]
        self.assertTrue(rows)
        for raw in ('hr@example.test', '13800138000'):
            self.assertNotIn(raw, rows[0]['text'])

    def test_hard_secret_still_rejects_with_flag(self):
        doc = NORMAL_DOC + '\n调试 key: sk-abcdefgh\n'
        with patch.object(import_doc, 'fetch_doc', fake_fetch(doc)):
            stats, _candidates = self.run_import(dry_run=True, redact_pii=True)
        self.assertEqual(stats['rejected']['filters'], ['hard_secret'])
        self.assertNotIn('sk-abcdefgh', json.dumps(stats, ensure_ascii=False))

    def test_feishu_ids_are_replaced_even_inside_urls(self):
        doc = (NORMAL_DOC + '\n账号 ou_12345678abcdef、群 oc_abcdef1234、'
               '应用 cli_abcd1234、消息 om_xyz12345，文档链接 https://a.example.test/x?ou_abcdefgh123\n')
        self.company.content = llm_json()
        with patch.object(import_doc, 'fetch_doc', fake_fetch(doc)):
            stats, candidates = self.run_import(dry_run=False, redact_pii=True)
        self.assertNotIn('rejected', stats)
        self.assertEqual(stats['redacted']['feishu_id'], 5)  # 4 个 + URL 里 1 个
        prompt = self.company.complete_calls[0]['messages'][-1]['content']
        for placeholder in ('<open_id>', '<chat_id>', '<app_id>', '<message_id>'):
            self.assertIn(placeholder, prompt)
        self.assertIn('https://a.example.test/x?', prompt)  # URL 本身保留
        self.assertNotIn('ou_12345678abcdef', prompt)

    def test_years_and_versions_are_not_redacted(self):
        doc = (NORMAL_DOC + '\n2026 年 11 月 30 日发布，版本 1.4.0，'
               '价格 1999 元，窗口 2026-11-01 至 2026-11-30。\n')
        with patch.object(import_doc, 'fetch_doc', fake_fetch(doc)):
            stats, _candidates = self.run_import(dry_run=True, redact_pii=True)
        self.assertNotIn('rejected', stats)
        self.assertEqual(stats['redacted'],
                         {'email': 0, 'phone': 0, 'id': 0, 'card': 0, 'feishu_id': 0})
