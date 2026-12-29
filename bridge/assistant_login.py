"""First-use assistant connection wizard. Binds only to loopback, no business data."""

import base64
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time
from http.server import HTTPServer
from urllib.parse import urlsplit

from . import access, capabilities, desk_server, host, personal


def login_args(binary):
    scopes = set(capabilities.REQUIRED_SCOPES) | {'im:message.p2p_msg:get_as_user'}
    return [str(binary), 'auth', 'login', '--scope', ' '.join(sorted(scopes))]


def local_status(binary):
    try:
        proc = subprocess.run([str(binary), 'auth', 'status', '--json'], capture_output=True, timeout=12)
        result = json.loads(proc.stdout)
        user = result.get('identities', {}).get('user') or {}
        if proc.returncode == 0 and user.get('available'):
            return result.get('appId', ''), user.get('openId', '')
    except (AttributeError, ValueError, OSError, subprocess.TimeoutExpired):
        pass
    return '', ''


def qr(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme != 'https'
        or parsed.netloc != 'accounts.feishu.cn'
        or not parsed.path.endswith('/authorize')
    ):
        raise ValueError('请检查公司的飞书登录入口。')
    with tempfile.TemporaryDirectory() as temp:
        p = subprocess.run(
            [host.default_lark_binary(), 'auth', 'qrcode', url, '--output', 'login.png', '--size', '360'],
            capture_output=True,
            timeout=20,
            cwd=temp,
        )
        if p.returncode:
            raise ValueError('二维码生成失败。请检查飞书连接工具。')
        return base64.b64encode((Path(temp) / 'login.png').read_bytes()).decode()


def profile_path():
    return Path.home() / '.feishu-personal-agent-channel.json'


def profile_owner(path):
    cfg = {'assistant_channel': access.desk_models.read_channel(path)}
    root = access.private(cfg)
    return json.loads(access.secure_read(root / 'binding.json'))['owner'] if root else ''


def verify_profile(record, binary):
    from .identity.factory import build_identity
    from .identity.base import TransportError

    root = access.private({'assistant_channel': record})
    owner = json.loads(access.secure_read(root / 'binding.json'))['owner']
    cfg = dict(target_open_id=owner, assistant_channel=record, lark_binary=str(binary))
    access.company.ready(cfg)
    try:
        transport = build_identity(cfg)
        verified = transport.identity()
        if verified['openId'] != owner or transport.p2p_history_scope not in transport.user_scopes():
            raise ValueError
    except (TransportError, ValueError):
        raise ValueError('请核对飞书身份、消息检索、本人私聊与应用授权范围。') from None
    return owner


class Pair:
    def __init__(self, origin='', existing=None):
        self.origin = access.office_origin(origin) if origin else ''
        self.existing = existing or {}
        self.binary = host.default_lark_binary()
        self.pending = None
        self.done = None

    def handle(self, r):
        op = r['op']
        if op == 'info':
            return dict(origin=self.origin)
        if self.done or r.get('confirm') != personal.ACK:
            raise ValueError('请本人确认连接。')
        if self.origin:
            if op == 'begin':
                p = access.request(self.origin, '/pair', payload={})
                self.pending = (p['claim'], p['app'], time.monotonic() + 300)
                return dict(qr=qr(p['url']), url=p['url'])
            if op != 'claim' or not self.pending or time.monotonic() > self.pending[2]:
                raise ValueError('请重新扫码。')
            data = access.request(self.origin, '/claim', payload=dict(claim=self.pending[0], pin=r['pin']))
            if (
                data['app'] != self.pending[1]
                or self.existing
                and self.existing['target_open_id'] != data['owner']
            ):
                raise ValueError('企业应用或飞书账号不一致，请重新登录原账号。')
            url = self.origin + '/v1'
            available = access.catalog(url, data['model'], '', data['models'])
            if self.existing:
                old = access.identity(self.existing)
                channel = access.desk_models.gateway(self.existing)
                if not old or old['app'] != data['app'] or channel.url != url:
                    raise ValueError('公司登录入口或应用发生变化，需管理员重新核对。')
                # Repair uses a new private slot. The installer switches it only after confirmation.
            record = access.create(
                data['owner'],
                url,
                data['model'],
                available,
                available[0],
                office=dict(auth=data['auth'], app=data['app']),
            )
        else:
            if self.existing or op not in ('catalog', 'save'):
                raise ValueError('请使用原安装的工作台管理个人连接。')
            url = access.endpoint(r['url'])
            pem = r.get('pem', '')
            pin = access.check_ca(pem, r.get('pin', ''))
            ids = access.catalog(url, r['key'], pem)
            proof = personal._version([url, r['key'], ids, pin])
            if op == 'catalog':
                return dict(models=ids, proof=proof)
            if r['proof'] != proof or r['default'] not in ids:
                raise ValueError('模型或连接已变化，请重新获取型号。')
            app = r.get('app', '').strip()
            secret = r.get('secret', '')
            if app or secret:
                if (
                    not re.fullmatch('cli_[A-Za-z0-9]{6,80}', app)
                    or not secret
                    or (Path.home() / '.lark-cli').exists()
                ):
                    raise ValueError('已绑定的应用不能替换。新设备请同时核对 App ID 和 App Secret。')
                init = subprocess.run(
                    [
                        self.binary,
                        'config',
                        'init',
                        '--brand',
                        'feishu',
                        '--app-id',
                        app,
                        '--app-secret-stdin',
                    ],
                    input=secret.encode(),
                    capture_output=True,
                    timeout=45,
                )
                if init.returncode:
                    raise ValueError('应用初始化失败。请让管理员检查账号和授权。')
            bound, owner = local_status(self.binary)
            if not owner:
                login = subprocess.run(login_args(self.binary), capture_output=True, timeout=180)
                bound, owner = local_status(self.binary)
                if login.returncode or not owner:
                    raise ValueError('本人登录未通过，请核对飞书应用和个人授权。')
            if app and bound != app:
                raise ValueError('飞书应用不一致，已停止。')
            record = access.create(owner, url, r['key'], ids, r['default'], pem=pem, fingerprint=pin)
        try:
            owner = verify_profile(record, self.binary)
            path = access.store() / record['provider'] / 'channel.json' if self.existing else profile_path()
            if not self.existing:
                access.put(path, record)
            self.done = (owner, path)
            return dict(ok=True)
        except BaseException:
            access.discard(record)
            raise


class Handler(desk_server.Handler):
    image_policy = 'img-src data:; '

    def do_GET(self):
        if self.headers.get('Host') != self.server.host or self.path not in ('/', '/ui.js', '/style.css'):
            return self.send_bytes(403, b'{}')
        from .assistant_login_view import HTML, JS, CSS

        data, mime = {
            '/': (HTML, 'text/html'),
            '/ui.js': (JS, 'text/javascript'),
            '/style.css': (CSS, 'text/css'),
        }[self.path]
        self.send_bytes(200, data.encode(), mime + '; charset=utf-8')

    def do_POST(self):
        if (
            self.path != '/api'
            or self.headers.get('Host') != self.server.host
            or self.headers.get('Origin') != 'http://' + self.server.host
            or not secrets.compare_digest(
                self.headers.get('Authorization', '').encode(), ('Bearer ' + self.server.session).encode()
            )
            or self.headers.get_content_type() != 'application/json'
        ):
            return self.send_bytes(403, b'{}')
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 32768:
                raise ValueError('请求过大。')
            r = json.loads(self.rfile.read(size))
            if not isinstance(r, dict) or not all(isinstance(v, str) for v in r.values()):
                raise TypeError
            result = self.server.pair.handle(r)
        except ValueError as e:
            message = str(e) if str(e)[:1] and '\u4e00' <= str(e)[0] <= '\u9fff' else '请核对输入和服务配置。'
            return self.send_bytes(400, json.dumps(dict(error=message[:150])).encode())
        except (KeyError, IndexError, OSError, TypeError, AttributeError, subprocess.SubprocessError):
            return self.send_bytes(
                400, json.dumps(dict(error='连接失败，请核对公司服务和已有配置。')).encode()
            )
        self.send_bytes(200, json.dumps(result).encode())


class Server(HTTPServer):
    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(5)
        return sock, addr


def wizard(origin='', existing=None):
    pair = Pair(origin, existing)
    with Server(('127.0.0.1', 0), Handler) as server, tempfile.TemporaryDirectory() as tmp:
        server.timeout = 0.5
        server.host = '127.0.0.1:%d' % server.server_port
        server.session = secrets.token_urlsafe(36)
        server.pair = pair
        page = Path(tmp) / 'connect.html'
        access.put(
            page,
            '<meta name="referrer" content="no-referrer"><meta http-equiv="refresh" content="0;url=http://'
            + server.host
            + '/#'
            + server.session
            + '">',
        )
        if sys.platform == 'darwin':
            subprocess.run(['/usr/bin/open', str(page)], check=True)
        else:
            win = subprocess.check_output(['wslpath', '-w', str(page)], text=True).strip()
            subprocess.run(['explorer.exe', win], capture_output=True, timeout=20)
        end = time.monotonic() + 600
        while not pair.done and time.monotonic() < end:
            server.handle_request()
        if not pair.done:
            raise ValueError('连接向导已超时，请重开安装程序。')
        return pair.done


def company_origin():
    path = Path(__file__).resolve().parents[1] / 'office-url.txt'
    return access.office_origin(path.read_text().strip()) if path.exists() else ''


if __name__ == '__main__':
    try:
        os.umask(0o077)
        path = profile_path()
        if not path.exists():
            owner, _ = wizard(company_origin())
        else:
            owner = profile_owner(path)
            if owner:
                verify_profile(access.desk_models.read_channel(path), host.default_lark_binary())
        if owner:
            print(owner)
    except (ValueError, OSError, subprocess.SubprocessError):
        raise SystemExit('个人连接未完成，请核对飞书授权、公司网络和模型配额。')
