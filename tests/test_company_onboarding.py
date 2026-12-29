"""公司个人版首装：零密钥通道、Windows 一键入口、OpenSSH 默认不装。

这里只测安装器/打包器的行为与文案，不读取任何真实通道文件内容，也不执行真实安装。
"""
import os
import re
import shlex
import subprocess
from pathlib import Path

import pytest

from tools import assistant_setup as setup

ROOT = Path(__file__).resolve().parent.parent
SETUP_SH = (ROOT / 'dist/wsl2/setup.sh').read_text(encoding='utf-8')
INSTALLER = (ROOT / 'dist/wsl2/install-windows.ps1').read_text(encoding='utf-8-sig')
PACK = (ROOT / 'dist/wsl2/pack-windows.sh').read_text(encoding='utf-8')
README = (ROOT / 'dist/wsl2/README.md').read_text(encoding='utf-8')


def test_explicit_company_channel_is_trimmed_and_never_parsed(tmp_path, monkeypatch):
    channel = tmp_path / 'company channel.json'
    channel.write_text('not json: install.py 负责严格校验，首装引导只定位路径\n', encoding='utf-8')
    monkeypatch.setenv(setup.CHANNEL_ENV, '  %s  ' % channel)
    assert setup.company_channel(tmp_path / 'home') == channel


def test_default_company_channel_uses_the_fixed_private_path(tmp_path, monkeypatch):
    monkeypatch.delenv(setup.CHANNEL_ENV, raising=False)
    home = tmp_path / 'home'
    home.mkdir()
    channel = home / setup.CHANNEL_NAME
    channel.write_text('{}', encoding='utf-8')
    assert setup.company_channel(home) == channel
    assert setup.channel_is_explicit() is False


def test_missing_explicit_channel_is_an_actionable_error(tmp_path, monkeypatch):
    monkeypatch.setenv(setup.CHANNEL_ENV, str(tmp_path / 'missing.json'))
    with pytest.raises(ValueError) as error:
        setup.company_channel(tmp_path)
    message = str(error.value)
    assert '公司模型通道' in message and 'IT' in message
    assert '不要复制同事' in message


def test_channel_must_not_be_a_symlink(tmp_path, monkeypatch):
    target = tmp_path / 'real.json'
    target.write_text('{}', encoding='utf-8')
    link = tmp_path / 'link.json'
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip('本机不支持符号链接')
    monkeypatch.setenv(setup.CHANNEL_ENV, str(link))
    with pytest.raises(ValueError, match='链接'):
        setup.company_channel(tmp_path)


def test_first_install_requires_channel_dsh_and_managed_credentials(tmp_path):
    # 核心回归：网关文件、DSH、DSH 受管凭据三者缺一不可；通用登录/环境变量不能顶替。
    channel = tmp_path / 'company.json'
    channel.write_text('{}', encoding='utf-8')
    assert setup.model_access_problem(channel, '/usr/local/bin/dsh', 'stored') is None
    for args in ((None, '/usr/local/bin/dsh', 'stored'),
                 (channel, None, 'stored'),
                 (channel, '/usr/local/bin/dsh', None),
                 (channel, '/usr/local/bin/dsh', 'env'),
                 (channel, '/usr/local/bin/dsh', 'dotenv')):
        message = setup.model_access_problem(*args)
        assert message and '公司个人版首装未就绪' in message
        assert '通用登录' in message and 'setup.log' in message
    assert '本人网关文件' in setup.model_access_problem(None, '/usr/local/bin/dsh', 'stored')
    assert 'DSH CLI' in setup.model_access_problem(channel, None, 'stored')
    assert '受管凭据' in setup.model_access_problem(channel, '/usr/local/bin/dsh', 'env')


def test_setup_script_passes_channel_path_without_reading_or_copying_it():
    assert setup.CHANNEL_ENV in SETUP_SH
    assert '.feishu-personal-agent-channel.json' in SETUP_SH
    assert "sed -e 's/^[[:space:]]*//'" in SETUP_SH
    assert 'export FEISHU_ASSISTANT_CHANNEL_FILE' in SETUP_SH
    assert '凭据由 DSH 引用' in SETUP_SH
    assert '已安装：保留现有模型通道' in SETUP_SH


def test_windows_openssh_is_opt_in_and_never_started_implicitly():
    assert '[switch]$WithOpenSsh' in INSTALLER
    assert 'if ($SkipOpenSsh) {' not in INSTALLER
    assert "if ($WithOpenSsh) { $childArgs += '-WithOpenSsh' }" in INSTALLER
    phase = INSTALLER[INSTALLER.index('function Install-PhaseOpenSsh'):]
    phase = phase[:phase.index('function ConvertFrom-PrereqProbe')]
    assert 'if (-not $WithOpenSsh)' in phase
    assert phase.index('if (-not $WithOpenSsh)') < phase.index('install-openssh.ps1')
    # 默认分支里不能有启动/安装动作。
    early = phase[:phase.index('install-openssh.ps1')]
    assert 'Start-Service' not in early
    assert '& $sshScript' not in early
    # 体检只有显式选用时才把 sshd 当必过项。
    check = INSTALLER[INSTALLER.index('function Install-PhasePrereqCheck'):]
    check = check[:check.index('function Install-PhaseFinalize')]
    assert re.search(r"if \(-not \$WithOpenSsh\) \{\s+Write-Warn 'Windows sshd", check)


def test_packer_adds_a_chinese_one_click_entry():
    start = PACK[PACK.index('cat > "$PKG/打开工作台.cmd"'):]
    start = start[:start.index('cat > "$PKG/prereq.cmd"')]
    assert '-Mode Check' in start
    assert 'if errorlevel 1 goto :notready' in start
    assert 'workspace.ps1' in start
    assert '联系公司 IT' in start
    assert '不要自己安装远程运维软件' in start
    assert '安装报告' not in start.split('不要上传')[0]  # 不引导外发安装报告
    assert '不要上传含个人消息或安装报告的文件' in start
    assert '尚未启用工作台不阻挡启动' in start
    assert '打开工作台.cmd' in PACK  # CRLF 规范化清单里也有它


def test_readme_documents_company_source_zero_key_and_upgrade_safety():
    assert '打开工作台.cmd' in README
    assert '联系公司 IT' in README
    assert '公司个人版与零密钥' in README
    assert 'FEISHU_ASSISTANT_CHANNEL_FILE' in README
    assert '凭据由 DSH 引用' in README
    assert '默认 `sending_enabled=false`' in README
    assert '升级保留' in README
    assert '-WithOpenSsh' in README
    assert '默认不安装' in README
    assert '不要从同事电脑复制' in README


def test_packer_refuses_private_channel_files():
    assert "-name '.feishu-personal-agent-channel.json'" in PACK
    assert "-name 'feishu-personal-agent-channel.json'" in PACK
    assert '.credentials.yaml' in PACK
    assert '-type f' in PACK  # 目录同名不是凭据，不能误报
    assert '发行包不能包含本机凭据或公司通道文件' in PACK


def _run_channel_block(home, *, explicit='', installed=False):
    body = SETUP_SH[SETUP_SH.index('say "0.5 '):SETUP_SH.index('say "1. ')]
    config = home / '.feishu-personal-agent' / 'config.json'
    if installed:
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text('{}', encoding='utf-8')
    script = (
        'set -euo pipefail\n'
        'HOME=%s\n'
        'CONFIG_JSON="$HOME/.feishu-personal-agent/config.json"\n'
        'say() { :; }\n'
        'die() { printf "ERROR: %%s\\n" "$*" >&2; exit 1; }\n'
        % shlex.quote(str(home))
    ) + body + '\nprintf "RESULT=%s\\n" "${FEISHU_ASSISTANT_CHANNEL_FILE:-}"\n'
    env = {key: value for key, value in os.environ.items()
           if key != 'FEISHU_ASSISTANT_CHANNEL_FILE'}
    if explicit != '':
        env['FEISHU_ASSISTANT_CHANNEL_FILE'] = explicit
    return subprocess.run(['/bin/bash', '-c', script], capture_output=True, text=True, env=env)


def test_setup_shell_uses_default_channel_on_a_fresh_install(tmp_path):
    channel = tmp_path / '.feishu-personal-agent-channel.json'
    channel.write_text('{}', encoding='utf-8')
    done = _run_channel_block(tmp_path)
    assert done.returncode == 0, done.stderr
    assert 'RESULT=%s' % channel in done.stdout


def test_setup_shell_keeps_the_existing_channel_on_upgrade(tmp_path):
    channel = tmp_path / '.feishu-personal-agent-channel.json'
    channel.write_text('{}', encoding='utf-8')
    done = _run_channel_block(tmp_path, installed=True)
    assert done.returncode == 0, done.stderr
    assert 'RESULT=\n' in done.stdout


def test_setup_shell_trims_an_explicit_channel_path(tmp_path):
    channel = tmp_path / 'my channel.json'
    channel.write_text('{}', encoding='utf-8')
    done = _run_channel_block(tmp_path, explicit='  %s  ' % channel)
    assert done.returncode == 0, done.stderr
    assert 'RESULT=%s' % channel in done.stdout


def test_setup_shell_rejects_a_missing_explicit_channel(tmp_path):
    done = _run_channel_block(tmp_path, explicit=str(tmp_path / 'nope.json'))
    assert done.returncode == 1
    assert '找不到公司模型通道文件' in done.stderr
    assert '不要复制同事' in done.stderr


def test_setup_shell_ignores_a_whitespace_only_explicit_value(tmp_path):
    channel = tmp_path / '.feishu-personal-agent-channel.json'
    channel.write_text('{}', encoding='utf-8')
    done = _run_channel_block(tmp_path, explicit='   ')
    assert done.returncode == 0, done.stderr
    assert 'RESULT=%s' % channel in done.stdout
