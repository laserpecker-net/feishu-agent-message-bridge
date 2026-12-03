# -*- coding: utf-8 -*-
"""F-08 契约测试：``teach share/unshare/shared list`` 与 ``knowledge status/report/whoami``。

判据来源：``KS-SPEC.md`` §5.4–§5.6/§5.8、``KS-PROTOCOL.md`` §2B（分享路径）、§10（退出码：
只复用 0/2/4，不新增）、``PLAN-SHARED-TEACHINGS-v2.md`` §6.1（expose 语义：本地 know 要
``--make-say`` 才按 say 共享）。

两条硬规矩：

1. **离机是显式动作**：非 TTY 必须 ``--yes``；本地 ``know`` 条目要按 ``say`` 共享必须
   ``--make-say``——两者缺一个都不许发请求（宁可报错，也不靠默认动作把内容送出去）。
2. **失败可重放**：与 KS 交互失败写 ``teach_pending.jsonl`` 并退出码 4；``--replay`` 用同一
   请求体重放（同文由 KS 的 ``(scope,text_hash)`` 幂等去重），成功才删行。
"""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from bridge import cli, teach
from tests.ks_double import (
    DEFAULT_LABEL,
    DEFAULT_OPEN_ID,
    KSDouble,
    Response,
    error_response,
    free_port,
    healthz_payload,
    retrieve_payload,
)

NOW = 1_800_000_000.0


def run(func, home, argv):
    """跑一个 CLI 子命令，返回 ``(exit_code, stdout, stderr)``（``SystemExit`` 也算结果）。"""
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with redirect_stdout(out), redirect_stderr(err):
        try:
            code = func(home, list(argv)) or 0
        except SystemExit as exit_error:
            code = exit_error.code if isinstance(exit_error.code, int) else 1
    return code, out.getvalue(), err.getvalue()


class ShareCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.double = KSDouble().start()
        self.write_config()
        self.enable_teach()

    def tearDown(self):
        self.double.stop()
        self.temp.cleanup()

    # -- 夹具 ---------------------------------------------------------------

    def write_config(self, enabled=True, port=None):
        (self.home / 'config.json').write_text(json.dumps({
            'target_open_id': DEFAULT_OPEN_ID,
            'knowledge': {'enabled': bool(enabled),
                          'port': self.double.port if port is None else port,
                          'label': DEFAULT_LABEL, 'scopes': ['company']}}), encoding='utf-8')

    def enable_teach(self):
        (self.home / 'teach.json').write_text(json.dumps(
            {'schema': 1, 'enabled': True, 'chat_id': 'oc_self', 'max_entries': 200,
             'max_item_chars': 500, 'max_inject_chars': 4000}), encoding='utf-8')

    def add(self, kind, text, name, expose=None, message_id='om_t1'):
        return teach.append(self.home, teach.new_entry(
            kind, text, message_id, NOW, expose=expose, name=name))

    def pending_path(self):
        return self.home / 'teach_pending.jsonl'

    def pending_lines(self):
        if not self.pending_path().exists():
            return []
        return [json.loads(line) for line in
                self.pending_path().read_text(encoding='utf-8').splitlines() if line.strip()]

    def share(self, argv):
        return run(cli._teach, self.home, argv)

    def knowledge(self, argv):
        return run(cli._knowledge, self.home, argv)

    # -- 显式动作门槛 -------------------------------------------------------

    def test_know_entry_needs_make_say(self):
        self.add('fact', '预算口径以报价单为准', '预算口径')
        code, out, err = self.share(['share', '预算口径', '--yes'])
        self.assertEqual(code, 2)
        self.assertIn('--make-say', err)
        self.assertEqual(self.double.requests, [])  # 一个请求都没发

    def test_know_entry_with_make_say_is_shared_as_say(self):
        self.add('fact', '预算口径以报价单为准', '预算口径')
        code, out, _err = self.share(['share', '预算口径', '--make-say', '--yes'])
        self.assertEqual(code, 0, out)
        body = self.double.requests_for('/v1/teachings')[0].json
        self.assertEqual(body['expose'], 'say')
        self.assertEqual(body['kind'], 'fact')
        self.assertEqual(body['name'], '预算口径')
        self.assertEqual(body['scope'], 'company')
        for forbidden in ('open_id', 'label', 'origin', 'actor_open_id', 'owner_name'):
            self.assertNotIn(forbidden, body)

    def test_non_tty_requires_yes(self):
        self.add('principle', '先给结论再给过程', '汇报先给结论')
        code, _out, err = self.share(['share', '汇报先给结论'])
        self.assertEqual(code, 2)
        self.assertIn('--yes', err)
        self.assertEqual(self.double.requests, [])

    def test_unknown_entry_is_a_usage_error(self):
        code, _out, err = self.share(['share', '不存在的条目', '--yes'])
        self.assertEqual(code, 2)
        self.assertIn('没有这条教材', err)

    def test_bad_scope_is_rejected(self):
        self.add('principle', '先给结论再给过程', '汇报先给结论')
        code, _out, err = self.share(
            ['share', '汇报先给结论', '--scope', 'team', '--yes'])
        self.assertEqual(code, 2)
        self.assertIn('company', err)

    # -- 正常路径与 deduped ------------------------------------------------

    def test_share_success_prints_new_id(self):
        self.add('principle', '先给结论再给过程', '汇报先给结论')
        code, out, _err = self.share(['share', '汇报先给结论', '--yes'])
        self.assertEqual(code, 0, out)
        self.assertIn('已共享：k-created', out)
        self.assertEqual(self.pending_lines(), [])
        self.assertEqual(self.double.requests_for('/v1/teachings')[0].method, 'POST')

    def test_deduped_share_shows_owner_name(self):
        self.add('principle', '先给结论再给过程', '汇报先给结论')
        self.double.respond_with(Response(status=200, json_body={
            'ok': True, 'id': 'k-existing', 'deduped': True,
            'owner_open_id': DEFAULT_OPEN_ID, 'owner_name': '示例成员'}))
        code, out, _err = self.share(['share', '汇报先给结论', '--yes'])
        self.assertEqual(code, 0)
        self.assertIn('已存在 k-existing', out)
        self.assertIn('owner=示例成员', out)

    def test_source_option_is_parsed_and_sent(self):
        self.add('principle', '先给结论再给过程', '汇报先给结论')
        code, _out, _err = self.share([
            'share', '汇报先给结论', '--yes',
            '--source', 'feishu_doc:doc123:"新品上架 SOP":https://example.test/docx/x'])
        self.assertEqual(code, 0)
        source = self.double.requests_for('/v1/teachings')[0].json['source']
        self.assertEqual(source, {'kind': 'feishu_doc', 'ref': 'doc123',
                                  'title': '新品上架 SOP',
                                  'url': 'https://example.test/docx/x'})

    # -- 失败：落 pending + exit 4 -----------------------------------------

    def test_ks_unreachable_writes_pending_and_exits_4(self):
        self.add('principle', '先给结论再给过程', '汇报先给结论')
        self.write_config(port=free_port())  # 连接被拒
        code, _out, err = self.share(['share', '汇报先给结论', '--yes'])
        self.assertEqual(code, 4)
        self.assertIn('teach_pending.jsonl', err)
        lines = self.pending_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]['payload']['name'], '汇报先给结论')
        self.assertEqual(oct(self.pending_path().stat().st_mode & 0o777), '0o600')

    def test_ks_500_writes_pending(self):
        self.add('principle', '先给结论再给过程', '汇报先给结论')
        self.double.respond_with(error_response(500, 'internal'))
        code, _out, _err = self.share(['share', '汇报先给结论', '--yes'])
        self.assertEqual(code, 4)
        self.assertEqual(len(self.pending_lines()), 1)
        # 写操作对 5xx 会重试 2 次（PROTOCOL §1）→ 一共 3 个请求
        self.assertEqual(len(self.double.requests_for('/v1/teachings')), 3)

    def test_disabled_knowledge_is_exit_2_and_writes_no_pending(self):
        self.add('principle', '先给结论再给过程', '汇报先给结论')
        self.write_config(enabled=False)
        code, _out, err = self.share(['share', '汇报先给结论', '--yes'])
        self.assertEqual(code, 2)
        self.assertIn('没启用', err)
        self.assertEqual(self.pending_lines(), [])

    def test_share_pending_and_replay_idempotent(self):
        self.add('principle', '先给结论再给过程', '汇报先给结论')
        self.pending_path().write_text(json.dumps({
            'created_ms': 1, 'attempts': 1,
            'payload': {'scope': 'company', 'kind': 'principle',
                        'text': '先给结论再给过程', 'name': '汇报先给结论',
                        'expose': 'say', 'confidence': 1.0}}, ensure_ascii=False) + '\n',
            encoding='utf-8')
        self.double.respond_with(Response(status=200, json_body={
            'ok': True, 'id': 'k-existing', 'deduped': True,
            'owner_open_id': DEFAULT_OPEN_ID, 'owner_name': '示例成员'}))
        code, out, _err = self.share(['share', '--replay'])
        self.assertEqual(code, 0, out)
        self.assertIn('重放成功：k-existing（已存在）', out)
        self.assertEqual(self.pending_lines(), [])
        # 再放一次：没有待重放，退出 0（幂等）
        code2, out2, _err2 = self.share(['share', '--replay'])
        self.assertEqual(code2, 0)
        self.assertIn('没有待重放的分享', out2)

    def test_replay_keeps_failed_lines_and_exits_4(self):
        self.pending_path().write_text(json.dumps({
            'created_ms': 1, 'attempts': 0,
            'payload': {'scope': 'company', 'kind': 'principle', 'text': '先给结论再给过程',
                        'name': '汇报先给结论', 'expose': 'say', 'confidence': 1.0}})
            + '\n', encoding='utf-8')
        self.write_config(port=free_port())
        code, _out, _err = self.share(['share', '--replay'])
        self.assertEqual(code, 4)
        lines = self.pending_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]['attempts'], 1)
        self.assertEqual(lines[0]['last_error'], 'connect')


class UnshareAndListCase(ShareCase):
    def test_unshare_ok(self):
        code, out, _err = self.share(['unshare', 'k-3f2a', '--yes'])
        self.assertEqual(code, 0, out)
        self.assertIn('已撤回 k-3f2a', out)
        request = self.double.requests_for('/v1/teachings/')[0]
        self.assertEqual(request.path, '/v1/teachings/k-3f2a/revoke')

    def test_unshare_strips_ks_prefix(self):
        code, _out, _err = self.share(['unshare', 'ks:k-3f2a', '--yes'])
        self.assertEqual(code, 0)
        self.assertEqual(self.double.requests_for('/v1/teachings/')[0].path,
                         '/v1/teachings/k-3f2a/revoke')

    def test_unshare_404_is_exit_4(self):
        self.double.respond_with(error_response(404, 'not_found'))
        code, _out, err = self.share(['unshare', 'k-gone', '--yes'])
        self.assertEqual(code, 4)
        self.assertIn('已经不存在', err)

    def test_unshare_needs_ks_id(self):
        code, _out, err = self.share(['unshare', 't-0001', '--yes'])
        self.assertEqual(code, 2)
        self.assertIn('KS 条目 id', err)

    def test_shared_list_json(self):
        self.double.respond_with(Response(status=200, json_body={
            'ok': True, 'teachings': [
                {'id': 'k-1', 'kind': 'principle', 'expose': 'say', 'name': '口径',
                 'text': '价格以报价单为准', 'scope': 'company',
                 'source': {'kind': 'feishu_doc', 'title': '对外口径'}}],
            'next_after': None}))
        code, out, _err = self.share(['shared', 'list', '--json'])
        self.assertEqual(code, 0, out)
        payload = json.loads(out)
        self.assertEqual(payload['count'], 1)
        self.assertEqual(payload['teachings'][0]['id'], 'k-1')

    def test_shared_list_human(self):
        # 两条请求：列表 + /healthz（补总数）。sticky 响应会让 probe 拿到列表包，所以用 script。
        self.double.script(
            Response(status=200, json_body={
                'ok': True, 'teachings': [
                    {'id': 'k-1', 'kind': 'principle', 'expose': 'say', 'name': '口径',
                     'text': '价格以报价单为准', 'scope': 'company'}]}),
            Response(status=200, json_body=healthz_payload(company_entries=12)))
        code, out, _err = self.share(['shared', 'list'])
        self.assertEqual(code, 0)
        # 首行是"共 N 条（本页 M 条）"：N 来自 /healthz 的 company_entries（默认夹具 12）
        self.assertIn('公司共享教材共 12 条（本页 1 条', out)
        self.assertIn('价格以报价单为准', out)

    def test_shared_list_shows_total_and_pagination_hint(self):
        self.double.script(
            Response(status=200, json_body={
                'ok': True, 'next_after': 'cur1',
                'teachings': [
                    {'id': 'k-1', 'kind': 'principle', 'expose': 'say', 'name': '口径',
                     'text': '价格以报价单为准', 'scope': 'company'},
                    {'id': 'k-2', 'kind': 'fact', 'expose': 'know', 'name': '流程',
                     'text': '审批走 OA', 'scope': 'company'}]}),
            Response(status=200, json_body=healthz_payload(company_entries=168)))
        code, out, _err = self.share(['shared', 'list'])
        self.assertEqual(code, 0)
        self.assertIn('公司共享教材共 168 条（本页 2 条', out)
        self.assertIn('--after cur1', out)
        self.assertEqual(self.double.requests_for('/v1/teachings')[0].path,
                         '/v1/teachings?scope=company&limit=50')

    def test_shared_list_passes_limit_and_after(self):
        self.double.script(
            Response(status=200, json_body={
                'ok': True, 'teachings': [
                    {'id': 'k-9', 'kind': 'fact', 'expose': 'know', 'name': '流程',
                     'text': '审批走 OA', 'scope': 'company'}]}),
            Response(status=200, json_body=healthz_payload(company_entries=168)))
        code, out, _err = self.share(
            ['shared', 'list', '--limit', '200', '--after', 'cur1'])
        self.assertEqual(code, 0)
        path = self.double.requests_for('/v1/teachings')[0].path
        self.assertIn('limit=200', path)
        self.assertIn('after=cur1', path)
        self.assertNotIn('还有更多', out)

    def test_shared_list_json_carries_total_and_has_more(self):
        self.double.script(
            Response(status=200, json_body={
                'ok': True, 'next_after': 'cur2',
                'teachings': [
                    {'id': 'k-1', 'kind': 'fact', 'expose': 'know', 'name': '流程',
                     'text': '审批走 OA', 'scope': 'company'}]}),
            Response(status=200, json_body=healthz_payload(company_entries=168)))
        code, out, _err = self.share(['shared', 'list', '--json'])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload['total'], 168)
        self.assertTrue(payload['has_more'])
        self.assertEqual(payload['next_after'], 'cur2')
        self.assertEqual(payload['count'], 1)
        self.assertEqual(payload['rev'], 7)  # 列表响应没 rev 时用 /healthz 的 rev 补齐

    def test_shared_list_failure_is_exit_4(self):
        self.double.respond_with(error_response(503, 'unavailable'))
        code, _out, err = self.share(['shared', 'list'])
        self.assertEqual(code, 4)
        self.assertIn('unavailable', err)


class KnowledgeCommandCase(ShareCase):
    def test_knowledge_command_answers_three_questions(self):
        code, out, _err = self.knowledge(['status'])
        self.assertEqual(code, 0)
        self.assertIn('1) 远端能不能用', out)
        self.assertIn('2) 本轮注入与计量', out)
        self.assertIn('3) 下一步', out)
        self.assertIn('离机数据', out)

    def test_status_json_carries_three_questions_and_what_leaves(self):
        code, out, _err = self.knowledge(['status', '--json'])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        for key in ('state', 'until_ms', 'next_action', 'usage_lost_total',
                    'usage_suppressed', 'probe_ok', 'what_leaves'):
            self.assertIn(key, payload)
        self.assertEqual(len(payload['what_leaves']), 5)
        self.assertEqual(payload['pending_n'], 0)  # 积压待重放条数（F-07 的 knowledge-pending）

    def test_status_json_counts_pending_usage_rows(self):
        from bridge import knowledge_pending
        knowledge_pending.append(self.home, 'evt-1', ['k-1'], now_ms=1_800_000_000_000)
        code, out, _err = self.knowledge(['status', '--json'])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['pending_n'], 1)

    def test_status_when_disabled_says_how_to_enable(self):
        self.write_config(enabled=False)
        code, out, _err = self.knowledge(['status', '--json'])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload['state'], 'disabled')
        self.assertIn('未开启', payload['next_action'])

    def test_report_prints_numbers_and_signals(self):
        self.double.respond_with(Response(status=200, json_body={
            'ok': True, 'days': 30, 'tz': 'UTC',
            'numbers': {'stock': 12, 'added_30d': 4, 'reuse_all': 3,
                        'reuse_rounds_30d': 9, 'islands': 2, 'observing': 6},
            'signals': {'reuse_bidirectional': True, 'origin_count': 3,
                        'usage_rejected_total': 0},
            'recent': [{'id': 'k-9', 'name': '包装尺寸表', 'owner_name': '示例成员'}]}))
        code, out, _err = self.knowledge(['report'])
        self.assertEqual(code, 0, out)
        self.assertIn('存量 12', out)
        self.assertIn('双向性=True', out)
        self.assertIn('包装尺寸表', out)
        self.assertEqual(self.double.requests_for('/v1/report')[0].path,
                         '/v1/report?days=30')

    def test_report_json_is_machine_readable(self):
        self.double.respond_with(Response(status=200, json_body={
            'ok': True, 'days': 7, 'tz': 'UTC', 'numbers': {'stock': 1}, 'signals': {}}))
        code, out, _err = self.knowledge(['report', '--days', '7', '--json'])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['days'], 7)
        self.assertIn('stale', payload)

    def test_report_failure_is_exit_4(self):
        self.double.respond_with(error_response(500, 'internal'))
        code, _out, err = self.knowledge(['report'])
        self.assertEqual(code, 4)
        self.assertIn('internal', err)

    def test_whoami_prints_open_id_and_label(self):
        code, out, _err = self.knowledge(['whoami'])
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload['open_id'], DEFAULT_OPEN_ID)
        self.assertEqual(payload['label'], DEFAULT_LABEL)
        self.assertTrue(payload['enabled'])


class ExitCodeHygieneTests(unittest.TestCase):
    def test_only_documented_exit_codes_are_used(self):
        """PROTOCOL §10：不新增退出码。扫一眼 CLI 里所有 SystemExit 的数字实参。"""
        source = (REPO / 'bridge' / 'cli.py').read_text(encoding='utf-8')
        import re
        codes = set()
        for match in re.finditer(r'SystemExit\((\d+)\)', source):
            codes.add(int(match.group(1)))
        self.assertTrue(codes <= {0, 2, 4}, codes)


class ParseSourceTests(unittest.TestCase):
    def test_parses_full_form(self):
        self.assertEqual(cli._parse_source_option('feishu_doc:doccnX:"新品上架 SOP":https://x.test/a'),
                         {'kind': 'feishu_doc', 'ref': 'doccnX',
                          'title': '新品上架 SOP', 'url': 'https://x.test/a'})

    def test_parses_ref_only(self):
        self.assertEqual(cli._parse_source_option('feishu_doc:doccnX'),
                         {'kind': 'feishu_doc', 'ref': 'doccnX'})

    def test_empty_is_none(self):
        self.assertIsNone(cli._parse_source_option(''))
        self.assertIsNone(cli._parse_source_option(None))

    def test_malformed_raises(self):
        with self.assertRaises(ValueError):
            cli._parse_source_option('doccnX')


class LocalValidationRejectsWithoutPendingTests(ShareCase):
    """F-12/D4：参数不合法在**本地**拒绝——不发请求、不写 pending、退出码 2。

    审计证据（`docs/acceptance/contract-audit.md` D4）：这类 payload 送到 KS 必回 400，
    而旧的失败路径会把它写进 `teach_pending.jsonl`，重放同 payload 永远是 400 = 养一条毒行。
    """

    def test_source_title_too_long_rejected_locally(self):
        self.add('principle', '先给结论再给过程', '汇报先给结论')
        code, _out, err = self.share([
            'share', '汇报先给结论', '--yes',
            '--source', 'feishu_doc:doc1:"%s"' % ('标' * 41)])
        self.assertEqual(code, 2)
        self.assertIn('source.title', err)
        self.assertIn('40', err)
        self.assertEqual(self.double.requests, [])       # 一个字节都没发
        self.assertFalse(self.pending_path().exists())   # 也没进重放队列

    def test_source_bad_url_rejected_locally(self):
        self.add('principle', '先给结论再给过程', '汇报先给结论')
        code, _out, err = self.share([
            'share', '汇报先给结论', '--yes',
            '--source', 'feishu_doc:doc1:"标题":ftp://example.test/x'])
        self.assertEqual(code, 2)
        self.assertIn('http', err)
        self.assertEqual(self.double.requests, [])
        self.assertFalse(self.pending_path().exists())

    def test_replay_drops_locally_invalid_pending_row(self):
        """老版本写进来的毒行：重放时本地校验失败就丢弃，不留在队列里反复失败。"""
        self.pending_path().write_text(json.dumps({
            'created_ms': 1, 'attempts': 3,
            'payload': {'scope': 'company', 'kind': 'principle',
                        'text': '先给结论再给过程', 'name': '汇报先给结论',
                        'expose': 'say', 'confidence': 1.0,
                        'source': {'kind': 'feishu_doc', 'ref': 'd1',
                                   'title': '标' * 41}}}, ensure_ascii=False) + '\n',
            encoding='utf-8')
        code, out, _err = self.share(['share', '--replay'])
        self.assertEqual(code, 0, out)
        self.assertIn('丢弃不可重放的请求', out)
        self.assertFalse(self.pending_path().exists())
        self.assertEqual(self.double.requests, [])


class NestedSourceQualityTests(ShareCase):
    def test_nested_source_quality_is_sent_not_dropped(self):
        # §4.6：source.quality 是嵌套对象，客户端不能按"只留字符串"过滤掉
        self.double.respond_with(Response(
            status=201,
            json_body={'ok': True, 'id': 'k-q1', 'deduped': False,
                       'rev': 1, 'api': '1'}))
        from bridge import shared_teach
        source = {'kind': 'feishu_doc', 'ref': 'doc-1', 'title': '文档',
                  'quality': {'s_prime': 0.73, 'bucket': 'recommended',
                              'formula_ver': 'S2-2026-11-30',
                              'roi': {'value': 0.4, 'cost': 0.2, 'roi': 2.0,
                                      'tier': 'A', 'computed_at': 1,
                                      'profile_hash': 'abc123def456'}}}
        result = shared_teach.share_teaching(
            self.home, kind='fact', text='积分总公式：All=B旧+B新+Z-S。',
            name='积分总公式', expose='know', source=source)
        self.assertEqual(result.get('state'), 'ok', result)
        request = self.double.requests_for('/v1/teachings')[0]
        self.assertEqual(request.json['source']['quality'], source['quality'])

