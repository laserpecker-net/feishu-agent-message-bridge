"""Company-side pilot service. Run behind a trusted HTTPS reverse proxy, never bundle its state."""

import argparse
import base64
import contextlib
import getpass
import hashlib
import http.client
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge import access, capabilities, company
from cryptography.fernet import Fernet, InvalidToken

FEISHU = 'https://open.feishu.cn'
TOKEN = '/open-apis/authen/v2/oauth/token'
SCOPES = set(capabilities.REQUIRED_SCOPES) | {
    'im:message.p2p_msg:get_as_user',
    'offline_access',
    'contact:user.base:readonly',
}
DAY = 86400


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


def check(condition):
    if not condition:
        raise ValueError('连接未获授权或已失效。')


class Office:
    def __init__(self, folder, vault):
        self.root = access.private_dir(Path(folder), True)
        # The key is supplied independently of the DB and its backups.
        self.cipher = Fernet(access.secure_read(vault, 256).strip().encode())
        self.lock = threading.RLock()
        self.starts = {}
        path = self.root / 'office.sqlite3'
        if not path.exists():
            access.put(path, '')
        if path.is_symlink() or path.stat().st_mode & 0o077 or path.stat().st_uid != os.getuid():
            raise ValueError('服务数据目录权限错误。')
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        version = self.db.execute('PRAGMA user_version').fetchone()[0]
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone() and version != 1:
            self.db.close()
            raise ValueError('旧试点库缺少已核实的账号归属，请另建加密库并重新登记。')
        self.db.executescript("""
        PRAGMA secure_delete=ON;
        CREATE TABLE IF NOT EXISTS company(id INTEGER PRIMARY KEY CHECK(id=1), config TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS employee(owner TEXT PRIMARY KEY, secret TEXT NOT NULL, models TEXT,
            user_id INTEGER NOT NULL UNIQUE, token_id INTEGER NOT NULL UNIQUE, revision TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS changes(at INTEGER, action TEXT, subject TEXT, models TEXT);
        CREATE TABLE IF NOT EXISTS pairing(state TEXT PRIMARY KEY, claim TEXT UNIQUE, verifier TEXT,
            expires INTEGER, pin TEXT, identity TEXT, failures INTEGER DEFAULT 0, owner TEXT);
        CREATE TABLE IF NOT EXISTS device(auth TEXT PRIMARY KEY, model TEXT UNIQUE, owner TEXT,
            expires INTEGER, identity TEXT);
        PRAGMA user_version=1;
        """)

    def seal(self, purpose, value):
        return self.cipher.encrypt(json.dumps([purpose, value]).encode()).decode()

    def open(self, purpose, ciphertext):
        try:
            context, value = json.loads(self.cipher.decrypt(ciphertext.encode()))
        except InvalidToken:
            raise ValueError('公司服务密钥或记录不匹配。') from None
        check(context == purpose)
        return value

    def changed(self, action, owner, models=()):
        self.db.execute(
            'INSERT INTO changes VALUES(?,?,?,?)',
            (int(time.time()), action, digest(owner), json.dumps(list(models))),
        )

    def settings(self):
        with self.lock:
            row = self.db.execute('SELECT config FROM company WHERE id=1').fetchone()
            check(row)
            return self.open('config', row[0])

    def configure(self, origin, app, secret, tenant, url, models, ca='', documents=False):
        origin = access.office_origin(origin)
        check(not urlsplit(origin).path and re.fullmatch(r'cli_[a-zA-Z0-9]+', app) and tenant and secret)
        check(
            len(set(models)) == len(models)
            and 0 < len(models) <= 32
            and all(access.MODEL.fullmatch(m) and m != 'auto' for m in models)
        )
        check(urlsplit(access.endpoint(url)).netloc.lower() != urlsplit(origin).netloc.lower())
        if ca:
            access.digest_ca(ca)
        current = dict(
            origin=origin,
            app=app,
            secret=secret,
            tenant=tenant,
            base=access.endpoint(url),
            models=models,
            ca=ca,
            documents=documents,
        )
        # Keep the upstream destination and its employees in one database.
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            if self.db.execute('SELECT 1 FROM company').fetchone():
                old = self.settings()
                check(all(current[k] == old[k] for k in ('origin', 'app', 'tenant', 'base', 'ca')))
            else:
                check(not self.db.execute('SELECT 1 FROM employee').fetchone())
            self.db.execute('INSERT OR REPLACE INTO company VALUES (1,?)', (self.seal('config', current),))
            # A later expansion must not restore a permission removed here.
            for row in self.db.execute('SELECT owner,models FROM employee').fetchall():
                old_models = json.loads(row['models'])
                keep = [m for m in old_models if m in models]
                if keep != old_models:
                    self.db.execute(
                        'UPDATE employee SET models=? WHERE owner=?', (json.dumps(keep), row['owner'])
                    )
                    self.changed('narrow', row['owner'], keep)
            self.changed('configure', app, models)

    @staticmethod
    def verify(cfg, key, user_id, token_id):
        # Server-to-server only. Never use a directory listing as identity proof.
        raw = access.request(cfg['base'], '/assistant/account', bearer=key, ca=cfg['ca'])
        quota = company.wallet(raw)
        check(type(user_id) is int and type(token_id) is int and user_id > 0 and token_id > 0)
        check(type(raw.get('user_id')) is int and raw['user_id'] == user_id)
        check(type(raw.get('token_id')) is int and raw['token_id'] == token_id)
        return quota

    def assign(self, owner, key, models, user_id, token_id):
        check(re.fullmatch(r'ou_[A-Za-z0-9_-]+', owner) and access.KEY.fullmatch(key))
        cfg = self.settings()
        check(models and len(models) == len(set(models)) and set(models) <= set(cfg['models']))
        self.verify(cfg, key, user_id, token_id)
        ids = access.catalog(cfg['base'], key, cfg['ca'], cfg['models'])
        check(set(models) <= set(ids))
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            check(cfg == self.settings())
            old = self.db.execute('SELECT user_id FROM employee WHERE owner=?', (owner,)).fetchone()
            check(not old or old[0] == user_id)
            check(
                not self.db.execute(
                    'SELECT 1 FROM employee WHERE owner<>? AND (user_id=? OR token_id=?)',
                    (owner, user_id, token_id),
                ).fetchone()
            )
            self._remove(owner)
            revision = secrets.token_hex(16)
            sealed = self.seal([owner, user_id, token_id, revision], key)
            self.db.execute(
                'INSERT INTO employee VALUES(?,?,?,?,?,?)',
                (owner, sealed, json.dumps(models), user_id, token_id, revision),
            )
            self.changed('assign', owner, models)

    def _remove(self, owner):
        self.db.execute('DELETE FROM device WHERE owner=?', (owner,))
        self.db.execute('DELETE FROM pairing WHERE owner=?', (owner,))
        self.db.execute('DELETE FROM employee WHERE owner=?', (owner,))

    def revoke(self, owner):
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            check(self.db.execute('SELECT 1 FROM employee WHERE owner=?', (owner,)).fetchone())
            self._remove(owner)
            self.changed('revoke', owner)

    def grant(self, row):
        cfg = self.settings()
        key = self.open([row['owner'], row['user_id'], row['token_id'], row['revision']], row['secret'])
        quota = self.verify(cfg, key, row['user_id'], row['token_id'])
        allowed = [m for m in cfg['models'] if m in json.loads(row['models'])]
        check(allowed)
        online = access.catalog(cfg['base'], key, cfg['ca'], allowed)
        allowed = [m for m in allowed if m in online]
        check(allowed)
        return cfg, key, allowed, quota

    def begin(self, source=None):
        cfg = self.settings()
        state, claim, verifier = [secrets.token_urlsafe(36) for _ in range(3)]
        with self.lock, self.db:
            now = int(time.time())
            if source is not None:
                peer = digest(str(ipaddress.ip_address(source)))
                self.starts = {k: v for k, v in self.starts.items() if now - v[0] < 300}
                first, count = self.starts.get(peer, (now, 0))
                check(count < 12)
                self.starts[peer] = (first, count + 1)
            for name in ('pairing', 'device'):
                self.db.execute('DELETE FROM ' + name + ' WHERE expires<=?', (now,))
            check(self.db.execute('SELECT COUNT(*) FROM pairing').fetchone()[0] < 256)
            self.db.execute(
                'INSERT INTO pairing(state,claim,verifier,expires) VALUES(?,?,?,?)',
                (digest(state), digest(claim), self.seal(['verifier', digest(state)], verifier), now + 300),
            )
        params = dict(
            client_id=cfg['app'],
            redirect_uri=cfg['origin'] + '/callback',
            response_type='code',
            scope=' '.join(
                sorted(
                    SCOPES
                    | ({'docx:document:readonly', 'wiki:wiki:readonly'} if cfg.get('documents') else set())
                )
            ),
            state=state,
            code_challenge_method='S256',
            code_challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip('='),
        )
        return dict(
            claim=claim,
            app=cfg['app'],
            url='https://accounts.feishu.cn/open-apis/authen/v1/authorize?' + urlencode(params),
        )

    def _exchange(self, **fields):
        cfg = self.settings()
        value = access.request(
            FEISHU, TOKEN, payload=dict(client_id=cfg['app'], client_secret=cfg['secret'], **fields)
        )
        check(
            value.get('access_token')
            and value.get('refresh_token')
            and (SCOPES - {'offline_access'}) <= set(value.get('scope', '').split())
        )
        who = access.request(FEISHU, '/open-apis/authen/v1/user_info', bearer=value['access_token']).get(
            'data', {}
        )
        check(who.get('tenant_key') == cfg['tenant'] and who.get('open_id'))
        return dict(
            owner=who['open_id'],
            user=who.get('name', ''),
            scope=value['scope'],
            access=value['access_token'],
            refresh=value['refresh_token'],
            until=time.time() + int(value['expires_in']),
        )

    def callback(self, state, code):
        with self.lock, self.db:
            q = 'state=? AND expires>? AND verifier IS NOT NULL'
            row = self.db.execute('SELECT * FROM pairing WHERE ' + q, (digest(state), time.time())).fetchone()
            check(row and code)
            self.db.execute('UPDATE pairing SET verifier=NULL WHERE state=?', (digest(state),))
        who = self._exchange(
            grant_type='authorization_code',
            code=code,
            code_verifier=self.open(['verifier', digest(state)], row['verifier']),
            redirect_uri=self.settings()['origin'] + '/callback',
        )
        pin = '%06d' % secrets.randbelow(1000000)
        with self.lock, self.db:
            if not self.db.execute('SELECT 1 FROM employee WHERE owner=?', (who['owner'],)).fetchone():
                raise Unassigned()
            check(
                self.db.execute(
                    'UPDATE pairing SET identity=?,pin=?,owner=? WHERE state=? AND expires>?',
                    (
                        self.seal(['pair', digest(state)], who),
                        digest(pin),
                        who['owner'],
                        digest(state),
                        time.time(),
                    ),
                ).rowcount
            )
        return pin

    def claim(self, claim, pin):
        with self.lock, self.db:
            row = self.db.execute(
                'SELECT * FROM pairing WHERE claim=? AND expires>? AND failures<5',
                (digest(claim), time.time()),
            ).fetchone()
            check(row and row['pin'])
            if not secrets.compare_digest(row['pin'], digest(pin)):
                self.db.execute('UPDATE pairing SET failures=failures+1 WHERE claim=?', (digest(claim),))
                self.db.commit()
                raise ValueError('配对码错误。')
            user = self.open(['pair', row['state']], row['identity'])
            check(user['owner'] == row['owner'])
            record = self.db.execute('SELECT * FROM employee WHERE owner=?', (user['owner'],)).fetchone()
            check(record)
        cfg, _, allowed, _ = self.grant(record)
        with self.lock, self.db:
            self.db.execute('BEGIN IMMEDIATE')
            check(
                self.settings() == cfg
                and self.db.execute(
                    'SELECT 1 FROM employee WHERE owner=? AND revision=?', (user['owner'], record['revision'])
                ).fetchone()
            )
            check(
                self.db.execute(
                    'DELETE FROM pairing WHERE claim=? AND expires>? AND failures<5',
                    (digest(claim), time.time()),
                ).rowcount
                == 1
            )
            auth, model = secrets.token_urlsafe(36), secrets.token_urlsafe(36)
            self.db.execute(
                'INSERT INTO device VALUES(?,?,?,?,?)',
                (
                    digest(auth),
                    digest(model),
                    user['owner'],
                    time.time() + 30 * DAY,
                    self.seal(['device', digest(auth)], user),
                ),
            )
            return dict(
                owner=user['owner'],
                model=model,
                auth=auth,
                models=allowed,
                app=self.settings()['app'],
                user=user['user'],
            )

    def device(self, token, purpose):
        check(token and purpose in ('auth', 'model'))
        row = self.db.execute(
            'SELECT d.*,e.secret,e.models,e.user_id,e.token_id,e.revision FROM device d JOIN employee e USING(owner) WHERE d.'
            + purpose
            + '=? AND d.expires>?',
            (digest(token), time.time()),
        ).fetchone()
        check(row)
        return row

    def fresh(self, token, purpose):
        with self.lock, self.db:
            row = self.device(token, purpose)
            data = self.open(['device', row['auth']], row['identity'])
            check(row['owner'] == data['owner'])
            if data['until'] < time.time() + 180:
                data = self._exchange(grant_type='refresh_token', refresh_token=data['refresh'])
                check(data['owner'] == row['owner'] and data['until'] > time.time() + 10)
                check(
                    self.db.execute(
                        'UPDATE device SET identity=? WHERE auth=? AND expires>?',
                        (self.seal(['device', row['auth']], data), row['auth'], time.time()),
                    ).rowcount
                )
            return row, data

    def account(self, token):
        _, data = self.fresh(token, 'auth')
        return dict(
            {k: v for k, v in data.items() if k != 'refresh'},
            documents=self.settings().get('documents', False),
        )

    def permissions(self, token):
        row, _ = self.fresh(token, 'model')
        cfg, key, allowed, quota = self.grant(row)
        with self.lock:
            check(self.device(token, 'model')['revision'] == row['revision'] and self.settings() == cfg)
        return cfg, key, allowed, quota

    def model(self, token, body):
        cfg, key, allowed, quota = self.permissions(token)
        if body is None:
            return allowed
        check(
            isinstance(body, dict) and body.get('model') in allowed and isinstance(body.get('messages'), list)
        )
        if company.exhausted(quota):
            raise Exhausted()
        return cfg, key


class Unassigned(ValueError):
    pass


class Exhausted(ValueError):
    pass


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never keep callback URLs, credentials or prompts.

    def reply(self, obj, status=200):
        data = json.dumps(obj, ensure_ascii=False).encode() if isinstance(obj, dict) else obj.encode()
        self.send_response(status)
        self.send_header(
            'Content-Type',
            ('application/json' if isinstance(obj, dict) else 'text/plain') + '; charset=utf-8',
        )
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def chat(self, token, body):
        check(isinstance(body, dict))
        cfg, key = self.server.office.model(token, body)
        url = urlsplit(cfg['base'])
        context = ssl.create_default_context()
        if cfg['ca']:
            context.load_verify_locations(cadata=cfg['ca'])
        conn = http.client.HTTPSConnection(url.hostname, url.port, context=context, timeout=120)
        with contextlib.closing(conn):
            conn.request(
                'POST',
                url.path + '/chat/completions',
                json.dumps(body).encode(),
                {'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'},
            )
            response = conn.getresponse()
            if response.status != 200:
                return self.reply(
                    {'error': 'upstream'}, response.status if response.status in (401, 403, 402, 429) else 502
                )
            kind = response.getheader('Content-Type', '').split(';')[0].strip()
            check(kind in ('application/json', 'text/event-stream'))
            self.send_response(200)
            self.send_header('Content-Type', kind)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Accel-Buffering', 'no')
            self.end_headers()
            for part in iter(lambda: response.read1(16384), b''):
                self.wfile.write(part)

    def dispatch(self):
        self.connection.settimeout(20)
        office = self.server.office
        try:
            auth = self.headers.get('Authorization', '')
            token = auth.removeprefix('Bearer ') if auth.startswith('Bearer ') else ''
            if self.command == 'GET':
                if self.path.startswith('/callback?'):
                    params = parse_qs(urlsplit(self.path).query)
                    pin = office.callback(params['state'][0], params['code'][0])
                    return self.reply(
                        '请只在你本人刚刚打开的飞书助理上输入配对码 ' + pin + ' 。若未申请，请勿转发。'
                    )
                if self.path == '/v1/assistant/account':
                    return self.reply(office.permissions(token)[3])
                if self.path == '/v1/models':
                    return self.reply(dict(data=[dict(id=x) for x in office.model(token, None)]))
            else:
                n = int(self.headers.get('Content-Length', '0'))
                check(0 < n <= 4 * 1024 * 1024 and self.headers.get_content_type() == 'application/json')
                body = json.loads(self.rfile.read(n))
                if self.path == '/pair':
                    peers = self.headers.get_all('X-Real-IP') or []
                    try:
                        if len(peers) != 1:
                            raise ValueError
                        peer = ipaddress.ip_address(peers[0])
                    except ValueError:
                        return self.reply(dict(error='proxy configuration'), 503)
                    return self.reply(office.begin(str(peer)))
                if self.path == '/claim':
                    return self.reply(office.claim(body['claim'], body['pin']))
                if self.path == '/account':
                    return self.reply(office.account(token))
                if self.path == '/v1/chat/completions':
                    return self.chat(token, body)
        except Unassigned:
            return self.reply(
                '本人尚未开通。请让管理员核对当前企业应用和个人网关账号，开通后重新扫码。无需发送密码或 Key。',
                403,
            )
        except Exhausted:
            return self.reply(dict(error='quota exhausted'), 402)
        except (
            ValueError,
            OSError,
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
            http.client.HTTPException,
        ):
            if self.path.startswith('/callback?'):
                return self.reply('登录未完成，请核对企业、应用授权和个人额度绑定后重新扫码。', 403)
        self.reply(dict(error='authorization or policy check failed'), 403)

    do_POST = do_GET = dispatch


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description='公司个人助理接入管理，数据目录只限服务管理员。')
    parser.add_argument('action', choices=['configure', 'assign', 'revoke', 'serve'])
    parser.add_argument('--state', type=Path, required=True)
    parser.add_argument('--vault', type=Path, required=True, help='独立保存的公司服务加密密钥文件')
    parser.add_argument('--port', type=int, default=8823)
    args = parser.parse_args()
    if args.action != 'serve' and not sys.stdin.isatty():
        raise SystemExit('请在管理员本机交互终端运行。')
    if args.state.resolve() in args.vault.resolve().parents:
        raise ValueError('密钥文件必须独立于状态目录。')
    if (
        args.action == 'configure'
        and not args.vault.exists()
        and not (args.state / 'office.sqlite3').exists()
    ):
        access.private_dir(args.vault.parent)
        access.put(args.vault, Fernet.generate_key().decode())
    office = Office(args.state, args.vault)
    if args.action == 'configure':
        origin = input('对外 HTTPS 域名（不含路径） ').strip()
        app = input('飞书 App ID ').strip()
        tenant = input('企业 tenant_key ').strip()
        url = input('公司模型 Base URL ').strip()
        models = input('批准的模型，空格分隔，第一项为默认 ').split()
        ca = input('公司网关 PEM 根证书文件（可留空） ').strip()
        pem = Path(ca).read_text() if ca else ''
        if pem:
            access.check_ca(pem, input('管理员核发的证书 SHA-256 ').strip())
        documents = (
            input('已批准读取飞书新版文档与知识空间并在登录时申请？输入 yes 开启，默认关闭 ').strip() == 'yes'
        )
        office.configure(
            origin, app, getpass.getpass('飞书 App Secret '), tenant, url, models, pem, documents
        )
    elif args.action == 'serve':
        srv = ThreadingHTTPServer(('127.0.0.1', args.port), Handler)
        srv.office = office
        srv.serve_forever()
    else:
        owner = input('同一飞书应用内的员工 open_id ').strip()
        if args.action == 'assign':
            cfg = office.settings()
            user_id = int(input('已核实的个人网关账号编号 '))
            token_id = int(input('归属于该账号的令牌编号 '))
            key = getpass.getpass('已分配给该员工的个人 Key ')
            print('公司批准的模型', ' '.join(cfg['models']))
            models = input('本人的模型清单，空格分隔 ').split()
            if input('确认本人归属和授权，替换会撤销旧设备，输入 yes 继续 ').strip() != 'yes':
                raise SystemExit('已取消。')
            office.assign(owner, key, models, user_id, token_id)
        else:
            office.revoke(owner)
        print('已更新。未改动网关预算。')


if __name__ == '__main__':
    try:
        main()
    except (ValueError, OSError, sqlite3.Error):
        raise SystemExit(
            '未完成。请检查服务配置、个人 Key、账号是否已绑定及数据目录。更换企业、应用、入口、网关或证书请重新建库。'
        )
