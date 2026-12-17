"""worker 沙箱（2026-12-10）：profile 内容、端点解析、命令包装。

只测"生成出来的规则对不对"，真正把进程关进去的验收在真机 smoke（见 acceptance 文档）。
"""
import os
import tempfile
import unittest
from pathlib import Path

from bridge import workbench as wb


class SandboxProfileCases(unittest.TestCase):
    def test_profile_denies_credentials_and_ssh(self):
        text = wb.sandbox_profile('/tmp/home', '/tmp/work', '/tmp/dsh')
        for name in ('config.json', 'gateway-token', 'miner.env'):
            self.assertIn('/tmp/home/' + name, text)
        self.assertIn('.ssh', text)
        self.assertNotIn('(deny network*)', text, '没给端点时不该顺手关网（会卡死 worker）')

    def test_profile_does_not_pretend_to_isolate_network(self):
        # seatbelt 的 network-outbound 只认 * / localhost；具体 IP 会直接报错，
        # 所以这里明确不做网络隔离，避免生成一个连启动都失败的配置。
        text = wb.sandbox_profile('/tmp/home', '/tmp/work', '/tmp/dsh')
        self.assertNotIn('network-outbound', text)
        self.assertFalse(wb.SANDBOX_NETWORK_ISOLATION)

    def test_sandbox_argv_wraps_the_real_command(self):
        argv = wb.sandbox_argv(['/path/dsh', 'headless'], '/tmp/p.sb')
        self.assertEqual(argv[:3], ['sandbox-exec', '-f', '/tmp/p.sb'])
        self.assertEqual(argv[3:], ['/path/dsh', 'headless'])

    def test_config_switch_controls_the_cage(self):
        bench = wb.Workbench({'worker': {'sandbox': True}})
        self.assertTrue(bench._sandbox_enabled())
        off = wb.Workbench({})
        self.assertFalse(off._sandbox_enabled())

    def test_profile_file_is_written_0600(self):
        bench = wb.Workbench({'worker': {'sandbox': True}},
                             work_root='/tmp/home', workspace='/tmp/work')
        with tempfile.TemporaryDirectory() as temp:
            path = bench._sandbox_profile(temp)
            mode = os.stat(path).st_mode & 0o777
            self.assertEqual(mode, 0o600)
            self.assertIn('(version 1)', Path(path).read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
