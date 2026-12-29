#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""候选教材的人审工具（KS-MINING §6）：list / show / accept / reject。

**accept 是唯一写 KS 的路径，而且必须由人执行**：
- 不允许 `--auto-accept`（KS-MINING §9 明确不做）；
- 写库复用 `bridge/shared_teach.share_teaching`（同一套身份/超时/错误分类/D4 本地校验），
  **不新写第二套 HTTP**；
- accept 前把 §3 的机密/隐私过滤器再跑一遍（候选文件可能被人手改过）。
"""

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from bridge import host, shared_teach  # noqa: E402
from bridge.knowledge_quality import (  # noqa: E402
    TIER_BORDERLINE, TIER_NORMAL, apply_scores as apply_knowledge_scores,
    tier_of as k_tier_of,
)
from bridge.knowledge_miner import (  # noqa: E402
    FORMULA_VER, MINING_PURPOSE, append_ledger as core_append_ledger, assign_buckets,
    block_reason, bucket_of, complete as llm_complete, evidence_info, ledger_key,
    parse_candidates_json, permitted as mining_permitted, read_ledger as core_read_ledger,
    row_source_ref, text_hash,
)
from tools.mine_teachings import FILTERS, filter_hits  # noqa: E402

CANDIDATE_DIR = REPO / 'var' / 'candidates'


#: 候选文件统一前缀：挖掘（ks-mine-）、文档（ks-doc-）、表格（ks-sheet-）都是候选，
#: **默认选择必须覆盖全部**。曾经这里只 glob ks-mine-*，结果批量 accept 时静默读了挖掘文件，
#: 把 8 条低价值候选重新推上云（2026-11-27 实测事故）。
CANDIDATE_GLOB = 'ks-*.jsonl'


def candidate_files(repo=None):
    """``var/candidates/`` 下所有候选文件，按 mtime 新→旧。"""
    repo = REPO if repo is None else repo
    root = Path(repo) / 'var' / 'candidates'
    if not root.is_dir():
        return []
    files = [path for path in root.glob(CANDIDATE_GLOB) if path.is_file()]
    files.sort(key=lambda path: (path.stat().st_mtime_ns, path.name), reverse=True)
    return files


def resolve_candidate_file(explicit, repo=None):
    """返回 ``(path, error)``：显式 --file 优先；否则只在**恰好一个**候选文件时自动选。

    多个候选文件时**直接报错**而不是"挑最新的"：挖掘/文档/表格三种候选混在一起时，
    "最新的"不一定是"你想 accept 的那一组"，静默操作错文件的代价是往线上写错东西。
    """
    repo = REPO if repo is None else repo
    if explicit:
        return Path(explicit).expanduser(), None
    files = candidate_files(repo)
    if not files:
        return None, ('找不到候选文件：先跑 tools/mine_teachings.py / import_doc.py / '
                      'import_sheet.py 产出 var/candidates/ks-*.jsonl')
    if len(files) > 1:
        listing = '\n'.join('  - %s（%d 条）' % (path.name, len(load_rows(path)))
                             for path in files)
        return None, ('var/candidates/ 下有 %d 个候选文件，必须用 --file 显式指定'
                      '（防止把挖掘/文档/表格的候选混着 accept）：\n%s' % (len(files), listing))
    return files[0], None


def load_rows(path):
    rows = []
    try:
        text = Path(path).read_text(encoding='utf-8')
    except OSError:
        return rows
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def save_rows(path, rows):
    path = Path(path)
    temp = path.with_name('.%s.%s.tmp' % (path.name, os.getpid()))
    body = '\n'.join(json.dumps(row, ensure_ascii=False) for row in rows) + '\n'
    try:
        temp.write_text(body, encoding='utf-8')
        temp.chmod(0o600)
        temp.replace(path)
    except BaseException:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


def _since_cutoff_ms(value, now_ms=None):
    """``--since 7d`` / ``--since 7`` / ``--since 2026-11-20`` → 截止毫秒。"""
    if value in (None, ''):
        return None
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    text = str(value).strip().lower()
    match = re.match(r'^(\d+)\s*d?$', text)
    if match:
        return now_ms - int(match.group(1)) * 86400000
    try:
        parsed = time.strptime(text, '%Y-%m-%d')
    except ValueError:
        raise ValueError('--since 只接受 7d / 7 / 2026-11-20 这类写法：%r' % value)
    return int(time.mktime(parsed) * 1000)


def pick_row(rows, index):
    try:
        number = int(index)
    except (TypeError, ValueError):
        return None
    if not 1 <= number <= len(rows):
        return None
    return rows[number - 1]


def _evidence_text(db_path, event_ids):
    """从 events/outbox 取证据原文（人审用；只在本地终端打印）。"""
    import sqlite3
    snippets = []
    if not Path(db_path).is_file():
        return snippets
    try:
        connection = sqlite3.connect('file:%s?mode=ro' % Path(db_path).resolve(), uri=True, timeout=10)
        connection.row_factory = sqlite3.Row
    except sqlite3.Error:
        return snippets
    try:
        for event_id in event_ids:
            row = connection.execute('SELECT payload FROM events WHERE id=?', (event_id,)).fetchone()
            if row is None:
                snippets.append({'event_id': event_id, 'missing': True})
                continue
            try:
                payload = json.loads(row['payload'] or '{}')
            except ValueError:
                payload = {}
            question = payload.get('text') if isinstance(payload, dict) else ''
            reply = payload.get('reply') if isinstance(payload, dict) else None
            uuid = reply.get('uuid') if isinstance(reply, dict) else None
            answer = ''
            if isinstance(uuid, str):
                hit = connection.execute('SELECT body FROM outbox WHERE uuid=?', (uuid,)).fetchone()
                if hit is not None and isinstance(hit['body'], str):
                    answer = hit['body']
            snippets.append({'event_id': event_id,
                             'question': (question or '')[:300],
                             'answer': answer[:300]})
    finally:
        connection.close()
    return snippets


def _print_candidate(row, index):
    print('候选 #%d  id=%s  status=%s' % (index, row.get('id'), row.get('status')))
    print('  name      : %s' % row.get('name'))
    print('  kind      : %s   expose: %s   confidence: %s'
          % (row.get('kind'), row.get('expose'), row.get('confidence')))
    print('  text      : %s' % row.get('text'))
    print('  evidence  : %s' % (row.get('evidence_event_ids') or []))
    print('  reason    : %s' % (row.get('reason') or ''))
    if row.get('ks_id'):
        print('  ks_id     : %s' % row['ks_id'])


def ensure_scores(rows):
    """list/show 用：内存里补算到当前 formula_ver（不写盘；accept 不做这件事）。"""
    missing = sum(1 for row in rows if row.get('formula_ver') != FORMULA_VER)
    if missing:
        assign_buckets(rows)
        apply_knowledge_scores(rows)
    return missing


def knowledge_of(row):
    """候选的知识性分（§4.7）。缺失返回 None（accept 会要求先 --recompute）。"""
    k = row.get('knowledge_score')
    if not isinstance(k, (int, float)) or isinstance(k, bool):
        return None
    tier = row.get('quality_tier')
    if tier not in ('high', 'normal', 'borderline', 'low'):
        tier = k_tier_of(k, row.get('value_score'))
    parts = row.get('k_parts') if isinstance(row.get('k_parts'), dict) else {}
    return {'k': float(k), 'tier': tier, 'parts': parts}


def borderline_model_review(row, home):
    """边界带轻量模型复核：返回 ``(approved, detail)``；未授权/失败 → ``(None, 原因)``。

    复核与挖掘走同一公司通道、同一授权（``mining``）：没有 base URL / key 参数，
    地址、凭据与模型名都由 `bridge/company.py` 决定；错误信息只保留 company 侧
    脱敏后的文案或异常类型名。
    """
    if not mining_permitted(home, MINING_PURPOSE):
        return None, 'mining 未授权（company.permitted=false）'
    messages = [
        {'role': 'system',
         'content': ('你是团队共享教材的入库复核员。判断给定条目是否值得进入公司共享库：'
                     '只有可独立理解、可复用、非一次性闲聊的知识才通过。'
                     '只输出 JSON 数组：[{"approve": true 或 false, "reason": "一句话"}]')},
        {'role': 'user', 'content': '名称：%s\n正文：%s\n'
                                    % (row.get('name') or '', row.get('text') or '')},
    ]
    try:
        content = llm_complete(home, MINING_PURPOSE, messages)
    except ValueError as error:
        return None, '模型复核失败：%s' % str(error)[:120]
    except Exception as error:  # noqa: BLE001 - 未知异常不回显原始报文
        return None, '模型复核失败（%s）' % type(error).__name__
    items = parse_candidates_json(content)
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return None, '模型复核返回结构不合法'
    approve = items[0].get('approve') is True
    reason = str(items[0].get('reason') or '')[:120]
    return approve, reason


# ===== 账本 / 校验 / list =====
def read_ledger():
    """账本读取（实现只有一份，在 bridge/knowledge_miner.py）。"""
    return core_read_ledger(REPO)


def append_ledger(repo, row, ks_id, deduped):
    core_append_ledger(repo, row, ks_id, deduped)


ROI_LATEST_NAME = 'latest.json'


def latest_roi(repo=None):
    """读本地 ROI 快照（``var/roi/latest.json``）；缺失/坏文件返回 None（不报错）。"""
    repo = REPO if repo is None else repo
    path = Path(repo) / 'var' / 'roi' / ROI_LATEST_NAME
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _row_refs(row):
    """候选可能匹配的源标识：source_doc.token / url 里的 token / evidence ref。"""
    refs = set()
    source_doc = row.get('source_doc') if isinstance(row.get('source_doc'), dict) else {}
    token = source_doc.get('token')
    if isinstance(token, str) and token:
        refs.add(token)
    url = str(source_doc.get('url') or '')
    match = re.search(r'/(?:docx|wiki|sheets)/([A-Za-z0-9]+)', url)
    if match:
        refs.add(match.group(1))
    return refs


def _latest_ledger_entry(row):
    """账本里这一条目**最新**的一条记录（含墓碑）：用来判断它现在是否还有效。"""
    key = ledger_key(row)
    latest = None
    for entry in read_ledger():
        if (entry.get('source_ref'), entry.get('text_hash')) == key:
            latest = entry
    return latest


def roi_for_row(row, latest):
    """按 ``source_doc.token`` / ``source.ref`` 匹配 ROI 源；匹配不到返回 None。"""
    if not isinstance(latest, dict):
        return None
    refs = _row_refs(row)
    if not refs:
        return None
    for source in latest.get('sources') or ():
        if not isinstance(source, dict):
            continue
        candidates = {str(source.get('ref') or '')}
        match = re.search(r'/(?:docx|wiki|sheets)/([A-Za-z0-9]+)',
                          str(source.get('url') or ''))
        if match:
            candidates.add(match.group(1))
        if refs & candidates:
            return {'value': source.get('value'), 'cost': source.get('cost'),
                    'roi': source.get('roi'), 'tier': source.get('tier'),
                    'computed_at': source.get('computed_at'),
                    'profile_hash': source.get('profile_hash')}
    return None


def quality_payload(row, roi):
    """§4.6 + §4.7：S′/bucket/formula_ver/K/tier/k_parts +（可选）源级 ROI 快照。"""
    knowledge = knowledge_of(row) or {'k': None, 'tier': None, 'parts': {}}
    return {'s_prime': row.get('value_score'), 'bucket': bucket_of(row),
            'formula_ver': row.get('formula_ver'),
            'k': knowledge['k'], 'tier': knowledge['tier'],
            'k_parts': knowledge['parts'], 'roi': roi}


def _validate_row(row, args, home):
    """写前校验（D1-2/3/4）：返回 ``(code, reason)``；0 表示可写。"""
    if row.get('formula_ver') != FORMULA_VER:
        return 2, ('候选不是当前排序分版本（formula_ver=%s）：先跑 '
                   'tools/candidate_score.py --recompute' % row.get('formula_ver'))
    bucket = bucket_of(row)
    if bucket == 'blocked':
        return 2, '硬闸门拦截（%s）：该候选永不写入' % (row.get('blocked_reason') or 'blocked')
    if bucket == 'duplicate':
        return 2, '同文重复（text_hash 已存在）：默认不写'
    if bucket in ('backlog', 'near_duplicate') and not getattr(args, 'include_backlog', False):
        return 2, '%s 里的候选需要用 --include-backlog 显式指定' % bucket
    hits = _candidate_filter_hits(row, allow_biz=getattr(args, 'allow_biz', False))
    if hits:
        return 2, '候选命中机密/隐私过滤器 %s（候选文件可能被手改过，先删掉敏感内容）' % ','.join(hits)
    # §4.7 K 闸门（放在硬闸门/版本校验之后）：
    knowledge = knowledge_of(row)
    if knowledge is None:
        return 2, ('候选还没有知识性分 K：先跑 tools/candidate_score.py --recompute --all')
    k = knowledge['k']
    tier = knowledge['tier']
    if tier == 'low' or k < TIER_BORDERLINE:
        if not getattr(args, 'force', False):
            return 2, ('知识性分过低（K=%.3f < %.2f）：默认拒绝入库；确要入库加 --force '
                       '（会写 tier=low、confidence≤0.5）' % (k, TIER_BORDERLINE))
        return 0, None
    if tier == 'borderline' or k < TIER_NORMAL:
        if not getattr(args, 'review_borderline', False):
            return 2, ('边界带（K=%.3f，0.40–0.45）：默认拒绝；加 --review-borderline 做一次模型复核'
                       % k)
        approved, detail = borderline_model_review(row, home)
        if approved is None:
            return 2, '边界复核不可用：%s' % detail
        if not approved:
            return 2, '边界复核未通过：%s' % (detail or '模型认为不值得入库')
        return 0, None
    return 0, None


def cmd_list(rows, args):
    include_backlog = bool(getattr(args, 'include_backlog', False))
    include_blocked = bool(getattr(args, 'include_blocked', False))
    include_duplicates = bool(getattr(args, 'include_duplicates', False))
    pending_only = bool(getattr(args, 'pending', False))
    min_score = getattr(args, 'min_score', None)
    min_knowledge = getattr(args, 'min_knowledge', None)
    want_tier = getattr(args, 'tier', None)
    cutoff = _since_cutoff_ms(getattr(args, 'since', None))
    entries = []
    for index, row in enumerate(rows, 1):
        status = row.get('status') or 'pending'
        if pending_only and status != 'pending':
            continue
        bucket = bucket_of(row)
        if bucket == 'blocked' and not include_blocked:
            continue
        if bucket == 'duplicate' and not include_duplicates:
            continue
        if bucket in ('backlog', 'near_duplicate') and not include_backlog:
            continue
        score = row.get('value_score')
        if isinstance(min_score, (int, float)) and not isinstance(min_score, bool):
            if not isinstance(score, (int, float)) or score < min_score:
                continue
        if cutoff is not None:
            created = row.get('created_ms')
            if not isinstance(created, (int, float)) or created < cutoff:
                continue
        knowledge = knowledge_of(row) or {}
        if isinstance(min_knowledge, (int, float)) and not isinstance(min_knowledge, bool):
            k = knowledge.get('k')
            if not isinstance(k, (int, float)) or k < min_knowledge:
                continue
        if want_tier:
            if knowledge.get('tier') != want_tier:
                continue
        entries.append((index, row))
    entries.sort(key=lambda item: (-(item[1].get('value_score') or 0.0),
                                   item[1].get('name') or ''))
    for index, row in entries:
        score = row.get('value_score')
        knowledge = knowledge_of(row) or {}
        print('%3d  %-13s %-9s K=%-5s %-10s S′=%-5s  %s'
              % (index, bucket_of(row), row.get('status') or 'pending',
                 ('%.3f' % knowledge.get('k')) if isinstance(knowledge.get('k'), (int, float)) else '—',
                 knowledge.get('tier') or '—',
                 ('%.3f' % score) if isinstance(score, (int, float)) else '—',
                 row.get('name')))
    extra = ''
    if isinstance(min_score, (int, float)) and not isinstance(min_score, bool):
        extra += '，S′≥%s' % min_score
    if cutoff is not None:
        extra += '，最近 %s' % getattr(args, 'since', '')
    if isinstance(min_knowledge, (int, float)) and not isinstance(min_knowledge, bool):
        extra += '，K≥%s' % min_knowledge
    if want_tier:
        extra += '，tier=%s' % want_tier
    print('共 %d 条（本次显示 %d 条%s；默认只显示 recommended，backlog 用 --include-backlog）'
          % (len(rows), len(entries), extra))
    return 0



def _confirm(args, prompt):
    if getattr(args, 'yes', False):
        return True
    if not sys.stdin.isatty():
        print('非交互终端必须加 --yes（写 KS 是不可逆的对外动作）', file=sys.stderr)
        raise SystemExit(2)
    answer = input(prompt)
    return answer.strip().lower() in ('y', 'yes')


def _candidate_filter_hits(row, allow_biz=False):
    """候选层过滤器。``allow_biz`` 只放行 sensitive_biz（业务词），密钥/PII/机密永远拦。"""
    text = '%s\n%s\n%s' % (row.get('name') or '', row.get('text') or '',
                            row.get('reason') or '')
    if not allow_biz:
        return filter_hits(text)
    return [name for name, pattern in FILTERS if name != 'sensitive_biz' and pattern.search(text)]


def _accept_one(row, args, home):
    """写一条候选到 KS（不保存文件）。返回 ``(code, detail)``；成功时 row 已回填。"""
    code, reason = _validate_row(row, args, home)
    if code:
        return code, reason
    key = ledger_key(row)
    # 账本是追加写的：**最后一条**说这条现在是什么状态（墓碑 = 已被 --replace 撤回）。
    latest = None
    for entry in read_ledger():
        if (entry.get('source_ref'), entry.get('text_hash')) == key:
            latest = entry
    if latest and latest.get('ks_id') and not latest.get('revoked_at_ms'):
        # 没被撤过才幂等跳过；被撤过的必须重建，否则云端条目永久缺失（2026-11-30 圆桌 P0）。
        row.update({'status': 'accepted', 'ks_id': latest['ks_id'],
                    'accepted_ms': int(time.time() * 1000), 'deduped': True,
                    'source_message_id': row_source_ref(row)})
        return 0, '账本已有 ks_id=%s（幂等跳过，不重复写）' % latest['ks_id']
    source_doc = row.get('source_doc') if isinstance(row.get('source_doc'), dict) else None
    if source_doc and isinstance(source_doc.get('token'), str) and source_doc['token']:
        source = {'kind': 'feishu_doc', 'ref': source_doc['token'],
                  'title': row.get('name') or ''}
        if isinstance(source_doc.get('url'), str) and \
                source_doc['url'].startswith(('http://', 'https://')):
            source['url'] = source_doc['url']
        source_ref = source_doc['token']
    else:
        message_ids = row.get('source_message_ids') or []
        if isinstance(row.get('source_message_id'), str) and row['source_message_id']:
            message_ids = [row['source_message_id']] + list(message_ids)
        source_ref = (message_ids or row.get('evidence_event_ids') or [''])[0]
        source = {'kind': 'feishu_msg', 'ref': str(source_ref), 'title': row.get('name') or ''}
    # §4.6：质量分随条目入库（opaque source_json；不改 KS schema）。--no-roi 只关 ROI 查找。
    roi = None if getattr(args, 'no_roi', False) else roi_for_row(row, latest_roi())
    source['quality'] = quality_payload(row, roi)
    confidence = row.get('confidence') if isinstance(row.get('confidence'), (int, float)) else 1.0
    knowledge = knowledge_of(row) or {}
    if getattr(args, 'force', False) and knowledge.get('tier') == 'low':
        confidence = min(float(confidence), 0.5)
        row['confidence'] = confidence
    result = shared_teach.share_teaching(
        home, kind=row.get('kind'), text=row.get('text'), name=row.get('name'),
        scope=args.scope or 'company', expose=row.get('expose') or 'know',
        confidence=confidence, source=source)
    state = result.get('state')
    if state == 'disabled':
        return 2, '共享教材没启用：%s' % (result.get('detail') or 'config.json 缺 knowledge.enabled=true')
    if result.get('local_reject'):
        return 2, '参数不合法：%s' % (result.get('detail') or '')
    if state != 'ok':
        return 4, '写 KS 失败（%s）' % (result.get('error_code') or state)
    row['status'] = 'accepted'
    row['ks_id'] = result.get('id')
    row['accepted_ms'] = int(time.time() * 1000)
    row['deduped'] = bool(result.get('deduped'))
    row['source_message_id'] = str(source_ref)
    append_ledger(REPO, row, result.get('id'), bool(result.get('deduped')))
    if result.get('deduped'):
        return 0, '已存在 %s（owner=%s），未重复创建' % (
            result.get('id'), result.get('owner_name') or '未知')
    return 0, '已写入 KS：%s（owner=%s）' % (
        result.get('id'), result.get('owner_name') or '未知')


def cmd_accept(rows, args, path, home, db_path):
    min_score = getattr(args, 'min_score', None)
    distribution = {}
    for row in rows:
        distribution[bucket_of(row)] = distribution.get(bucket_of(row), 0) + 1
    pending_indexes = []
    for index, row in enumerate(rows, 1):
        if (row.get('status') or 'pending') != 'pending':
            continue
        if isinstance(min_score, (int, float)) and not isinstance(min_score, bool):
            score = row.get('value_score')
            if not isinstance(score, (int, float)) or score < min_score:
                continue
        pending_indexes.append(index)
    threshold = ('，S′≥%s' % min_score) if isinstance(min_score, (int, float)) \
        and not isinstance(min_score, bool) else ''
    print('目标文件：%s（共 %d 条候选，pending %d 条%s）'
          % (path, len(rows), len(pending_indexes), threshold))
    print('分桶：推荐 %d / backlog %d / blocked %d / duplicate %d / near %d'
          % (distribution.get('recommended', 0), distribution.get('backlog', 0),
             distribution.get('blocked', 0), distribution.get('duplicate', 0),
             distribution.get('near_duplicate', 0)))
    if getattr(args, 'accept_all', False):
        return _accept_all(rows, args, path, home, pending_indexes)
    row = pick_row(rows, args.index)
    if row is None:
        print('没有第 %s 条候选（文件里有 %d 条）' % (args.index, len(rows)), file=sys.stderr)
        return 2
    if row.get('status') == 'accepted' and row.get('ks_id'):
        # `--replace` 撤批会留墓碑：此时"已经 accept 过"不再成立，必须重建
        # （否则云端条目永久缺、本地还显示 accepted）。2026-12-01 圆桌 P1。
        latest = _latest_ledger_entry(row)
        if latest and not latest.get('revoked_at_ms'):
            print('已经 accept 过：ks_id=%s（拒绝重复写）' % (latest.get('ks_id') or row['ks_id']))
            return 0
        print('账本里这一条已被 --replace 撤回：重新写入（旧 ks_id=%s）' % row['ks_id'])
        row['status'] = 'pending'
        row.pop('ks_id', None)
    code, reason = _validate_row(row, args, home)
    if code:
        print('拒绝：%s' % reason, file=sys.stderr)
        return code
    _print_candidate(row, int(args.index))
    if not _confirm(args, '确认写入 KS（scope=%s）？[y/N] ' % (args.scope or 'company')):
        print('已取消，没有写 KS。')
        return 0
    code, detail = _accept_one(row, args, home)
    if code == 0:
        save_rows(path, rows)
        print(detail)
        print('本地候选文件已回填：%s' % path)
        return 0
    print(detail, file=sys.stderr)
    return code


def _accept_all(rows, args, path, home, pending_indexes):
    """批量 accept：只写 recommended（+ --include-backlog 的 backlog），blocked/duplicate 永不写。"""
    include_backlog = bool(getattr(args, 'include_backlog', False))
    selected = []
    skipped = {'blocked': 0, 'duplicate': 0, 'backlog': 0}
    for index in pending_indexes:
        row = rows[index - 1]
        bucket = bucket_of(row)
        if bucket == 'blocked':
            skipped['blocked'] += 1
            continue
        if bucket == 'duplicate':
            skipped['duplicate'] += 1
            continue
        if bucket in ('backlog', 'near_duplicate'):
            if not include_backlog:
                skipped['backlog'] += 1
                continue
        selected.append(index)
    knowledge_skipped = {'low': 0, 'borderline': 0, 'missing': 0}
    filtered = []
    for index in selected:
        knowledge = knowledge_of(rows[index - 1])
        if knowledge is None:
            print('拒绝：第 %d 条没有知识性分 K（先跑 candidate_score --recompute --all）'
                  % index, file=sys.stderr)
            return 2
        if knowledge['tier'] == 'low' and not getattr(args, 'force', False):
            knowledge_skipped['low'] += 1
            continue
        if knowledge['tier'] == 'borderline' and not getattr(args, 'review_borderline', False):
            knowledge_skipped['borderline'] += 1
            continue
        filtered.append(index)
    selected = filtered
    if not selected:
        print('没有可写入的候选（blocked %d / duplicate %d / 非推荐 %d / K低 %d / 边界 %d；'
              '需要时加 --include-backlog / --force / --review-borderline）'
              % (skipped['blocked'], skipped['duplicate'], skipped['backlog'],
                 knowledge_skipped['low'], knowledge_skipped['borderline']))
        return 0
    # 整批预检：任何一条版本不一致/过滤器命中都不写（避免写一半才发现问题）。
    for index in selected:
        code, reason = _validate_row(rows[index - 1], args, home)
        if code:
            print('拒绝：第 %d 条：%s' % (index, reason), file=sys.stderr)
            return code
    print('将写入以下 %d 条候选（跳过 blocked %d / duplicate %d / 非推荐 %d）：'
          % (len(selected), skipped['blocked'], skipped['duplicate'], skipped['backlog']))
    for index in selected:
        row = rows[index - 1]
        print('%3d  S′=%-5s %-11s %-8s %s'
              % (index, row.get('value_score'), bucket_of(row), row.get('kind'),
                 row.get('name')))
    if not _confirm(args, '确认把这 %d 条写入 KS（scope=%s）？[y/N] '
                    % (len(selected), args.scope or 'company')):
        print('已取消，没有写 KS。')
        return 0
    written = 0
    failures = []
    for index in selected:
        row = rows[index - 1]
        code, detail = _accept_one(row, args, home)
        if code == 2:
            save_rows(path, rows)
            print('第 %d 条参数/配置错误，批量中止（已写入的 %d 条已保留）：%s'
                  % (index, written, detail), file=sys.stderr)
            return 2
        if code == 4:
            failures.append((index, detail))
            continue
        written += 1
        save_rows(path, rows)
        print('第 %d 条 %s' % (index, detail))
    if failures:
        for index, detail in failures:
            print('第 %d 条失败：%s' % (index, detail), file=sys.stderr)
        print('成功 %d 条，失败 %d 条（失败的仍是 pending，可稍后重试）'
              % (written, len(failures)), file=sys.stderr)
        return 4
    print('批量完成：共写入 %d 条；本地候选文件已回填：%s' % (written, path))
    return 0



def cmd_reject(rows, args, path):
    row = pick_row(rows, args.index)
    if row is None:
        print('没有第 %s 条候选' % args.index, file=sys.stderr)
        return 2
    reason = ' '.join(str(args.reason or '').split())
    if not reason:
        print('必须给 --reason（拒绝要有理由，便于以后回看）', file=sys.stderr)
        return 2
    row['status'] = 'rejected'
    row['reason'] = (row.get('reason') + ' / ' if row.get('reason') else '') + reason
    row['rejected_ms'] = int(time.time() * 1000)
    save_rows(path, rows)
    print('已拒绝 #%s：%s' % (args.index, reason))
    return 0


def _print_gate(row):
    bucket = bucket_of(row)
    print('  分桶     : %s%s' % (bucket, (' / %s' % row['bucket_reason'])
                                if row.get('bucket_reason') else ''))
    if row.get('blocked_reason'):
        print('  拦截原因 : %s' % row['blocked_reason'])
    score = row.get('value_score')
    print('  排序分   : S′=%s（formula_ver=%s）'
          % (('%.3f' % score) if isinstance(score, (int, float)) else '—',
             row.get('formula_ver')))
    parts = row.get('score_parts') if isinstance(row.get('score_parts'), dict) else {}
    if parts:
        print('  构成     : ' + '  '.join('%s=%s' % (key, parts.get(key))
                                       for key in ('exec', 'spec', 'rec')))
    info = evidence_info(row)
    print('  展示信息 : 证据=%s 来源=%s 他人问过=%s'
          % (info['evidence_count'], info['source'],
             '是' if info['others_asked'] else '否'))


def cmd_show(rows, args, db_path):
    row = pick_row(rows, args.index)
    if row is None:
        print('没有第 %s 条候选（文件里有 %d 条）' % (args.index, len(rows)), file=sys.stderr)
        return 2
    _print_candidate(row, int(args.index))
    _print_gate(row)
    refs = row.get('evidence_refs')
    if isinstance(refs, list) and refs:
        print('  证据（文档分块 ref，不回显整篇）：')
        for ref in refs:
            print('   - %s' % ref)
        source_doc = row.get('source_doc') if isinstance(row.get('source_doc'), dict) else {}
        if source_doc.get('url'):
            print('  文档：%s' % source_doc['url'])
        return 0
    print('  证据原文（仅本地）：')
    for snippet in _evidence_text(db_path, row.get('evidence_event_ids') or []):
        if snippet.get('missing'):
            print('   - event %s：库里已查不到（可能被清理）' % snippet['event_id'])
            continue
        print('   - event %s' % snippet['event_id'])
        print('     Q: %s' % snippet.get('question', '').replace('\n', ' '))
        print('     A: %s' % snippet.get('answer', '').replace('\n', ' '))
    return 0


def cmd_reconcile(args):
    """D1-5 对账：本地 accepted / 账本 / 云端 company_entries 的差集解释。"""
    files = candidate_files()
    rows = []
    for path in files:
        rows.extend(load_rows(path))
    accepted = [row for row in rows if (row.get('status') or '') == 'accepted' and row.get('ks_id')]
    ledger = read_ledger()
    home = Path(args.home).expanduser() if args.home else host.default_home()
    probe = shared_teach.probe(home)
    health = probe.get('health') or {}
    cloud = health.get('company_entries')
    local_ids = {str(row.get('ks_id')) for row in accepted if row.get('ks_id')}
    ledger_ids = {str(entry.get('ks_id')) for entry in ledger if entry.get('ks_id')}
    print('候选文件 %d 个；本地 accepted %d 条（唯一 ks_id %d）；账本 %d 行（唯一 ks_id %d）'
          % (len(files), len(accepted), len(local_ids), len(ledger), len(ledger_ids)))
    print('云端 company_entries：%s' % (cloud if isinstance(cloud, int) else '未知'))
    if isinstance(cloud, int):
        diff = cloud - len(local_ids)
        print('差集：云端 %d - 本地 %d = %+d' % (cloud, len(local_ids), diff))
        if diff == 0:
            print('  → 一致（本地账本覆盖云端条目）')
        else:
            print('  → 本地账本之外的变化：可能是直接 share、其他人写入、撤回（unshare）')
            print('    或旧数据未记账；用 knowledge report / teach shared list 人工核对，不自动补写。')
    missing_ledger = len(local_ids - ledger_ids)
    if missing_ledger:
        print('提示：有 %d 个本地 accepted 的 ks_id 不在账本里（多为账本启用前的旧数据，'
              '不要自动补写）。' % missing_ledger)
    return 0



def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog='tools/review_candidates.py',
        description='人审挖掘出的候选教材；accept 是唯一写 KS 的路径（复用 bridge 的 share_teaching）')
    parser.add_argument('--file', default=None,
                        help='候选文件（不传时：var/candidates/ 下恰好一个 ks-*.jsonl 才自动选，'
                             '多个会报错要求显式指定）')
    parser.add_argument('--home', default=None, help='bridge home（默认 host.default_home()）')
    parser.add_argument('--db', default=None, help='state.sqlite3（show 时取证据原文用）')
    actions = parser.add_subparsers(dest='action')
    listing = actions.add_parser('list', help='列出候选（默认只显示 recommended，按 S′ 降序）')
    listing.add_argument('--pending', action='store_true', help='只看 pending')
    listing.add_argument('--include-backlog', action='store_true',
                         help='把 backlog / near_duplicate 也列出来')
    listing.add_argument('--include-blocked', action='store_true', help='把 blocked 也列出来（审计）')
    listing.add_argument('--include-duplicates', '--show-dup', dest='include_duplicates',
                         action='store_true', help='把 duplicate 也列出来（别名 --show-dup）')
    listing.add_argument('--min-score', type=float, default=None, metavar='X',
                         help='只看 S′≥X 的候选')
    listing.add_argument('--since', default=None, metavar='WINDOW',
                         help='只看最近窗口（7d / 7 / 2026-11-20）')
    listing.add_argument('--min-knowledge', type=float, default=None, metavar='K',
                         help='只看知识性分 K≥K 的候选（入库线 0.45）')
    listing.add_argument('--tier', default=None,
                         choices=('high', 'normal', 'borderline', 'low'),
                         help='只看某个质量档')
    show = actions.add_parser('show', help='看某条候选的正文、分桶与证据')
    show.add_argument('index', help='候选序号（1 起）')
    accept = actions.add_parser('accept', help='接受并写入 KS（复用 share_teaching；不可逆）')
    accept.add_argument('index', nargs='?', help='候选序号（1 起；--all 时省略）')
    accept.add_argument('--all', dest='accept_all', action='store_true',
                        help='接受该文件里的推荐候选（会先列清单并要求确认）')
    accept.add_argument('--include-backlog', action='store_true',
                        help='连 backlog/near_duplicate 一起接受（默认只写 recommended）')
    accept.add_argument('--min-score', type=float, default=None, metavar='X',
                        help='--all 时只接受 S′≥X 的候选')
    accept.add_argument('--scope', default='company', help='共享范围（v1 只支持 company）')
    accept.add_argument('--allow-biz', action='store_true',
                        help='放行业务词（毛利/成本/薪酬…）候选；密钥/PII/机密仍拦截')
    accept.add_argument('--no-roi', dest='no_roi', action='store_true',
                        help='不查 var/roi/latest.json（quality.roi 写 null）')
    accept.add_argument('--force', action='store_true',
                        help='放行 K<0.40 的候选（写 tier=low、confidence≤0.5）')
    accept.add_argument('--review-borderline', dest='review_borderline', action='store_true',
                        help='对 0.40–0.45 边界带做一次轻量模型复核（缺 key 则拒绝）')
    accept.add_argument('--yes', action='store_true', help='非交互确认（非 TTY 必填）')
    reject = actions.add_parser('reject', help='拒绝某条候选（只改本地文件）')
    reject.add_argument('index', help='候选序号（1 起）')
    reject.add_argument('--reason', required=True, help='拒绝理由（会写进候选文件）')
    actions.add_parser('reconcile', help='对账：本地 accepted / 账本 / 云端 company_entries')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if args.action == 'reconcile':
        return cmd_reconcile(args)
    if args.action == 'accept' and not getattr(args, 'accept_all', False) and not args.index:
        print('accept 需要候选序号，或加 --all 批量接受', file=sys.stderr)
        return 2
    path, error = resolve_candidate_file(args.file)
    if error:
        print(error, file=sys.stderr)
        return 2
    rows = load_rows(path)
    print('目标文件：%s（共 %d 条候选）' % (path, len(rows)))
    if args.action in (None, 'list', 'show'):
        missing = ensure_scores(rows)
        if missing:
            print('（有 %d 条候选不是当前排序分版本，已只在内存里补算展示；'
                  'accept 前请跑 tools/candidate_score.py --recompute 写回）' % missing)
    if getattr(args, 'since', None):
        try:
            _since_cutoff_ms(args.since)
        except ValueError as error:
            print(str(error), file=sys.stderr)
            return 2
    home = Path(args.home).expanduser() if args.home else host.default_home()
    db_path = Path(args.db).expanduser() if args.db else Path(home) / 'state.sqlite3'
    if not args.action:
        args.action = 'list'
    if args.action == 'list':
        return cmd_list(rows, args)
    if args.action == 'show':
        return cmd_show(rows, args, db_path)
    if args.action == 'accept':
        return cmd_accept(rows, args, path, home, db_path)
    return cmd_reject(rows, args, path)

# 2026-12-08：本脚本的**人用入口已删除**（共享/导入/审核搬到知识库网页，见 docs/ops-kb-console.md）。
# 保留的是模块函数（抽取/过滤/评分），供测试与机器侧执行器复用；不要再加 argparse 或 __main__。
