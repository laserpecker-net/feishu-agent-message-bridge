"""WSL side. Stdin carries this ASCII script, never the session or account data."""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time


def run(base, enable, uid, call=subprocess.run):
    root = base / '.feishu-personal-agent'
    cli = base / '.local/bin/feishu-bridge'
    page = root / 'workspace.html'
    marker = root / 'workspace.enabled'
    cfg = root / 'config.json'
    release = (root / 'current').resolve()
    if (not uid or not re.fullmatch(r'[a-z_][a-z0-9_-]*', base.name)
            or base.resolve() != base or root.is_symlink() or root.stat().st_uid != uid
            or not cli.is_file() or cli.resolve() != root / 'bin/feishu-bridge'
            or release.parent != root / 'releases' or not re.fullmatch('[0-9a-f]{16}', release.name)
            or any(p.is_symlink() for p in (marker, page, cfg))
            or not (release / 'bridge/desk_server.py').is_file()):
        raise ValueError('installation')
    config = json.loads(cfg.read_bytes())
    if (config.get('release_id') != release.name or not config.get('target_open_id')
            or config.get('identity', {}).get('mode', 'user') != 'user'):
        raise ValueError('identity')

    def ready():
        if not marker.is_file() or not page.is_file() or page.is_symlink():
            return False
        info = page.stat()
        if info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o600 or not info.st_size:
            raise ValueError('private entry')
        status = call([str(cli), 'status'], capture_output=True, timeout=15, check=False)
        if status.returncode:
            return False
        try:
            data = json.loads(status.stdout)
        except ValueError:
            return False
        if not isinstance(data, dict):
            return False
        return data.get('process_running') and data.get('running_release') == release.name

    if not ready():
        if not enable:
            return 'CONFIRM'
        if not marker.exists():
            marker.touch(mode=0o600, exist_ok=False)
        call([str(cli), 'restart'], capture_output=True, timeout=150, check=True)
        for _ in range(30):
            if ready():
                break
            time.sleep(1)
        else:
            raise ValueError('not ready')
    return 'READY ' + base.name


if __name__ == '__main__':
    try:
        base = Path.home()
        if base.parent != Path('/home'):
            raise ValueError('home')
        print(run(base, sys.argv[1] == 'enable', os.geteuid()))
    except Exception:
        sys.exit(2)
