#!/usr/bin/env python3
"""Peggy 事件总线喂料器：把 lark-cli 长连接收到的事件写进 bot_lane 的 SQLite 队列。

设计要点
- 只做"收事件 → 落队列"，回复逻辑、HTTP 接口、claim/lease 语义完全沿用 bot_lane.py。
- 事件去重靠 events.message_id 的唯一约束：总线与启动补拉重叠也不会重复入队。
- lark-cli 子进程退出即整个进程退出（非 0），由 systemd Restart=always 拉起；
  飞书同一应用只允许一条长连接，所以这里绝不并发起两个 consume。

用法：/usr/bin/python3 -u bot_bus.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bot_lane  # noqa: E402  复用 enqueue/mentioned/log/init_db/poll_once

EVENT_KEY = 'im.message.receive_v1'
LARK = os.environ.get('LARK_BINARY', '/usr/local/bin/lark-cli')
RAW_LOG = bot_lane.HOME / 'bus-raw.ndjson'   # 最近若干条原始事件，便于排障


def log(msg: str) -> None:
    bot_lane.log(msg)


def to_message(obj: dict) -> dict | None:
    """把 v2 事件体/'message' 两种形态都归一成 bot_lane.enqueue 需要的 msg 结构。"""
    if not isinstance(obj, dict):
        return None
    # lark-cli 可能包一层 {"ok":true,"event":{...}}；schema 2.0 是 {header, event}
    candidate = obj
    for key in ('event', 'data'):
        inner = candidate.get(key)
        if isinstance(inner, dict) and ('message' in inner or 'sender' in inner):
            candidate = inner
            break
    msg = candidate.get('message')
    if not isinstance(msg, dict):
        # 第三种形态：lark-cli 归一化后的"扁平"事件，字段直接躺在顶层。
        # 实测 `event consume` 输出的就是这个形状（不含 header/event/message 包裹），
        # 早期版本漏了这条分支，导致实时事件全被当成 unknown shape 丢弃。
        if candidate.get('message_id') and candidate.get('chat_id'):
            try:
                created = int(candidate.get('create_time') or int(time.time() * 1000))
            except (TypeError, ValueError):
                created = int(time.time() * 1000)
            return {
                'message_id': candidate.get('message_id'),
                'chat_id': candidate.get('chat_id'),
                'body': {'content': candidate.get('content') or ''},
                'sender': {'id': candidate.get('sender_id') or '',
                           'sender_type': candidate.get('sender_type') or ''},
                'create_time': created,
                'mentions': candidate.get('mentions') or [],
                'message_type': candidate.get('message_type') or '',
            }
        return None
    if not msg.get('message_id') or not msg.get('chat_id'):
        return None
    sender = candidate.get('sender') or {}
    return {
        'message_id': msg.get('message_id'),
        'chat_id': msg.get('chat_id'),
        'body': {'content': msg.get('content') or ''},
        'sender': {'id': sender.get('sender_id') or sender.get('id') or '',
                   'sender_type': sender.get('sender_type') or ''},
        'create_time': msg.get('create_time') or int(time.time() * 1000),
        'mentions': msg.get('mentions') or [],
        'message_type': msg.get('message_type') or '',
    }


def keep(msg: dict) -> tuple[bool, str]:
    sender_type = (msg.get('sender') or {}).get('sender_type') or ''
    if sender_type == 'app':
        return False, 'sender is app'
    text = bot_lane.render_text(msg)
    if not bot_lane.directed_at_bot(text, msg.get('mentions')):
        return False, 'not addressed to Peggy'
    return True, ''


def save_raw(line: str) -> None:
    """保留最近 200 行原始事件，排障用（不打印正文到 journal）。"""
    try:
        RAW_LOG.parent.mkdir(parents=True, exist_ok=True)
        with RAW_LOG.open('a', encoding='utf-8') as fh:
            fh.write(line.rstrip('\n') + '\n')
        lines = RAW_LOG.read_text(encoding='utf-8').splitlines()[-200:]
        RAW_LOG.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    except Exception as exc:  # 排障日志失败不能影响主链路
        log(f'raw log failed: {exc}')


def catch_up() -> None:
    """总线连上前补一次历史，覆盖停机期间的消息；受 backfill_ms 约束。"""
    try:
        cfg = bot_lane.config()
        chats = [c['chat_id'] for c in bot_lane.bot_chats()]
        if chats:
            bot_lane.poll_once(cfg, chats)
            log(f'catch-up done for {len(chats)} chat(s)')
    except Exception as exc:
        log(f'catch-up failed: {exc}')


def main() -> int:
    bot_lane.HOME.mkdir(parents=True, exist_ok=True)
    bot_lane.init_db()
    log(f'starting event bus feeder: {EVENT_KEY} as bot')

    args = [LARK, 'event', 'consume', EVENT_KEY, '--as', 'bot']
    # stdin 必须是一个“永不 EOF”的管道：lark-cli 把 stdin EOF 当成停止信号，
    # 在 systemd 下 stdin 是 /dev/null，会立刻退出（code=5）。
    child = subprocess.Popen(args, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, encoding='utf-8', errors='replace', bufsize=1)
    log(f'feeder pid={child.pid}')

    # 给长连接 3 秒握手时间，然后补拉一次历史（去重兜底）
    time.sleep(3)
    catch_up()

    assert child.stdout is not None
    for line in child.stdout:
        line = line.strip()
        if not line:
            continue
        save_raw(line)
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            log(f'non-json line: {line[:200]}')
            continue
        msg = to_message(obj)
        if not msg:
            log(f'ignored event shape: {line[:200]}')
            continue
        ok, why = keep(msg)
        if not ok:
            log(f'skip {msg["message_id"]}: {why}')
            continue
        added = bot_lane.enqueue(msg)
        log(f'{"queued" if added else "duplicate"} {msg["message_id"]} chat={msg["chat_id"]}')

    child.wait()
    err = ''
    try:
        err = (child.stderr.read() or '')[-600:]
    except Exception:
        pass
    log(f'consume exited code={child.returncode} stderr={err.strip()[:400]}')
    return 1


if __name__ == '__main__':
    sys.exit(main())
