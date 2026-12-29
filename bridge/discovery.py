"""Owner-controlled lead discovery. No persistent grant from a message, report or method."""
import datetime as dt
import hashlib
import hmac
import json
import re
import secrets
import time

from . import desk_inputs, desk_origin, experience, hold, km, lead_sources, personal, signup
from .identity.factory import build_identity, can_read_owner_sources

_PROOF = secrets.token_bytes(32)
LIFETIME = 30*86400


def grants(db, scope):
    return [dict(product=r["product"], key=r["binding"], revision=r["revision"],
                 card="T%d" % r["card_no"], expires=r["expires"])
            for r in db.execute("""SELECT s.*,c.card_no FROM desk_source s JOIN cards c ON c.task_id=s.anchor
                                 WHERE scope=? ORDER BY granted DESC""", (scope,))]


def path(db, task, scope, product):
    """Return a verified structural origin, never search across an inventory of chats."""
    grant = db.execute("SELECT * FROM desk_source WHERE scope=? AND product=?", (scope, product)).fetchone()
    current = task["id"]
    for _ in range(12):
        local = db.execute("SELECT scope,parent FROM desk_local WHERE task_id=?", (current,)).fetchone()
        if not local:
            break
        if local["scope"] != scope:
            return None
        if not local["parent"]:
            current = grant["anchor"] if grant and grant["expires"] > time.time() else None
            break
        current = local["parent"]
    else:
        return None
    row = db.execute("""SELECT t.id,t.chat_id,t.origin_mid,t.title,t.card,t.attempts,t.updated_at,
        g.name,i.create_ms,c.card_no FROM tasks t JOIN cards c ON t.id=c.task_id
        JOIN groups g ON t.chat_id=g.chat_id AND g.present=1 AND g.access_ok=1
        JOIN inbox i ON i.id=t.origin_mid AND i.chat_id=t.chat_id
        JOIN task_messages m ON m.message_id=i.id AND m.task_id=t.id
        WHERE t.id=? AND t.state!='cancelled' AND t.chat_id<>?
        AND NOT EXISTS (SELECT 1 FROM desk_local WHERE task_id=t.id)""", (current,json.loads(scope)[1])).fetchone()
    if not row or not re.fullmatch(r"om_[a-zA-Z0-9_-]+", row["origin_mid"] or ""):
        return None
    route = dict(card="T%d" % row["card_no"], anchor=row["id"], origin=desk_origin.binding(dict(row)),
                 grant="", revision="", product=product)
    if grant and grant["anchor"] == current and grant["expires"] > time.time():
        route.update(grant=grant["binding"], revision=grant["revision"])
    return route, dict(row)


def option(db, task, scope, q):
    if not q or not q.get("product") or q.get("metric") in ("站点留资","有效线索"):
        return None
    pair = path(db, task, scope, q["product"])
    if pair:
        route = pair[0]
        return dict(card=route["card"], active=bool(route["grant"]), stamp=desk_inputs.digest(route))


def check(home, store, task, owner, route, stop=None):
    config = personal.config(home)
    if (not owner or config.get("target_open_id") != owner or not personal.allowed(config, "receive")
            or not personal.allowed(config, "execute") or not can_read_owner_sources(config)
            or hold.is_active(home) or (stop and stop.is_set()) or not km.task_scope(home, store, task)):
        raise ValueError("查证已停止，请核对本人账号、接收、执行和暂停设置。")
    live = store.get_task(task["id"])
    scope = experience.scope_key(owner, task["chat_id"])
    pair = path(store.connection, task, scope, route["product"])
    if (not pair or pair[0] != route or not live or live["state"] != task["state"]
            or live["attempts"] != task["attempts"] or live["card"] != task["card"] or live["title"] != task["title"]):
        raise ValueError("原任务或授权已变化，未交付。请刷新重查。")


def method(product, revision):
    return (product+" 广告归因核查",
            "限定来源版本 "+revision[:12]+"，先复核市场账户、日期和投放范围，再核对 conversions 中的 SignUp。"
            "缺字段或回传未结算时暂停，不以通用 lead 或旧数字补齐。实际留资另查表单，修复另验原路径。")


def knowledge(home, store, task, owner, product):
    """No index creation on a read-only preview. Restrict matches to the product and purpose."""
    scope = experience.scope_key(owner, task["chat_id"])
    if not personal.permits(home,"reuse",owner) or re.search("不要参考|不参考|不用经验|不沿用", task.get("card") or task.get("title") or ""):
        return "未启用知识复用。", None, [], False
    rows, issue = km.for_use(home, store, owner, task["chat_id"])
    hits = [r for r in rows if not r.get("paused") and signup.product_match(product,r["text"]+" "+r["name"])
            and re.search("leads?|回传|线索|signup|留资|归因", r["text"]+" "+r["name"], re.I)]
    methods = store.connection.execute("""SELECT m.id,m.body,(SELECT useful FROM desk_feedback
            WHERE method=m.id ORDER BY created DESC,rowid DESC LIMIT 1) AS vote FROM desk_method m
            WHERE m.scope=? AND m.state='active' AND m.topic_key=?""",
            (scope,experience.normalize(method(product,"")[0]))).fetchone()
    caution = bool(issue or any(re.search("停用|废弃|禁用|不再使用|已改为",r["text"]) for r in hits))
    return ("KM 同产品相关知识 %d 条%s。" % (len(hits), "，同步待核对" if issue else ""),
            dict(methods) if methods else None, [(r["id"], km.version(r)) for r in hits], caution)


def selected(q, body):
    q = dict(q)
    site, date = body.get("site",""), body.get("day","")
    if site or date:
        if (q["ambiguous"] or not re.fullmatch("[A-Z]{2}",site)
                or (q["site"] and site != q["site"]) or (q["start"] and (date != q["start"] or date != q["end"]))):
            raise ValueError("站点或日期与原要求冲突，请重新核对。")
        desk_inputs.day(date)
        q.update(site=site,start=date,end=date,metric="广告归因")
    return q


def investigate(home, store, task, owner, q, route, transport, stop=None):
    def guard():
        check(home,store,task,owner,route,stop)
    guard()
    product = q["product"]
    origin = path(store.connection,task,experience.scope_key(owner,task["chat_id"]),product)[1]
    info, personal_method, refs, caution = knowledge(home,store,task,owner,product)
    lines = [info]
    output = dict(ready=False, revision="", sites=[], method=None, refs=refs, prior=personal_method)
    try:
        rev, mapping = lead_sources.collect(transport,owner,origin,product,guard,lines)
    except lead_sources.Unavailable as error:
        guard()
        return dict(output, result="\n".join(lines+[str(error)]))
    guard()
    output.update(revision=rev,sites=list(mapping),usable=True)
    fresh = not route["revision"] or route["revision"] == rev
    if not fresh:
        output["usable"] = False
        lines.append("来源版本已变化，已停止沿用该版本。请在设置移除旧绑定，核对变化后重新授权。")
    if personal_method:
        if personal_method["vote"] == 0 or personal_method["body"] != method(product,rev)[1]:
            lines.append("个人方法已被纠正、收到负反馈或来源版本变化，请先复核方法。")
            caution = True
        elif fresh:
            output["method"] = personal_method["id"]
            lines.append("已匹配本人确认的核查方法，本轮重新取证。")
    if caution:
        output["usable"] = False
        lines.append("知识或个人方法待复核，暂停自动计算。")
    sample = (dt.datetime.now(dt.timezone(dt.timedelta(hours=8))).date()-dt.timedelta(days=2)).isoformat()
    date = q["start"] or sample
    lines.append(date+" 日报抽查（仅诊断，不能推算总数）\n"+signup.diagnose(product,mapping,date))
    lines.append("看板设计已定位。线上汇总接口待接入，可核对本机专用汇总。不收集密码，未知不填零。")
    guard()
    if q["ambiguous"] or (q["start"] and q["start"] != q["end"]):
        lines.append("本次要求涉及多项或范围不明确。可单独核对一天、一个市场的广告归因，原分析仍待复验。")
    elif not (q["site"] and q["start"] and q["metric"] == "广告归因"):
        lines.append("下一步可选市场和日期核对广告归因。若要实际新增或有效线索，请改选对应业务汇总。")
    elif q["site"] not in mapping:
        lines.append("该市场的广告账户未核实。")
    elif fresh and not caution:
        site = q["site"]
        try:
            obj = signup.read_export(home,rev,site,date)
            total = signup.verify_export(obj,rev,product,site,mapping[site],date,time.time())
        except FileNotFoundError:
            lines.append("等待接入对应市场及日期的 SignUp 只读日汇总。接入后回本卡重查即可。")
        except PermissionError:
            lines.append("当前账号无权读取汇总。请核对本机只读权限。")
        except (OSError, TypeError, KeyError, AttributeError, RecursionError, json.JSONDecodeError):
            lines.append("汇总文件不可读或结构异常，未计算。")
        except (UnicodeError, OverflowError):
            lines.append("汇总编码或数值异常，未计算。")
        except ValueError as error:
            lines.append(str(error))
        else:
            output.update(ready=True, export=desk_inputs.digest(obj))
            lines.insert(0, f"{product} · {site} · {date} 广告归因 SignUp 合计 {total} 条。"
                         f"上海时区，窗口 {obj['window']}，来源 {rev[:12]}。不代表表单去重人数。")
    guard()
    return dict(output, result="\n".join(lines))


def proof(scope, item, route, q, report, until):
    digest = desk_inputs.digest([scope,item["key"],item["version"],route,q,report["revision"],
                                 report.get("export"),report["ready"],until])
    return hmac.new(_PROOF,digest.encode(),hashlib.sha256).hexdigest()


def target(db, scope, item, task, body):
    if (not item["key"].startswith("T") or not item.get("input") or not item.get("discovery")
            or not item["context"] or not task.get("desk_local") or task["state"] != "blocked"):
        raise ValueError("仅本人关联的受阻任务支持查证。")
    q = selected(desk_inputs.query(task["card"] or task["title"]), body)
    pair = path(db, task, scope, q["product"])
    if not pair or desk_inputs.digest(pair[0]) != item["discovery"]["stamp"]:
        raise ValueError("原群任务或访问权限已变化。")
    return q, pair[0]


def preview(service, scope, item, body, owner):
    task = service.store.task_by_card_no(int(item["key"][1:]))
    q, route = target(service.store.connection,scope,item,task,body)
    report = investigate(service.home,service.store,task,owner,q,route,service.transport,service.stop)
    until = str(int(time.time())+300)
    if not report.get("usable"):
        report["revision"] = ""
    return dict(summary=report["result"], ready=report["ready"], revision=report["revision"],
                sites=report["sites"], until=until, export=report.get("export",""),
                proof=proof(scope,item,route,q,report,until))


def accept(service, db, scope, item, task, body, owner, now):
    q, route = target(db,scope,item,task,body)
    check(service.home,service.store,task,owner,route,service.stop)
    until = body.get("until","")
    ready = body.get("ready") == "yes"
    report = dict(revision=body.get("revision"), export=body.get("export") or None, ready=ready)
    if (not report["revision"] or body.get("confirm") != "本人确认"
            or not re.fullmatch("[0-9]{1,12}",until) or int(until)<time.time()
            or body.get("proof") != proof(scope,item,route,q,report,until)):
        raise ValueError("查证结果无效或已过期，请重新查证。")
    db.execute("DELETE FROM desk_confirmation WHERE expires<?", (now,))
    if not db.execute("INSERT OR IGNORE INTO desk_confirmation VALUES(?,?)",
                      (body["proof"],int(until))).rowcount:
        raise ValueError("本次确认已使用，请重新查证。")
    if body["action"] == "grantDiscovery":
        if db.execute("SELECT 1 FROM desk_source WHERE scope=? AND product=?", (scope,q["product"])).fetchone():
            raise ValueError("该产品已有绑定，请先在设置中移除旧绑定。")
        db.execute("INSERT INTO desk_source VALUES(?,?,?,?,?,?,?)",
                   (scope,q["product"],route["anchor"],secrets.token_hex(16),report["revision"],now,now+LIFETIME))
        return
    if not ready or not report["export"] or route["revision"] and report["revision"] != route["revision"]:
        raise ValueError("数据未就绪，不消耗重试次数。")
    data = dict(kind="discovery", query=q, route=route, revision=report["revision"], export=report["export"])
    desk_inputs.enqueue(service,db,scope,item,task,data,now)


def run(home,store,task,owner,stop,data=None):
    q = data["query"] if data else desk_inputs.query(task["card"] or task["title"])
    if not q or not q["product"] or q["metric"] in ("站点留资","有效线索"):
        return
    scope = experience.scope_key(owner,task["chat_id"])
    pair = path(store.connection,task,scope,q["product"])
    if not data and (not pair or not pair[0]["grant"]):
        if store.connection.execute("SELECT 1 FROM desk_source WHERE scope=? AND product=?",
                                    (scope,q["product"])).fetchone():
            raise ValueError("专用来源已过期、原群不同或当前不可读，请在设置中核对绑定。")
        return
    route = data["route"] if data else pair[0]
    check(home,store,task,owner,route,stop)
    result = investigate(home,store,task,owner,q,route,build_identity(personal.config(home),stop),stop)
    if data and (data["revision"] != result["revision"] or data["export"] != result.get("export")):
        raise ValueError("预览后来源、授权或汇总已变化，未交付，请重新查证。")
    return dict(result,kind="discovery",route=route)



def record(home, store, task, owner, result, now, stop):
    """Called inside the existing task lease/commit transaction."""
    route = result["route"]
    check(home,store,task,owner,route,stop)
    db, scope = store.connection, experience.scope_key(owner,task["chat_id"])
    product = route["product"]
    _, current, refs, caution = knowledge(home,store,task,owner,product)
    if (refs != result["refs"] or current != result["prior"] or (caution and result["ready"])
            or (result["method"] and (not current or current["id"] != result["method"] or current["vote"] == 0))):
        raise ValueError("可用知识或方法已变化，请重查。")
    ref = km.task_ref(task["id"],task["attempts"])
    if result["method"]:
        db.execute("INSERT OR IGNORE INTO desk_reference VALUES(?,?,?,?)",
                   (result["method"],"执行",ref,now))
    if refs:
        rows, _ = km.for_use(home,store,owner,task["chat_id"])
        selected_rows = [r for r in rows if not r.get("paused") and (r["id"],km.version(r)) in refs][:5]
        km.record(store,"执行",ref,owner,task["chat_id"],{"notes":selected_rows},now,product)
    db.execute("INSERT INTO desk_check VALUES(?,?,?,?,?,?,?)",
               (task["id"],task["attempts"],scope,product,result["revision"],
                "verified" if result["ready"] else "blocked",now))



def requested(words):
    if not re.match(r"^(?:请|麻烦)?(?:帮我|帮忙)?(?:在工作台)?(?:核查|查一下|查查|核对|统计)", words):
        return False
    query = desk_inputs.query(words)
    return bool(query and query["product"] and len(words)<=160)


def from_private(service, db, words, mid, fields, now):
    """Only called for authenticated self messages under the original details lease."""
    from . import desk_flow
    owner,chat,scope = desk_flow.identity(service)
    if ((owner,chat) != (fields["sender_id"],fields["chat_id"]) or not requested(words)
            or fields.get("parent_id") or not personal.permits(service.home,"receive",owner)):
        raise ValueError("请直接说明核查目标。引用其他消息时请在原任务上继续，未派活。")
    q = desk_inputs.query(words)
    source = db.execute("SELECT 1 FROM desk_source WHERE scope=? AND product=? AND expires>?",
                        (scope,q["product"],now)).fetchone()
    daily = any(x["product"]==q["product"] for x in desk_inputs.catalog(db,scope))
    if not source and (not daily or desk_inputs.needs_event(q)):
        return "请从工作台的关联任务点「只读查证」。确认来源后，同产品核查可从本人私聊直接交代。"
    desk_flow.dispatch(service,db,scope,chat,"private:"+mid,words,now)
    return "已在本人工作台排队。核查依据、缺口和结果只在工作台展示。"

