"""Run the macOS launcher with a temporary entry and a fake default browser."""

from pathlib import Path
import runpy
import subprocess
import sys

import pytest


@pytest.mark.skipif(sys.platform != 'darwin', reason='AppleScript requires macOS')
def test_workspace_launcher(tmp_path):
    root = Path(__file__).resolve().parents[1]
    launcher = runpy.run_path(str(root / 'tools' / 'workspace-mac.py'))
    app = tmp_path / 'Workspace.app'
    launcher['build'](app)
    source = subprocess.check_output(['/usr/bin/osadecompile', str(app)], text=True)
    # Substitute only the browser. In particular, run the real file check.
    assert '/usr/bin/open ' in source
    opener = tmp_path / 'browser'
    opener.write_text('#!/bin/sh\n[ "$#" = 1 ] && /bin/cp "$1" "$1.opened"\n')
    opener.chmod(0o700)
    source = source.replace('/usr/bin/open ', f"'{opener}' ")
    script = tmp_path / 'test.scpt'
    subprocess.run(['/usr/bin/osacompile', '-o', str(script), '-e', source], check=True)
    entry = tmp_path / "某人的 Work's /workspace.html"
    entry.parent.mkdir()
    opened = entry.with_suffix('.html.opened')

    def launch():
        return subprocess.check_output([
            '/usr/bin/osascript', '-e', 'on run argv',
            '-e', 'set launcher to load script (POSIX file (item 1 of argv))',
            '-e', "return launcher's launchWorkspace(item 2 of argv)",
            '-e', 'end run', str(script), str(entry),
        ], text=True, timeout=10).strip()

    assert '未生成' in launch()
    entry.touch()
    assert '无法读取' in launch()
    assert not opened.exists()
    entry.write_text('test workspace')
    assert launch() == ''
    assert opened.read_text() == entry.read_text()
    opener.write_text('#!/bin/sh\nexit 1\n')
    assert '默认浏览器' in launch()
