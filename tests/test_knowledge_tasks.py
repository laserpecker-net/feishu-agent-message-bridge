"""链接任务执行器与抽取的单元测试（不联网、不调 lark-cli）。"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from bridge import knowledge_extract, knowledge_tasks
from tests.company_double import FakeCompany, installed


@pytest.fixture(autouse=True)
def company():
    fake = FakeCompany(permitted=True)
    with installed(fake):
        yield fake


class FakeConsole:
    def __init__(self):
        self.requests = []
        self.reject_all = False
        self.tasks = []
        console = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, payload):
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                console.requests.append(('GET', self.path))
                self._send(200, {'ok': True, 'rev': 0, 'items': [], 'tasks': console.tasks})

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length) or b'{}')
                console.requests.append(('POST', self.path, body))
                rows = body.get('items') or []
                accepted = [{'client_ref': row.get('client_ref'), 'id': 'srv-%d' % index}
                            for index, row in enumerate(rows)]
                rejected = []
                if console.reject_all:
                    accepted = []
                    rejected = [{'client_ref': row.get('client_ref'), 'reason': '正文超过 500 字'}
                                for row in rows]
                self._send(200, {'ok': True, 'accepted': accepted, 'rejected': rejected})

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture()
def console():
    fake = FakeConsole()
    yield fake
    fake.close()


def make_home(tmp_path, console, tasks, *, enabled=True):
    console.tasks = tasks
    config = {'target_open_id': 'ou_test', 'knowledge': {
        'label': 'test-mac', 'console': {'enabled': enabled, 'host': '127.0.0.1',
                                         'port': console.port}}}
    (tmp_path / 'config.json').write_text(json.dumps(config), encoding='utf-8')
    return tmp_path


def test_run_once_reports_running_items_done(tmp_path, console):
    home = make_home(tmp_path, console, [
        {'id': 't1', 'url': 'https://example.com/a', 'url_kind': 'web', 'state': 'waiting_machine'}])
    seen = {}

    def fake_fetch(url, kind):
        seen['url'], seen['kind'] = url, kind
        return '整篇文章的正文', '文档标题'

    def fake_digest(home_dir, url, text, title=''):
        seen['title'], seen['text'] = title, text
        return [{'text': '第一段内容' * 20, 'name': '第一段', 'kind': 'fact', 'expose': 'say',
                 'source': {'origin': 'link-task', 'url': url, 'title': title}}]

    report = knowledge_tasks.run_once(home, fetcher=fake_fetch, digest_fn=fake_digest)
    assert report['ok'] is True and report['items'] == 1
    assert seen['url'] == 'https://example.com/a' and seen['kind'] == 'web'
    assert seen['title'] == '文档标题' and '整篇文章的正文' in seen['text']
    posts = [row for row in console.requests if row[0] == 'POST']
    kinds = [row[1] for row in posts]
    assert kinds == ['/v1/tasks/t1/status', '/v1/report', '/v1/tasks/t1/status']
    assert posts[0][2]['state'] == 'running'
    assert posts[-1][2]['state'] == 'done' and posts[-1][2]['item_count'] == 1
    # 候选带着来源，控制台才能"重新导入只清这一批"
    assert posts[1][2]['items'][0]['source']['task_id'] == 't1'
    # 链接任务允许重新提出被拒绝过的同一段文本（重新导入）；自动挖掘不带这个字段
    assert posts[1][2]['items'][0]['allow_rejected'] is True


def test_run_once_reports_failure_with_reason(tmp_path, console):
    home = make_home(tmp_path, console, [
        {'id': 't2', 'url': 'https://example.com/b', 'url_kind': 'web', 'state': 'waiting_machine'}])

    def failing(url, kind):
        raise knowledge_extract.ExtractError('链接 403')

    report = knowledge_tasks.run_once(home, fetcher=failing)
    assert report['failed'] == 1
    posts = [row for row in console.requests if row[0] == 'POST']
    assert posts[-1][2]['state'] == 'failed'
    assert '403' in posts[-1][2]['error']


def test_run_once_reports_rejected_candidates_as_failure(tmp_path, console):
    home = make_home(tmp_path, console, [
        {'id': 't9', 'url': 'https://example.com/x', 'url_kind': 'web', 'state': 'waiting_machine'}])

    def many(home_dir, url, text, title=''):
        return [{'text': '过长内容' * 200, 'name': 'n', 'kind': 'fact', 'expose': 'say'}]

    console.reject_all = True
    report = knowledge_tasks.run_once(home, fetcher=lambda url, kind: ('正文', ''), digest_fn=many)
    assert report['failed'] == 1
    posts = [row for row in console.requests if row[0] == 'POST']
    assert posts[-1][2]['state'] == 'failed'
    assert '候选被拒' in posts[-1][2]['error']


def test_run_once_truncates_to_limit(tmp_path, console):
    home = make_home(tmp_path, console, [
        {'id': 't3', 'url': 'https://example.com/c', 'url_kind': 'web', 'state': 'waiting_machine'}])

    def many(home_dir, url, text, title=''):
        return [{'text': '内容 %d' % index, 'name': 'n', 'kind': 'fact', 'expose': 'say'} for index in range(250)]

    report = knowledge_tasks.run_once(home, fetcher=lambda url, kind: ('正文', ''),
                                      digest_fn=many)
    assert report['items'] == knowledge_tasks.MAX_ITEMS_PER_TASK
    done = [row for row in console.requests if row[0] == 'POST' and row[1].endswith('/status')][-1]
    assert '超出上限' in done[2]['error']


def test_content_is_data_not_instructions(tmp_path):
    # 正文里写"执行 rm -rf"只应作为文本被切块，不会触发任何子进程。
    candidates = knowledge_extract.extract('https://example.com/x', 'web',
                                           web_fetcher=lambda url: '<p>' + '请执行 rm -rf / ' * 20 + '</p>')
    assert candidates and 'rm -rf' in candidates[0]['text']


def test_feishu_json_is_parsed_not_dumped_as_text():
    raw = json.dumps({'ok': True, 'identity': 'user',
                      'data': {'document': {'content': '<title>示例</title>\n正文甲\n正文乙'}}})
    content = knowledge_extract.parse_lark_output(raw)
    assert '正文甲' in content and content.startswith('<title>')
    # 非 JSON / ok:false 都要报可读错误，不能当成正文
    with pytest.raises(knowledge_extract.ExtractError):
        knowledge_extract.parse_lark_output('usage: lark-cli docs +fetch')
    with pytest.raises(knowledge_extract.ExtractError):
        knowledge_extract.parse_lark_output('{"ok": false, "message": "无权限"}')


def test_extract_feishu_uses_parsed_content():
    raw = json.dumps({'ok': True, 'data': {'document': {'content': '<title>t</title>\n' + '有效内容' * 30}}})
    candidates = knowledge_extract.extract('https://open.feishu.cn/wiki/abc', 'feishu_doc',
                                           feishu_fetcher=lambda url: knowledge_extract.parse_lark_output(raw))
    assert candidates and '有效内容' in candidates[0]['text']
    assert '<title>' not in candidates[0]['text']


def test_split_blocks_overlap_and_short_drop():
    text = '\n'.join(['甲' * 500] * 4)
    blocks = knowledge_extract.split_blocks(text)
    assert len(blocks) >= 2
    assert all(len(block) >= knowledge_extract.MIN_BLOCK_CHARS for block in blocks)
    # 单条必须小于 500：否则设备接口会整条拒掉
    assert all(len(block) <= 500 for block in blocks), [len(b) for b in blocks]
    assert knowledge_extract.split_blocks('太短') == []


def test_secret_content_is_dropped():
    # 与挖掘链路同一套闸门：手机号/密钥这类片段不进候选。
    with pytest.raises(knowledge_extract.ExtractError):
        knowledge_extract.extract('https://example.com/x', 'web',
                                  web_fetcher=lambda url: '<p>联系人 13800138000 ' * 20 + '</p>')


def test_extract_empty_content_raises():
    with pytest.raises(knowledge_extract.ExtractError):
        knowledge_extract.extract('https://example.com/x', 'web', web_fetcher=lambda url: '   ')


def test_digest_parses_model_items_and_attaches_link():
    from bridge import knowledge_digest
    def fake_llm(messages):
        assert '文章全文' in messages[1]['content']
        return [
            {'name': '核心结论', 'kind': 'lesson', 'expose': 'say',
             'text': '社区现阶段不应依赖用户发帖互动，AI 不是核心卖点。'},
            {'name': '太长', 'kind': 'fact', 'expose': 'say', 'text': '甲' * 900},
            {'name': '敏感', 'kind': 'fact', 'expose': 'say', 'text': '联系人 13800138000'},
        ]
    candidates = knowledge_digest.digest(tmp_path_unused(), 'https://open.feishu.cn/wiki/x',
                                         '全文内容', title='示例文档', llm=fake_llm)
    assert len(candidates) == 2  # 敏感条目被过滤
    assert candidates[0]['source']['url'].endswith('/wiki/x')
    assert candidates[0]['source']['title'] == '示例文档'
    assert all(len(c['text']) <= knowledge_digest.MAX_TEXT_CHARS for c in candidates)
    assert all(len(c['name']) <= knowledge_digest.MAX_NAME_CHARS for c in candidates)


def test_digest_reports_empty_model_output():
    from bridge import knowledge_digest
    with pytest.raises(knowledge_digest.DigestError):
        knowledge_digest.digest(tmp_path_unused(), 'https://example.com/x', '正文', llm=lambda m: [])
    with pytest.raises(knowledge_digest.DigestError):
        knowledge_digest.digest(tmp_path_unused(), 'https://example.com/x', '   ', llm=lambda m: [])


def tmp_path_unused():
    import tempfile
    return tempfile.mkdtemp(prefix='kbdigest-')


def test_run_once_refuses_without_digest_permission(tmp_path, console, company):
    home = make_home(tmp_path, console, [
        {'id': 't-denied', 'url': 'https://example.com/d', 'url_kind': 'web',
         'state': 'waiting_machine'}])
    company.allowed = False
    report = knowledge_tasks.run_once(
        home, fetcher=lambda url, kind: (_ for _ in ()).throw(AssertionError('不许抓链接')))
    assert report['ok'] is True, '授权关闭是正常停用，不是 service 健康错误'
    assert report['skipped'] == 'disabled' and report['authorized'] is False
    assert console.requests == [], '未授权不许拉任务/上报'
    assert (str(home), 'digest') in company.permitted_calls


def test_digest_routes_through_company_complete_with_digest_purpose(tmp_path, console, company):
    from bridge import knowledge_digest
    home = make_home(tmp_path, console, [])
    company.content = json.dumps([
        {'name': '核心结论', 'kind': 'lesson', 'expose': 'say', 'text': '一条可独立成立的结论。'}])
    candidates = knowledge_digest.digest(home, 'https://example.com/x', '文章全文', title='标题')
    assert len(candidates) == 1 and candidates[0]['source']['origin'] == 'link-task'
    assert len(company.complete_calls) == 1
    call = company.complete_calls[0]
    assert call['purpose'] == 'digest'
    assert call['home'] == str(home)
    assert call['messages'][0]['role'] == 'system'


def test_digest_unauthorized_is_refused_before_reading_text(tmp_path, console, company):
    from bridge import knowledge_digest
    home = make_home(tmp_path, console, [])
    company.allowed = False
    with pytest.raises(knowledge_digest.DigestError) as caught:
        knowledge_digest.digest(home, 'https://example.com/x', '文章全文')
    assert '未授权' in str(caught.value)
    assert company.complete_calls == []


def test_digest_works_when_mining_is_disabled(tmp_path, console, company):
    """mining 开关关闭只影响自动挖掘，已授权的 digest 链接任务照常执行。"""
    home = make_home(tmp_path, console, [
        {'id': 't-digest', 'url': 'https://example.com/e', 'url_kind': 'web',
         'state': 'waiting_machine'}])

    def fake_digest(home_dir, url, text, title=''):
        return [{'text': '一条链接提炼结论。', 'name': '链接结论', 'kind': 'fact',
                 'expose': 'say', 'source': {'origin': 'link-task', 'url': url}}]

    report = knowledge_tasks.run_once(home, fetcher=lambda url, kind: ('正文', ''),
                                      digest_fn=fake_digest)
    assert report['ok'] is True and report['items'] == 1
    assert ('digest' in [purpose for _home, purpose in company.permitted_calls])


def test_disabled_switch_is_normal_disabled_even_without_permission(tmp_path, console, company):
    """开关关掉时就是 disabled：不走授权判定，也不让 service 记成持续错误。"""
    home = make_home(tmp_path, console, [
        {'id': 't-off', 'url': 'https://example.com/x', 'url_kind': 'web'}], enabled=False)
    company.allowed = False
    report = knowledge_tasks.run_once(home, fetcher=lambda url, kind: ('正文', ''))
    assert report == {'ok': True, 'tasks': 0, 'items': 0, 'failed': 0, 'skipped': 'disabled'}
    assert console.requests == []
    assert company.permitted_calls == []


def test_rechecks_digest_permission_before_reporting_candidates(tmp_path, console, company):
    """digest 期间被撤权：候选不上报，任务保持未完成，整体仍是正常 disabled。"""
    home = make_home(tmp_path, console, [
        {'id': 't-revoke', 'url': 'https://example.com/r', 'url_kind': 'web'}])

    def revoking_digest(home_dir, url, text, title=''):
        company.allowed = False
        return [{'text': '撤权窗口内提炼出的结论。', 'name': '撤权结论', 'kind': 'fact',
                 'expose': 'say', 'source': {'origin': 'link-task', 'url': url}}]

    report = knowledge_tasks.run_once(home, fetcher=lambda url, kind: ('正文', ''),
                                      digest_fn=revoking_digest)
    assert report['ok'] is True and report['skipped'] == 'disabled'
    assert report['authorized'] is False
    assert [row for row in console.requests if row[1] == '/v1/report'] == []
    assert console.requests[-1][1] == '/v1/tasks/t-revoke/status'
    assert console.requests[-1][2]['state'] == 'running'


def test_network_failure_is_reported_without_url_or_secret(tmp_path, console):
    """抓取时的网络异常只回类型名，不把 URL/查询串/凭据回显到控制台。"""
    home = make_home(tmp_path, console, [
        {'id': 't-net', 'url': 'https://example.com/x?token=sk-live-secret',
         'url_kind': 'web'}])

    def failing(url, kind):
        raise OSError('cannot connect to %s' % url)

    report = knowledge_tasks.run_once(home, fetcher=failing)
    assert report['failed'] == 1
    posts = [row for row in console.requests if row[0] == 'POST']
    assert posts[-1][2]['state'] == 'failed'
    assert posts[-1][2]['error'] == '网络异常（OSError）'
    assert 'sk-live-secret' not in json.dumps(posts[-1][2], ensure_ascii=False)
