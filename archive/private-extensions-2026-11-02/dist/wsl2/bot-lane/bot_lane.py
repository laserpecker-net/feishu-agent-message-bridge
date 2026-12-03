#!/usr/bin/env python3
"""bot 通道：以 Peggy（应用 bot 身份）轮询群消息，把「@Peggy」的消息放进队列，
供远程消费者（DSH）claim → 处理 → reply，回复以 Peggy 身份发出。

为什么用轮询而不是事件订阅：
  * 飞书对同一应用的长连接有"全局只能一个消费者"的约束，本应用已有陈旧连接占位；
  * bridge 本身也是轮询（检索 API），架构一致；
  * bot 身份可以直接读群历史（`GET /im/v1/messages?container_id_type=chat`），
    返回的 `mentions[]` 里带被 @ 对象的 open_id，过滤非常直接。

HTTP 契约与 bridge 的 events 网关保持一致（Bearer token；claim/reply/ack/fail），
所以 Windows 侧的 claim.ps1 / reply.ps1 / fail.ps1 只要换 base URL 和 token 路径即可复用。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOME = Path(os.environ.get('BOT_LANE_HOME', str(Path.home() / '.feishu-bot-lane')))
DB_PATH = HOME / 'state.sqlite3'
TOKEN_PATH = HOME / 'gateway-token'
CONFIG_PATH = HOME / 'config.json'
LARK = os.environ.get('LARK_BINARY', '/usr/local/bin/lark-cli')
BOT_OPEN_ID = 'ou_example000000000000000000000002'
BOT_NAME = 'Peggy'
APP_ID = 'cli_example00000000'
# 用户常手打「@Peggy」（不会产生 mentions），默认放宽为文本也算呼叫；设 BOT_LOOSE_MENTION=0 关闭。
LOOSE_MENTION = os.environ.get('BOT_LOOSE_MENTION', '1') != '0'

DEFAULTS = {
    'port': 8768,
    'poll_seconds': 10,
    'chats_refresh_seconds': 300,
    'backfill_ms': 300_000,      # 首次运行回看 5 分钟
    'lease_seconds': 900,
    'max_attempts': 5,
    'reply_timeout_seconds': 600,
}

DB_LOCK = threading.Lock()


# ---------------------------------------------------------------- 基础工具

def log(msg: str) -> None:
    print(f'[{time.strftime("%H:%M:%S")}] {msg}', flush=True)


def config() -> dict:
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(CONFIG_PATH.read_text()))
    except FileNotFoundError:
        pass
    except Exception as exc:  # 配置损坏不应该让服务起不来
        log(f'config unreadable ({exc}); using defaults')
    return cfg


def ensure_token() -> str:
    if TOKEN_PATH.exists():
        tok = TOKEN_PATH.read_text().strip()
        if tok:
            return tok
    tok = secrets.token_hex(24)
    TOKEN_PATH.write_text(tok)
    os.chmod(TOKEN_PATH, 0o600)
    log(f'generated gateway token at {TOKEN_PATH}')
    return tok


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    return conn


def init_db() -> None:
    with DB_LOCK, db() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id TEXT UNIQUE NOT NULL,
                chat_id TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'message',
                payload TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending',
                consumer TEXT, claim_token TEXT, lease_until REAL,
                attempts INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL, next_due REAL NOT NULL DEFAULT 0,
                acked_at REAL, error TEXT, reply_message_id TEXT
            );
            CREATE INDEX IF NOT EXISTS events_state ON events(state, next_due);
            CREATE TABLE IF NOT EXISTS chat_state (
                chat_id TEXT PRIMARY KEY, last_ts INTEGER NOT NULL DEFAULT 0
            );
            """
        )


def lark(args: list[str], timeout: int = 60) -> dict:
    """跑一次 lark-cli，返回解析后的 JSON（失败返回 {'ok': False, 'error': ...}）。"""
    proc = subprocess.run([LARK, *args, '--format', 'json'], capture_output=True, text=True, timeout=timeout)
    out = proc.stdout.strip()
    try:
        return json.loads(out)
    except Exception:
        return {'ok': False, 'error': {'type': 'cli', 'message': (out or proc.stderr)[:400]}}


# ---------------------------------------------------------------- 轮询采集

def bot_chats() -> list[dict]:
    rows, token = [], None
    for _ in range(10):
        params = {'page_size': 50}
        if token:
            params['page_token'] = token
        res = lark(['api', 'GET', '/open-apis/im/v1/chats', '--params', json.dumps(params), '--as', 'bot'])
        if not res.get('ok'):
            log(f'bot_chats failed: {res.get("error")}')
            return rows
        data = res.get('data') or {}
        rows.extend(data.get('items') or [])
        token = data.get('page_token')
        if not data.get('has_more') or not token:
            break
    return rows


def mentioned(mentions: list[dict] | None) -> bool:
    for m in mentions or []:
        if m.get('id') == BOT_OPEN_ID:
            return True
    return False


def directed_at_bot(text: str, mentions: list[dict] | None) -> bool:
    """真提及优先；用户手打「@Peggy」没有 mentions 时也算呼叫（loose_mention 可关）。

    防自问自答：我们自己发出的回复正文里可能提到「@Peggy」（例如"以后可以直接 @Peggy"），
    这类消息会被 loose mention 误判成"在叫 Peggy"，进而被再次消费、无限循环。
    凡是带我方署名的正文，一律不算呼叫。
    """
    if isinstance(text, str) and ('此消息来自Peggy' in text or '来自同事A的AI助手' in text):
        return False
    if mentioned(mentions):
        return True
    if not LOOSE_MENTION:
        return False
    if not isinstance(text, str):
        return False
    low = text.lower()
    for tag in (f'@{BOT_NAME.lower()}', f'@{BOT_NAME.lower()}\u2005', f'{BOT_NAME.lower()}\uff0c'):
        if tag in low:
            return True
    return low.startswith(BOT_NAME.lower())


def fetch_since(chat_id: str, start_ms: int, now_ms: int) -> list[dict]:
    out, token = [], None
    for _ in range(5):
        params = {
            'container_id_type': 'chat',
            'container_id': chat_id,
            'start_time': str(start_ms // 1000),
            'end_time': str(now_ms // 1000 + 1),
            'sort_type': 'ByCreateTimeAsc',
            'page_size': 50,
        }
        if token:
            params['page_token'] = token
        res = lark(['api', 'GET', '/open-apis/im/v1/messages', '--params', json.dumps(params), '--as', 'bot'])
        if not res.get('ok'):
            log(f'fetch_since({chat_id}) failed: {res.get("error")}')
            break
        data = res.get('data') or {}
        out.extend(data.get('items') or [])
        token = data.get('page_token')
        if not data.get('has_more') or not token:
            break
    return out


def render_text(msg: dict) -> str:
    body = (msg.get('body') or {}).get('content') or ''
    try:
        obj = json.loads(body)
    except Exception:
        return body
    text = obj.get('text') if isinstance(obj, dict) else None
    if isinstance(text, str):
        return text
    return body


def enqueue(msg: dict) -> bool:
    """把一条消息写入队列；返回是否新增。"""
    mid = msg.get('message_id')
    if not mid:
        return False
    payload = {
        'chat_id': msg.get('chat_id') or '',
        'message_id': mid,
        'text': render_text(msg),
        'sender_id': ((msg.get('sender') or {}).get('id') or ''),
        'sender_type': ((msg.get('sender') or {}).get('sender_type') or ''),
        'create_ms': int(msg.get('create_time') or 0),
        'mentions': [m.get('id') for m in (msg.get('mentions') or [])],
        'lane': 'bot',
    }
    with DB_LOCK, db() as conn:
        try:
            conn.execute(
                'INSERT INTO events(message_id,chat_id,payload,created_at) VALUES(?,?,?,?)',
                (mid, payload['chat_id'], json.dumps(payload, ensure_ascii=False), time.time()),
            )
            return True
        except sqlite3.IntegrityError:
            return False


def poll_once(cfg: dict, chats: list[str]) -> None:
    now_ms = int(time.time() * 1000)
    for chat_id in chats:
        with DB_LOCK, db() as conn:
            row = conn.execute('SELECT last_ts FROM chat_state WHERE chat_id=?', (chat_id,)).fetchone()
            last = row['last_ts'] if row else 0
        start = last or (now_ms - cfg['backfill_ms'])
        msgs = fetch_since(chat_id, start, now_ms)
        newest = last
        added = 0
        for msg in msgs:
            ct = int(msg.get('create_time') or 0)
            newest = max(newest, ct)
            sender_type = ((msg.get('sender') or {}).get('sender_type') or '')
            if sender_type == 'app':        # 不处理 bot 自己发的
                continue
            if not directed_at_bot(render_text(msg), msg.get('mentions')):
                continue
            if enqueue(msg):
                added += 1
                log(f'queued {msg.get("message_id")} in {chat_id}: {render_text(msg)[:60]}')
        if newest != last:
            with DB_LOCK, db() as conn:
                conn.execute(
                    'INSERT INTO chat_state(chat_id,last_ts) VALUES(?,?) '
                    'ON CONFLICT(chat_id) DO UPDATE SET last_ts=excluded.last_ts',
                    (chat_id, newest),
                )


def poller(cfg: dict, stop: threading.Event) -> None:
    chats, refreshed = [], 0.0
    while not stop.is_set():
        try:
            if time.time() - refreshed > cfg['chats_refresh_seconds']:
                chats = [c['chat_id'] for c in bot_chats() if c.get('chat_id')]
                refreshed = time.time()
                log(f'bot chats: {chats}')
            poll_once(cfg, chats)
        except Exception as exc:  # 采集失败不能拖垮服务
            log(f'poll error: {exc!r}')
        stop.wait(cfg['poll_seconds'])


def reaper(cfg: dict, stop: threading.Event) -> None:
    """租约过期的回 pending；尝试次数超限的进 dead。"""
    while not stop.wait(15):
        now = time.time()
        with DB_LOCK, db() as conn:
            conn.execute(
                "UPDATE events SET state='dead',error='lease expired, attempts exhausted',lease_until=NULL "
                "WHERE state='leased' AND lease_until<=? AND attempts>=?",
                (now, cfg['max_attempts']),
            )
            conn.execute(
                "UPDATE events SET state='pending',consumer=NULL,claim_token=NULL,lease_until=NULL,next_due=0 "
                "WHERE state='leased' AND lease_until<=? AND attempts<?",
                (now, cfg['max_attempts']),
            )
            conn.execute(
                "UPDATE events SET state='pending',next_due=0,error=NULL WHERE state='failed' AND next_due<=?",
                (now,),
            )


# ---------------------------------------------------------------- HTTP 网关

class Handler(BaseHTTPRequestHandler):
    cfg: dict = {}
    server_version = 'feishu-bot-lane/1'

    def log_message(self, fmt, *args):  # 安静一点，错误自己打
        pass

    # --- helpers
    def _json(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self) -> bool:
        token = ensure_token()
        header = self.headers.get('Authorization') or ''
        return header == f'Bearer {token}'

    def _body(self) -> dict:
        length = int(self.headers.get('Content-Length') or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode() or '{}')
        except Exception:
            return {}

    def _event(self, event_id: int) -> sqlite3.Row | None:
        with DB_LOCK, db() as conn:
            return conn.execute('SELECT * FROM events WHERE id=?', (event_id,)).fetchone()

    # --- routes
    def do_GET(self):
        if self.path == '/health':
            return self._json(200, {'ok': True, 'service': 'feishu-bot-lane', 'time': time.time()})
        if not self._authorized():
            return self._json(401, {'ok': False, 'error': 'unauthorized'})
        if self.path == '/v1/events/status':
            with DB_LOCK, db() as conn:
                states = {r['state']: r['n'] for r in conn.execute('SELECT state,COUNT(*) n FROM events GROUP BY state')}
                consumers = [dict(r) for r in conn.execute(
                    'SELECT consumer,COUNT(*) claims FROM events WHERE consumer IS NOT NULL GROUP BY consumer')]
            return self._json(200, {'ok': True, 'lane': 'bot', 'events': {'states': states, 'consumers': consumers}})
        match = re.fullmatch(r'/v1/events/(\d+)', self.path)
        if match:
            row = self._event(int(match.group(1)))
            if not row:
                return self._json(404, {'ok': False, 'error': 'not found'})
            return self._json(200, {'ok': True, 'event': dict(row)})
        return self._json(404, {'ok': False, 'error': 'not found'})

    def do_POST(self):
        if not self._authorized():
            return self._json(401, {'ok': False, 'error': 'unauthorized'})
        body = self._body()

        if self.path == '/v1/events/claim':
            return self._claim(body)

        match = re.fullmatch(r'/v1/events/(\d+)/(reply|ack|fail)', self.path)
        if not match:
            return self._json(404, {'ok': False, 'error': 'not found'})
        event_id, action = int(match.group(1)), match.group(2)
        if action == 'reply':
            return self._reply(event_id, body)
        if action == 'ack':
            return self._ack(event_id, body)
        return self._fail(event_id, body)

    def _claim(self, body: dict):
        consumer = str(body.get('consumer') or '').strip()
        if not consumer:
            return self._json(400, {'ok': False, 'error': 'consumer required'})
        limit = max(1, min(int(body.get('limit') or 5), 20))
        lease = max(30, int(body.get('lease_seconds') or self.cfg['lease_seconds']))
        now = time.time()
        claimed = []
        with DB_LOCK, db() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE state='pending' AND next_due<=? ORDER BY id LIMIT ?",
                (now, limit),
            ).fetchall()
            for row in rows:
                token = uuid.uuid4().hex
                conn.execute(
                    "UPDATE events SET state='leased',consumer=?,attempts=attempts+1,"
                    "lease_until=?,claim_token=? WHERE id=?",
                    (consumer, now + lease, token, row['id']),
                )
                item = dict(row)
                item.update(state='leased', consumer=consumer, claim_token=token,
                            lease_until=now + lease, attempts=row['attempts'] + 1)
                item['payload'] = json.loads(item['payload'])
                claimed.append(item)
        return self._json(200, {'ok': True, 'consumer': consumer, 'count': len(claimed), 'events': claimed})

    def _reply(self, event_id: int, body: dict):
        row = self._event(event_id)
        if not row:
            return self._json(404, {'ok': False, 'error': 'not found'})
        if row['state'] == 'done':
            return self._json(200, {'ok': True, 'duplicate': True, 'event': event_id,
                                    'message_id': row['reply_message_id']})
        if not self._live(row, body):
            return self._json(409, {'ok': False, 'error': 'event is not leased by this consumer'})
        text = (body.get('body') or '').strip()
        if not text:
            return self._json(400, {'ok': False, 'error': 'body required'})
        payload = json.loads(row['payload'])
        reply = send_bot_reply(payload['message_id'], text)
        if not reply.get('ok'):
            with DB_LOCK, db() as conn:
                conn.execute("UPDATE events SET error=? WHERE id=?", (str(reply.get('error'))[:300], event_id))
            return self._json(502, {'ok': False, 'error': reply.get('error')})
        verified = verify_bot_message(reply['message_id'], text)
        with DB_LOCK, db() as conn:
            conn.execute(
                "UPDATE events SET state='done',acked_at=?,lease_until=NULL,claim_token=NULL,"
                "reply_message_id=?,error=NULL WHERE id=?",
                (time.time(), reply['message_id'], event_id),
            )
        return self._json(200, {'ok': True, 'duplicate': False, 'event': event_id,
                                'message_id': reply['message_id'],
                                'outbox_state': 'reply_verified' if verified else 'sent_unverified',
                                'body_length': len(text)})

    def _ack(self, event_id: int, body: dict):
        row = self._event(event_id)
        if not row:
            return self._json(404, {'ok': False, 'error': 'not found'})
        if not self._live(row, body):
            return self._json(409, {'ok': False, 'error': 'event is not leased by this consumer'})
        with DB_LOCK, db() as conn:
            conn.execute("UPDATE events SET state='done',acked_at=?,lease_until=NULL,claim_token=NULL WHERE id=?",
                         (time.time(), event_id))
        return self._json(200, {'ok': True, 'event': event_id, 'state': 'done'})

    def _fail(self, event_id: int, body: dict):
        row = self._event(event_id)
        if not row:
            return self._json(404, {'ok': False, 'error': 'not found'})
        if not self._live(row, body):
            return self._json(409, {'ok': False, 'error': 'event is not leased by this consumer'})
        permanent = bool(body.get('permanent'))
        delay = max(0, int(body.get('retry_delay') or 30))
        now = time.time()
        with DB_LOCK, db() as conn:
            if permanent:
                conn.execute("UPDATE events SET state='dead',error=?,lease_until=NULL,claim_token=NULL WHERE id=?",
                             (str(body.get('error') or 'failed')[:300], event_id))
            else:
                conn.execute("UPDATE events SET state='failed',error=?,next_due=?,lease_until=NULL,claim_token=NULL "
                             "WHERE id=?", (str(body.get('error') or 'failed')[:300], now + delay, event_id))
        return self._json(200, {'ok': True, 'event': event_id, 'state': 'dead' if permanent else 'failed'})

    def _live(self, row: sqlite3.Row, body: dict) -> bool:
        token = body.get('claim_token')
        if not token or row['claim_token'] != token:
            return False
        if row['consumer'] != body.get('consumer'):
            return False
        return row['lease_until'] is not None and row['lease_until'] > time.time()


# ---------------------------------------------------------------- 发送/校验

def send_bot_reply(message_id: str, text: str) -> dict:
    data = {'msg_type': 'text', 'content': json.dumps({'text': text}, ensure_ascii=False)}
    res = lark(['api', 'POST', f'/open-apis/im/v1/messages/{message_id}/reply',
                '--data', json.dumps(data, ensure_ascii=False), '--as', 'bot'], timeout=90)
    if not res.get('ok'):
        return {'ok': False, 'error': res.get('error')}
    mid = ((res.get('data') or {}).get('message_id'))
    if not mid:
        return {'ok': False, 'error': 'reply returned no message_id'}
    return {'ok': True, 'message_id': mid}


def verify_bot_message(message_id: str, expected_text: str) -> bool:
    res = lark(['api', 'GET', f'/open-apis/im/v1/messages/{message_id}', '--as', 'bot'])
    if not res.get('ok'):
        return False
    for item in (res.get('data') or {}).get('items') or []:
        if item.get('message_id') == message_id:
            return expected_text[:40] in render_text(item)
    return False


# ---------------------------------------------------------------- 入口

def main() -> int:
    HOME.mkdir(parents=True, exist_ok=True)
    ensure_token()
    init_db()
    cfg = config()

    stop = threading.Event()
    if cfg.get('poll_enabled', True):
        threading.Thread(target=poller, args=(cfg, stop), daemon=True).start()
        log(f'poller started (interval {cfg["poll_interval"]}s)')
    else:
        log('poller disabled (poll_enabled=false) — events come from feishu-bot-bus.service')
    threading.Thread(target=reaper, args=(cfg, stop), daemon=True).start()

    Handler.cfg = cfg
    # 只绑回环：Windows 侧经 WSL2 localhost 转发访问（已实测可用），
    # 不把 8768 暴露到 distro 网卡上。
    BIND = cfg.get('bind_host', '127.0.0.1')
    server = ThreadingHTTPServer((BIND, cfg['port']), Handler)
    log(f'bot lane listening on {BIND}:{cfg["port"]} (token: {TOKEN_PATH})')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
