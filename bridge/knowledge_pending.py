"""usage 计量的**写前日志**与重放（``KS-PROTOCOL.md`` §4）。

为什么需要这个文件：注入计量（``POST /v1/usage``）只有 200ms 预算，KS/隧道一抖就失败；
而"这一轮注入了哪几条"这个事实**只在这一瞬间存在**（claim 进程退出后就没了）。所以顺序
必须是"先落盘、再发送、200 即删"：进程被 ``kill -9`` 掉也能在下一轮 claim 把这一批发出去。

三条不变量：

1. **一行一个 event_ref**（重复 append 同一 ref 是覆盖，不是追加）：重放时同一批里出现两个
   相同 ref，等于给 KS 发了一份自相矛盾的计量。
2. **丢失计数只在 TTL 到期时增加一次**（24h）：重放成功不回落、也不反复递增——否则
   ``usage_lost_total`` 只会虚高，没人能拿它当回归量。
3. **flock 10ms 拿不到就放弃本次重放**（另一个短命进程正在放）：等待没有意义，
   claim 的预算是按毫秒算的；下一轮 60s 后再试。

重放节流（距上次 ≥60s）的时间戳落在 ``knowledge-state.json`` 的 ``last_replay_ms``：
短命进程之间没有内存可共享，只能落盘；它仍然只是"计数与时间戳"，``state`` 依旧由计数派生。
"""

import json
import os
import time
from pathlib import Path

from . import shared_teach

#: 写前日志文件名（``home/knowledge-pending.jsonl``，0600）。
PENDING_NAME = 'knowledge-pending.jsonl'
#: 重放互斥锁（与状态文件锁分开：持锁发 HTTP 不能把状态写入卡住）。
LOCK_NAME = 'knowledge-pending.lock'
#: TTL：24 小时。到期删行，并把该行注入条数累加进 ``usage_lost_total``（只加一次）。
TTL_MS = 24 * 3600 * 1000
#: 重放节流：距上次重放 ≥60s（PROTOCOL §4）。
REPLAY_INTERVAL_MS = 60 * 1000
#: 一次重放最多带多少行：行数 × 单行 id 数受 60KiB body 自检兜底。
MAX_BATCH = 200
#: 本轮剩余预算不足这个数就不放重放（PROTOCOL §4：≥200ms 才放）。
REPLAY_MIN_BUDGET_MS = 200
#: flock 等待上限：拿不到就放弃本次重放（PROTOCOL §4）。
#: 锁等待上限：临界区只有"读一遍再写一遍"，200ms 足够；**不能短到随手放弃**——
#: 以前 10ms，重负载下 append 的去重重写与 drop 的读改写会各自"等不到锁就自己干"，
#: 后写的那份会拿旧快照覆盖别人刚写的行（2026-12-03 全量跑偶发丢行）。
LOCK_TIMEOUT_MS = 200
#: append 拿不到锁时的**总重试预算**：写前日志不能丢，宁可多等几毫秒。
APPEND_LOCK_BUDGET_SECONDS = 3.0


def pending_path(home):
    return Path(home) / PENDING_NAME


def lock_path(home):
    return Path(home) / LOCK_NAME


def _now_ms(now_ms=None):
    if isinstance(now_ms, int) and not isinstance(now_ms, bool):
        return now_ms
    return int(time.time() * 1000)


def _normalise_row(raw):
    """一行 → 规整 dict；坏行返回 ``None``（读的时候跳过，不让一行脏数据毁掉整批重放）。"""
    if not isinstance(raw, dict):
        return None
    event_ref = raw.get('event_ref')
    if not isinstance(event_ref, str) or not event_ref:
        return None
    ids = raw.get('teaching_ids')
    teaching_ids = [value for value in ids if isinstance(value, str) and value] \
        if isinstance(ids, list) else []
    created_ms = raw.get('created_ms')
    if not isinstance(created_ms, int) or isinstance(created_ms, bool) or created_ms <= 0:
        created_ms = _now_ms()
    attempts = raw.get('attempts')
    if not isinstance(attempts, int) or isinstance(attempts, bool) or attempts < 0:
        attempts = 0
    row = {'event_ref': event_ref[:64], 'teaching_ids': teaching_ids,
           'created_ms': created_ms, 'attempts': attempts}
    last_error = raw.get('last_error')
    if isinstance(last_error, str) and last_error:
        row['last_error'] = last_error[:120]
    return row


def read(home):
    """读全部待重放行（缺失/坏行 → 尽量少的数据；绝不抛）。"""
    try:
        text = pending_path(home).read_text(encoding='utf-8')
    except OSError:
        return []
    rows = []
    for raw in text.splitlines():
        if not raw.strip():
            continue
        try:
            value = json.loads(raw)
        except ValueError:
            continue
        row = _normalise_row(value)
        if row is not None:
            rows.append(row)
    return rows


def count(home):
    return len(read(home))


def _rewrite(home, rows):
    """原子重写（pid 唯一临时文件 + ``os.replace`` + 0600）；空列表就删文件。

    空列表分支**必须校验文件真的消失**：曾经这里 ``except OSError: pass`` 把 unlink 失败
    静默吞掉，行还在盘上而调用方以为删成功（F-13 排查项 5）。现在失败就抛，由调用方记录。
    """
    path = pending_path(home)
    if not rows:
        try:
            path.unlink()
        except FileNotFoundError:
            return
        if path.exists():
            raise OSError('pending file still exists after unlink: %s' % path)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name('.%s.%s.tmp' % (path.name, os.getpid()))
    body = '\n'.join(json.dumps(row, ensure_ascii=False) for row in rows) + '\n'
    temp.write_text(body, encoding='utf-8')
    temp.chmod(0o600)
    temp.replace(path)


def append(home, event_ref, teaching_ids, now_ms=None):
    """写前日志：一行一个 event_ref（同一 ref 覆盖）。返回写下的那一行。

    先落盘再发 HTTP 是这一整块存在的理由：``kill -9`` 之后**只有盘上的东西**能证明
    "这一轮注入过哪几条"。``fsync`` 是刻意的——丢一条注入记录 = 少一次复利归因。

    **整个"读-改-写"都在锁内**（2026-12-03 真机全量跑偶发丢行）：以前是"先无锁 append、
    再在锁内去重重写"——两个进程同时 append 时，后者的重写会拿旧快照把前者刚写的那行盖掉。
    现在锁内一次完成：读 → 去掉同 ref 旧行 → 追加新行 → 原子重写。
    """
    if not isinstance(event_ref, str) or not event_ref:
        return None
    ids = [value for value in (teaching_ids or ()) if isinstance(value, str) and value]
    row = {'event_ref': event_ref[:64], 'teaching_ids': list(dict.fromkeys(ids)),
           'created_ms': _now_ms(now_ms), 'attempts': 0}
    path = pending_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 写前日志比删除更重要：拿不到锁时**重试**（而不是丢这一行）。
    deadline = time.time() + APPEND_LOCK_BUDGET_SECONDS
    while True:
        with shared_teach.file_lock(lock_path(home), LOCK_TIMEOUT_MS) as acquired:
            if acquired:
                rows = [item for item in read(home) if item.get('event_ref') != row['event_ref']]
                rows.append(row)
                _rewrite(home, rows)
                try:
                    path.chmod(0o600)
                except OSError:
                    pass
                return row
        if time.time() >= deadline:
            raise OSError('写前日志拿不到锁（%s）；这条 usage 会丢，调用方应记录'
                          % lock_path(home))
        time.sleep(0.02)


def drop(home, event_refs, *, locked=False):
    """删掉这些 event_ref 的行（HTTP 200 即删，``applied`` 只观察不参与判断）。返回删除行数。"""
    return drop_with_report(home, event_refs, locked=locked)['removed']


def drop_with_report(home, event_refs, *, locked=False):
    """drop 的可观测版本：``{'removed','remaining','error'}``。

    两条加固（F-13）：
    - read-modify-write 放进 ``knowledge-pending.lock``，避免与另一进程的 append/重写交错导致
      "读到旧内容后整文件覆盖掉别人刚写的行"（排查项 2）；
    - 写完再读一次核对：行还在就重试一次；仍删不掉把 ``remaining``/``error`` 交给调用方
      写进 claim 日志（排查项 3：以前 drop 的异常/失败没有出口）。
    """
    refs = {value for value in (event_refs or ()) if isinstance(value, str) and value}
    result = {'removed': 0, 'remaining': 0, 'error': None}
    if not refs:
        return result
    try:
        if locked:
            return _drop_locked(home, refs, result)
        with shared_teach.file_lock(lock_path(home), LOCK_TIMEOUT_MS) as acquired:
            if not acquired:
                # 拿不到锁**不要**读改写：那会拿旧快照覆盖别的进程刚 append 的行（丢计量）。
                # 放弃这一次删除是安全的——服务端 usage 按 (origin,event_ref,phase) 幂等，
                # 下一轮 replay/claim 还会再来一次。
                result['error'] = 'lock_timeout'
                result['remaining'] = len(refs)
                return result
            return _drop_locked(home, refs, result)
    except OSError as error:
        result['error'] = '%s: %s' % (type(error).__name__, str(error)[:120])
        return result


def _drop_locked(home, refs, result):
    initial = sum(1 for row in read(home) if row['event_ref'] in refs)
    for attempt in (1, 2):
        rows = read(home)
        keep = [row for row in rows if row['event_ref'] not in refs]
        removed_now = len(rows) - len(keep)
        if removed_now:
            try:
                _rewrite(home, keep)
            except OSError as error:
                result['error'] = '%s: %s' % (type(error).__name__, str(error)[:120])
                result['remaining'] = len(read(home))
                return result
            result['removed'] += removed_now
        remaining = sum(1 for row in read(home) if row['event_ref'] in refs)
        result['remaining'] = remaining
        if not remaining:
            result['removed'] = initial
            return result
        if attempt == 1:
            time.sleep(0.005)  # 给"另一个进程刚 append"一点落地时间，再清一次
    result['removed'] = initial - result['remaining']
    return result


def expire(home, now_ms=None):
    """TTL 到期清理：删行并把注入条数累加进 ``usage_lost_total``（只加一次）。

    返回 ``{'dropped': 行数, 'lost': 注入条数}``。计数只在**这里**增加——重放成功不回落，
    所以 ``usage_lost_total`` 是"确实没报上去的注入量"，能当回归量用。
    """
    now = _now_ms(now_ms)
    # 读-改-写必须持同一把锁：append/drop 都持（`lock_path`），expire 以前没持 →
    # 与另一进程的 append 交错会丢掉刚写进来的 usage 行，而它是"写前日志"的唯一副本
    # （2026-12-01 圆桌 P1）。
    with shared_teach.file_lock(lock_path(home), LOCK_TIMEOUT_MS) as acquired:
        if not acquired:
            return {'dropped': 0, 'lost': 0}
        return _expire_locked(home, now)


def _expire_locked(home, now):
    rows = read(home)
    if not rows:
        return {'dropped': 0, 'lost': 0}
    keep, dropped, lost = [], 0, 0
    for row in rows:
        if now - row['created_ms'] > TTL_MS:
            dropped += 1
            lost += len(row['teaching_ids'])
        else:
            keep.append(row)
    if not dropped:
        return {'dropped': 0, 'lost': 0}
    _rewrite(home, keep)
    if lost:
        shared_teach.add_usage_lost(home, lost)
    return {'dropped': dropped, 'lost': lost}


def _bump_attempts(home, refs):
    rows = read(home)
    changed = False
    for row in rows:
        if row['event_ref'] in refs:
            row['attempts'] = int(row.get('attempts') or 0) + 1
            changed = True
    if changed:
        _rewrite(home, rows)


def replay(home, now_ms=None, budget_ms=None, exclude_refs=None, deadline=None):
    """放一批待重放计量：``{'attempted','sent','applied','rejected','dropped','lost','skipped','error'}``。

    ``exclude_refs``：这一轮 claim **刚试过**的 event_ref，不要在同一轮里再发一次
    （首发失败的行已经在盘上，立刻重放它只是把同一个 200ms 再花一遍）。

    先 TTL 过期，再判节流/预算/flock；**HTTP 200 即删**（``applied=0`` 也删：KS 接受这批
    替换就是事实，``applied`` 只是观测）。失败留在盘上并 ``attempts+1``，60s 后再来。
    """
    result = {'attempted': False, 'sent': 0, 'applied': 0, 'rejected': 0,
              'dropped': 0, 'lost': 0, 'skipped': None, 'error': None}
    try:
        now = _now_ms(now_ms)
        result.update(expire(home, now))
        exclude = {value for value in (exclude_refs or ()) if isinstance(value, str) and value}
        rows = [row for row in read(home) if row['event_ref'] not in exclude]
        if not rows:
            result['skipped'] = 'empty'
            return result
        state = shared_teach.read_state(home)
        last = state.get('last_replay_ms')
        if isinstance(last, int) and now - last < REPLAY_INTERVAL_MS:
            result['skipped'] = 'throttled'
            return result
        # claim 传进来的是一条单调时钟截止线：重放和 retrieve/usage/probe 共用它，
        # 剩余不足 200ms（协议的最小一次 usage 预算）就不放，避免把 claim 拖过 700ms。
        remaining = (shared_teach.remaining_ms(deadline)
                     if deadline is not None else budget_ms)
        if isinstance(remaining, (int, float)) and not isinstance(remaining, bool) \
                and remaining < REPLAY_MIN_BUDGET_MS:
            result['skipped'] = 'budget'
            return result
        batch = rows[:MAX_BATCH]
        events = {}
        for row in batch:
            if row['teaching_ids']:
                events[row['event_ref']] = list(row['teaching_ids'])
        refs = {row['event_ref'] for row in batch}
        lock_ms = LOCK_TIMEOUT_MS if deadline is None else min(LOCK_TIMEOUT_MS, remaining)
        with shared_teach.file_lock(lock_path(home), lock_ms) as acquired:
            if not acquired:
                result['skipped'] = 'locked'
                return result
            if deadline is not None and shared_teach.remaining_ms(deadline) < REPLAY_MIN_BUDGET_MS:
                result['skipped'] = 'budget'
                return result
            if not events:
                _rewrite(home, [row for row in read(home)
                                if row['event_ref'] not in refs])
                result['dropped'] = len(batch)
                return result
            usage = shared_teach.report_usage(home, events, deadline=deadline)
            if not usage.get('sent', True):
                result['skipped'] = 'budget' if usage.get('deadline_exhausted') else 'unsent'
                result['error'] = usage.get('error_code')
                return result
            shared_teach.note_replay(home, now)
            result['attempted'] = True
            result['sent'] = len(events)
            if usage.get('state') == 'ok':
                result['applied'] = usage.get('applied') or 0
                result['rejected'] = usage.get('rejected') or 0
                dropped = drop_with_report(home, refs, locked=True)
                result['dropped'] = dropped['removed']
                if dropped.get('remaining'):
                    result['error'] = 'pending_stuck:%d' % dropped['remaining']
            else:
                result['error'] = usage.get('error_code') or usage.get('state')
                _bump_attempts(home, refs)
            return result
    except Exception as error:  # noqa: BLE001 - 重放失败绝不能影响 claim
        result['error'] = '%s: %s' % (type(error).__name__, str(error)[:120])
        return result
