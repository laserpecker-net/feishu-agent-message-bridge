#!/usr/bin/env python3
"""判断飞书事件总线的长连接是否健康。

退出码 0 = 健康（running 且 consumers ≥ 1），1 = 需要重启。
被 supervisor.sh 调用；也可以手动跑：python3 bus-health.py
"""
import json
import subprocess
import sys

LARK = '/usr/local/bin/lark-cli'


def main() -> int:
    try:
        proc = subprocess.run([LARK, 'event', 'status', '--json'],
                              capture_output=True, text=True, timeout=25)
    except Exception as exc:  # 命令本身失败（超时/不存在）
        print(f'down (query failed: {exc})')
        return 1
    if proc.returncode != 0:
        print(f'down (exit {proc.returncode})')
        return 1
    try:
        data = json.loads(proc.stdout or '{}')
    except Exception:
        print('down (unparsable status output)')
        return 1
    apps = data.get('apps') or []
    if not apps:
        print('stale (no app in bus status)')
        return 1
    app = apps[0]
    running = bool(app.get('running'))
    consumers = int(app.get('active_consumers') or 0)
    print(f"running={running} consumers={consumers} pid={app.get('pid')} "
          f"uptime={app.get('uptime_sec')}s")
    return 0 if (running and consumers >= 1) else 1


if __name__ == '__main__':
    sys.exit(main())
