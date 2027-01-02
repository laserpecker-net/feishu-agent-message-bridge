"""Owner-selected internal private chats. No subscription, message body cache or sending."""

import hashlib
import json
import re
from urllib.parse import parse_qs, urlsplit

from . import company, desk_flow, personal, transport

PERIOD = 7 * 86400
POLL = 45
MAX_DRAFTS = 3
MAX_CASES = 20
MODES = {"watch": "仅提醒我", "external": "已有 DSH 在办", "draft": "自动拟答"}
STALE = "跟进状态已变化，请重新打开。"


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def binding(service):
    return config_binding(service.home, personal.current(service))


def config_binding(home, cfg):
    return digest(
        company.binding(home, cfg, "case"),
        cfg.get("assistant_channel"),
        cfg.get("identity"),
        cfg.get("app_id"),
    )


class ReadUnavailable(ValueError):
    """Only unbilled, read-only source checks may retry."""


def check_transient(exc):
    from .identity.base import TransportError

    if isinstance(exc, OSError) or (isinstance(exc, TransportError) and exc.retryable):
        raise ReadUnavailable("暂时无法回读飞书，请稍后核对。") from None


def verify(service, ctx, *, online=False):
    owner, self_chat, scope = ctx
    if (
        service.stop.is_set()
        or service.held()
        or desk_flow.identity(service) != ctx
        or not personal.permits(service.home, "receive", owner)
        or (service.config.get("identity") or {}).get("mode", "user") != "user"
    ):
        raise ValueError("请核对本人身份、接收权限和暂停状态。")
    if online:
        try:
            if service.transport.identity().get("openId") != owner:
                raise ValueError
        except Exception as exc:
            check_transient(exc)
            raise ValueError("无法核实当前飞书账号，请重新登录。") from None


def directory(service, ctx):
    verify(service, ctx, online=True)
    try:
        chats = service.transport.p2p_chats()
    except Exception:
        raise ValueError("暂时无法读取私聊目录，请检查飞书连接。") from None
    verify(service, ctx)
    found = {}
    bound = binding(service)
    for row in chats:
        chat, peer = row.get("chat_id"), row.get("p2p_target_id")
        if (
            row.get("chat_mode") != "p2p"
            or row.get("p2p_target_type") != "user"
            or row.get("chat_status") != "normal"
            or row.get("external") is not False
            or not re.fullmatch(r"oc_[a-zA-Z0-9_-]+", chat or "")
            or not re.fullmatch(r"ou_[a-zA-Z0-9_-]+", peer or "")
            or chat == ctx[1]
            or peer == ctx[0]
        ):
            continue
        key = digest(ctx, chat, peer, bound)
        found[key] = (chat, peer, str(row.get("name") or "未命名私聊")[:50])
    return found


def verify_chat(service, ctx, chat):
    verify(service, ctx, online=True)
    try:
        info = service.transport.chat_info(chat)
        if (
            info.get("chat_mode") != "p2p"
            or info.get("external") is not False
            or info.get("chat_status") != "normal"
        ):
            raise ValueError
    except Exception as exc:
        check_transient(exc)
        raise ValueError("无法核对内部私聊，请检查权限和会话状态。") from None
    verify(service, ctx)


def link(chat):
    return "https://applink.feishu.cn/client/chat/open?openChatId=" + chat


def choose(directory_rows, term):
    term = term.strip()
    if term.startswith("https://"):
        uri = urlsplit(term)
        if uri.netloc != "applink.feishu.cn" or uri.path != "/client/chat/open":
            raise ValueError("请粘贴飞书会话链接，或直接输入同事姓名。")
        term = parse_qs(uri.query).get("openChatId", [""])[0]
        if not term:
            raise ValueError("此链接缺少会话，请直接选择同事。")
    choices = []
    for key, (chat, peer, name) in directory_rows.items():
        if not term or term == chat or term.casefold() in name.casefold() or name in term:
            choices.append(dict(key=key, name=name, link=link(chat), suffix=key[:5]))
    return dict(choices=choices[:30], more=len(choices) > 30)


def valid(msg, chat, peer):
    sender = msg.get("sender") or {}
    return (
        msg.get("chat_id") == chat
        and sender.get("id") == peer
        and sender.get("sender_type") == "user"
        and not sender.get("is_agent")
        and not msg.get("deleted")
        and msg.get("msg_type") not in ("system", "interactive")
        and re.fullmatch(r"om_[a-zA-Z0-9_-]+", msg.get("message_id") or "")
        and str(msg.get("create_time", "")).isdigit()
    )


def plain(msg):
    if msg.get("msg_type") not in ("text", "post"):
        return ""
    return transport.message_text(msg).strip()


def event_kind(msg):
    kind = msg.get("msg_type") or "other"
    if kind == "post" and transport.IMAGE_PLACEHOLDER in plain(msg):
        return "post_image"
    return kind


def read(service, ctx, chat, start, end, *, depth=0):
    verify(service, ctx)
    try:
        messages, complete = service.transport.chat_messages(chat, start, end, max_pages=6)
        if not complete:
            middle = ((start + end) // 2000) * 1000
            if depth >= 3 or middle <= start or middle >= end or not messages:
                raise ValueError
            return read(service, ctx, chat, start, middle, depth=depth + 1) + read(
                service, ctx, chat, middle, end, depth=depth + 1
            )
        messages.sort(key=lambda m: int(m["create_time"]))
    except Exception:
        raise ValueError("读取不完整，未跳过消息。稍后自动重查，必要时回原会话核对。") from None
    verify(service, ctx)
    return messages


def suggest_goal(text):
    from .learning import methods
    # No peer-supplied free text is promoted into an owner's task.
    topics = list(dict(methods(text)))
    return "、".join(topics)


def preview(service, ctx, key, now):
    choice = directory(service, ctx).get(key)
    if not choice:
        raise ValueError("本人私聊目录已变化，请重新选择。")
    chat, peer, name = choice
    items = read(service, ctx, chat, int((now - 3 * 86400) * 1000), int(now * 1000) + 1000)
    messages = []
    for m in reversed(items):
        if valid(m, chat, peer):
            messages.append(
                dict(
                    ref=digest(key, m["message_id"], transport.message_version(m)),
                    suggestion=suggest_goal(plain(m)),
                    text=plain(m)[:280] or "图片或附件 · 请到飞书查看",
                    time=desk_flow.stamp(int(m["create_time"]) / 1000),
                )
            )
    return dict(name=name, link=link(chat), messages=messages[:50])


def start(service, ctx, data, now):
    mode = data.get("mode")
    autonomous = mode == "auto"
    if not autonomous and any(data.get(k) for k in ("readProfile","readConsent","recheck","gatewayConsent","gatewayKeys","gatewayEach","managerConsent","compareConsent","fromDay","toDay")):
        raise ValueError("仅可为自主跟进事项授权后台核查。")
    if autonomous:
        if data.get("autoConsent") != "yes":
            raise ValueError("请先确认自主跟进的范围和使用额度。")
        # Monitoring remains read-only. Only a separate, revocable grant permits scheduling.
        mode = "watch"
    objective = data.get("text", "").strip()
    keyword = data.get("keyword", "").strip()
    if mode not in MODES or not 2 <= len(objective) <= 320 or data.get("confirm") != "yes":
        raise ValueError("请写下这件事的目标，并确认跟进方式。")
    if keyword and not 2 <= len(keyword) <= 32:
        raise ValueError("关联词请使用 2 到 32 个字，或留空只认明确引用。")
    key = data.get("key")
    choice = directory(service, ctx).get(key)
    if not choice:
        raise ValueError(STALE)
    chat, peer, _ = choice
    cfg = personal.current(service)
    if mode == "draft" or autonomous:
        if not personal.allowed(cfg, "execute"):
            raise ValueError("请先开启执行权限。")
        company.ready(cfg)
    items = read(service, ctx, chat, int((now - 3 * 86400) * 1000), int(now * 1000) + 1000)
    msg = next(
        (
            m
            for m in items
            if valid(m, chat, peer)
            and digest(key, m["message_id"], transport.message_version(m)) == data.get("ref")
        ),
        None,
    )
    if not msg:
        raise ValueError("原消息已变化、撤回或超出范围，请重新选取。")
    anchor = msg["message_id"]
    scope = ctx[2]
    cid = digest(scope, chat, anchor)[:24]
    fingerprint = transport.message_version(msg)
    with service.store._transaction() as db:
        verify(service, ctx)
        bound = binding(service)
        if digest(ctx, chat, peer, bound) != key:
            raise ValueError(STALE)
        exists = db.execute("SELECT id FROM desk_case WHERE id=? AND scope=?", (cid, scope)).fetchone()
        if exists:
            return dict(id=cid, message="这条需求已有记录，沿用原有方式，未重复授权。")
        prior = db.execute(
            "SELECT related FROM desk_case_event WHERE scope=? AND chat=? AND mid=?", (scope, chat, anchor)
        ).fetchone()
        if prior and prior[0]:
            raise ValueError("已归入另一个事项，请先查看原记录。")
        if (
            db.execute(
                "SELECT count(*) FROM desk_case WHERE scope=? AND state='active'", (scope,)
            ).fetchone()[0]
            >= MAX_CASES
        ):
            raise ValueError("已有 20 项跟进，请先暂停或办结不再需要的事项。")
        db.execute(
            """INSERT INTO desk_case(id,scope,chat,peer,anchor,objective,
                    keyword,mode,binding,state,created,expires,cursor_ms,next_scan,draft_state)
                    VALUES (?,?,?,?,?,?,?,?,?,'active',?,?,?,?,?)""",
            (
                cid,
                scope,
                chat,
                peer,
                anchor,
                objective,
                keyword,
                mode,
                bound,
                now,
                now + PERIOD,
                int(now * 1000),
                now,
                ("pending" if plain(msg) else "attachment") if mode == "draft" else "",
            ),
        )
        db.execute(
            "INSERT OR REPLACE INTO desk_case_event VALUES(?,?,?,?,?,?,?,?)",
            (scope, chat, anchor, cid, int(msg["create_time"]), fingerprint, event_kind(msg), "anchor"),
        )
        if autonomous:
            if not personal.allowed(personal.current(service), "execute"):
                raise ValueError("本机执行已关闭，未授权自主跟进。")
            db.execute("INSERT INTO desk_case_auto(related) VALUES(?)", (cid,))
            if any(data.get(k) for k in ("readProfile","readConsent","recheck","gatewayConsent","gatewayKeys","gatewayEach","managerConsent","compareConsent","fromDay","toDay")):
                from . import case_diagnosis
                case_diagnosis.enable(db, service.home, db.execute(
                    "SELECT * FROM desk_case WHERE id=?", (cid,)).fetchone(), data, now)
        consume_intent(db, scope, data, now, "start")
    return dict(id=cid, message="已开始跟进，仅在工作台更新。")


def consume_intent(db, scope, data, now, op, cid=None):
    """Retire only the pending request seen by this UI and fulfilled by this action."""
    from .desk_language import case_guide
    row = db.execute("SELECT words,expires FROM desk_case_intent WHERE scope=? AND expires>?",
                     (scope, now)).fetchone()
    if not row or data.get("intentStamp") != digest(*row):
        return False
    guide = case_guide(db, scope, row["words"], now)
    if op != "dismiss":
        expected = {"pause":"pause", "close":"finish", "recheckRead":"recheck", "start":""}
        if expected.get(op) != guide["op"] or (cid and not any(x["id"] == cid for x in guide["choices"])):
            return False
    return bool(db.execute("DELETE FROM desk_case_intent WHERE scope=? AND words=? AND expires=?",
                           (scope, *row)).rowcount)


def route(db, scope, chat, message, current):
    # An explicit reference into another thread is never replaced by a keyword guess.
    parents = [message.get(k) for k in ("parent_id", "root_id") if message.get(k)]
    if parents:
        for parent in parents:
            row = db.execute(
                "SELECT related FROM desk_case_event WHERE scope=? AND chat=? AND mid=?",
                (scope, chat, parent),
            ).fetchone()
            if row:
                return current.get(row[0])
        return None
    text = plain(message).casefold()
    matches = [c for c in current.values() if c["keyword"] and c["keyword"].casefold() in text]
    return matches[0] if len(matches) == 1 else None


def acknowledgement(message):
    return event_kind(message) == "text" and bool(re.fullmatch(
        r"(?:收到[了啦]?|好的?|明白了?|谢谢[你啦]?|感谢|辛苦了|ok|了解了?)(?:[，,。！!~～\s]*(?:谢谢[你啦]?|辛苦了|感谢))?[。！!~～\s]*",
        plain(message), re.I))


def queue(db, cid, kind, mid):
    # One dirty bit per authorization. Viewing the inbox must never consume work.
    if kind in ("text", "post", "post_image"):
        row = db.execute("SELECT focus FROM desk_case_auto WHERE related=?", (cid,)).fetchone()
        if row:
            recent = [mid] + json.loads(row["focus"] or "[]")[:4]
            db.execute("UPDATE desk_case_auto SET pending=1, reason='', focus=? WHERE related=?",
                       (json.dumps(recent), cid))


def ingest(service, ctx, batch, items, now):
    scope = ctx[2]
    with service.store._transaction() as db:
        verify(service, ctx)
        current = {}
        for c in batch:
            latest = db.execute("SELECT * FROM desk_case WHERE scope=? AND id=?", (scope, c["id"])).fetchone()
            if (
                not latest
                or latest["state"] != "active"
                or latest["expires"] <= now
                or latest["revision"] != c["revision"]
                or latest["binding"] != binding(service)
            ):
                return
            current[c["id"]] = latest
        chat = batch[0]["chat"]
        for m in sorted(items, key=lambda item: int(item.get("create_time") or 0)):
            when = int(m["create_time"])
            eligible = {
                i: c
                for i, c in current.items()
                if when >= c["cursor_ms"] - 60000
                and when >= c["created"] * 1000
                and valid(m, chat, c["peer"])
                and when <= now * 1000
            }
            if not eligible:
                continue
            chosen = route(db, scope, chat, m, eligible)
            mid = m["message_id"]
            added = db.execute(
                "INSERT OR IGNORE INTO desk_case_event VALUES(?,?,?,?,?,?,?,?)",
                (
                    scope,
                    chat,
                    mid,
                    chosen["id"] if chosen else None,
                    when,
                    transport.message_version(m),
                    event_kind(m),
                    "new",
                ),
            ).rowcount
            if added and chosen:
                if acknowledgement(m):
                    # Keep the original event visible. Do not invalidate an existing draft or charge a round.
                    continue
                queue(db, chosen["id"], event_kind(m), mid)
                pending = ""
                if chosen["mode"] == "draft" and chosen["calls"] < MAX_DRAFTS:
                    pending = "pending" if plain(m) else "attachment"
                db.execute(
                    """UPDATE desk_case SET revision=revision+1, draft='',draft_state=?
                              WHERE id=?""",
                    (pending, chosen["id"]),
                )
        for cid in current:
            db.execute(
                """UPDATE desk_case SET cursor_ms=?,next_scan=?,last_ok=?,problem=''
                          WHERE id=?""",
                (int(now * 1000), now + POLL, now, cid),
            )


def poll(service, ctx, now):
    db = service.store.connection
    scope = ctx[2]
    db.execute(
        """UPDATE desk_case SET state='expired',revision=revision+1,draft_state='',draft=''
                  WHERE scope=? AND state='active' AND expires<=?""",
        (scope, now),
    )
    candidate = db.execute(
        """SELECT chat FROM desk_case WHERE scope=? AND state='active'
             AND next_scan<=? ORDER BY next_scan,id LIMIT 1""",
        (scope, now),
    ).fetchone()
    if not candidate:
        return
    batch = db.execute(
        "SELECT * FROM desk_case WHERE scope=? AND chat=? AND state='active'", (scope, candidate[0])
    ).fetchall()
    if not batch:
        return
    try:
        verify_chat(service, ctx, candidate[0])
        if any(c["binding"] != binding(service) for c in batch):
            raise ValueError("连接已改变，请解除旧关联后重新选择。")
        if any(c["cursor_ms"] > now * 1000 for c in batch):
            raise ValueError("本机时钟回退，请核对时间。")
        items = read(
            service,
            ctx,
            candidate[0],
            min(max(c["cursor_ms"] - 60000, int(c["created"] * 1000)) for c in batch),
            int(now * 1000) + 1000,
        )
        ingest(service, ctx, batch, items, now)
    except Exception as exc:
        problem = str(exc) if type(exc) is ValueError else "检查暂时失败，将自动重试。"
        with service.store._transaction() as db:
            for c in batch:
                db.execute(
                    """UPDATE desk_case SET next_scan=?,problem=? WHERE id=? AND revision=?""",
                    (now + POLL, problem[:100], c["id"], c["revision"]),
                )
