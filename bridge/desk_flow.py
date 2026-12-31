"""Private workspace actions shared between the bridge and its local UI."""

import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import uuid

from . import personal, boundary, desk, experience, knowledge_mining, knowledge_sync, teach
from .desk_time import parse_due
from .store import PRIVATE_FOLLOW_PREFIX

LIMIT = 32 * 1024 * 1024


def identity(service):
    owner = personal.current(service)["target_open_id"]
    chat = teach.enabled_chat(service.home)
    if not (
        owner
        and chat
        and service.authenticated.is_set()
        and service.transport.is_owner(owner)
        and not any(r.get("present") and r.get("chat_id") == chat for r in service.store.groups())
        and service.identity.get("openId") == owner
    ):
        raise ValueError("本人身份或自聊通道尚未就绪，请检查飞书登录和自聊设置。")
    return owner, chat, experience.scope_key(owner, chat)


def artifact(home, task, index, db=None):
    """Open only manifest entries inside the task directory, with no link traversal."""
    config = json.loads((Path(home) / "config.json").read_text())
    from . import places
    root = places.task_root(db, home, task, places.default_root(config, home))
    files = task.get("artifacts") or []
    if not 0 <= index < len(files) or not re.fullmatch(r"tsk_[\da-f]{12}", task["id"]):
        raise ValueError("产物不存在。")
    item = files[index]
    rel = Path(item.get("path") or "")
    if rel.is_absolute() or not rel.parts or any(p.startswith(".") for p in rel.parts):
        raise ValueError("产物路径无效。")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    fd = os.open(root, flags | os.O_DIRECTORY)
    try:
        for part in (task["id"], "space", *rel.parts[:-1]):
            sub = os.open(part, flags | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = sub
        with os.fdopen(os.open(rel.name, flags | os.O_NONBLOCK, dir_fd=fd), "rb") as stream:
            meta = os.fstat(stream.fileno())
            if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_size > LIMIT:
                raise ValueError("仅支持 32 MiB 内的独立普通文件。")
            data = stream.read(LIMIT + 1)
    finally:
        os.close(fd)
    if (
        len(data) > LIMIT
        or len(data) != item.get("bytes")
        or hashlib.sha256(data).hexdigest() != item.get("sha256")
    ):
        raise ValueError("文件已改变或缺少校验依据，不能确认交付。")
    return rel.name, data


def dispatch(service, db, scope, chat, request, text, now, parent=None, *, linked_id=None):
    if not personal.allowed(personal.current(service), 'execute'):
        raise ValueError("本机任务执行未开启。请在设置与连接中确认。")
    text = text.strip()
    if not 1 <= len(text) <= 1800:
        raise ValueError("请用 1 到 1800 字描述任务。")
    if re.search(r"群发|发送给|发给|代发|群里发|发布到|代付|部署|上线|转账|提供凭证|联系客户", text):
        raise ValueError("工作台只承接本机分析和文件草拟，不执行对外操作。")
    body = text
    if parent:
        if parent["chat_id"] != chat:
            raise ValueError("不能沿用其他会话的任务书。")
        body = "原任务要求：" + (parent["card"] or parent["title"])[:1600] + "\n本次补充要求：" + text
    store = service.store
    title = re.split("[，,。；;！\\n]", text, maxsplit=1)[0]
    if len(title) < 5:
        title = text
    task = store.draft_task(
        chat, desk.short_text(title, 44), now, card=body, needs=["local-files", "report"]
    )
    db.execute(
        "INSERT INTO desk_local VALUES(?,?,?,?,?)",
        (task["id"], scope, request, parent["id"] if parent else linked_id, now),
    )
    from . import places
    try:
        places.bind(db, scope, service.home, task["id"])
    except OSError:
        raise ValueError("工作目录不可用，请在设置中重新选择。") from None
    result = store.approve_task(
        task["id"],
        approval_mid="desk:" + request,
        approval_kind="panel",
        hints_text="",
        now=now,
        capabilities=boundary.worker_capabilities(service.config),
    )
    if not result.get("work_queued") or result.get("work_scope") != "worker":
        raise ValueError("本机执行能力不足，未派活。")
    return task["card_no"]


def private_scope(scope):
    # A workspace reminder must not appear in the chat brief or voice selection.
    return PRIVATE_FOLLOW_PREFIX + scope


def follow(db, scope, source, now, title, when="", *, notify=False, task=None):
    title = title.strip(" ，。")
    if not 1 <= len(title) <= 120:
        raise ValueError("请说明跟进事项，限 120 字。")
    fire = parse_due(when, now) if when else None
    if task and not fire:
        raise ValueError("请选定提醒时间。")
    date = datetime.date.fromtimestamp(fire).isoformat() if fire else ""
    prior = db.execute(
        """SELECT f.id FROM desk_follow f LEFT JOIN desk_due d ON d.follow=f.id
            WHERE f.scope=? AND f.closed IS NULL AND
            (d.task_id=? OR (? IS NULL AND d.task_id IS NULL AND f.title=?))""",
        (scope, task, task, title)
    ).fetchone()
    if prior:
        return "「%s」已在跟进，没有重复添加。如需改期请在工作台调整。" % title
    no = db.execute(
        "INSERT INTO desk_follow(scope,title,due,source,created) VALUES(?,?,?,?,?)",
        (scope, title, date, source, now),
    ).lastrowid
    if fire:
        db.execute(
            "INSERT INTO desk_due(follow,fire,notify,task_id) VALUES(?,?,?,?)",
            (no, fire, int(notify), task),
        )
    return "已跟进「%s」。" % title + (
        "若未办结，%s 在%s提醒你一次。" % (stamp(fire), "本对话" if notify else "工作台")
        if fire
        else "已加入工作台，未设置提醒时间。"
    )


def stamp(value):
    return datetime.datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M") if value else ""


def wake(service, now):
    """Receipt and trigger share a transaction. Closing before the trigger suppresses it."""
    if service.held():
        return
    db = service.store.connection
    if not db.execute(
        "SELECT 1 FROM desk_due WHERE fired IS NULL AND fire<=? LIMIT 1", (now,)
    ).fetchone():
        return
    _, chat, scope = identity(service)
    with service.store._transaction() as db:
        rows = db.execute(
            """SELECT d.*, f.closed,f.title,f.note,t.state FROM desk_due d
            JOIN desk_follow f ON f.id=d.follow LEFT JOIN tasks t ON t.id=d.task_id
            WHERE d.fired IS NULL AND d.fire<=? AND (f.scope=? OR (f.scope=? AND d.notify=0)) AND (d.notify=0 OR ?)
            ORDER BY d.notify, d.fire LIMIT 20""",
            (now, scope, private_scope(scope), service.enabled()),
        ).fetchall()
        for row in rows:
            if service.held():
                break
            if row["notify"] and not service.enabled():
                continue
            db.execute("UPDATE desk_due SET fired=? WHERE follow=?", (now, row["follow"]))
            if (
                row["closed"] is not None
                or row["state"] == "cancelled"
                or (
                    row["state"] == "done"
                    and not desk.delivery_issue(
                        service.store.get_task(row["task_id"]),
                        service.store.work_progress(row["task_id"], now),
                    )
                )
            ):
                db.execute(
                    "UPDATE desk_follow SET closed=coalesce(closed,?) WHERE id=?", (now, row["follow"])
                )
                continue
            if row["notify"]:
                text = "到约定的跟进时间了。「%s」还没有办结记录。现在有进展吗？" % row["title"]
                res = service.store.announce(
                    now, text, chat_id=chat, uuid="desk-due:%s:%s" % (row["follow"], row["fire"])
                )
                if not res.get("ok"):
                    db.execute("UPDATE desk_due SET fired=NULL WHERE follow=?", (row["follow"],))
                    logging.warning("本人跟进提醒未入队，稍后重试")


def suggest(db, scope, task, card, verdict, note, now):
    from . import learning
    prompt = task.get("card") or task["title"]
    if not learning.capture_allowed(prompt, task["title"], note):
        return
    if verdict == "accepted":
        learning.propose(db, scope, "accept", learning.methods(prompt), now,
                         card=card, attempt=task["attempts"])
    topic = experience.infer_topic(task.get("card") or task["title"])
    if not topic:
        topic = desk.short_text(task["title"], 36)
    evidence = db.execute("""SELECT product,revision FROM desk_check
            WHERE scope=? AND task=? AND attempt=? AND outcome='verified'""",
            (scope,task["id"],task["attempts"])).fetchone()
    if verdict == "changes":
        reason = "退回意见"
        body = "交付前复查上次退回的问题。" + note
    elif evidence:
        from .discovery import method
        topic, body = method(*evidence)
        reason = "已验收的归因核查，仅提炼步骤"
    elif task.get("artifacts"):
        reason = "已验收的文件交付"
        body = "交付前回读文件，核对" + (
            "表头、明细行数和汇总金额。"
            if any(str(x.get("path", "")).lower().endswith((".csv", ".xlsx")) for x in task["artifacts"])
            else "产物名称、内容和交付清单。"
        )
    elif topic and experience.infer_topic(prompt):
        reason = "本人已验收的文字交付"
        body = "交付前逐项核对时间范围、数据来源和统计口径。把已核实的结论与待验证项分开，列明复验条件。"
    else:
        return
    if db.execute(
        "SELECT 1 FROM desk_tip WHERE scope=? AND topic=? AND body=?", (scope, topic, body)
    ).fetchone():
        return
    db.execute(
        """INSERT OR IGNORE INTO desk_tip(scope,card,attempt,topic,body,reason,created)
                   VALUES(?,?,?,?,?,?,?)""",
        (scope, card, task["attempts"], topic, body, reason, now),
    )


def queue_method(db, scope, number, home, now):
    if not personal.permits(home, "submit"):
        raise ValueError("提交 KM 候选未开启，请在设置与连接中确认。")
    cfg = knowledge_sync.read_config(home)
    if (
        cfg.get("upload_paused") or not cfg["enabled"]
        or not cfg["label"]
        or experience.scope_key(cfg["open_id"], teach.enabled_chat(home)) != scope
    ):
        raise ValueError("当前 KM 未连接本人账号。")
    row = db.execute(
        "SELECT * FROM desk_method WHERE id=? AND scope=? AND state='active'", (number, scope)
    ).fetchone()
    if not row or experience.needs_review(db, number):
        raise ValueError("只可提交本人生效且无需复核的经验。")
    from .knowledge_miner import filter_hits
    if filter_hits(row["topic"] + "\n" + row["body"]):
        raise ValueError("可能含敏感信息，请先纠正做法并脱敏。")
    changed = db.execute(
        """INSERT INTO desk_km VALUES(?,'queued',?,?) ON CONFLICT(method) DO UPDATE
        SET state='queued',changed=excluded.changed WHERE desk_km.state='cancelled'""",
        (number, "desk:" + uuid.uuid4().hex, now)
    ).rowcount
    if changed:
        db.execute(
            """INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            ("desk_km_binding:%d" % number, json.dumps(knowledge_mining.binding(cfg)))
        )
    return "请在工作经验中查看 KM 处理状态。审核前不会作为 KM 条目使用。"


def sync_one(service, now):
    # One stable client_ref even if the bridge exits between acceptance and local commit.
    db = service.store.connection
    if not db.execute(
        "SELECT 1 FROM desk_km WHERE state='queued' OR (state='retry' AND changed<=?)", (now - 60,)
    ).fetchone():
        return
    owner, _, scope = identity(service)
    cfg = knowledge_sync.read_config(service.home)
    if service.held() or cfg.get("upload_paused") or not personal.permits(service.home, "submit", owner) or not cfg["enabled"] or cfg["open_id"] != owner or not cfg["label"]:
        return
    with service.store._transaction() as db:
        row = db.execute(
            """SELECT m.*,k.ref FROM desk_km k JOIN desk_method m ON m.id=k.method
          WHERE m.scope=? AND (k.state='queued' OR (k.state='retry' AND k.changed<=?)) ORDER BY k.changed LIMIT 1""",
            (scope, now - 60),
        ).fetchone()
        if not row:
            return
        if (row["state"] != "active" or experience.needs_review(db, row["id"])
                or service.store.meta("desk_km_binding:%d" % row["id"]) != knowledge_mining.binding(cfg)):
            db.execute(
                "UPDATE desk_km SET state='cancelled', changed=? WHERE method=?", (now, row["id"])
            )
            return
        db.execute("UPDATE desk_km SET state='retry',changed=? WHERE method=?", (now, row["id"]))
    item = knowledge_mining.candidate_report_item(
        dict(
            id=row["ref"],
            name=row["topic"][:16],
            text=row["topic"] + "｜" + row["body"],
            kind="lesson",
            expose="know",
            created_ms=int(now * 1000),
        ),
        min_score=None,  # The owner reviewed this exact method. Automated scoring is separate.
    )
    if not item:
        with service.store._transaction() as db:
            experience.cancel_upload(db, row["id"], now)
        return
    item.update(client_ref=row["ref"], source={"origin": "personal_desk", "created_ms": int(now * 1000)})
    if (service.held() or identity(service)[2] != scope or knowledge_sync.read_config(service.home) != cfg
            or not personal.permits(service.home, "submit", owner)
            or not db.execute("SELECT 1 FROM desk_km WHERE method=? AND state='retry' AND ref=?",
                              (row["id"],row["ref"])).fetchone()):
        return
    result = knowledge_sync._request(cfg, "POST", "/v1/report", {"items": [item]})
    if not result.get("ok"):
        return result
    accepted, rejected = knowledge_mining.receipts(result.get("body"), {row["ref"]})
    if not accepted and not rejected:
        return {"ok": False, "error": "KM 暂无对应回执"}
    with service.store._transaction() as db:
        db.execute(
            "UPDATE desk_km SET state=?,changed=? WHERE method=? AND ref=?",
            ("submitted" if accepted else "rejected", now, row["id"], row["ref"])
        )


def check_table(raw):
    """Only signed-off simple order schemas, no inference about currencies or source data."""
    import csv
    import io
    from decimal import Decimal, InvalidOperation

    if len(raw) > 2 * 1024 * 1024:
        return ""
    try:
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig")), strict=True))
    except (csv.Error, UnicodeError):
        return ""
    if len(rows) < 3:
        return ""
    columns = [x.strip().lower() for x in rows[0]]
    if columns not in (
        ["item", "qty", "total"],
        ["item", "qty", "price", "total"],
        ["明细", "数量", "金额"],
        ["商品", "数量", "单价", "金额"],
    ):
        return ""
    if not rows[-1] or rows[-1][0].strip().lower() not in ("total", "总计", "合计"):
        return ""

    def number(text):
        if not re.fullmatch(r"-?[0-9]{1,10}(?:\.[0-9]{1,3})?", text.strip()):
            raise InvalidOperation
        return Decimal(text)

    try:
        qty = amount = Decimal(0)
        for row in rows[1:-1]:
            if len(row) != len(columns):
                return "明细列数与表头不一致"
            n, a = number(row[1]), number(row[-1])
            if len(columns) == 4 and n * number(row[2]) != a:
                return "数量乘单价与明细金额不一致"
            qty += n
            amount += a
        if len(rows[-1]) != len(columns) or qty != number(rows[-1][1]) or amount != number(rows[-1][-1]):
            return "明细数量或金额与合计不一致"
    except InvalidOperation:
        return "未能核实明细或合计中的数字"
    return "ok"


def requested_csv(task):
    text = task.get('card') or task.get('title') or ''
    match = re.search(r'(?:生成|输出|交付|导出|保存为|命名为|写入|创建)\s*[「“`"]?([\w.-]{1,100}\.csv)(?![a-zA-Z0-9])',text,re.I)
    if match and not re.search(r'(?:不要|无需|不用|不必|不需要|禁止|不)\s*$',text[:match.start()]):
        return match[1]
    return None


def material_facts(requirement, value):
    """Only extract a final literal when the user explicitly selects that rule."""
    if re.search(r'(?:末尾|结尾|最后一个)(?:的)?(?:数值|数字|金额)',requirement):
        match=re.search(r'(?<![\w.,+%-])(-?\d{1,12}(?:\.\d{1,6})?)\s*(?:元)?[。.]?\s*$',value)
        if match:
            return match[1]
    return None


def check_record(home, task, record, db=None, *, expected_total=None):
    if not (task.get("desk_local") or task.get("private_delivery")) or record["state"] != "done":
        return
    if task.get("private_delivery") and not record.get("artifacts") and not (record.get("answer") or "").strip():
        record.update(state="blocked", kind="verification", answer="", message="未取得可核对的结果。",
                      question="请核对执行记录，不要直接重发。")
        return
    checks = []
    required=requested_csv(task)
    if required and not any(x.get('path')==required for x in record['artifacts']):
        record.update(state='blocked',kind='verification',answer='',message='缺少约定交付物 '+required,
                      question='没有找到约定的 CSV，请核对文件名后重试。')
        return
    for index, item in enumerate(record["artifacts"]):
        try:
            name, data = artifact(home, dict(task, artifacts=record["artifacts"]), index, db)
            result = check_table(data) if name.lower().endswith(".csv") else ""
            if required==name and not data.strip():
                result='交付的 CSV 为空'
            if name==required and expected_total is not None and not result:
                result='缺少可复算的明细与合计'
            if result=='ok' and name==required and expected_total is not None:
                import csv,io
                from decimal import Decimal
                if Decimal(list(csv.reader(io.StringIO(data.decode('utf-8-sig'))))[-1][-1])!=Decimal(expected_total):
                    result='合计金额与选段指定的数值不一致'
        except (OSError, ValueError, TypeError, KeyError):
            result = "交付文件无法读取或无法核实完整性"
        if result == "ok":
            checks.append(name)
        elif result:
            record.update(
                state="blocked",
                kind="verification",
                answer="",
                message="待核实 · " + result,
                question="请核查文件，补充要求后再做一版。",
            )
            return
    if checks:
        record["answer"] += "\n本机已复算数量和金额合计 · " + "、".join(checks)
