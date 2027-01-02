"""The local authenticated user's read model. Never expose raw envelopes or service config."""

import datetime
import hashlib
import json
import re
import time
from collections import Counter

from . import routing, discovery, desk_inputs, personal, desk, desk_flow, desk_origin, desk_intent, desk_language, experience, knowledge_sync, teach, km as knowledge


def version(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]


def snapshot(service, now=None):
    now = now or time.time()
    owner, chat, scope = desk_flow.identity(service)
    store = service.store
    db = store.connection
    from . import casework, learning, knowledge_mining
    entries = []
    topics = Counter()
    catalog_by_id = {r["id"]: r for r in knowledge.catalog(service.home, owner)[0]}
    sources = desk_origin.available(service, owner)
    handled = {row["task"]: row for row in db.execute(
        "SELECT task,revision,changed FROM desk_handled WHERE scope=?", (scope,))}
    for row in db.execute(
        """SELECT c.card_no,t.id,g.access_ok,g.present,l.task_id AS local_id FROM tasks t JOIN cards c ON c.task_id=t.id
            LEFT JOIN groups g ON g.chat_id=t.chat_id LEFT JOIN desk_local l ON l.task_id=t.id WHERE l.scope IS NULL OR l.scope=?
            ORDER BY t.updated_at DESC""",
        (scope,),
    ).fetchall():
        t = store.get_task(row["id"])
        p = store.work_progress(t["id"], now)
        same = t["chat_id"] == chat
        review = desk._review(db, scope, t) if same else None
        issue = desk.delivery_issue(t, p) if t["state"] == "done" else ""
        can_review = t["state"] == "done" and not issue and same and not review
        label = {
            "open": "待批准",
            "done": issue or ("待验收" if same else "已送达"),
            "failed": "执行失败",
            "blocked": "受阻",
            "cancelled": "已取消",
            "running": "处理中",
        }.get(t["state"], "待核实")
        group = 0
        if t["state"] == "running":
            if t.get("human_work"):
                label, group = "人工接手 · 跟进中", 1
            elif p["scope"] == "owner":
                label = "等人工接手"
            elif p["live"] or p["state"] == "pending":
                group = 1
                label = "执行中" if p["live"] else "排队中"
            else:
                label = "需核实执行状态"
        if t["state"] == "cancelled":
            group = 3
        elif t["state"] == "done" and not same and not issue:
            group = 2
        if review:
            label = "需修改"
            if review["verdict"] == "accepted" or review["resolved"]:
                label = "已验收" if review["verdict"] == "accepted" else "退回已办结"
                group = 2
        topic = experience.infer_topic(t["card"] or t["title"]) if same else ""
        if topic:
            topics[topic] += 1
        source = "本机工作台" if same and p["local"] else "飞书 · 本人私聊" if same else "原会话 · 仅私人跟进"
        logs = [(t["created_at"], "创建任务")]
        if same and p["local"] and t["card"]:
            logs.append((t["created_at"], "原始要求 · " + t["card"]))
        if t.get("approved_at"):
            logs.append((t["approved_at"], "已批准处理"))
        if same:
            for step in t["steps"][-10:]:
                if isinstance(step, dict) and step.get("note") and not step["note"].startswith("结论："):
                    logs.append(((step.get("at_ms") or 0) / 1000, desk.short_text(step["note"], 160)))
            if review:
                logs.append((review["created"], label + " " + review["note"]))
        summary = p.get("local_summary") or ""
        if same and not summary:
            sent = db.execute(
                """SELECT o.body FROM work_delivery w JOIN outbox o ON o.row_id=w.row_id
                WHERE w.task_id=? AND w.attempt=? AND o.chat_id=? AND o.kind IN ('say','reply')
                AND o.state IN ('sent','reply_verified') ORDER BY o.row_id DESC LIMIT 1""",
                (t["id"], t["attempts"], chat),
            ).fetchone()
            if sent:
                summary = sent[0]
        key = "T" + str(row["card_no"])
        private = db.execute("SELECT alias,note FROM desk_personal WHERE scope=? AND task=?",
                             (scope, t["id"])).fetchone()
        alias, note = tuple(private) if private else ("", "")
        verified = (not same and sources and not row["local_id"] and row["access_ok"] == 1
                    and row["present"] == 1 and t.get("origin_mid"))
        if not same:
            summary = {
                "open": "请回原会话核对要求和审批人，尚未批准。",
                "cancelled": "已取消，停止催办。需要恢复时请在原会话重新确认。",
                "done": "已有本轮投递记录。业务效果仍需按原目标核实。",
                "failed": "核对失败原因，回原会话决定是否重试。",
                "blocked": "请回原会话核对缺少的条件及处理人。",
            }.get(t["state"], "核实接手人、预计交付时间和最新进展，可约定复查时间。")
            if issue:
                label = "待核实交付"
                summary = issue + "。请回原会话核对本轮摘要及附件，核实前请勿重发。"
            elif group == 1 and not t.get("human_work"):
                summary = "助理处理中。可设定复查时间，避免重复派活。"
        question = t.get("open_question") or ""
        if same and question:
            summary = str(question) + "\n" + summary
        if review and review["note"]:
            summary = review["note"] + "\n" + summary
        if same and not summary:
            summary = {
                "排队中": "等待执行端接手。",
                "执行中": "执行端已接手，交付后会在这里更新。",
                "待批准": "请在来源会话确认是否批准。",
            }.get(label, label)
        files = (
            [
                {"name": str(f.get("path", "")).split("/")[-1], "bytes": f.get("bytes")}
                for f in t["artifacts"]
                if isinstance(f, dict)
            ]
            if same
            else []
        )
        parent = db.execute(
            "SELECT c.card_no FROM desk_local l JOIN cards c ON c.task_id=l.parent WHERE l.task_id=?",
            (t["id"],),
        ).fetchone()
        used = list(db.execute(
                """SELECT m.topic,m.id FROM desk_reference r JOIN desk_method m ON m.id=r.method
             WHERE m.scope=? AND r.stage='执行' AND r.ref=?""",
                (scope, "%s/%s" % (t["id"], t["attempts"])),
            )) if same else []
        supplied, problem = knowledge.references(db, owner, chat, t, catalog_by_id) if same else ([], "")
        effect = db.execute("""SELECT state,objective,evidence,changed FROM desk_effect
            WHERE task=? AND attempt=? AND scope=?""", (t["id"],t["attempts"],scope)).fetchone() if same else None
        if effect and effect["state"] == "pending":
            label, group = "效果待验证", 0
        if effect:
            logs.append((effect["changed"], "本人记录 · " + (effect["evidence"] or effect["objective"])))
        if t.get("human_work"):
            logs.append((t["human_work"]["accepted_at"], "本轮人工接手"))
        route = routing.describe(db, t, p, now, label, group, summary)
        label, group, summary = route.pop('label'), route.pop('group'), route.pop('summary')
        if not same and t["state"] in ("cancelled","done"):
            logs.append((t["updated_at"], "已取消" if group == 3 else "执行结束 · " + label))
        if label in ("本人已验收", "本人已办结", "待本人核对"):
            issue = ""
        if route["notice"]:
            logs.append((t["created_at"], route["notice"]))
        # Do not let a private rename, reminder, or temporary loss of source access
        # invalidate a dismissal. A new round, result or decision must surface.
        revision = version([t["id"], t["chat_id"], t["origin_mid"], t["attempts"], t["state"],
                            t["updated_at"], label, issue, review and review["created"],
                            effect and effect["changed"]])
        receipt = None
        if not same and t["state"] == "done" and issue:
            receipt = db.execute("""SELECT changed FROM desk_owner_evidence
                WHERE scope=? AND task=? AND attempt=? AND revision=?""",
                (scope,t["id"],t["attempts"],revision)).fetchone()
            if receipt:
                label, group = "本人已核对交付", 2
                summary = "本人已另行核对。平台回执仍有缺口，未重发，不能据此认定对方验收。"
                logs.append((receipt["changed"], "本人记录了核对依据，平台回执未改"))
            else:
                route["decision"] = "check"
        if label == "本人已办结":
            can_review = False
            if same:
                evidence = db.execute("SELECT evidence,changed FROM task_evidence WHERE task_id=? AND attempt=?",
                                      (t["id"],t["attempts"])).fetchone()
                logs.append((evidence["changed"], "本人办结依据 · " + evidence["evidence"]))
        mark = handled.get(t["id"])
        is_handled = bool(group < 2 and mark and mark["revision"] == revision)
        if is_handled:
            group = 4
            logs.append((mark["changed"], "本人标记已处理，仅在这台设备上归档"))
        support = desk_inputs.guide(t,p) if same and not is_handled and group < 2 else None
        if same and p["local"] and t["attempts"] > 1:
            for past in db.execute("SELECT attempt,summary,created FROM desk_result WHERE task_id=? AND attempt<? ORDER BY attempt",
                                   (t["id"], t["attempts"])):
                logs.append((past["created"], "第 %s 轮 · %s" % (past["attempt"], desk.short_text(past["summary"],180))))
        entries.append(
            dict(
                discovery=discovery.option(db,t,scope,support) if support and support["kind"]=="leads" else None,
                **route, input=support, handled=is_handled, revision=revision,
                handledAt=desk_flow.stamp(mark["changed"]) if is_handled else "",
                supplied=supplied, km_issue=problem, effect=dict(effect) if effect else None,
                accepted=bool(review and review["verdict"]=="accepted"),
                key=key, alias=alias, note=note, binding=desk_origin.binding(t) if verified else "",
                title=t["title"] if same else "会话任务 · " + key,
                canWatch=group < 2 and not can_review, missing=bool(issue),
                group=group,
                label=label,
                source=source,
                summary=summary[:4000],
                updated=t["updated_at"],
                time=desk_flow.stamp(t["updated_at"]),
                canReview=can_review,
                context=same,
                attempt=t["attempts"],
                logs=[[desk_flow.stamp(tim), text] for tim, text in reversed(logs)],
                files=files,
                parent="T" + str(parent[0]) if same and parent else None,
                refs=[r[0] for r in used], methodKeys=["E%d" % r[1] for r in used],
                returned=bool(review and label == "需修改"),
                topic=topic,
            )
        )
    private_scope = desk_flow.private_scope(scope)
    for r in db.execute(
        """SELECT f.*,d.fire,d.fired,d.notify,c.card_no FROM desk_follow f
                 LEFT JOIN desk_due d ON f.id=d.follow LEFT JOIN cards c ON c.task_id=d.task_id
                 WHERE f.scope IN (?,?) ORDER BY f.id DESC""",
        (scope, private_scope),
    ):
        due = r["fire"] or (datetime.datetime.fromisoformat(r["due"]).timestamp() if r["due"] else None)
        group = 2 if r["closed"] else 0 if due and due <= now else 1
        label = ["到期 · 需核实", "跟进中", "已办结"][group]
        prompt = (
            "已到约定时间，还没有办结记录。"
            if group == 0
            else "已停止跟进。"
            if group == 2
            else "提前办结会停止提醒。"
        )
        if group == 1 and not due:
            prompt = "尚未安排检查时间。"
        entries.append(
            dict(
                key="F" + str(r["id"]),
                title=r["title"],
                group=group,
                label=label,
                private=r["scope"] == private_scope,
                linked="T%d" % r["card_no"] if r["card_no"] else None,
                source="个人跟进",
                summary=(r["note"] + "\n" + prompt).strip(),
                updated=r["created"],
                time=desk_flow.stamp(r["fire"]) or r["due"] or "未定时间",
                context=True,
                notify=bool(r["notify"]),
                logs=[[desk_flow.stamp(r["created"]), "已记录跟进"]],
                files=[],
            )
        )
    tasks = {r["key"]: r for r in entries if r["key"].startswith("T")}
    for child in list(tasks.values()):
        parent = tasks.get(child.get("parent"))
        if parent and not parent["context"]:
            child["related"] = True
            parent.setdefault("children", []).append({"key":child["key"], "label":child["label"]})
    for follow in entries:
        if follow.get("linked") in tasks and follow["group"] != 2:
            tasks[follow["linked"]]["watch"] = dict(key=follow["key"], time=follow["time"], due=follow["group"] == 0)
    entries.sort(key=lambda r: (r["group"], -r["updated"]))
    for t in entries:
        t["version"] = version(t)
    methods = []
    for r in db.execute(
        """SELECT m.*,k.state AS km FROM desk_method m LEFT JOIN desk_km k ON m.id=k.method
            WHERE m.scope=? ORDER BY m.id DESC""",
        (scope,),
    ):
        feedback = db.execute(
            "SELECT useful,note FROM desk_feedback WHERE method=? ORDER BY created DESC,rowid DESC",
            (r["id"],),
        ).fetchall()
        refs = db.execute("SELECT count(*) FROM desk_reference WHERE method=?", (r["id"],)).fetchone()[0]
        methods.append(
            dict(
                key="E" + str(r["id"]),
                topic=r["topic"],
                origin=learning.origin(r["source"]),
                body=r["body"],
                state=r["state"],
                km=r["km"],
                card=r["card_no"],
                time=desk_flow.stamp(r["created"]),
                refs=refs,
                positive=sum(x["useful"] for x in feedback),
                votes=len(feedback),
                revisit=bool(feedback and not feedback[0]["useful"]),
                feedback=feedback[0]["note"] if feedback else "",
                previous=r["previous"],
            )
        )
    tips = [
        dict(
            key="S" + str(r["id"]), topic=r["topic"], body=r["body"], reason=r["reason"], card=r["card"]
        )
        for r in db.execute(
            "SELECT * FROM desk_tip WHERE scope=? AND handled IS NULL ORDER BY created DESC", (scope,)
        )
    ]
    for r in methods + tips:
        r["version"] = version(r)
    ks = knowledge_sync.read_state(service.home)
    suggestions = [
        "「%s」已处理 %d 次。建议统一交付格式和检查步骤。" % (k, v) for k, v in topics.items() if v >= 3
    ]
    if sum(t.get("returned", False) for t in entries) >= 2:
        suggestions.append("有多份退回记录待处理，请复查共同缺项、规则是否清楚以及系统支持是否足够。")
    mining = knowledge_mining.status(service.home)
    return dict(
        entries=entries,
        routing=routing.diagnostics(db) if sources else dict(attention=0, alerts=[], recent=[]),
        cases=casework.snapshot(db,scope,now,home=service.home),
        growth=learning.summary(service, owner, methods, tips, catalog_by_id, mining),
        methods=methods,
        tips=tips,
        suggestions=suggestions,
        held=service.held(),
        settings=personal.settings(service, mining=mining),
        datasets=desk_inputs.catalog(db,scope),
        discovery=discovery.grants(db,scope),
        sync=desk_flow.stamp((ks.get("last_ok_ms") or 0) / 1000),
        error=bool(ks.get("last_error")),
        kmEnabled=knowledge_sync.read_config(service.home)["enabled"],
    )


def library(home, query, *, owner, page="1", category="all", store=None, chat=None):
    rows, issue = knowledge.catalog(home, owner)
    needle = experience.normalize(query)
    filters = {"all": lambda r: True, "say": knowledge.speakable,
               "know": lambda r: not knowledge.speakable(r)}
    if len(needle) > 100 or category not in filters:
        raise ValueError("请输入有效的搜索条件。")
    page = experience.page_number(page)
    selected = [r for r in rows if filters[category](r) and
                needle in experience.normalize(r["name"] + " " + r["text"])]
    selected.sort(key=lambda r: (experience.normalize(r["name"]) != needle,
                                  -r["at_ms"], r["id"]))
    size = 20
    pages = max(1, (len(selected) + size - 1) // size)
    page = min(page, pages)
    items = []
    counts = knowledge.stats(store, owner, chat)
    paused = knowledge.paused(store, owner, chat)
    origins = {"candidate-import": "候选导入", "link-task": "链接任务", "personal_desk": "工作经验",
               "local": "本人记录"}
    for r in selected[(page-1)*size:page*size]:
        items.append(dict(name=r["name"], body=r["text"], time=desk_flow.stamp(r["at_ms"]/1000),
                          key=r["id"], version=knowledge.version(r), cite=knowledge.speakable(r),
                          source=origins.get(r["origin"], "个人 KM"), kind=teach.KIND_LABEL[r["kind"]],
                          usage=counts.get((r["id"],knowledge.version(r)),{}),
                          paused=(r["id"], knowledge.version(r)) in paused,
                          shared=r["sharing"] == "shared"))
    return dict(shared=sum(r["sharing"] == "shared" for r in rows),
                imported=sum(r["origin"] == "candidate-import" for r in rows),
                linked=sum(r["origin"] == "link-task" for r in rows),
                total=len(rows), quotable=sum(knowledge.speakable(r) for r in rows),
                matched=len(selected), page=page, pages=pages, error=issue, items=items)


def resolve(service, body, now):
    item = body.get("key")
    snap = snapshot(service, now)
    row = next((t for t in snap["entries"] + snap["methods"] + snap["tips"] if t["key"] == item), None)
    if not row or body.get("version") != row["version"]:
        raise ValueError("记录已变化，请刷新核对后再操作。")
    return row


def _confirm_origin(service, item, *, unchanged=False):
    view = desk_origin.read(service, [item["key"]]).get(item["key"])
    if not view or view["binding"] != item["binding"] or (unchanged and view.get("edited")):
        raise ValueError("请先重新核对原消息，未处理。")


def action(service, body):
    owner, chat, scope = desk_flow.identity(service)
    store = service.store
    now = time.time()
    request = body.get("request", "")
    if not re.fullmatch("[a-f0-9-]{32,36}", request):
        raise ValueError("缺少请求标识。")
    payload = version(body)

    def prior_result(db):
        prior = db.execute("SELECT * FROM desk_request WHERE request=?", (request,)).fetchone()
        if prior:
            if prior["scope"] != scope or prior["payload"] != payload:
                raise ValueError("请求标识冲突。")
            return json.loads(prior["result"])

    if len(body.get("text", "")) > 1800:
        raise ValueError("内容过长。")
    if body.get("action") == "discover":
        item = resolve(service,body,now)
        if not item.get("discovery") or service.held():
            raise ValueError("请从本人关联的受阻任务查证。")
        result = discovery.preview(service,scope,item,body,owner)
        if (owner,chat,scope) != desk_flow.identity(service) or service.held():
            raise ValueError("当前身份已变化。")
        resolve(service,body,time.time())
        return result
    if body.get("action") == "previewInput":
        if service.held() or not personal.allowed(personal.current(service), "execute"):
            raise ValueError("助手暂停或执行权限已关闭，请核对设置。")
        item = resolve(service,body,now)
        prepared, sheet = desk_inputs.prepare(store.connection,scope,item,body)
        if (owner,chat,scope) != desk_flow.identity(service) or service.held():
            raise ValueError("账号状态已变化，未继续。")
        return dict(proof=desk_inputs.proof(scope,item,prepared,sheet),
                    preview=prepared.get("result") or prepared["text"],
                    keep=desk_inputs.describe(sheet) if sheet else "")
    if body.get("action") in routing.ACTIONS.values():
        result = prior_result(store.connection)
        if result is not None:
            return result
        target = resolve(service, body, now)
        if not target.get("decision") or (target.get("handled") and target["decision"] not in ("finish","check")):
            raise ValueError("当前状态无法操作。")
        if not target["context"]:
            view = desk_origin.read(service, [target["key"]]).get(target["key"])
            if not view or view["binding"] != target["binding"]:
                raise ValueError("无法核对原消息，本次未处理。")
            stamp = body.get("sourceVersion")
            if stamp is not None and stamp != view["sourceVersion"]:
                raise ValueError("原消息又有变化，请重新打开后核对。")
            if view["edited"] and not (
                target["decision"] in ("finish", "check") and stamp == view["sourceVersion"]
                and body.get("checkedEdit") == "yes"
            ):
                raise ValueError("原消息有编辑。请回飞书核对，仅可记录本人办结或交付核对。")
        now = time.time()
    if body.get("action") == "assist":
        # Replay a committed local receipt even if access has since changed. No
        # group data is stored here. Check again in the transaction after the read.
        result = prior_result(store.connection)
        if result is not None:
            return result
        target = resolve(service, body, now)
        if target.get("context") is not False or target["group"] >= 3:
            raise ValueError("请核对任务，未新建。")
        _confirm_origin(service, target)
    if body.get("action") == "talk" and body.get("key", "").startswith("T"):
        words = body.get("text", "").strip().rstrip("。！!")
        if re.fullmatch(r"(?:请|帮我)?(?:我已线下办完|已经线下处理完了|记录办结|我已办结|这件事办结|确认我已核对交付|记录交付核对|收起提醒)", words):
            row = resolve(service, body, now)
            if words.endswith("收起提醒") and row["group"] < 2:
                return {"proposal":"handled"}
            choice = "check" if "交付" in words else "finish"
            if row["decision"] == choice:
                return {"proposal":routing.ACTIONS[choice]}
            return {"message":"当前状态不能直接办结。请核对执行、交付与验收状态。"}
        if words in ("已处理", "我已处理", "我处理好了", "这件事我已经处理完了", "我已处理完了",
                     "标记为已处理", "恢复跟进", "移回收件箱"):
            row = resolve(service, body, now)
            move_back = words in ("恢复跟进", "移回收件箱")
            if (move_back and row["handled"]) or (not move_back and row["group"] < 2):
                return {"proposal": "reopen" if move_back else "handled"}
            raise ValueError("这件事已在对应分区，未作改动。")
        if re.fullmatch(r"(?:请|帮我)?(?:主动查证|只读查证|找数据源|查一下来源|查证来源|查查原群|先查原群|重新查证)",words):
            if resolve(service,body,now).get("discovery"):
                return {"proposal":"discover"}
            return {"message":"没有可用的原群关联，请从对应群任务创建本人分析。"}
        if re.search(r"怎么补|如何补|缺什么|补充|授权|资料|继续(执行|处理)?|重试|数据源|重新核查|上传|选文件|留资|广告归因|有效线索", words):
            support = resolve(service,body,now).get("input")
            if support:
                if support["kind"] == "limit":
                    return {"message":support["hint"]}
                return {"proposal":"resume", "text":words,
                        "suggested":desk_inputs.suggestions(support,words)}
        op, arg = desk_intent.parse(body.get("text", ""))
        if op == "assist" and resolve(service, body, now)["context"]:
            op = ""
        if op:
            item = resolve(service, body, now)
            if op in ("assist", "draft") and not item["context"]:
                if item["group"] >= 3:
                    raise ValueError("请先核实任务状态或恢复跟进。")
                _confirm_origin(service, item)
                resolve(service, body, time.time())
            if service.held() or service.stop.is_set():
                raise ValueError("服务已暂停。")
            if op == "status":
                return {"message": "%s · %s\n%s" % (item["time"], item["label"], item["summary"])}
            if op == "watch":
                if item.get("watch"):
                    fire = desk_flow.parse_due(arg, now)
                    return {"proposal": "postpone", "key": item["watch"]["key"],
                            "when": desk_flow.stamp(fire)}
                if not item["canWatch"]:
                    raise ValueError("请先核对当前状态，未添加提醒。")
                fire = desk_flow.parse_due(arg, now)
                text = re.sub(r"^(?:请|帮我)?只?提醒(?:一下|下)?我", "",
                              body["text"].replace(arg, "", 1).strip(" ，,"))
                title = re.split(r"[，,。]", text)[0].strip()
                return {"proposal": "watch", "when": desk_flow.stamp(fire), "text": title or item["alias"] or item["title"]}
            if op == "draft":
                text = ("请帮忙核对这轮的两项交付。第一，结果摘要是否已经发出？第二，附件是否齐全且可以打开？"
                        "如果已发，烦请指一下原消息，避免重复发送。"
                        if item["missing"] else "请帮忙同步一下这件事的最新进展、待解决的问题和预计完成时间，谢谢。")
                if "两项" in arg and not item["missing"]:
                    text = "想再确认两项内容，①【请补充第一项】 ②【请补充第二项】。烦请同步当前进展与预计补齐时间，谢谢。"
                return {"proposal": "draft", "text": text}
            return {"proposal": op, "text": arg}
    with store._transaction() as db:
        if desk_flow.identity(service) != (owner, chat, scope):
            raise ValueError("本人身份已变化。")
        result = prior_result(db)
        if result is not None:
            return result
        if service.held() or service.stop.is_set():
            raise ValueError("助手已挂起或账号未就绪，未执行。")
        result = _apply(service, db, body, owner, chat, scope, "desk:" + request, now)
        if service.held():
            raise ValueError("助手已挂起。")
        db.execute(
            "INSERT INTO desk_request VALUES(?,?,?,?,?)",
            (request, scope, payload, json.dumps(result), now),
        )
        return result


def _apply(service, db, body, owner, chat, scope, mid, now):
    op = body["action"]
    val = body.get("text", "").strip()
    store = service.store

    def reply(message, key=None):
        return {"message": message, "key": key}

    def command(name, arg):
        return reply(
            desk.respond(store, db, service.home, owner, chat, (name, arg), mid, now, int(now * 1000))
        )

    if op in ("暂停参考","恢复参考"):
        rows, _ = knowledge.catalog(service.home, owner)
        entry = next((r for r in rows if r["id"] == body.get("key")), None)
        if not entry or knowledge.version(entry) != body.get("version"):
            raise ValueError("知识版本已变化，请刷新后核对。")
        params = (owner, chat, entry["id"], body["version"])
        if op == "暂停参考":
            db.execute("INSERT OR IGNORE INTO km_pause VALUES(?,?,?,?,?)", params + (now,))
        else:
            db.execute("DELETE FROM km_pause WHERE owner=? AND chat=? AND item=? AND version=?", params)
        return reply("已" + op + "，仅对这条知识的当前版本生效。")
    if op == "forgetDiscovery":
        if (body.get("confirm") != "本人确认" or
                db.execute("DELETE FROM desk_source WHERE scope=? AND binding=?", (scope,body.get("source"))).rowcount != 1):
            raise ValueError("来源已变化，请刷新核对。")
        return reply("已停止自动查证，已交付的个人记录保留。")
    if op == "forgetDataset":
        if (body.get("confirm") != "本人确认" or
                db.execute("DELETE FROM desk_dataset WHERE scope=? AND id=?",
                           (scope,body.get("source"))).rowcount != 1):
            raise ValueError("没有移除任何授权，请刷新核对。")
        return reply("已移除这份授权汇总，已交付结果保留。")
    if op in ("new", "withExcerpt"):
        no = desk_flow.dispatch(service, db, scope, chat, mid, val, now)
        if op == "withExcerpt":
            from . import places
            places.attach(db, scope, service.home, store.task_by_card_no(no)["id"], body)
        return reply("已排队，仅在本机工作台交付。", "T%d" % no)
    if op == "follow":
        return reply(desk_flow.follow(db, scope, mid, now, val, body.get("when", "")))
    if op == "method":
        return command("记经验", val)
    item = resolve(service, body, now)
    key = item["key"]
    no = int(key[1:])
    if op in routing.ACTIONS.values():
        return reply(routing.decide(service, item, op, val, mid, now), key)
    if op in ("grantDiscovery", "resumeDiscovery"):
        if not item.get("discovery"):
            raise ValueError("请重新核对本人任务和来源。")
        discovery.accept(service,db,scope,item,store.task_by_card_no(no),body,owner,now)
        return reply("已授权同产品核查 30 天，可在设置中撤销。" if op=="grantDiscovery"
                     else "已回到原任务重新核对，本轮仅在工作台交付。",key)
    if op == "resume":
        if key[0] != "T" or not item.get("input") or not item["context"]:
            raise ValueError("只能继续本工作台中属于本人的受阻任务。")
        task = store.task_by_card_no(no)
        desk_inputs.commit(service,db,scope,item,task,body,now)
        return reply("已补到原任务，下一轮已排队。", key)
    if key[0] == "T" and op in ("handled", "reopen"):
        task = store.task_by_card_no(no)["id"]
        if op == "handled" and item["group"] < 2:
            db.execute("INSERT OR REPLACE INTO desk_handled VALUES(?,?,?,?)",
                       (scope, task, item["revision"], now))
            db.execute("""UPDATE desk_follow SET closed=? WHERE scope=? AND closed IS NULL
                          AND id IN (SELECT follow FROM desk_due WHERE task_id=? AND notify=0)""",
                       (now, desk_flow.private_scope(scope), task))
            return reply("已收起本轮提醒，原任务状态不变，可随时恢复跟进。")
        if op == "reopen" and item["handled"]:
            db.execute("DELETE FROM desk_handled WHERE scope=? AND task=?", (scope, task))
            return reply("已恢复跟进。需要定时复查时请重新设置提醒。", key)
        raise ValueError("这件事的状态已变化，请刷新后核对。")
    if item.get("handled") and op not in ("alias", "note"):
        raise ValueError("已归档，请先恢复跟进。")
    if key[0] == "T" and op in ("watch", "alias", "note"):
        task = store.task_by_card_no(no)["id"]
        if op == "watch":
            if not item["canWatch"]:
                raise ValueError("当前任务无需提醒，请核对状态。")
            if item.get("watch"):
                notice = "提醒已到期，原定 " if item["watch"]["due"] else "已安排在 "
                return reply(notice + item["watch"]["time"] + "。请打开已有提醒调整。")
            return reply(desk_flow.follow(db, desk_flow.private_scope(scope), mid, now, val or item["alias"] or item["title"][:110],
                                           body.get("when", ""), task=task))
        if len(val) > (60 if op == "alias" else 600):
            raise ValueError("私人名称限 60 字，备注限 600 字。")
        db.execute("""INSERT OR REPLACE INTO desk_personal VALUES(?,?,?,?,?)""",
                   (scope, task, val if op == "alias" else item["alias"],
                    val if op == "note" else item["note"], now))
        return reply("已更新，仅保存在本机个人工作台。")
    if op == "assist" and item.get("context") is False and item["group"] != 3:
        if db.execute("""SELECT 1 FROM desk_local d JOIN tasks t ON t.id=d.task_id
                WHERE d.parent=? AND d.scope=? AND t.card=? AND t.state IN ('open','running','blocked')""",
                (store.task_by_card_no(no)["id"], scope, val)).fetchone():
            raise ValueError("相同要求已有本人任务，请先核对进展。")
        child = desk_flow.dispatch(service, db, scope, chat, mid, val, now,
                                   linked_id=store.task_by_card_no(no)["id"])
        return reply("已建立本人任务，结果只在工作台交付。原群任务保持不变。", "T%d" % child)
    if not item.get("context", True):
        raise ValueError("可查询进度、提醒自己、记备注或起草回复。修改、审批和发送请回原会话。")
    if item.get("private"):
        scope = desk_flow.private_scope(scope)
        if op == "talk":
            plan = desk_language.classify(val)
            if plan and plan[0] == "完成跟进":
                return {"proposal": "完成跟进", "text": ""}
            raise ValueError("请选择更新进展、调整时间或办结本人提醒。")
        if op in ("更新跟进", "完成跟进"):
            return reply(desk._tracking(db, scope, op, key + " " + val, mid, now,
                                        datetime.date.fromtimestamp(now)))
    if op == "talk" and key[0] in "TF":
        plan = desk_language.classify(val)
        if not plan:
            if (
                key[0] == "T"
                and item.get("topic")
                and re.fullmatch(
                    r"按.{1,100}[，, ]+(?:以后|下次)也?(?:这么算|这么做|这样做|按这个来)[。！]?", val
                )
            ):
                return {"proposal": "method", "text": item["topic"] + "｜" + re.split("[，, ]", val)[0]}
            if key[0] == "T" and re.search(
                r"加一|加上|补充|补上|重做|改成|换成|重写|调整|加入|增加|修改|重新|再做|再算|再核|再查|放进|整理成",
                val,
            ):
                return {"proposal": "resume" if item.get("input") else "revise", "text": val}
            return reply("没能确定操作，没有改动。可以选择上面的动作，或在飞书里继续提问。")
        if (
            (plan[0] in ("验收", "退回", "进展", "提炼") and key[0] != "T")
            or (plan[0] == "完成跟进" and key[0] != "F")
            or plan[0] in ("采用", "仅本次")
        ):
            raise ValueError("动作与当前记录不一致，请重新选择。")
        return reply(
            desk_language.execute(
                store,
                db,
                service.home,
                owner,
                chat,
                plan,
                mid,
                now,
                selected=[no, item.get("attempt", item["updated"])],
                web=True,
            )
        )
    if key[0] == "T":
        if op in ("验收", "退回", "办结退回", "沉淀"):
            return command(op, str(no) + " " + val)
        if op in ("采用", "不适用"):
            task = store.task_by_card_no(no)
            ref = next((r for r in item["supplied"] if r["key"] == body.get("material")), None)
            if (not ref or not ref["active"] or task["state"] != "done" or
                    not (item["accepted"] or item["canReview"] or item["returned"])):
                raise ValueError("请在交付后核对本轮仍有效的资料。")
            if len(val)>200 or (op=="不适用" and not val):
                raise ValueError("请简述适用限制，限 200 字。")
            db.execute("""INSERT OR REPLACE INTO km_feedback VALUES(?,?,?,?,?,?,?)""",
                       (task["id"], task["attempts"], ref["key"], ref["version"], op, val, now))
            return reply("已记录本次判断。原知识与共享范围未改变。")
        if op in ("跟踪效果", "效果已核实", "继续验证"):
            if not item["accepted"] or not 1 <= len(val) <= 400:
                raise ValueError("仅适用于已验收的交付。请说明目标或复验依据，限 400 字。")
            task = store.task_by_card_no(no)
            prior = item["effect"]
            if op == "跟踪效果" and prior or op != "跟踪效果" and not prior:
                raise ValueError("复验状态已变化，请刷新。")
            db.execute("""INSERT OR REPLACE INTO desk_effect VALUES(?,?,?,?,?,?,?)""",
                       (task["id"], task["attempts"], scope, "verified" if op=="效果已核实" else "pending",
                        prior["objective"] if prior else val, val if prior else "", now))
            if op == "效果已核实":
                from . import learning
                if learning.capture_allowed(prior["objective"], val, task["title"], task.get("card")):
                    learning.propose(db, scope, "effect", learning.methods(prior["objective"]+" "+val),
                                     now, card=no, attempt=task["attempts"])
            return reply("已记录本人复验结论。" if op=="效果已核实" else "效果待验证，保留在收件箱。")
        if op == "revise":
            if item.get("input") and item["input"]["kind"] != "limit":
                raise ValueError("这件事还在等待补充，请在原任务上选择「补资料并继续」。")
            original = store.task_by_card_no(no)
            child = desk_flow.dispatch(service, db, scope, chat, mid, val, now, original)
            return reply("已新建关联任务。原件保留，本次仅在工作台交付。", "T%d" % child)
    if key[0] == "F" and item["group"] != 2:
        if op in ("更新跟进", "完成跟进"):
            return command(op, key + " " + val)
        if op == "postpone":
            fire = desk_flow.parse_due(body["when"], now)
            db.execute(
                "UPDATE desk_follow SET due=? WHERE scope=? AND id=?",
                (datetime.date.fromtimestamp(fire).isoformat(), scope, no),
            )
            db.execute(
                """INSERT INTO desk_due(follow,fire,notify) VALUES(?,?,0)
                 ON CONFLICT(follow) DO UPDATE SET fire=excluded.fire,fired=NULL""",
                (no, fire),
            )
            return reply("已调整到 " + desk_flow.stamp(fire))
    if key[0] == "S" and op in ("save", "ignore"):
        db.execute("UPDATE desk_tip SET handled=? WHERE id=? AND scope=?", (now, no, scope))
        if op == "ignore":
            return reply("已忽略。")
        r = db.execute("SELECT * FROM desk_tip WHERE id=?", (no,)).fetchone()
        result = experience.draft(db, scope, mid, now, val, card=r["card"], attempt=r["attempt"])
        if not result.startswith("草稿"):
            raise ValueError(result)
        return reply(result)
    if key[0] == "E":
        if op == "confirmKM":
            if item["state"] != "draft":
                raise ValueError("请重新核对当前版本。")
            command("确认经验", key)
            return reply(desk_flow.queue_method(db, scope, no, service.home, now))
        if op == "km":
            return reply(desk_flow.queue_method(db, scope, no, service.home, now))
        if op in ("确认经验", "停用经验", "纠正经验", "经验反馈"):
            return command(op, key + " " + val)
    raise ValueError("当前记录不支持此操作。")
