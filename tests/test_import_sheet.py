# -*- coding: utf-8 -*-
"""C-02 飞书表格 → 确定性候选的判据（KS-MINING §10.1）。

为什么这条路径**不走 LLM**：一张表全是价格数字，模型只会改数字。所以这里钉的是
"表头映射 / 列丢弃 / 行过滤 / name 去重 / text 口径"这些纯规则判据。

夹具是一个假 lark-cli（真子进程）：`+workbook-info` 返回两个子表，`+cells-get` 把二维
cells 写到 `--output-path` 指定的文件——和真 CLI 的 offload 行为一致（265K 字符不进 stdout）。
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

from tools import import_sheet  # noqa: E402
from tools import mine_teachings as miner  # noqa: E402

TOKEN = 'sheetTESTtoken001'
TITLE = '独立站&亚马逊各机型套装对应表'
URL = 'https://example.test/sheets/%s' % TOKEN

GLOBAL_HEADER = ['产品类型', '套装名称', '套装包含',
                 '公司限价　美元\n（常规活动价）', '独立站链接', '亚马逊主ASIN', '成本价']
US_HEADER = ['产品类型', '套装名称', '套装包含', '公司限价 美元', '独立站链接', '亚马逊主ASIN']

LONG_NAME = 'LX9超长套装名称用于验证截断逻辑' + '甲的' * 20
LONG_INCLUDES = 'LX9主机一台、旋转轴一根、气泵一个、' + '附件说明' * 120

GLOBAL_CELLS = [
    GLOBAL_HEADER,
    ['LX2', 'LX2基础款20W-20W Standard Bundle', 'LX2基础款 20W',
     '日常$1599 大促＄1299', 'https://example.test/p/1', 'B0TESTASIN1', '成本 500 元'],
    ['LX3', 'LX3双管套装', 'LX3主机+双管', '$199',
     'https://example.test/p/2', 'B0TESTASIN2', '成本 600 元'],
    ['LX4', 'LX4套装', '联系电话 13800138000', '$299', '', '', ''],
    ['', '', '', '', '', '', ''],
    ['LX6', 'LX6套装', '核算成本 300 元', '$399', '', '', ''],
    ['LX7', LONG_NAME, LONG_INCLUDES, '日常$999 大促$899', '', '', ''],
    ['LX8', 'LX8只有名字', '', '$99', '', '', ''],
    ['LX11', 'LX11无价套装', 'LX11主机一台', '/', '', '', ''],
]
US_CELLS = [
    US_HEADER,
    ['LX2', 'LX2基础款20W-20W Standard Bundle', 'LX2基础款 20W',
     '日常$1699 大促$1399', 'https://example.test/us/1', 'B0TESTASIN1'],
    ['LX3', 'LX3双管套装', 'LX3主机+双管', '$209',
     'https://example.test/us/2', 'B0TESTASIN2'],
]
WORKBOOK = {
    'ok': True, 'identity': 'user',
    'data': {'token': TOKEN, 'title': TITLE, 'modified_time': 1795777690, 'sheets': [
        {'sheet_id': 'sh-global', 'sheet_name': 'Global', 'row_count': len(GLOBAL_CELLS),
         'column_count': len(GLOBAL_HEADER)},
        {'sheet_id': 'sh-us', 'sheet_name': 'US', 'row_count': len(US_CELLS),
         'column_count': len(US_HEADER)},
    ]},
}
SHEETS = {'sh-global': GLOBAL_CELLS, 'sh-us': US_CELLS}


class SheetCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / 'repo'
        self.repo.mkdir()
        self.now = time.time()
        self.fake_lark = self.write_fake_lark()

    def write_fake_lark(self):
        script = Path(self.temp.name) / 'fake-lark-cli'
        script.write_text('#!/usr/bin/python3\n# -*- coding: utf-8 -*-\n' + '''
import json, sys
args = sys.argv[1:]
WORKBOOK = json.loads(%r)
SHEETS = json.loads(%r)

def opt(name, default=None):
    if name in args:
        index = args.index(name)
        if index + 1 < len(args):
            return args[index + 1]
    return default

if '+workbook-info' in args:
    print(json.dumps(WORKBOOK, ensure_ascii=False))
    sys.exit(0)
if '+cells-get' in args:
    sheet_id = opt('--sheet-id')
    out_path = opt('--output-path')
    rows = SHEETS[sheet_id]
    payload = {'ranges': [{'cells': [[{'value': value} for value in row] for row in rows],
                           'row_indices': list(range(1, len(rows) + 1))}]}
    with open(out_path, 'w', encoding='utf-8') as handle:
        json.dump(payload, handle, ensure_ascii=False)
    print(json.dumps({'ok': True, 'identity': 'user',
                      'data': {'complete': True, 'bytes_written': 1,
                               'output_path': out_path}}, ensure_ascii=False))
    sys.exit(0)
sys.exit(2)
''' % (json.dumps(WORKBOOK, ensure_ascii=False), json.dumps(SHEETS, ensure_ascii=False)),
            encoding='utf-8')
        script.chmod(0o755)
        return str(script)

    def run_import(self, **kwargs):
        options = dict(dry_run=False, lark_binary=self.fake_lark, repo=self.repo, now=self.now)
        options.update(kwargs)
        return import_sheet.import_sheet(URL, **options)


class DryRunTests(SheetCase):
    def test_dry_run_counts_and_drops_without_writing(self):
        with patch.object(miner.urllib.request, 'urlopen',
                          side_effect=AssertionError('确定性路径不该联网')) as urlopen:
            stats, candidates = self.run_import(dry_run=True)
        self.assertEqual(urlopen.call_count, 0)
        self.assertNotIn('error', stats)
        self.assertEqual([item['name'] for item in stats['sheets']], ['Global', 'US'])
        self.assertEqual(stats['rows_scanned'], 8 + 2)
        # dry-run 仍会在内存里构建候选（为了计数与约束校验），但**不写盘、不打印**
        self.assertEqual(len(candidates), stats['candidates'])
        self.assertGreater(stats['candidates'], 0)
        self.assertIsNone(stats['output'])
        self.assertFalse((self.repo / 'var').exists(), 'dry-run 不写文件')
        # 空行/缺必要字段/手机号/成本/模板提示行都要分类计数
        self.assertEqual(stats['skipped']['empty'], 1)
        self.assertEqual(stats['skipped']['incomplete'], 1)
        self.assertEqual(stats['skipped']['pii'], 1)
        self.assertEqual(stats['skipped']['sheet_biz'], 1)
        self.assertEqual(stats['skipped']['no_price'], 1)  # '/' 价格行默认跳过
        # 丢弃列：链接与 ASIN 不进候选；成本列即使有值也不进
        self.assertIn('独立站链接', stats['dropped_columns']['Global'])
        self.assertTrue(any('ASIN' in name for name in stats['dropped_columns']['Global']))
        self.assertTrue(any('成本' in name for name in stats['dropped_columns']['Global']))

    def test_stats_do_not_contain_body(self):
        stats, candidates = self.run_import(dry_run=True)
        payload = json.dumps(stats, ensure_ascii=False)
        self.assertNotIn('LX2基础款', payload)
        self.assertNotIn('1599', payload)
        self.assertNotIn('B0TESTASIN1', payload)
        self.assertNotIn('B0TESTASIN1', json.dumps(stats, ensure_ascii=False))


class ImportTests(SheetCase):
    def test_rows_become_deterministic_candidates(self):
        stats, candidates = self.run_import()
        self.assertNotIn('error', stats)
        self.assertTrue(candidates)
        output = Path(stats['output'])
        self.assertTrue(output.is_file())
        self.assertTrue(output.name.startswith('ks-sheet-'))
        rows = [json.loads(line) for line in output.read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(rows), len(candidates))
        for row in rows:
            self.assertLessEqual(len(row['name']), 16)
            self.assertLessEqual(len(row['text']), 500)
            self.assertEqual(row['kind'], 'fact')
            self.assertEqual(row['expose'], 'know')
            self.assertEqual(row['confidence'], 0.85)
            self.assertEqual(row['status'], 'pending')
            self.assertIn('value_score', row)  # 生成器落盘前自动打分
            self.assertIn('score_parts', row)
            self.assertIn('knowledge_score', row)  # §4.7：生成器落盘时也算 K
            self.assertIn('quality_tier', row)
            self.assertTrue(row.get('source_batch', '').startswith('sheet:' + TOKEN + ':'))
            self.assertEqual(row['source_doc'].get('batch'), row['source_batch'])
            self.assertRegex(row['text'], r'数据截至 \d{4}-\d{2}-\d{2}')
            ref = row['evidence_refs'][0]
            self.assertTrue(ref.startswith(TOKEN + '#'), ref)
            self.assertRegex(ref, r'^%s#[A-Za-z0-9]+!\d+$' % TOKEN)
            self.assertEqual(miner.filter_hits(row['name'] + '\n' + row['text']), [],
                             '候选出现了过滤器命中')
        # 链接 / ASIN / 成本列不许进正文
        joined = '\n'.join(row['text'] for row in rows)
        self.assertNotIn('example.test', joined)
        self.assertNotIn('B0TESTASIN', joined)
        self.assertNotIn('核算成本', joined)
        self.assertNotIn('500 元', joined)
        self.assertNotIn('13800138000', joined)

    def test_market_and_price_wording(self):
        _stats, candidates = self.run_import(sheets=['US'])
        self.assertTrue(candidates)
        for row in candidates:
            self.assertIn('市场：US', row['text'])
            self.assertIn('参考在售价：', row['text'])
            self.assertIn('平台在售价，非成本，随活动变化', row['text'])
        joined = '\n'.join(row['text'] for row in candidates)
        self.assertIn('日常 $1699 / 大促 $1399', joined)

    def test_duplicate_names_get_market_suffix(self):
        _stats, candidates = self.run_import()
        names = [row['name'] for row in candidates]
        self.assertEqual(len(names), len(set(names)), 'name 必须全局唯一')
        self.assertTrue(any(name.endswith('(US)') for name in names),
                        '同名套装在第二个市场要加 (US) 后缀')

    def test_long_name_and_includes_are_truncated(self):
        _stats, candidates = self.run_import(sheets=['Global'])
        long_row = [row for row in candidates if row['evidence_refs'][0].endswith('!7')][0]
        self.assertLessEqual(len(long_row['name']), 16)
        self.assertLessEqual(len(long_row['text']), 500)
        self.assertIn('日常 $999', long_row['text'])
        self.assertIn('大促 $899', long_row['text'])

    def test_name_unique_within_one_sheet(self):
        cells = list(GLOBAL_CELLS) + [
            ['LX10', 'LX2基础款20W-20W Standard Bundle', '另一个包含', '$499', '', '', ''],
        ]
        sheets = dict(SHEETS)
        sheets['sh-global'] = cells
        workbook = json.loads(json.dumps(WORKBOOK))
        workbook['data']['sheets'][0]['row_count'] = len(cells)
        self.fake_lark = self.write_fake_lark_custom(workbook, sheets)
        _stats, candidates = self.run_import(sheets=['Global'])
        names = [row['name'] for row in candidates]
        self.assertEqual(len(names), len(set(names)))

    def write_fake_lark_custom(self, workbook, sheets):
        script = Path(self.temp.name) / 'fake-lark-cli-2'
        script.write_text('#!/usr/bin/python3\n# -*- coding: utf-8 -*-\n' + '''
import json, sys
args = sys.argv[1:]
WORKBOOK = json.loads(%r)
SHEETS = json.loads(%r)

def opt(name, default=None):
    if name in args:
        index = args.index(name)
        if index + 1 < len(args):
            return args[index + 1]
    return default

if '+workbook-info' in args:
    print(json.dumps(WORKBOOK, ensure_ascii=False))
    sys.exit(0)
sheet_id = opt('--sheet-id')
out_path = opt('--output-path')
rows = SHEETS[sheet_id]
payload = {'ranges': [{'cells': [[{'value': value} for value in row] for row in rows],
                       'row_indices': list(range(1, len(rows) + 1))}]}
with open(out_path, 'w', encoding='utf-8') as handle:
    json.dump(payload, handle, ensure_ascii=False)
print(json.dumps({'ok': True, 'data': {'complete': True, 'bytes_written': 1}}))
''' % (json.dumps(workbook, ensure_ascii=False), json.dumps(sheets, ensure_ascii=False)),
            encoding='utf-8')
        script.chmod(0o755)
        return str(script)

    def test_missing_required_column_is_an_error(self):
        bad_cells = [['产品类型', '套装名称', '公司限价 美元', '独立站链接'],
                     ['LX2', 'LX2套装', '$199', 'https://example.test/p']]
        sheets = dict(SHEETS)
        sheets['sh-global'] = bad_cells
        workbook = json.loads(json.dumps(WORKBOOK))
        workbook['data']['sheets'][0]['row_count'] = len(bad_cells)
        self.fake_lark = self.write_fake_lark_custom(workbook, sheets)
        stats, candidates = self.run_import(dry_run=True, sheets=['Global'])
        self.assertIn('error', stats)
        self.assertIn('套装包含', stats['error'])
        self.assertEqual(candidates, [])


class HelperTests(unittest.TestCase):
    def test_parse_sheet_url(self):
        self.assertEqual(import_sheet.parse_sheet_url(URL), (URL, TOKEN, 'example.test'))
        self.assertEqual(import_sheet.parse_sheet_url(TOKEN), (TOKEN, TOKEN, None))

    def test_header_normalization_handles_newline_and_fullwidth(self):
        header = import_sheet.normalize_header('公司限价　美元\n（常规活动价）')
        self.assertIn('公司限价', header)
        self.assertNotIn('\n', header)
        self.assertNotIn('　', header)

    def test_parse_price_formats(self):
        self.assertEqual(import_sheet.parse_price('日常$1599 大促＄1299', 'US'), ('$', '1599', '1299'))
        self.assertEqual(import_sheet.parse_price('日常活动1199\n闪促/大促1099', 'US'),
                         ('$', '1199', '1099'))
        self.assertEqual(import_sheet.parse_price('大促1529￡', 'UK'), ('£', '', '1529'))
        self.assertEqual(import_sheet.parse_price('＄1299', 'US'), ('$', '1299', ''))
        self.assertEqual(import_sheet.parse_price('$1,299', 'US'), ('$', '1,299', ''))
        self.assertEqual(import_sheet.parse_price('/', 'US'), ('$', '', ''))

    def test_make_unique_name_compresses_suffix(self):
        taken = set()
        first = import_sheet.make_unique_name('LX2基础款20W-20W Standard Bundle', 'Global', taken)
        second = import_sheet.make_unique_name('LX2基础款20W-20W Standard Bundle', 'US', taken)
        self.assertLessEqual(len(first), 16)
        self.assertLessEqual(len(second), 16)
        self.assertNotEqual(first, second)
        self.assertTrue(second.endswith('(US)'))


class CliEntryTests(SheetCase):
    def test_main_dry_run_returns_0_and_prints_stats(self):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = import_sheet.main(['--url', URL, '--sheets', 'Global', '--dry-run',
                                      '--lark-cli', self.fake_lark])
        self.assertEqual(code, 0)
        stats = json.loads(out.getvalue())
        self.assertTrue(stats['dry_run'])
        self.assertEqual(stats['sheets'][0]['name'], 'Global')



class ReplaceTests(SheetCase):
    """D2：--replace 先撤旧批、再写新批；撤回中途失败必须回滚、保留旧批。"""

    def setUp(self):
        super().setUp()
        self.home = Path(self.temp.name) / 'home'
        self.home.mkdir()
        self.batch = 'sheet:%s:Global,US' % TOKEN
        self.ledger = self.repo / 'var' / 'knowledge-ledger.jsonl'

    def seed_old_batch(self, count=2, with_batch=True):
        from bridge.knowledge_miner import append_ledger
        entries = []
        for index in range(count):
            row = {'id': 'old-%d' % index, 'name': '旧套装%d' % index,
                   'text': '旧批候选正文 %d（旧价）' % index, 'kind': 'fact',
                   'expose': 'know', 'confidence': 0.85, 'source_batch': self.batch,
                   'source_doc': {'token': TOKEN, 'sheet': 'Global', 'batch': self.batch}}
            if not with_batch:
                row.pop('source_batch')
            append_ledger(self.repo, row, 'k-old-%d' % index, False)
            entries.append(('k-old-%d' % index, row))
        return entries

    def run_replace(self, **kwargs):
        options = dict(dry_run=False, lark_binary=self.fake_lark, repo=self.repo,
                       now=self.now, replace=True, yes=True, home=self.home)
        options.update(kwargs)
        return import_sheet.import_sheet(URL, **options)

    def test_replace_revokes_old_then_writes_new_batch(self):
        old = self.seed_old_batch()
        revoked = []

        def fake_revoke(home, ks_id, client_req_id=None):
            revoked.append(ks_id)
            return {'state': 'ok', 'revoked_at_ms': 1}

        with patch.object(import_sheet.shared_teach, 'revoke_teaching', fake_revoke):
            stats, candidates = self.run_replace()
        self.assertNotIn('error', stats)
        self.assertEqual(revoked, [ks_id for ks_id, _row in old])
        self.assertEqual(stats['replace']['old_count'], 2)
        self.assertTrue(candidates)
        output = Path(stats['output'])
        self.assertTrue(output.is_file())
        rows = [json.loads(line) for line in output.read_text(encoding='utf-8').splitlines()]
        self.assertTrue(all(row['source_batch'] == self.batch for row in rows))
        self.assertTrue(all('数据截至' in row['text'] for row in rows))

    def test_replace_midway_failure_rolls_back_and_keeps_old(self):
        self.seed_old_batch()
        calls = []

        def fake_revoke(home, ks_id, client_req_id=None):
            calls.append(('revoke', ks_id))
            if len(calls) == 1:
                return {'state': 'ok', 'revoked_at_ms': 1}
            return {'state': 'error', 'error_code': 'internal'}

        shares = []

        def fake_share(home, **kwargs):
            shares.append(kwargs)
            return {'state': 'ok', 'id': 'k-restored', 'deduped': False}

        with patch.object(import_sheet.shared_teach, 'revoke_teaching', fake_revoke), \
                patch.object(import_sheet.shared_teach, 'share_teaching', fake_share):
            stats, _candidates = self.run_replace()
        self.assertIn('error', stats)
        self.assertEqual(stats['exit_code'], 4)
        self.assertEqual(stats['replace']['rollback']['restored'], 1)
        self.assertEqual(len(shares), 1)
        self.assertIn('旧批候选正文', shares[0]['text'])  # 回滚用的是账本快照
        self.assertNotIn('output', [key for key in stats if stats.get(key)], 
                         '失败时不许写新批')
        self.assertIsNone(stats.get('output'))

    def test_replace_unshare_unavailable_prints_manual_checklist(self):
        self.seed_old_batch(count=1)

        def fake_revoke(home, ks_id, client_req_id=None):
            return {'state': 'unauthorized', 'error_code': 'unauthorized'}

        with patch.object(import_sheet.shared_teach, 'revoke_teaching', fake_revoke):
            stats, _candidates = self.run_replace()
        self.assertIn('error', stats)
        self.assertIn('撤回', stats['error'])
        self.assertEqual(stats['replace']['manual_checklist'][0]['ks_id'], 'k-old-0')
        self.assertIsNone(stats.get('output'))

    def test_replace_dry_run_prints_plan_without_revoke_or_write(self):
        self.seed_old_batch(count=1)
        calls = []
        with patch.object(import_sheet.shared_teach, 'revoke_teaching',
                          side_effect=lambda home, ks_id, client_req_id=None: calls.append(ks_id)), \
                patch.object(miner.urllib.request, 'urlopen',
                             side_effect=AssertionError('dry-run 不许联网')):
            stats, _candidates = self.run_replace(dry_run=True)
        self.assertEqual(calls, [])
        self.assertEqual(stats['replace']['old_count'], 1)
        self.assertIn('dry-run', stats['replace']['mode'])
        self.assertFalse((self.repo / 'var' / 'candidates').exists())

    def test_replace_requires_yes_on_non_tty(self):
        self.seed_old_batch(count=1)
        calls = []
        with patch.object(import_sheet.shared_teach, 'revoke_teaching',
                          side_effect=lambda home, ks_id, client_req_id=None: calls.append(ks_id)), \
                patch.object(import_sheet.sys.stdin, 'isatty', return_value=False):
            stats, _candidates = self.run_replace(yes=False)
        self.assertIn('error', stats)
        self.assertEqual(calls, [])
        self.assertIn('--yes', stats['error'])

    def test_old_ledger_without_source_batch_is_matched_by_source_ref(self):
        self.seed_old_batch(count=1, with_batch=False)
        revoked = []
        with patch.object(import_sheet.shared_teach, 'revoke_teaching',
                          side_effect=lambda home, ks_id, client_req_id=None: revoked.append(ks_id) or
                          {'state': 'ok', 'revoked_at_ms': 1}):
            stats, _candidates = self.run_replace()
        self.assertEqual(stats['replace']['old_count'], 1)
        self.assertEqual(revoked, ['k-old-0'])


    def test_old_batch_falls_back_to_candidate_rows_without_ledger(self):
        # D2 迁移：账本为空时，用候选文件里已 accept 的行反推旧批（真实 168 条就是这种）
        path = self.repo / 'var' / 'candidates' / 'ks-sheet-20261127.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        old_row = {'id': 'c-old', 'name': '旧套装', 'text': '旧批正文：套装包含 LX2。',
                   'kind': 'fact', 'expose': 'know', 'confidence': 0.85,
                   'status': 'accepted', 'ks_id': 'k-legacy-1',
                   'source_doc': {'token': TOKEN, 'title': TITLE, 'sheet': 'Global'},
                   'source_batch': self.batch}
        path.write_text(json.dumps(old_row, ensure_ascii=False) + '\n', encoding='utf-8')
        revoked = []

        def fake_revoke(home, ks_id, client_req_id=None):
            revoked.append(ks_id)
            return {'state': 'ok', 'revoked_at_ms': 1}

        with patch.object(import_sheet.shared_teach, 'revoke_teaching', fake_revoke):
            stats, candidates = self.run_replace(sheets=['Global'])
        self.assertEqual(stats['replace']['old_count'], 1)
        self.assertEqual(revoked, ['k-legacy-1'])
        self.assertTrue(candidates)
