"""Transient owner-only lens over verified group tasks. Never persist the resolved data."""
import datetime
import hashlib
import json
import re
from urllib.parse import urlsplit, parse_qs

from . import desk_flow, personal


def binding(task):
    facts = [task[k] for k in ("id", "chat_id", "origin_mid", "updated_at", "attempts")]
    return hashlib.sha256(json.dumps(facts).encode()).hexdigest()[:24]


def available(service, owner):
    return (not service.held() and not service.stop.is_set()
            and personal.permits(service.home, "receive", owner))


def _eligible(service, context, keys):
    owner, chat, _ = context
    if not available(service, owner) or context != desk_flow.identity(service):
        return {}
    rows = service.store.connection.execute("""
        SELECT t.id,t.origin_mid,t.chat_id,t.attempts,t.updated_at,t.title,t.card,
               c.card_no,g.name,i.create_ms
        FROM tasks t JOIN cards c ON t.id=c.task_id
        JOIN inbox i ON i.id=t.origin_mid AND i.chat_id=t.chat_id
        JOIN task_messages m ON m.message_id=i.id AND m.task_id=t.id
        JOIN groups g ON g.chat_id=t.chat_id AND g.present=1 AND g.access_ok=1
        WHERE t.chat_id<>? AND NOT EXISTS (SELECT 1 FROM desk_local l WHERE l.task_id=t.id)
        AND c.card_no IN (%s)""" % ",".join("?" for _ in keys),
        [chat, *(int(k[1:]) for k in keys)])
    return {"T%d" % r["card_no"]: dict(r) for r in rows
            if re.fullmatch(r"om_[a-zA-Z0-9_-]+", r["origin_mid"] or "")}


def _view(task, msg):
    if (not msg or msg.get("chat_id") != task["chat_id"] or msg.get("deleted") is not False
            or not msg.get("content")):
        return None
    try:
        link = msg["message_app_link"]
        url = urlsplit(link)
        query = parse_qs(url.query, strict_parsing=True, keep_blank_values=True)
        pos = str(msg["message_position"])
        time = datetime.datetime.fromtimestamp(task["create_ms"] / 1000)
        created = str(msg["create_time"])
        stamp = (datetime.datetime.fromtimestamp(int(created) / 1000)
                 if re.fullmatch(r"[0-9]{13}", created)
                 else datetime.datetime.fromisoformat(created).astimezone())
        if (url.scheme != "https" or url.netloc not in ("applink.feishu.cn", "applink.larksuite.com")
                or url.path != "/client/chat/open" or url.fragment or not pos.isdecimal()
                or query != {"openChatId": [task["chat_id"]], "position": [pos]}
                or stamp.strftime("%Y%m%d%H%M") != time.strftime("%Y%m%d%H%M")):
            return None
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None
    # The owner may annotate their own work after checking an edited source. Never
    # grant execution or replace the approved brief with current conversation text.
    identity = [binding(task), link, msg.get("update_time"), msg.get("updated"), msg["content"]]
    proof = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    return dict(title=(task["title"] or "未命名任务")[:160], group=(task["name"] or "群聊")[:80],
                link=link, sourceVersion=proof, time=time.strftime("%Y-%m-%d %H:%M"), edited=bool(msg.get("updated")),
                brief=(task["card"] or "")[:1200], binding=binding(task))


def read(service, keys):
    if not 1 <= len(keys) <= 40 or any(not re.fullmatch("T[0-9]{1,16}", k) for k in keys):
        raise ValueError("请重新选择任务。")
    context = desk_flow.identity(service)
    try:
        rows = _eligible(service, context, keys)
        if not rows or service.transport.identity()["openId"] != context[0]:
            return {}
        mids = sorted({r["origin_mid"] for r in rows.values()})
        result = service.transport.run(["im", "+messages-mget", "--message-ids", ",".join(mids),
                                        "--as", "user", "--no-reactions", "--format", "json"], timeout=8)
        if (result.get("ok") is not True or result.get("identity") != "user"
                or service.transport.identity()["openId"] != context[0]):
            return {}
        messages = result["data"]["messages"]
        by_id = {m["message_id"]: m for m in messages}
        if len(messages) != len(by_id):
            return {}
        current = _eligible(service, context, keys)
        answer = {}
        for key, row in rows.items():
            if current.get(key) == row:
                item = _view(row, by_id.get(row["origin_mid"]))
                if item:
                    evidence = service.store.connection.execute("""
                        SELECT kind,evidence FROM task_evidence WHERE task_id=? AND attempt=?""",
                        (row["id"],row["attempts"])).fetchone()
                    if evidence and not item["edited"]:
                        item["result"] = evidence["evidence"][:6000]
                        if evidence["kind"] != "manual":
                            current_task = service.store.get_task(row["id"])
                            item["files"] = [str(x.get("path") or "")[:160]
                                             for x in current_task["artifacts"] if isinstance(x,dict)]
                    note = service.store.connection.execute(
                        "SELECT evidence,revision FROM desk_owner_evidence WHERE scope=? AND task=? AND attempt=? ORDER BY changed DESC LIMIT 1",
                        (context[2],row["id"],row["attempts"])).fetchone()
                    if note:
                        if note["revision"] == "manual":
                            item["result"] = note["evidence"]
                        else:
                            item["deliveryNote"] = dict(text=note["evidence"], revision=note["revision"])
                    answer[key] = item
        return answer
    except Exception:
        # Do not forward CLI diagnostics, identifiers or contents to the browser or logs.
        return {}

