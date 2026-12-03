#!/usr/bin/env python3
"""B 阶段：把发行包里的仓库快照**镜像**到 WSL2 家目录。

为什么不是"解压覆盖"：覆盖只加不删。上游删掉的文件（旧引擎 `bridge/consumer.py`、
`bridge/agent.py`、`cursor-consumer.py` …）会一直留在目标树里，并被 `install.py` 原样打进
新的 release —— 两件事同时坏掉：

1. release 里躺着死文件（`docs/HISTORY.md` §4 手工清理过一次，这次又长回来了）；
2. release id 是 `bridge/*.py` 的哈希（`bridge/release.py`）：多一个旧文件，**同一份代码**
   在 Windows 与 macOS 就报出两个 id，「升级后跑的是哪份代码」又变成两个答案。

B 阶段的语义是"复制仓库"，不是"合并仓库"：源树没有的文件，目标树里也不该有。

保留：
- 目标树的 `.git/`（git clone 安装的用户历史不能删）；
- `__pycache__` / `.venv` / `node_modules` 这些构建缓存（源树里没有，但删不删都不影响运行，
  留给 Python / 包管理器自己管）。

用法：mirror-repo.py <src> <dst>
输出：成功最后一行 `COPY_OK copied=<n> removed=<n>`；
      源树不完整时 `COPY_ERROR=source_unreadable missing=...`（此时 dst 一个字节都不动）。
退出码：0 成功；9 源树不完整；2 参数错误
"""
import shutil
import sys
from pathlib import Path

#: 不参与镜像的目录名（构建缓存 + 目标机可能存在的 .git 历史）。
IGNORED_DIRS = frozenset(('__pycache__', '.venv', 'node_modules', '.git'))
#: 源树必须有的标记文件：缺了就说明 SourcePath 指错了，绝不能拿半棵树去覆盖目标机。
MARKERS = ('dist/wsl2/setup.sh', 'bridge/cli.py')


def _walk_files(root):
    """源树里参与镜像的文件（相对路径，跳过 IGNORED_DIRS 与符号链接）。"""
    for path in sorted(Path(root).rglob('*')):
        relative = path.relative_to(root)
        if any(part in IGNORED_DIRS for part in relative.parts):
            continue
        if path.is_file() and not path.is_symlink():
            yield relative


def _prune_empty_dirs(root):
    """删掉镜像后留下的空目录：验收判据是"目录树逐一对齐"，空壳会让 diff 永远不为空。"""
    for path in sorted(Path(root).rglob('*'), key=lambda item: len(item.parts), reverse=True):
        relative = path.relative_to(root)
        if any(part in IGNORED_DIRS for part in relative.parts):
            continue
        if path.is_dir() and not path.is_symlink():
            try:
                path.rmdir()
            except OSError:
                pass


def mirror(src, dst):
    src, dst = Path(src), Path(dst)
    missing = [marker for marker in MARKERS if not (src / marker).is_file()]
    if missing:
        print('COPY_ERROR=source_unreadable missing=%s' % ','.join(missing))
        return 9
    wanted = {relative.as_posix() for relative in _walk_files(src)}
    dst.mkdir(parents=True, exist_ok=True)
    for relative in sorted(wanted):
        target = dst / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src / relative, target)
    removed = 0
    for path in sorted(dst.rglob('*')):
        relative = path.relative_to(dst)
        if any(part in IGNORED_DIRS for part in relative.parts):
            continue
        if path.is_file() and relative.as_posix() not in wanted:
            path.unlink()
            removed += 1
    _prune_empty_dirs(dst)
    print('COPY_OK copied=%d removed=%d' % (len(wanted), removed))
    return 0


def main(argv):
    if len(argv) != 3:
        print('用法: mirror-repo.py <src> <dst>', file=sys.stderr)
        return 2
    return mirror(argv[1], argv[2])


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
