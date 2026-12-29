"""运行文件由同一份相对路径清单驱动构建、回执、完整性检查和回滚。"""
import hashlib
from pathlib import Path


#: 发布副本里除 `bridge/` 包之外必须一起跑起来的根级模块（`install.py` 据此复制）。
#: 与指纹共用这一份清单：清单和"实际会跑的代码"必须是同一个集合。
CONSUMER_FILES = ('dsh-consumer.py', 'dsh-worker.py', 'codex-consumer.py', 'consumer_runtime.py',
                  'consumer_safety.py', 'agent_prompt.py', 'teach_tokens.py')


AGENTKIT_FILES = ('agentkit-consumer.py', 'agentkit-consumerctl.py')


def _files(directory, extensions):
    """拒绝运行目录中的链接。缓存与安装时生成的依赖不属于发布源码。"""
    if directory.is_symlink():
        raise ValueError('运行目录不能是符号链接：%s' % directory)
    if not directory.is_dir():
        return
    for path in sorted(directory.iterdir()):
        if path.name in ('__pycache__', 'node_modules'):
            continue
        if path.is_symlink():
            raise ValueError('运行文件不能是符号链接：%s' % path)
        if path.is_dir():
            yield from _files(path, extensions)
        elif path.suffix in extensions:
            yield path


def bridge_files(source):
    return list(_files(Path(source) / 'bridge', {'.py'}))


def runtime_files(source, *, agentkit=None):
    root = Path(source)
    paths = bridge_files(root)
    paths.extend(_files(root / 'sidecar', {'.js', '.mjs', '.cjs', '.json'}))
    if agentkit is None:
        # 校验已经构建好的目录时，以其实际打包的可选组件为准。
        agentkit = (root / 'agentkit').exists() or any((root / f).exists() for f in AGENTKIT_FILES)
    names = CONSUMER_FILES
    if agentkit:
        paths.extend(_files(root / 'agentkit', {'.py'}))
        names += AGENTKIT_FILES
    for name in names:
        path = root / name
        if path.is_symlink():
            raise ValueError('入口不能是符号链接：%s' % path)
        if path.is_file():
            paths.append(path)
    return sorted(paths, key=lambda path: path.relative_to(root).as_posix())


def manifest(root, *, agentkit=None):
    return file_hashes(runtime_files(root, agentkit=agentkit), root=root)


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def _label(path, root):
    """指纹/receipt 里的键：给了 root 用相对路径（bridge/x.py 与根级 x.py 不会撞名）。"""
    path = Path(path)
    return path.relative_to(root).as_posix() if root is not None else path.name


def file_hashes(paths, root=None):
    return {_label(path, root): sha256(path) for path in paths}


def digest(paths, root=None):
    value = hashlib.sha256()
    for path in paths:
        path = Path(path)
        value.update(_label(path, root).encode())
        value.update(path.read_bytes())
    return value.hexdigest()


def release_digest(source, *, agentkit=None):
    return digest(runtime_files(source, agentkit=agentkit), root=Path(source))


def release_id(source, *, agentkit=None):
    return release_digest(source, agentkit=agentkit)[:16]
