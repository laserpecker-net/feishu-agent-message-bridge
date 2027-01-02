"""Owner-only projections of the existing task/event ledger. No polling or second scheduler."""
import datetime
import time
import uuid

from . import approval, boundary, desk_flow, desk_origin, personal

ACTIONS = {"approve": "routeApprove", "reject": "routeReject", "take": "routeTake",
           "finish": "routeFinish", "accept": "routeAccept", "check": "recordDelivery"}
NOTICE = {"legacy":"升级前任务，未核实私聊提醒", "sent": "审批卡已发至本人私聊", "limited": "私聊提醒已限额，在此审批",
          "pending": "审批提醒待核对", "unconfirmed": "私聊提醒未确认，在此审批"}
OUTCOMES = {"answer": "按问答处理", "card": "建议审批", "clarify": "准备向本人补问",
            "asked": "已向本人补问", "limited": "补问达到限额", "unknown": "补问发送未确认",
            "direct": "本人直接交办", "unconfirmed": "派发未确认，请核对"}
IGNORED = {"not_personal_mention": "未直接提及本人", "bot_message": "机器人消息",
           "send_denied_chat": "会话禁止发送", "recalled": "来源已撤回"}


def describe(db, task, progress, now, label, group, summary):
    """The board and web panel consume the same stage, including after an owner ack."""
    row = db.execute("SELECT kind,changed FROM task_evidence WHERE task_id=? AND attempt=?",
                     (task['id'], task['attempts'])).fetchone()
    stage, action = "", ""
    if row and task["state"] == "done":
        if row["kind"] == "prepared":
            label, group, action = "待本人核对", 0, "accept"
            summary = "已准备本轮结果。核对内容和附件后由本人决定如何反馈，未自动发送本轮结果。"
        else:
            label, group = ("本人已验收" if row["kind"] == "accepted" else "本人已办结"), 2
            summary = ("本人已记录办结依据。" if row["kind"] == "manual" else "本人已确认本轮结果。") + "这项记录不能证明已发给对方或对方已验收。"
    elif task["state"] == "open" and not task["approval_mid"]:
        if approval.is_expired(task, now):
            label, group, summary = "审批已到期", 3, "待关闭，未派发。"
        else:
            action = "approve"
            deadline = approval.expires_at(task)
            stage = "审批截止 " + desk_flow.stamp(deadline) if deadline else ""
            summary = NOTICE.get(task.get("notice"), "等待本人确认") + "。请先核对任务书。"
    elif task.get("human_work"):
        label = "人工接手 · 跟进中"
        action = "finish"
        stage = "本人接手，未核实开工"
        summary = "请跟进实际执行，完成后记录结果依据。未自动创建 DSH 会话。"
        if now - task["human_work"]["accepted_at"] >= 86400:
            stage = "接手已满一天，请复查进展"
            group = 0
    elif (task["state"] == "blocked" and progress.get("local")
          and progress["state"] not in ("leased", "pending")):
        action = "finish"
        stage = "补充条件继续执行，或记录本人线下办结的依据"
    elif task["state"] in ("running", "blocked") and progress["scope"] == "owner":
        if progress["state"] == "pending":
            action, label, group = "take", "等人工接手", 0
            summary = "等待本人接手，后台不会自动执行。"
        elif progress["live"]:
            label, group = "已被领取，待确认接手", 1
        else:
            label, group = "需核实执行状态", 0
    elif task["state"] == "running" and progress["scope"] == "worker":
        label = "执行中" if progress["live"] else (
            "排队中" if progress["state"] == "pending" else "需核实执行状态")
        stage = "执行端已领取" if progress["live"] else (
            "等待后台领取" if progress["state"] == "pending" else "尚无有效执行回执")
    elif task["state"] == "cancelled":
        summary = ("待批超时，未自动派发。" if any(
            str(x.get("note", "")).startswith("card_expired") for x in task["steps"]) else "已取消。")
    return dict(label=label, group=group, summary=summary, stage=stage, decision=action,
                notice=NOTICE.get(task.get("notice"), ""), queued=progress.get("queued_at"),
                acceptedAt=(task.get("human_work") or {}).get("accepted_at"), createdAt=task["created_at"])


def diagnostics(db):
    # Collapse a failed reply, the matching dead event and its attention marker by source.
    rows = db.execute("""
        SELECT id AS source, received_at AS ts, 'reply' AS why FROM inbox WHERE state='needs_attention'
        UNION ALL SELECT coalesce(inbox_id,'out:'||row_id),created_at,state FROM outbox
          WHERE state IN ('needs_attention','outcome_unknown')
        UNION ALL SELECT coalesce(CASE WHEN json_valid(payload) THEN json_extract(payload,'$.message_id') END,
                      'event:'||id), created_at,'event' FROM events
          WHERE state='dead' OR (kind='attention' AND state='pending') ORDER BY ts DESC
    """)
    alerts = {}
    for key, ts, why in rows:
        if key not in alerts or why == "outcome_unknown":
            alerts[key] = dict(time=desk_flow.stamp(ts), reason={
                "outcome_unknown": "发送结果未知，先核对原会话，勿重发",
                "needs_attention": "出站异常，请核对投递记录", "reply": "答复待核实",
                "event": "处理异常，请检查执行服务"}[why])
    recent = []
    for r in db.execute("""
        SELECT i.received_at,i.state,i.error,r.outcome,c.card_no,n.status,
               (SELECT state FROM outbox WHERE inbox_id=i.id AND kind='reply' ORDER BY row_id DESC LIMIT 1) delivery
        FROM inbox i LEFT JOIN events e ON e.kind='message' AND e.dedupe_key='message:'||i.id
        LEFT JOIN message_route r ON r.message_id=i.id AND r.event_id=e.id
        LEFT JOIN tasks t ON t.origin_mid=i.id LEFT JOIN cards c ON c.task_id=t.id
        LEFT JOIN task_notice n ON n.task_id=t.id
        WHERE EXISTS (SELECT 1 FROM groups g WHERE g.chat_id=i.chat_id AND g.present=1 AND g.access_ok=1)
        ORDER BY i.received_at DESC LIMIT 20"""):
        reason = OUTCOMES.get(r["outcome"]) or IGNORED.get(r["error"])
        if r["card_no"]:
            reason = "任务 #%d" % r["card_no"]
            if r["status"]:
                reason += " · " + NOTICE.get(r["status"], "通知待核对")
        elif (r["error"] or "").startswith("source recalled"):
            reason = "原消息已撤回或修改"
        delivery = {"reply_verified": "回复已核验", "dropped": "未发送", "needs_attention": "发送异常",
                    "outcome_unknown": "送达未知"}.get(r["delivery"], "")
        recent.append(dict(time=desk_flow.stamp(r["received_at"]),
                           reason=reason or ("已略过" if r["state"] == "ignored" else "暂无分流证据"),
                           delivery=delivery, key="T%d" % r["card_no"] if r["card_no"] else ""))
    return dict(attention=len(alerts), alerts=list(alerts.values())[:20], recent=recent)


def decide(service, item, op, user_text, mid, now):
    store = service.store
    task = store.task_by_card_no(int(item["key"][1:]))
    choice = item["decision"]
    if ((item["handled"] and choice not in ("finish", "check")) or not choice or
            op != ACTIONS[choice] and not (choice == "approve" and op == "routeReject")):
        raise ValueError("当前轮已变化，请刷新后再操作。")
    if not personal.allowed(personal.current(service), "receive"):
        raise ValueError("已停止接收，未操作。")
    if choice in ("approve", "take") and op != "routeReject" and not personal.allowed(
            personal.current(service), "execute"):
        raise ValueError("请先在设置中开启执行权限。")
    tid, attempt = task["id"], task["attempts"]
    if choice == "approve":
        if op == "routeReject":
            result = store.reject_task(tid, approval_mid=mid, now=now)
            message = "已拒绝，未告知原群。"
        else:
            result = store.approve_task(tid, approval_mid=mid, approval_kind="panel",
                                        capabilities=boundary.worker_capabilities(service.config),
                                        hints_text="", now=now)
            message = "已批准，" + ("等待人工接手。" if result.get("work_scope") == "owner" else "等待后台领取。")
        if not result.get("applied"):
            raise ValueError("审批已过期或已处理。")
        return message
    if choice == "take":
        progress = store.work_progress(tid, now)
        store.take_owner(tid, attempt, progress["event_id"], "desk-owner", now)
        return "已由本人接手，请在实际办完后记录结果。"
    if choice in ("finish", "check"):
        if not 4 <= len(user_text) <= 600 or len("".join(user_text.split())) < 4:
            raise ValueError("请用 4 到 600 字记录实际结果和核对依据。")
        from . import learning
        scope = desk_flow.identity(service)[2]
        if choice == "check":
            if task["state"] != "done" or not item["missing"] or item["context"]:
                raise ValueError("请核对本轮交付状态。")
            store.connection.execute("INSERT INTO desk_owner_evidence VALUES(?,?,?,?,?,?)",
                                     (scope,tid,attempt,item["revision"],user_text,now))
            return "已记录本人的核对依据。平台回执仍不完整，未重发、未代对方验收。"
        if not task.get("human_work"):
            progress = store.work_progress(tid, now)
            if (not item["context"] or not progress["local"] or task["state"] != "blocked"
                    or progress["state"] in ("pending", "leased")):
                raise ValueError("只能办结本人已接手或已停止执行的本机受阻任务。")
        _, changed, _ = store.finish_task(task, "done", now)
        if not changed:
            raise ValueError("该轮已结束。")
        store.connection.execute("INSERT INTO task_evidence VALUES(?,?,'manual',?,?)",
                                 (tid,attempt,user_text if item["context"] else "本人已记录办结依据",now))
        if not item["context"]:
            store.connection.execute("INSERT INTO desk_owner_evidence VALUES(?,?,?,?,?,?)",
                                     (scope,tid,attempt,"manual",user_text,now))
        # Never mine an original group request. Only the owner's supplied resolution may select a template.
        added = learning.resolution(store.connection, scope, user_text, now, int(item["key"][1:]), attempt)
        return "已记为本人办结，未向其他人发送。" + ("已提炼待确认经验。" if added else "")
    for index in range(len(task.get("artifacts") or [])):
        desk_flow.artifact(service.home, task, index, store.connection)
    if store.connection.execute("""UPDATE task_evidence SET kind='accepted',changed=?
             WHERE task_id=? AND attempt=? AND kind='prepared' AND length(trim(evidence))>0""",
                                (now,tid,attempt)).rowcount != 1:
        raise ValueError("未找到本轮结果，请重新核对。")
    return "已确认本机结果，未对外发送。"


def panel(service, data):
    """Authenticated loopback only. Never expose source text, IDs, notes or the desk session."""
    from . import desk_api
    owner, chat, scope = desk_flow.identity(service)
    if not desk_origin.available(service, owner):
        raise ValueError("请检查工作台接收权限和暂停状态。")
    if data.get("decision"):
        choice = data["decision"]
        if choice not in ("approve", "reject", "take"):
            raise ValueError("不支持这个操作。")
        answer = desk_api.action(service, dict(action=ACTIONS[choice], key=data["taskId"],
            version=data["revision"], request=uuid.uuid4().hex))
        return dict(ok=True, message=answer["message"])
    snapshot = desk_api.snapshot(service)
    approvals, tasks = [], []
    now = time.time()
    for item in snapshot["entries"]:
        if item.get("handled") or not item.get("decision") or not (item.get("binding") or item.get("context")):
            continue
        choice = item["decision"]
        if choice not in ("approve","take","finish") or (choice == "finish" and not item["acceptedAt"]):
            continue
        key = item["key"]
        since = item["acceptedAt"] or item["queued"] or item["createdAt"]
        row = dict(taskId=key, cardNo=int(key[1:]), revision=item["version"],
                   title=("本人交办" if item["context"] else "群聊协助") +
                         datetime.datetime.fromtimestamp(item["createdAt"]).strftime(" · %m月%d日 %H:%M"),
                   waitingSeconds=max(0,int(now-since)))
        if choice == "approve":
            approvals.append(row)
        else:
            row.update(eventId=key, phase="taken" if choice == "finish" else "pending")
            tasks.append(row)
    n = sum(x["phase"] == "pending" for x in tasks)
    worker = service.store.connection.execute(
        "SELECT 1 FROM consumers WHERE role='worker' AND last_seen_at>? LIMIT 1",(now-60,)).fetchone()
    return dict(ok=True, worker=dict(online=bool(worker)), approvals=approvals,tasks=tasks,
                counts=dict(pending=n,held=len(tasks)-n,pendingApproval=len(approvals),
                            attention=snapshot["routing"]["attention"],elsewhere=0))
