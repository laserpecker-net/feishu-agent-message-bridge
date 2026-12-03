# -*- coding: utf-8 -*-
"""两台平台对"KS 怎么接"必须给同一个答案（2026-12-01 圆桌：Windows 入口没有 tailnet/enroll 路径）。

这里只做**静态形状检查**：PowerShell 逻辑没法在 mac 上真跑，但"参数存在且被透传到
setup.sh / upgrade.sh"这件事可以逐字钉住——缺了就会立刻红，而不是等同事装完才发现。
"""
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SETUP = REPO / 'dist' / 'wsl2' / 'setup.sh'
PS1 = REPO / 'dist' / 'wsl2' / 'install-windows.ps1'
UPGRADE = REPO / 'dist' / 'wsl2' / 'wsl' / 'upgrade.sh'
VERIFY = REPO / 'dist' / 'wsl2' / 'wsl' / 'verify.sh'

FLAGS = ('--tailnet-join', '--tailnet-ks-host', '--tailnet-label',
         '--tailnet-hostname', '--enroll', '--enroll-token-file', '--enroll-url')


class SetupPassthroughTests(unittest.TestCase):
    def test_setup_parses_every_installer_flag(self):
        text = SETUP.read_text(encoding='utf-8')
        for flag in FLAGS:
            self.assertIn(flag, text, 'setup.sh 不认 %s：Windows 平台就没有这条路' % flag)

    def test_setup_actually_forwards_them_to_install_py(self):
        text = SETUP.read_text(encoding='utf-8')
        self.assertIn('"${INSTALL_ARGS[@]}"', text,
                      'setup.sh 解析了参数却没传给 install.py')
        call = [line for line in text.splitlines() if 'install.py' in line and 'python3' in line]
        self.assertTrue(any('INSTALL_ARGS' in line for line in call),
                        'install.py 调用行没有带 INSTALL_ARGS')

    def test_setup_does_not_use_set_e_unfriendly_and_chain(self):
        """`set -e` 下 `[ cond ] && cmd` 条件为假会直接退出脚本（踩过一次）。"""
        text = SETUP.read_text(encoding='utf-8')
        for line in text.splitlines():
            stripped = line.strip()
            if 'INSTALL_ARGS+=' not in stripped:
                continue
            # 允许两种安全写法：`if ...; then INSTALL_ARGS+=(...)` 或缩进的续行（位于 if 体内）
            safe = stripped.startswith('if ') or stripped.startswith('INSTALL_ARGS+=')
            self.assertTrue(safe, '数组追加必须写在 if 里：%r' % stripped)

    def test_upgrade_script_forwards_extra_args(self):
        text = UPGRADE.read_text(encoding='utf-8')
        self.assertIn('INSTALL_EXTRA_ARGS', text)


class PowerShellParityTests(unittest.TestCase):
    def test_ps1_exposes_the_installer_flags(self):
        text = PS1.read_text(encoding='utf-8')
        self.assertIn('[switch]$TailnetJoin', text)
        for name in ('$TailnetKsHost', '$TailnetLabel', '$EnrollTokenFile'):
            self.assertIn(name, text, 'install-windows.ps1 缺参数 %s' % name)
        # 必须真的组装并传给 setup.sh（不是只声明）
        self.assertIn('function Get-TailnetSetupArgs', text)
        self.assertIn('(Get-TailnetSetupArgs)', text)

    def test_ps1_upgrade_path_passes_them_too(self):
        text = PS1.read_text(encoding='utf-8')
        self.assertIn('INSTALL_EXTRA_ARGS=', text, '升级路径也要透传，否则"修好了但升级后丢失"')


class VerifyKnowledgeTests(unittest.TestCase):
    def test_verify_checks_knowledge(self):
        text = VERIFY.read_text(encoding='utf-8')
        self.assertIn('knowledge', text)
        self.assertIn('VERDICT_PY', text)
        self.assertIn('feishu-bridge', text)
        # 没开 knowledge 不算失败，开了才必须通
        self.assertIn('not-enabled', text)
