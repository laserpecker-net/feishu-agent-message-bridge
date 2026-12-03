"""claim 里的教材编排：本地检索 → 一次远端检索 → 合并 → 记 used_ids → 一次计量。

**为什么单开一个模块**：``feishu-bridge events claim``（CLI）与 ``events serve`` 的
``POST /v1/events/claim``（gateway）是两条入口，但注入教材必须是同一套语义——"每条事件按
自己的正文检索""这一轮注入了哪几条要落到事件行上"。两处各写一遍的结果是：改一处忘一处，
CLI 与 gateway 对同一条消息给出不同的教材（真机上很难发现，因为两边都"看起来对"）。
所以编排只在这里，两个入口各调用 :func:`attach_teachings` 一行。

时序（``KS-PROTOCOL.md`` §2A，串行、不并行）：

1. 逐事件本地检索（``memory`` 的 retrieve，= 改造前的行为，一条不丢）；
2. 远端：``shared_teach.gate`` 决定这一轮发不发、发多大预算（半开时 read 250ms / budget 150，
   并用 flock 单飞）；query 取前 12 条**归一化后不同**的正文；``local_hashes`` 请求级 ≤500；
3. 逐事件 ``merge``：远端条目 id 加 ``ks:`` 前缀混进 ``charter``/``notes``（渲染层按前缀拆段），
   预算按 PLAN §7 的优先级装填；
4. 事件行落 used_ids：注入即归因（本地 id 原样 + 远端 ``ks:<id>``）；
5. 一次 ``POST /v1/usage``：**只报真正注入的远端条目**（剥掉 ``ks:`` 前缀），失败即弃。

**本函数绝不因为 KS 出问题而失败**：远端任何异常都退化成"只有本地教材"，claim 照常返回事件。

pending 重放（``knowledge-pending.jsonl``）由 F-07 的 ``bridge/knowledge_pending.py`` 负责，
本模块只做首发；F-07 落地后会在第 5 步之前插入"先写 pending"，失败计数也归它。
"""

import json
import sys
import os
import time

import agent_prompt
import teach_tokens
from . import knowledge_pending, memory, shared_teach
from . import teach as teach_log
from .events_view import parse_payload

#: 远端 id 前缀：混进合并块时唯一能区分"本地/远端"的标记（渲染层也按它拆子段）。
KS_PREFIX = 'ks:'
#: 一次 claim 最多几条事件带远端检索（PROTOCOL §7）。
QUERY_LIMIT = shared_teach.MAX_QUERIES
#: claim 进程内 KS 调用的总预算（PROTOCOL §0：retrieve ≤500 + usage ≤200 = 700ms）。
#: 重放只在"还剩 ≥200ms"时放（PROTOCOL §4），所以它是被这个数约束的。
#: 兼容旧引用：真正的预算是 `shared_teach.claim_budget_ms(host)`（回环 700 / 远端 4000）。
CLAIM_BUDGET_MS = shared_teach.CLAIM_BUDGET_MS_LOOPBACK
#: 远端资料 / 远端准则的条数上限（PLAN §7）。
REMOTE_NOTE_LIMIT = 5
REMOTE_CHARTER_LIMIT = 5
#: 远端准则的总字数上限（PLAN §7：总长 ≤600 字）。
REMOTE_CHARTER_MAX_CHARS = 600
#: 远端准则的置信度门槛（SPEC §5.2：charter.min_confidence 默认 0.7）。
REMOTE_CHARTER_MIN_CONFIDENCE = 0.7
#: 远端准则只认这两种 kind（与请求里的 charter.kinds 一致）。
REMOTE_CHARTER_KINDS = ('principle', 'style')


def event_text(event):
    """事件里那条消息的正文；取不到就空串（检索不到资料，准则照给）。

    ``owner_answer`` 是本人对上一轮追问的答复，同样是他"说的话"，按同一套检索处理。
    """
    payload = parse_payload(event.get('payload'))
    if not isinstance(payload, dict):
        return ''
    for key in ('text', 'owner_answer'):
        value = payload.get(key)
        if isinstance(value, str):
            return value
    return ''


def event_chat_type(event):
    payload = parse_payload(event.get('payload'))
    if isinstance(payload, dict) and isinstance(payload.get('chat_type'), str):
        return payload['chat_type']
    return None


def local_hashes_for(home):
    """本地 active 条目的 ``sha256(normalize(text))[:32]``，按 ``at_ms DESC`` 取 ≤500。

    请求级一次（不是每条 query 一份）：按 query 各带一份会撑爆 64 KiB body（SPEC §5.2）。
    """
    entries = [entry for entry in teach_log.entries(home) if entry.get('status') == 'active']
    entries.sort(key=lambda entry: (-float(entry.get('at_ms') or 0.0), str(entry.get('id'))))
    hashes = []
    for entry in entries[:shared_teach.MAX_LOCAL_HASHES]:
        text = entry.get('text')
        if not isinstance(text, str) or not text:
            continue
        value = teach_tokens.local_hash(text)
        if value not in hashes:
            hashes.append(value)
    return hashes


def _event_ref(event):
    """事件的远端 ref：``events.id`` 是整数，KS 要的是 1..64 字符的字符串（SPEC §5.2）。"""
    value = event.get('id') if isinstance(event, dict) else None
    if value is None:
        return None
    text = str(value)
    return text[:64] if text else None


def _queries_for(events, texts):
    """(唯一 query 列表, 归一化正文 → 该 query 的下标)。

    去重规则：归一化后逐字节相同的正文只发一条 query（省预算、也避免同文多算），
    但结果要还给**所有**用这条正文的事件。超过 12 条的部分交给 ``fetch_remote`` 截断。
    """
    unique = []
    by_text = {}
    for index, text in enumerate(texts):
        normalized = teach_tokens.normalize(text)
        if shared_teach.is_too_short_query(normalized):
            continue
        if normalized in by_text:
            continue
        event_ref = _event_ref(events[index])
        if event_ref is None:
            continue
        by_text[normalized] = len(unique)
        unique.append((event_ref, normalized))
    return unique, by_text


def _batch_chat_type(events):
    """一批事件的 chat_type：**任一** group 就按 group 发。

    保守方向只有一个：按 group 发最多丢掉 p2p 的 ``say`` 条目；按 p2p 发会把 ``say``
    条目带进群聊事件的 prompt——那是泄漏，不是降级（SPEC §5.2-7 由服务端过滤）。
    """
    seen = set()
    for event in events:
        value = event_chat_type(event)
        if value:
            seen.add(value)
    if 'group' in seen:
        return 'group'
    return 'p2p'


def _text_chars(entries):
    total = 0
    for entry in entries or ():
        text = entry.get('text') if isinstance(entry, dict) else None
        if isinstance(text, str):
            total += len(text)
    return total


def _remote_entry_view(raw):
    """单个远端条目 → 合并块里的条目（id 加 ``ks:`` 前缀）；坏条返回 ``None``。"""
    if not isinstance(raw, dict):
        return None
    ident = raw.get('id')
    text = raw.get('text')
    if not isinstance(ident, str) or not ident or ident.startswith(KS_PREFIX):
        return None
    if not isinstance(text, str) or not text.strip():
        return None
    item = {'id': KS_PREFIX + ident, 'text': ' '.join(text.split())}
    for key in ('kind', 'expose', 'name', 'scope', 'text_hash'):
        value = raw.get(key)
        if isinstance(value, str):
            item[key] = value
    value = raw.get('confidence')
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        item['confidence'] = float(value)
    value = raw.get('score')
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        item['score'] = float(value)
    value = raw.get('at_ms')
    if isinstance(value, int) and not isinstance(value, bool):
        item['at_ms'] = value
    source = raw.get('source')
    if isinstance(source, dict):
        item['source'] = {key: source[key] for key in ('kind', 'ref', 'title', 'url')
                          if isinstance(source.get(key), str)}
    return item


def _remote_charter_entries(block):
    """远端准则：只认 company + principle/style + 置信度 ≥0.7，≤5 条（PLAN §7）。"""
    result = []
    for raw in (block or {}).get('charter') or ():
        item = _remote_entry_view(raw)
        if item is None:
            continue
        if item.get('scope') not in (None, 'company'):
            continue
        kind = item.get('kind')
        if isinstance(kind, str) and kind not in REMOTE_CHARTER_KINDS:
            continue
        confidence = item.get('confidence')
        if confidence is not None and confidence < REMOTE_CHARTER_MIN_CONFIDENCE:
            continue
        result.append(item)
        if len(result) >= REMOTE_CHARTER_LIMIT:
            break
    return result


def _remote_note_entries(block, local_entries):
    """远端资料：score 降序、≤5 条，并与本地同文去重（同文取本地，PLAN §7）。"""
    local_hashes = set()
    for entry in local_entries or ():
        text = entry.get('text') if isinstance(entry, dict) else None
        if isinstance(text, str) and text:
            local_hashes.add(teach_tokens.local_hash(text))
    candidates = []
    for raw in (block or {}).get('notes') or ():
        item = _remote_entry_view(raw)
        if item is None:
            continue
        text_hash = item.get('text_hash')
        if isinstance(text_hash, str) and text_hash[:32] in local_hashes:
            continue  # 同文：本地那份优先（否则同一句话在 prompt 里出现两次）
        candidates.append(item)
    candidates.sort(key=lambda item: (-float(item.get('score') or 0.0), item.get('id')))
    return candidates[:REMOTE_NOTE_LIMIT]


def _remote_block(remote, event_ref):
    if not isinstance(remote, dict) or remote.get('state') != 'ok':
        return None
    results = remote.get('results')
    if not isinstance(results, dict) or not isinstance(event_ref, str):
        return None
    block = results.get(event_ref)
    return block if isinstance(block, dict) else None


def merge(local_block, remote, text, event_ref=None):
    """本地块 + 远端结果 → 合并块；**没有可加的远端条目时原样返回同一个对象**。

    返回同一个对象是硬要求（PLAN §7）：本地检索早退的 ``{'enabled': False}``
    必须原样透传，关闭共享时输出与改造前逐字节相同（``tests/test_gateway.py`` 有钉住）。

    合并规则（PLAN §7）：本地准则不动；远端准则只在 ``company`` + ``principle/style`` +
    置信度 ≥0.7 时进；本地资料优先于远端资料；预算 4000 字，丢弃顺序 = 远端资料 →
    远端准则 → 本地资料；``used_ids`` = 本地 id + ``ks:<远端 id>``。
    """
    if not isinstance(local_block, dict):
        return local_block
    if local_block.get('enabled') is not True:
        return local_block  # 教学整体关闭：远端也没有意义
    block = _remote_block(remote, event_ref)
    if block is None:
        return local_block
    local_charter = [entry for entry in local_block.get('charter') or ()
                     if isinstance(entry, dict)]
    local_notes = [entry for entry in local_block.get('notes') or ()
                   if isinstance(entry, dict)]
    remote_charter = _remote_charter_entries(block)
    remote_notes = _remote_note_entries(block, local_charter + local_notes)
    if not remote_charter and not remote_notes:
        return local_block

    budget = agent_prompt.TEACHING_MAX_CHARS
    # 优先级：本地准则（不丢）→ 远端准则 → 本地资料 → 远端资料。
    used = _text_chars(local_charter)
    charter_fit, charter_dropped = _fit_charter(remote_charter, used, budget)
    used += _text_chars(charter_fit)
    notes_fit, notes_dropped = _fit_local_notes(local_notes, used, budget)
    used += _text_chars(notes_fit)
    remote_notes_fit, remote_notes_dropped = _fit_remote_notes(remote_notes, used, budget)

    merged = dict(local_block)
    merged['charter'] = local_charter + charter_fit
    merged['notes'] = notes_fit + remote_notes_fit
    used_ids = [entry.get('id') for entry in local_charter + notes_fit
                if isinstance(entry.get('id'), str)]
    used_ids += [entry['id'] for entry in charter_fit + remote_notes_fit]
    merged['used_ids'] = used_ids
    merged['omitted'] = (int(local_block.get('omitted') or 0) + notes_dropped
                         + remote_notes_dropped + charter_dropped)
    # `omitted_local_notes` 是本机 status 的回归量：远端准则挤掉的本地资料条数。
    merged['omitted_local_notes'] = notes_dropped
    return merged


def _fit_charter(entries, used, budget):
    """装远端准则：同时受条数上限（调用方已截断）、总字数 600 与剩余预算约束。"""
    fitted = []
    dropped = 0
    total = 0
    for entry in entries:
        cost = len(entry['text'])
        if total + cost > REMOTE_CHARTER_MAX_CHARS or used + cost > budget:
            dropped += 1
            continue
        fitted.append(entry)
        total += cost
        used += cost
    return fitted, dropped


def _fit_local_notes(entries, used, budget):
    """本地资料按原顺序贪心装填；被远端准则挤掉的计入 ``dropped``。"""
    fitted = []
    dropped = 0
    for entry in entries:
        cost = len(entry['text']) if isinstance(entry.get('text'), str) else 0
        if used + cost > budget:
            dropped += 1
            continue
        fitted.append(entry)
        used += cost
    return fitted, dropped


def _fit_remote_notes(entries, used, budget):
    """远端资料最后装填；代价用渲染层的同一口径（正文 + 来源后缀）。"""
    fitted = []
    dropped = 0
    for entry in entries:
        line, cost = agent_prompt.remote_line(entry)
        if not line:
            continue
        if used + cost > budget:
            dropped += 1
            continue
        fitted.append(entry)
        used += cost
    return fitted, dropped


def _ks_ids(block):
    """合并块里真正注入的远端条目 id（剥掉 ``ks:`` 前缀，供 usage 上报）。"""
    ids = []
    for key in ('charter', 'notes'):
        for entry in block.get(key) or ():
            ident = entry.get('id') if isinstance(entry, dict) else None
            if isinstance(ident, str) and ident.startswith(KS_PREFIX):
                stripped = ident[len(KS_PREFIX):]
                if stripped and stripped not in ids:
                    ids.append(stripped)
    return ids


def _log(report):
    """一行 JSON 到 stderr（PROTOCOL §8：客户端日志一行一个 claim）。"""
    try:
        sys.stderr.write(json.dumps(report, ensure_ascii=False) + '\n')
        sys.stderr.flush()
    except (OSError, ValueError, TypeError):
        pass


def attach_teachings(store, home, claimed, now=None):
    """claim 之后的教材编排，返回 ``event_view`` 列表（``teachings`` 已注入）。

    ``store`` 只需能落事件行的 used_ids（``Store`` 的那个 setter）；``claimed`` 是
    ``store.claim_events`` 的返回。
    任何 KS 侧问题都退化成纯本地：**这条路径不许抛异常**，claim 必须继续返回事件。
    """
    events = [event for event in (claimed or ()) if isinstance(event, dict)]
    if not events:
        return []
    now_seconds = time.time() if now is None else float(now)
    now_ms = int(now_seconds * 1000)
    started = time.monotonic()
    texts = [event_text(event) for event in events]
    local_blocks = [memory.retrieve(home, text) for text in texts]
    enabled = any(block.get('enabled') for block in local_blocks)
    report = {'ts_ms': now_ms, 'pid': os.getpid(), 'event_count': len(events), 'claim_id': None,
              'retrieve_state': 'disabled', 'queries_n': 0, 'queries_truncated_n': 0,
              'local_hashes_n': 0, 'retrieve_ms': 0, 'budget_exhausted_n': 0,
              'local_charter_n': 0, 'local_notes_n': 0, 'remote_charter_n': 0,
              'remote_notes_n': 0, 'ks_prefix_n': 0,
              'usage_attempted': False, 'usage_applied': 0, 'usage_rejected': 0,
              'usage_failed': False, 'usage_suppressed': False,
              'usage_pending_n': 0, 'usage_lost_total_delta': 0,
              'usage_dropped': 0, 'usage_pending_stuck': 0, 'usage_drop_error': None,
              'replay_attempted': False, 'replay_sent': 0, 'replay_skipped': None,
              'replay_error': None, 'usage_event_refs': [],
              'degraded_reason': None, 'state_before': None, 'state_after': None,
              'rev': None, 'client_req_id': None, 'ks_req_id': None,
              'omitted_local_notes': 0}
    merged_blocks = list(local_blocks)
    if enabled:
        try:
            merged_blocks = _attach_remote(home, events, texts, local_blocks, now_ms,
                                           report, started)
            report['omitted_local_notes'] = sum(
                int(block.get('omitted_local_notes') or 0) for block in merged_blocks
                if isinstance(block, dict))
            if report['omitted_local_notes']:
                shared_teach.set_omitted_local_notes(home, report['omitted_local_notes'])
        except Exception as error:  # noqa: BLE001 - KS 编排失败不能让 claim 失败
            report['degraded_reason'] = 'exception:%s' % type(error).__name__
            merged_blocks = list(local_blocks)
    views = []
    for index, event in enumerate(events):
        block = merged_blocks[index]
        if block.get('enabled'):
            store.set_event_used_ids(event['id'], block.get('used_ids') or [])
        views.append(_event_view(event, block))
    if enabled and report['state_before'] != 'disabled':
        _log(report)  # 关闭时不打（与旧版输出一致）；只记"真的尝试过"的轮次
    return views


def _event_view(event, block):
    from .events_view import event_view  # 延迟导入：保持模块导入期依赖最小
    return event_view(event, with_token=True, teachings=block)


def _attach_remote(home, events, texts, local_blocks, now_ms, report, started):
    """远端检索 + 合并 + 计量；返回合并后的块列表（与 ``events`` 等长）。"""
    report['claim_id'] = '%s-%d' % (events[0].get('id'), now_ms)
    decision = shared_teach.gate(home, now_ms=now_ms)
    report['state_before'] = decision['state']
    unique, by_text = _queries_for(events, texts)
    report['local_charter_n'] = sum(len(block.get('charter') or ()) for block in local_blocks)
    report['local_notes_n'] = sum(len(block.get('notes') or ()) for block in local_blocks)
    remote = None
    if decision['allow_remote'] and unique:
        remote = _fetch(home, events, unique, decision, now_ms, report)
    else:
        report['degraded_reason'] = decision['reason']
    merged = []
    for index, block in enumerate(local_blocks):
        entry = by_text.get(teach_tokens.normalize(texts[index]))
        event_ref = unique[entry][0] if (remote is not None and entry is not None) else None
        merged_block = merge(block, remote, texts[index], event_ref=event_ref)
        merged.append(merged_block)
    _report_usage(home, events, merged, decision, now_ms, report)
    remote_state = remote.get('state') if isinstance(remote, dict) else None
    remote_healthy = remote_state is None or remote_state == 'ok'
    # 重放/探针都只在"这一轮没白等一次坏 KS"时跑：retrieve 刚失败就别再叠第二个必失败的
    # 调用（claim 的 700ms 是给 retrieve+usage 的）；下一轮 60s 内自然会补。
    _replay_pending(home, now_ms, report, started, decision, remote_healthy)
    if remote_healthy:
        _probe_if_due(home, now_ms, report)
    state = shared_teach.read_state(home)
    report['state_after'] = shared_teach.derive_state(state, now_ms)[0]
    return merged


def _fetch(home, events, unique, decision, now_ms, report):
    """一次批量远端检索；返回 ``fetch_remote`` 的结果（失败也返回，state 里带原因）。"""
    items = [{'event_ref': ref, 'text': text} for ref, text in unique]
    hashes = local_hashes_for(home)
    report['local_hashes_n'] = len(hashes)
    with_trial_lock = decision.get('needs_lock')
    if with_trial_lock:
        with shared_teach.claim_lock(home) as acquired:
            if not acquired:
                report['degraded_reason'] = 'half_open_busy'
                report['retrieve_state'] = 'degraded'
                return None
            return _do_fetch(home, events, items, hashes, decision, now_ms, report)
    return _do_fetch(home, events, items, hashes, decision, now_ms, report)


def _do_fetch(home, events, items, hashes, decision, now_ms, report):
    started = time.monotonic()
    result = shared_teach.fetch_remote(
        home, items, chat_type=_batch_chat_type(events),
        budget_ms=decision.get('budget_ms'), local_hashes=hashes,
        norm_baseline=shared_teach.NORM_IMPL_HASH)
    report['retrieve_ms'] = int((time.monotonic() - started) * 1000)
    report['retrieve_state'] = result.get('state')
    report['queries_n'] = result.get('queries_n') or 0
    report['queries_truncated_n'] = result.get('queries_truncated_n') or 0
    report['budget_exhausted_n'] = len(result.get('budget_exhausted') or ())
    report['ks_req_id'] = result.get('req_id')
    report['rev'] = result.get('rev')
    report['remote_charter_n'] = sum(len((result.get('results') or {}).get(ref, {}).get('charter')
                                        or ()) for ref in result.get('results') or {})
    report['remote_notes_n'] = sum(len((result.get('results') or {}).get(ref, {}).get('notes')
                                      or ()) for ref in result.get('results') or {})
    if result.get('state') != 'ok':
        report['degraded_reason'] = result.get('error_code') or result.get('state')
    shared_teach.record_outcome(home, result, 'retrieve', now_ms=now_ms)
    return result


def _report_usage(home, events, merged, decision, now_ms, report):
    """一次 ``POST /v1/usage``：只报真正注入的远端条目（剥 ``ks:`` 前缀）。"""
    if not decision.get('needs_usage', True):
        report['usage_suppressed'] = True
        return
    usage = {}
    for event, block in zip(events, merged):
        ids = _ks_ids(block)
        report['ks_prefix_n'] += len(ids)
        if not ids:
            continue
        event_ref = _event_ref(event)
        if event_ref:
            usage[event_ref] = ids
    report['usage_event_refs'] = list(usage)
    if not usage:
        return
    # 写前日志（PROTOCOL §2A-5 / §4）：先落盘，再发送。进程此刻被 kill -9 掉，下一轮 claim 能补发。
    for event_ref, ids in usage.items():
        knowledge_pending.append(home, event_ref, ids, now_ms=now_ms)
    report['usage_attempted'] = True
    result = shared_teach.report_usage(home, usage)
    report['usage_applied'] = result.get('applied') or 0
    report['usage_rejected'] = result.get('rejected') or 0
    if result.get('state') == 'ok':
        # HTTP 200 即删：applied 只是观测（重放可能 applied=0，但集合已经替换成功）。
        dropped = knowledge_pending.drop_with_report(home, list(usage))
        report['usage_dropped'] = dropped['removed']
        report['usage_pending_stuck'] = dropped['remaining']
        if dropped.get('error') or dropped.get('remaining'):
            # 之前这里没有任何出口：drop 失败/被别的进程写回时，只能等下一轮重放才看得出来。
            report['usage_drop_error'] = dropped.get('error') or (
                'remaining:%d' % dropped['remaining'])
    else:
        report['degraded_reason'] = report['degraded_reason'] or result.get('error_code')
        report['usage_failed'] = True
    report['usage_pending_n'] = knowledge_pending.count(home)
    shared_teach.record_outcome(home, result, 'usage', now_ms=now_ms)


def _replay_pending(home, now_ms, report, started, decision, remote_healthy=True):
    """TTL 过期 + 重放一批积压计量（PROTOCOL §2A-6 / §4）。

    TTL 过期**永远**执行（它是纯本地清理，到期才 `usage_lost_total += n`，且只加一次）；
    真正发请求的重放只在"这一轮 KS 是通的"时做——停用/熔断/刚刚 retrieve 失败时，
    再叠一次必失败的请求只是白花 200ms，留到恢复后。
    """
    expired = knowledge_pending.expire(home, now_ms)
    report['usage_lost_total_delta'] += expired['lost']
    report['usage_pending_n'] = knowledge_pending.count(home)
    if not decision.get('allow_remote'):
        report['replay_skipped'] = 'remote_blocked'
        return
    if not remote_healthy:
        report['replay_skipped'] = 'retrieve_failed'
        return
    # 总预算跟着 KS 位置走（tailnet 直连 4s；回环 700ms），否则远端每次 replay 都被判"超预算"。
    budget_total = shared_teach.claim_budget_ms(shared_teach.config(home).get('host'))
    remaining = budget_total - int((time.monotonic() - started) * 1000)
    replay = knowledge_pending.replay(home, now_ms=now_ms, budget_ms=remaining,
                                      exclude_refs=report.get('usage_event_refs') or ())
    report['replay_attempted'] = bool(replay.get('attempted'))
    report['replay_sent'] = int(replay.get('sent') or 0)
    report['replay_skipped'] = replay.get('skipped')
    report['replay_error'] = replay.get('error')
    report['usage_lost_total_delta'] += int(replay.get('lost') or 0)
    report['usage_pending_n'] = knowledge_pending.count(home)


def _probe_if_due(home, now_ms, report):
    """顺带探一次 ``/healthz``（稳态 1/h、非 ok 60s、403 期间 15min）。"""
    if not shared_teach.probe_due(home, now_ms=now_ms):
        return
    result = shared_teach.probe(home)
    report['probe_state'] = result.get('state')
    report['probe_ok'] = bool(result.get('probe_ok'))
    report['probe_you_allowed'] = result.get('you_allowed')
    shared_teach.record_outcome(home, result, 'probe', now_ms=now_ms)
