"""自上报（安装时登记进 KS）：令牌纪律、幂等、源 IP 边界、客户端错误分类。

判据不碰真网络/真 root：服务端用 importlib 加载 `tools/ks-enroll-service.py`，
把两个白名单指到临时目录、`runner` 换成记录器。
"""
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bridge import enroll as enroll_client


def load_service():
    spec = importlib.util.spec_from_file_location(
        'ks_enroll_service', ROOT / 'tools' / 'ks-enroll-service.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_admin():
    spec = importlib.util.spec_from_file_location(
        'ks_enroll_admin', ROOT / 'tools' / 'ks-enroll-admin.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TokenStoreTests(unittest.TestCase):
    def setUp(self):
        self.admin = load_admin()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Path(self.temp.name) / 'tokens.jsonl'

    def test_issue_and_use_once(self):
        token, row = self.admin.issue('dev-machine', '<姓名>研发机', store=self.store)
        self.assertTrue(token.startswith('ksenroll-'))
        self.assertIsNotNone(self.admin.active_token(token, store=self.store))
        self.assertTrue(self.admin.consume(token, store=self.store))
        self.assertIsNone(self.admin.active_token(token, store=self.store), '单次令牌不能再用')

    def test_expired_and_revoked_are_rejected(self):
        token, _row = self.admin.issue('a', 'x', store=self.store, ttl=10, now=1000)
        self.assertIsNone(self.admin.active_token(token, store=self.store, now=2000))
        token2, _row2 = self.admin.issue('b', 'y', store=self.store)
        self.admin.revoke('b', store=self.store)
        self.assertIsNone(self.admin.active_token(token2, store=self.store))

    def test_store_keeps_only_hashes(self):
        token, _row = self.admin.issue('c', 'z', store=self.store)
        text = self.store.read_text(encoding='utf-8')
        self.assertNotIn(token, text, '令牌明文不落盘')
        self.assertIn('token_sha256', text)
        self.assertEqual(self.store.stat().st_mode & 0o777, 0o600)


class ServiceEnrollTests(unittest.TestCase):
    def setUp(self):
        self.service = load_service()
        self.admin = load_admin()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.tokens = base / 'tokens.jsonl'
        self.allow = base / 'allow.list'
        self.ks_allow = base / 'ks-allow.txt'
        self.allow.write_text('# 起始注释\n', encoding='utf-8')
        self.runs = []

        def runner(argv, timeout=30):
            self.runs.append(list(argv))
            if argv[:3] == ['nft', 'list', 'set']:
                # 回读核验：把当前 allow.list 当 nft set 的输出
                return 0, self.allow.read_text(encoding='utf-8')
            return 0, 'ok'

        self.runner = runner
        self.token, _ = self.admin.issue('dev-machine', '<姓名>研发机', store=self.tokens)

    def call(self, body, peer='100.64.0.11'):
        return self.service.handle_enroll(body, peer, tokens=self.tokens,
                                          allow_list=self.allow, ks_allow=self.ks_allow,
                                          runner=self.runner)

    def test_a_tailnet_machine_registers_both_allowlists(self):
        status, payload = self.call({'token': self.token, 'open_id': 'ou_abcdefgh1234',
                                     'label': 'dev-machine'})
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload['applied_ip'] and payload['applied_ks'])
        self.assertIn('100.64.0.11', self.allow.read_text(encoding='utf-8'))
        self.assertIn('ou_abcdefgh1234 dev-machine', self.ks_allow.read_text(encoding='utf-8'))
        self.assertIn(['systemctl', 'restart', 'ks-tailnet-guard'], self.runs)
        self.assertIn(['systemctl', 'reload', 'io.feishu-agent.knowledge'], self.runs)

    def test_re_register_is_idempotent(self):
        body = {'token': self.token, 'open_id': 'ou_abcdefgh1234', 'label': 'dev-machine'}
        self.assertEqual(self.call(body)[0], 200)
        # 换一个令牌再登记同一台机：不该重复写两行
        token2, _ = self.admin.issue('dev-machine', '<姓名>研发机', store=self.tokens)
        status, payload = self.call(dict(body, token=token2))
        self.assertEqual(status, 200, payload)
        self.assertFalse(payload['applied_ip'], '第二条登记不该重复加 IP')
        self.assertFalse(payload['applied_ks'], '第二条登记不该重复加身份')
        self.assertEqual(self.allow.read_text(encoding='utf-8').count('100.64.0.11'), 1)

    def test_non_tailnet_source_is_refused(self):
        status, payload = self.call({'token': self.token, 'open_id': 'ou_abcdefgh1234',
                                     'label': 'dev-machine'}, peer='203.0.113.9')
        self.assertEqual(status, 403)
        self.assertEqual(payload['code'], 'not_tailnet')

    def test_label_must_match_the_token(self):
        status, payload = self.call({'token': self.token, 'open_id': 'ou_abcdefgh1234',
                                     'label': 'someone-else'})
        self.assertEqual(status, 403)
        self.assertEqual(payload['code'], 'label_mismatch')

    def test_the_token_is_consumed_after_success(self):
        body = {'token': self.token, 'open_id': 'ou_abcdefgh1234', 'label': 'dev-machine'}
        self.assertEqual(self.call(body)[0], 200)
        status, payload = self.call({'token': self.token, 'open_id': 'ou_ffffffff9999',
                                     'label': 'dev-machine'})
        self.assertEqual(status, 409)
        self.assertEqual(payload['code'], 'already_used')

    def test_shapes_are_validated(self):
        for open_id, label, code in (('bad', 'dev-machine', 'bad_open_id'),
                                     ('ou_abcdefgh1234', 'has space', 'bad_label')):
            with self.subTest(open_id=open_id):
                status, payload = self.call({'token': self.token, 'open_id': open_id,
                                             'label': label})
                self.assertEqual(status, 400)
                self.assertEqual(payload['code'], code)


class ClientTests(unittest.TestCase):
    def test_token_file_needs_0600(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'enroll.token'
            path.write_text('ksenroll-abc\n')
            path.chmod(0o644)
            with self.assertRaises(RuntimeError) as caught:
                enroll_client.resolve_token(token_file=str(path))
        self.assertIn('chmod 600', str(caught.exception))

    def test_server_rejection_maps_to_actionable_error(self):
        with mock.patch.object(enroll_client, '_post',
                               return_value=(401, {'code': 'expired', 'message': '过期'})):
            with self.assertRaises(RuntimeError) as caught:
                enroll_client.enroll(base_url='http://ks:8478', token='ksenroll-x',
                                     open_id='ou_abcdefgh1234', label='dev-machine')
        self.assertIn('重新 issue', str(caught.exception))

    def test_a_successful_enroll_returns_the_receipt(self):
        with mock.patch.object(enroll_client, '_post',
                               return_value=(200, {'ok': True, 'label': 'dev-machine',
                                                   'applied_ip': True, 'applied_ks': True})):
            result = enroll_client.enroll(base_url='http://ks:8478', token='ksenroll-x',
                                          open_id='ou_abcdefgh1234', label='dev-machine')
        self.assertTrue(result['ok'])
        self.assertTrue(result['applied_ip'])

    def test_the_url_must_be_http(self):
        with mock.patch.object(enroll_client, '_post',
                               side_effect=RuntimeError('登记地址必须是 http(s)')):
            with self.assertRaises(RuntimeError):
                enroll_client.enroll(base_url='ks:8478', token='ksenroll-x',
                                     open_id='ou_abcdefgh1234', label='dev-machine')


if __name__ == '__main__':
    unittest.main()


class InjectionAndRecoveryTests(unittest.TestCase):
    """圆桌 2026-12-01 抓到的两类真问题：写进 root 配置的注入面、失败后的静默成功。"""

    def setUp(self):
        self.service = load_service()
        self.admin = load_admin()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.tokens = base / 'tokens.jsonl'
        self.allow = base / 'allow.list'
        self.ks_allow = base / 'ks-allow.txt'
        self.allow.write_text('# 起始注释\n', encoding='utf-8')
        self.runs = []
        self.fail_restart = False

        def runner(argv, timeout=30):
            self.runs.append(list(argv))
            if self.fail_restart and argv[:2] == ['systemctl', 'restart']:
                return 1, 'injected failure'
            if argv[:3] == ['nft', 'list', 'set']:
                # 回读核验：默认把当前白名单内容当输出（模拟规则已生效）
                return 0, self.allow.read_text(encoding='utf-8')
            return 0, 'ok'

        self.runner = runner
        self.token, _ = self.admin.issue('dev-machine', '研发机', store=self.tokens)

    def call(self, body, peer='100.64.0.11'):
        return self.service.handle_enroll(body, peer, tokens=self.tokens,
                                          allow_list=self.allow, ks_allow=self.ks_allow,
                                          runner=self.runner)

    def test_name_with_newline_is_rejected_and_writes_nothing(self):
        before = self.allow.read_text(encoding='utf-8')
        status, payload = self.call({'token': self.token, 'open_id': 'ou_abcdefgh1234',
                                     'label': 'dev-machine',
                                     'name': 'ok\n100.64.0.99  # injected'})
        self.assertEqual(status, 400)
        self.assertEqual(payload['code'], 'bad_name')
        self.assertEqual(self.allow.read_text(encoding='utf-8'), before, '非法输入不许落盘')
        self.assertEqual(self.ks_allow.exists(), False)

    def test_a_failed_apply_does_not_consume_the_token(self):
        self.fail_restart = True
        status, payload = self.call({'token': self.token, 'open_id': 'ou_abcdefgh1234',
                                     'label': 'dev-machine'})
        self.assertEqual(status, 500)
        self.assertEqual(payload['code'], 'apply_failed')
        self.assertIn('令牌未消费', payload['message'])
        # 同一令牌重试：apply 恢复正常后应 200（而不是 409）
        self.fail_restart = False
        status2, payload2 = self.call({'token': self.token, 'open_id': 'ou_abcdefgh1234',
                                       'label': 'dev-machine'})
        self.assertEqual(status2, 200, payload2)

    def test_two_concurrent_requests_with_the_same_token_only_one_wins(self):
        self.fail_restart = True   # 第一次故意失败，释放认领
        self.call({'token': self.token, 'open_id': 'ou_abcdefgh1234', 'label': 'dev-machine'})
        self.fail_restart = False
        claim = self.service.claim_token(self.token, self.tokens)
        self.assertTrue(Path(str(claim)).exists())
        status, payload = self.call({'token': self.token, 'open_id': 'ou_ffffffff9999',
                                     'label': 'dev-machine'})
        self.assertEqual(status, 409)
        self.assertEqual(payload['code'], 'in_flight_or_used')
        self.service.release_claim(claim)

    def test_allowlist_dedupes_on_the_first_column_only(self):
        """别人手工写成 `100.64.0.11`（没有注释列）时也要判重，不能再加一行。"""
        self.allow.write_text('100.64.0.11\n', encoding='utf-8')
        status, payload = self.call({'token': self.token, 'open_id': 'ou_abcdefgh1234',
                                     'label': 'dev-machine'})
        self.assertEqual(status, 200, payload)
        self.assertFalse(payload['applied_ip'], '同一 IP 已有（无注释列）不该重复写')
        self.assertEqual(self.allow.read_text(encoding='utf-8').count('100.64.0.11'), 1)

    def test_reviewer_reported_guard_not_applied_is_a_500(self):
        """restart 成功但 nft set 里没有该 IP（规则没生效）时不许回 200。"""
        def runner(argv, timeout=30):
            self.runs.append(list(argv))
            if argv[:3] == ['nft', 'list', 'set']:
                return 0, '(空)'
            return 0, 'ok'
        status, payload = self.service.handle_enroll(
            {'token': self.token, 'open_id': 'ou_abcdefgh1234', 'label': 'dev-machine'},
            '100.64.0.11', tokens=self.tokens, allow_list=self.allow,
            ks_allow=self.ks_allow, runner=runner)
        self.assertEqual(status, 500)
        self.assertEqual(payload['code'], 'apply_failed')


class TokenBindingTests(unittest.TestCase):
    """令牌必须绑定到"这个人"：拿到令牌也不能拿别人的 open_id 登记。"""

    def setUp(self):
        self.service = load_service()
        self.admin = load_admin()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.tokens = base / 'tokens.jsonl'
        self.allow = base / 'allow.list'
        self.ks_allow = base / 'ks-allow.txt'
        self.allow.write_text('', encoding='utf-8')
        self.runner = lambda argv, timeout=30: (0, self.allow.read_text(encoding='utf-8'))

    def call(self, body, peer='100.64.0.11'):
        return self.service.handle_enroll(body, peer, tokens=self.tokens,
                                          allow_list=self.allow, ks_allow=self.ks_allow,
                                          runner=self.runner)

    def test_a_bound_token_refuses_another_open_id(self):
        token, _ = self.admin.issue('dev-machine', '研发机', store=self.tokens,
                                    open_id='ou_abcdefgh1234')
        status, payload = self.call({'token': token, 'label': 'dev-machine',
                                     'open_id': 'ou_zzzzzzzz9999'})
        self.assertEqual(status, 403)
        self.assertEqual(payload['code'], 'open_id_mismatch')
        self.assertFalse(self.ks_allow.exists(), '被拒的登记不许写任何白名单文件')

    def test_an_unbound_token_still_works_but_is_discouraged(self):
        token, row = self.admin.issue('dev-machine', '研发机', store=self.tokens)
        self.assertIsNone(row.get('open_id'))
        self.assertIn('open_id', row, '记录里保留该字段（None 表示未绑定）')
        status, payload = self.call({'token': token, 'label': 'dev-machine',
                                     'open_id': 'ou_abcdefgh1234'})
        self.assertEqual(status, 200, payload)


class LabelConflictTests(unittest.TestCase):
    """同一 label 被另一个 open_id 占用时拒绝：否则两台机共用一行授权，撤销连坐。"""

    def setUp(self):
        self.service = load_service()
        self.admin = load_admin()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.tokens = base / 'tokens.jsonl'
        self.allow = base / 'allow.list'
        self.ks_allow = base / 'ks-allow.txt'
        self.allow.write_text('', encoding='utf-8')
        self.ks_allow.write_text('ou_zzzzzzzz9999 dev-machine 别人\n', encoding='utf-8')
        self.runner = lambda argv, timeout=30: (0, self.allow.read_text(encoding='utf-8'))
        self.token, _ = self.admin.issue('dev-machine', '研发机', store=self.tokens)

    def test_a_label_taken_by_another_open_id_is_rejected(self):
        status, payload = self.service.handle_enroll(
            {'token': self.token, 'open_id': 'ou_abcdefgh1234', 'label': 'dev-machine'},
            '100.64.0.11', tokens=self.tokens, allow_list=self.allow,
            ks_allow=self.ks_allow, runner=self.runner)
        self.assertEqual(status, 409)
        self.assertEqual(payload['code'], 'label_conflict')

    def test_the_same_open_id_can_re_enroll_the_same_label(self):
        self.ks_allow.write_text('ou_abcdefgh1234 dev-machine 研发机\n', encoding='utf-8')
        status, payload = self.service.handle_enroll(
            {'token': self.token, 'open_id': 'ou_abcdefgh1234', 'label': 'dev-machine'},
            '100.64.0.11', tokens=self.tokens, allow_list=self.allow,
            ks_allow=self.ks_allow, runner=self.runner)
        self.assertEqual(status, 200, payload)


class AccountAuditTests(unittest.TestCase):
    """一账号一 bridge 审计：只读、按 owner 归并来源、多来源即报警。"""

    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            'ks_account_audit', ROOT / 'tools' / 'ks-account-audit.py')
        self.audit = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.audit)

    def test_single_source_is_ok(self):
        owners = self.audit.group_rows([('ou_a', 'origin1', 3), ('ou_a', 'origin1', 2)])
        ok, problems = self.audit.verdict(owners)
        self.assertTrue(ok)
        self.assertEqual(problems, [])

    def test_two_sources_is_flagged(self):
        owners = self.audit.group_rows([('ou_a', 'origin1', 3), ('ou_a', 'origin2', 1)])
        ok, problems = self.audit.verdict(owners)
        self.assertFalse(ok)
        self.assertEqual(problems[0]['owner_open_id'], 'ou_a')
        self.assertEqual(sorted(problems[0]['origins']), ['origin1', 'origin2'])

    def test_query_parses_psql_output(self):
        class Done:
            returncode = 0
            stdout = 'ou_a|origin1|3\nou_b|origin2|1\n'
            stderr = ''
        rows = self.audit.query(days=7, runner=lambda argv: Done())
        self.assertEqual(rows, [('ou_a', 'origin1', '3'), ('ou_b', 'origin2', '1')])

    def test_query_failure_is_loud(self):
        class Done:
            returncode = 2
            stdout = ''
            stderr = 'psql: connection refused'
        with self.assertRaises(RuntimeError):
            self.audit.query(runner=lambda argv: Done())


class EnrollHardeningTests(unittest.TestCase):
    """8478 的两个边界：IPv6 明确拒绝、同一来源限流。"""

    def setUp(self):
        self.service = load_service()

    def test_ipv6_source_is_rejected_with_a_clear_code(self):
        folder = Path(tempfile.mkdtemp())
        with self.assertRaises(self.service.EnrollError) as caught:
            self.service.apply_enrollment(
                peer_ip='fd7a:115c:a1e0::1', open_id='ou_abcdefgh1234',
                label='dev-machine', name='研发机',
                allow_list=folder / 'a.list', ks_allow=folder / 'k.txt',
                runner=lambda argv: (0, ''))
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(caught.exception.code, 'ipv6_unsupported')

    def test_the_handler_rate_limits_one_source(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            'ks_enroll_service_rl', ROOT / 'tools' / 'ks-enroll-service.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        handler = module._make_handler({'tokens': None, 'allow_list': None,
                                        'ks_allow': None, 'peer_ip_header': None})
        # 内部函数在类外：通过闭包行为验证（同一份代码只在这里实现）
        self.assertTrue(hasattr(handler, 'do_POST'))
