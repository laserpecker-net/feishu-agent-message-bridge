"""自动挖掘 → 控制台「待确认」队列（2026-12-18）。

每天 24h 由 service 心跳触发（`knowledge_miner.tick` 的 24h 节流/水位/flock 复用），
候选**不写 KS、不进 teachings.jsonl / prompt**，只通过设备接口 `POST /v1/report`
带 `state=pending` 上报控制台，等人确认。

几条纪律：

- 单独一个 `knowledge-mine-outbox.jsonl`：不复用 `knowledge-report.jsonl`（那是聊天里
  教的话，会经 `rewrite_cache` 写进本机缓存；pending 混进去会进 prompt）。
- `client_ref = mine:<candidate_id>:<text_hash 前 12>`：稳定、跨重试幂等；控制台再按
  `text_hash` 判重。
- 已 rejected 的文本不再自动提：由控制台 `UpsertDeviceItem` 的 pending 去重兜底；
  链接任务的「重新导入」显式带 `allow_rejected` / `source.task_id`，不受影响。
- **授权是发送前置条件**：入队与出队前都查 `company.permitted(home, 'mining')`；
  未授权不新增、不上传，已入队的继续留在本地等复核，不删队列。授权关闭是正常的
  disabled 状态，service 的健康检查不该因此持续报错。
- 发送失败保留队列、60 秒退避；下轮同步/心跳重试，不因控制台短暂不可用丢候选。
- 只上报 `value_score >= min_score` 的候选（默认 0.7，即 recommended）；值留在本地
  `var/candidates/`，以后可调低。
"""
import hashlib
import json
import math
import os
import tempfile
import time
from pathlib import Path

from . import knowledge_miner, knowledge_sync

OUTBOX_FILE = 'knowledge-mine-outbox.jsonl'
STATE_FILE = 'knowledge-mining-state.json'
DEFAULT_MIN_SCORE = 0.7
DEFAULT_MAX_QUESTIONS = knowledge_miner.DEFAULT_MAX_QUESTIONS
MAX_BATCH = 200
RETRY_BACKOFF_MS = 60_000

VALID_KINDS = {'principle', 'style', 'feedback', 'fact', 'pointer', 'lesson'}


def outbox_path(home):
    return Path(home) / OUTBOX_FILE


def state_path(home):
    return Path(home) / STATE_FILE


def read_config(home):
    """读 config.json 的 knowledge.mining 段；缺省关闭（升级不会突然开始自动挖掘）。"""
    try:
        with open(os.path.join(str(home), 'config.json'), 'r', encoding='utf-8') as handle:
            config = json.load(handle)
    except (OSError, ValueError):
        config = {}
    knowledge = config.get('knowledge') if isinstance(config.get('knowledge'), dict) else {}
    mining = knowledge.get('mining') if isinstance(knowledge.get('mining'), dict) else {}
    try:
        min_score = float(mining.get('min_score', DEFAULT_MIN_SCORE))
    except (TypeError, ValueError):
        min_score = DEFAULT_MIN_SCORE
    min_score = max(0.0, min(1.0, min_score))
    try:
        max_questions = int(mining.get('max_questions', DEFAULT_MAX_QUESTIONS))
    except (TypeError, ValueError):
        max_questions = DEFAULT_MAX_QUESTIONS
    max_questions = max(1, min(200, max_questions))
    return {
        'enabled': bool(mining.get('enabled')),
        'include_group': bool(mining.get('include_group')),
        'min_score': min_score,
        'max_questions': max_questions,
    }


def read_state(home):
    try:
        data = json.loads(state_path(home).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_atomic(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=str(path.parent),
                                         prefix='.' + path.name + '.', delete=False)
    try:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        os.chmod(handle.name, 0o600)
        os.replace(handle.name, path)
    finally:
        if not handle.closed:
            handle.close()
        if os.path.exists(handle.name):
            os.unlink(handle.name)


def _write_state(home, state):
    _write_atomic(state_path(home), json.dumps(state, ensure_ascii=False, indent=2) + '\n')


def read_outbox(home):
    path = outbox_path(home)
    if not path.exists():
        return []
    rows = []
    try:
        for line in path.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get('client_ref'):
                rows.append(row)
    except OSError:
        return []
    return rows


def write_outbox(home, rows):
    path = outbox_path(home)
    if not rows:
        try:
            path.unlink()
        except OSError:
            pass
        return
    text = ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows)
    _write_atomic(path, text)


def candidate_report_item(candidate, min_score=DEFAULT_MIN_SCORE):
    """候选 → `/v1/report` 的 pending item；不合法/低于阈值返回 None。"""
    if not isinstance(candidate, dict):
        return None
    text = candidate.get('text')
    name = candidate.get('name')
    if not isinstance(text, str) or not text.strip():
        return None
    if not isinstance(name, str) or not name.strip():
        return None
    # 控制台单条硬上限：name ≤16 字、text ≤500 字；上游 miner 已卡，这里再兜一次。
    if len(name) > 16 or len(text) > 500:
        return None
    score = candidate.get('value_score')
    try:
        numeric = float(score) if score is not None and not isinstance(score, bool) else None
    except (TypeError, ValueError):
        numeric = None
    if numeric is not None and not math.isfinite(numeric):
        numeric = None
    if numeric is not None and numeric < float(min_score):
        return None
    kind = candidate.get('kind') if candidate.get('kind') in VALID_KINDS else 'fact'
    cid = str(candidate.get('id') or '')
    digest = hashlib.sha256(text.encode('utf-8')).hexdigest()[:12]
    source = {
        'origin': 'miner',
        'candidate_id': cid,
        'bucket': candidate.get('bucket') or '',
        'value_score': numeric,
        'created_ms': candidate.get('created_ms'),
    }
    return {
        'client_ref': 'mine:%s:%s' % (cid or 'anon', digest),
        'kind': kind,
        'expose': 'know',
        'name': name,
        'text': text,
        'state': 'pending',
        'source': source,
    }


def enqueue(home, candidates, *, min_score=None):
    """把候选追加到 pending 上传队列（按 client_ref 去重，返回计数）。

    未授权（mining）时拒绝新增：不写 outbox，返回 ``denied=mining`` 供调用方诊断。
    """
    existing = {row['client_ref']: row for row in read_outbox(home)}
    if not knowledge_miner.permitted(home, knowledge_miner.MINING_PURPOSE):
        return {'enqueued': 0, 'queued': len(existing), 'skipped_score': 0,
                'invalid': 0, 'denied': knowledge_miner.MINING_PURPOSE,
                'error': 'mining 未授权（company.permitted=false）：不上传自动候选'}
    config = read_config(home)
    threshold = config['min_score'] if min_score is None else float(min_score)
    added = 0
    skipped_score = 0
    invalid = 0
    for candidate in candidates or []:
        item = candidate_report_item(candidate, min_score=threshold)
        if item is None:
            # 区分"分数不够"与"形状不对"只用于日志；都不进队列。
            score = candidate.get('value_score') if isinstance(candidate, dict) else None
            try:
                low = score is not None and float(score) < threshold
            except (TypeError, ValueError):
                low = False
            if low:
                skipped_score += 1
            else:
                invalid += 1
            continue
        if item['client_ref'] in existing:
            continue
        existing[item['client_ref']] = item
        added += 1
    if added:
        write_outbox(home, list(existing.values()))
    return {'enqueued': added, 'queued': len(existing),
            'skipped_score': skipped_score, 'invalid': invalid}


def flush(home, *, now_ms=None, force=False):
    """把 pending 队列送到控制台；成功/被拒的都出队，临时失败保留并退避 60 秒。"""
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    config = knowledge_sync.read_config(home)
    pending = read_outbox(home)
    report = {'ok': True, 'sent': 0, 'rejected': 0, 'remaining': len(pending),
              'skipped': None, 'error': None}
    if not pending:
        return report
    if not knowledge_miner.permitted(home, knowledge_miner.MINING_PURPOSE):
        # 已入队也要复核：撤权是正常停用（不是持续错误），不发送、不删除，恢复后继续。
        report.update({'ok': True, 'skipped': 'disabled', 'authorized': False,
                       'remaining': len(pending)})
        return report
    if config.get('personal_pull'):
        report['skipped'] = 'personal_pull'
        return report
    if not config['enabled'] or not config['open_id'] or not config['label']:
        report.update({'ok': False, 'skipped': 'console_disabled',
                       'error': 'console_not_configured'})
        return report
    state = read_state(home)
    if not force and state.get('last_error') and now - int(state.get('last_attempt_ms') or 0) < RETRY_BACKOFF_MS:
        report.update({'ok': False, 'skipped': 'backoff', 'error': state.get('last_error')})
        return report

    queue = list(pending)
    rejected_total = 0
    while queue:
        if (not knowledge_miner.permitted(home, knowledge_miner.MINING_PURPOSE)
                or config != knowledge_sync.read_config(home)):
            write_outbox(home, queue)
            report.update(skipped='disabled', authorized=False, remaining=len(queue))
            return report
        chunk = [dict(item, expose='know') for item in queue[:MAX_BATCH]]
        result = knowledge_sync._request(config, 'POST', '/v1/report', {'items': chunk})
        if not result.get('ok'):
            error = result.get('error') or 'report_failed'
            write_outbox(home, queue)
            state.update({'last_error': error, 'last_attempt_ms': now,
                          'last_flush_ms': now, 'pending_uploads': len(queue)})
            _write_state(home, state)
            report.update({'ok': False, 'error': error, 'remaining': len(queue)})
            return report
        body = result.get('body') or {}
        accepted = {row.get('client_ref') for row in (body.get('accepted') or [])
                    if isinstance(row, dict)}
        rejected = {row.get('client_ref') for row in (body.get('rejected') or [])
                    if isinstance(row, dict)}
        delivered = accepted | rejected
        if not delivered:
            break  # 服务端没给任何回执：保留队列，下一轮重试
        sent_chunk = [row for row in chunk if row.get('client_ref') in delivered]
        report['sent'] += len(sent_chunk)
        rejected_total += len(rejected)
        queue = [row for row in queue if row.get('client_ref') not in delivered]
    write_outbox(home, queue)
    state.update({'last_error': None, 'last_attempt_ms': now, 'last_flush_ms': now,
                  'last_sent': report['sent'], 'last_rejected': rejected_total,
                  'pending_uploads': len(queue)})
    _write_state(home, state)
    report.update({'rejected': rejected_total, 'remaining': len(queue)})
    return report


def tick(home, *, notify=None, now=None, background=True, force=False):
    """service 心跳入口：先 flush 队列；到 24h 再后台挖一轮并自动上报 pending。"""
    now_ms = int((time.time() if now is None else now) * 1000)
    config = read_config(home)
    sync_config = knowledge_sync.read_config(home)
    result = {'flushed': None, 'mining': 'disabled', 'error': None}
    if not sync_config['enabled'] or sync_config.get('personal_pull'):
        return result
    result['flushed'] = flush(home, now_ms=now_ms)
    if not config['enabled']:
        # 用户自己关掉的开关保持 disabled：即便授权也关着，也不报 unauthorized。
        result['mining'] = 'disabled'
        return result
    if not knowledge_miner.permitted(home, knowledge_miner.MINING_PURPOSE):
        # 授权关闭是正常停用：service 不应把它当健康错误。
        result['mining'] = 'disabled'
        result['authorized'] = False
        return result

    def on_candidates(candidates, stats):
        outcome = enqueue(home, candidates, min_score=config['min_score'])
        sent = flush(home, now_ms=int(time.time() * 1000))
        if notify is not None and outcome['enqueued']:
            try:
                notify('知识自动挖掘：新增 %d 条候选，已进控制台「待确认」'
                       % outcome['enqueued'])
            except Exception:  # noqa: BLE001 - 通知失败不影响队列
                pass
        return outcome, sent

    knowledge_miner.tick(
        home, notify=None, now=now, background=background, force=force,
        include_group=config['include_group'], max_questions=config['max_questions'],
        on_candidates=on_candidates)
    result['mining'] = 'scheduled'
    return result


def status(home):
    config = read_config(home)
    state = read_state(home)
    queued = read_outbox(home)
    return {
        'enabled': config['enabled'],
        'authorized': knowledge_miner.permitted(home, knowledge_miner.MINING_PURPOSE),
        'include_group': config['include_group'],
        'min_score': config['min_score'],
        'max_questions': config['max_questions'],
        'pending_uploads': len(queued),
        'last_error': state.get('last_error'),
        'last_attempt_ms': state.get('last_attempt_ms'),
        'last_flush_ms': state.get('last_flush_ms'),
        'last_sent': state.get('last_sent'),
        'last_rejected': state.get('last_rejected'),
    }
