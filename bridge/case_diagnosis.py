"""One per-case consent and one serial task for each evidence check."""

import json
import time
import uuid

from . import business_read as read, case_feed, desk_flow

CHECKS = {
    "access": "核对事件统计权限或补充获准的事件汇总，不切换身份。",
    "events": "在事件管理器分别核查浏览器 Purchase 与服务端 CAPI 的接收时间。",
    "dedup": "用同一笔获准的测试订单比对两端事件标识及去重结果。",
    "window": "区分订单创建、事件接收与广告认领时间，核对时区、报表延迟和归因窗口。",
    "route": "按原购买入口复验，不能以另一条路径正常代替。",
}


def menu(home, now):
    try:
        return read.profiles(home, now)
    except ValueError:
        return []


def active(db, cid):
    return db.execute("SELECT * FROM desk_business WHERE related=? AND active=1", (cid,)).fetchone()


def resolve(home, row, now, scope):
    items = read.profiles(home, now, selected=row, with_secrets=True)
    if len(items) != 1 or items[0]["scope"] != scope:
        raise ValueError(read.INVALID)
    return items[0]


def status(db, c, now, home, at_limit):
    row = db.execute("SELECT * FROM desk_business WHERE related=?", (c["id"],)).fetchone()
    if not row:
        return None
    enabled = bool(row["active"] and c["state"] == "active" and c["expires"] > now)
    note = "未开启新的后台读取"
    available = enabled
    if enabled and at_limit:
        available = False
        note = "已达轮次上限，不再安排新的后台核查。请查看最后一轮任务卡。"
    elif enabled:
        note = "收到关联新线索时继续核查"
        if row["due"] is not None:
            note = "首轮核查后安排一次复验" if not row["due"] else "计划复验 " + desk_flow.stamp(row["due"])
        if home:
            try:
                resolve(home, row, now, c["scope"])
            except ValueError:
                available = False
                note = "暂不能读取，请核对接收、执行权限和来源。来源变化时请先撤销再授权。"
    return dict(label=row["label"], active=enabled, available=available, next=note, evidence=row["evidence"])


def enable(db, home, c, data, now):
    from . import case_plan

    if (
        data.get("readConsent") != "yes"
        or data.get("confirm") != "yes"
        or data.get("recheck") not in ("0", "60")
        or not data.get("readProfile")
    ):
        raise ValueError("请选择业务范围并另行确认后台只读核查。")
    cid = c["id"]
    auto = case_plan.grant(db, cid)
    if not auto or active(db, cid) or auto["rounds"] >= case_plan.LIMIT:
        raise ValueError("已有授权或无可用轮次，请核对原事项。")
    options = [
        p
        for p in read.profiles(home, now, with_secrets=True)
        if p["key"] == data["readProfile"] and p["scope"] == c["scope"]
    ]
    if len(options) != 1:
        raise ValueError(read.INVALID)
    p = options[0]
    db.execute(
        """INSERT OR REPLACE INTO desk_business
        (related,grant_id,profile,label,day,active,due) VALUES(?,?,?,?,?,1,?)""",
        (cid, uuid.uuid4().hex, p["key"], p["label"], p["day"], 0 if data["recheck"] == "60" else None),
    )
    db.execute("""UPDATE desk_case_auto SET pending=1,reason='',retry_after=0 WHERE related=?""", (cid,))


def revoke(db, cid):
    if not db.execute(
        "UPDATE desk_business SET active=0,due=NULL WHERE related=? AND active=1", (cid,)
    ).rowcount:
        raise ValueError(case_feed.STALE)
    db.execute(
        """UPDATE desk_case_auto SET pending=0,requested=NULL,launched=NULL,signals='',focus=NULL,
               reason='已撤销后台读取，后续仅分析新线索' WHERE related=?""",
        (cid,),
    )
    db.execute("UPDATE desk_case SET revision=revision+1 WHERE id=?", (cid,))
    return dict(message="已停止新的后台请求，已发出的请求无法撤回。")


def wake(service, ctx, now):
    from . import case_plan

    # A due time and simultaneous messages consume one slot. A queued job never creates a second reader.
    query = """SELECT b.related FROM desk_business b JOIN desk_case c ON c.id=b.related
        JOIN desk_case_auto a ON a.related=b.related WHERE b.active=1 AND b.due>0 AND b.due<=?
        AND c.state='active' AND c.scope=? AND c.expires>? AND a.rounds<? AND a.pending=0
        AND NOT EXISTS (SELECT 1 FROM desk_case_work w JOIN tasks t ON t.id=w.task
                        WHERE w.related=b.related AND t.state IN ('open','running'))"""
    args = (now, ctx[2], now, case_plan.LIMIT)
    if not service.store.connection.execute(query, args).fetchone():
        return
    with service.store._transaction() as db:
        for row in db.execute(query, args).fetchall():
            db.execute("UPDATE desk_case_auto SET pending=1 WHERE related=?", (row[0],))
            db.execute("UPDATE desk_case SET revision=revision+1 WHERE id=?", (row[0],))
            db.execute("UPDATE desk_business SET due=NULL WHERE related=?", (row[0],))


def check_source(db, home, c, now):
    row = active(db, c["id"])
    if row:
        resolve(home, row, now, c["scope"])


def check_task(db, home, task, packet, now):
    gid = json.loads(packet).get("grant")
    if not gid:
        return None
    row = db.execute(
        """SELECT b.*,l.scope FROM desk_case_work w JOIN desk_business b ON b.related=w.related
                        JOIN desk_local l ON l.task_id=w.task WHERE w.task=? AND b.active=1 AND b.grant_id=?""",
        (task["id"], gid),
    ).fetchone()
    if not row:
        raise ValueError(read.INVALID)
    return row, resolve(home, row, now, row["scope"])


def request_codes(result, key, choices, all_required=False):
    if not result.ok or result.artifacts or result.handoff or not isinstance(result.text, str):
        return []
    text = result.text.strip()
    if text.startswith("```json") and text.endswith("```"):
        text = text[7:-3].strip()
    try:

        def unique(pairs):
            if len(pairs) != 1:
                raise ValueError
            return dict(pairs)

        obj = json.loads(text, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        return []
    if not isinstance(obj, dict) or list(obj) != [key]:
        return []
    items = obj[key]
    if (
        not isinstance(items, list)
        or not all(isinstance(i, str) and i in choices for i in items)
        or len(set(items)) != len(items)
        or (all_required and set(items) != set(choices))
    ):
        return []
    return items


def render(p, rows, prior, checks):
    lines = [
        "只读核查 · " + p["label"] + " · " + time.strftime("%m-%d %H:%M:%S", time.localtime()) + " 本机时间"
    ]
    for row in rows:
        parts = []
        for metric, val in row["metrics"].items():
            previous = prior.get(metric)
            delta = f"（较上次 {val - previous:+d}）" if type(val) is int and type(previous) is int else ""
            parts.append(f"{metric} {val}{delta}")
        if row["error"]:
            parts.append(row["error"] + "，未知")
        lines.append(read.NAMES[row["tool"]] + "　" + "，".join(parts))
    metrics = {k: v for row in rows for k, v in row["metrics"].items()}
    if "历史局部窗口" in metrics:
        lines.append("历史样本只代表该时段。两端记录可能来自同一次购买，不相加，不据此认定去重或当前恢复。")
    if "新建订单" in metrics:
        lines.append("订单口径为新建，含未支付。")
        if metrics["新建订单"] == 0:
            lines.append("本日缺少新建订单对照，请先核对时区和订单范围。")
        elif "Purchase 接收" not in metrics:
            lines.append("有订单，但缺少整日购买事件统计，不能定位为漏报。")
    if "浏览器 Purchase" in metrics and not all(metrics[x] for x in ("浏览器 Purchase", "服务端 Purchase")):
        lines.append("至少一端未见购买事件，请分别复验浏览器触发与服务端回传。")
    if "展示" in metrics and "网站购买归因" not in metrics:
        lines.append("展示与归因是不同指标，网站购买字段缺失，不能记为零。")
    lines.append("广告仅限指定账户。最近活动可跨日，不能证明购买事件正常。")
    if checks:
        lines.append("下一步　" + " ".join(CHECKS[c] for c in checks))
    return "\n".join(lines)


def run(worker, workbench, task, packet, prompt):
    from . import case_plan
    from .workbench import WorkResult

    start = time.monotonic()
    db = worker.store.connection
    stop = worker._work_stop

    def guard():
        if stop.is_set() or getattr(worker._lease, "lost", False):
            raise ValueError(read.INVALID)
        case_plan.authorized(db, worker.home, task, worker.now())

    def call(words, suffix):
        guard()
        return workbench.run(
            words, task_id=task["id"] + suffix, requirement="核查业务汇总", stop=stop, needs=()
        )

    def result(ok, text, evidence=None):
        return WorkResult(
            ok=ok,
            kind="done" if ok else "tool_unverified",
            text=text,
            session_id="",
            duration_seconds=time.monotonic() - start,
            output_bytes=len(text.encode()),
        ), evidence

    try:
        guard()
        consent, p = check_task(db, worker.home, task, packet, worker.now())
        tools = {name: read.NAMES[name] for name in p["allowed"]}
        plan = call(
            prompt + "\n按目标决定只读工具的先后顺序，由本机代理执行。只输出一个 JSON 对象，"
            "唯一字段 calls 是下列所有英文工具名组成的数组，每项恰好一次。不要命令、参数或解释。"
            + json.dumps(tools, ensure_ascii=False),
            "-plan",
        )
        order = request_codes(plan, "calls", tools, True)
        if not order:
            return result(False, "未取得可验证的 DSH 工具请求，未查询后台。")
        rows = [read.perform(p, name, guard) for name in order]
        prior = json.loads(consent["last"] or "{}")
        if not any(r["metrics"] for r in rows):
            return result(False, render(p, rows, prior, ["access"]))
        review = call(
            prompt + "\n只根据本轮可核对的汇总、此前读数和未知项选择最有用的后续诊断步骤。"
            "只输出 JSON 对象，唯一字段 checks 为下列英文选项中的两到三项，按优先顺序。"
            + json.dumps(dict(evidence=rows, previous=prior, options=CHECKS), ensure_ascii=False),
            "",
        )
        checks = request_codes(review, "checks", CHECKS)
        guard()
        reviewed = bool(checks)
        if any("权限" in row["error"] for row in rows) and "access" not in checks:
            checks.insert(0, "access")
        if any(r["tool"] == "ads" and r["error"] for r in rows) and "window" not in checks:
            checks.append("window")
        summary = render(p, rows, prior, checks)
        if not reviewed:
            summary += "\n仅保留本机核查结果。DSH 复核未通过，暂无模型建议，请本人核对。"
        guard()
        return result(True, summary, rows)
    except (ValueError, OSError, KeyError, TypeError):
        return result(False, "只读授权或来源已变化，本轮停止，请核对后重新授权。")


def finish(db, task, record, now):
    from . import case_plan

    rows = record.get("business")
    if not rows or any(r["tool"] not in read.NAMES for r in rows):
        raise ValueError("缺少后台核查回执。")
    metrics = {k: v for r in rows for k, v in r["metrics"].items()}
    # Dispatch consumes an already due timer. A still armed timer must move even
    # when a slow read started before the deadline and finished after it.
    db.execute(
        """UPDATE desk_business SET evidence=?,last=?,due=CASE
                WHEN (SELECT rounds FROM desk_case_auto WHERE related=desk_business.related)>=?
                OR (SELECT expires FROM desk_case WHERE id=desk_business.related)<=? THEN NULL
                WHEN due IS NOT NULL THEN ? ELSE NULL END
                WHERE active=1 AND related=(SELECT related FROM desk_case_work WHERE task=?)""",
        (record["answer"], json.dumps(metrics), case_plan.LIMIT, now + 3600, now + 3600, task["id"]),
    )
