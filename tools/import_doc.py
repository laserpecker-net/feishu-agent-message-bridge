#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书文档 → 候选教材（C-01；KS-MINING §8 的"真业务知识"入口）。**只读文档，不写 KS。**

为什么不挖闲聊了：主人 2026-11-27 明确"要成果（复用/复利/共享），低价值上传没意义"。
真实业务知识在飞书文档里，所以入口换成"指定一篇文档 → 分块 → 提炼候选 → 人审 accept"。

四条纪律（与 tools/mine_teachings.py 一致）：

1. **只读**文档（`lark-cli docs +fetch`，read 风险级），不写文档、不写 KS；
2. **文档级预过滤**：整篇命中密钥/PII/敏感业务/机密 → 直接拒绝导入，**不回显任何正文**；
3. 分块 ~1200 字、重叠 100 字，每块再过一遍同样的过滤器（纵深防御），候选层还会第三次扫；
4. 产出只到 `var/candidates/ks-doc-<slug>-<date>.jsonl`；写 KS 只能走
   `tools/review_candidates.py accept`（人审，复用 `bridge/shared_teach.share_teaching`）。

输出纪律：统计里只有计数/长度/ref，**没有正文**；错误信息也不带正文。
"""

import argparse
import json
import os
import re
import subprocess
import sys
import unicodedata
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import teach_tokens  # noqa: E402
from bridge import host  # noqa: E402
from tools import mine_teachings as miner  # noqa: E402

#: 分块参数（KS-MINING §8 / 任务 C-01）。
DEFAULT_CHUNK_CHARS = 1200
DEFAULT_OVERLAP_CHARS = 100
#: 太短的块（标题、空段、一句话表格单元格）不送模型：只会产出噪音。
MIN_CHUNK_CHARS = 80
#: 一篇文档最多送多少块给模型（防一篇 10 万字 SOP 烧掉预算；可用 --max-chunks 调）。
DEFAULT_MAX_CHUNKS = 40
#: 只允许这些 kind；`principle/style` 仅在 --allow-rules 时允许（文档明确写"规则/口径"）。
BASE_KINDS = ('fact', 'pointer', 'lesson')
RULE_KINDS = ('principle', 'style')
SLUG_MAX = 24

DOC_SYSTEM_PROMPT = (
    '你是"团队共享教材"的提炼器。输入是公司飞书文档的一个片段（markdown 纯文本）。'
    '请从片段中提炼**可复用、可独立理解**的知识条目，供同事在做同类工作时直接参考。\n'
    '硬要求：\n'
    '1. 只输出 JSON 数组，不要解释、不要 markdown 围栏；没有可提炼的就输出 []。'
    '宁可 0 条，绝不编造；拿不准就给低 confidence。\n'
    '2. 每个元素字段：name（1~16 字短名）、text（8~500 字、可独立理解的陈述；'
    '不要写"本文档/上面说的/详见下文"）、kind、expose（默认 know；只有明确是对外话术/'
    '公开口径才 say）、confidence（0~1）、evidence_refs（必须等于输入片段给出的 ref）、'
    'reason（一句话）。\n'
    '3. 只提炼**事实性/流程性**知识：具体参数、流程步骤、判定标准、踩坑教训、资料位置。'
    '不要复述目录、寒暄、示例占位符。\n'
    '4. 绝不输出：密钥/token/密码、手机号/邮箱/身份证/银行卡、报价/底价/折扣/成本/薪酬、'
    '客户名单与联系方式、未发布产品、他人个人信息。命中就整条不要。\n'
    '5. 一次最多 %d 条候选。' % miner.MAX_CANDIDATES_PER_CALL
)

_TAG = re.compile(r'<[^>]{1,200}>')
_HEADING = re.compile(r'^#{1,6}\s+')
_SLUG_UNSAFE = re.compile(r'[^a-z0-9._-]+')


# ---------------------------------------------------------------------------
# PII 打码（KS-INGEST §4.2.1）：只清"散落的联系方式/账号"，**密钥绝不打码**
# ---------------------------------------------------------------------------

#: 只替换这些；密钥/token/密码/私钥不在此表 → 文档级 hard_secret 仍整篇拒绝。
REDACT_PLACEHOLDERS = {
    'email': '<email>',
    'phone': '<phone>',
    'id': '<id>',
    'card': '<card>',
    'ou': '<open_id>',
    'oc': '<chat_id>',
    'cli': '<app_id>',
    'om': '<message_id>',
}
#: 顺序有讲究：身份证(18) 在卡号(16–19) 前，避免 18 位身份证被当卡号；
#: 飞书 ID 用"非单词字符边界"（中文相邻时 \\b 不成立）。
REDACT_PATTERN = re.compile(
    r'(?P<email>[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})'
    r'|(?P<id>(?<!\d)\d{17}[\dXx](?!\d))'
    r'|(?P<card>(?<!\d)\d{16,19}(?!\d))'
    r'|(?P<phone>(?<!\d)1[3-9]\d{9}(?!\d))'
    r'|(?P<ou>(?<![A-Za-z0-9_])ou_[A-Za-z0-9]{8,64}(?![A-Za-z0-9_]))'
    r'|(?P<oc>(?<![A-Za-z0-9_])oc_[A-Za-z0-9]+(?![A-Za-z0-9_]))'
    r'|(?P<cli>(?<![A-Za-z0-9_])cli_[A-Za-z0-9]+(?![A-Za-z0-9_]))'
    r'|(?P<om>(?<![A-Za-z0-9_])om_[A-Za-z0-9]+(?![A-Za-z0-9_]))'
)
#: 统计键：飞书四类 ID 合并成 feishu_id 一个计数（§4.2.1）。
REDACT_KEYS = ('email', 'phone', 'id', 'card', 'feishu_id')


def redact_text(text):
    """返回 ``(打码后文本, 计数)``。URL 本身保留，URL 里的 ID 同样会被替换。"""
    counts = {key: 0 for key in REDACT_KEYS}
    if not isinstance(text, str) or not text:
        return (text if isinstance(text, str) else ''), counts

    def replace(match):
        kind = match.lastgroup
        if kind in ('ou', 'oc', 'cli', 'om'):
            counts['feishu_id'] += 1
        else:
            counts[kind] += 1
        return REDACT_PLACEHOLDERS[kind]

    # 用 NFKC 而不是 teach_tokens.normalize：后者会截断到 500 字，块有 1200 字。
    normalized = unicodedata.normalize('NFKC', text)
    return REDACT_PATTERN.sub(replace, normalized), counts


class DocError(Exception):
    """抓取/解析文档失败（只带命令与原因，不带正文）。"""


# ---------------------------------------------------------------------------
# 抓取（lark-cli）
# ---------------------------------------------------------------------------


def parse_doc_arg(value):
    """``--doc`` → ``(doc_arg, host, token_hint)``。支持 /docx/、/wiki/ 与裸 token。"""
    raw = (value or '').strip()
    if not raw:
        raise DocError('--doc 不能为空：要飞书文档 URL 或 token')
    match = re.search(r'https?://([^/\s]+)/(?:docx|wiki)/([A-Za-z0-9]+)', raw)
    if match:
        return raw, match.group(1), match.group(2)
    return raw, None, raw


def _markdown_to_text(content):
    """markdown → 纯文本：去 XML/HTML 残片、去图片/链接目标、压空行（保留段落分隔）。"""
    text = _TAG.sub(' ', content)
    text = re.sub(r'!\[[^\]]*\]\([^)]*\)', ' ', text)          # 图片
    text = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', text)       # 链接保留文字
    lines = []
    for line in text.splitlines():
        line = _HEADING.sub('', line).strip()
        line = re.sub(r'^[-*+]\s+', '- ', line)
        lines.append(line)
    text = '\n'.join(lines)
    text = re.sub(r'\n{3,}', '\n\n', text)
    return text.strip()


def split_heading_blocks(content):
    """markdown → ``[{'heading': '上级 / 当前', 'body': '段落文本'}]``。

    为什么要保留节结构：``--exclude-heading`` 要按"最近的上层标题"丢整节（佣金/权重那几节
    在原文里是标题下的表格/条目，靠 chunk 字面量是抓不干净的）。
    """
    blocks = []
    stack = []
    body_lines = []

    def flush():
        if not body_lines:
            return
        body = _markdown_to_text('\n'.join(body_lines))
        if body:
            blocks.append({'heading': ' / '.join(part for part in stack if part), 'body': body})
        del body_lines[:]

    for raw in str(content or '').splitlines():
        match = re.match(r'^(#{1,6})\s+(.*)$', raw)
        if match:
            flush()
            level = len(match.group(1))
            heading = teach_tokens.normalize(match.group(2))[:80]
            stack = stack[:level - 1]
            while len(stack) < level - 1:
                stack.append('')
            stack.append(heading)
            continue
        body_lines.append(raw)
    flush()
    return blocks


def _title_from_text(text):
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line[:60]
    return ''


def fetch_doc(doc, *, lark_binary=None, timeout=180):
    """``lark-cli docs +fetch --detail simple --doc-format markdown``；失败回退 ``--as user``。

    返回 ``{'token','title','text','blocks','identity'}``。**任何分支都不打印正文**：
    失败只报"第几次尝试、退出码/原因"。
    """
    binary = lark_binary or os.environ.get('LARK_CLI') or 'lark-cli'
    attempts = []
    for identity in (None, 'user'):
        argv = [binary, 'docs', '+fetch', '--doc', doc, '--detail', 'simple',
                '--doc-format', 'markdown']
        if identity:
            argv += ['--as', identity]
        try:
            done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        except OSError as error:
            raise DocError('调不起 lark-cli（%s）：%s' % (binary, error)) from None
        except subprocess.TimeoutExpired:
            attempts.append('%s:timeout' % (identity or 'default'))
            continue
        if done.returncode != 0:
            attempts.append('%s:rc=%s' % (identity or 'default', done.returncode))
            continue
        try:
            payload = json.loads(done.stdout)
        except ValueError:
            attempts.append('%s:bad-json' % (identity or 'default'))
            continue
        if not isinstance(payload, dict) or payload.get('ok') is False:
            attempts.append('%s:not-ok' % (identity or 'default'))
            continue
        document = (payload.get('data') or {}).get('document') or {}
        content = document.get('content')
        if not isinstance(content, str) or not content.strip():
            attempts.append('%s:empty' % (identity or 'default'))
            continue
        text = _markdown_to_text(content)
        if not text:
            attempts.append('%s:empty-text' % (identity or 'default'))
            continue
        token = document.get('document_id')
        token = token if isinstance(token, str) and token else None
        title = document.get('title') if isinstance(document.get('title'), str) else ''
        return {'token': token, 'title': title or _title_from_text(text), 'text': text,
                'blocks': split_heading_blocks(content),
                'identity': payload.get('identity') or identity or 'default'}
    raise DocError('取文档失败（先确认 `lark-cli auth login` 已登录、且你有该文档读权限）：%s'
                   % '；'.join(attempts or ['no-output']))


# ---------------------------------------------------------------------------
# 分块与过滤
# ---------------------------------------------------------------------------


def chunk_text(text, size=DEFAULT_CHUNK_CHARS, overlap=DEFAULT_OVERLAP_CHARS):
    """按段落/句子边界切块，块间重叠 ``overlap`` 字。返回 ``[(index, chunk_text)]``。

    切点优先段落（空行）> 换行 > 句号/分号；都不满足才硬切。块大小近似 ``size``，
    因为"一句话被劈成两半"会让提炼出的条目缺主语。
    """
    if not isinstance(text, str) or not text:
        return []
    size = max(200, int(size))
    overlap = max(0, min(int(overlap), size // 2))
    chunks = []
    start = 0
    length = len(text)
    while start < length:
        end = min(length, start + size)
        if end < length:
            window = text[start:end]
            cut = max(window.rfind('\n\n'), window.rfind('\n'),
                      window.rfind('。'), window.rfind('；'), window.rfind('. '))
            if cut >= size * 0.6:
                end = start + cut + 1
        chunk = text[start:end].strip()
        if chunk:
            chunks.append((len(chunks), chunk))
        if end >= length:
            break
        start = max(end - overlap, start + 1)
    return chunks


def chunk_document(fetched, *, chunk_chars=DEFAULT_CHUNK_CHARS,
                   overlap_chars=DEFAULT_OVERLAP_CHARS):
    """文档 → ``[{'index','heading','text'}]``。有节结构就按节分块，没有就整篇切。

    每块带 ``heading``：既供 ``--exclude-heading`` 判整节，也放进 prompt 给模型上下文。
    """
    blocks = fetched.get('blocks') if isinstance(fetched, dict) else None
    raw = []
    if blocks:
        for block in blocks:
            heading = str(block.get('heading') or '')
            for _index, text in chunk_text(block.get('body') or '', size=chunk_chars,
                                           overlap=overlap_chars):
                raw.append({'heading': heading, 'text': text})
    else:
        text = fetched.get('text') if isinstance(fetched, dict) else ''
        raw = [{'heading': '', 'text': chunk}
               for _index, chunk in chunk_text(text or '', size=chunk_chars,
                                               overlap=overlap_chars)]
    return [{'index': index, 'heading': item['heading'], 'text': item['text']}
            for index, item in enumerate(raw)]


def _normalize_chunk(chunk):
    """兼容 ``(index, text)`` 元组与 dict 两种输入（老测试用元组）。"""
    if isinstance(chunk, dict):
        return {'index': chunk.get('index', 0), 'heading': str(chunk.get('heading') or ''),
                'text': str(chunk.get('text') or '')}
    index, text = chunk
    return {'index': index, 'heading': '', 'text': str(text or '')}


def _hits_without_biz(text):
    """除 ``sensitive_biz`` 外的硬拦截（密钥/PII/机密）。"""
    return [name for name, pattern in miner.FILTERS if name != 'sensitive_biz' and pattern.search(text)]


def eligible_chunks(chunks, allow_biz=False):
    """逐块过过滤器 + 最短长度。返回 ``(kept, dropped, warnings)``。

    ``allow_biz=True``：``sensitive_biz``（毛利/成本/薪酬…）不再丢块，只累计到 warnings；
    密钥/隐私/机密仍然硬拦截（这是命令里唯一不能用开关放宽的三类）。
    """
    dropped = {'too_short': 0}
    for name, _pattern in miner.FILTERS:
        dropped[name] = 0
    warnings = {'sensitive_biz': 0}
    kept = []
    for chunk in chunks:
        item = _normalize_chunk(chunk)
        text = item['text']
        if len(text) < MIN_CHUNK_CHARS:
            dropped['too_short'] += 1
            continue
        hard = _hits_without_biz(text)
        biz = bool(miner.SENSITIVE_BIZ.search(text))
        if hard:
            for name in hard:
                dropped[name] += 1
            continue
        if biz:
            if not allow_biz:
                dropped['sensitive_biz'] += 1
                continue
            warnings['sensitive_biz'] += 1
        kept.append(item)
    return kept, dropped, warnings


def exclude_chunks_by_heading(chunks, patterns):
    """按 heading 正则整节丢弃；返回 ``(kept, excluded_count)``。"""
    if not patterns:
        return list(chunks), 0
    compiled = [re.compile(pattern) for pattern in patterns]
    kept = []
    excluded = 0
    for chunk in chunks:
        item = _normalize_chunk(chunk)
        if any(pattern.search(item['heading'] or '') for pattern in compiled):
            excluded += 1
            continue
        kept.append(item)
    return kept, excluded


# ---------------------------------------------------------------------------
# 提炼与候选
# ---------------------------------------------------------------------------


def build_chunk_messages(title, token, index, chunk, allow_rules=False, heading=''):
    """一个块 → 一条 chat/completions 的 messages。ref 显式给出，模型必须原样回填。"""
    ref = '%s#%d' % (token, index)
    kinds = 'fact/pointer/lesson' + ('/principle/style（片段里明确写的是规则/口径时）'
                                     if allow_rules else '（不允许 principle/style）')
    system = DOC_SYSTEM_PROMPT.replace(
        'kind、expose', 'kind（这里只允许 %s）、expose' % kinds)
    # ref 单独占一行：它是模型要原样回填的凭据，夹在正文句子里容易被读成"带标点的一串"。
    prefix = ('章节：%s\n' % heading) if heading else ''
    user = ('文档《%s》片段 ref=%s\n%s---\n%s\n---\n'
            '请只输出 JSON 数组；每个元素的 evidence_refs 必须等于 ["%s"]。'
            % (title or token, ref, prefix, chunk, ref))
    return [{'role': 'system', 'content': system}, {'role': 'user', 'content': user}]


def clean_candidate(raw, allowed_refs, allow_rules=False, allow_biz=False):
    """单条模型输出 → 候选 dict（坏条返回 None）。约束与挖闲聊一致，只多一个 evidence_refs。"""
    if not isinstance(raw, dict):
        return None
    name = teach_tokens.normalize(raw.get('name')) if isinstance(raw.get('name'), str) else ''
    text = teach_tokens.normalize(raw.get('text')) if isinstance(raw.get('text'), str) else ''
    if not name or len(name) > miner.NAME_MAX:
        return None
    if not text or len(text) < miner.TEXT_MIN or len(text) > miner.TEXT_MAX:
        return None
    allowed_kinds = BASE_KINDS + (RULE_KINDS if allow_rules else ())
    kind = raw.get('kind')
    if kind not in allowed_kinds:
        return None
    expose = raw.get('expose')
    expose = expose if expose in ('say', 'know') else miner.DEFAULT_EXPOSE
    confidence = raw.get('confidence')
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        confidence = 0.5
    confidence = max(0.0, min(1.0, float(confidence)))
    refs = raw.get('evidence_refs')
    refs = [item for item in refs if isinstance(item, str) and item in allowed_refs] \
        if isinstance(refs, list) else []
    if not refs:
        return None
    # 候选层第三遍：模型可能把敏感内容写进了提炼结果。
    # allow_biz 只放行 sensitive_biz（业务词），密钥/隐私/机密永远硬拦截。
    if _hits_without_biz(name + '\n' + text):
        return None
    if not allow_biz and miner.SENSITIVE_BIZ.search(name + '\n' + text):
        return None
    reason = raw.get('reason') if isinstance(raw.get('reason'), str) else ''
    return {'name': name, 'text': text, 'kind': kind, 'expose': expose,
            'confidence': confidence, 'evidence_refs': refs, 'reason': reason[:200]}


def _slug(title, token):
    base = (title or '').strip().lower()
    slug = _SLUG_UNSAFE.sub('-', base).strip('-')
    if not slug:
        slug = re.sub(r'[^A-Za-z0-9]', '', token or '')[:12].lower() or 'doc'
    return slug[:SLUG_MAX].strip('-') or 'doc'


def doc_url(host_name, token, kind_hint='docx'):
    if not host_name or not token:
        return None
    return 'https://%s/%s/%s' % (host_name, kind_hint, token)


def output_path(repo, title, token, day=None):
    day = day or time.strftime('%Y%m%d')
    return Path(repo) / 'var' / 'candidates' / ('ks-doc-%s-%s.jsonl'
                                                % (_slug(title, token), day))


# ---------------------------------------------------------------------------
# 核心流程
# ---------------------------------------------------------------------------


def import_doc(doc, *, home=None, dry_run=False, allow_rules=False, allow_biz=False,
               redact_pii=False, deny_candidate_patterns=(), exclude_heading_patterns=(),
               max_chunks=DEFAULT_MAX_CHUNKS, chunk_chars=DEFAULT_CHUNK_CHARS,
               overlap_chars=DEFAULT_OVERLAP_CHARS, base_url=None, model=None,
               api_key=None, host_name=None, lark_binary=None, repo=REPO, now=None):
    """文档 → 候选。返回 ``(stats, candidates)``；``dry_run`` 不调模型、不写文件。

    三个"粒度开关"（C-03）：
    - ``allow_biz``：``sensitive_biz``（毛利/成本/薪酬…）从"拒绝"降为"警告计数"；
      ``hard_secret``/``pii``/``confidential`` **永远拒绝**——没有开关能关掉它们；
    - ``deny_candidate_patterns``：候选层正则否定（如 ``佣金|计佣|权重|金额|谈判``），
      命中即丢并计入 ``dropped_candidates.denied``；
    - ``exclude_heading_patterns``：按最近的上层标题整节丢弃（备用）。

    统计里只有计数/长度/ref，**没有正文**——这是"不回显正文"的落点。
    """
    day = time.strftime('%Y%m%d')
    stats = {'dry_run': bool(dry_run), 'doc_arg': doc, 'doc_token': None, 'title': None,
             'identity': None, 'chars': 0, 'chunks': 0, 'eligible_chunks': 0,
             'dropped_chunks': {}, 'excluded_heading_chunks': 0,
             'warnings': {}, 'batches': 0, 'llm_calls': 0, 'raw_candidates': 0,
             'dropped_candidates': {'invalid': 0, 'filtered': 0, 'duplicate': 0, 'denied': 0},
             'candidates': 0, 'output': None, 'model': model,
             'allow_rules': bool(allow_rules), 'allow_biz': bool(allow_biz),
             'redact_pii': bool(redact_pii),
             'deny_patterns': len(list(deny_candidate_patterns or ())),
             'exclude_heading_patterns': len(list(exclude_heading_patterns or ()))}
    try:
        deny_patterns = [re.compile(pattern) for pattern in (deny_candidate_patterns or ())]
        heading_patterns = [re.compile(pattern) for pattern in (exclude_heading_patterns or ())]
    except re.error as error:
        stats['error'] = '正则不合法：%s' % error
        return stats, []
    try:
        doc_arg, url_host, token_hint = parse_doc_arg(doc)
    except DocError as error:
        stats['error'] = str(error)
        return stats, []
    try:
        fetched = fetch_doc(doc_arg, lark_binary=lark_binary)
    except DocError as error:
        stats['error'] = str(error)
        return stats, []
    token = fetched.get('token') or token_hint
    title = fetched.get('title') or token
    text = fetched.get('text') or ''
    stats.update({'doc_token': token, 'title': title, 'identity': fetched.get('identity'),
                  'chars': len(text)})
    chunks = chunk_document(fetched, chunk_chars=chunk_chars, overlap_chars=overlap_chars)
    stats['chunks'] = len(chunks)
    # 先按标题整节排除（如"账号/权限/联系人/合作方"），再做文档级过滤——
    # 否则整篇会被敏感节里的 PII 一票否决，把可共享的正文一起丢掉。
    chunks, excluded = exclude_chunks_by_heading(chunks, exclude_heading_patterns)
    stats['excluded_heading_chunks'] = excluded
    if redact_pii:
        # §4.2.1 顺序：分块 → 标题整节排除 → **PII 打码** → 文档级过滤 → 分块过滤。
        totals = {key: 0 for key in REDACT_KEYS}
        for item in chunks:
            item['text'], counts = redact_text(item['text'])
            item['heading'], heading_counts = redact_text(item['heading'])
            for key in REDACT_KEYS:
                totals[key] += counts[key] + heading_counts[key]
        stats['redacted'] = totals
    retained_text = '\n'.join(item['text'] for item in chunks)
    doc_hits = miner.filter_hits(title + '\n' + retained_text)
    if doc_hits:
        hard = [name for name in doc_hits if name != 'sensitive_biz']
        if hard or not allow_biz:
            # 文档级拒绝：整篇不进候选；只报命中了哪几类，不回显命中内容。
            stats['rejected'] = {'filters': doc_hits, 'chars': len(retained_text)}
            return stats, []
        # --allow-biz：业务词从"拒绝"降为"警告计数"，其余照旧。
        stats['warnings']['sensitive_biz'] = max(
            1, len(miner.SENSITIVE_BIZ.findall(title + '\n' + retained_text)))
    kept, dropped, warnings = eligible_chunks(chunks, allow_biz=allow_biz)
    stats['dropped_chunks'] = dropped
    if allow_biz and warnings.get('sensitive_biz'):
        stats['warnings']['sensitive_biz_chunks'] = warnings['sensitive_biz']
    stats['eligible_chunks'] = len(kept)
    kept = kept[:max(1, int(max_chunks))]
    stats['batches'] = len(kept)
    if dry_run or not kept:
        return stats, []
    key = api_key if api_key is not None else os.environ.get(miner.DEFAULT_KEY_ENV)
    if not key:
        stats['error'] = ('没有 LLM key：请设置环境变量 %s（或用 --api-key-env 指定变量名）；'
                          '只做统计请加 --dry-run' % miner.DEFAULT_KEY_ENV)
        return stats, []
    resolved_host = host_name or url_host
    url = doc_url(resolved_host, token)
    source_doc = {'token': token, 'title': title}
    if url:
        source_doc['url'] = url
    candidates = []
    seen_texts = set()
    for chunk in kept:
        index = chunk['index']
        ref = '%s#%d' % (token, index)
        messages = build_chunk_messages(title, token, index, chunk['text'],
                                        allow_rules=allow_rules, heading=chunk['heading'])
        stats['llm_calls'] += 1
        try:
            raw_items = miner.call_llm_messages(base_url, key, model or 'default', messages)
        except RuntimeError as error:
            stats['error'] = str(error)
            return stats, candidates
        for raw in raw_items[:miner.MAX_CANDIDATES_PER_CALL]:
            stats['raw_candidates'] += 1
            cleaned = clean_candidate(raw, {ref}, allow_rules=allow_rules, allow_biz=allow_biz)
            if cleaned is None:
                stats['dropped_candidates']['invalid'] += 1
                if isinstance(raw, dict) and isinstance(raw.get('text'), str):
                    probe_text = str(raw.get('name') or '') + '\n' + raw['text']
                    if _hits_without_biz(probe_text) or \
                            (not allow_biz and miner.SENSITIVE_BIZ.search(probe_text)):
                        stats['dropped_candidates']['filtered'] += 1
                continue
            denied = [pattern.pattern for pattern in deny_patterns
                      if pattern.search(cleaned['name'] + '\n' + cleaned['text'])]
            if denied:
                stats['dropped_candidates']['denied'] += 1
                continue
            text_key = teach_tokens.text_hash(cleaned['text'])
            if text_key in seen_texts:
                stats['dropped_candidates']['duplicate'] += 1
                continue
            seen_texts.add(text_key)
            cleaned.update({
                'id': 'c-doc-%s-%04d' % (day, len(candidates) + 1),
                'evidence_event_ids': [],
                'source_doc': dict(source_doc),
                'source_chat_ids': [],
                'created_ms': int((time.time() if now is None else now) * 1000),
                'status': 'pending', 'ks_id': None, 'model': model,
            })
            candidates.append(cleaned)
    stats['candidates'] = len(candidates)
    if candidates:
        from tools import candidate_score  # 延迟导入：避免模块级循环依赖
        from bridge.knowledge_quality import apply_scores as apply_knowledge_scores
        value = candidate_score.score_rows(
            candidates, now_ms=int((time.time() if now is None else now) * 1000),
            deny_patterns=deny_patterns)
        apply_knowledge_scores(candidates)
        stats['value_tiers'] = {key: value[key] for key in
                                ('recommended', 'backlog', 'blocked', 'duplicate', 'near_duplicate')}
        path = output_path(repo, title, token, day)
        miner._write_candidates(path, candidates)
        stats['output'] = str(path)
    return stats, candidates


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog='tools/import_doc.py',
        description='把一篇飞书文档切成块、提炼成候选教材（只写本机 var/candidates/，绝不写 KS）')
    parser.add_argument('--doc', required=True, help='飞书文档 URL 或 token（docx / wiki）')
    parser.add_argument('--dry-run', action='store_true', help='只抓取+过滤+分块统计，不调模型不写文件')
    parser.add_argument('--allow-rules', action='store_true',
                        help='允许提炼 principle/style（仅当文档明确写的是规则/口径）')
    parser.add_argument('--allow-biz', action='store_true',
                        help='业务词（毛利/成本/薪酬…）从"拒绝"降为"警告计数"；密钥/PII/机密仍拒绝')
    parser.add_argument('--redact-pii', action='store_true',
                        help='PII 打码：邮箱/手机/身份证/卡号/飞书 ID 换占位后再过滤；密钥仍整篇拒')
    parser.add_argument('--deny-candidate-regex', action='append', default=None,
                        metavar='PATTERN',
                        help='候选层正则否定（可重复）：命中即丢，如 "佣金|计佣|权重"')
    parser.add_argument('--exclude-heading', action='append', default=None, metavar='REGEX',
                        help='按最近的上层标题整节丢弃（可重复，备用）')
    parser.add_argument('--max-chunks', type=int, default=DEFAULT_MAX_CHUNKS,
                        help='最多送多少块给模型（默认 %d）' % DEFAULT_MAX_CHUNKS)
    parser.add_argument('--chunk-chars', type=int, default=DEFAULT_CHUNK_CHARS)
    parser.add_argument('--overlap-chars', type=int, default=DEFAULT_OVERLAP_CHARS)
    parser.add_argument('--host', default=None,
                        help='文档所在飞书域名（默认从 --doc URL 取；只影响候选里的 source.url）')
    parser.add_argument('--lark-cli', default=None, help='lark-cli 路径（默认 PATH 里那个；也可 LARK_CLI）')
    parser.add_argument('--home', default=None, help='bridge home（仅用于读 config 里的 lark_binary）')
    parser.add_argument('--base-url', default=None,
                        help='OpenAI 兼容 base URL（默认取环境变量 %s）' % miner.DEFAULT_BASE_URL_ENV)
    parser.add_argument('--api-key-env', default=miner.DEFAULT_KEY_ENV,
                        help='从哪个环境变量读 key（默认 %s；key 不落盘、不打印）' % miner.DEFAULT_KEY_ENV)
    parser.add_argument('--model', default=None,
                        help='模型名（默认取环境变量 %s）' % miner.DEFAULT_MODEL_ENV)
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
    base_url = args.base_url or os.environ.get(miner.DEFAULT_BASE_URL_ENV)
    model = args.model or os.environ.get(miner.DEFAULT_MODEL_ENV) or ''
    api_key = os.environ.get(args.api_key_env)
    if not args.dry_run and not base_url:
        print(json.dumps({'error': '没有 LLM base URL：设置 %s 或 --base-url（只做统计请加 --dry-run）'
                          % miner.DEFAULT_BASE_URL_ENV}, ensure_ascii=False))
        return 2
    stats, _candidates = import_doc(
        args.doc, home=home, dry_run=args.dry_run, allow_rules=args.allow_rules,
        allow_biz=args.allow_biz, redact_pii=args.redact_pii,
        deny_candidate_patterns=args.deny_candidate_regex or (),
        exclude_heading_patterns=args.exclude_heading or (),
        max_chunks=args.max_chunks, chunk_chars=args.chunk_chars,
        overlap_chars=args.overlap_chars, base_url=base_url, model=model or None,
        api_key=api_key, host_name=args.host, lark_binary=lark_binary)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    if 'error' in stats or stats.get('rejected'):
        return 2
    return 0

# 2026-12-08：本脚本的**人用入口已删除**（共享/导入/审核搬到知识库网页，见 docs/ops-kb-console.md）。
# 保留的是模块函数（抽取/过滤/评分），供测试与机器侧执行器复用；不要再加 argparse 或 __main__。
