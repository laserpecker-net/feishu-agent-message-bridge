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
- LLM key 只从环境变量读，不落盘、不打印。
"""

import argparse  # noqa: F401  (CLI 包装层复用 argparse.Namespace)
import json
import math
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

import teach_tokens  # noqa: E402  (仓库根的规范分词/归一化实现)


#: 过滤器（KS-MINING §3 的逐字实现）。命中任一 → 整条 Q&A 丢弃并计数。
HARD_SECRET = re.compile(r'(sk-[A-Za-z0-9]{8,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{12,}|'
                         r'-----BEGIN [A-Z ]*PRIVATE KEY|password\s*[:=]|passwd\s*[:=]|'
                         r'secret\s*[:=]|token\s*[:=]|/secrets?/|\.env\b)')
PII = re.compile(r'(\b1[3-9]\d{9}\b|[\w.+-]+@[\w-]+\.[\w.]+|\b\d{17}[\dXx]\b|\b\d{16,19}\b)')
SENSITIVE_BIZ = re.compile(r'(报价|底价|折扣|成本价|毛利|薪酬|工资|年终奖|客户名单|联系方式|未发布|未上市)')
CONFIDENTIAL = re.compile(r'(机密|保密|不可外传|内部资料)')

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
DEFAULT_BASE_URL_ENV = 'MINER_LLM_BASE'
DEFAULT_KEY_ENV = 'MINER_LLM_KEY'
DEFAULT_MODEL_ENV = 'MINER_LLM_MODEL'
#: 机器级 miner 环境文件（0600）：`KEY=VALUE` 每行一条。为什么要有它：
#: `MINER_LLM_BASE/KEY` 是**凭证**，写进 shell profile 会进 git/历史；写进 systemd 单元又只对
#: 那个进程有效。放一个 0600 文件、由工具自己读，既不用每次手工 export，也不落进任何配置。
MINER_ENV_NAME = 'miner.env'
DEFAULT_TIMEOUT_SECONDS = 120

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


def load_events(db_path, days, now=None, since_ms=None):
    """窗口内的 `done`+已 ack 的 message 事件，按时间倒序。

    ``since_ms``（增量水位）优先于 ``days``：只取 ``created_at*1000 > since_ms`` 的事件，
    窗口只是兜底上限。
    """
    since = (time.time() if now is None else now) - max(1, int(days)) * 86400
    sql = ("""SELECT id, payload, acked_at, created_at FROM events
              WHERE kind='message' AND state='done' AND acked_at IS NOT NULL
                AND acked_at >= ?""")
    params = [since]
    if isinstance(since_ms, int) and since_ms > 0:
        sql += ' AND created_at * 1000 > ?'
        params.append(since_ms)
    sql += ' ORDER BY acked_at DESC, id DESC'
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
                max_questions=None):
    """事件 → `(pairs, skipped, owner_questions)`；过滤/跳过都计数，不静默。

    分类顺序即优先级：先判"是不是主人的提问"，再判"有没有答案"，再判长度/寒暄，
    最后才是机密过滤器（机密命中的是"本来可用"的问答，要单独看见它有多少）。
    """
    skipped = {'no_text': 0, 'group_other': 0, 'sender_not_owner': 0,
               'group_not_allowed': 0, 'no_reply': 0, 'greeting': 0, 'too_short': 0,
               'duplicate': 0}
    for name, _pattern in FILTERS:
        skipped[name] = 0
    pairs = []
    seen_questions = set()
    owner_questions = 0
    for event in events:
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
    if isinstance(max_questions, int) and max_questions > 0:
        pairs = pairs[:max_questions]
    return pairs, skipped, owner_questions


# ---------------------------------------------------------------------------
# LLM 提炼（OpenAI 兼容；key 只从环境变量读，绝不落盘/打印）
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
    return {'model': None, 'temperature': 0,
            'messages': [{'role': 'system', 'content': SYSTEM_PROMPT},
                         {'role': 'user', 'content': user}]}


def miner_env_path(home):
    """机器级 miner 环境文件路径（``<bridge home>/miner.env``）。"""
    return Path(str(home)) / MINER_ENV_NAME


def load_env_file(path, environ=None):
    """读 ``KEY=VALUE`` 文件并注入进程环境（**已有值不覆盖**）。返回注入的键名列表。

    规则（与 ``consumer_runtime`` 的机器级 env 文件同一套纪律）：
    * 每行 ``KEY=VALUE``，``#`` 注释，``export `` 前缀可选；
    * 权限必须是 0600（<> 0600 视为"别人可能读到凭证"，拒绝加载并抛错）；
    * 不覆盖进程里已有的同名变量（显式 export 的优先级更高）；
    * 值里的引号只剥一层，不做变量展开。
    """
    environ = os.environ if environ is None else environ
    path = Path(path)
    if not path.exists():
        return []
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        raise RuntimeError('miner 环境文件权限 %o 太宽（该文件含 LLM 凭证）：请 chmod 600 %s'
                           % (mode, path))
    injected = []
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[len('export '):].strip()
        key, sep, value = line.partition('=')
        key = key.strip()
        if not sep or not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key in environ:
            continue
        environ[key] = value
        injected.append(key)
    return injected


def _llm_env(home=None):
    """LLM 相关环境变量（**唯一入口**）：先加载 ``<home>/miner.env``，再读环境。

    service/定时路径与 CLI 共用这一处，凭证来源只有一个（以前只有 CLI 一处会加载
    miner.env，service 里跑挖掘读不到）。
    """
    if home:
        try:
            load_env_file(miner_env_path(home))
        except RuntimeError:
            pass          # 权限不对：调用方拿不到凭证会报明确错，这里不吞掉用户命令
    return {'base': os.environ.get(DEFAULT_BASE_URL_ENV),
            'key': os.environ.get(DEFAULT_KEY_ENV),
            'model': os.environ.get(DEFAULT_MODEL_ENV)}


def _llm_env_tuple(home=None):
    """`_llm_env` 的三元组形态（base, key, model）；供旧调用点使用。"""
    env = _llm_env(home)
    return env['base'], env['key'], env['model']


def call_llm_messages(base_url, api_key, model, messages, timeout=DEFAULT_TIMEOUT_SECONDS):
    """发一次 OpenAI 兼容 chat/completions，返回模型输出的 JSON 数组（失败抛 RuntimeError）。

    唯一发网络的地方：挖闲聊（Q&A）与导入文档（chunk）都走它，key/错误处理只有这一份。
    key 只在 Authorization 头里出现；异常信息不回显它，也不回显请求体。
    """
    body = {'model': model, 'temperature': 0, 'messages': messages}
    url = base_url.rstrip('/') + '/chat/completions'
    request = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json; charset=utf-8',
                 'Authorization': 'Bearer ' + api_key})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as error:
        raise RuntimeError('LLM HTTP %s' % error.code) from None
    except (OSError, ValueError) as error:
        raise RuntimeError('LLM 调用失败：%s: %s' % (type(error).__name__, str(error)[:120]))
    try:
        content = payload['choices'][0]['message']['content']
    except (KeyError, IndexError, TypeError):
        raise RuntimeError('LLM 响应结构不符合 OpenAI chat/completions') from None
    return parse_candidates_json(content)


def call_llm(base_url, api_key, model, pairs, timeout=DEFAULT_TIMEOUT_SECONDS):
    """Q&A 批次 → 候选列表（挖闲聊专用；文档导入用 :func:`call_llm_messages`）。"""
    body = build_request(pairs)
    return call_llm_messages(base_url, api_key, model or body.get('model') or 'default',
                             body['messages'], timeout=timeout)


def parse_candidates_json(content):
    """从模型输出里取 JSON 数组；容忍 ```json 围栏与前后废话，取不到就返回 []。"""
    if not isinstance(content, str):
        return []
    text = content.strip()
    if text.startswith('```'):
        text = text.split('```')[1] if text.count('```') >= 2 else text.strip('`')
        if text.lstrip().startswith('json'):
            text = text.lstrip()[4:]
    start, end = text.find('['), text.rfind(']')
    if start < 0 or end <= start:
        return []
    try:
        value = json.loads(text[start:end + 1])
    except ValueError:
        return []
    return value if isinstance(value, list) else []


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


def _write_candidates(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    # 写前把旧文件读出来做合并（见 `_merge_candidate_status`）；坏文件就当没有。
    try:
        old_rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()
                    if line.strip()]
    except (OSError, ValueError):
        old_rows = []
    rows = _merge_candidate_status(rows, old_rows)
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
         dry_run=False, base_url=None, model=None, api_key=None, repo=REPO, now=None,
         since_ms=None):
    """核心流程：事件 → pairs → （非 dry-run 时）LLM → 候选。返回 ``(stats, candidates)``。

    ``dry_run=True`` 时**不调模型、不写文件**，只把"能挖出多少"的统计算出来；
    这条路径也就是验收用的 `--dry-run --days 30`。
    """
    owner = load_owner(home)
    events = load_events(db_path, days, now=now, since_ms=since_ms)
    stats = {'dry_run': bool(dry_run), 'days': int(days), 'db': str(db_path),
             'since_ms': since_ms,
             'max_event_ms': max((int(event['created_at'] * 1000) for event in events),
                                 default=0),
             'owner_known': bool(owner), 'scanned': 0, 'owner_questions': 0,
             'skipped': {}, 'eligible_pairs': 0, 'batches': 0, 'llm_calls': 0,
             'raw_candidates': 0, 'dropped_candidates': {'invalid': 0, 'filtered': 0,
                                                         'duplicate': 0, 'over_limit': 0},
             'candidates': 0, 'output': None, 'model': model, 'include_group': bool(include_group)}
    if not owner:
        stats['error'] = 'config.json 里没有 target_open_id：不知道"主人"是谁，拒绝挖矿'
        return stats, []
    # 必须带 since_ms：以前这里重新 `load_events(...)` 时丢掉了水位参数，
    # 增量水位推进了但扫描范围没变 → 每轮全窗重挖、重复候选全靠下游去重兜底
    # （2026-12-01 圆桌 A2）。
    events = load_events(db_path, days, now=now, since_ms=since_ms)
    stats['scanned'] = len(events)
    answers = resolve_answers(db_path, [((event['payload'].get('reply') or {}).get('uuid')
                                        if isinstance(event['payload'].get('reply'), dict) else None)
                                       for event in events])
    pairs, skipped, owner_questions = build_pairs(
        events, answers, owner, days=days, include_group=include_group,
        max_questions=max_questions)
    stats['skipped'] = skipped
    stats['owner_questions'] = owner_questions
    stats['eligible_pairs'] = len(pairs)
    stats['batches'] = (len(pairs) + MAX_QUESTIONS_PER_CALL - 1) // MAX_QUESTIONS_PER_CALL
    if dry_run or not pairs:
        return stats, []
    key = api_key if api_key is not None else os.environ.get(DEFAULT_KEY_ENV)
    if not key:
        stats['error'] = ('没有 LLM key：请设置环境变量 %s（或用 --api-key-env 指定变量名）；'
                          '只做统计请加 --dry-run' % DEFAULT_KEY_ENV)
        return stats, []
    day = time.strftime('%Y%m%d')
    candidates = []
    seen_texts = set()
    for start in range(0, len(pairs), MAX_QUESTIONS_PER_CALL):
        batch = pairs[start:start + MAX_QUESTIONS_PER_CALL]
        allowed = {pair['event_id'] for pair in batch}
        stats['llm_calls'] += 1
        try:
            raw_items = call_llm(base_url, key, model or 'default', batch)
        except RuntimeError as error:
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
                'model': model,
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
        _write_candidates(output, candidates)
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
NO_KEY_NOTIFIED_KEY = 'miner_no_key_notified'
DEFAULT_MAX_QUESTIONS = 60
INCREMENTAL_DAYS = 3650
NO_KEY_NOTICE = ('未配置模型（MINER_LLM_*），自动挖掘暂停；'
                 '配置后可用 feishu-bridge knowledge mine 手动补跑。')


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
                     max_questions=DEFAULT_MAX_QUESTIONS, include_group=False,
                     base_url=None, model=None, api_key=None):
    """增量挖一轮：只扫水位之后的事件；成功才推进水位；失败不推进。

    返回 ``(stats, candidates)``；``stats['notify']`` 是要发给主人的一句话（可为 None）。
    """
    home = Path(home)
    now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    stats = {'state': 'skipped', 'dry_run': bool(dry_run), 'home': str(home),
             'watermark_before': None, 'watermark_after': None, 'scanned': 0,
             'eligible_pairs': 0, 'candidates': 0, 'recommend': 0, 'notify': None,
             'error': None}
    owned = store is None
    store = store or _open_store(home)
    db_path = home / 'state.sqlite3'
    try:
        watermark = store.meta(WATERMARK_KEY)
        if not isinstance(watermark, int) or isinstance(watermark, bool):
            watermark = 0
        stats['watermark_before'] = watermark
        env_base, env_key, env_model = _llm_env_tuple(home)
        base_url = base_url if base_url is not None else env_base
        api_key = api_key if api_key is not None else env_key
        model = model if model is not None else env_model
        if not base_url or not api_key:
            # 未配置模型：不扫不写不改水位；notify 只发一次（直到配置成功跑过一次）。
            already = store.meta(NO_KEY_NOTIFIED_KEY)
            if not already:
                store.set_meta(NO_KEY_NOTIFIED_KEY, True)
                stats['notify'] = NO_KEY_NOTICE
            if not dry_run:
                store.set_meta(LAST_RUN_KEY, now_ms)  # 节流：24h 内不重复尝试
            stats['state'] = 'no_key'
            return stats, []
        if dry_run:
            candidate_stats, _candidates = mine(
                db_path, home, days=INCREMENTAL_DAYS, max_questions=max_questions,
                include_group=include_group,
                dry_run=True, base_url=base_url, model=model, api_key=api_key,
                repo=home, now=now_ms / 1000.0, since_ms=watermark)
            stats.update({key: candidate_stats.get(key) for key in
                          ('scanned', 'eligible_pairs', 'candidates')})
            stats['state'] = 'dry_run'
            return stats, []
        candidate_stats, candidates = mine(
            db_path, home, days=INCREMENTAL_DAYS, max_questions=max_questions,
            include_group=include_group,
            dry_run=False, base_url=base_url, model=model, api_key=api_key,
            repo=home, now=now_ms / 1000.0, since_ms=watermark)
        if candidate_stats.get('error'):
            store.set_meta(LAST_RUN_KEY, now_ms)  # 失败不推进水位：下轮重挖
            stats['state'] = 'error'
            stats['error'] = candidate_stats['error']
            return stats, []
        stats.update({key: candidate_stats.get(key) for key in
                      ('scanned', 'eligible_pairs')})
        stats['candidates'] = len(candidates)
        recommend = sum(1 for row in candidates
                        if isinstance(row.get('value_score'), (int, float))
                        and row['value_score'] >= 0.7)
        stats['recommend'] = recommend
        max_event_ms = candidate_stats.get('max_event_ms') or 0
        new_watermark = max(watermark, int(max_event_ms))
        store.set_meta(WATERMARK_KEY, new_watermark)
        store.set_meta(LAST_RUN_KEY, now_ms)
        if store.meta(NO_KEY_NOTIFIED_KEY):
            store.set_meta(NO_KEY_NOTIFIED_KEY, False)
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
                store.set_meta(LAST_RUN_KEY, now_ms)
            except Exception:  # noqa: BLE001
                pass
        return stats, []
    finally:
        if owned:
            store.close()


def tick(home, *, store=None, notify=None, now=None, background=True, force=False,
         include_group=False, max_questions=DEFAULT_MAX_QUESTIONS, on_candidates=None):
    """service 心跳入口：到点才跑；默认后台线程，不阻塞心跳。

    ``on_candidates(candidates, stats)`` 给上层把候选送到控制台「待确认」
    （见 ``bridge/knowledge_mining.py``）；回调抛错只记日志，不影响挖掘落盘与水位。
    返回 ``None``（未到点/已在跑）或本轮 stats（``background=False`` 时同步返回）。
    """
    home = Path(home)
    now_ms = int((time.time() if now is None else now) * 1000)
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
            include_group=include_group, max_questions=max_questions)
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
                include_group=include_group, max_questions=max_questions)
            deliver(stats, candidates)
        finally:
            try:
                handle.close()
            except Exception:  # noqa: BLE001
                pass

    thread = threading.Thread(target=worker, name='knowledge-miner', daemon=True)
    thread.start()
    return None
