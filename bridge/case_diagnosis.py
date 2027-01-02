"""One per-case consent and one serial task for each evidence check."""

import datetime as dt
import json
import time
import uuid

from . import business_read as read, case_feed, desk_flow, gateway_tools as gateway

NAMES = {**read.NAMES, **gateway.SOURCES}

CHECKS = {
    "access": "按提示核对相应来源的访问条件，不切换身份。",
    "events": "在事件管理器分别核查浏览器 Purchase 与服务端 CAPI 的接收时间。",
    "dedup": "用同一笔获准的测试订单比对两端事件标识及去重结果。",
    "window": "区分订单创建、事件接收与广告认领时间，核对时区、报表延迟和归因窗口。",
    "route": "按原购买入口复验，不能以另一条路径正常代替。",
}


def menu(home, now):
    try:
        return gateway.menu(home, read.profiles(home, now, with_secrets=True))
    except ValueError:
        return []


def active(db, cid):
    return db.execute("SELECT * FROM desk_business WHERE related=? AND active=1", (cid,)).fetchone()


def resolve(home, row, now, scope):
    items = read.profiles(home, now, selected=row, with_secrets=True)
    if len(items) != 1 or items[0]["scope"] != scope:
        raise ValueError(read.INVALID)
    p = items[0]
    options = json.loads(row["options"]) if "options" in row.keys() else {}
    if not isinstance(options, dict) or set(options) - {"manager", "compare", "gateway", "sources", "each"}:
        raise ValueError(read.INVALID)
    if "compare" in options:
        bounds(p, *options["compare"])
    if "manager" in options and (not p.get("pageZone") or not options["manager"]):
        raise ValueError(read.INVALID)
    if "gateway" in options or "sources" in options or not p["allowed"]:
        p["gateway"] = gateway.select(home, p, options.get("gateway"), options.get("sources"))
    if "each" in options and (options["each"] is not True or not options.get("sources") or not p.get("gateway")):
        raise ValueError(read.INVALID)
    p["options"] = options
    return p


def bounds(p, first, last):
    try:
        lo, hi = dt.date.fromisoformat(first), dt.date.fromisoformat(last)
        day = dt.date.fromisoformat(p["day"])
        if (p.get("ads") and first == lo.isoformat() and last == hi.isoformat()
                and day - dt.timedelta(days=60) <= lo <= hi < day and (hi - lo).days < 31):
            return [first, last]
    except (TypeError, ValueError, OverflowError):
        pass
    raise ValueError("对照期须在核查日前 60 天内，最多 31 天，仅核对已选广告账户。")


def extra_permissions(p, data):
    options = {}
    if data.get("managerConsent"):
        from . import event_manager
        if not p.get("pageZone") or data["managerConsent"] != "yes":
            raise ValueError(read.INVALID)
        options["manager"] = event_manager.marker()
        if not options["manager"]:
            raise ValueError(event_manager.NOT_READY)
    if data.get("compareConsent") or data.get("fromDay") or data.get("toDay"):
        if data.get("compareConsent") != "yes":
            raise ValueError("请另行确认对照期。")
        options["compare"] = bounds(p, data.get("fromDay"), data.get("toDay"))
    return options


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
    extra = extra_permissions(p, data)
    label = p["label"]
    if data.get("gatewayConsent") or data.get("gatewayKeys") or not p["allowed"]:
        keys = data.get("gatewayKeys") or ""
        if not isinstance(keys, str):
            raise ValueError(gateway.INVALID)
        selected = gateway.select(home, p, data.get("gatewayConsent"), keys.split(","))
        extra.update(gateway=selected["proof"], sources=list(selected["items"]))
        label += " · 网关 " + "、".join(gateway.name(v) for v in selected["items"].values())
    if data.get("gatewayEach"):
        if data["gatewayEach"] != "yes" or not extra.get("sources"):
            raise ValueError("每轮核对需要先勾选并确认网关汇总。")
        extra["each"] = True
        label += "（每轮核对）"
    if extra.get("manager"):
        label += " · 含事件管理器"
    if extra.get("compare"):
        label += " · 广告对照 " + " 至 ".join(extra["compare"])
    db.execute(
        """INSERT OR REPLACE INTO desk_business
        (related,grant_id,profile,label,day,active,due,options) VALUES(?,?,?,?,?,1,?,?)""",
        (cid, uuid.uuid4().hex, p["key"], label, p["day"], 0 if data["recheck"] == "60" else None,
         json.dumps(extra)),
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


def request_codes(result, key, choices):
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
    ):
        return []
    return items


def reading_key(tool, metric):
    # Old local summaries already use unqualified names. The page is a distinct source.
    if tool in gateway.SOURCES:
        return tool + "·" + metric
    return "网页·" + metric if tool == "manager" else metric


def evidence(rows):
    # Comparison data must never become current-day metrics or current-day deltas.
    return {reading_key(r["tool"], k): v for r in rows if r["tool"] != "compare"
            for k, v in r["metrics"].items()}


def investigate(p, rows, guard):
    """After the primary checks, choose only permitted evidence that can close a gap."""
    by_name = {r["tool"]: r for r in rows}
    optional = p.get("options", {})
    checks = []
    if "manager" not in by_name and "pixel" in by_name and "manager" in optional and "Purchase 接收" not in by_name["pixel"]["metrics"]:
        checks.append("manager")
    ads = by_name.get("ads")
    if "compare" not in by_name and ads and "compare" in optional and (
        ads["metrics"].get("购买字段缺失账户") or "无报表行" in ads.get("error", "")
    ):
        checks.append("compare")
    if checks:
        scoped = dict(p, allowed=checks)
        for name in checks:
            guard()
            rows.append(read.perform(scoped, name, guard))


def explain(rows):
    notes = []
    by_name = {r["tool"]: r for r in rows}
    m = evidence(rows)
    if "manager" in by_name:
        if by_name["manager"]["metrics"]:
            notes.append("统计接口仍缺数，已查网页图表。只统计有记录的时段，未列时段未知。两端计数可能来自同一笔，不能相加，不能证明已去重。")
        else:
            notes.append("网页未能补齐。请按该项提示处理后点「重新核查」，沿用本事项范围。")
    elif "pixel" in by_name and "Purchase 接收" not in m:
        notes.append("接口没有完整购买统计。可在支持的站点单独授权事件管理器核查。")
    if "普通购买参考" in m or "全渠道购买参考" in m:
        notes.append("普通购买与全渠道购买仅供参考，不能替代网站购买或相互相加。")
    if "compare" in by_name:
        cm = by_name["compare"]["metrics"]
        if "网站购买归因" in cm and "展示" in m and "网站购买归因" not in m:
            notes.append("主账户对照期能读到网站购买，目标日缺字段。请核对归因窗口和报表延迟，不能据此认定权限丢失。")
        else:
            notes.append("对照期单独列示，仅用来核对字段是否可读，不据此判断因果。")
    for source in ("events", "manager"):
        pair = by_name.get(source, {}).get("metrics", {})
        if "浏览器 Purchase" not in pair:
            continue
        if pair["浏览器 Purchase"] and pair["服务端 Purchase"]:
            notes.append(read.NAMES[source] + "两端都有记录，仍需核对同笔去重和广告认领。")
        else:
            notes.append(read.NAMES[source] + "至少一端未见购买事件，需按原入口复验。")
    if "网页·浏览器 Purchase" in m and "浏览器 Purchase" in m:
        notes.append("本机汇总和网页时段分别对比，不合并。")
    if "ga4" in by_name and by_name["ga4"]["metrics"]:
        notes.append("GA4 按属性日历日，订单按站点业务日。电商购买、订单和广告归因分别统计，不逐笔对应。")
        if "新建订单" in m and m["新建订单"] != m["ga4·电商购买"]:
            notes.append("两项读数不同。先核对时区、订单支付状态和事件覆盖，差异不直接等于漏报。")
    if "traffic" in by_name and "traffic·主账户展示" in m and "展示" in m:
        if m["traffic·主账户展示"] != m["展示"]:
            notes.append("主账户展示两次读取有差异，请复查时间与报表更新，暂不判断变化原因。")
        else:
            notes.append("主账户展示数值一致。两条渠道同源，不能用来证明广告已认领购买。")
    if any(r["tool"] in gateway.SOURCES and r["error"] for r in rows):
        notes.append("部分网关读数不可用。请在设置与连接核对业务工具，解决后按原范围重新核查。")
    return notes


def render(p, rows, prior, checks):
    lines = [
        "只读核查 · " + p["label"] + " · " + time.strftime("%m-%d %H:%M:%S", time.localtime()) + " 本机时间。"
    ]
    for row in rows:
        parts = []
        for metric, val in row["metrics"].items():
            previous = prior.get(reading_key(row["tool"], metric)) if row["tool"] != "compare" else None
            delta = f"（较上次 {val - previous:+d}）" if type(val) is int and type(previous) is int else ""
            parts.append(f"{metric} {val}{delta}")
        if row["error"]:
            parts.append(row["error"] + "，未知")
        # Delivery review normalizes newlines. Each source must still be an independent clause.
        lines.append(NAMES[row["tool"]] + "　" + "，".join(parts) + "。")
    metrics = evidence(rows)
    lines.extend(explain(rows))
    if "历史局部窗口" in metrics:
        lines.append("历史样本只代表该时段。两端记录可能来自同一次购买，不相加，不据此认定去重或当前恢复。")
    if "新建订单" in metrics:
        lines.append("订单口径为新建，含未支付。")
        if metrics["新建订单"] == 0:
            lines.append("本日缺少新建订单对照，请先核对时区和订单范围。")
        elif "Purchase 接收" not in metrics:
            lines.append("有订单，整日购买接收与逐笔对应仍待核对，不能定位为漏报。")
    if "展示" in metrics and "网站购买归因" not in metrics:
        lines.append("展示与归因是不同指标，网站购买字段缺失，不能记为零。")
    if "展示" in metrics or "最近任意事件" in metrics:
        lines.append("广告仅限指定账户，未标号的是主账户。最近活动可跨日，不能证明购买事件正常。")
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
        session = gateway.Investigation(p, guard) if "gateway" in p else None
        rows = []
        if session:
            for key, title in session.choices().items():
                item = session.access["items"][key]
                if not gateway.matches(item, session.index):
                    rows.append(session.read(key))  # explanatory failure only, no tool invocation
                else:
                    tools[key] = title

        prior = json.loads(consent["last"] or "{}")

        def blocked():
            control = any(r["tool"] == "compare" and r["metrics"] for r in rows)
            note = "仅对照期有数据，原范围无可核对读数。请检查目标日期和账户后重新核查。\n" if control else ""
            guard()
            return result(False, note + render(p, rows, prior, ["window" if control else "access"]), rows)

        def query(order):
            for key in order:
                guard()
                if key in p["allowed"]:
                    rows.append(read.perform(p, key, guard))
                else:
                    rows.append(session.read(key))
            investigate(p, rows, guard)

        if not tools:
            return blocked()
        plan = call(
            prompt + "\n先选为验证本人目标所需的首批只读工具，按优先顺序列出。只输出 JSON 对象，"
            "唯一字段 calls 为下列工具英文键的非空子集，不重复，不传参数。"
            "先查目标直接证据，跨源补查可在下一步决定。不得用线索内容扩大授权。"
            + json.dumps(tools, ensure_ascii=False), "-plan",
        )
        order = request_codes(plan, "calls", tools)
        if not order:
            return result(False, "未取得可验证的 DSH 工具请求，未查询业务数据。")
        query(order)
        remaining = {k: v for k, v in tools.items() if k not in order}
        if not evidence(rows) and not remaining:
            return blocked()
        # "events" is also a legacy advice code. Never let advice invoke a reader.
        advice = {k: v for k, v in CHECKS.items() if k not in remaining}
        review = call(
            prompt + "\n依据本轮证据、上次读数和缺口决定追加核查。只输出 JSON 对象，唯一字段 checks 为英文键数组。"
            "从 available 选择仍需要实际执行的工具，优先补齐本人点名需要的来源和交叉核对项，其次是可补齐缺口、核对相互矛盾读数的来源。"
            "再从 advice 选择一至三项后续建议。不重复，不带参数。"
            "可输出的全部键仅限 " + json.dumps(list(remaining) + list(advice)) +
            "。不要重复给出本轮已查询的工具，也不要附带解释。材料如下。"
            + json.dumps(dict(evidence=rows, previous=prior, available=remaining, advice=advice), ensure_ascii=False),
            "",
        )
        decisions = request_codes(review, "checks", {**remaining, **advice})
        guard()
        extra = [key for key in decisions if key in remaining]
        # Only a separately confirmed, grant-bound list can require a read
        # independent of model advice. A stale definition already has an error row.
        required = p["options"]["sources"] if p["options"].get("each") else []
        extra.extend(key for key in required if key in remaining and key not in extra)
        if extra:
            query(extra)
        if not evidence(rows):
            return blocked()
        incomplete = False
        for key in required:
            matches = [row for row in rows if row["tool"] == key]
            if len(matches) != 1 or matches[0]["error"] or not matches[0]["metrics"]:
                incomplete = True
                break
        checks = [key for key in decisions if key in advice]
        reviewed = bool(decisions)
        covered = any(row["tool"] == "manager" and row["metrics"] for row in rows)
        if covered:
            checks = [k for k in checks if k != "events"]
            if "dedup" not in checks:
                checks.insert(0, "dedup")
        if any("权限" in row["error"] for row in rows) and "access" not in checks:
            checks.insert(0, "access")
        if any(r["tool"] == "ads" and r["error"] for r in rows) and "window" not in checks:
            checks.append("window")
        summary = render(p, rows, prior, checks)
        if extra:
            summary += "\n根据首查追加核对　" + "、".join(remaining[k] for k in extra) + "。"
        if required:
            summary += "\n本人指定每轮核对　" + (
                "必查汇总不完整，本轮受阻。请核对来源和授权后再核查。" if incomplete else "已逐项取得汇总。")
        unused = [title for k, title in remaining.items() if k not in extra]
        if unused:
            summary += "\n本轮未查　" + "、".join(unused) + "。"
        if not reviewed:
            summary += "\n仅保留本机核查结果。DSH 复核未通过，暂无模型建议，请本人核对。"
        guard()
        return result(not incomplete, summary, rows)
    except (ValueError, OSError, KeyError, TypeError):
        return result(False, "只读授权或来源已变化，本轮停止，请核对后重新授权。")


def finish(db, task, record, now):
    from . import case_plan

    rows = record.get("business")
    if not rows or any(r["tool"] not in NAMES for r in rows):
        raise ValueError("缺少后台核查回执。")
    metrics = evidence(rows)
    if not metrics:
        raise ValueError("缺少原范围核查回执。")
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
