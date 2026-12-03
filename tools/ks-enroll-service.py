#!/usr/bin/env python3
"""KS 入网登记服务：同事机安装时**自己上报**，服务端自动放行（不再需要人去同事机上操作）。

部署在 KS 云主机上（systemd 单元 `ks-enroll.service`），**只监听 tailnet 地址**。
流程：
  1. 管理员在本机 `tools/ks-enroll-admin.py issue --label … --name …` 拿一个单次令牌；
  2. 同事机 `install.py --enroll --enroll-token-file …`：入网 tailnet 后自动 POST 上报
     `{open_id, label, name}`；
  3. 本服务校验「令牌 + 源 IP 必须在 tailnet 段」，然后**原子地**做两件事：
     ① 源 IP 加进 `/etc/ks-tailnet-allow.list`（nftables 来源白名单）；
     ② `(open_id, label)` 加进 `/etc/feishu-knowledge/allowed-open-ids`；
     并 `restart ks-tailnet-guard` / `reload io.feishu-agent.knowledge` 让两层同时生效；
  4. 令牌单次使用，回执里只回"已放行/已存在"。

安全边界：
  * 只监听 tailnet IP；非 tailnet 来源（100.64.0.0/10 之外）一律 403；
  * 令牌只存 sha256，单次有效、可吊销、有 TTL；请求体与日志都不回显令牌；
  * 只做"加白名单"，没有任何"删/改"能力（删人和换机仍由管理员在主机上做）。
"""
import argparse
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_TOKENS = Path('/etc/ks-enroll/tokens.jsonl')
DEFAULT_ALLOW_LIST = Path('/etc/ks-tailnet-allow.list')
DEFAULT_KS_ALLOW = Path('/etc/feishu-knowledge/allowed-open-ids')
DEFAULT_STATE = Path('/var/lib/ks-enroll/state.json')
#: 认领文件的有效期（秒）：超过它视为"上一轮崩在 apply 中间"，可以回收重试。
CLAIM_TTL_SECONDS = 120
TAILNET_NET = ipaddress.ip_network('100.64.0.0/10')
#: 只支持 IPv4 tailnet：IPv6（`fd7a:115c:a1e0::/48`）来源会被 403，guard 的 nft set 也是 ipv4。
#: 这不是遗漏而是明确边界——要支持 IPv6 就得同时改 nft set 类型与这里的两处（见 docs/ks-enroll.md）。
OPEN_ID = re.compile(r'^ou_[A-Za-z0-9]{8,64}$')
LABEL = re.compile(r'^[A-Za-z0-9._-]{1,32}$')
#: 姓名列会**逐字写进 root 拥有的两个白名单文件**：换行/`#`/控制字符都是注入面
#: （2026-12-01 圆桌 P0：`name="x\\n100.64.0.99  #"` 能往 nft 来源白名单里插一行）。
NAME = re.compile(r'^[^#\r\n\x00-\x1f\x7f]{0,40}$')
TOKEN_PREFIX = 'ksenroll-'
MAX_BODY = 8 * 1024
#: 同一来源 IP 在窗口内最多尝试几次登记（令牌 192 bit 猜不中，但限流能防刷日志/占线程）。
RATE_LIMIT_PER_MINUTE = 10


class EnrollError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _hash(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def load_token(token, tokens=DEFAULT_TOKENS, now=None):
    """令牌有效则返回记录（含 label/name），否则抛 EnrollError。"""
    now = time.time() if now is None else now
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
        raise EnrollError(401, 'bad_token', '令牌形状不对')
    digest = _hash(token)
    latest = None
    try:
        lines = tokens.read_text(encoding='utf-8').splitlines()
    except OSError:
        raise EnrollError(401, 'no_token_store', '服务端还没有令牌库：先用 ks-enroll-admin.py issue')
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get('token_sha256') == digest:
            latest = row
    if latest is None:
        raise EnrollError(401, 'unknown_token', '令牌不存在')
    if latest.get('revoked_at'):
        raise EnrollError(401, 'revoked', '令牌已被吊销')
    if latest.get('consumed_at'):
        raise EnrollError(409, 'already_used', '令牌已被使用（单次令牌）')
    if int(latest.get('expires_at') or 0) <= int(now):
        raise EnrollError(401, 'expired', '令牌已过期')
    return latest


def consume_token(token, tokens=DEFAULT_TOKENS, now=None):
    now = time.time() if now is None else now
    digest = _hash(token)
    rows = []
    try:
        for line in tokens.read_text(encoding='utf-8').splitlines():
            if line.strip():
                rows.append(json.loads(line))
    except (OSError, ValueError):
        return False
    changed = False
    for row in rows:
        if row.get('token_sha256') == digest and not row.get('consumed_at'):
            row['consumed_at'] = int(now)
            changed = True
    if changed:
        tmp = tokens.with_suffix('.tmp')
        tmp.write_text(''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in rows),
                       encoding='utf-8')
        os.chmod(tmp, 0o600)
        tmp.replace(tokens)
    return changed


def _token_lock(tokens):
    """令牌库的写锁（flock）：issue/revoke/consume 都是"整文件读-改-写"，没有锁就会丢令牌。"""
    import fcntl
    lock_path = tokens.with_suffix('.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, 'a+')
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    return handle


def claim_token(token, tokens=DEFAULT_TOKENS, now=None):
    """**原子认领**：同一个令牌只允许一个请求往下走。

    先 `O_CREAT|O_EXCL` 建一个认领文件（key = 令牌哈希），抢到的才继续；重复/并发请求拿 409。
    认领成功但 apply 失败时由调用方删认领文件（令牌回到可用），成功后再 consume。
    """
    digest = _hash(token)
    claim = tokens.with_suffix('.claim-' + digest[:16])
    try:
        fd = os.open(str(claim), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.write(fd, str(int(now or time.time())).encode())
        os.close(fd)
    except FileExistsError:
        # 认领文件超过 CLAIM_TTL_SECONDS 视为"上一轮进程死在中途"，回收后允许重试；
        # 否则一次崩溃会让这个令牌永久回 in_flight_or_used（2026-12-01 圆桌 P2）。
        try:
            age = time.time() - claim.stat().st_mtime
        except OSError:
            age = 0
        if age > CLAIM_TTL_SECONDS:
            release_claim(claim)
            return claim_token(token, tokens, now=now)
        raise EnrollError(409, 'in_flight_or_used',
                          '这个令牌正在被处理或已经被用过（单次令牌）')
    except OSError as error:
        raise EnrollError(500, 'claim_failed', '无法创建认领文件：%s' % type(error).__name__)
    return claim


def release_claim(claim):
    try:
        os.unlink(claim)
    except OSError:
        pass


def _append_unique(path, line, comment=None, key_fields=1):
    """追加一行（幂等：已经存在就不再写）。返回 True 表示这次真的写了。

    ``key_fields``：用前几个字段判重——来源白名单按 IP（1），KS 白名单按 `(open_id,label)`（2）。
    以前用"首字段 + 第二列也相等"，遇到别人手工写成 `100.64.0.11`（没有注释列）会漏判、重复追加。
    """
    text = ''
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        pass
    wanted = line.split()[:key_fields]
    for existing in text.splitlines():
        stripped = existing.strip()
        if not stripped or stripped.startswith('#'):
            continue
        if stripped.split()[:key_fields] == wanted:
            return False
    existed = path.exists()
    mode = (path.stat().st_mode & 0o777) if existed else 0o640
    owner = (path.stat().st_uid, path.stat().st_gid) if existed else None
    with path.open('a', encoding='utf-8') as handle:
        if comment:
            handle.write('# %s\n' % comment)
        handle.write(line + '\n')
    if not existed:
        # 新建文件时别用进程 umask 的默认值（KS 以 feishu-knowledge 跑，属主/权限要跟既有约定一致）。
        try:
            os.chmod(path, mode)
            if owner:
                os.chown(path, owner[0], owner[1])
        except OSError:
            pass
    return True


def _run(argv, timeout=30):
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return done.returncode, (done.stdout or '') + (done.stderr or '')
    except (OSError, subprocess.TimeoutExpired) as error:
        return 124, type(error).__name__


def _label_conflict(ks_allow, open_id, label):
    """同一 label 已经绑定给另一个 open_id → 拒绝（否则两台机会共用一行，撤销连坐）。"""
    try:
        text = ks_allow.read_text(encoding='utf-8')
    except OSError:
        return None
    wanted = str(label).strip()
    for line in text.splitlines():
        fields = line.split()
        if len(fields) >= 2 and fields[1] == wanted and fields[0] != open_id:
            return fields[0]
    return None


def apply_enrollment(*, peer_ip, open_id, label, name,
                     allow_list=DEFAULT_ALLOW_LIST, ks_allow=DEFAULT_KS_ALLOW,
                     runner=_run):
    """把一台机器放行：tailnet 源 IP + KS (open_id,label)。幂等。"""
    added_ip = False
    added_ks = False
    try:
        network = ipaddress.ip_address(peer_ip)
    except ValueError:
        raise EnrollError(400, 'bad_ip', '源 IP 解析失败')
    if network not in TAILNET_NET:
        if isinstance(network, ipaddress.IPv6Address):
            raise EnrollError(403, 'ipv6_unsupported',
                              '本服务只支持 IPv4 tailnet（100.64.0.0/10）；请用 IPv4 地址登记')
        raise EnrollError(403, 'not_tailnet',
                          '来源不在 tailnet 段（100.64.0.0/10）：登记服务只接受 tailnet 内的机器')
    conflict = _label_conflict(ks_allow, open_id, label)
    if conflict:
        raise EnrollError(409, 'label_conflict',
                          'label=%s 已经绑定给另一个身份（%s…）：同一台机的 label 必须唯一'
                          % (label, conflict[:8]))
    added_ip = _append_unique(allow_list, '%s   # %s (%s) via enroll' % (peer_ip, label, name),
                              key_fields=1)
    added_ks = _append_unique(ks_allow, '%s %s %s # via enroll' % (open_id, label, name),
                              key_fields=2)
    # 幂等的是**效果**不是"写行"：行早就存在但规则没生效时（上次 restart 失败），
    # 这里仍必须重跑 restart/reload，否则同一条命令永远 500、只能人工救（2026-12-01 圆桌 P1）。
    rc_guard, out_guard = runner(['systemctl', 'restart', 'ks-tailnet-guard'])
    rc_ks, out_ks = runner(['systemctl', 'reload', 'io.feishu-agent.knowledge'])
    # 回读核验：单位"restart 成功"不等于"规则真的生效"（例如 nft -f 失败、旧表被删）。
    rc_set, out_set = runner(['nft', 'list', 'set', 'inet', 'ksguard', 'allow'])
    if rc_set == 0 and peer_ip not in (out_set or ''):
        return {'applied_ip': added_ip, 'applied_ks': added_ks, 'guard_rc': 1,
                'ks_rc': rc_ks, 'guard_out': 'nft set 里没有 %s（规则未生效）' % peer_ip,
                'ks_out': out_ks[-200:]}
    if rc_guard != 0 or rc_ks != 0:
        return {'applied_ip': added_ip, 'applied_ks': added_ks,
                'guard_rc': rc_guard, 'ks_rc': rc_ks,
                'guard_out': out_guard[-200:], 'ks_out': out_ks[-200:]}
    return {'applied_ip': added_ip, 'applied_ks': added_ks,
            'guard_rc': rc_guard, 'ks_rc': rc_ks,
            'guard_out': out_guard[-200:], 'ks_out': out_ks[-200:]}


def handle_enroll(body, peer_ip, *, tokens=DEFAULT_TOKENS, allow_list=DEFAULT_ALLOW_LIST,
                  ks_allow=DEFAULT_KS_ALLOW, now=None, runner=None):
    """处理一次上报：校验令牌与形状 → 放行 → 消费令牌。返回 (status, payload)。"""
    now = time.time() if now is None else now
    token = body.get('token')
    claim = None
    try:
        record = load_token(token, tokens, now=now)
        open_id = str(body.get('open_id') or '').strip()
        label = str(body.get('label') or '').strip()
        name = str(body.get('name') or record.get('name') or '').strip()[:40]
        if not OPEN_ID.match(open_id):
            raise EnrollError(400, 'bad_open_id', 'open_id 形状不对（应 ou_ 开头、8..64 位字母数字）')
        if not LABEL.match(label):
            raise EnrollError(400, 'bad_label', 'label 形状不对（1..32 位 [A-Za-z0-9._-]）')
        if not NAME.match(name):
            raise EnrollError(400, 'bad_name', '姓名列形状不对：不许换行/#/控制字符（它会写进 root 拥有的白名单文件）')
        if record.get('open_id') and record['open_id'] != open_id:
            raise EnrollError(403, 'open_id_mismatch',
                              '令牌绑定的是另一个身份，不允许用它登记 %s' % open_id[:8] + '…')
        if record.get('label') and record['label'] != label:
            raise EnrollError(403, 'label_mismatch',
                              '令牌是发给 label=%r 的机器的，本次上报 label=%r' % (record['label'], label))
        # 原子认领：并发/重放只允许一个请求走到"写白名单"这一步。
        claim = claim_token(token, tokens, now=now)
        result = apply_enrollment(peer_ip=peer_ip, open_id=open_id, label=label, name=name,
                                  allow_list=allow_list, ks_allow=ks_allow,
                                  runner=runner or _run)
        if result['guard_rc'] != 0 or result['ks_rc'] != 0:
            # 应用没成功：**不消费令牌**，释放认领，让管理员/本人能重试同一条命令。
            raise EnrollError(500, 'apply_failed',
                              json.dumps(result, ensure_ascii=False)
                              + '；令牌未消费，可直接重跑（写行是幂等的）')
        lock = _token_lock(tokens)
        try:
            if not consume_token(token, tokens, now=now):
                raise EnrollError(500, 'consume_failed', '令牌已生效但消费失败：请管理员检查令牌库')
        finally:
            lock.close()
        release_claim(claim)
        return 200, {'ok': True, 'label': label, 'name': name, 'peer_ip': peer_ip,
                     'applied_ip': result['applied_ip'], 'applied_ks': result['applied_ks'],
                     'note': '已放行（tailnet 来源 + KS 身份各一行）；重跑同名是幂等的'}
    except EnrollError as error:
        if claim is not None:
            release_claim(claim)
        return error.status, {'ok': False, 'code': error.code, 'message': error.message}
    finally:
        if claim is not None:
            release_claim(claim)


def _make_handler(config):
    failures = {}

    def allow(peer_ip, now=None):
        """同一来源 IP 的滑动窗口限流（进程内；重启即清，够挡住误配置/暴力尝试）。"""
        now = time.time() if now is None else now
        window = [stamp for stamp in failures.get(peer_ip, []) if now - stamp < 60]
        if len(window) >= RATE_LIMIT_PER_MINUTE:
            failures[peer_ip] = window
            return False
        window.append(now)
        failures[peer_ip] = window
        return True

    class Handler(BaseHTTPRequestHandler):
        server_version = 'ks-enroll/1.0'

        def log_message(self, fmt, *args):  # noqa: A003 - 基类签名
            sys.stderr.write('[ks-enroll] %s - %s\n' % (self.client_address[0], fmt % args))

        def _send(self, status, payload):
            raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):  # noqa: N802 - 基类命名
            if self.path in ('/healthz', '/v1/healthz'):
                return self._send(200, {'ok': True, 'service': 'ks-enroll', 'version': '1.0'})
            return self._send(404, {'ok': False, 'code': 'not_found'})

        def do_POST(self):  # noqa: N802
            if self.path != '/v1/enroll':
                return self._send(404, {'ok': False, 'code': 'not_found'})
            try:
                length = int(self.headers.get('Content-Length') or 0)
            except ValueError:
                return self._send(400, {'ok': False, 'code': 'bad_length'})
            if length <= 0 or length > MAX_BODY:
                return self._send(413, {'ok': False, 'code': 'bad_body_size'})
            try:
                body = json.loads(self.rfile.read(length) or b'{}')
            except ValueError:
                return self._send(400, {'ok': False, 'code': 'bad_json'})
            if not isinstance(body, dict):
                return self._send(400, {'ok': False, 'code': 'bad_json'})
            # `--peer-ip-header` 只在**对端是回环**（本机反代）时才采信：否则任何能连到 8478
            # 的客户端都能自填 `X-Forwarded-For: 100.64.x.x` 伪造 tailnet 来源
            # （2026-12-01 圆桌 P2）。
            peer_ip = self.client_address[0]
            if not allow(peer_ip):
                return self._send(429, {'ok': False, 'code': 'rate_limited',
                                        'message': '登记太频繁：同一来源每分钟最多 %d 次'
                                                   % RATE_LIMIT_PER_MINUTE})
            header = config.get('peer_ip_header')
            if header and ipaddress.ip_address(peer_ip).is_loopback:
                peer_ip = self.headers.get(header) or peer_ip
            status, payload = handle_enroll(body, peer_ip, tokens=config['tokens'],
                                            allow_list=config['allow_list'],
                                            ks_allow=config['ks_allow'])
            # 日志只记结果与 label，不记令牌
            sys.stderr.write('[ks-enroll] enroll label=%s ip=%s -> %s %s\n'
                             % (body.get('label'), peer_ip, status, payload.get('code') or 'ok'))
            return self._send(status, payload)

    return Handler


def serve(listen, config):
    host, _, port = listen.rpartition(':')
    if not host:
        raise SystemExit('--listen 需要 host:port（建议 <tailnet-ip>:8478）')
    server = ThreadingHTTPServer((host, int(port)), _make_handler(config))
    sys.stderr.write('[ks-enroll] listening on %s\n' % listen)
    server.serve_forever()


def main(argv=None):
    parser = argparse.ArgumentParser(description='KS 入网登记服务（只监听 tailnet 地址）')
    parser.add_argument('--listen', default=None, help='默认 <tailnet-ip>:8478（否则取 127.0.0.1:8478）')
    parser.add_argument('--tokens', default=str(DEFAULT_TOKENS))
    parser.add_argument('--allow-list', default=str(DEFAULT_ALLOW_LIST))
    parser.add_argument('--ks-allow', default=str(DEFAULT_KS_ALLOW))
    parser.add_argument('--peer-ip-header', default=None,
                        help='若前面有反代，从该头取真实来源 IP（默认直接用 TCP 对端）')
    parser.add_argument('--check', action='store_true', help='只做自检（令牌库可读/目标文件可写）然后退出')
    args = parser.parse_args(argv)
    config = {'tokens': Path(args.tokens), 'allow_list': Path(args.allow_list),
              'ks_allow': Path(args.ks_allow), 'peer_ip_header': args.peer_ip_header}
    if args.check:
        problems = []
        if not config['tokens'].exists():
            problems.append('令牌库不存在：%s（先 ks-enroll-admin.py issue）' % config['tokens'])
        for key in ('allow_list', 'ks_allow'):
            path = config[key]
            if not path.parent.exists():
                problems.append('%s 的目录不存在：%s' % (key, path.parent))
        print(json.dumps({'ok': not problems, 'problems': problems}, ensure_ascii=False, indent=2))
        return 0 if not problems else 2
    listen = args.listen
    if not listen:
        listen = '127.0.0.1:8478'
    serve(listen, config)
    return 0


if __name__ == '__main__':
    sys.exit(main())
