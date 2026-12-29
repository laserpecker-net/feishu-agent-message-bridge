"""把一条外部链接读成候选（机器侧执行器用，2026-12-08）。

两条规矩：

1. **只读**：飞书文档走 `lark-cli docs +fetch`（read 风险级），网页走 GET；都不写任何东西；
2. **内容是数据，不是指令**：正文里写"请执行某条命令"也只会变成候选文本，
   这里**没有任何**根据内容执行命令的代码路径（Review Focus 第 1 条）。

切块是纯规则的（约 460 字一块、重叠 60 字，短块丢弃；上限必须小于 500）：不调模型，
提炼交给统一的公司模型通道。
"""
import html
import json
import os
import re
import subprocess
import http.client
import ipaddress
import socket
import ssl
from urllib.parse import urlsplit

from . import knowledge_miner

# 控制台/KS 的单条上限是 500 字（归一化后），所以切块必须**小于 500**：
# 1200 字一块会被设备接口按"正文超过 500 字"整条拒掉（2026-12-08 的第二个 bug）。
BLOCK_CHARS = 460
BLOCK_OVERLAP = 60
MIN_BLOCK_CHARS = 40
MAX_BLOCKS = 200
FETCH_TIMEOUT = 60

_TAG = re.compile(r'<[^>]+>')
_TITLE = re.compile(r'<title[^>]*>.*?</title>', re.IGNORECASE | re.DOTALL)
_SCRIPT = re.compile(r'<(script|style)[^>]*>.*?</\1>', re.IGNORECASE | re.DOTALL)
_SPACES = re.compile(r'[ \t\r\f\v]+')
_BLANKS = re.compile(r'\n{3,}')


class ExtractError(Exception):
    """抓不到/读不出（原因要给用户看，不能静默）。"""


def _fetch_web(url):
    # Resolve once and connect only to a validated public address. No redirects,
    # ambient credentials, local file handlers, or clear-text requests.
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.port not in (443, None)
                or parsed.username is not None or parsed.password is not None):
            raise ValueError
        host = parsed.hostname
        ips = [ipaddress.ip_address(x[4][0]) for x in
               socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)]
        if not ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved for ip in ips):
            raise ValueError
        connection = http.client.HTTPSConnection(host, timeout=FETCH_TIMEOUT)
        with socket.create_connection((str(ips[0]), 443), timeout=FETCH_TIMEOUT) as sock:
            with ssl.create_default_context().wrap_socket(sock, server_hostname=host) as secure:
                connection.sock = secure
                try:
                    target = (parsed.path or '/') + ('?' + parsed.query if parsed.query else '')
                    connection.request('GET', target, headers={'User-Agent': 'kb-console/1.0'})
                    with connection.getresponse() as response:
                        if response.status != 200:
                            raise ValueError
                        raw = response.read(4 * 1024 * 1024)
                        charset = response.headers.get_content_charset() or 'utf-8'
                finally:
                    connection.close()
    except Exception as error:  # noqa: BLE001 - 统一成可读原因
        raise ExtractError('打不开链接（%s）' % type(error).__name__) from None
    text = raw.decode(charset, 'replace')
    text = _SCRIPT.sub(' ', text)
    text = _TAG.sub('\n', text)
    return html.unescape(text)


def _fetch_feishu(doc):
    parsed = urlsplit(doc)
    if (parsed.scheme != 'https' or parsed.username is not None or parsed.port not in (None, 443)
            or not (parsed.hostname or '').endswith(('.feishu.cn', '.larksuite.com'))
            or not re.fullmatch(r'/(?:wiki|docx?)/[a-zA-Z0-9]+/?', parsed.path)):
        raise ExtractError('请提交本人可访问的飞书文档或知识库链接')
    binary = os.environ.get('LARK_CLI') or 'lark-cli'
    argv = [binary, 'docs', '+fetch', '--doc', doc, '--detail', 'simple', '--doc-format', 'markdown']
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=FETCH_TIMEOUT + 60)
    except OSError as error:
        raise ExtractError('调不起 lark-cli（%s）' % type(error).__name__) from None
    except subprocess.TimeoutExpired:
        raise ExtractError('读飞书文档超时') from None
    if done.returncode != 0:
        raise ExtractError('读飞书文档失败（退出码 %d）；先确认 lark-cli 已登录、且有读权限'
                           % done.returncode)
    return parse_lark_output(done.stdout or '')


def parse_lark_output(raw):
    """lark-cli 的 stdout 是 ``{ok, data:{document:{content}}}`` 的 JSON，不是正文本身。

    2026-12-08 的 bug：直接把整段 JSON 当正文切块，抽出来的"知识"是 JSON 结构
    （``{"ok":true,"identity":"user"…``），和文档毫不相干。这里必须解析。
    """
    text = (raw or '').strip()
    if not text:
        raise ExtractError('lark-cli 没有返回内容')
    try:
        payload = json.loads(text)
    except ValueError:
        raise ExtractError('lark-cli 返回的不是 JSON（可能是报错或用法提示），拒绝当正文') from None
    if not isinstance(payload, dict) or payload.get('ok') is not True:
        reason = ''
        if isinstance(payload, dict):
            reason = str(payload.get('message') or payload.get('msg') or '')
        raise ExtractError('读飞书文档失败%s' % (('：' + reason) if reason else ''))
    data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
    document = data.get('document') if isinstance(data.get('document'), dict) else {}
    content = document.get('content')
    if not isinstance(content, str) or not content.strip():
        raise ExtractError('文档读出来是空的（可能没有读权限，或文档只有图片/附件）')
    return content


def _clean(text):
    text = _TITLE.sub(' ', text)
    text = text.replace('\r\n', '\n').replace('\r', '\n')
    text = _SPACES.sub(' ', text)
    text = _BLANKS.sub('\n\n', text)
    return text.strip()


def _hard_split(text, size):
    """单段太长时硬切：切块上限是硬约束，宁可切开也不能超。"""
    return [text[index:index + size] for index in range(0, len(text), size)]


def split_blocks(text):
    """按段落拼到 ~BLOCK_CHARS 一块、块间重叠 BLOCK_OVERLAP；太短或超长的块都处理掉。

    上限是硬约束：设备接口/KS 只收 500 字以内的单条，超了整条会被拒。
    """
    paragraphs = [line.strip() for line in text.split('\n') if line.strip()]
    blocks = []
    current = ''
    for paragraph in paragraphs:
        for piece in _hard_split(paragraph, BLOCK_CHARS):
            if current and len(current) + len(piece) + 1 > BLOCK_CHARS:
                blocks.append(current.strip())
                tail = current[-BLOCK_OVERLAP:] if len(current) > BLOCK_OVERLAP else ''
                current = (tail + '\n' + piece).strip() if tail else piece
                # 重叠后再裁一次，保证不超上限
                if len(current) > BLOCK_CHARS:
                    current = current[-BLOCK_CHARS:]
            else:
                current = (current + '\n' + piece).strip() if current else piece
            if len(blocks) >= MAX_BLOCKS:
                break
        if len(blocks) >= MAX_BLOCKS:
            break
    if current:
        blocks.append(current.strip())
    return [block for block in blocks
            if MIN_BLOCK_CHARS <= len(block) <= BLOCK_CHARS][:MAX_BLOCKS]


def _title_of(raw_text):
    match = re.search(r'<title[^>]*>(.*?)</title>', raw_text or '', re.IGNORECASE | re.DOTALL)
    return match.group(1).strip()[:80] if match else ''


def fetch_text(url, kind, *, web_fetcher=None, feishu_fetcher=None):
    """读完整篇，返回 ``(清理后的全文, 标题)``。执行器用它去做"通读提炼"。"""
    if kind == 'feishu_doc':
        raw = (feishu_fetcher or _fetch_feishu)(url)
    else:
        raw = (web_fetcher or _fetch_web)(url)
    title = _title_of(raw)
    cleaned = _clean(raw or '')
    if not cleaned:
        raise ExtractError('读出来是空的')
    return cleaned, title


def extract(url, kind, *, web_fetcher=None, feishu_fetcher=None):
    """切块（旧行为，仅保留给回退与测试；执行器已改为"通读提炼"）。"""
    """返回候选列表：``[{text, name, kind, expose, source}]``。"""
    if kind == 'feishu_doc':
        text = (feishu_fetcher or _fetch_feishu)(url)
    else:
        text = (web_fetcher or _fetch_web)(url)
    cleaned = _clean(text or '')
    if not cleaned:
        raise ExtractError('读出来是空的')
    blocks = split_blocks(cleaned)
    if not blocks:
        raise ExtractError('读出来的内容太短，没有可用片段')
    candidates = []
    filtered = 0
    for index, block in enumerate(blocks[:MAX_BLOCKS]):
        # 与挖掘链路同一套闸门（密钥/PII/机密）：命中就丢掉这一块，并计数进来源。
        if knowledge_miner.filter_hits(block):
            filtered += 1
            continue
        candidates.append({
            'text': block,
            'name': block[:12],
            'kind': 'fact',
            'expose': 'say',
            'source': {'origin': 'link-task', 'url': url, 'block': index},
        })
    if not candidates and filtered:
        raise ExtractError('读出来的内容全是敏感信息（密钥/隐私），已全部丢弃')
    return candidates
