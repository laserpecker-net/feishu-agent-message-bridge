#!/usr/bin/env python3
"""把 `--stage` 目录下的一棵子树打成 zip（给 Windows 用）。

为什么不用 `zip -qr`：Info-ZIP 在 macOS 上**不给非 ASCII 文件名置 UTF-8 标志位**
（general purpose bit 11），Windows 的 bsdtar / PowerShell 只能按 CP936 猜，于是
`02-验收（不需要管理员运行）.cmd` 这类文件名在解压时报
`Invalid empty pathname` 或落成乱码 —— 整包升级会在解压这一步静默失败
（2026-11-04 真机：bridge-remote.sh upgrade 连跑三次都没装上）。

`zipfile.ZipInfo.from_file()` 会按需置位 bit 11（`_encodeFilenameFlags`），解压端
（Windows 10 1803+ 自带 bsdtar 3.x）据此按 UTF-8 解码，中文文件名才是稳的。

用法：
  python3 dist/wsl2/make-zip.py --stage /tmp/stage --name feishu-bridge-windows-20261104 \\
      --out /tmp/pkg.zip
"""
import argparse
import os
import sys
import zipfile


def main():
    parser = argparse.ArgumentParser(description='把 stage/<name> 打成 UTF-8 文件名安全的 zip')
    parser.add_argument('--stage', required=True, help='父目录（zip 里的顶层目录 name 就在它下面）')
    parser.add_argument('--name', required=True, help='要打包的顶层目录名')
    parser.add_argument('--out', required=True, help='输出 zip 路径')
    arguments = parser.parse_args()

    stage = os.path.abspath(arguments.stage)
    top = os.path.join(stage, arguments.name)
    if not os.path.isdir(top):
        print('stage 里没有目录 %s' % top, file=sys.stderr)
        return 2

    written = 0
    with zipfile.ZipFile(arguments.out, 'w', zipfile.ZIP_DEFLATED) as archive:
        for root, directories, files in os.walk(top):
            directories.sort()
            for filename in sorted(files):
                path = os.path.join(root, filename)
                if not os.path.isfile(path):
                    continue
                relative = os.path.relpath(path, stage)
                # 动态属性里带上 mtime/权限位（from_file 会读它们），解压后时间戳与 -x 位不丢。
                info = zipfile.ZipInfo.from_file(path, relative)
                info.compress_type = zipfile.ZIP_DEFLATED   # from_file 默认 STORED，包会白白大一倍
                with open(path, 'rb') as handle:
                    archive.writestr(info, handle.read())
                written += 1
    print('ZIP %s files=%d' % (arguments.out, written))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
