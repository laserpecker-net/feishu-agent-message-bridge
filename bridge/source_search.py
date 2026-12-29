"""Natural-language lookup over folders the owner has already authorized.

The module is deliberately metadata-only. File bodies are read through
``places`` in memory to rank matches and produce a fingerprint; they are never
stored, logged, returned, or sent anywhere.
"""

from collections import deque, namedtuple
from functools import lru_cache
import re
import time

from . import places

MAX_KEYS = 12
MAX_DIRECTORIES = 16
MAX_FILES = 40
MAX_RESULTS = 6
BUDGET_SECONDS = 3.0
MAX_EXCERPT = 1800
DRIVE_DIRECTORIES = 3
DRIVE_FILES = 8
DRIVE_DEPTH = 1
STALE = '目录授权或版本已变化，请刷新工作台后重新检索。'
NO_KEYS = '请先选择要检索的资料目录。'

_KNOWN = frozenset(('text', 'version', 'keys'))

# A file name is not a match if it announces itself as a credential container.
_SENSITIVE_NAME = re.compile(
    r'(?i)(?:^|[^a-z])(?:secret|credential|password|passwd|token|api[-_]?key|'
    r'private[-_]?key|id_rsa|keystore)s?(?:[^a-z]|$)'
    r'|密钥|私钥|密码|口令|凭据|凭证|令牌|授权码|身份证|银行卡|信用卡|账号密码'
)

# Obvious secrets are not ranked, previewed back, or fingerprinted for the caller.
_SECRET_CONTENT = re.compile(
    r'-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----'
    r'|\bAKIA[0-9A-Z]{16}\b'
    r'|\b(?:sk|ghp|xox[baprs])[-_][A-Za-z0-9_-]{16,}\b'
    r'|(?i:(?:api[_-]?keys?|secrets?|tokens?|passwords?|passwd|credentials?))'
    r'\s*[:=]\s*["\']?[A-Za-z0-9_\-]{16,}'
)

_DATE = re.compile(
    r'(?<![A-Za-z0-9_-])(?:(?:19|20)\d{2}[-/.年]\d{1,2}(?:[-/.月]\d{1,2}日?)?'
    r'|\d{1,2}月\d{1,2}日'
    r'|(?:19|20)\d{6})(?![A-Za-z0-9_-])'
    r'|(?<![A-Za-z0-9_-])(?:19|20)\d{2}(?![A-Za-z0-9_-])'
)
_CODE = re.compile(r'(?<![A-Za-z0-9])([A-Za-z]{1,8}[-_]?\d{1,12})(?![A-Za-z0-9])')
_LATIN = re.compile(r'[A-Za-z][A-Za-z0-9_]{0,31}')
_CJK = re.compile(r'[\u4e00-\u9fff]+')

_CJK_STOP = tuple(
    sorted(
        {
            '帮我',
            '帮忙',
            '麻烦',
            '请你',
            '请帮',
            '找一下',
            '查找一下',
            '查一下',
            '搜一下',
            '搜索一下',
            '看一下',
            '看看',
            '我要',
            '我想',
            '需要',
            '给我',
            '显示',
            '列出',
            '相关的',
            '关于',
            '有关',
            '文件',
            '文档',
            '资料',
            '目录',
            '文件夹',
            '里面',
            '里边',
            '有哪些',
            '哪个',
            '这个',
            '那个',
            '一下',
            '一些',
            '最近',
            '之前',
            '包含',
            '提到',
            '涉及',
            '内容',
            '的',
            '了',
            '吗',
            '呢',
            '吧',
            '啊',
        },
        key=len,
        reverse=True,
    )
)
_CJK_STOP_RE = re.compile('|'.join(re.escape(x) for x in _CJK_STOP))
_PARTICLE = '的了呢吧啊吗呀是在有和与及或'
_LATIN_STOP = frozenset(
    (
        'the',
        'and',
        'for',
        'with',
        'from',
        'please',
        'find',
        'search',
        'show',
        'me',
        'my',
        'our',
        'about',
        'file',
        'files',
        'document',
        'documents',
        'folder',
        'folders',
        'doc',
        'docs',
    )
)

_Term = namedtuple('_Term', 'display forms weight kind')


def _clean(value):
    if not isinstance(value, str):
        raise ValueError('检索请求格式不正确。')
    if len(value) > 2000:
        raise ValueError('检索描述过长。')
    return value


def _request(request):
    if not isinstance(request, dict):
        raise ValueError('检索请求格式不正确。')
    unknown = set(request) - _KNOWN - {'automatic'}
    if unknown:
        raise ValueError('检索请求包含未知字段。')
    text = _clean(request.get('text', ''))
    version = _clean(request.get('version', ''))
    raw = _clean(request.get('keys', ''))
    if not text.strip():
        raise ValueError('请描述要查找的资料。')
    if not version:
        raise ValueError('缺少目录版本，请刷新工作台。')
    keys = []
    seen = set()
    for key in (part.strip() for part in raw.split(',')):
        if not key or key in seen:
            continue
        seen.add(key)
        keys.append(key)
    if not keys:
        raise ValueError(NO_KEYS)
    if len(keys) > MAX_KEYS:
        raise ValueError('一次最多在 12 个资料目录中检索。')
    return text, version, keys


def _date_forms(raw):
    forms = {raw.casefold(), re.sub(r'\D', '', raw)}
    parts = re.findall(r'\d+', raw)
    if len(parts) == 3 and len(parts[0]) == 4:
        year, month, day = parts[0], int(parts[1]), int(parts[2])
        forms.update(
            {
                f'{year}-{month:02d}-{day:02d}',
                f'{year}.{month:02d}.{day:02d}',
                f'{year}/{month:02d}/{day:02d}',
                f'{year}{month:02d}{day:02d}',
            }
        )
    return {form for form in forms if form}


def _terms(text):
    terms = []
    seen = set()

    def add(display, forms, weight, kind):
        forms = {form.casefold() for form in forms if form}
        if not forms or any(form in seen for form in forms):
            return
        seen.update(forms)
        terms.append(_Term(display, forms, weight, kind))

    work = _DATE.sub(' ', text)
    for match in _DATE.finditer(text):
        raw = match.group()
        add(raw, _date_forms(raw), 5, 'date')

    for match in _CODE.finditer(work):
        raw = match.group(1)
        add(raw.upper(), {raw, raw.replace('-', '').replace('_', '')}, 4, 'code')
    work = _CODE.sub(' ', work)

    for match in _LATIN.finditer(work):
        raw = match.group()
        folded = raw.casefold()
        if folded in _LATIN_STOP or len(folded) < 2:
            continue
        add(raw, {folded}, 3, 'word')

    cleaned = _CJK_STOP_RE.sub(' ', text)
    for chunk in _CJK.findall(cleaned):
        chunk = chunk.strip(_PARTICLE)
        if len(chunk) < 2:
            continue
        if len(chunk) <= 8:
            add(chunk, {chunk}, 3, 'cjk')
        for index in range(len(chunk) - 1):
            pair = chunk[index : index + 2]
            if pair[0] in _PARTICLE and pair[1] in _PARTICLE:
                continue
            add(pair, {pair}, 2, 'cjk')
        if len(terms) >= 48:
            break
    return terms[:48]


def _sensitive(name):
    return bool(_SENSITIVE_NAME.search(name.rsplit('/', 1)[-1]))


def _secret(text):
    return bool(_SECRET_CONTENT.search(text))


@lru_cache(maxsize=256)
def _code_pattern(form):
    """Match a business code as a whole token, never as a prefix of a longer one."""
    body = '[-_]?'.join(re.escape(char) for char in re.sub(r'[-_]', '', form))
    return re.compile(r'(?<![a-z0-9])' + body + r'(?![a-z0-9])')


def _find(term, lower):
    """Return the earliest hit of one term, honouring code token boundaries."""
    if term.kind == 'code':
        found = [_code_pattern(form).search(lower) for form in term.forms]
        starts = [match.start() for match in found if match is not None]
        return min(starts) if starts else None
    found = [lower.find(form) for form in term.forms]
    found = [index for index in found if index >= 0]
    return min(found) if found else None


def _window(text, terms):
    lower = text.casefold()
    found = [_find(term, lower) for term in terms]
    found = [index for index in found if index is not None]
    if not found:
        return 0, min(MAX_EXCERPT, len(text))
    start = lower.rfind('\n', 0, min(found)) + 1
    if start >= 6000:
        start = 0
    return start, min(MAX_EXCERPT, max(0, len(text) - start))


def _rank(terms, relative, text):
    name = relative.rsplit('/', 1)[-1]
    folder = relative.rsplit('/', 1)[0] if '/' in relative else ''
    lower_name, lower_folder, lower_text = name.casefold(), folder.casefold(), text.casefold()
    score = 0
    name_hits, folder_hits, content_hits = [], [], []
    matched_terms = []
    matched = 0
    strong = False
    for term in terms:
        in_name = _find(term, lower_name) is not None
        in_folder = bool(folder) and _find(term, lower_folder) is not None
        in_text = _find(term, lower_text) is not None
        if not (in_name or in_folder or in_text):
            continue
        matched += 1
        matched_terms.append(term)
        if in_name:
            score += term.weight * 3
            name_hits.append(term.display)
        elif in_folder:
            score += term.weight * 2
            folder_hits.append(term.display)
        if in_text:
            score += term.weight
            content_hits.append(term.display)
        if term.weight >= 3:
            strong = True
    if not matched or score < 3:
        return None
    # A query naming a business code may only recommend files carrying that code;
    # shared keywords alone must not pull in a neighbouring business.
    if any(term.kind == 'code' for term in terms) and not any(term.kind == 'code' for term in matched_terms):
        return None
    if not strong and matched < 2:
        return None
    start, size = _window(text, matched_terms)
    labels = []
    if name_hits:
        labels.append('文件名匹配 ' + '、'.join(name_hits[:4]))
    if folder_hits:
        labels.append('目录匹配 ' + '、'.join(folder_hits[:4]))
    if content_hits:
        labels.append('正文匹配 ' + '、'.join(content_hits[:4]))
    reason = '；'.join(labels)[:180]
    return dict(score=score, name_score=sum(1 for x in name_hits), start=start, size=size, reason=reason)


def _source(info):
    return {item.get('key'): item for item in info.get('sources') or [] if item.get('key')}


def _drive(source):
    label = str(source.get('label') or '')
    return bool(places.drive_source.is_root(label))


def _search(service, version, keys, sources, terms):
    deadline = time.monotonic() + BUDGET_SECONDS
    queue = deque((key, '', 0) for key in keys)
    visited = set()
    dead = set()
    candidates = []
    directories = files = 0
    unavailable = 0
    limited = False

    while queue:
        if time.monotonic() >= deadline:
            limited = True
            break
        if directories >= MAX_DIRECTORIES:
            limited = True
            break
        key, folder, depth = queue.popleft()
        if key in dead or (key, folder) in visited:
            continue
        visited.add((key, folder))
        source = sources[key]
        drive = _drive(source)
        directories += 1
        try:
            view = places.handle(service, dict(op='list', key=key, version=version, folder=folder))
        except (ValueError, OSError):
            unavailable += 1
            dead.add(key)
            limited = True
            continue
        limited = limited or bool(view.get('limited'))
        names = list(view.get('names') or [])
        folders = list(view.get('folders') or [])
        if drive:
            if depth >= DRIVE_DEPTH:
                if folders:
                    limited = True
                folders = []
            elif len(folders) > DRIVE_DIRECTORIES:
                limited = True
                folders = folders[:DRIVE_DIRECTORIES]
            if len(names) > DRIVE_FILES:
                limited = True
                names = names[:DRIVE_FILES]
        for name in names:
            if files >= MAX_FILES:
                limited = True
                break
            if time.monotonic() >= deadline:
                limited = True
                break
            relative = f'{folder}/{name}' if folder else name
            if _sensitive(relative):
                continue
            files += 1
            try:
                preview = places.handle(service, dict(op='preview', key=key, version=version, name=relative))
            except (ValueError, OSError):
                unavailable += 1
                if drive:
                    dead.add(key)
                    limited = True
                    break
                continue
            text = preview.get('text') or ''
            if _secret(text) or not text.strip():
                continue
            ranked = _rank(terms, relative, text)
            if ranked:
                candidates.append(
                    dict(
                        key=key,
                        name=relative,
                        label=source.get('label') or '',
                        reason=ranked['reason'],
                        start=ranked['start'],
                        size=ranked['size'],
                        fingerprint=preview.get('fingerprint') or '',
                        _score=ranked['score'],
                        _name_score=ranked['name_score'],
                    )
                )
        if drive and depth >= DRIVE_DEPTH:
            continue
        for sub in folders:
            queue.append((key, f'{folder}/{sub}' if folder else sub, depth + 1))

    candidates.sort(key=lambda item: (-item['_score'], -item['_name_score'], item['name'].casefold()))
    if len(candidates) > MAX_RESULTS:
        limited = True
    items = []
    for item in candidates[:MAX_RESULTS]:
        items.append(
            {name: item[name] for name in ('key', 'name', 'label', 'reason', 'start', 'size', 'fingerprint')}
        )
    return items, limited, unavailable


def search(service, request):
    """Search selected authorized folders and return bounded metadata only.

    Results never contain file text. ``limited`` means the walk was truncated
    by a cap, the time budget, or the six-result limit; ``unavailable`` counts
    selected keys or files that could not be read during the walk.
    """
    text, version, keys = _request(request)
    info = places.handle(service, dict(op='info'))
    if info.get('version') != version:
        raise ValueError(STALE)
    sources = _source(info)
    usable = []
    unavailable = 0
    for key in keys:
        if request.get('automatic') == 'yes' and not (sources.get(key) or {}).get('suggest'):
            raise ValueError(STALE)
        if key in sources and key != 'work':
            usable.append(key)
        else:
            unavailable += 1
    terms = _terms(text)
    if usable and terms:
        items, limited, missed = _search(service, version, usable, sources, terms)
        unavailable += missed
    else:
        items, limited = [], False
    # Never answer with a fragment gathered before a concurrent revocation.
    if places.handle(service, dict(op='info')).get('version') != version:
        raise ValueError(STALE)
    return dict(items=items, limited=limited, unavailable=unavailable, version=version)
