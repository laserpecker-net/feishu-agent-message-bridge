#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""知识挖掘 / 候选打分 / 定时增量的**运行期唯一实现**（release 里只有 `bridge/*.py`）。

为什么放在 bridge 而不是 tools：定时挖掘跑在 bridge service 进程里，而发布副本只包含
`bridge/*.py` + 根级消费者模块，**不含 tools/**。所以挖掘、过滤、LLM 调用、候选打分、
增量水位都必须住在 bridge；`tools/mine_teachings.py` 与 `tools/candidate_score.py`
只是薄 CLI 包装（导入本模块，不复制公式）。

边界（KS-INGEST §8 不变式）：
- 机器只产候选（本机 `var/candidates/`），**绝不写 KS**；accept 是唯一出口；
- 不回显正文（统计/日志只带计数、name、ref）；
- 模型调用只走 `company.complete(home, purpose, messages)`，本模块不接触
  base URL / key，也不提供任何传任意地址或凭据的入口。
"""

import json
import math
import os
import re
import sqlite3
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

import teach_tokens  # noqa: E402  (仓库根的规范分词/归一化实现)


#: 过滤器（KS-MINING §3 的逐字实现）。命中任一 → 整条 Q&A 丢弃并计数。
HARD_SECRET = re.compile(r'(sk-[A-Za-z0-9]{8,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{12,}|'
                         r'-----BEGIN [A-Z ]*PRIVATE KEY|password\s*[:=]|passwd\s*[:=]|'
                         r'secret\s*[:=]|token\s*[:=]|/secrets?/|\.env\b|api[_ -]?key\s*[:=]|'
                         r'\bbearer\s+\S+|(?:密码|密钥|口令)\s*[:：=]|https?://[^\s]+[?&](?:sig|auth|key)=)', re.I)
PII = re.compile(r'((?:ou|oc|om)_[a-fA-F0-9]{24,}|session-[a-fA-F0-9-]{36}|\b1[3-9]\d{9}\b|[\w.+-]+@[\w-]+\.[\w.]+|\b\d{17}[\dXx]\b|\b\d{16,19}\b)')
SENSITIVE_BIZ = re.compile(r'(报价|底价|折扣|成本价|毛利|薪酬|工资|年终奖|客户名单|联系方式|未发布|未上市)')
CONFIDENTIAL = re.compile(r'(机密|保密|不可外传|内部资料|仅本次|只限[本这]次|这次例外|仅这一次|只用这一次|不沉淀|勿保存|'
                          r'(?:不要|(?<![分识特类个区鉴])别|禁止|不许)(?:再|自动)?(?:记录|记住|记(?=$|[，。！,！\s])|沉淀|保存|学习|提炼|入库))')

#: 名称 → 正则。统计键用它；候选落盘前也会用同一张表再扫一遍（§8.2）。
FILTERS = (
    ('hard_secret', HARD_SECRET),
    ('pii', PII),
    ('sensitive_biz', SENSITIVE_BIZ),
    ('confidential', CONFIDENTIAL),
)

#: 寒暄/承接：问句本身没有可提炼的信息，打包进 prompt 只会让模型编。
GREETINGS = ('你好', '您好', '谢谢', '多谢', '在吗', '在么', '嗯', '哦', '好的', '收到',
             '哈喽', 'hi', 'hello', 'ok', 'okay', '早', '晚安')

#: 提炼约束（KS-MINING §4）。
ALLOWED_KINDS = ('fact', 'pointer', 'lesson')
DEFAULT_EXPOSE = 'know'
MIN_QUESTION_TOKENS = 3
TEXT_MIN, TEXT_MAX = 8, 500
NAME_MAX = 16
MAX_QUESTIONS_PER_CALL = 20
MAX_CANDIDATES_PER_CALL = 10
#: 每条打包（1 问 + 1 答）的字符上限；答案按剩余额度截断（截断发生在打包层，不是候选层）。
MAX_PACK_CHARS = 1200
DEFAULT_DAYS = 30
DEFAULT_TIMEOUT_SECONDS = 120
MINING_PURPOSE = 'mining'
DIGEST_PURPOSE = 'digest'
PURPOSES = (MINING_PURPOSE, DIGEST_PURPOSE)

SYSTEM_PROMPT = (
    '你是"团队共享教材"的提炼器。输入是某位同事与他的 AI 助手的真实问答（Q/A），'
    '你要从中提炼**可复用、可独立理解**的知识条目。\n'
    '硬要求：\n'
    '1. 只输出 JSON 数组，不要解释、不要 markdown 围栏；没有可提炼的就输出 []。'
    '宁可 0 条，绝不编造；拿不准就给低 confidence。\n'
    '2. 每个元素字段：name（1~16 字短名）、text（8~500 字、可独立理解的陈述，不写"上面说的"）、'
    'kind（只能是 fact/pointer/lesson；不许 principle/style——行为规则由人显式教，不从闲聊推断）、'
    'expose（默认 know；只有明确是对外话术/公开口径才 say）、confidence（0~1）、'
    'evidence_event_ids（≥1，必须来自输入里给出的 event_id）、reason（一句话）。\n'
    '3. 绝不输出：密钥/token/密码、手机号/邮箱/身份证/银行卡、报价/底价/折扣/成本/薪酬、'
    '客户名单与联系方式、未发布产品、他人个人信息。命中就整条不要。\n'
    '4. 一次最多 %d 条候选；只提炼"以后别人也用得上"的事实/指针/教训，不复述寒暄与一次性问答。'
    % MAX_CANDIDATES_PER_CALL
)


# ---------------------------------------------------------------------------
# 只读取数
# ---------------------------------------------------------------------------


def _connect(db_path):
    """只读打开：挖矿不该有写事件表的能力。"""
    uri = 'file:%s?mode=ro' % Path(db_path).resolve()
    connection = sqlite3.connect(uri, uri=True, timeout=10)
    connection.row_factory = sqlite3.Row
    return connection


def load_owner(home):
    """主人 open_id 从本机 config.json 读（不猜、不用默认值）。"""
    try:
        config = json.loads((Path(home) / 'config.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    value = config.get('target_open_id') if isinstance(config, dict) else None
    return value if isinstance(value, str) and value else None


def _normalise_cursor(value):
    """``[acked_at, id]`` → ``(float, int)``；坏形状一律当没有游标。

    游标按 **ack 顺序**：先 ``acked_at`` 再 ``id``。ack 时间必须保留浮点精度，
    不能截成毫秒——同一毫秒里先 ack 的事件可能 id 更大（迟到的 ack），截断会把
    "ack 稍晚但 id 更小" 的事件永久跳过。
    """
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    acked_at, event_id = value
    if isinstance(acked_at, bool) or not isinstance(acked_at, (int, float)):
        return None
    if not math.isfinite(float(acked_at)) or float(acked_at) < 0:
        return None
    if isinstance(event_id, bool) or not isinstance(event_id, int) or event_id < 0:
        return None
    return (float(acked_at), int(event_id))


def _latest_ack_cursor(db_path):
    """库内最新 ack 边界 ``[acked_at, id]``（迁移首轮无新事件时用来钉住游标）。

    不按 ``days`` 过滤：要取的是**整库**最新 ack，否则窗口外的旧事件会让游标
    落在更早的位置，下一轮把窗口内"本来已经处理过"的旧数据当成新 ack 重放。
    """
    with _connect(db_path) as connection:
        row = connection.execute(
                """SELECT acked_at, id FROM events
                   WHERE kind='message' AND state='done' AND acked_at IS NOT NULL
                   ORDER BY acked_at DESC, id DESC LIMIT 1""").fetchone()
    if row is None:
        return None
    return _normalise_cursor([row['acked_at'], row['id']])


def load_events(db_path, days, now=None, since_ms=None, after=None, order='desc'):
    """窗口内的 `done`+已 ack 的 message 事件。

    - ``after``：增量 ack 游标 ``[acked_at, id]``，只取严格排在它后面的事件，并强制
      按 ack 顺序**正序**返回（逐条消费，不丢不重）。有游标时不再用 ``since_ms``。
    - ``since_ms``：旧版 created_at 水位，仅用于从旧水位迁移的**首轮**边界；
      比较时把 ``created_at*1000`` 取整，避免 ``int()`` 截断后同一事件反复命中。
    - 默认仍按 ack 时间倒序（人工 CLI 的"最近优先"口径）。
    """
    since = (time.time() if now is None else now) - max(1, int(days)) * 86400
    cursor = _normalise_cursor(after)
    sql = ("""SELECT id, payload, acked_at, created_at FROM events
              WHERE kind='message' AND state='done' AND acked_at IS NOT NULL
                AND acked_at >= ?""")
    params = [since]
    if cursor is not None:
        sql += ' AND (acked_at > ? OR (acked_at = ? AND id > ?))'
        params.extend([cursor[0], cursor[0], cursor[1]])
    elif isinstance(since_ms, int) and not isinstance(since_ms, bool) and since_ms > 0:
        sql += ' AND CAST(created_at * 1000 AS INTEGER) > ?'
        params.append(since_ms)
    ascending = cursor is not None or str(order).lower() == 'asc'
    direction = 'ASC' if ascending else 'DESC'
    sql += ' ORDER BY acked_at %s, id %s' % (direction, direction)
    with _connect(db_path) as connection:
        rows = connection.execute(sql, params).fetchall()
    events = []
    for row in rows:
        try:
            payload = json.loads(row['payload'] or '{}')
        except ValueError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        events.append({'id': row['id'], 'payload': payload, 'acked_at': row['acked_at'],
                       'created_at': row['created_at']})
    return events


def resolve_answers(db_path, uuids):
    """`payload.reply` 只是 `{via, uuid}` 指针——答案正文在 outbox.body（按 uuid 取）。

    这条是实测出来的：KS-MINING §1 写的是"回答在 payload.reply"，但真库里 reply 只有
    `{via, uuid}`，正文在 `outbox.body`。不 join 这一张表，答案全是空的。
    """
    wanted = [uuid for uuid in uuids if isinstance(uuid, str) and uuid]
    if not wanted:
        return {}
    answers = {}
    with _connect(db_path) as connection:
        for start in range(0, len(wanted), 200):
            chunk = wanted[start:start + 200]
            placeholders = ','.join('?' for _ in chunk)
            for row in connection.execute(
                    'SELECT uuid, body FROM outbox WHERE uuid IN (%s)' % placeholders, chunk):
                body = row['body']
                if isinstance(body, str) and body.strip():
                    answers[row['uuid']] = body
    return answers


# ---------------------------------------------------------------------------
# 过滤与打包
# ---------------------------------------------------------------------------


def filter_hits(text):
    """返回命中的过滤器名字列表（空 = 干净）。同一张表也用于候选落盘前复扫。"""
    if not isinstance(text, str) or not text:
        return []
    return [name for name, pattern in FILTERS if pattern.search(text)]


def _is_greeting(text):
    fixed = teach_tokens.normalize(text)
    return fixed.lower() in GREETINGS


def _question_tokens(text):
    return teach_tokens.tokens(teach_tokens.normalize(text))


def _truncate_answer(question, answer):
    room = MAX_PACK_CHARS - len(question) - 8
    if room <= 0:
        return ''
    answer = ' '.join(answer.split())
    return answer[:room]


def build_pairs(events, answers, owner, *, days=60, include_group=False,
                max_questions=None, progress=None, self_chat=None):
    """事件 → `(pairs, skipped, owner_questions)`；过滤/跳过都计数，不静默。

    分类顺序即优先级：先判"是不是主人的提问"，再判"有没有答案"，再判长度/寒暄，
    最后才是机密过滤器（机密命中的是"本来可用"的问答，要单独看见它有多少）。

    ``progress``（可选 dict）：回填本轮**真正消费到的事件边界**。``max_questions``
    截断时只消费到"第一条被截掉的 pair 的前一个事件"，剩余 pair 留给下一轮增量，
    不能像旧实现那样把水位直接推到全窗最大事件（那会永久跳过 overflow）。
    """
    skipped = {'no_text': 0, 'group_other': 0, 'sender_not_owner': 0,
               'group_not_allowed': 0, 'no_reply': 0, 'greeting': 0, 'too_short': 0,
               'duplicate': 0}
    for name, _pattern in FILTERS:
        skipped[name] = 0
    pairs = []
    pair_events = []
    seen_questions = set()
    owner_questions = 0
    for position, event in enumerate(events):
        payload = event['payload']
        text = payload.get('text')
        if not isinstance(text, str) or not text.strip():
            skipped['no_text'] += 1
            continue
        sender = payload.get('sender_id')
        chat_type = payload.get('chat_type')
        if sender != owner:
            # 他人的消息永远不挖：群里计 group_other（这正是默认要跳过的"群聊他人"）。
            if chat_type == 'group':
                skipped['group_other'] += 1
            else:
                skipped['sender_not_owner'] += 1
            continue
        if (payload.get('sender_type') != 'user' or chat_type not in ('p2p', 'group')
                or (chat_type == 'p2p' and (not self_chat or payload.get('chat_id') != self_chat))):
            skipped['outside_scope'] = skipped.get('outside_scope', 0) + 1
            continue
        owner_questions += 1
        if chat_type == 'group' and not include_group:
            skipped['group_not_allowed'] += 1
            continue
        reply = payload.get('reply')
        uuid = reply.get('uuid') if isinstance(reply, dict) else None
        answer = answers.get(uuid) if isinstance(uuid, str) else None
        if not answer:
            skipped['no_reply'] += 1
            continue
        if _is_greeting(text):
            skipped['greeting'] += 1
            continue
        if len(_question_tokens(text)) < MIN_QUESTION_TOKENS:
            skipped['too_short'] += 1
            continue
        packed_answer = _truncate_answer(text, answer)
        if not packed_answer:
            skipped['too_short'] += 1
            continue
        hits = filter_hits(text + '\n' + answer)
        if hits:
            for name in hits:
                skipped[name] += 1
            continue
        question_key = teach_tokens.text_hash(text)
        if question_key in seen_questions:
            skipped['duplicate'] += 1
            continue
        seen_questions.add(question_key)
        pairs.append({'event_id': event['id'], 'message_id': payload.get('message_id'),
                      'chat_id': payload.get('chat_id'), 'question': text,
                      'answer': packed_answer, 'acked_at': event['acked_at']})
        pair_events.append(position)
    consumed_end = len(events) - 1
    truncated = False
    if isinstance(max_questions, int) and max_questions > 0 and len(pairs) > max_questions:
        # 第一条被截掉的 pair 所在事件之前的都已消费；这条及其后留给下一轮。
        consumed_end = pair_events[max_questions] - 1
        truncated = True
        pairs = pairs[:max_questions]
    if isinstance(progress, dict):
        progress.update({'scanned': len(events), 'consumed_end': consumed_end,
                         'truncated': truncated})
    return pairs, skipped, owner_questions


# ---------------------------------------------------------------------------
# 模型提炼（唯一通道 company.complete；本模块不接触地址/凭据）
# ---------------------------------------------------------------------------


def build_request(pairs):
    """一批 Q&A → 请求体。event_id 显式给出，模型必须拿它当 evidence。"""
    lines = []
    for pair in pairs:
        lines.append('{"event_id": %d, "Q": %s, "A": %s}'
                     % (pair['event_id'], json.dumps(pair['question'], ensure_ascii=False),
                        json.dumps(pair['answer'], ensure_ascii=False)))
    user = ('下面是 %d 条问答，每条一行 JSON（event_id/Q/A）。按系统要求提炼候选条目，'
            '只输出 JSON 数组：\n%s' % (len(pairs), '\n'.join(lines)))
    return {'messages': [{'role': 'system', 'content': SYSTEM_PROMPT},
                         {'role': 'user', 'content': user}]}


def _company():
    """公司模型通道（``bridge/company.py``）。延迟导入：它是唯一凭证/权限入口。"""
    from . import company
    return company


def permitted(home, purpose):
    """``company.permitted`` 的只读判定；权限模块不可用一律视为未授权（fail closed）。"""
    if purpose not in PURPOSES:
        return False
    try:
        return bool(_company().permitted(home, purpose))
    except Exception:  # noqa: BLE001 - 权限模块缺失/异常时不能默认同意
        return False


def complete(home, purpose, messages, timeout=DEFAULT_TIMEOUT_SECONDS):
    """调一次公司模型通道，返回 chat completion 的 content 纯文本。

    唯一模型入口：purpose 只能是 mining/digest，地址、凭证、模型名都由
    ``company.complete`` 决定；本模块不传也不接受 base URL / key。
    失败统一 ``ValueError``，错误信息由 company 侧脱敏，绝不回显请求体或凭据。
    """
    if purpose not in PURPOSES:
        raise ValueError('未知提炼用途：%s' % purpose)
    try:
        content = _company().complete(home, purpose, messages, timeout=timeout)
    except ValueError as error:
        raise ValueError(str(error)[:200] or '模型调用失败') from None
    except Exception as error:  # noqa: BLE001 - 不把底层原始错误带到调用方
        raise ValueError('模型调用失败：%s' % type(error).__name__) from None
    if not isinstance(content, str) or not content.strip():
        raise ValueError('模型返回空文本')
    return content


def call_llm(home, pairs, timeout=DEFAULT_TIMEOUT_SECONDS):
    """Q&A 批次 → 候选列表（只走 company.complete 的 mining 用途）。"""
    body = build_request(pairs)
    content = complete(home, MINING_PURPOSE, body['messages'], timeout=timeout)
    return parse_candidates_json(content, strict=True)


def parse_candidates_json(content, *, strict=False):
    """从模型输出里取 JSON 数组；容忍 ```json 围栏与前后废话，取不到就返回 []。"""
    def invalid():
        if strict:
            raise ValueError("提炼结果格式异常，本轮未推进进度。")
        return []

    if not isinstance(content, str):
        return invalid()
    text = content.strip()
    if text.startswith('```'):
        text = text.split('```')[1] if text.count('```') >= 2 else text.strip('`')
        if text.lstrip().startswith('json'):
            text = text.lstrip()[4:]
    start, end = text.find('['), text.rfind(']')
    if start < 0 or end <= start:
        return invalid()
    try:
        value = json.loads(text[start:end + 1])
    except ValueError:
        return invalid()
    return value if isinstance(value, list) else invalid()


# ---------------------------------------------------------------------------
# 候选校验与落盘
# ---------------------------------------------------------------------------


def _clean_candidate(raw, allowed_event_ids):
    """单条模型输出 → 候选 dict（坏条返回 None）。§4 的每条约束都在这里判一遍。"""
    if not isinstance(raw, dict):
        return None
    name = teach_tokens.normalize(raw.get('name')) if isinstance(raw.get('name'), str) else ''
    text = teach_tokens.normalize(raw.get('text')) if isinstance(raw.get('text'), str) else ''
    if not name or len(name) > NAME_MAX:
        return None
    if not text or len(text) < TEXT_MIN or len(text) > TEXT_MAX:
        return None
    kind = raw.get('kind')
    if kind not in ALLOWED_KINDS:
        return None
    expose = raw.get('expose')
    expose = expose if expose in ('say', 'know') else DEFAULT_EXPOSE
    confidence = raw.get('confidence')
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        confidence = 0.5
    confidence = max(0.0, min(1.0, float(confidence)))
    evidence = raw.get('evidence_event_ids')
    evidence = [item for item in evidence if isinstance(item, int) and not isinstance(item, bool)] \
        if isinstance(evidence, list) else []
    evidence = [item for item in evidence if item in allowed_event_ids]
    if not evidence:
        return None
    if filter_hits(name + '\n' + text):
        return None  # 候选层再扫一遍：模型可能把机密写进了提炼结果（§8.2）
    reason = raw.get('reason') if isinstance(raw.get('reason'), str) else ''
    if filter_hits(reason):
        reason = ''
    return {'name': name, 'text': text, 'kind': kind, 'expose': expose,
            'confidence': confidence, 'evidence_event_ids': evidence,
            'reason': reason[:200]}


def _candidate_id(day, index):
    return 'c-%s-%04d' % (day, index)


def _candidate_identity(row):
    """候选的稳定身份：``(source_ref, text_hash)``（与账本/accept 同一口径）。"""
    source = row.get('source_doc') if isinstance(row.get('source_doc'), dict) else {}
    ref = source.get('ref') or row.get('source_ref') or ''
    text = row.get('text') if isinstance(row.get('text'), str) else ''
    return (str(ref), str(row.get('text_hash') or '') or teach_tokens.text_hash(
        teach_tokens.normalize(text)))


def _merge_candidate_status(new_rows, old_rows):
    """把旧文件里的**审核状态**搬回新行（accepted/ks_id/accepted_ms/...）。

    同一天重导同一张表会整文件重写候选；以前不 merge，已经把 `status=accepted` + `ks_id`
    回填过的行会被覆盖回 pending —— 本地账本、候选文件、云端三方各说各话
    （2026-12-01 圆桌 A1）。只搬"审核结论"，正文字段一律以新行为准。
    """
    # 审核结论**以旧文件为准**（新行只是一次重新挖掘，不知道人审结果）；
    # bucket/blocked_reason 是每轮可复算的派生视图，保持新值。
    keep = ('status', 'ks_id', 'accepted_ms', 'rejected_ms', 'rejected_reason',
            'deduped', 'revoked_ms')
    index = {}
    for old in old_rows or ():
        if not isinstance(old, dict):
            continue
        index[_candidate_identity(old)] = old
    for row in new_rows:
        old = index.get(_candidate_identity(row))
        if not old:
            continue
        for key in keep:
            if key in old:
                row[key] = old[key]
    return new_rows


def _write_candidates(path, rows, *, mining_day=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    # 不能把读取失败当空文件再覆盖。增量问答按日保留其他批次，整表导入沿用快照语义。
    try:
        old_rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()
                    if line.strip()]
    except FileNotFoundError:
        old_rows = []
    if not all(isinstance(row, dict) for row in old_rows):
        raise ValueError('本机候选文件异常，请先核查。')
    rows = _merge_candidate_status(rows, old_rows)
    if mining_day:
        previous = {_candidate_identity(row): row for row in old_rows}
        used = {row.get('id') for row in old_rows}
        index = 1
        for row in rows:
            old = previous.get(_candidate_identity(row))
            if old and old.get('id'):
                row['id'] = old['id']
            else:
                while _candidate_id(mining_day, index) in used:
                    index += 1
                row['id'] = _candidate_id(mining_day, index)
                used.add(row['id'])
            previous[_candidate_identity(row)] = row
        rows = list(previous.values())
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


def candidate_output_path(repo, day=None):
    day = day or time.strftime('%Y%m%d')
    return Path(repo) / 'var' / 'candidates' / ('ks-mine-%s.jsonl' % day)


def mine(db_path, home, *, days=DEFAULT_DAYS, include_group=False, max_questions=None,
         dry_run=False, repo=REPO, now=None, since_ms=None, after=None, order='desc', active=None):
    """核心流程：事件 → pairs → （非 dry-run 时）company.complete → 候选。

    返回 ``(stats, candidates)``。**先判权限再扫库**：未授权时 ``state=unauthorized``，
    ``scanned`` 保持 0，不读事件、不调模型、不写文件。
    ``dry_run=True`` 时同样要授权，但不调模型、不写文件。

    ``after`` 是增量 ack 游标（见 :func:`load_events`）；``since_ms`` 是旧版
    created_at 水位，只用于迁移首轮。stats 里的 ``ack_cursor`` / ``max_consumed_ms``
    只覆盖**本轮真正消费**的事件，``max_event_ms`` 仍是扫描窗最大值（诊断用）。
    """
    stats = {'state': 'ok', 'dry_run': bool(dry_run), 'days': int(days), 'db': str(db_path),
             'since_ms': since_ms, 'after': list(after) if _normalise_cursor(after) else None,
             'max_event_ms': 0, 'max_consumed_ms': 0, 'consumed_events': 0,
             'truncated': False, 'ack_cursor': None,
             'owner_known': False, 'scanned': 0, 'owner_questions': 0,
             'skipped': {}, 'eligible_pairs': 0, 'batches': 0, 'llm_calls': 0,
             'raw_candidates': 0, 'dropped_candidates': {'invalid': 0, 'filtered': 0,
                                                         'duplicate': 0, 'over_limit': 0},
             'candidates': 0, 'output': None, 'include_group': bool(include_group)}
    if (active and not active()) or not permitted(home, MINING_PURPOSE):
        stats['state'] = 'unauthorized'
        stats['error'] = 'mining 未授权（company.permitted=false）：不扫库、不调模型'
        return stats, []
    owner = load_owner(home)
    # 只读一次事件表。旧实现先读一遍再原样读第二遍，增量水位参数在第二次调用里
    # 曾经被漏掉（2026-12-01 圆桌 A2）；这里保留单一 load_events 调用。
    # 增量边界（after / since_ms）下按 ack 正序消费；只给旧调用方的默认口径保持倒序。
    effective_order = 'asc' if (after is not None or since_ms is not None) else order
    events = load_events(db_path, days, now=now, since_ms=since_ms, after=after,
                         order=effective_order)
    stats.update({
        'max_event_ms': max((int(event['created_at'] * 1000) for event in events), default=0),
        'owner_known': bool(owner)})
    if not owner:
        stats['state'] = 'error'
        stats['error'] = 'config.json 里没有 target_open_id：不知道"主人"是谁，拒绝挖矿'
        return stats, []
    stats['scanned'] = len(events)
    answers = resolve_answers(db_path, [((event['payload'].get('reply') or {}).get('uuid')
                                        if isinstance(event['payload'].get('reply'), dict) else None)
                                       for event in events])
    from bridge import teach
    progress = {}
    pairs, skipped, owner_questions = build_pairs(
        events, answers, owner, days=days, include_group=include_group,
        max_questions=max_questions, progress=progress, self_chat=teach.enabled_chat(home))
    consumed_end = progress.get('consumed_end', len(events) - 1)
    consumed = events[:consumed_end + 1] if consumed_end >= 0 else []
    stats.update({
        'consumed_events': len(consumed),
        'truncated': bool(progress.get('truncated')),
        'max_consumed_ms': max((int(event['created_at'] * 1000) for event in consumed),
                               default=0),
        'ack_cursor': ([consumed[-1]['acked_at'], consumed[-1]['id']]
                       if consumed else None)})
    if progress['truncated']:
        skipped['over_limit'] = len(events) - len(consumed)
    stats['skipped'] = skipped
    stats['owner_questions'] = owner_questions
    stats['eligible_pairs'] = len(pairs)
    stats['batches'] = (len(pairs) + MAX_QUESTIONS_PER_CALL - 1) // MAX_QUESTIONS_PER_CALL
    if dry_run:
        stats['state'] = 'dry_run'
        return stats, []
    if not pairs:
        return stats, []
    day = time.strftime('%Y%m%d')
    candidates = []
    seen_texts = set()
    for start in range(0, len(pairs), MAX_QUESTIONS_PER_CALL):
        batch = pairs[start:start + MAX_QUESTIONS_PER_CALL]
        allowed = {pair['event_id'] for pair in batch}
        if (active and not active()) or not permitted(home, MINING_PURPOSE) or load_owner(home) != owner:
            stats.update(state='unauthorized', error='提炼授权或本人账号已变化。')
            return stats, []
        stats['llm_calls'] += 1
        try:
            raw_items = call_llm(home, batch)
        except ValueError as error:
            stats['state'] = 'error'
            stats['error'] = str(error)
            return stats, candidates
        for raw in raw_items[:MAX_CANDIDATES_PER_CALL]:
            stats['raw_candidates'] += 1
            cleaned = _clean_candidate(raw, allowed)
            if cleaned is None:
                stats['dropped_candidates']['invalid'] += 1
                if isinstance(raw, dict) and isinstance(raw.get('name'), str) and \
                        isinstance(raw.get('text'), str) and \
                        filter_hits(raw['name'] + '\n' + raw['text']):
                    stats['dropped_candidates']['filtered'] += 1
                continue
            text_key = teach_tokens.text_hash(cleaned['text'])
            if text_key in seen_texts:
                stats['dropped_candidates']['duplicate'] += 1
                continue
            seen_texts.add(text_key)
            evidence = set(cleaned['evidence_event_ids'])
            cleaned.update({
                'id': _candidate_id(day, len(candidates) + 1),
                'source_message_ids': sorted({pair['message_id'] for pair in batch
                                              if pair['event_id'] in evidence
                                              and isinstance(pair['message_id'], str)}),
                'source_chat_ids': sorted({pair['chat_id'] for pair in batch
                                           if pair['event_id'] in evidence
                                           and isinstance(pair['chat_id'], str)}),
                'created_ms': int((time.time() if now is None else now) * 1000),
                'status': 'pending', 'ks_id': None,
            })
            candidates.append(cleaned)
        if len(raw_items) > MAX_CANDIDATES_PER_CALL:
            stats['dropped_candidates']['over_limit'] += len(raw_items) - MAX_CANDIDATES_PER_CALL
    stats['candidates'] = len(candidates)
    if candidates:
        value = score_rows(
            candidates, now_ms=int((time.time() if now is None else now) * 1000))
        try:
            from bridge.knowledge_quality import apply_scores as apply_knowledge_scores
            apply_knowledge_scores(candidates)
        except Exception:  # noqa: BLE001 - K 打分失败不能阻断候选落盘
            pass
        stats['value_tiers'] = {key: value[key] for key in
                                ('recommended', 'backlog', 'blocked', 'duplicate', 'near_duplicate')}
        output = candidate_output_path(repo, day)
        if (active and not active()) or not permitted(home, MINING_PURPOSE) or load_owner(home) != owner:
            stats.update(state='unauthorized', error='提炼授权或本人账号已变化。')
            return stats, []
        _write_candidates(output, candidates, mining_day=day)
        stats['output'] = str(output)
    else:
        stats['dropped_candidates']['over_limit'] += 0
    return stats, candidates

#: 排序分版本（D1-4）：公式变更必须换版本号，accept 会校验。
FORMULA_VER = 'S2-2026-11-30'
#: 三项排序分权重（可执行性 / 具体性 / 新近度）。证据数/来源/是否他人问过只做展示，不计分。
WEIGHTS = (('exec', 0.45), ('spec', 0.35), ('rec', 0.20))
#: 兼容旧调用方的分档常量（新流程用 bucket，不再用 0.7/0.4 阈值推荐）。
TIER_RECOMMEND = 0.7
TIER_BACKUP = 0.4
#: 配额：每批推荐 = Top-N，N = min(20, max(5, ceil(0.1·pending)))，其余进 backlog。
RECOMMEND_MIN = 5
RECOMMEND_MAX = 20
RECOMMEND_RATIO = 0.10
#: 疑似重复（自由文本）token 重叠阈值；结构化行只判同文，不做近似。
DUP_OVERLAP = 0.6

#: D1-1 Risk 硬闸门词表。命中任意一类 → `status=blocked`、不打分、不进推荐、
#: `accept --all` 永不写入。变体词表覆盖评审要求的"返点/分成比例/结佣"。
BLOCK_PATTERNS = (
    ('hard_secret', HARD_SECRET),
    ('pii', PII),
    ('confidential', CONFIDENTIAL),
    ('cost_margin', re.compile(r'((?<!非)成本|毛利|利润率|净利|进价|采购价|底价)')),
    ('secret_words', re.compile(r'(私钥|密码|token|access_key|secret_key)', re.IGNORECASE)),
    ('compensation', re.compile(r'(薪酬|工资|年终奖|奖金|期权)')),
    ('customer_list', re.compile(r'(客户名单|客户联系方式|客户电话|联系方式)')),
    ('commission', re.compile(r'(佣金|计佣|结佣|返佣|抽佣|抽成|提成|返点|分成比例|分成|回扣)')),
)

_NUMBER = re.compile(r'\d+(?:[.,]\d+)?')
_ASCII_WORD = re.compile(r'[A-Za-z][A-Za-z0-9_.-]{1,}')
_FLAG = re.compile(r'(?<![\w-])--[a-z][a-z0-9-]+')
_PATH = re.compile(r'(?:~?/[A-Za-z0-9_.-]+){2,}|[A-Za-z0-9_.-]+\.(?:py|json|jsonl|md|yaml|yml|sqlite3|plist|toml)')
_ACTION_VERB = re.compile(r'(先|再|然后|打开|点击|运行|执行|配置|填写|提交|检查|确认|设置|调用|撤|删|重启|导出|导入|改为|换成)')
_LINK = re.compile(r'https?://')
_TABLE_FIELD = re.compile(r'(字段|表名|视图|参数名|环境变量)')
_THRESHOLD = re.compile(r'(阈值|上限|下限|不超过|至少|大于|小于|≥|≤)')
_CANDIDATE_GLOB = 'ks-*.jsonl'


#: 账本/去重闸门里 64 位十六进制就是"已经算好的 hash"，其余当原文再算。
_HASH_SHAPE = re.compile(r'^[0-9a-f]{64}$')


def _as_hash(value):
    """把"可能是 hash、也可能是原文"的值统一成 hash。"""
    text = str(value or '').strip().lower()
    if _HASH_SHAPE.match(text):
        return text
    return text_hash(str(value or ''))


def text_hash(text):
    return teach_tokens.text_hash(teach_tokens.normalize(text or ''))


def evidence_count(row):
    refs = row.get('evidence_refs')
    if not isinstance(refs, list) or not refs:
        refs = row.get('evidence_event_ids')
    return len(refs) if isinstance(refs, list) else 0


def token_set(text):
    return set(teach_tokens.tokens(teach_tokens.normalize(text or '')))


def overlap(first, second):
    if not first or not second:
        return 0.0
    return len(first & second) / float(len(first | second))


def specificity(text):
    """具体性 = 0.5 + 0.5·min(1, 专有名词与数字个数/3)（§4.3 v2）。"""
    text = str(text or '')
    count = len(_NUMBER.findall(text)) + len(_ASCII_WORD.findall(text))
    return 0.5 + 0.5 * min(1.0, count / 3.0)


def executability(text):
    """可执行性（§4.3 v2）：含命令/字段名/阈值/链接/表名=1.0；含明确步骤=0.7；纯描述=0.4。"""
    text = str(text or '')
    strong = bool(_FLAG.search(text) or _PATH.search(text) or _LINK.search(text)
                  or _TABLE_FIELD.search(text) or _THRESHOLD.search(text))
    if strong:
        return 1.0
    if _ACTION_VERB.search(text):
        return 0.7
    return 0.4


def recency(created_ms, now_ms):
    try:
        age_days = max(0.0, (now_ms - float(created_ms)) / 86400000.0)
    except (TypeError, ValueError):
        age_days = 0.0
    return 0.5 ** (age_days / 180.0)


def evidence_info(row):
    """展示用：证据数 / 来源类型 / 是否他人问过（不参与排序分）。"""
    source_doc = row.get('source_doc') if isinstance(row.get('source_doc'), dict) else {}
    if source_doc.get('sheet'):
        source = 'sheet'
    elif source_doc:
        source = 'doc'
    elif row.get('source_message_ids') or row.get('evidence_event_ids'):
        source = 'chat'
    else:
        source = 'unknown'
    return {'evidence_count': evidence_count(row), 'source': source,
            'others_asked': bool(row.get('others_asked'))}


def is_structured(row):
    """结构化行（表格）：``source_doc.sheet`` 标记或显式 ``structured``。只按 hash 判重。"""
    if row.get('structured') is True:
        return True
    source_doc = row.get('source_doc')
    return isinstance(source_doc, dict) and bool(source_doc.get('sheet'))


def topic_key(row):
    """近似重复的"同主题"判据：显式 topic_key 优先，否则取 name 的 token 指纹。"""
    explicit = row.get('topic_key')
    if isinstance(explicit, str) and explicit.strip():
        return teach_tokens.normalize(explicit)[:60]
    tokens = sorted(token_set(row.get('name') or ''))
    if tokens:
        return 'topic:' + '|'.join(tokens[:3])
    source_doc = row.get('source_doc') if isinstance(row.get('source_doc'), dict) else {}
    return 'topic:' + str(source_doc.get('token') or row.get('id') or 'unknown')


def block_reason(row, deny_patterns=()):
    """D1-1：返回命中的闸门类别（字符串）或 None。**打分前先跑**。"""
    probe = '\n'.join(str(part) for part in (
        row.get('name') or '', row.get('text') or '', row.get('reason') or '') if part)
    for name, pattern in BLOCK_PATTERNS:
        if pattern.search(probe):
            return name
    for pattern in deny_patterns or ():
        if pattern.search(probe):
            return 'deny:%s' % pattern.pattern
    return None


def _score_parts(row, now_ms):
    text = row.get('text') or ''
    parts = {'exec': round(executability(text), 3),
             'spec': round(specificity(text), 3),
             'rec': round(recency(row.get('created_ms'), now_ms), 3)}
    value = sum(weight * parts[key] for key, weight in WEIGHTS)
    return round(max(0.0, min(1.0, value)), 3), parts


def assign_buckets(rows, *, now_ms=None, deny_patterns=(), known_hashes=(),
                   ks_texts=()):
    """候选分批 → 闸门 → 排序分 → 配额分桶（D1-1..D1-4）。

    顺序固定：blocked（硬闸门，不打分）→ duplicate（同文，默认不显示）→
    near_duplicate（自由文本近似且同 topic_key，进 backlog）→ 打分 → Top-N 推荐。
    结构化行（表格）只按 text_hash 判重，不做 Jaccard 近似。
    """
    rows = list(rows or ())
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    deny_patterns = list(deny_patterns or ())
    # 调用方传进来的可能是**已经算好的 hash**（tools/candidate_score.py），也可能是原文；
    # 以前无条件再哈希一次，于是跨文件去重闸门静默失效（2026-11-30 圆桌 P1-1）。
    known = {_as_hash(value) for value in (known_hashes or ())}
    known.update(text_hash(text) for text in (ks_texts or ()))
    stats = {'scored': 0, 'pending_count': 0, 'quota_n': 0, 'recommended': 0,
             'backlog': 0, 'blocked': 0, 'duplicate': 0, 'near_duplicate': 0}
    if not rows:
        return stats
    stats['pending_count'] = sum(1 for row in rows
                                 if (row.get('status') or 'pending') == 'pending')
    hashes = {}
    tokens = {}
    for index, row in enumerate(rows):
        text = str(row.get('text') or '')
        value = text_hash(text)
        hashes[index] = value
        tokens[index] = token_set(text)
        row.pop('value_score', None)
        row.pop('score_parts', None)
        row.pop('blocked_reason', None)
        row['formula_ver'] = FORMULA_VER
        if (row.get('status') or 'pending') in ('blocked', 'duplicate'):
            # 旧版把闸门结果写进了 status；重算时复位，让它们重新参与（真正的 accepted/rejected
            # 不动）。这样"误判 blocked 的候选"能通过重跑恢复。
            row['status'] = 'pending'
        if (row.get('status') or 'pending') != 'pending':
            # 已 accept/reject 的行不重新分桶：闸门只对**待审候选**生效，
            # 否则历史已上云条目会被改写成 blocked，本地账目就乱了。
            row['bucket'] = row.get('status') or 'accepted'
            row['bucket_reason'] = 'already_' + row['bucket']
            continue
        row['bucket'] = 'backlog'
        row['bucket_reason'] = 'quota'
    # 1) 硬闸门
    for index, row in enumerate(rows):
        if (row.get('status') or 'pending') != 'pending':
            continue
        reason = block_reason(row, deny_patterns)
        if reason:
            # **不改写 status**：status 是审核生命周期（pending/accepted/rejected），
            # 闸门是每轮可复算的派生视图。以前把 status 写成 blocked，下一次运行就不再处理它
            # （只处理 pending），`--deny-candidate-regex` 于是从"一次性 flag"变成永久标记，
            # 误判的 blocked/duplicate 再也回不来（2026-12-01 圆桌 P0）。
            row['blocked_reason'] = reason
            row['bucket'] = 'blocked'
            row['bucket_reason'] = 'gate'
            stats['blocked'] += 1
    # 2) 同文去重（含已知候选/云端/账本）
    seen = set(known)
    for index, row in enumerate(rows):
        if row['bucket'] in ('blocked', 'accepted', 'rejected'):
            continue
        value = hashes[index]
        if value in seen:
            row['bucket'] = 'duplicate'
            row['bucket_reason'] = 'text_hash'
            stats['duplicate'] += 1
            continue
        seen.add(value)
    # 3) 自由文本近似重复（同 topic_key 且 Jaccard>0.6）：后出现者进 backlog
    if not all(is_structured(row) for row in rows):
        for index, row in enumerate(rows):
            if row['bucket'] != 'backlog':
                continue
            if is_structured(row):
                continue
            key = topic_key(row)
            for other in range(index):
                candidate = rows[other]
                if candidate['bucket'] in ('blocked', 'duplicate', 'near_duplicate'):
                    continue
                if topic_key(candidate) != key:
                    continue
                if overlap(tokens[index], tokens[other]) > DUP_OVERLAP:
                    row['bucket'] = 'near_duplicate'
                    row['bucket_reason'] = 'near:' + str(candidate.get('id') or other)
                    stats['near_duplicate'] += 1
                    break
    # 4) 剩余可打分项：S′ = 0.45·exec + 0.35·spec + 0.20·rec
    eligible = []
    for index, row in enumerate(rows):
        if row['bucket'] in ('blocked', 'duplicate', 'near_duplicate', 'accepted', 'rejected'):
            continue
        value, parts = _score_parts(row, now_ms)
        row['value_score'] = value
        row['score_parts'] = parts
        eligible.append(index)
        stats['scored'] += 1
    # 5) 配额 Top-N（推荐），其余 backlog
    pending_count = max(stats['pending_count'], 1)
    quota = min(RECOMMEND_MAX, max(RECOMMEND_MIN, int(math.ceil(RECOMMEND_RATIO * pending_count))))
    stats['quota_n'] = quota
    eligible.sort(key=lambda index: (-rows[index]['value_score'], rows[index].get('name') or ''))
    for rank, index in enumerate(eligible):
        if rank < quota:
            rows[index]['bucket'] = 'recommended'
            rows[index]['bucket_reason'] = 'quota_top'
            stats['recommended'] += 1
        else:
            rows[index]['bucket'] = 'backlog'
            rows[index]['bucket_reason'] = 'quota'
            stats['backlog'] += 1
    stats['backlog'] += stats['near_duplicate']
    return stats


def score_rows(rows, **kwargs):
    """兼容旧名：等价于 :func:`assign_buckets`。"""
    return assign_buckets(rows, **kwargs)


def bucket_of(row):
    bucket = row.get('bucket')
    if bucket:
        return bucket
    if (row.get('status') or '') in ('blocked', 'duplicate'):
        return row.get('status')
    return 'backlog'


def tier_of(score):
    """旧接口（按分数档），新流程请用 :func:`bucket_of`。"""
    if not isinstance(score, (int, float)):
        return '未打分'
    if score >= TIER_RECOMMEND:
        return '推荐'
    if score >= TIER_BACKUP:
        return '备选'
    return '不建议'


def strip_non_body(row):
    """统计/日志用的安全视图：只留 id/name/分数/桶，不带 text。"""
    return {'id': row.get('id'), 'name': row.get('name'),
            'value_score': row.get('value_score'), 'bucket': row.get('bucket')}


def candidate_glob(repo=REPO):
    return Path(repo) / 'var' / 'candidates' / _CANDIDATE_GLOB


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


def score_file(path, *, now_ms=None, deny_patterns=(), known_hashes=(), ks_texts=(),
               persist=True):
    rows = load_rows(path)
    stats = assign_buckets(rows, now_ms=now_ms, deny_patterns=deny_patterns,
                           known_hashes=known_hashes, ks_texts=ks_texts)
    if persist and rows:
        save_rows(path, rows)
    stats['file'] = str(path)
    stats['rows'] = rows
    return stats


def file_paths(repo=REPO, explicit=None):
    if explicit:
        return [Path(explicit).expanduser()]
    root = Path(repo) / 'var' / 'candidates'
    if not root.is_dir():
        return []
    return sorted(root.glob(_CANDIDATE_GLOB))


# ---------------------------------------------------------------------------
# accept 账本（D1-5 / D2）：本地 (source_ref,text_hash)→ks_id，含批次快照用于回滚
# ---------------------------------------------------------------------------

LEDGER_NAME = 'knowledge-ledger.jsonl'


def ledger_path(repo=REPO):
    return Path(repo) / 'var' / LEDGER_NAME


def row_source_ref(row):
    """账本源标识（review 与 import_sheet 共用同一口径）：doc/sheet token 或消息 id。"""
    source_doc = row.get('source_doc') if isinstance(row.get('source_doc'), dict) else None
    if source_doc and isinstance(source_doc.get('token'), str) and source_doc['token']:
        suffix = ':%s' % source_doc['sheet'] if source_doc.get('sheet') else ''
        return 'doc:%s%s' % (source_doc['token'], suffix)
    message_ids = row.get('source_message_ids') or []
    if isinstance(row.get('source_message_id'), str) and row['source_message_id']:
        message_ids = [row['source_message_id']] + list(message_ids)
    message_ids = message_ids or row.get('evidence_event_ids') or []
    if message_ids:
        return 'msg:%s' % message_ids[0]
    return 'row:%s' % (row.get('id') or '')


def ledger_key(row):
    return (row_source_ref(row), text_hash(row.get('text') or ''))


def read_ledger(repo=REPO):
    entries = []
    try:
        text = ledger_path(repo).read_text(encoding='utf-8')
    except OSError:
        return entries
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def append_ledger_tombstone(repo, entry, *, reason='replaced', at_ms=None):
    """给"已经被撤回的账本条目"补一条墓碑。

    为什么必须有（2026-11-30 圆桌 P0）：``import_sheet --replace`` 先撤旧批、再等人工 accept；
    accept 只按 ``(source_ref, text_hash)`` 查账本，命中就"幂等跳过"——于是被撤回的条目永远不会
    重建，云端少数据、本地文件却写着 ``status=accepted, ks_id=<已撤回的 id>``。
    墓碑把"这条 id 已经作废"写成账本的一部分，accept 看到墓碑就去重建。
    """
    path = ledger_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {'source_ref': entry.get('source_ref'),
              'text_hash': entry.get('text_hash'),
              'ks_id': entry.get('ks_id'),
              'revoked_at_ms': int(at_ms if at_ms is not None else time.time() * 1000),
              'name': entry.get('name') or '',
              'reason': str(reason)[:40]}
    with path.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + '\n')
    return record


def append_ledger(repo, row, ks_id, deduped, at_ms=None):
    """记一条 accept 账本；``source_batch`` + 内容快照供 D2 回滚重放。"""
    path = ledger_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    source_doc = row.get('source_doc') if isinstance(row.get('source_doc'), dict) else {}
    record = {'source_ref': row_source_ref(row),
              'text_hash': text_hash(row.get('text') or ''),
              'ks_id': ks_id, 'deduped': bool(deduped),
              'name': row.get('name') or '',
              'source_batch': row.get('source_batch'),
              'at_ms': int(at_ms if at_ms is not None else time.time() * 1000),
              # 回滚快照：撤旧批中途失败时按这些字段重放原条目。
              'snapshot': {'kind': row.get('kind'), 'text': row.get('text'),
                           'name': row.get('name'), 'expose': row.get('expose') or 'know',
                           'confidence': row.get('confidence'),
                           'scope': row.get('scope') or 'company',
                           'source': row.get('source') or (
                               {'kind': 'feishu_doc', 'ref': source_doc.get('token')}
                               if source_doc.get('token') else None)}}
    with path.open('a', encoding='utf-8') as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + '\n')
    try:
        path.chmod(0o600)
    except OSError:
        pass


def accepted_batch_candidates(repo, token, sheet_names=None):
    """从候选文件反推"已 accept 的旧批"（账本启用前的历史数据也能替换）。

    返回 ledger 兼容条目（含 snapshot），按 ks_id 去重。
    """
    seen = set()
    entries = []
    names = set(sheet_names or ())
    for path in file_paths(repo):
        for row in load_rows(path):
            source_doc = row.get('source_doc') if isinstance(row.get('source_doc'), dict) else {}
            if source_doc.get('token') != token:
                continue
            if names and source_doc.get('sheet') not in names:
                continue
            ks_id = row.get('ks_id')
            if not isinstance(ks_id, str) or not ks_id or ks_id in seen:
                continue
            seen.add(ks_id)
            source = {'kind': 'feishu_doc', 'ref': token}
            if isinstance(source_doc.get('url'), str) and source_doc['url'].startswith(('http://', 'https://')):
                source['url'] = source_doc['url']
            entries.append({'ks_id': ks_id, 'name': row.get('name'),
                            'source_ref': row_source_ref(row), 'from': 'candidates',
                            'snapshot': {'kind': row.get('kind'), 'text': row.get('text'),
                                         'name': row.get('name'),
                                         'expose': row.get('expose') or 'know',
                                         'confidence': row.get('confidence'),
                                         'scope': row.get('scope') or 'company',
                                         'source': source}})
    return entries


def batch_entries(repo, batch_id):
    """某个 source_batch 的账本条目（只保留有 ks_id 的）。"""
    if not batch_id:
        return []
    return [entry for entry in read_ledger(repo)
            if entry.get('source_batch') == batch_id and entry.get('ks_id')]


# ---------------------------------------------------------------------------
# 定时增量挖掘（I-06）：水位 / 24h 心跳 / notify / 运行期候选目录
# ---------------------------------------------------------------------------

MINER_INTERVAL_MS = 24 * 3600 * 1000
WATERMARK_KEY = 'miner_watermark_ms'
LAST_RUN_KEY = 'miner_last_run_ms'
#: 增量消费游标：``[acked_at, id]``（ack 顺序，保留浮点秒精度）。旧水位只按
#: created_at 推进，既会把同一条事件重复挖（int 截断），也会漏掉 created_at 旧、
#: ack 晚的事件；游标按 ack 顺序消费，事件只处理一次。
CURSOR_KEY = 'miner_ack_cursor'
#: 最近一次**非 dry-run 增量**的脱敏统计；键集合固定，不含路径/正文/id/错误。
SUMMARY_KEY = 'miner_summary'
DEFAULT_MAX_QUESTIONS = 60
INCREMENTAL_DAYS = 3650


def _count(value):
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _summary_skipped(value):
    """只收 ``{reason: count}``，丢弃任何非计数/非字符串键（摘要绝不带原始数据）。"""
    if not isinstance(value, dict):
        return {}
    skipped = {}
    for name, count in value.items():
        if isinstance(name, str) and name and isinstance(count, int) \
                and not isinstance(count, bool):
            skipped[name] = max(0, count)
    return skipped


def _write_summary(store, at_ms, state, values):
    """写 ``miner_summary``：**只**有这六个键，state 只有 ok/error。"""
    summary = {
        'at_ms': _count(at_ms),
        'state': 'ok' if state == 'ok' else 'error',
        'scanned': _count(values.get('scanned')),
        'eligible_pairs': _count(values.get('eligible_pairs')),
        'candidates': _count(values.get('candidates')),
        'skipped': _summary_skipped(values.get('skipped')),
    }
    store.set_meta(SUMMARY_KEY, summary)
    return summary


def candidates_dir(home):
    return Path(home) / 'var' / 'candidates'


def candidate_files(home):
    root = candidates_dir(home)
    if not root.is_dir():
        return []
    files = [path for path in root.glob('ks-*.jsonl') if path.is_file()]
    files.sort(key=lambda path: (path.stat().st_mtime_ns, path.name), reverse=True)
    return files


def read_candidates(home, *, pending=False, min_score=None):
    """读运行期候选层（给 `knowledge candidates` 用；只输出 name/分数，不回显正文）。"""
    rows = []
    for path in candidate_files(home):
        for row in load_rows(path):
            if pending and (row.get('status') or 'pending') != 'pending':
                continue
            if min_score is not None:
                score = row.get('value_score')
                if not isinstance(score, (int, float)) or score < min_score:
                    continue
            row['_file'] = path.name
            rows.append(row)
    rows.sort(key=lambda row: (-(row.get('value_score') or 0.0), row.get('name') or ''))
    return rows


def _open_store(home):
    from bridge.store import Store
    return Store(Path(home) / 'state.sqlite3')


def should_run(home, *, store=None, now_ms=None, force=False):
    """是否到点（距上次运行满 24h）。``force=True``（--now / --dry-run）忽略节流。"""
    if force:
        return True
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    owned = store is None
    store = store or _open_store(home)
    try:
        last = store.meta(LAST_RUN_KEY)
    finally:
        if owned:
            store.close()
    if not isinstance(last, int) or isinstance(last, bool):
        return True
    return now_ms - last >= MINER_INTERVAL_MS


def mine_incremental(home, *, store=None, now_ms=None, dry_run=False, force=False,
                     max_questions=DEFAULT_MAX_QUESTIONS, include_group=False, before_advance=None, active=None):
    """增量挖一轮：先判 mining 授权，再只消费 ack 游标之后的事件；成功才推进游标。

    - 有游标：只取 ``(acked_at, id)`` 之后的事件，因此 created_at 旧、ack 晚的事件
      不会漏；也不会因为 created_at*1000 被 int 截断而反复重挖最后一条。
    - 没有游标、只有旧 ``miner_watermark_ms``：把旧水位当作 created_at 边界跑首轮
      （迁移不重放历史），成功后落下 ack 游标。
    - ``max_questions`` 截断时只推进到真正消费的事件，overflow 留给下一轮，
      不会被水位永久跳过。
    - 未授权：不扫库、不调模型、不改水位/游标/节流/摘要；返回 ``state=unauthorized``。
    - 失败：保留水位与游标，仅记 LAST_RUN 和脱敏 ``miner_summary``（state=error）。
    返回 ``(stats, candidates)``；``stats['notify']`` 是要发给主人的一句话（可为 None）。
    """
    home = Path(home)
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    stats = {'state': 'skipped', 'dry_run': bool(dry_run), 'home': str(home),
             'watermark_before': None, 'watermark_after': None,
             'cursor_before': None, 'cursor_after': None,
             'scanned': 0, 'eligible_pairs': 0, 'candidates': 0, 'recommend': 0,
             'skipped': {}, 'notify': None, 'error': None}
    if (active and not active()) or not permitted(home, MINING_PURPOSE):
        stats['state'] = 'unauthorized'
        stats['error'] = 'mining 未授权（company.permitted=false）：不扫库、不改水位'
        return stats, []
    owned = store is None
    store = store or _open_store(home)
    db_path = home / 'state.sqlite3'
    try:
        watermark = store.meta(WATERMARK_KEY)
        if not isinstance(watermark, int) or isinstance(watermark, bool):
            watermark = 0
        stats['watermark_before'] = watermark
        cursor = _normalise_cursor(store.meta(CURSOR_KEY))
        # Freeze the legacy boundary before scanning, never after a slow model call.
        migration = None
        if cursor is None and watermark > 0 and db_path.is_file():
            migration = _latest_ack_cursor(db_path) or (now_ms / 1000.0, 0)
        stats['cursor_before'] = list(cursor) if cursor is not None else None
        options = {'days': INCREMENTAL_DAYS, 'max_questions': max_questions,
                   'include_group': include_group, 'repo': home,
                   'now': now_ms / 1000.0}
        if active is not None:
            options['active'] = active
        if cursor is not None:
            options.update({'after': cursor, 'since_ms': None})
        else:
            # 迁移首轮：旧水位是 created_at 边界，必须保留，否则会把历史全部重放。
            options['since_ms'] = watermark
        candidate_stats, candidates = mine(db_path, home, dry_run=dry_run, **options)
        if not isinstance(candidate_stats, dict):
            candidate_stats = {}
        stats['scanned'] = _count(candidate_stats.get('scanned'))
        stats['eligible_pairs'] = _count(candidate_stats.get('eligible_pairs'))
        skipped = candidate_stats.get('skipped')
        stats['skipped'] = skipped if isinstance(skipped, dict) else {}
        if dry_run:
            if candidate_stats.get('error'):
                stats['state'] = candidate_stats.get('state') or 'error'
                stats['error'] = candidate_stats['error']
                return stats, []
            stats['candidates'] = _count(candidate_stats.get('candidates'))
            stats['state'] = 'dry_run'
            return stats, []
        if candidate_stats.get('state') == 'unauthorized':
            # 运行中被撤权：不记 LAST_RUN、不推进游标/水位，授权恢复后立即可补跑。
            stats['state'] = 'unauthorized'
            stats['error'] = candidate_stats.get('error')
            return stats, []
        if candidate_stats.get('error') or candidate_stats.get('state') == 'error':
            store.set_meta(LAST_RUN_KEY, now_ms)  # 失败不推进游标/水位：下轮重挖
            stats['state'] = 'error'
            stats['error'] = candidate_stats.get('error') or '挖掘失败'
            stats['candidates'] = _count(candidate_stats.get('candidates'))
            _write_summary(store, now_ms, 'error', stats)
            return stats, []
        stats['candidates'] = len(candidates)
        recommend = sum(1 for row in candidates
                        if isinstance(row.get('value_score'), (int, float))
                        and row['value_score'] >= 0.7)
        stats['recommend'] = recommend
        if (active and not active()) or not permitted(home, MINING_PURPOSE):
            stats['state'] = 'unauthorized'
            return stats, []
        if before_advance and candidates:
            # Pending items must survive a crash before this batch can be acknowledged.
            before_advance(candidates, stats)
        new_watermark = max(watermark, _count(candidate_stats.get('max_consumed_ms')))
        new_cursor = _normalise_cursor(candidate_stats.get('ack_cursor')) or cursor
        if migration and not candidate_stats.get('truncated'):
            new_cursor = max(migration, new_cursor or migration)
        with store._transaction():
            if new_cursor:
                store.set_meta(CURSOR_KEY, list(new_cursor))
                stats['cursor_after'] = list(new_cursor)
            store.set_meta(WATERMARK_KEY, new_watermark)
            store.set_meta(LAST_RUN_KEY, now_ms)
            _write_summary(store, now_ms, 'ok', stats)
        stats['watermark_after'] = new_watermark
        stats['state'] = 'ok'
        if candidates:
            stats['notify'] = ('本周新增 %d 条候选（推荐 %d 条 ≥0.7），用 '
                               'feishu-bridge knowledge candidates 查看'
                               % (len(candidates), recommend))
        return stats, candidates
    except Exception as error:  # noqa: BLE001 - 定时任务失败不能拖垮 service
        stats['state'] = 'error'
        stats['error'] = '%s: %s' % (type(error).__name__, str(error)[:200])
        if not dry_run:
            try:
                with store._transaction():
                    store.set_meta(LAST_RUN_KEY, now_ms)
                    _write_summary(store, now_ms, 'error', stats)
            except Exception:
                import logging
                logging.error("知识提炼状态写入失败，请核对本机数据库。")
        return stats, []
    finally:
        if owned and store is not None:
            store.close()


def tick(home, *, store=None, notify=None, now=None, background=True, force=False,
         include_group=False, max_questions=DEFAULT_MAX_QUESTIONS, on_candidates=None,
         before_advance=None, active=None):
    """service 心跳入口：到点才跑；默认后台线程，不阻塞心跳。

    ``on_candidates(candidates, stats)`` 给上层把候选送到控制台「待确认」
    （见 ``bridge/knowledge_mining.py``）；回调抛错只记日志，不影响挖掘落盘与水位。
    返回 ``None``（未到点/已在跑）或本轮 stats（``background=False`` 时同步返回）。
    """
    home = Path(home)
    now_ms = int((time.time() if now is None else now) * 1000)
    if (active and not active()) or not permitted(home, MINING_PURPOSE):
        return {'state': 'unauthorized', 'notify': None,
                'error': 'mining 未授权（company.permitted=false）：不触发挖掘'}
    if not should_run(home, store=store, now_ms=now_ms, force=force):
        return None

    def deliver(stats, candidates):
        if stats.get('notify') and notify is not None:
            try:
                notify(stats['notify'])
            except Exception:  # noqa: BLE001 - 通知失败不影响挖掘结果
                pass
        if on_candidates is not None and stats.get('state') == 'ok' and candidates:
            try:
                on_candidates(candidates, stats)
            except Exception:  # noqa: BLE001 - 上报失败不能拖垮 miner/服务；队列由调用方自己留
                import logging
                logging.exception('knowledge miner on_candidates failed')

    if not background:
        stats, candidates = mine_incremental(
            home, store=store, now_ms=now_ms, force=force,
            include_group=include_group, max_questions=max_questions, before_advance=before_advance, active=active)
        deliver(stats, candidates)
        return stats
    import threading
    lock_path = home / 'knowledge-miner.run.lock'

    def worker():
        import fcntl
        try:
            handle = lock_path.open('w')
        except OSError:
            return
        try:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            stats, candidates = mine_incremental(
                home, now_ms=now_ms, force=force,
                include_group=include_group, max_questions=max_questions, before_advance=before_advance, active=active)
            deliver(stats, candidates)
        finally:
            try:
                handle.close()
            except Exception:  # noqa: BLE001
                pass

    thread = threading.Thread(target=worker, name='knowledge-miner', daemon=True)
    thread.start()
    return None
