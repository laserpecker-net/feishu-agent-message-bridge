# -*- coding: utf-8 -*-
"""KS 契约测试脚手架：一个可脚本化的假 KS（``KSDouble``）。

**为什么有这个文件**：``KS-PROTOCOL.md`` §11 的判据里有一半是"KS 不好好回话时客户端怎么办"
——超时、401/403/413/429、坏 JSON、缺字段、部分结果。这些用真 KS 测不了（也骗不了自己），
必须有一个**零外部依赖、不占固定端口、能随时注入故障**的替身。F-02（客户端访问层）、
F-06/F-07（熔断/探针/计量）都复用它。

设计约束（改这个文件前先读）：

- 只用标准库 + pytest；不联网；**只绑 127.0.0.1**，端口用 ``0`` 由系统分配 ⇒ 并行跑也不冲突；
- 每个用例一个 fixture（``ks``）：启动 → 用 → **teardown 关服务器并等处理线程退出**
  （``tests/conftest.py`` 的 ``no_leaked_threads`` 会抓泄漏线程）；
- 记录**收到的每个请求**（方法/路径/原样请求头/原始 body/解析后的 JSON），断言"客户端发了什么"
  和断言"客户端收到什么"同等重要；
- 响应可以是：正常 JSON、任意状态码、坏 JSON（原始字节）、缺字段、慢响应（延迟）、
  直接断连（``drop=True``）；``queue`` 让你给连续几次请求排不同的答案。

## 模块 API（给 F-02/F-06/F-07 用）

```python
from tests.ks_double import KSDouble, error_response, http_json, retrieve_payload

def test_retrieve_timeout_uses_local_block(ks):          # pytest fixture，已启动
    ks.respond_with(Response(status=200, json_body=retrieve_payload(), delay_ms=400))
    with pytest.raises(Exception):                        # 客户端 read 超时 300ms
        http_json('POST', ks.url('/v1/retrieve'), {...}, timeout=0.1)
    assert ks.requests[0].headers['X-KS-Open-Id'] == 'ou_...'

def test_403_marks_not_allowed(ks):
    ks.apply_scenario('http_403')                         # 14 个预设见 SCENARIOS
    result = http_json('POST', ks.url('/v1/retrieve'), {...})
    assert result.status == 403 and result.error_code == 'not_allowed'
```

``KSDouble`` 成员：``start()`` / ``stop()`` / ``base_url`` / ``port`` / ``url(path)`` /
``requests`` / ``reset()`` / ``respond_with(response)`` / ``script(*responses)`` /
``apply_scenario(name)`` / ``scenario_names()`` / ``last_request``。

``Response`` 字段：``status=200``、``json_body=None``、``raw_body=None``（优先于 json_body，
用来造坏 JSON）、``headers=None``、``delay_ms=0``、``drop=False``（不回任何字节就断连）、
``drip_ms=0`` / ``chunk_bytes=1`` / ``drip_headers`` / ``drip_body``（慢速滴流：块间 sleep，
用来证明客户端有绝对截止线，而不是只靠 ``socket.settimeout``）。

``http_json(method, url, payload=None, headers=None, timeout=5.0) -> HTTPResult``
（不抛 HTTPError；超时/连接失败照常抛 ``urllib.error.URLError``/``socket.timeout``）。

模块级助手：``retrieve_payload(...)`` 造合法规格的 retrieve 响应；
``usage_payload(...)``、``healthz_payload(...)``、``error_response(status, code)``、
``free_port()``（拿一个**现在没人监听**的端口，用于"连接被拒"场景）。

## 预设场景（``SCENARIOS``，≥12 个，全部可参数化）

``ok`` / ``slow_400ms`` / ``http_400`` / ``http_401`` / ``http_403`` / ``http_413`` /
``http_429`` / ``http_500`` / ``http_503`` / ``bad_json`` / ``missing_fields`` /
``partial_results`` / ``you_allowed_true`` / ``you_allowed_false``。

## 边界

- 这是**测试替身**，故意不实现检索/权限/预算逻辑：它只回答问题"KS 这样回话时客户端怎么办"。
- 响应用合成数据，不含真实姓名/open_id/内网地址（仓库脱敏门禁会扫进 git 的文件）。
- 不验证服务端实现正确性——那是 KS 侧 ``go test`` 的事。
"""

import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

#: 合成的身份（不是任何真人的 open_id；刻意不用纯 32 位 hex，避免被脱敏门禁当成真 ID）。
DEFAULT_OPEN_ID = 'ou_ksdoublemockidentity00000000000000'
DEFAULT_LABEL = 'ks-double'
DEFAULT_CLIENT_REQ_ID = 'qa-double-0001'

_CHARTER_TEXT = '价格口径以报价单为准，不在群里报底价。'
_NOTE_TEXT = '上架素材先走运营确认，再给设计出图。'

# ---------------------------------------------------------------------------
# 响应对象与载荷工厂
# ---------------------------------------------------------------------------


class Response(object):
    """一个待发出的响应。``json_body`` 与 ``raw_body`` 二选一（后者优先）。

    ``drip_ms`` > 0 时把响应头和/或正文切成 ``chunk_bytes`` 字节，每块之间 sleep
    ``drip_ms``：用来复现"每次 recv 都有进展、``settimeout`` 永远不触发"的慢速滴流。
    """

    def __init__(self, status=200, json_body=None, raw_body=None, headers=None,
                 delay_ms=0, drop=False, drip_ms=0, chunk_bytes=1,
                 drip_headers=True, drip_body=True, body_omit_bytes=0):
        if json_body is not None and raw_body is not None:
            raise TypeError('json_body 与 raw_body 只能给一个')
        self.status = int(status)
        self.json_body = json_body
        self.raw_body = raw_body
        self.headers = dict(headers or {})
        self.delay_ms = max(0, int(delay_ms))
        self.drop = bool(drop)
        self.drip_ms = max(0, int(drip_ms))
        self.chunk_bytes = max(1, int(chunk_bytes))
        self.drip_headers = bool(drip_headers)
        self.drip_body = bool(drip_body)
        #: 故意少发末尾 N 字节（Content-Length 仍按完整正文）：模拟半截响应。
        self.body_omit_bytes = max(0, int(body_omit_bytes))

    def payload_bytes(self):
        if self.raw_body is not None:
            return self.raw_body if isinstance(self.raw_body, bytes) else str(self.raw_body).encode('utf-8')
        body = self.json_body
        if body is None:
            body = {}
        return json.dumps(body, ensure_ascii=False).encode('utf-8')

    def __repr__(self):
        return ('Response(status=%d, delay_ms=%d, drop=%s, drip_ms=%d)'
                % (self.status, self.delay_ms, self.drop, self.drip_ms))


def error_response(status, code, message=None):
    """SPEC §5.0 的错误信封：``{"ok":false,"error":{"code","message"}}``。"""
    return Response(status=status, json_body={
        'ok': False,
        'error': {'code': code, 'message': message or code},
    })


def healthz_payload(you_allowed=None, **overrides):
    """SPEC §5.1 的 healthz 响应；``you_allowed`` 只在"带了身份头"时才该出现。"""
    payload = {
        'ok': True,
        'version': '1.0.0-ksdouble',
        'api': '1',
        'code_hash': '00000000',
        'norm_impl_hash': 'ffffffff',
        'rev': 7,
        'hash_algo': 'nfkc-v1',
        'schema': 1,
        'company_entries': 12,
        'allowed_open_ids': 3,
        'uptime_s': 120,
        'wal_size_bytes': 1048576,
        'usage_rejected_total': 0,
    }
    if you_allowed is not None:
        payload['you_allowed'] = bool(you_allowed)
    payload.update(overrides)
    return payload


def _charter_item(index=0):
    return {
        'id': 'k-charter%d' % index,
        'scope': 'company',
        'kind': 'principle',
        'expose': 'say',
        'name': '对外口径',
        'text': _CHARTER_TEXT,
        'confidence': 1.0,
        'at_ms': 1730000000000 + index,
        'score': 0.9,
        'text_hash': 'a' * 32,
    }


def _note_item(index=0):
    return {
        'id': 'k-note%d' % index,
        'scope': 'company',
        'kind': 'fact',
        'expose': 'know',
        'name': '上新流程',
        'text': _NOTE_TEXT,
        'confidence': 1.0,
        'at_ms': 1730000001000 + index,
        'score': 0.8,
        'text_hash': 'b' * 32,
        'source': {'kind': 'feishu_doc', 'title': '示例文档'},
    }


def retrieve_payload(queries=('evt-0001',), charter=1, notes=1, budget_exhausted=(),
                     norm_impl_hash='ffffffff'):
    """合法规格的 retrieve 响应（SPEC §5.2）。

    ``queries`` 既可以是 event_ref 字符串序列，也可以是请求体里的 query 对象序列
    （取 ``event_ref``）。未进 ``budget_exhausted`` 的 query 都返回 charter/notes 各若干条。
    """
    refs = []
    for query in queries:
        refs.append(query['event_ref'] if isinstance(query, dict) else str(query))
    results = {}
    exhausted = list(budget_exhausted)
    for ref in refs:
        if ref in exhausted:
            continue
        results[ref] = {
            'charter': [_charter_item(index) for index in range(charter)],
            'notes': [_note_item(index) for index in range(notes)],
        }
    payload = {
        'ok': True,
        'api': '1',
        'rev': 7,
        'hash_algo': 'nfkc-v1',
        'results': results,
        'budget_exhausted': exhausted,
    }
    if norm_impl_hash is not None:
        payload['norm_impl_hash'] = norm_impl_hash
    return payload


def usage_payload(applied=1, rejected=0):
    """SPEC §5.3 的 usage 响应。"""
    return {'ok': True, 'applied': int(applied), 'rejected': int(rejected)}


#: 客户端用完就丢的响应预设。名 -> Response 工厂（每次取新的，避免状态串味）。
SCENARIOS = {
    'ok': lambda: Response(status=200, json_body=retrieve_payload()),
    'slow_400ms': lambda: Response(status=200, json_body=retrieve_payload(), delay_ms=400),
    'http_400': lambda: error_response(400, 'bad_request'),
    'http_401': lambda: error_response(401, 'unauthorized'),
    'http_403': lambda: error_response(403, 'not_allowed'),
    'http_413': lambda: error_response(413, 'too_large'),
    'http_429': lambda: error_response(429, 'rate_limited'),
    'http_500': lambda: error_response(500, 'internal'),
    'http_503': lambda: error_response(503, 'unavailable'),
    'bad_json': lambda: Response(status=200, raw_body='{"ok":true,"results":{'),
    'missing_fields': lambda: Response(status=200, json_body={'ok': True}),
    'partial_results': lambda: Response(status=200, json_body=retrieve_payload(
        queries=('evt-0001', 'evt-0002'), charter=1, notes=1, budget_exhausted=('evt-0002',))),
    'you_allowed_true': lambda: Response(status=200, json_body=healthz_payload(you_allowed=True)),
    'you_allowed_false': lambda: Response(status=200, json_body=healthz_payload(you_allowed=False)),
}

#: 客户端应据此"不重试、计契约违约"的状态码（PROTOCOL §3 错误矩阵）。
ERROR_STATUSES = (400, 401, 403, 413, 429, 500, 503)


# ---------------------------------------------------------------------------
# 请求记录
# ---------------------------------------------------------------------------


class RecordedRequest(object):
    """一条服务端实际收到的请求。"""

    __slots__ = ('method', 'path', 'headers', 'body', 'json', 'received_at')

    def __init__(self, method, path, headers, body, json_body, received_at):
        self.method = method
        self.path = path
        self.headers = headers
        self.body = body
        self.json = json_body
        self.received_at = received_at

    def header(self, name, default=None):
        """大小写不敏感地取请求头。"""
        wanted = name.lower()
        for key, value in self.headers.items():
            if key.lower() == wanted:
                return value
        return default

    def __repr__(self):
        return 'RecordedRequest(%s %s, %d bytes)' % (self.method, self.path, len(self.body))


class HTTPResult(object):
    """``http_json`` 的返回值：不管 2xx/4xx/5xx 都返回，不抛异常。"""

    def __init__(self, status, headers, raw):
        self.status = status
        self.headers = headers
        self.raw = raw
        try:
            self.json = json.loads(raw.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            self.json = None

    @property
    def error_code(self):
        body = self.json
        if isinstance(body, dict) and isinstance(body.get('error'), dict):
            return body['error'].get('code')
        return None

    def __repr__(self):
        return 'HTTPResult(status=%d, code=%r)' % (self.status, self.error_code)


# ---------------------------------------------------------------------------
# 服务器
# ---------------------------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    # 用 HTTP/1.0（默认）⇒ 每个响应后连接关闭，不需要 keep-alive 收尾。
    protocol_version = 'HTTP/1.0'

    def log_message(self, fmt, *args):  # 测试输出里不要一堆访问日志
        pass

    def do_GET(self):
        self._serve()

    def do_POST(self):
        self._serve()

    def do_PUT(self):
        self._serve()

    def do_DELETE(self):
        self._serve()

    def _write_dripped(self, data, delay_ms, chunk_bytes):
        """按 ``chunk_bytes`` 分块写并 sleep：客户端到点必须自己切断，不能靠单次 recv 超时。"""
        for start in range(0, len(data), chunk_bytes):
            self.wfile.write(data[start:start + chunk_bytes])
            self.wfile.flush()
            time.sleep(delay_ms / 1000.0)

    def _serve_dripped(self, response, payload, req_id):
        """手工写响应行/头，好让"响应头也滴流"这条路径可以单独测。"""
        phrase = self.responses.get(response.status, ('Unknown',))[0]
        lines = ['HTTP/1.0 %d %s\r\n' % (response.status, phrase),
                 'Content-Type: application/json; charset=utf-8\r\n',
                 'X-KS-Req-Id: %s\r\n' % req_id,
                 'Content-Length: %d\r\n' % len(payload)]
        for key, value in response.headers.items():
            lines.append('%s: %s\r\n' % (key, value))
        lines.append('\r\n')
        header_bytes = ''.join(lines).encode('latin-1')
        if response.drip_headers:
            self._write_dripped(header_bytes, response.drip_ms, response.chunk_bytes)
        else:
            self.wfile.write(header_bytes)
            self.wfile.flush()
        if response.body_omit_bytes:
            payload = payload[:-response.body_omit_bytes]
        if self.command != 'HEAD':
            if response.drip_body:
                self._write_dripped(payload, response.drip_ms, response.chunk_bytes)
            else:
                self.wfile.write(payload)
                self.wfile.flush()

    def _serve(self):
        double = self.server.double
        double._enter_handler()
        try:
            length = 0
            raw_length = self.headers.get('Content-Length')
            if raw_length:
                try:
                    length = max(0, int(raw_length))
                except ValueError:
                    length = 0
            body = self.rfile.read(length) if length else b''
            parsed = None
            if body:
                try:
                    parsed = json.loads(body.decode('utf-8'))
                except (ValueError, UnicodeDecodeError):
                    parsed = None
            request = RecordedRequest(self.command, self.path,
                                      {key: value for key, value in self.headers.items()},
                                      body, parsed, time.time())
            double._record(request)
            response = double._next_response(request)
            if response.delay_ms:
                time.sleep(response.delay_ms / 1000.0)
            if response.drop:
                self.close_connection = True
                return
            payload = response.payload_bytes()
            try:
                if response.drip_ms:
                    self._serve_dripped(response, payload, double.req_id)
                else:
                    self.send_response(response.status)
                    self.send_header('Content-Type', 'application/json; charset=utf-8')
                    self.send_header('X-KS-Req-Id', double.req_id)
                    self.send_header('Content-Length', str(len(payload)))
                    for key, value in response.headers.items():
                        self.send_header(key, value)
                    self.end_headers()
                    if self.command != 'HEAD':
                        if response.body_omit_bytes:
                            payload = payload[:-response.body_omit_bytes]
                        self.wfile.write(payload)
                        self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                # 客户端已经超时走了：正常现象（慢响应场景就是测这个），不是错误。
                self.close_connection = True
        finally:
            double._leave_handler()


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class KSDouble(object):
    """假 KS。``start()`` 之后用 ``url(path)`` 拼地址。"""

    def __init__(self, host='127.0.0.1'):
        self.host = host
        self.req_id = 'ks-double-req-0001'
        self._httpd = None
        self._thread = None
        self._lock = threading.Lock()
        self._requests = []
        self._queue = []
        self._sticky = None
        self._active_handlers = 0
        self._handlers_done = threading.Condition(self._lock)

    # -- 生命周期 ---------------------------------------------------------

    def start(self):
        if self._httpd is not None:
            return self
        self._httpd = _Server((self.host, 0), _Handler)
        self._httpd.double = self
        self._thread = threading.Thread(target=self._httpd.serve_forever,
                                        name='ks-double-serve', kwargs={'poll_interval': 0.01})
        self._thread.daemon = True
        self._thread.start()
        return self

    def stop(self):
        httpd, thread = self._httpd, self._thread
        self._httpd = None
        self._thread = None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
        if thread is not None:
            thread.join(timeout=5.0)
        # 等还在 sleep/写响应体的处理线程退出：不留给 conftest 的泄漏线程检查。
        deadline = time.monotonic() + 5.0
        with self._lock:
            while self._active_handlers and time.monotonic() < deadline:
                self._handlers_done.wait(timeout=0.05)

    @property
    def port(self):
        if self._httpd is None:
            raise RuntimeError('KSDouble 还没 start()')
        return self._httpd.server_address[1]

    @property
    def base_url(self):
        return 'http://%s:%d' % (self.host, self.port)

    def url(self, path=''):
        if not path:
            return self.base_url
        return self.base_url + (path if path.startswith('/') else '/' + path)

    # -- 脚本化 -----------------------------------------------------------

    def respond_with(self, response):
        """接下来**所有**请求都用这个响应（直到被覆盖）。"""
        with self._lock:
            self._sticky = response
        return response

    def script(self, *responses):
        """给接下来 N 个请求排队；用完之后回落到 sticky/默认。"""
        with self._lock:
            self._queue = list(responses)
        return self

    def push(self, response):
        with self._lock:
            self._queue.append(response)
        return response

    def apply_scenario(self, name):
        """套用 ``SCENARIOS`` 里的预设（未知名字直接 KeyError，别让测试静默略过）。"""
        try:
            factory = SCENARIOS[name]
        except KeyError:
            raise KeyError('未知场景 %r；可用：%s' % (name, ', '.join(sorted(SCENARIOS))))
        return self.respond_with(factory())

    @staticmethod
    def scenario_names():
        return sorted(SCENARIOS)

    # -- 记录 -------------------------------------------------------------

    @property
    def requests(self):
        with self._lock:
            return list(self._requests)

    @property
    def last_request(self):
        with self._lock:
            return self._requests[-1] if self._requests else None

    def requests_for(self, path_prefix):
        return [item for item in self.requests if item.path.startswith(path_prefix)]

    def reset(self):
        """清空记录与脚本（不重启服务器；端口不变）。"""
        with self._lock:
            self._requests = []
            self._queue = []
            self._sticky = None
        return self

    # -- 内部 -------------------------------------------------------------

    def _record(self, request):
        with self._lock:
            self._requests.append(request)

    def _next_response(self, request):
        with self._lock:
            if self._queue:
                return self._queue.pop(0)
            sticky = self._sticky
        if sticky is not None:
            return sticky
        return self._default_response(request)

    def _default_response(self, request):
        """没脚本时按路由给合法规格的答案，让"正常路径"用例不用写任何脚本。"""
        path = request.path.split('?')[0]
        body = request.json if isinstance(request.json, dict) else {}
        if path == '/healthz':
            # 真机要求 **(open_id, label) 同时命中**（KS-SPEC §4.1）；替身也必须两样都有才回
            # `you_allowed=true`，否则 probe 漏发 X-KS-Label 的 bug 永远测不出来
            # （2026-12-01 圆桌 P0）。
            allowed = None
            if request.header('X-KS-Open-Id') and request.header('X-KS-Label'):
                allowed = True
            return Response(status=200, json_body=healthz_payload(you_allowed=allowed))
        if path == '/v1/retrieve':
            return Response(status=200, json_body=retrieve_payload(body.get('queries') or ()))
        if path == '/v1/usage':
            events = body.get('events') or []
            return Response(status=200, json_body=usage_payload(applied=len(events)))
        if path == '/v1/teachings' and request.method == 'POST':
            return Response(status=201, json_body={
                'ok': True, 'id': 'k-created', 'owner_open_id': DEFAULT_OPEN_ID,
                'owner_name': '示例成员'})
        if path.startswith('/v1/teachings/') and path.endswith('/revoke'):
            return Response(status=200, json_body={'ok': True, 'id': 'k-created',
                                                   'revoked_at_ms': 1730000000000})
        if path == '/v1/teachings' and request.method == 'GET':
            return Response(status=200, json_body={'ok': True, 'teachings': [], 'next_after': None})
        if path == '/v1/report':
            return Response(status=200, json_body={'ok': True, 'days': 30, 'tz': 'UTC',
                                                   'numbers': {}, 'signals': {}})
        return error_response(404, 'not_found')

    def _enter_handler(self):
        with self._lock:
            self._active_handlers += 1

    def _leave_handler(self):
        with self._lock:
            self._active_handlers -= 1
            self._handlers_done.notify_all()


# ---------------------------------------------------------------------------
# 客户端助手（不需要 requests 库）
# ---------------------------------------------------------------------------


def _parse_json(raw):
    try:
        return json.loads(raw.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return None


def http_json(method, url, payload=None, headers=None, timeout=5.0):
    """发一次请求，返回 ``HTTPResult``；4xx/5xx 不抛异常（超时/连接失败才抛）。"""
    data = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    request = urllib.request.Request(url, data=data, method=method.upper())
    request.add_header('Content-Type', 'application/json; charset=utf-8')
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            return HTTPResult(response.status, {key: value for key, value in response.headers.items()}, raw)
    except urllib.error.HTTPError as error:
        raw = error.read()
        return HTTPResult(error.code, {key: value for key, value in (error.headers or {}).items()}, raw)


def free_port():
    """拿一个**现在没有监听者**的端口（关掉 socket 再用），用于"连接被拒"场景。

    有极小概率被别的进程抢到；用例里只断言"连不上"，抢到了也只是偶发假阴性，不会假阳性。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def dead_url(path='/healthz'):
    return 'http://127.0.0.1:%d%s' % (free_port(), path)


# ---------------------------------------------------------------------------
# pytest fixture
# ---------------------------------------------------------------------------


@pytest.fixture()
def ks():
    """已启动的假 KS；用例结束一定关掉（含处理线程）。"""
    double = KSDouble().start()
    try:
        yield double
    finally:
        double.stop()


# ---------------------------------------------------------------------------
# 自测：跑 `pytest tests/ks_double.py -q` 覆盖全部注入能力
# ---------------------------------------------------------------------------


def test_fixture_serves_valid_retrieve_and_records_request(ks):
    headers = {'X-KS-Open-Id': DEFAULT_OPEN_ID, 'X-KS-Label': DEFAULT_LABEL,
               'X-KS-Client-Req-Id': DEFAULT_CLIENT_REQ_ID}
    payload = {'queries': [{'event_ref': 'evt-0001', 'text': '包装尺寸表在哪'}]}
    result = http_json('POST', ks.url('/v1/retrieve'), payload, headers=headers)
    assert result.status == 200
    assert list(result.json['results']) == ['evt-0001']
    assert result.json['budget_exhausted'] == []
    assert result.json['api'] == '1'
    recorded = ks.last_request
    assert recorded.method == 'POST' and recorded.path == '/v1/retrieve'
    assert recorded.header('x-ks-open-id') == DEFAULT_OPEN_ID
    assert recorded.header('X-KS-LabEl') == DEFAULT_LABEL
    assert recorded.json['queries'][0]['event_ref'] == 'evt-0001'
    assert recorded.body == json.dumps(payload, ensure_ascii=False).encode('utf-8')


@pytest.mark.parametrize('status', ERROR_STATUSES)
def test_error_status_and_envelope(ks, status):
    ks.apply_scenario('http_%d' % status)
    result = http_json('POST', ks.url('/v1/retrieve'), {'queries': []})
    assert result.status == status
    assert result.json['ok'] is False
    assert result.error_code == {
        400: 'bad_request', 401: 'unauthorized', 403: 'not_allowed', 413: 'too_large',
        429: 'rate_limited', 500: 'internal', 503: 'unavailable',
    }[status]


def test_slow_response_injects_delay(ks):
    ks.respond_with(Response(status=200, json_body=retrieve_payload(), delay_ms=250))
    started = time.monotonic()
    result = http_json('POST', ks.url('/v1/retrieve'), {'queries': []}, timeout=5.0)
    elapsed = time.monotonic() - started
    assert result.status == 200
    assert elapsed >= 0.20, '延迟没生效：%.3fs' % elapsed


def test_slow_response_trips_client_read_timeout(ks):
    ks.respond_with(Response(status=200, json_body=retrieve_payload(), delay_ms=400))
    with pytest.raises((socket.timeout, urllib.error.URLError, TimeoutError)):
        http_json('POST', ks.url('/v1/retrieve'), {'queries': []}, timeout=0.10)
    assert ks.last_request is not None, '超时前请求应该已经到达服务端'


def test_bad_json_body_is_observable(ks):
    ks.apply_scenario('bad_json')
    result = http_json('POST', ks.url('/v1/retrieve'), {'queries': []})
    assert result.status == 200
    assert result.json is None
    assert result.raw == b'{"ok":true,"results":{'


def test_missing_fields_body(ks):
    ks.apply_scenario('missing_fields')
    result = http_json('POST', ks.url('/v1/retrieve'), {'queries': []})
    assert result.status == 200 and result.json == {'ok': True}
    assert 'results' not in result.json


def test_partial_results_budget_exhausted(ks):
    ks.apply_scenario('partial_results')
    payload = {'queries': [{'event_ref': 'evt-0001', 'text': '甲'},
                           {'event_ref': 'evt-0002', 'text': '乙'}]}
    result = http_json('POST', ks.url('/v1/retrieve'), payload)
    assert result.status == 200
    assert result.json['budget_exhausted'] == ['evt-0002']
    assert list(result.json['results']) == ['evt-0001']


@pytest.mark.parametrize('allowed', [True, False])
def test_you_allowed_reflects_scenario(ks, allowed):
    # 预设响应是"粘性"的：它模拟的是 KS 对这个请求给出的答案本身，
    # 所以匿名请求也会拿到同一份（这也是为什么"省略 you_allowed"由默认路由那条用例钉）。
    ks.apply_scenario('you_allowed_%s' % ('true' if allowed else 'false'))
    with_header = http_json('GET', ks.url('/healthz'), headers={'X-KS-Open-Id': DEFAULT_OPEN_ID})
    assert with_header.status == 200
    assert with_header.json['you_allowed'] is allowed


def test_default_healthz_omits_you_allowed_without_header(ks):
    anonymous = http_json('GET', ks.url('/healthz'))
    assert anonymous.status == 200 and anonymous.json['ok'] is True
    assert 'you_allowed' not in anonymous.json
    identified = http_json('GET', ks.url('/healthz'), headers={'X-KS-Open-Id': DEFAULT_OPEN_ID})
    assert identified.json['you_allowed'] is True


def test_script_queue_returns_responses_in_order(ks):
    ks.script(error_response(503, 'unavailable'), Response(status=200, json_body=retrieve_payload()))
    first = http_json('POST', ks.url('/v1/retrieve'), {'queries': []})
    second = http_json('POST', ks.url('/v1/retrieve'), {'queries': []})
    third = http_json('POST', ks.url('/v1/retrieve'), {'queries': []})
    assert (first.status, first.error_code) == (503, 'unavailable')
    assert second.status == 200 and second.json['ok'] is True
    assert third.status == 200, '队列用完后应回落到默认正常响应'
    assert len(ks.requests) == 3


def test_usage_endpoint_default_and_recording(ks):
    payload = {'phase': 'injected', 'events': [{'event_ref': 'evt-0001', 'teaching_ids': ['k-note0']}]}
    result = http_json('POST', ks.url('/v1/usage'), payload)
    assert result.status == 200 and result.json == {'ok': True, 'applied': 1, 'rejected': 0}
    assert ks.last_request.path == '/v1/usage'
    assert ks.last_request.json['events'][0]['teaching_ids'] == ['k-note0']


def test_drop_closes_without_response(ks):
    ks.respond_with(Response(status=200, json_body=retrieve_payload(), drop=True))
    with pytest.raises((http.client.HTTPException, ConnectionError, urllib.error.URLError, OSError)):
        http_json('POST', ks.url('/v1/retrieve'), {'queries': []})
    assert ks.last_request is not None


def test_connection_refused_helper_is_unreachable():
    with pytest.raises(urllib.error.URLError):
        http_json('GET', dead_url('/healthz'), timeout=0.5)


def test_scenarios_are_catalogued_and_parameterizable():
    names = KSDouble.scenario_names()
    assert len(names) >= 12
    for required in ('ok', 'slow_400ms', 'bad_json', 'missing_fields', 'partial_results',
                     'you_allowed_true', 'you_allowed_false'):
        assert required in names
    for status in ERROR_STATUSES:
        assert 'http_%d' % status in names


def test_reset_clears_records_but_keeps_port(ks):
    port = ks.port
    http_json('GET', ks.url('/healthz'))
    assert len(ks.requests) == 1
    ks.reset()
    assert ks.requests == [] and ks.port == port
    http_json('GET', ks.url('/healthz'))
    assert len(ks.requests) == 1


def test_stop_releases_port_and_listener(ks):
    url = ks.url('/healthz')
    http_json('GET', url)
    ks.stop()
    with pytest.raises(urllib.error.URLError):
        http_json('GET', url, timeout=0.5)
    ks.start()  # teardown 仍会再 stop 一次：必须幂等
