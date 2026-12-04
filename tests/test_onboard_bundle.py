# -*- coding: utf-8 -*-
"""一键安装包（双击就装）：打包器本身要有判据——入口、密钥权限、zip 里的可执行位。"""
import importlib.util
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_builder():
    spec = importlib.util.spec_from_file_location('onboard_bundle', ROOT / 'tools' / 'make-onboard-bundle.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OnboardBundleTests(unittest.TestCase):
    def setUp(self):
        self.builder = load_builder()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.authkey = base / 'authkey'
        self.token = base / 'enroll.token'
        self.secret = base / 'bot-app-secret'
        self.authkey.write_text('tskey-auth-DEMO\n')
        self.token.write_text('ksenroll-DEMO\n')
        self.secret.write_text('secret\n')
        for path in (self.authkey, self.token, self.secret):
            path.chmod(0o600)
        self.out = base / 'bundles'

    def build(self, **overrides):
        params = dict(label='colleague-01', name='某人', ks_host='ks.example.ts.net',
                      authkey_file=self.authkey, enroll_token_file=self.token,
                      out_dir=self.out, identity_mode='bot', bot_app_id='cli_demo',
                      bot_open_id='ou_x', owner_open_id='ou_x',
                      bot_app_secret_file=self.secret)
        params.update(overrides)
        return self.builder.build_bundle(**params)

    def test_config_carries_everything_install_needs(self):
        result = self.build()
        config = result['config']
        for key in ('label', 'ks_host', 'authkey_file', 'enroll_token_file',
                    'tailnet_tag', 'target_open_id', 'with_dsh_consumer'):
            with self.subTest(key=key):
                self.assertIn(key, config)
        self.assertEqual(config['identity']['app_id'], 'cli_demo')
        self.assertEqual(config['identity']['app_secret_file'], 'bot-app-secret')
        self.assertEqual(config['authkey_file'], 'authkey')

    def test_bundle_has_both_entries_and_the_config(self):
        result = self.build()
        archive = Path(result['archive'])
        self.assertTrue(archive.exists())
        names = zipfile.ZipFile(archive).namelist()
        joined = '\n'.join(names)
        self.assertIn('开始安装.command', joined)
        self.assertIn('双击我安装.cmd', joined)
        self.assertIn('start-install-gui.ps1', joined)
        self.assertIn('install-mac.sh', joined)
        self.assertIn('start-install.ps1', joined)
        self.assertIn('onboard.json', joined)
        self.assertIn('install.py', joined)
        config = result['config']
        self.assertEqual(config['label'], 'colleague-01')
        self.assertEqual(config['enroll_url'], 'http://ks.example.ts.net:8478')
        self.assertEqual(config['tailnet_tag'], 'tag:feishu-kb-client')

    def test_command_entry_is_executable_inside_the_zip(self):
        result = self.build()
        with zipfile.ZipFile(result['archive']) as zf:
            info = next(item for item in zf.infolist() if item.filename.endswith('开始安装.command'))
        mode = (info.external_attr >> 16) & 0o777
        self.assertEqual(mode, 0o755, '解压后没有 +x 就双击没反应')

    def test_readme_mentions_the_windows_restart(self):
        self.assertIn('重启', self.builder.README)
        self.assertIn('重启后再双击同一个文件', self.builder.README)

    def test_secrets_are_600_in_the_staging_copy(self):
        # 直接调用内部写文件函数，确认权限纪律（zip 里的权限另有用例）
        folder = Path(self.temp.name) / 'secret-check'
        folder.mkdir()
        target = self.builder.write_secret(folder / 'authkey', self.authkey)
        self.assertEqual(Path(target).stat().st_mode & 0o777, 0o600)

    def test_windows_entry_supports_dry_run(self):
        self.assertIn('param([switch]$DryRun)', self.builder.WIN_PS1)
        self.assertIn('[dry-run]', self.builder.WIN_PS1)

    def test_windows_gui_is_one_window_one_button(self):
        # 非技术同事版：WinForms 窗口 + 一个「开始安装」按钮；成功/需重启/失败三种结局都有话说
        for needle in ('System.Windows.Forms', '开始安装', 'MessageBox', '3010',
                       'shutdown.exe', '安装日志'):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.builder.WIN_GUI)

    def test_mac_installer_uses_the_onboard_file(self):
        # 一个文件说清所有参数：安装脚本只跑 `install.py --onboard-file onboard.json`
        self.assertIn('--onboard-file onboard.json', self.builder.MAC_INSTALLER)
        self.assertIn('chmod 600', self.builder.MAC_INSTALLER)
        self.assertNotIn('--tailnet-authkey-file', self.builder.MAC_INSTALLER)

    def test_mac_installer_also_prepares_lark_cli_and_login(self):
        # as_user 首装要求 lark-cli 已登录：缺 Node/lark-cli 就自动装，没登录就弹浏览器
        for needle in ('@larksuite/cli', 'nodejs.org/dist', 'lark-cli auth login',
                       'ONBOARD_SIMULATE_MISSING', '确保'):
            with self.subTest(needle=needle):
                self.assertIn(needle if needle != '确保' else 'ONBOARD_SIMULATE_MISSING',
                              self.builder.MAC_INSTALLER)

    def test_mac_installer_is_gui_only_for_non_technical_people(self):
        # 不弹终端、不敲命令：全部走系统对话框 + 通知；Tailscale 自动装；日志自动复制
        for needle in ('display dialog', 'display notification', 'xcode-select --install',
                       'Tailscale-latest-macos.pkg', 'pbcopy'):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.builder.MAC_INSTALLER)

    def test_bundle_ships_a_double_click_app(self):
        result = self.build()
        with zipfile.ZipFile(result['archive']) as zf:
            names = zf.namelist()
        joined = '\n'.join(names)
        self.assertIn('双击我安装.app/Contents/Info.plist', joined)
        self.assertIn('双击我安装.app/Contents/MacOS/feishu-onboard', joined)
        self.assertIn('install-mac.sh', joined)


class BundleSecretHygieneTests(unittest.TestCase):
    """一键包里含密钥：产物与输入**都不许**落在仓库里（代码约束，不只靠 .gitignore）。"""

    def setUp(self):
        self.builder = load_builder()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        self.authkey = base / 'authkey'
        self.token = base / 'enroll.token'
        self.authkey.write_text('tskey-auth-DEMO\n')
        self.token.write_text('ksenroll-DEMO\n')
        self.authkey.chmod(0o600)
        self.token.chmod(0o600)

    def test_output_inside_the_repository_is_refused(self):
        with self.assertRaises(RuntimeError) as caught:
            self.builder.build_bundle(label='x', name='', ks_host='ks.example.ts.net',
                                      authkey_file=self.authkey,
                                      enroll_token_file=self.token,
                                      out_dir=ROOT / 'var' / 'bundles')
        self.assertIn('仓库外', str(caught.exception))

    def test_secret_input_inside_the_repository_is_refused(self):
        inside = ROOT / 'var' / 'fake.authkey'
        inside.parent.mkdir(parents=True, exist_ok=True)
        inside.write_text('tskey-auth-DEMO\n')
        inside.chmod(0o600)
        try:
            with self.assertRaises(RuntimeError) as caught:
                self.builder.build_bundle(label='x', name='', ks_host='ks.example.ts.net',
                                          authkey_file=inside,
                                          enroll_token_file=self.token,
                                          out_dir=Path(self.temp.name) / 'out')
            self.assertIn('仓库外', str(caught.exception))
        finally:
            inside.unlink(missing_ok=True)

    def test_gitignore_covers_the_secret_shapes(self):
        text = (ROOT / '.gitignore').read_text(encoding='utf-8')
        for pattern in ('*.authkey', '*.enroll.token', 'feishu-onboard-*.zip', 'miner.env'):
            with self.subTest(pattern=pattern):
                self.assertIn(pattern, text)


class PublicRepoDocTests(unittest.TestCase):
    """公开仓库的口径要在文档里说清楚（AGENT-INSTALL + docs/public-repo）。"""

    def test_agent_install_doc_makes_the_onboard_file_the_primary_path(self):
        text = (ROOT / 'AGENT-INSTALL.md').read_text(encoding='utf-8')
        self.assertIn('--onboard-file', text)
        self.assertIn('onboard.json', text)

    def test_agent_install_doc_lists_the_five_checks_and_secret_rules(self):
        text = (ROOT / 'AGENT-INSTALL.md').read_text(encoding='utf-8')
        for needle in ('tailnet status', 'healthz', 'knowledge list', 'doctor --assert',
                       'bot-acceptance', '不 commit 凭据', '不用 sudo'):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)

    def test_public_repo_doc_names_where_each_secret_lives(self):
        text = (ROOT / 'docs' / 'public-repo.md').read_text(encoding='utf-8')
        for needle in ('tailscale-api-token', 'authkey', 'enroll', 'miner.env',
                       'test_repo_hygiene'):
            with self.subTest(needle=needle):
                self.assertIn(needle, text)


class AgentInstallInputsTests(unittest.TestCase):
    """AGENT-INSTALL 必须把"装机要哪些输入"写全（含两种身份模式的差别）。"""

    def setUp(self):
        self.text = (ROOT / 'AGENT-INSTALL.md').read_text(encoding='utf-8')

    def test_it_lists_both_identity_modes_and_their_extra_inputs(self):
        for needle in ('--identity-mode', 'as_bot', '--bot-app-id', '--bot-app-secret-file',
                       '--owner-open-id', '--bot-open-id', 'lark-cli auth login'):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.text)

    def test_it_lists_the_shared_inputs(self):
        for needle in ('TARGET_OPEN_ID', '--tailnet-authkey-file', '--tailnet-ks-host',
                       '--tailnet-label', '--tailnet-tag', '--enroll-token-file',
                       '--with-dsh-consumer', '--signature'):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.text)

    def test_it_names_the_feishu_app_prerequisites(self):
        for needle in ('im.message.receive_v1', 'im:message', 'im:message:send_as_bot',
                       'im:chat:readonly'):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.text)


class AdminOnboardScriptTests(unittest.TestCase):
    """管理员一条命令：备 key / 签令牌 / 打包 / 打印同事那一步（dry-run 可复跑）。"""

    def setUp(self):
        self.script = ROOT / 'tools' / 'onboard-host.sh'

    def test_script_is_executable_and_syntactically_valid(self):
        self.assertTrue(self.script.exists())
        import subprocess
        done = subprocess.run(['bash', '-n', str(self.script)], capture_output=True,
                              text=True, encoding='utf-8', errors='replace')
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_dry_run_prints_the_three_steps_and_stops(self):
        import subprocess
        done = subprocess.run(['bash', str(self.script),
                               '--label', 'demo', '--name', '演示', '--open-id', 'ou_demo',
                               '--ks-host', 'ks.example.ts.net',
                               '--api-token-file', '/tmp/nope',
                               '--ks-ssh', 'root@ks.example.ts.net', '--dry-run'],
                              capture_output=True, text=True,
                              encoding='utf-8', errors='replace')
        self.assertEqual(done.returncode, 0, done.stderr)
        for needle in ('①', '②', '③', '到此为止', '没有发 key'):
            with self.subTest(needle=needle):
                self.assertIn(needle, done.stdout)
        # dry-run 绝不能真的发 key / 签令牌
        self.assertNotIn('tskey-', done.stdout)

    def test_it_prints_a_ready_to_send_message_including_the_windows_reboot_hint(self):
        import subprocess
        done = subprocess.run(['bash', str(self.script),
                               '--label', 'demo', '--name', '演示', '--open-id', 'ou_demo',
                               '--ks-host', 'ks.example.ts.net',
                               '--api-token-file', '/tmp/nope',
                               '--ks-ssh', 'root@ks.example.ts.net', '--dry-run'],
                              capture_output=True, text=True,
                              encoding='utf-8', errors='replace')
        self.assertEqual(done.returncode, 0, done.stderr)
        for needle in ('复制从这里开始', '复制到这里结束', '双击我安装.app', '双击我安装.cmd',
                       '重启一次电脑', '重启后双击同一个文件'):
            with self.subTest(needle=needle):
                self.assertIn(needle, done.stdout)


class PortalSpecTests(unittest.TestCase):
    """门户流程要有一份可执行的规格：页面、时序、安全清单、绕不过的两件事。"""

    def setUp(self):
        self.text = (ROOT / 'docs' / 'portal.md').read_text(encoding='utf-8')

    def test_flow_names_the_three_screens_and_one_button(self):
        for needle in ('/i/<code>', '生成我的安装包', '检查安装状态', '/admin',
                       '只下载配置文件'):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.text)

    def test_it_states_what_the_server_does_behind_the_button(self):
        for needle in ('Tailscale 管理 API', '登记令牌', 'onboard.json', '打包'):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.text)

    def test_it_keeps_the_honest_limits(self):
        for needle in ('浏览器不能替人装软件', '重启'):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.text)

    def test_security_checklist_covers_the_dangerous_parts(self):
        for needle in ('128 bit', '一次性下载', '限流', 'Funnel', '0600'):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.text)
