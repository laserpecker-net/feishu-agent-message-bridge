"""Build the personal workspace launcher. No bridge restart or external operations."""

import argparse
import os
from pathlib import Path
import subprocess
import sys


SCRIPT = r"""
on run
    set launchPath to (POSIX path of (path to home folder)) & "Library/Application Support/FeishuPersonalAgent/workspace.html"
    set problem to launchWorkspace(launchPath)
    if problem is not "" then display alert "无法打开飞书助理工作台" message problem
end run

on launchWorkspace(launchPath)
    try
        set entryState to do shell script "p=" & quoted form of launchPath & "; if [ ! -f \"$p\" ]; then echo missing; elif [ ! -r \"$p\" ] || [ ! -s \"$p\" ]; then echo unreadable; fi"
    on error errText number errCode
        return "检查本机入口失败，请记录错误码 " & errCode & "。"
    end try
    if entryState is "missing" then return "本机入口尚未生成。请确认飞书助理服务已启动并启用了工作台，再重新打开。"
    if entryState is "unreadable" then return "无法读取本机入口。请检查 workspace.html 是否为空或缺少读取权限。"
    try
        do shell script "/usr/bin/open " & quoted form of launchPath
    on error errText number errCode
        return "本机入口已找到，但系统未能打开页面。请检查 HTML 文件的默认浏览器。错误码 " & errCode & "。"
    end try
    return ""
end launchWorkspace
"""


def build(output):
    if sys.platform != "darwin":
        raise SystemExit("此入口仅用于 macOS。")
    if output.exists() or output.is_symlink():
        raise SystemExit("已存在同名入口，未覆盖。")
    output.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["/usr/bin/osacompile", "-o", str(output), "-e", SCRIPT], check=True)
    subprocess.run(["/usr/bin/osadecompile", str(output)], check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path.home() / "Applications/飞书助理工作台.app")
    build(parser.parse_args().output)
