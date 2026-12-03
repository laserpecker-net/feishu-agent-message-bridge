"""把「加入 tailnet」收进安装器：一条命令装好、连上、写好 knowledge 配置。

为什么要有这一层（2026-12-01）：B 方案（KS 走 tailnet 直连）要求每台机器装 Tailscale、
`tailscale up`、再改 `knowledge.host`。让不懂技术的同事手工做这几步 = 每台机器都要人陪跑。
安装器自己会：检测/安装 → 用**一次性的预授权 key** 入网 → 把 KS 的 MagicDNS 名写进
`knowledge.host` → 自检。同事只需要跑一条 `install.py --tailnet-join ...`。

安全边界（写在这儿，改代码前先读）：
* 预授权 key（``tskey-auth-…``）**只从文件或环境变量读**，不进 argv（会进 ps）、不进日志、
  不进 config、不进 git；建议 ``--expiry 1h`` + ``--reusable=false`` + tag 收敛。
* ``tailscale up`` 的 key 参数走 ``--authkey-file`` 形式也行，但老版本没有；这里用
  ``--authkey=<key>`` 并把子进程 argv 从所有日志里过滤掉。
* 本模块只做「装/连/查」，不碰 ACL、不建 key —— 建 key 是 owner 在管理台/API 侧的一次性动作。
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

#: Linux 包管理器路径；macOS 上 Tailscale 是 App（CLI 在 App bundle 里），不自动装。
LINUX_APT_KEYRING = '/usr/share/keyrings/tailscale-archive-keyring.gpg'
LINUX_APT_LIST = '/etc/apt/sources.list.d/tailscale.list'
APT_KEY_URL = 'https://pkgs.tailscale.com/stable/ubuntu/%s.noarmor.gpg'
APT_LIST_URL = 'https://pkgs.tailscale.com/stable/ubuntu/%s.tailscale-keyring.list'

#: 入网后的 DNS 名（MagicDNS）必须以 ``.ts.net`` 结尾；``knowledge.host`` 优先用它。
MAGIC_DNS_SUFFIX = '.ts.net'


def binary():
    """tailscale 可执行文件路径；没装返回 ``None``。"""
    found = shutil.which('tailscale')
    if found:
        return found
    mac_app = '/Applications/Tailscale.app/Contents/MacOS/Tailscale'
    if os.path.exists(mac_app):
        return mac_app
    return None


def installed():
    return binary() is not None


def version(timeout=10):
    exe = binary()
    if not exe:
        return None
    result = _run([exe, 'version'], timeout=timeout, check=False)
    if result['code'] != 0:
        return None
    first = (result['stdout'] or '').strip().splitlines()
    return first[0] if first else None


def _run(argv, timeout=60, check=True, sudo=False):
    """跑一条命令；**stdout/stderr 进结果，不打印**（里面可能有 key）。"""
    if sudo and os.geteuid() != 0:
        argv = ['sudo', '-n'] + argv
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        if check:
            raise RuntimeError('命令不存在：%s（这台机器缺它；先装上再重跑）' % argv[0])
        return {'code': 127, 'stdout': '', 'stderr': 'command not found: %s' % argv[0]}
    except subprocess.TimeoutExpired:
        return {'code': 124, 'stdout': '', 'stderr': 'timeout after %ss' % timeout}
    if check and done.returncode != 0:
        raise RuntimeError('命令失败（%s）：%s' % (' '.join(_redact(argv)),
                                                (done.stderr or done.stdout or '').strip()[:300]))
    return {'code': done.returncode, 'stdout': done.stdout or '', 'stderr': done.stderr or ''}


def _redact(argv):
    """把 argv 里的预授权 key 换成占位符（日志/报错里绝不出现真 key）。"""
    return [re.sub(r'(--authkey=)tskey-[A-Za-z0-9-]+', r'\1<redacted>', str(item))
            if 'tskey-' in str(item) else str(item) for item in argv]


def status(timeout=10):
    """``tailscale status --json`` 归一成 ``{installed, up, ip4, dns_name, hostname, error}``。"""
    exe = binary()
    report = {'installed': exe is not None, 'up': False, 'ip4': None,
              'dns_name': None, 'hostname': None, 'error': None}
    if not exe:
        report['error'] = 'tailscale 未安装'
        return report
    result = _run([exe, 'status', '--json'], timeout=timeout, check=False)
    if result['code'] != 0:
        report['error'] = (result['stderr'] or result['stdout'] or 'status failed').strip()[:200]
        return report
    try:
        data = json.loads(result['stdout'] or '{}')
    except ValueError:
        report['error'] = 'status 输出不是 JSON'
        return report
    if not isinstance(data, dict):
        report['error'] = 'status 输出不是对象'
        return report
    report['up'] = data.get('BackendState') == 'Running'
    self_info = data.get('Self') if isinstance(data.get('Self'), dict) else {}
    ips = [ip for ip in (self_info.get('TailscaleIPs') or []) if isinstance(ip, str)]
    ipv4 = [ip for ip in ips if ':' not in ip]
    report['ip4'] = ipv4[0] if ipv4 else None
    dns = self_info.get('DNSName')
    if isinstance(dns, str) and dns:
        report['dns_name'] = dns.rstrip('.')
    report['hostname'] = self_info.get('HostName')
    return report


def _resolve_apt_codename():
    """Ubuntu 代号（noble/jammy…）；读不到就按 noble（KS 机器与研发机都是 24.04）。"""
    try:
        text = Path('/etc/os-release').read_text(encoding='utf-8')
    except OSError:
        return 'noble'
    match = re.search(r'^VERSION_CODENAME=([a-z]+)$', text, re.M)
    return match.group(1) if match else 'noble'


def install(log=print, timeout=600):
    """Linux 上装 tailscale（apt 官方源）。macOS 上**不自动装**：App 安装要人工确认。

    返回 notes 列表（写进安装回执）。装不上抛 ``RuntimeError``（安装器会因此停下，什么都不写）。
    """
    if installed():
        return ['tailscale 已安装：%s' % version()]
    if sys.platform == 'darwin':
        raise RuntimeError('macOS 上 Tailscale 是 App：请先装好 Tailscale.app（或 `brew install --cask tailscale`），'
                           '再重跑 `feishu-bridge tailnet status`')
    codename = _resolve_apt_codename()
    log('安装 tailscale（apt 源 %s）…' % codename)
    with tempfile.TemporaryDirectory() as tmp:
        key_path = Path(tmp) / 'ts.gpg'
        list_path = Path(tmp) / 'ts.list'
        _run(['curl', '-fsSL', APT_KEY_URL % codename, '-o', str(key_path)], timeout=120)
        _run(['curl', '-fsSL', APT_LIST_URL % codename, '-o', str(list_path)], timeout=120)
        _run(['install', '-m', '0644', str(key_path), LINUX_APT_KEYRING], sudo=True)
        _run(['install', '-m', '0644', str(list_path), LINUX_APT_LIST], sudo=True)
    _run(['apt-get', 'update', '-qq'], timeout=timeout, sudo=True)
    _run(['env', 'DEBIAN_FRONTEND=noninteractive', 'apt-get', 'install', '-y', '-qq', 'tailscale'],
         timeout=timeout, sudo=True)
    _run(['systemctl', 'enable', '--now', 'tailscaled'], timeout=120, sudo=True)
    return ['已安装 tailscale：%s' % version()]


def join(*, authkey=None, authkey_file=None, hostname=None, tags=(), log=print, timeout=120):
    """用**一次性预授权 key** 入网。key 只从参数/文件/环境读，绝不打印。"""
    exe = binary()
    if not exe:
        raise RuntimeError('tailscale 未安装：先跑安装（或 `install.py --tailnet-join`）')
    if not authkey and authkey_file:
        path = Path(authkey_file).expanduser()
        if not path.exists():
            raise RuntimeError('找不到预授权 key 文件：%s' % path)
        mode = path.stat().st_mode & 0o777
        if mode & 0o077:
            raise RuntimeError('预授权 key 文件权限 %o 太宽：请先 chmod 600 %s' % (mode, path))
        authkey = path.read_text(encoding='utf-8').strip()
    if not authkey:
        authkey = os.environ.get('TAILNET_AUTHKEY', '').strip()
    if not authkey:
        raise RuntimeError('入网需要一次性预授权 key：用 --tailnet-authkey-file（0600）或环境变量 '
                           'TAILNET_AUTHKEY；在 Tailscale 管理台/API 按机器生成（expiry 1h、'
                           'reusable=false、打 tag），只给这一台机器用')
    if not authkey.startswith('tskey-'):
        raise RuntimeError('预授权 key 形状不对（应以 tskey- 开头）')
    # key 进 argv 会同时出现在 `ps` 和 sudo 的 auth.log/journal 里；tailscale ≥1.9x 支持
    # `--auth-key=file:<路径>`（本机 1.104 实测），优先用它；老版本才回退明文 argv 并提示。
    supports_file = False
    try:
        help_text = _run([exe, 'up', '--help'], timeout=10, check=False)['stdout']
        supports_file = 'file:' in (help_text or '')
    except Exception:  # noqa: BLE001 - 探测失败按不支持处理
        supports_file = False
    key_file = None
    if supports_file:
        handle = tempfile.NamedTemporaryFile('w', prefix='ts-authkey-', delete=False)
        handle.write(authkey)
        handle.close()
        os.chmod(handle.name, 0o600)
        key_file = handle.name
        argv = [exe, 'up', '--auth-key=file:%s' % key_file, '--accept-dns=true']
    else:
        log('警告：这台机的 tailscale 不支持 --auth-key=file:，key 会以 argv 形式传给子进程'
            '（ps/auth.log 有短窗口可见；用完即失效的一次性 key 影响有限）')
        argv = [exe, 'up', '--authkey=%s' % authkey, '--accept-dns=true']
    if hostname:
        argv += ['--hostname=%s' % hostname]
    if tags:
        argv += ['--advertise-tags=' + ','.join(tags)]
    log('加入 tailnet（hostname=%s）…' % (hostname or '(默认)'))
    try:
        _run(argv, timeout=timeout, sudo=os.geteuid() != 0)
    finally:
        if key_file:
            try:
                os.unlink(key_file)
            except OSError:
                pass
    return status()


def logout(down=False, timeout=60):
    """登出（``down=True`` 先断网）。用于换机/离职/回滚。"""
    exe = binary()
    if not exe:
        raise RuntimeError('tailscale 未安装')
    if down:
        _run([exe, 'down'], timeout=timeout, check=False, sudo=os.geteuid() != 0)
    return _run([exe, 'logout'], timeout=timeout, check=False, sudo=os.geteuid() != 0)


def ks_host_for_install(given):
    """决定写进 ``knowledge.host`` 的地址：优先 MagicDNS 名（IP 变了也不用改配置）。"""
    host = (given or '').strip()
    if not host:
        raise RuntimeError('需要 KS 的 tailnet 地址：--tailnet-ks-host feishu-ks.<tailnet>.ts.net'
                           '（MagicDNS 名，比 IP 稳；也可给 IP）')
    if host in ('127.0.0.1', 'localhost', '::1'):
        raise RuntimeError('--tailnet-ks-host 不能是回环地址（%s）：那等于没走 tailnet' % host)
    return host


def knowledge_block(host, *, label, scopes=('company',), send_query_text=False):
    """要写进 ``config.json`` 的 knowledge 段（字段与 ``shared_teach.config`` 对齐）。"""
    if not re.match(r'^[A-Za-z0-9._-]{1,32}$', str(label or '')):
        raise RuntimeError('label 必须是 1..32 位的 [A-Za-z0-9._-]：%r' % (label,))
    return {'enabled': True, 'host': host, 'port': 8477,
            'scopes': list(scopes), 'send_query_text': bool(send_query_text),
            'label': label}


def ensure(*, ks_host, label, authkey=None, authkey_file=None, hostname=None,
           tags=(), install_if_missing=True, log=print):
    """安装器的一站式入口：缺就装 → 没入网就入网 → 返回写配置需要的事实。"""
    notes = []
    # **先校验参数**（纯计算、不动系统）：缺 --tailnet-ks-host 或 label 不合法时，
    # 一次性的预授权 key 不能被白白用掉、apt 也不该白装（2026-12-01 圆桌 P1）。
    host = ks_host_for_install(ks_host)
    block = knowledge_block(host, label=label)
    if not installed():
        if not install_if_missing:
            raise RuntimeError('tailscale 未安装')
        notes.extend(install(log=log))
    state = status()
    if not state['up']:
        state = join(authkey=authkey, authkey_file=authkey_file, hostname=hostname,
                     tags=tags, log=log)
        notes.append('已加入 tailnet：%s' % (state.get('dns_name') or state.get('ip4') or '?'))
    if not state.get('up'):
        raise RuntimeError('tailscale 没起来：%s' % (state.get('error') or 'status 不是 Running'))
    # 已经在**别的** tailnet 上：写进去只会得到一台"配置说开着、实际全超时"的机器。
    dns = str(state.get('dns_name') or '')
    if host.endswith(MAGIC_DNS_SUFFIX) and dns and not dns.endswith(host.split('.', 1)[-1]):
        raise RuntimeError('本机已在另一张 tailnet（%s），与 --tailnet-ks-host（%s）不是同一个网；'
                           '先 `feishu-bridge tailnet logout --down` 再加入目标 tailnet' % (dns, host))
    if not host.endswith(MAGIC_DNS_SUFFIX) and re.match(r'^\d+\.\d+\.\d+\.\d+$', host):
        notes.append('提示：knowledge.host 用了 IP（%s），IP 变了要改配置；建议用 MagicDNS 名' % host)
    return {'notes': notes, 'knowledge': block, 'tailnet': state}
