#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书表格 → 候选教材（C-02）。**不走 LLM：一行 = 一条，确定性，数字不改写。**

背景（2026-11-27 主人口径，见 KS-MINING §10.1）：表格里的"公司限价/日常价/大促价"是
**各平台渠道的在售价（公开可查）**，不是成本/利润，可以进共享库；成本/毛利/薪酬/客户名单
仍然一律不进。因为一张表 7 个子表、几百行、全是价格数字，交给 LLM 只会改数字，
所以这条路径是**纯规则**：表头映射 → 行 → 候选，可复跑、可 diff。

纪律与另外两条入口一致：

1. **只读**表格（`lark-cli sheets +workbook-info` / `+cells-get`，read 风险级）；
2. 大表用 `--output-path` 落临时文件再解析（265K 字符不进 stdout）；
3. 整行命中机密/隐私/成本类 → 整行丢弃并计数；**价格形态放行**（这是本任务的口径变更）；
4. 产出只到 `var/candidates/ks-sheet-<date>.jsonl`；写 KS 只能走 `review_candidates.py accept`；
5. 统计只打印计数/表名/列名，**不打印正文**（产品名与价格都不出现在统计里）。
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import teach_tokens  # noqa: E402
from bridge import host, knowledge_miner, shared_teach  # noqa: E402
from bridge.knowledge_miner import (  # noqa: E402
    accepted_batch_candidates, batch_entries, read_ledger,
)
from tools import mine_teachings as miner  # noqa: E402

#: 子表名顺序与市场标签一致（Global 是"全球汇总表"，也当市场看）。
MARKET_LABELS = ('Global', 'US', 'UK', 'EU', 'DE', 'JP', 'CA')
#: 表头规范化后要保留的列（子串匹配）。
KEEP_COLUMNS = {'type': '产品类型', 'name': '套装名称', 'includes': '套装包含', 'price': '限价'}
#: 这些列一律**丢弃**（链接/编码/成本/客户类）。丢弃列不出现在候选正文里。
DROP_COLUMN_WORDS = ('ASIN', 'SKU', '独立站', '链接', '成本', '毛利', '利润', '薪酬', '工资',
                     '年终奖', '客户', '联系方式', '未发布', '未上市', '原价')
#: 本任务口径：价格形态放行；只拦"明显不是公开在售价"的东西。
#: 注意这里**不放** '报价|底价|折扣'（那是审计口径；本表里"公司限价/大促价"是官方公开价）。
SHEET_BIZ = re.compile(r'(成本|毛利|利润|净利|薪酬|工资|年终奖|客户名单|客户联系方式|'
                       r'联系方式|未发布|未上市|进货价|采购价|含税进价)')
#: 行级过滤器：密钥/隐私/机密（复用挖矿的同一套）+ 本表口径的业务敏感词。
ROW_FILTERS = (
    ('hard_secret', miner.HARD_SECRET),
    ('pii', miner.PII),
    ('confidential', miner.CONFIDENTIAL),
    ('sheet_biz', SHEET_BIZ),
)
#: 币种：表头里写"美元/英镑/欧元/日元/加元"，单元格里可能用全角符号。
CURRENCY_BY_MARKET = {'Global': '$', 'US': '$', 'UK': '£', 'EU': '€', 'DE': '€',
                      'JP': '¥', 'CA': '$'}
CURRENCY_SYMBOLS = {'$': '$', '＄': '$', '£': '£', '￡': '£', '€': '€',
                    '¥': '¥', '￥': '¥', '元': '¥'}
TEXT_MAX = miner.TEXT_MAX
NAME_MAX = miner.NAME_MAX
DEFAULT_CONFIDENCE = 0.85


class SheetError(Exception):
    """抓取/解析失败（信息里不带表格正文）。"""


# ---------------------------------------------------------------------------
# lark-cli 调用（只读；大表走 --output-path）
# ---------------------------------------------------------------------------


def parse_sheet_url(value):
    """``--url`` → ``(url, token, host)``。支持 /sheets/<token> 与裸 token。"""
    raw = (value or '').strip()
    if not raw:
        raise SheetError('--url 不能为空：要飞书表格 URL 或 spreadsheet token')
    match = re.search(r'https?://([^/\s]+)/sheets/([A-Za-z0-9]+)', raw)
    if match:
        return raw, match.group(2), match.group(1)
    return raw, raw, None


def _offload_dir():
    """lark-cli 的 ``--output-path`` 只允许 cwd / ``/tmp`` / ``~/files`` 三个根。

    macOS 的 ``tempfile.gettempdir()`` 是 ``/var/folders/...``，会被拒（rc=2，
    "unsafe output path"）。所以这里显式用 ``/tmp``，没有就退回当前目录。
    """
    for candidate in ('/tmp', os.getcwd()):
        try:
            probe = tempfile.mkdtemp(prefix='.ks-sheet-probe-', dir=candidate)
            os.rmdir(probe)
            return candidate
        except OSError:
            continue
    return None


def _run_lark(argv, timeout=240):
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except OSError as error:
        raise SheetError('调不起 lark-cli（%s）：%s' % (argv[0], error)) from None
    except subprocess.TimeoutExpired:
        raise SheetError('lark-cli 超时（%.0fs）' % timeout) from None
    return done


def _json_from_stdout(done):
    try:
        payload = json.loads(done.stdout)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def fetch_workbook(url, *, lark_binary=None, timeout=240):
    """子表清单：``{'token','title','sheets':[{sheet_id,sheet_name,row_count,column_count}]}``。"""
    binary = lark_binary or os.environ.get('LARK_CLI') or 'lark-cli'
    attempts = []
    for identity in ('user', None):
        argv = [binary, 'sheets', '+workbook-info', '--url', url, '--format', 'json']
        if identity:
            argv += ['--as', identity]
        done = _run_lark(argv, timeout=timeout)
        if done.returncode != 0:
            attempts.append('%s:rc=%s' % (identity or 'default', done.returncode))
            continue
        payload = _json_from_stdout(done)
        if payload is None or payload.get('ok') is False:
            attempts.append('%s:not-ok' % (identity or 'default'))
            continue
        data = payload.get('data') or {}
        sheets = data.get('sheets') or []
        result = []
        for sheet in sheets:
            if not isinstance(sheet, dict) or not sheet.get('sheet_id'):
                continue
            result.append({'sheet_id': sheet['sheet_id'],
                           'sheet_name': str(sheet.get('sheet_name') or ''),
                           'row_count': int(sheet.get('row_count') or 0),
                           'column_count': int(sheet.get('column_count') or 0)})
        if not result:
            attempts.append('%s:no-sheets' % (identity or 'default'))
            continue
        modified = data.get('modified_time')
        as_of = None
        if isinstance(modified, (int, float)) and modified > 0:
            as_of = time.strftime('%Y-%m-%d', time.localtime(modified))
        return {'token': data.get('token') or parse_sheet_url(url)[1],
                'title': str(data.get('title') or ''), 'sheets': result,
                'modified_time': modified if isinstance(modified, (int, float)) else None,
                'as_of': as_of or time.strftime('%Y-%m-%d'),
                'identity': payload.get('identity') or identity or 'default'}
    raise SheetError('取子表清单失败（先确认 `lark-cli auth login` 且你有该表格读权限）：%s'
                     % '；'.join(attempts or ['no-output']))


def col_letter(number):
    number = max(1, int(number))
    letters = ''
    while number:
        number, rem = divmod(number - 1, 26)
        letters = chr(ord('A') + rem) + letters
    return letters


def fetch_cells(url, sheet, *, lark_binary=None, timeout=240):
    """读一个子表全部单元格（A1:last），返回 ``(rows, row_indices)``。

    ``rows`` 是二维 list，元素为单元格字符串（空字符串表示空）。
    大表必须落文件：``--output-path`` 模式下 stdout 只有小回执（bytes/complete）。
    """
    binary = lark_binary or os.environ.get('LARK_CLI') or 'lark-cli'
    rows_count = int(sheet.get('row_count') or 0) or 1
    cols_count = int(sheet.get('column_count') or 0) or 1
    worksheet_range = 'A1:%s%d' % (col_letter(cols_count), rows_count)
    attempts = []
    offload_root = _offload_dir()
    if offload_root is None:
        raise SheetError('找不到 lark-cli 允许的落盘目录（cwd / /tmp / ~/files 都不可写）')
    for identity in ('user', None):
        with tempfile.TemporaryDirectory(prefix='ks-sheet-', dir=offload_root) as workdir:
            out_path = str(Path(workdir) / 'cells.json')
            argv = [binary, 'sheets', '+cells-get', '--url', url,
                    '--sheet-id', str(sheet['sheet_id']), '--range', worksheet_range,
                    '--format', 'json', '--output-path', out_path]
            if identity:
                argv += ['--as', identity]
            done = _run_lark(argv, timeout=timeout)
            if done.returncode != 0:
                attempts.append('%s/%s:rc=%s' % (sheet.get('sheet_name'), identity or 'default',
                                                 done.returncode))
                continue
            receipt = _json_from_stdout(done) or {}
            data = receipt.get('data') or {}
            if data.get('complete') is False:
                attempts.append('%s/%s:truncated' % (sheet.get('sheet_name'),
                                                     identity or 'default'))
                continue
            try:
                payload = json.loads(Path(out_path).read_text(encoding='utf-8'))
            except (OSError, ValueError):
                attempts.append('%s/%s:bad-file' % (sheet.get('sheet_name'),
                                                    identity or 'default'))
                continue
            ranges = payload.get('ranges') or []
            if not ranges:
                attempts.append('%s/%s:no-ranges' % (sheet.get('sheet_name'),
                                                     identity or 'default'))
                continue
            first = ranges[0]
            if first.get('truncated'):
                attempts.append('%s/%s:truncated-range' % (sheet.get('sheet_name'),
                                                           identity or 'default'))
                continue
            raw_rows = []
            for row in first.get('cells') or []:
                values = []
                for cell in row:
                    value = cell.get('value') if isinstance(cell, dict) else cell
                    if value is None:
                        value = ''
                    elif isinstance(value, (dict, list)):
                        value = json.dumps(value, ensure_ascii=False)
                    values.append(str(value).strip())
                raw_rows.append(values)
            return raw_rows, list(first.get('row_indices') or [])
    raise SheetError('读子表 %s 失败：%s' % (sheet.get('sheet_name'),
                                           '；'.join(attempts or ['no-output'])))


# ---------------------------------------------------------------------------
# 表头映射与行 → 候选
# ---------------------------------------------------------------------------


def normalize_header(value):
    """表头规范化：NFKC、去换行/空白/斜杠括号（"公司限价 英镑\\n（常规活动价）" → "公司限价英镑常规活动价"）。"""
    text = teach_tokens.normalize(str(value or ''))
    return re.sub(r'[\s/\\（）()【】\[\]-]+', '', text)


def map_columns(header_row):
    """表头行 → ``(column_map, dropped_columns)``；``column_map`` 是 语义键 → 列下标。"""
    columns = {}
    dropped = {}
    for index, raw in enumerate(header_row):
        label = normalize_header(raw)
        if not label:
            continue
        if any(word in label for word in DROP_COLUMN_WORDS):
            dropped[str(raw).strip()[:40]] = index
            continue
        for key, word in KEEP_COLUMNS.items():
            if key in columns:
                continue
            if word in label:
                columns[key] = index
                break
    return columns, dropped


def parse_price(value, market):
    """价格单元格 → ``(currency, daily, promo)``。

    真实格式（同一列里混着）：
    ``日常$1599 大促＄1299`` / ``日常￡1399 大促￡1229`` / ``大促1529￡`` /
    ``日常活动1199⏎闪促/大促1099`` / ``＄1299`` / ``$1,299`` / ``/``（无价）。

    解析按"标签 + 数字"成对取：先认 日常/常规 → daily，再认 大促/闪促/促销 → promo；
    **不能简单地在"活动"后面抓第一个数字**——"日常活动1199"会把 daily 抓成 promo。
    """
    text = teach_tokens.normalize(str(value or ''))
    default_unit = CURRENCY_BY_MARKET.get(str(market or ''), '$')
    unit = default_unit
    symbols = re.findall(r'[$£€¥＄￡￥元]', text)
    for symbol in symbols:
        unit = CURRENCY_SYMBOLS.get(symbol, unit)
        break
    if len({CURRENCY_SYMBOLS.get(symbol) for symbol in symbols}) > 1:
        # 一格混了两种币种（`日常$1599 大促£1229`）：无论按哪个符号套两个数字都会写错钱。
        # 宁可把这一格当"无价"（后续按 keep_no_price 规则处理），也不改写数字
        # （2026-12-01 圆桌 A12）。
        return unit, '', ''

    def _number(raw):
        return re.sub(r'[^\d.,]', '', raw or '').strip('.,')

    daily = promo = ''
    pattern = re.compile(r'(日常|常规|大促|闪促|促销)\s*(?:活动|价|：|:)?\s*([^\d]{0,3})\s*([\d][\d,.]*)')
    for label, symbol_text, number in pattern.findall(text):
        number = _number(number)
        if not number:
            continue
        own = [CURRENCY_SYMBOLS.get(sym) for sym in re.findall(r'[$£€¥＄￡￥元]', symbol_text or '')]
        own = [item for item in own if item]
        if own and own[-1] != unit:
            # 这个数字自己带着另一种币种符号：整格作废（不改写数字/币种）
            return unit, '', ''
        if label in ('日常', '常规') and not daily:
            daily = number
        elif label in ('大促', '闪促', '促销') and not promo:
            promo = number
    if not daily and not promo:
        match = re.search(r'([\d][\d,.]*)', text)
        daily = _number(match.group(1)) if match else ''
    return unit, daily, promo


def _clean_name(value):
    """套装名称 → 短名候选：去括号补充说明、压空白、截断到 NAME_MAX。"""
    text = teach_tokens.normalize(str(value or ''))
    text = re.sub(r'[（(][^）)]*[）)]', '', text)  # 去括号注释
    text = re.sub(r'\s+', ' ', text).strip()
    return text[:NAME_MAX]


def make_unique_name(base, market, taken):
    """短名去重：先原名；重名再 ``base(市场)``（压缩 base 保证总长 ≤ NAME_MAX）。"""
    base = (base or '').strip() or '套装'
    if len(base) > NAME_MAX:
        base = base[:NAME_MAX]
    if base not in taken:
        taken.add(base)
        return base
    suffix = '(%s)' % market if market else '(1)'
    stem = base[:max(1, NAME_MAX - len(suffix))]
    candidate = stem + suffix
    index = 2
    while candidate in taken:
        suffix = '(%s%d)' % (market, index) if market else '(%d)' % index
        stem = base[:max(1, NAME_MAX - len(suffix))]
        candidate = stem + suffix
        index += 1
    taken.add(candidate)
    return candidate


def build_text(includes, market, unit, daily, promo, as_of=None):
    """一行 → 候选正文（≤500）：套装包含 + 市场 + 公开在售价（含"非成本/随活动变化"口径）。"""
    includes = re.sub(r'\s+', ' ', str(includes or '')).strip()
    price = ''
    if daily and promo and daily != promo:
        price = '日常 %s%s / 大促 %s%s' % (unit, daily, unit, promo)
    elif daily:
        price = '%s%s' % (unit, daily)
    elif promo:
        price = '%s%s' % (unit, promo)
    head = '套装包含：%s。' % includes if includes else ''
    tail = '市场：%s；' % market if market else ''
    if price:
        tail += '参考在售价：%s（平台在售价，非成本，随活动变化' % price
    else:
        tail += '参考在售价：暂无标注（平台在售价，非成本，随活动变化'
    if as_of:
        tail += '；数据截至 %s' % as_of
    tail += '）'
    text = head + tail
    if len(text) > TEXT_MAX:
        # 超限时先砍"套装包含"（价格与口径更重要），再兜底硬截。
        room = TEXT_MAX - len(tail)
        if room > 0:
            text = '套装包含：%s。' % includes[:max(0, room - 7)] + tail
        text = text[:TEXT_MAX]
    return text


def row_filter_hits(row, columns):
    """行级过滤器。返回命中名字列表。

    分两类目标：
    - **密钥/隐私/机密**：扫整行（包括被丢弃列里的值）——链接/备注里也可能混进手机号；
    - **业务敏感词**（成本/毛利/客户名单…）：只扫**保留进正文的列**。理由：成本列是正常
      表格结构（表头已丢弃），它的值只是数字；如果连"成本"这两个字出现就丢行，
      整张表会因为一个列名全军覆没（这正是本任务口径要避免的误杀）。
    """
    retained_indexes = {index for index in columns.values() if isinstance(index, int)}
    retained = [row[index] for index in sorted(retained_indexes) if index < len(row)]
    everything = [cell for cell in row if cell]
    hits = []
    for name, pattern in ROW_FILTERS:
        targets = retained if name == 'sheet_biz' else everything
        if any(pattern.search(str(cell)) for cell in targets if cell):
            hits.append(name)
    return hits


# ---------------------------------------------------------------------------
# 核心流程
# ---------------------------------------------------------------------------



def batch_id_for(token, sheet_names):
    """同一表格 + 同一子表集合 → 同一 source_batch（跨次重导对得上）。"""
    names = ','.join(sorted(str(name) for name in (sheet_names or ())))
    return 'sheet:%s:%s' % (token, names)


def _alive(entries):
    """账本里的"还活着"的条目：`--replace` 会写带 `revoked_at_ms` 的墓碑，墓碑不能再当旧批。"""
    return [entry for entry in entries if entry.get('ks_id') and not entry.get('revoked_at_ms')]


def old_batch_entries(repo, batch_id, token, sheet_names):
    """找旧批：① source_batch 账本 → ② 无 source_batch 的旧账本（source_ref 前缀）
    → ③ 候选文件里已 accept 的历史行（D2 之前的 168 条就是这种）。"""
    entries = _alive(batch_entries(repo, batch_id))
    if entries:
        return entries
    prefixes = {'doc:%s:%s' % (token, name) for name in (sheet_names or ())}
    if not prefixes:
        prefix = 'doc:%s' % token
        entries = _alive([entry for entry in read_ledger(repo)
                          if str(entry.get('source_ref') or '').startswith(prefix)])
    else:
        entries = _alive([entry for entry in read_ledger(repo)
                          if entry.get('source_ref') in prefixes])
    if entries:
        return entries
    return accepted_batch_candidates(repo, token, sheet_names)


def revoke_old_batch(home, entries, repo=None):
    """先撤旧批；任一条失败 → 按账本快照回滚已撤条目（不半替换）。

    撤成功一条就补一条**墓碑**（``bridge/knowledge_miner.append_ledger_tombstone``）：否则后续
    accept 按旧账本"幂等跳过"，被撤的条目永远不会重建——云端少数据、本地却记 accepted
    （2026-11-30 圆桌 P0）。

    返回 ``{'revoked': [...], 'error': str|None, 'rollback': {'restored': n, 'failed': [...]}}``。
    """
    repo = REPO if repo is None else repo
    revoked = []
    for entry in entries:
        result = shared_teach.revoke_teaching(home, entry['ks_id'])
        if result.get('state') == 'ok':
            revoked.append(entry)
            try:
                knowledge_miner.append_ledger_tombstone(repo, entry, reason='import-replace')
            except OSError as error:  # noqa: BLE001 - 墓碑写不进去要报出来，但不能当成撤批成功
                return {'revoked': revoked,
                        'error': '墓碑写不进去（%s）：先修 var/ledger.jsonl 的权限再重跑'
                                 % type(error).__name__,
                        'rollback': {'restored': 0, 'failed': []}}
            continue
        report = {'revoked': revoked, 'error': '撤回 %s 失败（%s）' % (
            entry.get('ks_id'), result.get('error_code') or result.get('state')),
            'rollback': {'restored': 0, 'failed': []}}
        for done in reversed(revoked):
            snapshot = done.get('snapshot') if isinstance(done.get('snapshot'), dict) else {}
            if not snapshot.get('text') or not snapshot.get('kind'):
                report['rollback']['failed'].append(done.get('ks_id'))
                continue
            try:
                restored = shared_teach.share_teaching(
                    home, kind=snapshot['kind'], text=snapshot['text'],
                    name=snapshot.get('name'), scope=snapshot.get('scope') or 'company',
                    expose=snapshot.get('expose') or 'know',
                    confidence=snapshot.get('confidence')
                    if isinstance(snapshot.get('confidence'), (int, float)) else 1.0,
                    source=snapshot.get('source'))
            except Exception as error:  # noqa: BLE001 - 回滚失败要报出来，不能崩
                report['rollback']['failed'].append(done.get('ks_id'))
                report['rollback']['error'] = '%s: %s' % (type(error).__name__, str(error)[:120])
                continue
            if restored.get('state') == 'ok':
                report['rollback']['restored'] += 1
            else:
                report['rollback']['failed'].append(done.get('ks_id'))
        return report
    return {'revoked': revoked, 'error': None, 'rollback': {'restored': 0, 'failed': []}}


def import_sheet(url, *, sheets=None, dry_run=False, lark_binary=None, repo=REPO,
                 now=None, confidence=DEFAULT_CONFIDENCE, keep_no_price=False,
                 replace=False, yes=False, home=None):
    """表格 → 候选。返回 ``(stats, candidates)``；``dry_run`` 不写文件。

    ``replace=True``（D2）：同一 ``source_batch``（token + 子表集合）重导时，先按账本
    `teach unshare` 撤旧批；**任一条撤回失败就回滚已撤条目并保留旧批**（不半替换）。
    统计里只有表名/计数/被丢弃的列名，**没有产品名与价格**。
    """
    day = time.strftime('%Y%m%d')
    stats = {'dry_run': bool(dry_run), 'url': url, 'spreadsheet_token': None,
             'title': None, 'sheets': [], 'rows_scanned': 0, 'nonempty_rows': 0,
             'skipped': {'empty': 0, 'incomplete': 0, 'no_price': 0, 'duplicate': 0},
             'dropped_columns': {}, 'candidates': 0, 'output': None,
             'confidence': confidence}
    for name, _pattern in ROW_FILTERS:
        stats['skipped'][name] = 0
    try:
        url_arg, token_hint, _host = parse_sheet_url(url)
        workbook = fetch_workbook(url_arg, lark_binary=lark_binary)
    except SheetError as error:
        stats['error'] = str(error)
        return stats, []
    stats['spreadsheet_token'] = workbook.get('token') or token_hint
    stats['title'] = workbook.get('title') or ''
    wanted = None
    if sheets:
        wanted = {str(item).strip().lower() for item in sheets if str(item).strip()}
    selected = []
    for sheet in workbook['sheets']:
        name = str(sheet.get('sheet_name') or '')
        if wanted is not None and name.lower() not in wanted:
            continue
        selected.append(sheet)
    if not selected:
        stats['error'] = '没有匹配的子表：%s（可用：%s）' % (
            ','.join(sorted(wanted or [])),
            ','.join(str(item.get('sheet_name')) for item in workbook['sheets']))
        return stats, []
    batch_id = batch_id_for(stats['spreadsheet_token'],
                           [str(item.get('sheet_name') or '') for item in selected])
    as_of = workbook.get('as_of')
    stats['source_batch'] = batch_id
    stats['data_as_of'] = as_of
    candidates = []
    taken_names = set()
    seen_texts = set()
    for sheet in selected:
        sheet_name = str(sheet.get('sheet_name') or '')
        sheet_stats = {'name': sheet_name, 'rows': 0, 'nonempty': 0, 'candidates': 0}
        try:
            rows, _row_indices = fetch_cells(url_arg, sheet, lark_binary=lark_binary)
        except SheetError as error:
            stats['error'] = str(error)
            return stats, candidates
        sheet_stats['rows'] = len(rows)
        header_index = None
        for index, row in enumerate(rows):
            if any(cell for cell in row):
                header_index = index
                break
        if header_index is None:
            stats['sheets'].append(sheet_stats)
            continue
        columns, dropped_columns = map_columns(rows[header_index])
        if dropped_columns:
            stats['dropped_columns'][sheet_name] = list(dropped_columns)
        missing = [KEEP_COLUMNS[key] for key in ('name', 'includes') if key not in columns]
        if missing:
            stats['error'] = '子表 %s 的表头缺少必需列（%s）：表结构变了，先停下人工确认' % (
                sheet_name, ','.join(missing))
            return stats, candidates
        for offset, row in enumerate(rows[header_index + 1:]):
            real_row = header_index + 2 + offset  # 1 起算的真实行号
            stats['rows_scanned'] += 1
            cells = [cell for cell in row if cell]
            if not cells:
                stats['skipped']['empty'] += 1
                continue
            stats['nonempty_rows'] += 1
            sheet_stats['nonempty'] += 1
            hits = row_filter_hits(row, columns)
            if hits:
                for name in hits:
                    stats['skipped'][name] += 1
                continue
            name_value = row[columns['name']] if columns['name'] < len(row) else ''
            includes_value = row[columns['includes']] if columns['includes'] < len(row) else ''
            price_index = columns.get('price')
            price_value = row[price_index] if price_index is not None and price_index < len(row) else ''
            if not name_value or not includes_value:
                stats['skipped']['incomplete'] += 1
                continue
            unit, daily, promo = parse_price(price_value, sheet_name)
            if not daily and not promo:
                # 解析不出价格（单元格是 '/'、空、或表头行）：多半是占位/未上架，默认不进候选。
                stats['skipped']['no_price'] += 1
                if not keep_no_price:
                    continue
            market = sheet_name
            name = make_unique_name(_clean_name(name_value), market, taken_names)
            text = build_text(includes_value, market, unit, daily, promo, as_of=as_of)
            text_key = teach_tokens.text_hash(text)
            if text_key in seen_texts:
                stats['skipped']['duplicate'] += 1
                continue
            seen_texts.add(text_key)
            source_doc = {'token': stats['spreadsheet_token'],
                          'title': stats['title'] or sheet_name,
                          'sheet': sheet_name,
                          'data_as_of': as_of,
                          'batch': batch_id}
            candidates.append({
                'id': 'c-sheet-%s-%04d' % (day, len(candidates) + 1),
                'name': name, 'text': text, 'kind': 'fact', 'expose': 'know',
                'confidence': float(confidence),
                'evidence_refs': ['%s#%s!%d' % (stats['spreadsheet_token'], sheet_name, real_row)],
                'evidence_event_ids': [],
                'source_doc': source_doc,
                'source_batch': batch_id,
                'source_chat_ids': [],
                'created_ms': int((time.time() if now is None else now) * 1000),
                'status': 'pending', 'ks_id': None, 'reason': '飞书表格（确定性提取）',
                'model': None,
            })
            sheet_stats['candidates'] += 1
        stats['sheets'].append(sheet_stats)
    stats['candidates'] = len(candidates)
    if replace:
        old = old_batch_entries(repo, batch_id, stats['spreadsheet_token'],
                                [str(item.get('sheet_name') or '') for item in selected])
        stats['replace'] = {'batch': batch_id, 'old_count': len(old),
                            'old': [{'ks_id': entry.get('ks_id'), 'name': entry.get('name'),
                                     'source_ref': entry.get('source_ref')} for entry in old]}
        if not old:
            stats['replace']['note'] = '账本/候选里都没找到该旧批（首次导入？）'
        if dry_run:
            stats['replace']['mode'] = 'dry-run（不会撤回、不会写盘）'
            return stats, candidates
        if old and not yes and not sys.stdin.isatty():
            stats['error'] = '--replace 会写 KS（撤旧批）：非交互终端必须加 --yes'
            return stats, candidates
        if old:
            resolved_home = Path(home).expanduser() if home else host.default_home()
            outcome = revoke_old_batch(resolved_home, old, repo=repo)
            stats['replace'].update({'revoked': [entry.get('ks_id') for entry in outcome['revoked']],
                                     'rollback': outcome['rollback']})
            if outcome['error']:
                stats['error'] = ('%s；已回滚 %d 条，旧批保留未替换'
                                  % (outcome['error'], outcome['rollback']['restored']))
                stats['replace']['manual_checklist'] = [
                    {'ks_id': entry.get('ks_id'), 'name': entry.get('name')}
                    for entry in old]
                stats['exit_code'] = 4
                return stats, candidates
    if candidates and not dry_run:
        from tools import candidate_score  # 延迟导入：避免模块级循环依赖
        from bridge.knowledge_quality import apply_scores as apply_knowledge_scores
        value = candidate_score.score_rows(
            candidates, now_ms=int((time.time() if now is None else now) * 1000))
        apply_knowledge_scores(candidates)
        stats['value_tiers'] = {key: value[key] for key in
                                ('recommended', 'backlog', 'blocked', 'duplicate', 'near_duplicate')}
        path = Path(repo) / 'var' / 'candidates' / ('ks-sheet-%s.jsonl' % day)
        miner._write_candidates(path, candidates)
        stats['output'] = str(path)
    return stats, candidates


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog='tools/import_sheet.py',
        description='把飞书表格确定性转成候选教材（一行=一条，不走 LLM；只写本机 var/candidates/）')
    parser.add_argument('--url', required=True, help='飞书表格 URL 或 spreadsheet token')
    parser.add_argument('--sheets', default=None,
                        help='逗号分隔的子表名（默认全部；如 Global 或 Global,US）')
    parser.add_argument('--dry-run', action='store_true', help='只统计，不写文件')
    parser.add_argument('--replace', action='store_true',
                        help='D2：同一表格+子表集合重导时先撤旧批（按账本），再写新批')
    parser.add_argument('--yes', action='store_true',
                        help='--replace 写 KS（撤旧批）时非交互确认')
    parser.add_argument('--keep-no-price', action='store_true',
                        help='连"没有在售价（价格单元格为空或 /）"的行也收（默认跳过）')
    parser.add_argument('--lark-cli', default=None, help='lark-cli 路径（默认 PATH 或 LARK_CLI）')
    parser.add_argument('--home', default=None, help='bridge home（读 config 里的 lark_binary）')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    home = Path(args.home).expanduser() if args.home else host.default_home()
    lark_binary = args.lark_cli
    if not lark_binary:
        try:
            config = json.loads((home / 'config.json').read_text(encoding='utf-8'))
            lark_binary = config.get('lark_binary') if isinstance(config, dict) else None
        except (OSError, ValueError):
            lark_binary = None
    sheets = [item for item in (args.sheets or '').split(',') if item.strip()] or None
    stats, _candidates = import_sheet(args.url, sheets=sheets, dry_run=args.dry_run,
                                      lark_binary=lark_binary,
                                      keep_no_price=args.keep_no_price,
                                      replace=args.replace, yes=args.yes, home=home)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0 if 'error' not in stats else (stats.get('exit_code') or 2)

# 2026-12-08：本脚本的**人用入口已删除**（共享/导入/审核搬到知识库网页，见 docs/ops-kb-console.md）。
# 保留的是模块函数（抽取/过滤/评分），供测试与机器侧执行器复用；不要再加 argparse 或 __main__。
