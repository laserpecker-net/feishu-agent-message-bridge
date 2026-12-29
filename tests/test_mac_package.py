import hashlib
import runpy
import stat
import subprocess
import sys
import textwrap
import zipfile
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SUMS = 'SHA256SUMS'
COMMANDS = {'安装或升级.command': 'install', '连接与修复.command': 'repair'}
EXPECTED = {
    'bridge/release.py',
    'bridge/core.py',
    'consumer_runtime.py',
    'sidecar/runner.js',
    'sidecar/config.json',
    'install.py',
    'LICENSE',
    'tools/workspace-mac.py',
    'tools/assistant_setup.py',
    '使用说明.txt',
    '安装或升级.command',
    '连接与修复.command',
    SUMS,
}

FAKE_RELEASE = textwrap.dedent('''\
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LOG = ROOT / 'release-calls.txt'


def _log(name, agentkit):
    with LOG.open('a', encoding='utf-8') as stream:
        stream.write('%s:%s\\n' % (name, agentkit))


def _files(directory, extensions):
    if directory.is_symlink():
        raise ValueError('链接')
    if not directory.is_dir():
        return []
    found = []
    for path in sorted(directory.rglob('*')):
        if '__pycache__' in path.parts:
            continue
        if path.is_symlink():
            raise ValueError('链接')
        if path.is_file() and path.suffix in extensions:
            found.append(path)
    return found


def runtime_files(source, *, agentkit=None):
    _log('runtime_files', agentkit)
    root = Path(source)
    paths = _files(root / 'bridge', {'.py'}) + _files(root / 'sidecar', {'.js', '.json'})
    names = ('consumer_runtime.py',)
    if agentkit:
        paths += _files(root / 'agentkit', {'.py'})
        names += ('agentkit-consumer.py',)
    for name in names:
        path = root / name
        if path.is_file():
            paths.append(path)
    return sorted(paths, key=lambda path: path.relative_to(root).as_posix())


def release_id(source, *, agentkit=None):
    _log('release_id', agentkit)
    return 'test-release-1'
''')


def _generator():
    for candidate in (HERE.parent / 'tools' / 'pack-macos.py', HERE / 'pack-macos.py'):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError('找不到 pack-macos.py')


def _make_project(tmp_path):
    project = tmp_path / 'project'
    sources = {
        'bridge/release.py': FAKE_RELEASE,
        'bridge/core.py': 'VALUE = 1\n',
        'consumer_runtime.py': 'print("runtime")\n',
        'sidecar/runner.js': 'console.log("ok");\n',
        'sidecar/config.json': '{"offline": true}\n',
        'agentkit/agentkit-consumer.py': 'print("excluded")\n',
        'install.py': '# installer\n',
        'LICENSE': 'Test license\n',
        'tools/workspace-mac.py': '# workspace\n',
        'tools/assistant_setup.py': '# setup\n',
    }
    for name, content in sources.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8')
    script = project / 'tools' / 'pack-macos.py'
    script.write_bytes(_generator().read_bytes())
    return project, script


def _run(script):
    return runpy.run_path(str(script), run_name='pack_macos_test')


def test_build_creates_checked_offline_zip(tmp_path, monkeypatch):
    project, script = _make_project(tmp_path)
    module = _run(script)
    sentinel = tmp_path / 'home-sentinel'
    monkeypatch.setenv('HOME', str(sentinel))

    def forbidden(cls):
        raise AssertionError('不应读取真实 HOME')

    monkeypatch.setattr(Path, 'home', classmethod(forbidden))
    result = module['build'](project, tmp_path / 'out')

    assert not sentinel.exists()
    assert result.is_file()
    assert result.parent == (tmp_path / 'out').resolve()
    assert 'test-release-1' in result.name
    assert (project / 'release-calls.txt').read_text(encoding='utf-8').splitlines() == [
        'runtime_files:False',
        'release_id:False',
    ]

    with zipfile.ZipFile(result) as archive:
        assert archive.testzip() is None
        infos = archive.infolist()
        names = archive.namelist()
        assert len(names) == len(set(names))
        tops = {name.split('/', 1)[0] for name in names}
        assert len(tops) == 1
        top = tops.pop()
        assert 'test-release-1' in top
        assert any('\u4e00' <= char <= '\u9fff' for char in top)
        assert set(names) == {top + '/'} | {top + '/' + name for name in EXPECTED}
        assert not any(name.endswith('.pyc') or 'agentkit/' in name for name in names)

        for info in infos:
            raw_mode = info.external_attr >> 16
            if info.is_dir():
                assert info.filename == top + '/'
                assert stat.S_ISDIR(raw_mode)
                assert stat.S_IMODE(raw_mode) == 0o755
            else:
                rel = info.filename[len(top) + 1:]
                assert stat.S_ISREG(raw_mode)
                assert stat.S_IMODE(raw_mode) == (0o755 if rel in COMMANDS else 0o644)
            if any(ord(char) > 127 for char in info.filename):
                assert info.flag_bits & 0x800

        listed = set()
        for line in archive.read(top + '/' + SUMS).decode('utf-8').splitlines():
            digest, name = line.split('  ', 1)
            listed.add(name)
            assert hashlib.sha256(archive.read(top + '/' + name)).hexdigest() == digest
        assert listed == EXPECTED - {SUMS}

        readme = archive.read(top + '/使用说明.txt').decode('utf-8')
        assert '安装或升级.command' in readme
        assert '连接与修复.command' in readme
        assert '只用于发现文件意外损坏' in readme
        assert '不需要管理员权限' in readme
        assert '公司个人版' in readme
        assert '.feishu-personal-agent-channel.json' in readme
        assert '凭据由 DSH 引用' in readme
        assert 'lark-cli config init' in readme and 'auth login' in readme
        assert '默认不自动向飞书发消息' in readme
        assert '升级会保留账号、任务、知识和发送设置' in readme
        assert '公司 IT' in readme

        for name, action in COMMANDS.items():
            body = archive.read(top + '/' + name).decode('utf-8')
            assert body.startswith('#!/bin/bash\n')
            assert body.index('cd "$(dirname "$0")"') < body.index('PATH=')
            assert body.index('/usr/bin/shasum -a 256 -c SHA256SUMS') < body.index(
                'python3 -B tools/assistant_setup.py ' + action
            )
            assert '退出码 ${status}）' in body
            assert '按回车关闭窗口' in body
            assert '不能证明文件来源' in body
            for path in ('.local/bin', '.npm-global/bin', '/opt/homebrew/bin'):
                assert path in body
            for banned in ('sudo', 'curl', 'wget', 'ssh', 'scp', 'http://', 'https://', 'git clone'):
                assert banned not in body


def test_cli_requires_out_and_builds(tmp_path, capsys):
    project, script = _make_project(tmp_path)
    module = _run(script)

    with pytest.raises(SystemExit) as stopped:
        module['main']([])
    assert stopped.value.code == 2
    assert module['main'](['--out', str(tmp_path / 'cli')]) == 0

    captured = capsys.readouterr()
    assert 'test-release-1' in captured.out
    assert len(list((tmp_path / 'cli').glob('*.zip'))) == 1


def test_rejects_symlinked_source_file(tmp_path):
    project, script = _make_project(tmp_path)
    target = project / 'LICENSE'
    target.unlink()
    try:
        target.symlink_to(project / 'install.py')
    except (OSError, NotImplementedError):
        pytest.skip('本机不支持符号链接')

    module = _run(script)
    with pytest.raises(ValueError, match='链接'):
        module['build'](project, tmp_path / 'out')
    assert not list((tmp_path / 'out').glob('*.zip'))


def test_refuses_to_pack_a_private_channel_file(tmp_path):
    project, script = _make_project(tmp_path)
    leaked = project / 'sidecar' / 'feishu-personal-agent-channel.json'
    leaked.write_text('{"token": "not-in-the-package"}\n', encoding='utf-8')

    module = _run(script)
    with pytest.raises(ValueError, match='凭据或公司通道'):
        module['build'](project, tmp_path / 'out')
    assert not list((tmp_path / 'out').glob('*.zip'))


def test_private_names_cover_the_dotted_channel_file(tmp_path):
    module = _run(_make_project(tmp_path)[1])
    assert '.feishu-personal-agent-channel.json' in module['PRIVATE_NAMES']
    assert 'feishu-personal-agent-channel.json' in module['PRIVATE_NAMES']


@pytest.mark.skipif(sys.platform != 'darwin', reason='系统 Bash 双击入口只在 Mac 运行')
def test_system_bash_prints_original_install_failure_and_waits(tmp_path):
    project, script = _make_project(tmp_path)
    archive = _run(script)['build'](project, tmp_path/'out')
    folder = tmp_path/'extracted'
    with zipfile.ZipFile(archive) as z:
        z.extractall(folder)
    fake = tmp_path/'home/.local/bin/python3'
    fake.parent.mkdir(parents=True)
    fake.write_text('#!/bin/bash\nif [ "$1" = "-c" ]; then exit 0; fi\nexit 7\n')
    fake.chmod(0o700)
    for name in COMMANDS:
        cmd = next(folder.rglob(name))
        result = subprocess.run(['/bin/bash', str(cmd)], cwd=folder, capture_output=True,
                                input=b'\n', timeout=15, env=dict(HOME=str(tmp_path/'home'),
                                LC_ALL='en_US.UTF-8',PATH='/bin:/usr/bin'))
        assert result.returncode == 7 and not result.stderr
        assert '退出码 7）' in result.stdout.decode()
        assert '按回车关闭窗口' in result.stdout.decode()
