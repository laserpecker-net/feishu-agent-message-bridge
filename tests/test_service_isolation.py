import subprocess

import pytest


@pytest.mark.parametrize('command', [['/bin/launchctl', 'help'], ['systemctl', '--help'],
                                     ['/bin/sh', '-c', 'systemctl --help']])
def test_service_manager_cannot_escape_fixture(command):
    with pytest.raises(AssertionError, match='服务'):
        subprocess.run(command)
