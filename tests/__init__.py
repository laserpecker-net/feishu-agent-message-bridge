"""测试包在 pytest 和 unittest 两种入口下都禁止接触真实服务管理器。"""
import sys


def _guard_services(event, args):
    """临时 home 不能隔离 launchd/systemd。阻止未替换的真实服务管理调用。"""
    import os
    import re
    if event not in ('subprocess.Popen', 'os.posix_spawn', 'os.exec', 'os.system'):
        return
    if isinstance(args[0], int):
        return
    executable = os.path.basename(os.fsdecode(args[0]))
    if executable in ('launchctl', 'systemctl'):
        raise AssertionError('请在测试里替换服务管理器：' + executable)
    if event == 'os.system' or executable in ('bash', 'sh', 'zsh', 'env', 'sudo'):
        argv = [args[0]] if event == 'os.system' else args[1]
        if any(re.search(r'(?:^|[\s;/|&])(launchctl|systemctl)(?:$|\s)', os.fsdecode(a))
               for a in argv):
            raise AssertionError('测试不允许通过 shell 控制宿主服务')


sys.addaudithook(_guard_services)
