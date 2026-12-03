# -*- coding: utf-8 -*-
"""Python 侧跨语言一致性语料测试：`tests/corpus/token_conformance.jsonl`（F-11 / Q-01）。

**这份语料是 Python（bridge 客户端）与 Go（KS 服务端）之间的合同**：两侧读同一份文件，
谁改了分词/归一化行为谁就红。Go 侧由 `knowledge/internal/textnorm/conformance_test.go`
按同一套判据验；这里是 Python 侧的那一半，缺了它这条合同就只是"Go 说了算"。

钉死的口径（2026-11-27 裁定，`KS-SPEC.md` §6.1/§6.2/§6.4 已同步）：

- 每行 `normalized == normalize(text)`；`tokens == tokens(text)`——**对原文调用**，
  **不是** `tokens(normalize(text))`（含全角/零宽的行两者本来就不同，语料把差异如实钉住）；
- `sha256 == sha256(normalized 的 UTF-8 字节)`（就是库里的 `text_hash`），**不是**原文哈希；
- `tests/corpus/norm_impl_hash.txt` == `sha256("\\n".join(sorted(每一行原文)))`；
- `tokens()` **不去重、不截断**（去重/上限 64 只在 Go 侧 `indexTokens`，见 SPEC §6.2）——
  所以出现几百 token 的长文本行是**预期**，不是漏钉。

判据可复跑：

    /usr/bin/python3 -m pytest tests/test_token_conformance.py -q
    /usr/bin/python3 tools/gen_token_corpus.py --check      # 生成器侧的同一判据

改语料（`--out`）而不 review、或改 `teach_tokens.py` 后没重跑语料，两边都会红。
"""

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from teach_tokens import normalize, tokens

REPO_ROOT = Path(__file__).resolve().parent.parent
CORPUS_DIR = REPO_ROOT / 'tests' / 'corpus'
CORPUS_PATH = CORPUS_DIR / 'token_conformance.jsonl'
HASH_PATH = CORPUS_DIR / 'norm_impl_hash.txt'
GEN_PATH = REPO_ROOT / 'tools' / 'gen_token_corpus.py'

#: 每行的键与顺序：多了少了、换了顺序都算手改。
FIELDS = ('text', 'normalized', 'tokens', 'sha256')
#: 最少行数（Q-01 要求 ≥200）。
MIN_ROWS = 200
#: normalize 的截断（码点）。
MAX_RUNES = 500
#: SPEC §6.1 第 2 步必须删干净的字符类（C0 除 \t\n\r、DEL、C1、零宽、bidi）。
_INVISIBLE = re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f'
                        '\u200b-\u200d\ufeff\u202a-\u202e\u2066-\u2069]')
_HEX64 = re.compile(r'^[0-9a-f]{64}$')


def _lines():
    """语料的原始行（不带换行）。"""
    return CORPUS_PATH.read_text(encoding='utf-8').splitlines()


def _rows():
    return [json.loads(line) for line in _lines()]


def _offenders(mismatches):
    """把"逐行不一致"收成一条可读的断言消息（一次看到全部，而不是只看到第一条）。"""
    return ('语料与实现不一致 %d 处：\n' % len(mismatches)) + '\n'.join(mismatches[:20])


def test_corpus_file_is_utf8_lf_ascii_without_bom():
    raw = CORPUS_PATH.read_bytes()
    assert not raw.startswith(b'\xef\xbb\xbf'), '语料不能有 BOM'
    assert b'\r' not in raw, '语料只能有 LF，不能有 CR'
    assert raw.endswith(b'\n'), '语料末尾要有一个换行'
    assert all(byte < 0x80 for byte in raw), '语料应是纯 ASCII（中文/零宽都走 \\uXXXX 转义）'
    raw.decode('ascii')


def test_corpus_has_enough_unique_sorted_rows():
    rows = _rows()
    assert len(rows) >= MIN_ROWS, '语料只有 %d 行，少于 %d' % (len(rows), MIN_ROWS)
    texts = [row['text'] for row in rows]
    assert len(set(texts)) == len(texts), '语料里有重复的 text 行'
    keys = [(row['text'], row['tokens']) for row in rows]
    assert keys == sorted(keys), '语料必须按 (text, tokens) 升序'


def test_every_line_is_a_four_field_object_in_order():
    bad = []
    for number, line in enumerate(_lines(), 1):
        try:
            row = json.loads(line)
        except ValueError as error:
            bad.append('第 %d 行 JSON 解析失败：%s' % (number, error))
            continue
        if not isinstance(row, dict):
            bad.append('第 %d 行不是 JSON 对象' % number)
            continue
        if tuple(row.keys()) != FIELDS:
            bad.append('第 %d 行键不对：%r（应为 %r）' % (number, tuple(row.keys()), FIELDS))
            continue
        if not isinstance(row['text'], str) or not isinstance(row['normalized'], str):
            bad.append('第 %d 行 text/normalized 不是字符串' % number)
        if not isinstance(row['tokens'], list) or not all(isinstance(token, str) for token in row['tokens']):
            bad.append('第 %d 行 tokens 不是字符串数组' % number)
        if not isinstance(row['sha256'], str) or not _HEX64.match(row['sha256']):
            bad.append('第 %d 行 sha256 不是 64 位小写 hex' % number)
    assert not bad, _offenders(bad)


def test_normalize_matches_every_row():
    bad = []
    for number, row in enumerate(_rows(), 1):
        got = normalize(row['text'])
        if got != row['normalized']:
            bad.append('第 %d 行 text=%r\n  normalize=%r\n  语料    =%r'
                       % (number, row['text'][:40], got, row['normalized']))
    assert not bad, _offenders(bad)


def test_tokens_match_every_row_on_raw_text():
    """`tokens` 是 `tokens(text)`，对**原文**调用——这正是最容易抄错的一行。"""
    bad = []
    for number, row in enumerate(_rows(), 1):
        got = tokens(row['text'])
        if got != row['tokens']:
            bad.append('第 %d 行 text=%r\n  tokens(text)=%r\n  语料       =%r'
                       % (number, row['text'][:40], got, row['tokens']))
    assert not bad, _offenders(bad)


def test_tokens_are_not_computed_on_normalized_text():
    """反向守卫：语料确实钉的是 raw 口径，而不是"恰好两者相等"。"""
    differing = [row for row in _rows() if tokens(row['text']) != tokens(normalize(row['text']))]
    assert differing, ('语料里没有任何一行 tokens(text) != tokens(normalize(text))：'
                       '要么全角/零宽行被删了，要么 tokens 被改成对 normalized 调用了')


def test_sha256_is_sha256_of_normalized():
    bad = []
    for number, row in enumerate(_rows(), 1):
        got = hashlib.sha256(row['normalized'].encode('utf-8')).hexdigest()
        if got != row['sha256']:
            bad.append('第 %d 行 sha256 不一致\n  实算=%s\n  语料=%s' % (number, got, row['sha256']))
    assert not bad, _offenders(bad)


def test_norm_impl_hash_matches_baseline():
    lines = _lines()
    expected = hashlib.sha256('\n'.join(sorted(lines)).encode('utf-8')).hexdigest()
    raw = HASH_PATH.read_text(encoding='utf-8')
    assert raw.endswith('\n'), 'norm_impl_hash.txt 末尾要有一个换行'
    recorded = raw.strip()
    assert _HEX64.match(recorded), 'norm_impl_hash.txt 应是单行 64 位小写 hex，实际 %r' % recorded
    assert recorded == expected, (
        '基线 hash 与语料不一致：文件 %s，按语料重算 %s\n'
        '只改了一边就会这样，按 tests/corpus/README.md 重跑 tools/gen_token_corpus.py --out 并 review' %
        (recorded, expected))


def test_normalized_is_clean_and_capped():
    """归一化结果本身要过 SPEC §6.1 的形态判据（不只是"和语料相等"）。"""
    bad = []
    for number, row in enumerate(_rows(), 1):
        value = row['normalized']
        if len(value) > MAX_RUNES:
            bad.append('第 %d 行 normalized 有 %d 码点（上限 %d）' % (number, len(value), MAX_RUNES))
        match = _INVISIBLE.search(value)
        if match:
            bad.append('第 %d 行 normalized 还留着不可见字符 %r' % (number, match.group(0)))
        if value != value.strip() or '  ' in value:
            bad.append('第 %d 行 normalized 首尾/连续空白没压干净：%r' % (number, value[:40]))
        if value != value.strip('\u3000'):
            bad.append('第 %d 行 normalized 残留全角空格' % number)
    assert not bad, _offenders(bad)


def test_coverage_guard_for_required_shapes():
    """覆盖不是"看行数"，而是"这些形状各至少有一行"，删了哪类都会红。"""
    rows = _rows()
    texts = [row['text'] for row in rows]
    token_lists = [row['tokens'] for row in rows]
    normalized = [row['normalized'] for row in rows]

    def any_token(predicate):
        return any(predicate(token) for tokens_of_row in token_lists for token in tokens_of_row)

    assert any('\u4e00' <= ch <= '\u9fff' for text in texts for ch in text), '缺中文行'
    assert any_token(lambda token: len(token) == 2 and all('\u4e00' <= ch <= '\u9fff' for ch in token)), \
        '缺中文二元组（tokens 里应有 2 字汉字词）'
    assert any_token(lambda token: len(token) == 1 and '\u4e00' <= token <= '\u9fff'), \
        '缺单字（长度 1 的汉字段要保留单字）'
    assert any(token in ('lp3000', 'abc123', 'sku_0001') for tokens_of_row in token_lists for token in tokens_of_row), \
        '缺 ASCII 连写（大小写/数字/下划线）'
    assert any(any('\u4e00' <= ch <= '\u9fff' for ch in text)
               and any('a' <= ch.lower() <= 'z' or ch.isdigit() for ch in text) for text in texts), \
        '缺中英混合行'
    assert any(set(text) <= set('！？，。；：——……（）') and text for text in texts), '缺纯标点行'
    assert any(row['normalized'] != row['text'] for row in rows), '缺需要归一化的行（NFKC）'
    assert any('\u200b' in text or '\ufeff' in text or '\u202a' in text for text in texts), \
        '缺零宽/双向控制符行'
    assert any('\x7f' in text for text in texts), '缺 DEL（U+007F）行：SPEC §6.1 第 2 步显式删它'
    assert any(len(text) > MAX_RUNES and len(row['normalized']) == MAX_RUNES
               for text, row in zip(texts, rows)), '缺长文本行（原文 >500 码点、归一化截到 500）'
    assert any(not tokens_of_row for tokens_of_row in token_lists), '缺 tokens 为空的行（应写 []）'
    assert any(len(tokens_of_row) > 64 for tokens_of_row in token_lists), \
        '缺 token 数 >64 的行：tokens() 不去重不截断（64 上限只属于 indexTokens）'


def test_generator_check_passes_on_this_corpus():
    """生成器与测试用同一套判据：任何一边被改坏都要在这一步暴露。"""
    result = subprocess.run(
        [sys.executable, str(GEN_PATH), '--check', str(CORPUS_PATH)],
        cwd=str(REPO_ROOT), capture_output=True, text=True)
    assert result.returncode == 0, (
        'gen_token_corpus.py --check 失败（rc=%d）：\n%s\n%s'
        % (result.returncode, result.stdout, result.stderr))
    recorded = HASH_PATH.read_text(encoding='utf-8').strip()
    assert recorded in result.stdout, '生成器报告的 norm_impl_hash 与基线文件不一致：\n%s' % result.stdout


if __name__ == '__main__':  # 允许 `python3 tests/test_token_conformance.py` 直接跑
    sys.exit(pytest.main([__file__, '-q']))
