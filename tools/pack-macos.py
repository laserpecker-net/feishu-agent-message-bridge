#!/usr/bin/env python3
"""生成离线 macOS ZIP：只含运行清单、本地安装入口和校验文件。"""
import argparse
import hashlib
import importlib.util
import os
import re
import stat
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = '飞书个人助理'
README = '使用说明.txt'
SUMS = 'SHA256SUMS'
COMMANDS = {'安装或升级.command': 'install', '连接与修复.command': 'repair'}
PACKED = ('install.py', 'tools/workspace-mac.py', 'tools/assistant_setup.py', 'LICENSE')
PRIVATE_NAMES = {'feishu-personal-agent-channel.json', '.feishu-personal-agent-channel.json',
                 '.credentials.yaml', '.env'}
VERSION = re.compile(r'[0-9A-Za-z][0-9A-Za-z._+-]{0,63}\Z')


def _readme(version):
    return (
        '%s %s（公司个人版）\n\n'
        '来源：只从公司指定渠道领取本压缩包。安装包不含任何个人凭据；不要从同事电脑复制\n'
        '配置、通道文件、密钥或数据目录。\n\n'
        '由管理员准备：Python 3.9+、公司 DSH、飞书自建应用与 lark-cli。\n'
        '  · 公司接入版用本人飞书扫码并在电脑上填配对码。未分配配额请联系管理员。\n'
        '  · 直连版可在首次连接页配置公司网关、个人 Key 与证书。首次绑定专用应用由管理员处理。\n'
        '  · 已预置的 ~/.feishu-personal-agent-channel.json 可沿用，凭据由 DSH 引用。\n'
        '    仅在预置模式由管理员操作 lark-cli config init，员工按提示完成 auth login。\n\n'
        '1. 双击“安装或升级.command”安装或升级。升级会保留账号、任务、知识和发送设置。\n'
        '2. 默认不自动向飞书发消息；需要时在工作台里逐项确认。\n'
        '3. 需要连接或修复时，双击“连接与修复.command”。\n'
        '4. 两个脚本都会先校验 SHA256SUMS；校验只用于发现文件意外损坏，不能证明来源。\n'
        '5. 不需要管理员权限。若失败，按回车关闭窗口并把提示反馈给支持人员或公司 IT。\n'
    ) % (APP, version)


def _command(action):
    label = '安装或升级' if action == 'install' else '连接与修复'
    return f'''#!/bin/bash
# {label}：先校验再运行，不提权。
# SHA256 只防意外损坏，不证明来源。
set -u
cd "$(dirname "$0")" || exit 1
HOME="${{HOME:-}}"
PATH="$HOME/.local/bin:$HOME/.npm-global/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export PATH
pause_on_error() {{
    printf '按回车关闭窗口...'
    read -r _ || true
}}
if ! /usr/bin/shasum -a 256 -c SHA256SUMS >/dev/null 2>&1; then
    echo "文件校验失败：压缩包可能损坏，请重新解压后再试。"
    echo "SHA256 校验只用于发现意外损坏，不能证明文件来源。"
    pause_on_error
    exit 1
fi
if ! command -v python3 >/dev/null || ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
    echo "请联系管理员安装 Python 3.9 或更新版本，然后再次运行。"
    pause_on_error
    exit 1
fi
echo "正在{label}..."
python3 -B tools/assistant_setup.py {action}
status=$?
if [ "$status" -ne 0 ]; then
    echo "未完成（退出码 ${{status}}）。请把上面的提示反馈给支持人员。"
    pause_on_error
    exit "$status"
fi
echo "完成。"
'''


def _regular(root, path):
    """只接受 root 内、路径各层都不是链接的普通文件。"""
    path = Path(path)
    if not path.is_absolute():
        path = root / path
    try:
        rel = path.relative_to(root)
    except ValueError:
        raise ValueError('文件不在源码目录：%s' % path)
    if not rel.parts or '..' in rel.parts:
        raise ValueError('非法打包路径：%s' % path)
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError('打包内容不能是链接：%s' % current)
    if not current.is_file():
        raise ValueError('缺少打包文件：%s' % current)
    return rel.as_posix(), current


def _load_release(root):
    _, path = _regular(root, 'bridge/release.py')
    spec = importlib.util.spec_from_file_location('_dsh_pack_release', str(path))
    if spec is None or spec.loader is None:
        raise ValueError('无法加载 bridge/release.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not callable(getattr(module, 'runtime_files', None)) or not callable(getattr(module, 'release_id', None)):
        raise ValueError('bridge/release.py 缺少 runtime_files 或 release_id')
    return module


def _entry(name, mode, directory=False):
    info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    info.create_system = 3
    info.external_attr = ((stat.S_IFDIR if directory else stat.S_IFREG) | mode) << 16
    if directory:
        info.external_attr |= 0x10
    if any(ord(char) > 127 for char in name):
        info.flag_bits |= 0x800
    return info


def _check_zip(path, top, data, modes):
    expected = {top + '/'} | {top + '/' + name for name in data}
    with zipfile.ZipFile(path) as archive:
        if archive.testzip() is not None:
            raise ValueError('ZIP 内容损坏')
        infos = archive.infolist()
        names = [info.filename for info in infos]
        if len(names) != len(set(names)) or set(names) != expected:
            raise ValueError('ZIP 文件清单不符合预期')
        for info in infos:
            name = info.filename
            parts = name.rstrip('/').split('/')
            if name.startswith('/') or '\\' in name or any(part in ('', '.', '..') for part in parts):
                raise ValueError('ZIP 含不安全路径：%s' % name)
            if parts[0] != top:
                raise ValueError('ZIP 必须只有一个顶层目录')
            raw_mode = info.external_attr >> 16
            kind = stat.S_IFMT(raw_mode)
            mode = stat.S_IMODE(raw_mode)
            if stat.S_ISLNK(kind):
                raise ValueError('ZIP 不能含链接：%s' % name)
            if info.is_dir():
                if name != top + '/' or kind != stat.S_IFDIR or mode != 0o755:
                    raise ValueError('ZIP 目录或权限不正确：%s' % name)
            else:
                rel = name[len(top) + 1:]
                if kind != stat.S_IFREG or mode != modes[rel]:
                    raise ValueError('ZIP 文件权限不正确：%s' % name)
                if archive.read(name) != data[rel]:
                    raise ValueError('ZIP 文件内容不一致：%s' % name)
            if any(ord(char) > 127 for char in name) and not info.flag_bits & 0x800:
                raise ValueError('中文路径未标记 UTF-8：%s' % name)


def build(source: Path, out: Path, office_url='') -> Path:
    raw_source, raw_out = Path(source), Path(out)
    if raw_source.is_symlink():
        raise ValueError('源码目录不能是链接')
    source = raw_source.resolve()
    if not source.is_dir():
        raise ValueError('源码目录不存在：%s' % source)
    if raw_out.is_symlink():
        raise ValueError('输出目录不能是链接')
    out = raw_out.resolve()
    if out.exists() and not out.is_dir():
        raise ValueError('输出位置不是目录：%s' % out)
    out.mkdir(parents=True, exist_ok=True)

    release = _load_release(ROOT)
    runtime = list(release.runtime_files(source, agentkit=False))
    version = release.release_id(source, agentkit=False)
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise ValueError('release_id 不能用作版本号：%r' % (version,))

    files = {}
    for path in runtime:
        rel, real = _regular(source, path)
        files[rel] = real
    for name in PACKED:
        rel, real = _regular(source, name)
        files[rel] = real
    leaked = sorted(rel for rel in files if Path(rel).name in PRIVATE_NAMES)
    if leaked:
        raise ValueError('安装包不能包含本机凭据或公司通道文件：%s' % ', '.join(leaked))

    data = {rel: path.read_bytes() for rel, path in files.items()}
    for name in (README, SUMS) + tuple(COMMANDS):
        if name in data:
            raise ValueError('源码清单与生成文件重名：%s' % name)
    data[README] = _readme(version).encode('utf-8')
    if office_url:
        sys.path.insert(0,str(source))
        from bridge.access import office_origin
        data['office-url.txt']=(office_origin(office_url)+'\n').encode()
    for name, action in COMMANDS.items():
        data[name] = _command(action).encode('utf-8')
    data[SUMS] = ''.join(
        '%s  %s\n' % (hashlib.sha256(data[name]).hexdigest(), name)
        for name in sorted(data)
    ).encode('utf-8')
    modes = {name: 0o755 if name in COMMANDS else 0o644 for name in data}

    top = '%s-%s' % (APP, version)
    target = out / ('%s-macos.zip' % top)
    fd, temp_name = tempfile.mkstemp(prefix='.pack-', suffix='.zip', dir=str(out))
    os.close(fd)
    try:
        os.chmod(temp_name, 0o644)
        with zipfile.ZipFile(temp_name, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(_entry(top + '/', 0o755, directory=True), b'')
            for name in sorted(data):
                archive.writestr(_entry(top + '/' + name, modes[name]), data[name])
        _check_zip(temp_name, top, data, modes)
        os.replace(temp_name, str(target))
    finally:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(prog='pack-macos.py', description='生成离线 macOS ZIP 包（不联网）。')
    parser.add_argument('--out', type=Path, required=True, help='输出目录（必填）')
    parser.add_argument('--office-url',default='',help='公司登录服务 HTTPS 地址，不含任何凭据')
    args = parser.parse_args(argv)
    try:
        result = build(ROOT, args.out, args.office_url)
    except Exception as error:
        print('打包失败：%s' % error, file=sys.stderr)
        return 1
    print(result)
    return 0


if __name__ == '__main__':
    sys.exit(main())
