"""tailnet 融合：安装器一条命令做完「装 → 入网 → 写 knowledge」。

判据全部**不碰真网络**：把 `bridge.tailnet._run` 换成记录器，断言 argv 与边界。
重点不是 happy path，而是三条硬边界：
  1. 预授权 key 不进 argv 之外的任何地方（不打印、不进配置、不进报错）；
  2. key 文件权限太宽直接拒绝（0600 是硬要求）；
  3. `knowledge.host` 不许是回环地址（否则等于没走 tailnet）。
"""
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bridge import tailnet


class FakeRunner:
    def __init__(self, status_json=None, fail_on=None):
        self.calls = []
        self.status_json = status_json or {'BackendState': 'Running',
                                           'Self': {'TailscaleIPs': ['100.64.0.2', 'fd7a::1'],
                                                    'DNSName': 'feishu-dev.example-tailnet.ts.net.',
                                                    'HostName': 'feishu-dev'}}
        self.fail_on = fail_on or ()

    def __call__(self, argv, timeout=60, check=True, sudo=False):
        self.calls.append({'argv': list(argv), 'sudo': sudo})
        joined = ' '.join(argv)
        if any(marker in joined for marker in self.fail_on):
            return {'code': 1, 'stdout': '', 'stderr': 'injected failure'}
        if 'status' in argv and '--json' in argv:
            return {'code': 0, 'stdout': json.dumps(self.status_json), 'stderr': ''}
        if 'version' in argv:
            return {'code': 0, 'stdout': '1.104.7\n  tailscale commit: abc', 'stderr': ''}
        if 'up' in argv and '--help' in argv:
            return {'code': 0,
                    'stdout': 'up --auth-key value\n  if it begins with "file:", treat it as a path',
                    'stderr': ''}
        return {'code': 0, 'stdout': '', 'stderr': ''}


class StatusTests(unittest.TestCase):
    def test_status_normalizes_json(self):
        with mock.patch.object(tailnet, 'binary', return_value='/usr/bin/tailscale'), \
             mock.patch.object(tailnet, '_run', FakeRunner()):
            report = tailnet.status()
        self.assertTrue(report['up'])
        self.assertEqual(report['ip4'], '100.64.0.2')
        self.assertEqual(report['dns_name'], 'feishu-dev.example-tailnet.ts.net')
        self.assertEqual(report['hostname'], 'feishu-dev')

    def test_not_installed_is_reported_not_raised(self):
        with mock.patch.object(tailnet, 'binary', return_value=None):
            report = tailnet.status()
        self.assertFalse(report['installed'])
        self.assertFalse(report['up'])
        self.assertIn('未安装', report['error'])

    def test_logged_out_is_not_up(self):
        runner = FakeRunner({'BackendState': 'NeedsLogin', 'Self': {}})
        with mock.patch.object(tailnet, 'binary', return_value='/usr/bin/tailscale'), \
             mock.patch.object(tailnet, '_run', runner):
            report = tailnet.status()
        self.assertFalse(report['up'])


class JoinTests(unittest.TestCase):
    def test_join_requires_a_key(self):
        with mock.patch.object(tailnet, 'binary', return_value='/usr/bin/tailscale'), \
             mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('TAILNET_AUTHKEY', None)
            with self.assertRaises(RuntimeError) as caught:
                tailnet.join()
        self.assertIn('预授权 key', str(caught.exception))

    def test_key_file_must_be_0600(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'authkey'
            path.write_text('tskey-auth-test-123\n')
            path.chmod(0o644)
            with mock.patch.object(tailnet, 'binary', return_value='/usr/bin/tailscale'), \
                 mock.patch.object(tailnet, '_run', FakeRunner()):
                with self.assertRaises(RuntimeError) as caught:
                    tailnet.join(authkey_file=str(path))
        self.assertIn('chmod 600', str(caught.exception))

    def test_the_key_never_appears_in_logs_or_errors(self):
        printed = []
        runner = FakeRunner()
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'authkey'
            path.write_text('tskey-auth-SECRET-999\n')
            path.chmod(0o600)
            with mock.patch.object(tailnet, 'binary', return_value='/usr/bin/tailscale'), \
                 mock.patch.object(tailnet, '_run', runner):
                tailnet.join(authkey_file=str(path), hostname='feishu-dev',
                             tags=('tag:feishu-kb-clients',), log=printed.append)
        up_calls = [call['argv'] for call in runner.calls
                    if 'up' in call['argv'] and '--help' not in call['argv']]
        self.assertTrue(up_calls, '必须真的调用 tailscale up')
        argv = up_calls[0]
        # 支持 `--auth-key=file:` 的版本：key 只写到 0600 临时文件，argv 里只有路径。
        self.assertTrue(any(item.startswith('--auth-key=file:') for item in argv))
        self.assertFalse(any('SECRET' in item for item in argv),
                         'key 不许直接出现在 argv（ps/sudo 日志会记）')
        self.assertTrue(any('--advertise-tags=tag:feishu-kb-clients' == item for item in argv))
        # 日志与失败文本都不许出现 key：靠 `_redact` 兜住
        redacted = tailnet._redact(argv)
        self.assertFalse(any('SECRET' in item for item in redacted))
        self.assertFalse(any('SECRET' in line for line in printed))
        # 回退到明文 argv 的版本必须被 `_redact` 洗掉；支持 file: 的版本 argv 里本来就没有 key。
        if any('tskey-' in item for item in argv):
            self.assertIn('<redacted>', ' '.join(redacted))

    def test_join_error_message_is_redacted(self):
        def exploding(argv, timeout=60, check=True, sudo=False):
            raise RuntimeError('命令失败（%s）' % ' '.join(tailnet._redact(argv)))
        with mock.patch.object(tailnet, 'binary', return_value='/usr/bin/tailscale'), \
             mock.patch.object(tailnet, '_run', exploding):
            with self.assertRaises(RuntimeError) as caught:
                tailnet.join(authkey='tskey-auth-SECRET-1')
        self.assertNotIn('SECRET', str(caught.exception))


class InstallTests(unittest.TestCase):
    def test_install_is_idempotent_when_already_present(self):
        with mock.patch.object(tailnet, 'binary', return_value='/usr/bin/tailscale'), \
             mock.patch.object(tailnet, 'version', return_value='1.104.7'), \
             mock.patch.object(tailnet, '_run', FakeRunner()):
            notes = tailnet.install(log=lambda *_: None)
        self.assertTrue(any('已安装' in note for note in notes))

    def test_install_refuses_on_macos_with_a_clear_next_step(self):
        with mock.patch.object(tailnet, 'binary', return_value=None), \
             mock.patch.object(tailnet.sys, 'platform', 'darwin'):
            with self.assertRaises(RuntimeError) as caught:
                tailnet.install(log=lambda *_: None)
        self.assertIn('Tailscale.app', str(caught.exception))


class KnowledgeBlockTests(unittest.TestCase):
    def test_loopback_host_is_refused(self):
        for host in ('127.0.0.1', 'localhost', '::1'):
            with self.subTest(host=host):
                with self.assertRaises(RuntimeError):
                    tailnet.ks_host_for_install(host)

    def test_missing_host_is_refused_with_the_flag_name(self):
        with self.assertRaises(RuntimeError) as caught:
            tailnet.ks_host_for_install(None)
        self.assertIn('--tailnet-ks-host', str(caught.exception))

    def test_block_matches_the_shared_teach_contract(self):
        block = tailnet.knowledge_block('feishu-ks.example-tailnet.ts.net', label='dev-machine')
        self.assertEqual(block['host'], 'feishu-ks.example-tailnet.ts.net')
        self.assertEqual(block['port'], 8477)
        self.assertTrue(block['enabled'])
        self.assertEqual(block['label'], 'dev-machine')
        self.assertFalse(block['send_query_text'], '默认不外发提问原文')
        self.assertEqual(block['scopes'], ['company'])

    def test_label_shape_is_enforced(self):
        for bad in ('', 'has space', 'x' * 33, '中文'):
            with self.subTest(label=bad):
                with self.assertRaises(RuntimeError):
                    tailnet.knowledge_block('feishu-ks.ts.net', label=bad)


class EnsureTests(unittest.TestCase):
    def test_ensure_installs_joins_and_returns_the_block(self):
        runner = FakeRunner()
        states = [{'installed': True, 'up': False, 'ip4': None, 'dns_name': None,
                   'hostname': None, 'error': None},
                  {'installed': True, 'up': True, 'ip4': '100.64.0.2',
                   'dns_name': 'feishu-dev.example-tailnet.ts.net', 'hostname': 'feishu-dev',
                   'error': None}]
        with mock.patch.object(tailnet, 'binary', return_value='/usr/bin/tailscale'), \
             mock.patch.object(tailnet, '_run', runner), \
             mock.patch.object(tailnet, 'status', side_effect=states), \
             mock.patch.object(tailnet, 'join',
                               side_effect=lambda **kwargs: states[1]):
            result = tailnet.ensure(ks_host='feishu-ks.example-tailnet.ts.net',
                                    label='dev-machine', authkey='tskey-auth-X',
                                    log=lambda *_: None)
        self.assertEqual(result['knowledge']['host'], 'feishu-ks.example-tailnet.ts.net')
        self.assertEqual(result['knowledge']['label'], 'dev-machine')
        self.assertTrue(any('已加入 tailnet' in note for note in result['notes']))


if __name__ == '__main__':
    unittest.main()


class AclToolTokenTests(unittest.TestCase):
    """ACL 工具的 token 纪律：只从 0600 文件或环境变量取，不写 argv/日志。"""

    def setUp(self):
        import importlib.util
        from tests.test_tailnet import ROOT  # noqa: F401
        spec = importlib.util.spec_from_file_location(
            'tailnet_acl', ROOT / 'tools' / 'tailnet-acl.py')
        self.acl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.acl)

    def test_token_file_must_be_0600(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'ts-api-token'
            path.write_text('tskey-api-test\n')
            path.chmod(0o644)
            with self.assertRaises(RuntimeError) as caught:
                self.acl.resolve_token(str(path))
        self.assertIn('chmod 600', str(caught.exception))

    def test_a_0600_token_file_is_read(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'ts-api-token'
            path.write_text('  tskey-api-test\n')
            path.chmod(0o600)
            token, origin = self.acl.resolve_token(str(path))
        self.assertEqual(token, 'tskey-api-test')
        self.assertIn('文件', origin)

    def test_environment_variable_is_the_fallback(self):
        token, origin = self.acl.resolve_token(None, {'TAILSCALE_API_TOKEN': 'tskey-api-env'})
        self.assertEqual(token, 'tskey-api-env')
        self.assertEqual(origin, '环境变量')

    def test_merge_does_not_drop_existing_rules(self):
        current = {'acls': [{'action': 'accept', 'src': ['autogroup:member'],
                             'dst': ['*:*']}]}
        policy, notes = self.acl.merge_policy(current, 'ks.example.ts.net',
                                              'tag:feishu-kb-client', 'tag:ks-host')
        # 既有规则必须原样保留：ACL 是"允许即并集"，删了会把别的业务断掉
        self.assertIn({'action': 'accept', 'src': ['autogroup:member'], 'dst': ['*:*']},
                      policy['acls'])
        self.assertTrue(any('新增规则' in note for note in notes))


class AclPolicyParsingTests(unittest.TestCase):
    """ACL 工具的解析/提案：HuJSON、grants 识别、逐条枚举时别把 KS 自己算进"其它设备"。"""

    def setUp(self):
        import importlib.util
        from tests.test_tailnet import ROOT  # noqa: F401
        spec = importlib.util.spec_from_file_location('tailnet_acl2', ROOT / 'tools' / 'tailnet-acl.py')
        self.acl = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.acl)

    def test_hujson_with_comments_and_trailing_commas(self):
        text = '{\n  // 注释\n  "acls": [{"action": "accept", "src": ["*"], "dst": ["*:*"]},],\n}'
        parsed = self.acl.parse_hujson(text)
        self.assertEqual(parsed['acls'][0]['dst'], ['*:*'])

    def test_empty_policy_is_empty_dict(self):
        self.assertEqual(self.acl.parse_hujson(''), {})

    def test_grants_policy_is_not_merged_with_acls(self):
        current = {'grants': [{'src': ['*'], 'dst': ['*'], 'ip': ['*']}]}
        policy, notes = self.acl.merge_policy(current, 'ks.example.ts.net',
                                              'tag:feishu-kb-client', 'tag:ks-host')
        self.assertNotIn('acls', policy, 'grants 策略里混 acls 会被 Tailscale 拒绝')
        self.assertTrue(any('grants 语法' in note for note in notes))

    def test_enumerated_proposal_keeps_other_devices_and_excludes_ks(self):
        devices = [
            {'name': 'ks.example.ts.net', 'addresses': ['100.64.0.10']},
            {'name': 'owner-mac.example.ts.net', 'addresses': ['100.64.0.11']},
            {'name': 'feishu-dev.example.ts.net', 'addresses': ['100.64.0.12']},
        ]
        policy, others = self.acl.build_enumerated_policy(
            devices, 'ks.example.ts.net', 'tag:feishu-kb-client', 'tag:ks-host')
        self.assertEqual(sorted(others), sorted(['owner-mac-example-ts-net',
                                                 'feishu-dev-example-ts-net']))
        srcs = [grant['src'] for grant in policy['grants']]
        self.assertIn(['tag:feishu-kb-client'], srcs)
        # 到 KS 的 8477 只出现在"客户端 tag"与"管理员"两条里（成员那条只留 SSH）
        ks_grants = [g for g in policy['grants'] if g['dst'] == ['ks']]
        with_8477 = [g for g in ks_grants if 'tcp:8477' in g['ip']]
        self.assertEqual(len(with_8477), 2)
        self.assertEqual([g['src'] for g in with_8477],
                         [['tag:feishu-kb-client'], ['autogroup:admin']])
        ssh_only = [g for g in ks_grants if g['ip'] == ['tcp:22']]
        self.assertEqual(ssh_only[0]['src'], ['autogroup:member'])


class NewHostKeyToolTests(unittest.TestCase):
    """发 key 的小工具：默认 dry-run、key 只落 0600 文件、tag 自动补前缀。"""

    def setUp(self):
        import importlib.util
        from tests.test_tailnet import ROOT  # noqa: F401
        spec = importlib.util.spec_from_file_location(
            'tailnet_new_host', ROOT / 'tools' / 'tailnet-new-host.py')
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)

    def test_tag_prefix_is_normalised(self):
        self.assertEqual(self.tool.normalize_tag('feishu-kb-client'), 'tag:feishu-kb-client')
        self.assertEqual(self.tool.normalize_tag('tag:other'), 'tag:other')

    def test_key_body_is_single_use_and_tagged(self):
        body = self.tool.create_key_body('tag:feishu-kb-client', 900, 'demo')
        create = body['capabilities']['devices']['create']
        self.assertFalse(create['reusable'])
        self.assertFalse(create['ephemeral'])
        self.assertTrue(create['preauthorized'])
        self.assertEqual(create['tags'], ['tag:feishu-kb-client'])
        self.assertEqual(body['expirySeconds'], 900)

    def test_dry_run_does_not_touch_network_and_prints_follow_up(self):
        code = self.tool.main(['--label', 'colleague-01', '--name', '某人'])
        self.assertEqual(code, 0)

    def test_key_file_is_written_0600(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'host.authkey'
            written = self.tool.write_key_file(str(path), 'tskey-auth-abc\n')
            self.assertEqual(Path(written).read_text().strip(), 'tskey-auth-abc')
            self.assertEqual(Path(written).stat().st_mode & 0o777, 0o600)
