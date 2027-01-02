"""Owner's on-demand desk. All writes share the detail lease and receipt transaction."""

import datetime
import re

from . import commands, experience, followups, teach


def short_text(value, limit=90):
    value = " ".join(value.split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def _date(seconds):
    return datetime.date.fromtimestamp(seconds).isoformat()


def lookup(store, db, home, scope, chat, arg, owner, mid, now):
    key = experience.normalize(arg)
    if not key or len(key) > 64:
        raise ValueError("请给 1 到 64 字的关键词，例如「查证 对账」。")
    lines = []

    def hit(label, at, body):
        lines.append("%s · %s\n%s" % (label, _date(at), short_text(body, 128)))

    from . import km, memory
    from . import personal
    if not personal.permits(home, 'reuse', owner):
        return "已关闭个人知识参考。仍可在工作台查阅本人的 KM。"
    rows, issue = km.for_use(home, store, owner, chat)
    block = memory.retrieve(home, arg, catalog=(rows, issue), now=now)
    # References and quotations have different budgets. A protected match must
    # never evict a directly quotable exact match, or be described as absent.
    def matches(r):
        return key in experience.normalize(r['name'] + ' ' + r['text'])

    exact = [r for r in rows if matches(r)]
    if any(r.get("paused") for r in exact):
        lines.append("另有已暂停参考的版本，可在本人工作台核对。")
    matched = {r['id']: r for r in exact if not r.get('paused')}
    if sum(experience.normalize(r['name']) == key for r in matched.values()) > 1:
        lines.append("有同名资料，请按日期和内容在工作台核对适用版本。")
    for row in block.get('notes', []):
        matched.setdefault(row['id'], row)
    ordered = sorted(matched.values(), key=lambda r: (
        experience.normalize(r['name']) != key, not matches(r), -r['at_ms']))
    shown = [r for r in ordered if km.speakable(r)][:4]
    protected = [r for r in ordered if not km.speakable(r)]
    for item in shown:
        hit("教材 · " + item["name"], item["at_ms"] / 1000, item["text"])
    if protected:
        lines.append("另有 %d 条仅供参考，可在本人工作台的 KM 知识库核对原文。" % len(protected))
    keep = {r['id'] for r in shown + protected[:8]}
    material = [memory._view(r) for r in rows if r['id'] in keep]
    km.record(store, '查证', mid, owner, chat, dict(notes=material, error=block.get('error')), now, arg)
    for r in db.execute(
        """SELECT * FROM desk_method WHERE scope=? AND state='active'
                         ORDER BY confirmed DESC""",
        (scope,),
    ):
        if not experience.needs_review(db, r["id"]) and (key in r["topic_key"] or key in experience.normalize(r["body"])):
            hit("经验 E%d · %s" % (r["id"], r["topic"]), r["confirmed"], r["body"])
            if len(lines) >= 7:
                break
    for r in db.execute(
        """SELECT c.card_no,t.title,t.updated_at FROM tasks t
            JOIN cards c ON c.task_id=t.id WHERE t.chat_id=? ORDER BY t.updated_at DESC""",
        (chat,),
    ):
        if key in experience.normalize(r["title"]):
            hit(
                "任务 #%d · 发「复盘 %d」核对" % (r["card_no"], r["card_no"]),
                r["updated_at"],
                r["title"],
            )
            if len(lines) >= 10:
                break
    header = "本机查证 · %s\n查阅已确认的 KM、经验和本会话任务。仅复述许可内容。" % arg
    if block.get("error"):
        header += "\n读取不完整，暂不能确认是否有更多资料。"
        if not lines:
            return header
    if not lines:
        return header + "\n暂无匹配证据。可换关键词或把原始资料发来核对。"
    return header + "\n" + "\n".join(lines) + "\n历史做法不能证明现状，请按原始数据和日期核实。"


def delivery_issue(task, progress):
    if task["state"] != "done":
        return "执行尚未完成"
    if progress.get("local"):
        return "" if progress.get("local_summary") else "缺少本轮工作台交付"
    states = progress["delivery"]
    if not states or not progress["summary_queued"]:
        return "缺少本轮摘要投递记录"
    if not states <= {"sent", "reply_verified"}:
        return "投递待核实"
    if not progress["target_matches"]:
        return "交付会话不符"
    if not progress["files_match"]:
        return "附件未发齐或与清单不符"
    return ""


def _review(db, scope, task):
    return db.execute(
        "SELECT * FROM desk_review WHERE scope=? AND task_id=? AND attempt=?",
        (scope, task["id"], task["attempts"]),
    ).fetchone()


def review_task(store, db, scope, chat, action, arg, mid, now, home=None):
    no, more = experience.split_id(arg, "#")
    task = store.task_by_card_no(no)
    if not task or task["chat_id"] != chat:
        raise ValueError("本会话没有这张任务卡，请核对卡号。")
    attempt = task["attempts"]
    if (
        task.get("desk_local")
        and not db.execute(
            "SELECT 1 FROM desk_local WHERE task_id=? AND scope=?", (task["id"], scope)
        ).fetchone()
    ):
        raise ValueError("找不到本人的工作台任务。")
    if action == "沉淀":
        if task["state"] not in ("done", "failed", "blocked"):
            raise ValueError("等有执行结果或遇到阻碍后再提炼经验。")
        if not more:
            raise ValueError("请补充下次使用的主题，例如「沉淀 %d 月末对账」。" % no)
        if not re.search("[｜|]", more):
            prior = _review(db, scope, task)
            if prior and prior["verdict"] == "changes":
                method = "交付前逐项复查上次退回问题，" + prior["note"]
            elif task["state"] in ("blocked", "failed"):
                method = "开工前先核实所需输入和权限。遇到阻碍说明已完成部分、缺口和下一步。"
            elif delivery_issue(task, store.work_progress(task["id"], now)):
                method = "结案前检查摘要和每个附件的投递结果，有遗漏就列出缺口。"
            elif task["artifacts"]:
                method = "交付前回读文件，核对内容与清单。附件和摘要分别核实发送状态。"
            else:
                method = "先给结论，再附依据和未核实项，逐条对照原始要求。"
            more += "｜" + method
        return experience.draft(db, scope, mid, now, more, card=no, attempt=attempt)
    if action != "退回" and more:
        raise ValueError("请一次指定一张任务卡。")
    progress = store.work_progress(task["id"], now)
    issue = delivery_issue(task, progress)
    last = _review(db, scope, task)
    if task["state"] == "done" and db.execute(
        "SELECT 1 FROM task_evidence WHERE task_id=? AND attempt=? AND kind='manual'",
        (task["id"],attempt),
    ).fetchone():
        return "#%d 本轮已由本人办结。未替代自动交付或验收。" % no
    if action == "复盘":
        labels = {
            "open": "待批准",
            "running": "执行中或待接手",
            "done": "执行完成",
            "blocked": "受阻",
            "failed": "失败",
            "cancelled": "已取消",
        }
        lines = [
            "#%d · %s · 第 %d 轮" % (no, short_text(task["title"]), attempt),
            "%s · %s"
            % (
                labels.get(task["state"], "待核对"),
                issue or ("工作台已交付" if progress.get("local") else "平台已发送"),
            ),
        ]
        files = task.get("artifacts") or []
        if files:
            names = [
                short_text(str(f.get("path", "")).split("/")[-1], 60)
                for f in files[:4]
                if isinstance(f, dict)
            ]
            lines.append("产物 %d 个 · %s" % (len(files), "、".join(names)))
        if task.get("open_question"):
            lines.append("待补充 · " + short_text(task["open_question"]))
        if last and last["resolved"] is not None:
            lines.append("退回已办结 · " + last["note"])
        elif last:
            lines.append(
                ("本人已验收" if last["verdict"] == "accepted" else "需修改 · " + last["note"])
                + " · "
                + _date(last["created"])
            )
        elif not issue:
            lines.append("待本人验收。发「验收 %d」或「退回 %d 原因」。" % (no, no))
        if task["state"] in ("done", "failed", "blocked"):
            lines.append("发「沉淀 %d 主题」起草检查清单，也可在主题后加「｜具体做法」。" % no)
        return "\n".join(lines)
    if action == "办结退回":
        if not last or last["verdict"] != "changes" or last["resolved"] is not None:
            return "本轮没有待处理的退回意见。"
        db.execute("UPDATE desk_review SET resolved=? WHERE source=?", (now, last["source"]))
        return "#%d 的退回意见已办结，保留复盘记录。" % no
    if issue:
        return "#%d %s，暂不能验收。发「进度 %d」查看。" % (no, issue, no)
    if action == "退回" and not 1 <= len(more) <= 200:
        raise ValueError("退回时请写明修改要求，限 200 字。")
    verdict = "accepted" if action == "验收" else "changes"
    if last:
        return "#%d 本轮已%s，未重复登记。" % (no, "验收" if last["verdict"] == "accepted" else "退回")
    from . import desk_flow

    if verdict == "accepted" and progress.get("local"):
        for index in range(len(task["artifacts"])):
            try:
                desk_flow.artifact(home, task, index, db)
            except (OSError, ValueError, KeyError, TypeError):
                raise ValueError("本机产物缺失、超限或与清单不符，暂不能验收。") from None
    desk_flow.suggest(db, scope, task, no, verdict, more, now)
    db.execute(
        "INSERT INTO desk_review(scope,task_id,attempt,verdict,note,source,created) VALUES(?,?,?,?,?,?,?)",
        (scope, task["id"], attempt, verdict, more, mid, now),
    )
    if verdict == "accepted":
        db.execute(
            "UPDATE desk_follow SET closed=? WHERE closed IS NULL AND scope IN (?,?) AND id IN (SELECT follow FROM desk_due WHERE task_id=?)",
            (now, scope, desk_flow.private_scope(scope), task["id"]),
        )
        return "#%d 已验收。要复用这次的方法，可发「沉淀 %d 主题｜做法」。" % (no, no)
    return (
        "#%d 已记录需修改 · %s\n没有自动重新执行。可发「沉淀 %d 主题」起草检查清单，处理后发「办结退回 %d」。"
        % (no, more, no, no)
    )


def _tracking(db, scope, action, arg, mid, now, today):
    if action == "跟进":
        due, title = followups.parse_followup(" ".join(arg.split()), today)
        no = db.execute(
            "INSERT INTO desk_follow(scope,title,due,source,created) VALUES(?,?,?,?,?)",
            (scope, title, due, mid, now),
        ).lastrowid
        return "F%d · %s · %s\n已列入「今日重点」，不自动通知。进展可发「更新跟进 F%d 新进展」。" % (
            no,
            due or "未定日期",
            title,
            no,
        )
    no, note = experience.split_id(arg, "F")
    row = db.execute("SELECT * FROM desk_follow WHERE id=? AND scope=?", (no, scope)).fetchone()
    if not row or row["closed"] is not None:
        raise ValueError("本会话没有这条待跟进事项。")
    if action == "完成跟进":
        if note:
            raise ValueError("请一次指定一条跟进事项。")
        db.execute("UPDATE desk_follow SET closed=? WHERE id=?", (now, no))
        return "F%d 已办结 · %s" % (no, row["title"])
    if not 1 <= len(note) <= 160:
        raise ValueError("请补充最新进展，限 160 字。")
    db.execute("UPDATE desk_follow SET note=? WHERE id=?", (note, no))
    return "F%d 已更新 · %s\n办结时发「完成跟进 F%d」。" % (no, note, no)


def brief(store, db, scope, chat, today, now, page):
    lines = ["今日重点 · %s · 本会话 · 第 %d 页" % (today, page)]
    offset = (page - 1) * 5
    more = False
    tracking = [
        dict(row)
        for row in db.execute("SELECT * FROM desk_follow WHERE scope=? AND closed IS NULL", (scope,))
    ]
    for row in tracking:
        if row["note"]:
            row["title"] += " · " + short_text(row["note"], 48)
    if len(tracking) > offset:
        lines.append("跟进 %d 项 · 按日期优先显示 5 项" % len(tracking))
        lines.extend(followups.follow_lines(tracking, today, offset + 5)[offset:])
        more = len(tracking) > offset + 5
        lines.append("更新跟进 F编号 进展  /  完成跟进 F编号")
    tasks = db.execute(
        """SELECT c.card_no,t.id,r.verdict,r.note FROM tasks t JOIN cards c ON c.task_id=t.id
        LEFT JOIN desk_review r ON r.scope=? AND r.task_id=t.id AND r.attempt=t.attempts
        WHERE t.chat_id=? AND t.state!='cancelled'
          AND NOT EXISTS (SELECT 1 FROM task_evidence te WHERE te.task_id=t.id AND te.attempt=t.attempts
                          AND te.kind='manual' AND t.state='done')
          AND r.resolved IS NULL AND coalesce(r.verdict,'')!='accepted'
        ORDER BY CASE WHEN r.verdict='changes' THEN 0 WHEN t.state IN ('blocked','open','failed') THEN 1
                      WHEN t.state='running' THEN 2 ELSE 3 END,t.updated_at DESC LIMIT 6 OFFSET ?""",
        (scope, chat, offset),
    )
    for i, r in enumerate(tasks):
        if i == 5:
            more = True
            break
        task = store.get_task(r["id"])
        if r["verdict"] == "changes":
            label = "需修改 · " + short_text(r["note"], 40)
        elif task["state"] == "done":
            label = delivery_issue(task, store.work_progress(task["id"], now)) or "待验收"
        else:
            label = {"open": "待批准", "running": "查看进度", "failed": "失败", "blocked": "需补充"}.get(
                task["state"], "待核实"
            )
        lines.append("#%d · %s · %s" % (r["card_no"], label, short_text(task["title"], 48)))
    drafts = db.execute(
        "SELECT count(*) FROM desk_method WHERE scope=? AND state='draft'", (scope,)
    ).fetchone()[0]
    if drafts and page == 1:
        lines.append("有 %d 条经验待确认，发「经验」查看。" % drafts)
    if page == 1:
        revisit = db.execute(
            """SELECT m.id,m.topic FROM desk_method m WHERE m.scope=? AND m.state='active'
          AND (SELECT useful FROM desk_feedback f WHERE f.method=m.id ORDER BY created DESC,rowid DESC LIMIT 1)=0
          ORDER BY m.id DESC LIMIT 3""",
            (scope,),
        ).fetchall()
        for r in revisit:
            lines.append("反馈待复核 · E%d · %s · 发「经验 E%d」查看" % (r["id"], r["topic"], r["id"]))
    if more:
        lines.append("下一页请发「今日重点 %d」。" % (page + 1))
    if len(lines) == 1:
        lines.append(
            "没有待处理事项。发「跟进 明天 核对退款」记一件事。" if page == 1 else "本页没有更多事项。"
        )
    return "\n".join(lines + ["查证 关键词  /  复盘 卡号  /  经验"])


def respond(store, db, home, owner, chat, command, mid, now, created_ms):
    action, arg = command
    scope = experience.scope_key(owner, chat)
    if action == "对话":
        from . import desk_language

        plan, parent = arg
        return desk_language.execute(
            store, db, home, owner, chat, plan, mid, now, parent=parent, created_ms=created_ms
        )
    if not arg and action not in ("今日重点", "经验", "经验清单"):
        return "用法 · " + commands.COMMANDS[action]["usage"]
    if action == "今日重点":
        return brief(
            store, db, scope, chat, datetime.date.fromtimestamp(now), now, experience.page_number(arg)
        )
    if action == "查证":
        return lookup(store, db, home, scope, chat, arg, owner, mid, now)
    if action in ("复盘", "验收", "退回", "办结退回", "沉淀"):
        return review_task(store, db, scope, chat, action, arg, mid, now, home)
    if action in ("跟进", "更新跟进", "完成跟进"):
        return _tracking(
            db, scope, action, arg, mid, now, datetime.date.fromtimestamp(created_ms / 1000)
        )
    return experience.handle(db, scope, action, arg, mid, now)
