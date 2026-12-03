#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""源性价比（ROI）排序：下一个该处理哪个源（KS-INGEST §4.5，口径照抄）。

公式（**不要在本文件里改权重**，要改先改 KS-INGEST §4.5）::

    Value = 0.40·GapCoverage + 0.25·Demand + 0.20·Novelty + 0.15·Quality
    Cost  = 0.50·LLMCost     + 0.30·ReviewLoad + 0.20·Risk
    ROI   = Value / max(0.05, Cost)        A≥2 / B 1–2 / C<1

输入（全部只读）：
- 缺口画像：本机 ``state.sqlite3`` 里主人的真实提问 → 逐条 ``POST /v1/retrieve`` → 零命中者；
  ``--questions FILE`` 可直接覆盖（每行一个问题，用于离线/复现）；
- 源清单：``var/candidates/ks-*.jsonl``（按 bucket 聚合）+ ``var/ingest-queue.json``
  （``[{type:doc|sheet,url,title}]``，文件不存在就跳过）；
- KS 现有条目：``GET /v1/teachings?limit=200``（Novelty 的对照）。

纪律：**ROI 只排优先级，不自动入库**；accept 仍是唯一写 KS 出口。
输出：``var/roi/ingest-<date>.json`` + 终端表格；``--dry-run`` 不写文件。
"""

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import teach_tokens  # noqa: E402
from bridge import host, shared_teach  # noqa: E402
from bridge.knowledge_miner import (  # noqa: E402
    GREETINGS, filter_hits, load_events, load_owner,
)

#: Value / Cost 权重（KS-INGEST §4.5）。
VALUE_WEIGHTS = (('gap', 0.40), ('demand', 0.25), ('novelty', 0.20), ('quality', 0.15))
COST_WEIGHTS = (('llm', 0.50), ('review', 0.30), ('risk', 0.20))
FORMULA_VER = 'ROI-2026-11-30'
TIER_A = 2.0
TIER_B = 1.0
#: 每批 retrieve 的 query 数上限。12 条在真实 KS 上会撞 320ms/500ms 上限，先从 4 条起；
#: 失败时递归拆半重试（单条仍失败才报错），保证真实环境能跑完缺口画像。
RETRIEVE_BATCH = 4
#: 未提炼源的块长估算（§4.5：chars/1200）。
CHARS_PER_CHUNK = 1200
#: 表格源 chars 估算：行×列×每格 10 字符（只取 workbook-info，不读单元格）。
SHEET_CHARS_PER_CELL = 10


class RoiError(Exception):
    """KS 不可用/输入不可读等，不能靠猜继续的情况。"""


# ---------------------------------------------------------------------------
# 公式（唯一实现；测试直接断言这些函数）
# ---------------------------------------------------------------------------


def value_of(factors):
    return sum(weight * factors.get(key, 0.0) for key, weight in VALUE_WEIGHTS)


def cost_of(factors):
    return sum(weight * factors.get(key, 0.0) for key, weight in COST_WEIGHTS)


def roi_of(factors):
    return value_of(factors) / max(0.05, cost_of(factors))


def tier_of(roi):
    if roi >= TIER_A:
        return 'A'
    if roi >= TIER_B:
        return 'B'
    return 'C'


def advice_of(tier):
    return {'A': '立刻做', 'B': '排队', 'C': '先别做'}[tier]


def profile_hash_of(gap_questions):
    """缺口问题集合的 sha256 前 12 位（§4.6：只存散列，不入库问题原文）。"""
    joined = '\n'.join(sorted(str(question) for question in (gap_questions or ())))
    return hashlib.sha256(joined.encode('utf-8')).hexdigest()[:12]


def token_set(text):
    return set(teach_tokens.tokens(teach_tokens.normalize(text or '')))


def jaccard(first, second):
    if not first or not second:
        return 0.0
    return len(first & second) / float(len(first | second))


# ---------------------------------------------------------------------------
# 缺口画像
# ---------------------------------------------------------------------------


def _clean_question(text):
    text = str(text or '')
    text = re.sub(r'@_user_\d+\s*', ' ', text)
    text = text.replace('@', ' ')
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def load_questions(home, db_path, *, days=90, max_questions=60, questions_file=None,
                   stats=None):
    """真实提问（主人发的消息；去掉闲聊/太短/**含密钥或 PII 的**）。返回 ``[str]``。

    为什么必须过滤（2026-11-30 圆桌 P1-5）：这些问题原文会被 ``retrieve_gaps`` **发到远端 KS**。
    mining 那条路对同样内容有 ``filter_hits`` 硬拦，这里以前只过滤寒暄和长度——也就是含密钥、
    手机号、身份证的提问照样出站。``stats['filtered']`` 记下拦了几条（只计数，不回显正文）。
    """
    if questions_file:
        try:
            lines = Path(questions_file).expanduser().read_text(encoding='utf-8').splitlines()
        except OSError as error:
            raise RoiError('读不到 --questions 文件：%s' % error) from None
        out, filtered = [], 0
        for line in lines:
            text = _clean_question(line)
            if not text or text in GREETINGS:
                continue
            if len(teach_tokens.tokens(teach_tokens.normalize(text))) < 3:
                continue
            if filter_hits(text):
                filtered += 1
                continue
            if text not in out:
                out.append(text)
        if isinstance(stats, dict):
            stats['filtered'] = filtered
        return out[:max(1, int(max_questions))]
    owner = load_owner(home)
    if not owner:
        raise RoiError('config.json 里没有 target_open_id：不知道谁是主人，读不了真实提问')
    events = load_events(db_path, days)
    out, filtered = [], 0
    for event in events:
        payload = event.get('payload') or {}
        if payload.get('sender_id') != owner:
            continue
        text = _clean_question(payload.get('text'))
        if not text or text in GREETINGS:
            continue
        if len(teach_tokens.tokens(teach_tokens.normalize(text))) < 3:
            continue
        if filter_hits(text):
            filtered += 1
            continue
        if text not in out:
            out.append(text)
    if isinstance(stats, dict):
        stats['filtered'] = filtered
    return out[:max(1, int(max_questions))]


def _retrieve_items(home, items, client_req_id=None):
    """一批 retrieve；失败时递归拆半（单条仍失败才抛 RoiError）。

    返回 ``(results, budget_exhausted)``：后者是服务端明确说"这条没算完"的 ref 集合，
    它们**不是**知识缺口（2026-11-30 圆桌 P1-2）。
    """
    result = shared_teach.fetch_remote(home, items, budget_ms=320,
                                       client_req_id=client_req_id)
    if result.get('state') == 'ok':
        exhausted = result.get('budget_exhausted') or []
        return (result.get('results') or {},
                {str(ref) for ref in exhausted if isinstance(ref, (str, int))})
    if len(items) > 1:
        middle = len(items) // 2
        left, left_exhausted = _retrieve_items(home, items[:middle], client_req_id)
        right, right_exhausted = _retrieve_items(home, items[middle:], client_req_id)
        merged = {}
        merged.update(left)
        merged.update(right)
        return merged, left_exhausted | right_exhausted
    raise RoiError('KS retrieve 不可用（%s）：先修链路再算缺口'
                   % (result.get('error_code') or result.get('state')))


#: 这些 reason 说明"KS 没给出可判断的答案"，**不能**当成知识缺口。
UNKNOWN_REASONS = frozenset(('too_short', 'query_too_short', 'budget_exhausted',
                             'rate_limited', 'not_ready'))


def retrieve_gaps(home, questions, *, client_req_id=None):
    """逐条 retrieve → 三分类：命中 / **真缺口** / 不知道。

    为什么必须分三类（2026-11-30 圆桌 P1-2）：以前只要 ``charter``/``notes`` 都为空就算缺口，
    于是"服务端预算耗尽（``budget_exhausted``）""问题太短被拒（``too_short``）""这一批根本没返回"
    全都被当成缺口。缺口画像/vvROI 的 GapCoverage、Demand 直接建立在假缺口上，整张排序表看起来
    正常却全是错的。不知道的条目单独计数，比例过高时**报错**而不是继续算。
    """
    hits, gaps, unknown = [], [], []
    for start in range(0, len(questions), RETRIEVE_BATCH):
        batch = questions[start:start + RETRIEVE_BATCH]
        items = [{'event_ref': 'q%d' % (start + index), 'text': text}
                 for index, text in enumerate(batch)]
        results, exhausted = _retrieve_items(home, items, client_req_id)
        for index, text in enumerate(batch):
            ref = 'q%d' % (start + index)
            if ref in exhausted:
                unknown.append(text)      # 服务端说这条没算完：不知道，不是缺口
                continue
            if ref not in results:
                # 没进 budget_exhausted 却没返回：按契约是"零命中"（老行为保持不变）。
                gaps.append(text)
                continue
            entry = results.get(ref) or {}
            reason = str(entry.get('reason') or '').strip().lower()
            if reason in UNKNOWN_REASONS:
                unknown.append(text)
                continue
            if (entry.get('charter') or []) or (entry.get('notes') or []):
                hits.append(text)
            else:
                gaps.append(text)
    return {'questions': len(questions), 'hits': hits, 'gaps': gaps, 'unknown': unknown}


def gap_weights(gap_questions):
    """缺口 token 频次权重：每条缺口问题内去重后 +1。"""
    weights = {}
    for question in gap_questions:
        for token in token_set(question):
            weights[token] = weights.get(token, 0) + 1
    return weights


def gap_coverage(source_tokens, weights):
    """GapCoverage = 源 token 命中的缺口权重 / 全部缺口权重（封顶 1）。"""
    total = sum(weights.values())
    if not total or not source_tokens:
        return 0.0
    return min(1.0, sum(weight for token, weight in weights.items()
                        if token in source_tokens) / float(total))


def demand_ratio(source_tokens, questions, min_overlap=2):
    """Demand = 与源 token 重叠 ≥2 的真实提问占比。"""
    if not questions or not source_tokens:
        return 0.0
    matched = sum(1 for question in questions
                  if len(source_tokens & token_set(question)) >= min_overlap)
    return matched / float(len(questions))


def novelty_of(source_texts, ks_texts, ks_hashes=None):
    """Novelty = 1 - 与 KS 正文的最大 Jaccard；text_hash 已存在 → 0。"""
    if not source_texts:
        return 0.0
    ks_hashes = set(ks_hashes or ())
    source_sets = [token_set(text) for text in source_texts]
    if ks_hashes:
        for text in source_texts:
            if teach_tokens.text_hash(teach_tokens.normalize(text)) in ks_hashes:
                return 0.0
    best = 0.0
    for source_set in source_sets:
        for ks_text in ks_texts:
            best = max(best, jaccard(source_set, token_set(ks_text)))
    return max(0.0, 1.0 - best)


def quality_of(*, has_title, avg_block_chars, recommended_ratio):
    """结构分：标题/表格 +0.4；平均块长 200–1200 +0.3；推荐档占比 ≥10% +0.3。"""
    score = 0.0
    if has_title:
        score += 0.4
    if 200 <= avg_block_chars <= 1200:
        score += 0.3
    if recommended_ratio >= 0.10:
        score += 0.3
    return min(1.0, score)


def factor_bundle(*, source_tokens, source_texts, gap_weight, questions, ks_texts,
                  has_title, avg_block_chars, recommended_ratio, chunks, review_count):
    factors = {
        'gap': round(gap_coverage(source_tokens, gap_weight), 3),
        'demand': round(demand_ratio(source_tokens, questions), 3),
        'novelty': round(novelty_of(source_texts, ks_texts), 3),
        'quality': round(quality_of(has_title=has_title,
                                    avg_block_chars=avg_block_chars,
                                    recommended_ratio=recommended_ratio), 3),
        'llm': round(min(1.0, max(0, chunks) / 40.0), 3),
        'review': round(min(1.0, max(0, review_count) / 20.0), 3),
        'risk': 0.0,
    }
    return factors


# ---------------------------------------------------------------------------
# 源清单
# ---------------------------------------------------------------------------


def _content_of(row):
    source_doc = row.get('source_doc') if isinstance(row.get('source_doc'), dict) else {}
    return row.get('title') or source_doc.get('title') or source_doc.get('sheet') or ''


def _mean_chars(texts):
    if not texts:
        return 0.0
    return sum(len(text) for text in texts) / float(len(texts))


def candidate_sources(repo, *, gap_weight, questions, ks_texts, ks_hashes):
    """已有候选文件 → 源（一个文件一个源）+ 一批 backlog 聚合源。"""
    root = Path(repo) / 'var' / 'candidates'
    sources = []
    backlog_rows = []
    for path in sorted(root.glob('ks-*.jsonl')) if root.is_dir() else []:
        rows = []
        for line in path.read_text(encoding='utf-8').splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        if not rows:
            continue
        pending = [row for row in rows
                   if (row.get('status') or 'pending') == 'pending'
                   and row.get('bucket') in ('recommended', 'backlog', 'near_duplicate')]
        blocked = [row for row in rows if row.get('bucket') == 'blocked']
        backlog = [row for row in pending if row.get('bucket') in ('backlog', 'near_duplicate')]
        backlog_rows.extend(backlog)
        if not pending and not blocked:
            continue
        texts = [str(row.get('text') or '') for row in pending]
        tokens = set()
        for text in texts:
            tokens |= token_set(text)
        recommended = sum(1 for row in pending if row.get('bucket') == 'recommended')
        factors = factor_bundle(
            source_tokens=tokens, source_texts=texts, gap_weight=gap_weight,
            questions=questions, ks_texts=ks_texts,
            has_title=any(_content_of(row) for row in pending + blocked),
            avg_block_chars=_mean_chars(texts) if texts else 0.0,
            recommended_ratio=(recommended / float(len(pending))) if pending else 0.0,
            # Review = 人审成本：**待人审条数**（pending）。以前用"推荐数"，
            # 100 条 pending 只有 10 条推荐时人审成本被低估 10 倍（2026-11-30 圆桌 P1）。
            chunks=len(pending) or 1, review_count=len(pending))
        blocked_ratio = len(blocked) / float(len(rows))
        pii_hit = bool(filter_hits('\n'.join(texts + [str(row.get('name') or '')
                                                      for row in blocked])))
        factors['risk'] = round(min(1.0, blocked_ratio + (0.5 if pii_hit else 0.0)), 3)
        value, cost = value_of(factors), cost_of(factors)
        tokens_in_file = set()
        for row in pending + blocked:
            source_doc = row.get('source_doc') if isinstance(row.get('source_doc'), dict) else {}
            if isinstance(source_doc.get('token'), str) and source_doc['token']:
                tokens_in_file.add(source_doc['token'])
        sources.append({'id': 'candidates:%s' % path.name, 'type': 'candidates',
                        'title': path.name,
                        'ref': next(iter(tokens_in_file)) if len(tokens_in_file) == 1 else None,
                        'factors': factors,
                        'value': round(value, 3), 'cost': round(cost, 3),
                        'roi': round(roi_of(factors), 3),
                        'tier': tier_of(roi_of(factors)),
                        'pending': len(pending), 'blocked': len(blocked),
                        'recommended': recommended, 'backlog': len(backlog)})
    if backlog_rows:
        texts = [str(row.get('text') or '') for row in backlog_rows]
        tokens = set()
        for text in texts:
            tokens |= token_set(text)
        factors = factor_bundle(
            source_tokens=tokens, source_texts=texts, gap_weight=gap_weight,
            questions=questions, ks_texts=ks_texts,
            has_title=any(_content_of(row) for row in backlog_rows),
            avg_block_chars=_mean_chars(texts), recommended_ratio=0.0,
            chunks=len(backlog_rows), review_count=len(backlog_rows))
        value, cost = value_of(factors), cost_of(factors)
        sources.append({'id': 'backlog:all', 'type': 'backlog',
                        'title': '全部候选文件里的 backlog 复审',
                        'factors': factors, 'value': round(value, 3),
                        'cost': round(cost, 3),
                        'roi': round(roi_of(factors), 3),
                        'tier': tier_of(roi_of(factors)),
                        'pending': len(backlog_rows), 'blocked': 0,
                        'recommended': 0, 'backlog': len(backlog_rows)})
    return sources


def fetch_doc_text(url, *, lark_binary=None):
    """只取正文（不调模型）。失败抛 RoiError（由调用方跳过并记录）。"""
    from tools import import_doc
    try:
        fetched = import_doc.fetch_doc(url, lark_binary=lark_binary)
    except Exception as error:  # noqa: BLE001 - 单篇失败要能跳过，不炸整张表
        raise RoiError('取文档失败：%s' % str(error)[:160]) from None
    return fetched.get('text') or '', fetched.get('title') or '', fetched.get('token') or ''


def fetch_sheet_shape(url, *, lark_binary=None):
    """只取行列数（+workbook-info）。"""
    from tools import import_sheet
    try:
        workbook = import_sheet.fetch_workbook(url, lark_binary=lark_binary)
    except Exception as error:  # noqa: BLE001
        raise RoiError('取表格失败：%s' % str(error)[:160]) from None
    sheets = workbook.get('sheets') or []
    rows = sum(int(item.get('row_count') or 0) for item in sheets)
    cols = max([int(item.get('column_count') or 0) for item in sheets] or [0])
    return (rows, cols, [str(item.get('sheet_name') or '') for item in sheets],
            workbook.get('title') or '', workbook.get('token') or '')


def queue_sources(repo, *, gap_weight, questions, ks_texts, ks_hashes=None,
                  lark_binary=None, skipped=None):
    """``var/ingest-queue.json`` 里的待处理源；文件不存在/坏行 → 跳过，不崩。"""
    path = Path(repo) / 'var' / 'ingest-queue.json'
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except OSError:
        return []
    except ValueError:
        (skipped if skipped is not None else []).append(
            {'id': 'queue', 'reason': 'ingest-queue.json 不是合法 JSON'})
        return []
    items = raw.get('items') if isinstance(raw, dict) else raw
    sources = []
    for index, item in enumerate(items or []):
        if not isinstance(item, dict):
            continue
        url = item.get('url') or item.get('token')
        kind = str(item.get('type') or item.get('kind') or '').lower()
        title = str(item.get('title') or url or 'source-%d' % index)
        source_id = 'queue:%s' % (item.get('id') or title)[:80]
        if not url or kind not in ('doc', 'sheet'):
            if skipped is not None:
                skipped.append({'id': source_id, 'reason': 'type/url 不合法'})
            continue
        try:
            ref = ''
            if kind == 'doc':
                text, fetched_title, ref = fetch_doc_text(url, lark_binary=lark_binary)
                title = title or fetched_title
                texts = [text] if text else []
                chars = len(text)
                chunks = max(1, int(math.ceil(chars / float(CHARS_PER_CHUNK))))
                has_title = bool(title)
                avg_block = chars / float(chunks) if chunks else 0.0
                recommended_ratio = 0.0
            else:
                rows, cols, sheet_names, fetched_title, ref = fetch_sheet_shape(
                    url, lark_binary=lark_binary)
                title = title or fetched_title
                chars = max(0, rows * cols * SHEET_CHARS_PER_CELL)
                chunks = max(1, int(math.ceil(chars / float(CHARS_PER_CHUNK))))
                texts = [' '.join([title] + sheet_names)]
                has_title = bool(title or sheet_names)
                avg_block = chars / float(chunks) if chunks else 0.0
                recommended_ratio = 0.0
        except RoiError as error:
            if skipped is not None:
                skipped.append({'id': source_id, 'reason': str(error)})
            continue
        tokens = set()
        for text in texts:
            tokens |= token_set(text)
        factors = factor_bundle(
            source_tokens=tokens, source_texts=texts, gap_weight=gap_weight,
            questions=questions, ks_texts=ks_texts, has_title=has_title,
            avg_block_chars=avg_block, recommended_ratio=recommended_ratio,
            chunks=chunks, review_count=chunks)
        pii_hit = bool(filter_hits('\n'.join(texts)))
        factors['risk'] = round(0.5 if pii_hit else 0.0, 3)
        value, cost = value_of(factors), cost_of(factors)
        sources.append({'id': source_id, 'type': kind, 'title': title,
                        'url': url, 'ref': ref or None, 'chars': chars, 'chunks': chunks,
                        'factors': factors, 'value': round(value, 3),
                        'cost': round(cost, 3),
                        'roi': round(roi_of(factors), 3),
                        'tier': tier_of(roi_of(factors))})
    return sources


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------


def reason_of(source):
    factors = source['factors']
    return ('缺口覆盖%.2f/需求%.2f/新颖%.2f/质量%.2f；成本LLM%.2f/评审%.2f/风险%.2f'
            % (factors.get('gap', 0), factors.get('demand', 0), factors.get('novelty', 0),
               factors.get('quality', 0), factors.get('llm', 0), factors.get('review', 0),
               factors.get('risk', 0)))


def print_table(sources, top=None):
    rows = sources if top is None else sources[:max(1, int(top))]
    print('%-3s %-42s %-6s %-6s %-6s %-2s %-6s %s'
          % ('#', '源', 'V', 'C', 'ROI', '档', '建议', '理由'))
    for index, source in enumerate(rows, 1):
        print('%-3d %-42s %-6.3f %-6.3f %-6.2f %-2s %-6s %s'
              % (index, source['id'][:42], source['value'], source['cost'],
                 source['roi'], source['tier'], advice_of(source['tier']),
                 reason_of(source)))


def _read_latest(path):
    """读 ROI 快照（坏文件/缺失都返回 None：explain 不该因为快照坏了就失败）。"""
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def explain_source(sources, needle, latest=None):
    """解释某个源：优先用 latest.json 里的**落盘因子**（可复算），没有才用现算的。"""
    if isinstance(latest, dict):
        stored = [source for source in latest.get('sources') or ()
                  if isinstance(source, dict) and
                  (needle in str(source.get('id') or '') or
                   needle in str(source.get('title') or ''))]
        if stored:
            print('（来自 var/roi/latest.json，computed_at=%s，profile_hash=%s）'
                  % (latest.get('computed_at'), latest.get('profile_hash')))
            sources = stored
    matched = [source for source in sources
               if needle in source['id'] or needle in str(source.get('title') or '')]
    if not matched:
        print('没有匹配的源：%r' % needle, file=sys.stderr)
        return 2
    for source in matched:
        print('源：%s（%s）' % (source['id'], source.get('title')))
        print('  类型：%s · 待处理=%s · blocked=%s · 推荐=%s · backlog=%s'
              % (source.get('type'), source.get('pending'), source.get('blocked'),
                 source.get('recommended'), source.get('backlog')))
        # 权重从 VALUE_WEIGHTS / COST_WEIGHTS 取：硬编码一份就是第二份真值（圆桌 P1）。
        for key, weight in VALUE_WEIGHTS:
            print('  Value %-8s × %.2f = %.3f'
                  % (key, weight, weight * source['factors'].get(key, 0)))
        for key, weight in COST_WEIGHTS:
            print('  Cost  %-8s × %.2f = %.3f'
                  % (key, weight, weight * source['factors'].get(key, 0)))
        print('  V=%.3f  C=%.3f  ROI=%.2f（%s → %s）'
              % (source['value'], source['cost'], source['roi'],
                 source['tier'], advice_of(source['tier'])))
        if isinstance(source.get('factors'), dict):
            recomputed = round(roi_of(source['factors']), 3)
            if isinstance(source.get('roi'), (int, float)) and \
                    abs(recomputed - float(source['roi'])) > 0.01:
                print('  注意：落盘 ROI 与按因子重算（%.3f）不一致，请核对权重版本' % recomputed)
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _overridden_home(home, ks_url):
    """``--ks`` 覆盖端点：复制 config 到临时 home，不动原文件。"""
    if not ks_url:
        return home, None
    parsed = urlparse(ks_url)
    if not parsed.hostname:
        raise RoiError('--ks 不是合法 URL：%r' % ks_url)
    try:
        config = json.loads((Path(home) / 'config.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise RoiError('读不到 config.json，--ks 覆盖失败') from None
    knowledge = config.get('knowledge') if isinstance(config.get('knowledge'), dict) else {}
    knowledge = dict(knowledge)
    knowledge.update({'enabled': True, 'host': parsed.hostname,
                      'port': parsed.port or 8477})
    config['knowledge'] = knowledge
    temp = Path(tempfile.mkdtemp(prefix='ks-roi-home-'))
    (temp / 'config.json').write_text(json.dumps(config, ensure_ascii=False), encoding='utf-8')
    (temp / 'config.json').chmod(0o600)
    return temp, temp


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog='tools/ingest_roi.py',
        description='按 KS-INGEST §4.5 给"下一个该处理的源"排性价比（只读，不写 KS）')
    parser.add_argument('--home', default=None, help='bridge home（默认 host.default_home()）')
    parser.add_argument('--repo', default=None, help='候选/队列所在仓库根（默认本仓库）')
    parser.add_argument('--db', default=None, help='state.sqlite3（默认 home 下）')
    parser.add_argument('--days', type=int, default=90, help='真实提问回看窗口（默认 90 天）')
    parser.add_argument('--max-questions', type=int, default=60, help='最多取多少条真实提问')
    parser.add_argument('--questions', default=None, help='离线问题文件（每行一条，覆盖 sqlite）')
    parser.add_argument('--ks', default=None, help='覆盖 KS endpoint（如 http://127.0.0.1:8477）')
    parser.add_argument('--top', type=int, default=20, help='终端表格只显示前 N 个源')
    parser.add_argument('--explain', default=None, metavar='ID', help='打印某源的因子分解')
    parser.add_argument('--dry-run', action='store_true', help='不写 var/roi/ 文件')
    parser.add_argument('--no-write', action='store_true',
                        help='同 dry-run 的写入语义（保留 --dry-run 作调用方开关）')
    return parser.parse_args(argv)


def run(args):
    repo = Path(args.repo).expanduser() if args.repo else REPO
    home = Path(args.home).expanduser() if args.home else host.default_home()
    db_path = Path(args.db).expanduser() if args.db else Path(home) / 'state.sqlite3'
    ks_home, temp_home = _overridden_home(home, args.ks)
    try:
        # ROI 的缺口画像依赖"提问原文"被服务端真正检索；`send_query_text=false` 时服务端
        # 只能回 too_short → 全被算成"不知道" → 整张表不可信（2026-12-01 圆桌 P1）。
        _ks_cfg = shared_teach.config(ks_home)
        if _ks_cfg.get('enabled') and _ks_cfg.get('send_query_text') is False:
            raise RoiError('knowledge.send_query_text=false：提问原文不外发，ROI 无法计算缺口。'
                           '要算 ROI 就临时打开它（算完关回去），或改用 --questions 离线文件')
        question_stats = {}
        questions = load_questions(home, db_path, days=args.days,
                                   max_questions=args.max_questions,
                                   questions_file=args.questions, stats=question_stats)
        gap_info = retrieve_gaps(ks_home, questions)
        gaps = gap_info['gaps']
        unknown = gap_info.get('unknown') or []
        if questions and len(unknown) > max(1, len(questions) // 2):
            raise RoiError('有一半以上的提问 KS 给不出可判断的结果（%d/%d 条"不知道"）：'
                           '先修 retrieve 链路或调大预算，算出来的缺口表会是假的'
                           % (len(unknown), len(questions)))
        weights = gap_weights(gaps)
        listed = shared_teach.list_teachings(ks_home, limit=200)
        if listed.get('state') != 'ok':
            raise RoiError('读 KS 共享库失败（%s）' % (listed.get('error_code') or listed.get('state')))
        # 新颖度对照集要读全：只看第一页会把 >200 条的库当成"旧条目不存在"→ 高估新颖度。
        try:
            all_items, _pages, truncated = shared_teach.list_all_teachings(ks_home, page_limit=200)
        except RuntimeError as error:
            raise RoiError('读 KS 共享库失败：%s' % error)
        if truncated:
            print('warning: KS 条目没读全：新颖度可能偏高', file=sys.stderr)
        ks_texts = [str(item.get('text') or '') for item in all_items]
        ks_hashes = {teach_tokens.text_hash(teach_tokens.normalize(text)) for text in ks_texts}
        skipped = []
        sources = candidate_sources(repo, gap_weight=weights, questions=questions,
                                    ks_texts=ks_texts, ks_hashes=ks_hashes)
        sources += queue_sources(repo, gap_weight=weights, questions=questions,
                                 ks_texts=ks_texts, ks_hashes=ks_hashes,
                                 skipped=skipped)
        sources.sort(key=lambda source: (-source['roi'], source['id']))
        computed_at = int(time.time() * 1000)
        profile_hash = profile_hash_of(gaps)
        records = []
        for source in sources:
            records.append({
                'id': source['id'], 'type': source['type'],
                'title': source.get('title') or '',
                'value': source['value'], 'cost': source['cost'],
                'roi': source['roi'], 'tier': source['tier'],
                # 因子必须落盘：否则事后没人能回答"为什么是这个分"，同输入重跑也无法核对。
                'factors': source.get('factors') or {},
                'computed_at': computed_at, 'profile_hash': profile_hash,
                'ref': source.get('ref'), 'url': source.get('url'),
            })
        # KS 对照集身份：Novelty 只比最近 200 条，换个库/换一天结果就变；把"比的是哪一批"
        # 固化成摘要，重跑时能确认是不是同一个对照集。
        ks_entries_hash = hashlib.sha256('\n'.join(sorted(ks_hashes)).encode('utf-8')).hexdigest()[:16]
        params = {'days': args.days, 'max_questions': args.max_questions,
                  'retrieve_batch': RETRIEVE_BATCH,
                  'ks_compared': len(ks_texts), 'ks_entries_hash': ks_entries_hash}
        result = {'generated_ms': computed_at, 'formula_ver': FORMULA_VER,
                  'profile_hash': profile_hash,
                  'params': params,
                  'weights': {'value': dict(VALUE_WEIGHTS), 'cost': dict(COST_WEIGHTS)},
                  # 每个因子的**单位**写清楚：跨源类型口径不同（条数/字符块/行×列估算），
                  # 不写单位就只能靠猜（2026-11-30 圆桌 P1）。
                  'units': {'gap': '缺口权重覆盖比 0..1', 'demand': '真实提问占比 0..1',
                            'novelty': '1-最大Jaccard 0..1', 'quality': '结构分 0..1',
                            'llm': '检索/生成单位数 ÷ 40（封顶1）',
                            'review': '待人审条数 ÷ 20（封顶1）',
                            'risk': 'blocked 占比 + PII 命中 0..1'},
                  'questions': {'total': len(questions), 'gaps': len(gaps),
                                'hit': len(gap_info['hits']),
                                'unknown': len(unknown), 'filtered': question_stats.get('filtered', 0)},
                  'ks': {'entries_compared': len(ks_texts), 'entries_hash': ks_entries_hash},
                  'sources': records, 'skipped': skipped}
        if not args.dry_run and not args.no_write:
            out_dir = Path(repo) / 'var' / 'roi'
            out_dir.mkdir(parents=True, exist_ok=True)
            body = json.dumps(result, ensure_ascii=False, indent=2)
            out_path = out_dir / ('ingest-%s.json' % time.strftime('%Y%m%d'))
            out_path.write_text(body, encoding='utf-8')
            out_path.chmod(0o600)
            latest = out_dir / 'latest.json'
            latest.write_text(body, encoding='utf-8')
            latest.chmod(0o600)
            print('已写：%s 与 %s' % (out_path.name, latest.name))
        print('缺口画像：真实提问 %d 条 → 零命中 %d 条；KS 对照条目 %d；源 %d 个'
              % (len(questions), len(gaps), len(ks_texts), len(sources)))
        if skipped:
            print('跳过 %d 个源：%s' % (len(skipped),
                                      '；'.join('%s（%s）' % (item['id'], item['reason'])
                                               for item in skipped)))
        print_table(sources, top=args.top)
        if args.explain:
            latest_path = Path(repo) / 'var' / 'roi' / 'latest.json'
            return explain_source(sources, args.explain, latest=_read_latest(latest_path))
        return 0
    finally:
        if temp_home is not None:
            import shutil
            shutil.rmtree(temp_home, ignore_errors=True)


def main(argv=None):
    args = parse_args(argv)
    try:
        return run(args)
    except RoiError as error:
        print('ROI 计算失败：%s' % error, file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
