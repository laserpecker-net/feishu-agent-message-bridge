"""Optional private, read-only inputs for personal workspace tasks.

Only validated daily totals can be remembered. Source files, contact rows, model
instructions and manual notes are never a reusable data source.
"""
import csv
import datetime as dt
import hashlib
import io
import json
import re
import uuid

from . import boundary, experience, personal

METRICS = ("站点留资", "广告归因", "有效线索")
HEADER = "日期,产品,站点,口径,线索数"
MAX_BYTES = 24000
HELP = "有原群关联时可先只读查证。也可以选择本人已授权的业务汇总。"
DATE = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
PRODUCT = r"[A-Za-z][A-Za-z0-9_-]{0,23}"
SITE = r"[A-Z]{2,6}"
GRANT = re.compile(r"目录|文件夹|授权|权限|Documents?|/Users/|全部可读|所有文件", re.I)


def day(value):
    if not re.fullmatch(DATE, value):
        raise ValueError("请填写日期，格式为 YYYY-MM-DD。")
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise ValueError("日期不存在，请核对。") from None


def interval(start, end, limit=366):
    first, last = day(start), day(end)
    span = (last-first).days+1
    if not 1 <= span <= limit:
        raise ValueError(f"请按先后顺序选择不超过 {limit} 天的区间。")
    return [(first+dt.timedelta(days=i)).isoformat() for i in range(span)]


def parse_sheet(text):
    if len(text.encode()) > MAX_BYTES:
        raise ValueError("请将日汇总拆分到 24 KB 内。")
    text = text.lstrip("\ufeff").strip("\r\n")
    delimiter = "\t" if "\t" in text.partition("\n")[0] else ","
    try:
        rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True))
    except csv.Error:
        raise ValueError("无法解析表格，请检查分隔符与引号。") from None
    if not rows or [s.strip() for s in rows[0]] != HEADER.split(",") or not 2 <= len(rows) <= 367:
        raise ValueError("请只提供 1 至 366 行日汇总，不要附带客户明细。表头为 " + HEADER)
    days = {}
    group = None
    for i, row in enumerate(rows[1:], 2):
        if len(row) != 5:
            raise ValueError(f"第 {i} 行应有五列，请去除多余字段或明细。")
        date, product, site, metric, count = (x.strip() for x in row)
        product, site = product.upper(), site.upper()
        day(date)
        if (not re.fullmatch(PRODUCT, product) or not re.fullmatch(SITE, site)
                or metric not in METRICS or not re.fullmatch(r"[0-9]{1,9}", count)):
            raise ValueError(f"第 {i} 行需填写产品代码、站点代码、准确口径与非负整数，未知不要填零。")
        if date in days or group and group != (product, site, metric):
            raise ValueError(f"第 {i} 行日期重复或混有不同产品、站点、口径，请拆分核对。")
        group = product, site, metric
        days[date] = int(count)
    return dict(product=product, site=site, metric=metric, days=days)


def total(sheet, start, end):
    dates = interval(start, end)
    missing = [d for d in dates if d not in sheet["days"]]
    if missing:
        raise ValueError(f"缺 {len(missing)} 天数据，首个缺口为 {missing[0]}。未按零计算。")
    return sum(sheet["days"][d] for d in dates)


def digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def describe(sheet):
    return " · ".join([sheet["product"], sheet["site"], sheet["metric"],
                       min(sheet["days"])+" 至 "+max(sheet["days"]), digest(sheet)[:8]])


def catalog(db, scope):
    return [dict(id=r["id"], label=describe(json.loads(r["body"])), **{
        k: v for k, v in json.loads(r["body"]).items() if k != "days"})
        for r in db.execute("SELECT id,body FROM desk_dataset WHERE scope=? ORDER BY created DESC", (scope,))]


def query(text):
    """Recognize requests for actual counts. Never infer authority from prose."""
    if not re.search(r"(?i)(?<![a-z])leads?(?![a-z])|sign\s?up|线索数|有效线索|站点留资|留资数|获客数", text):
        return None
    if not re.search(r"核|查|统计|多少|汇总|复算|总数|数量|几条|算一下", text):
        return None
    q = dimensions(text)
    q["tracking"] = bool(re.search(r"(?i)sign\s?up|tracking|回传|埋点|追踪", text))
    if q["tracking"] and not q["metric"] and re.search(r"(?i)sign\s?up", text):
        q["metric"] = "广告归因"
    return q


def dimensions(text):
    """Extract candidate fields only. Permission and source never come from chat."""
    codes = set(re.findall(r"(?i)(?<![a-z0-9_-])([a-z]{1,10}[0-9][a-z0-9_-]{0,12})(?![a-z0-9_-])", text))
    sites = set(re.findall(r"(?<![a-zA-Z0-9])(?:US|CA|DE|JP|UK|FR|AU|EU|CN|ES|IT(?=\s*站))(?![a-zA-Z0-9])", text.upper()))
    for place, site in (("美国", "US"), ("德国", "DE"), ("日本", "JP"), ("英国", "UK"),
                        ("加拿大", "CA"), ("澳洲", "AU"), ("欧洲", "EU")):
        if place+"站" in text:
            sites.add(site)
    metrics = {v for v in METRICS if v in text}
    dates = re.findall(DATE, text)
    if len(dates)==1 and re.search("以来|至今|截至|之前|之后|开始|到今天",text):
        dates = []
    multi_day = len(dates) == 2 and not re.search(DATE+r"\s*(?:到|至|[-~～—])\s*"+DATE, text)
    if dates:
        try:
            interval(dates[0], dates[-1])
        except ValueError:
            dates = []
    if multi_day:
        dates = []
    one = lambda seq: next(iter(seq)).upper() if len(seq) == 1 else ""
    return dict(product=one(codes), site=one(sites), metric=one(metrics),
                start=dates[0] if 1 <= len(dates) <= 2 else "",
                end=dates[-1] if 1 <= len(dates) <= 2 else "",
                ambiguous=bool(multi_day or len(codes)>1 or len(sites)>1 or len(metrics)>1 or len(dates)>2
                               or re.search(r"近\s*\d+\s*天|过去|最近|今天|昨天|本周|上周|本月|上月|写|设计|模板|文档|做成|整理|调研|分析|异常|分组|分别|平均|每日|逐日|对比|同比|环比|原因|预测|明细|名单|电话|邮箱|去重|趋势|截至|以来|之前|之后|剔除|排除|不要|导出|生成|报告|文件", text)))


def suggestions(info, words):
    if info["kind"] != "leads":
        return {}
    found = dimensions(words)
    if found["ambiguous"]:
        return {}
    for field in ("product", "site", "metric", "start", "end"):
        if found[field] and info[field] and info[field] != found[field]:
            raise ValueError("补充范围与原任务不一致，请核对原要求后再选数据。")
    return {k: v for k, v in found.items() if v and not info[k]}


def guide(task, progress):
    if task["state"] != "blocked" or not progress["local"]:
        return None
    raw = task["card"] or task["title"]
    lead = query(raw)
    if task["attempts"] >= 3:
        return dict(kind="limit", hint="已尝试三轮。请先核实数据与失败原因，再决定是否另开任务。")
    if lead:
        return dict(kind="leads", hint=HELP, **lead)
    cause = (task.get("open_question") or "") + (progress.get("local_summary") or "")
    if re.search("执行权限已关闭|凭证|模型通道|登录|工作目录建不出来|身份已变化|归属已变化", cause):
        return dict(kind="settings", hint="先在设置与连接核实本人、执行权限和模型，再回本卡继续。")
    return dict(kind="text", hint="把缺少的事实、数据或修正要求补在原卡。仅提供允许交给模型的脱敏内容。")


def matches(sheet, q):
    return all(q[k] == sheet[k] for k in ("product", "site", "metric"))


def needs_event(q):
    return q.get("tracking") or q.get("metric") == "广告归因"


def automatic(db, scope, q):
    if needs_event(q):
        raise ValueError("广告归因需要先核对事件定义。请从关联任务查证，通用汇总须本人另选。")
    if q["ambiguous"] or not all(q[k] for k in ("product", "site", "metric", "start", "end")):
        raise ValueError("产品、站点、口径或起止日期仍需核对。"+HELP)
    candidates = []
    for row in db.execute("SELECT id,body FROM desk_dataset WHERE scope=?", (scope,)):
        sheet = json.loads(row["body"])
        if matches(sheet, q) and any(q["start"] <= d <= q["end"] for d in sheet["days"]):
            candidates.append((row["id"], sheet))
    if len(candidates) > 1:
        raise ValueError("有多份已授权汇总覆盖该区间，请选定其中一份，不自动合并。")
    if not candidates:
        raise ValueError("已查本人授权的日汇总，未找到覆盖该要求的数据。"+HELP)
    source, sheet = candidates[0]
    return aggregate(sheet, q["start"], q["end"], "本人授权的日汇总", source)


def aggregate(sheet, start, end, origin, source=""):
    count = total(sheet, start, end)
    dates = interval(start, end)
    result = (f"{sheet['product']} · {sheet['site']} · {sheet['metric']}\n"
              f"{start} 至 {end}，{len(dates)} 天合计 {count} 条，日期完整，无重复日期。\n"
              f"依据为{origin}，版本 {digest(sheet)[:8]}。按日相加，不代表跨日去重人数。"
              "仅核对所选汇总，未核实上游业务系统的完整性。")
    return dict(kind="leads", result=result, source=source)


def read_grant(db, scope, key):
    row = db.execute("SELECT body FROM desk_dataset WHERE scope=? AND id=?", (scope, key)).fetchone()
    if not row:
        raise ValueError("该汇总已移除或不属于当前账号，请重新选择。")
    return json.loads(row[0])


def prepare(db, scope, item, body):
    """Used for preview and again under the same lock as redispatch."""
    info = item.get("input")
    if not info or info["kind"] == "limit" or item.get("handled"):
        raise ValueError("请核对任务状态与重试次数。")
    content = body.get("data", "").strip()
    source = body.get("source", "")
    keep = body.get("keep", "") == "yes"
    if info.get("tracking") or (body.get("metric") == "广告归因" and
            (item.get("discovery") or db.execute("SELECT 1 FROM desk_source WHERE scope=? AND product=?",
                                               (scope,body.get("product"))).fetchone())):
        raise ValueError("此任务需查证专用事件，请从原任务只读查证。通用 lead 和手工表不能验证追踪。")
    if info["kind"] != "leads":
        if (not content or source or keep or len(content) > 1800 or GRANT.search(content)
                or re.fullmatch(r"(?:请|帮我)?(?:继续|继续执行|继续处理|重试|重新核查|怎么补充|上传资料|缺什么)[。！？?]*",content)
                or re.search(r"(?i)https?://|[^\s@]+@[^\s@]+|1[3-9]\d{9}|api[_ -]?key|token|密码|群发|转账|联系客户|发给|发送给|部署|外发",content)):
            raise ValueError("请只补充 1 到 1800 字脱敏事实或要求。目录授权、链接、个人信息与外发要求不能作为输入。")
        return dict(kind="text", text=content), None
    if source and (content or keep):
        raise ValueError("请只选择一个来源。")
    if source == "meta":
        from .desk_meta import campaign_sheet
        sheet = campaign_sheet(body)
    elif source:
        sheet = read_grant(db, scope, source)
    else:
        sheet = parse_sheet(content)
    if info["ambiguous"] and body.get("subtotal") != "yes":
        raise ValueError("请先确认本轮只核对单个产品和站点的指定区间合计。")
    if not all(body.get(k) for k in ("product","metric","site")) or not matches(sheet, body) or info["product"] and info["product"] != sheet["product"]:
        raise ValueError("产品、站点或口径与要求不一致，请核对来源。")
    if info["site"] and info["site"] != sheet["site"] or info["metric"] and info["metric"] != sheet["metric"]:
        raise ValueError("站点或口径与原任务冲突，请另行交代更改后的要求。")
    start, end = body.get("start", ""), body.get("end", "")
    if info["start"] and (start,end) != (info["start"],info["end"]):
        raise ValueError("日期与原任务不一致，请核对。")
    origin = "本机 Meta 广告系列缓存" if source=="meta" else "本人授权的日汇总" if source else "本人本次提供的日汇总"
    data = aggregate(sheet, start, end, origin, source if source!="meta" else "")
    if source == 'meta':
        data['result'] += " 依据广告系列名称中的独立产品代码归集，只计 lead 事件。"
    if info["ambiguous"]:
        data["result"] += " 本次确认范围仅为所选区间的日汇总合计。原始分析或其他要求仍待核实。"
    return data, sheet if keep else None


def proof(scope, item, data, sheet):
    return digest([scope, item["key"], item["version"], data, sheet])


def commit(service, db, scope, item, task, body, now):
    if not personal.allowed(personal.current(service), "execute"):
        raise ValueError("执行权限已关闭，请先核对设置。")
    data, sheet = prepare(db, scope, item, body)
    if body.get("confirm") != "本人确认" or body.get("proof") != proof(scope, item, data, sheet):
        raise ValueError("来源或选择已变化，请重新核对预览。")
    if sheet:
        saved = catalog(db, scope)
        key = next((d["id"] for d in saved if read_grant(db, scope, d["id"]) == sheet), None)
        if key:
            data["source"] = key
        elif len(saved) >= 24:
            raise ValueError("最多保留 24 份授权汇总，请先移除不再使用的版本。")
        else:
            key = uuid.uuid4().hex
            db.execute("INSERT INTO desk_dataset VALUES(?,?,?,?)", (key,scope,json.dumps(sheet),now))
            data["source"] = key
    enqueue(service,db,scope,item,task,data,now)


def enqueue(service, db, scope, item, task, data, now):
    result = service.store.redispatch_blocked(task["id"], now=now,
                         capabilities=boundary.worker_capabilities(service.config))
    if not result.get("work_queued") or result["attempt"] != item["attempt"]+1:
        raise ValueError("未能继续，原任务保持不变。")
    event = db.execute("SELECT scope FROM events WHERE id=?", (result["work_event_id"],)).fetchone()
    if not event or event["scope"] != "worker":
        raise ValueError("执行能力不足，请检查设置。")
    db.execute("INSERT INTO desk_input VALUES(?,?,?,?,?)",
               (task["id"], result["attempt"], scope, json.dumps(data, ensure_ascii=False), now))


def selected_totals(q, excerpt):
    """Owner-selected evidence may prove count totals only, never attribution or tracking."""
    if needs_event(q):
        raise ValueError("选段不能证明回传或广告归因，请从原任务只读查证专用事件。")
    if q['ambiguous'] or not all(q[k] for k in ('product','site','metric','start','end')):
        raise ValueError("请核对唯一的产品、站点、口径和起止日期。当前只支持日汇总复算，请在原卡补充。")
    sheet = parse_sheet(excerpt)
    if not matches(sheet,q):
        raise ValueError("选段与任务的产品、站点或口径不一致，请核对原卡。")
    return aggregate(sheet,q['start'],q['end'],"本人确认的文件选段")


def material(store, task, attempt, owner, home, stop=None):
    from . import discovery
    scope = experience.scope_key(owner, task["chat_id"])
    db = store.connection
    row = db.execute("SELECT body,scope FROM desk_input WHERE task_id=? AND attempt=?",
                     (task["id"],attempt)).fetchone()
    from . import places
    excerpt = places.material(db, scope, home, task["id"])
    if row:
        if row["scope"] != scope:
            raise ValueError("本次补充材料归属已变化。")
        data = json.loads(row["body"])
        if data.get("kind") == "discovery":
            return discovery.run(home,store,task,owner,stop,data)
        if data.get("source"):
            read_grant(db, scope, data["source"])
        if excerpt and data.get("kind") == "text":
            data["text"] = "任务选段：" + excerpt + "\n本轮补充：" + data["text"]
        return data
    q = query(task["card"] or task["title"])
    if excerpt:
        if q:
            return selected_totals(q,excerpt)
        return dict(kind="excerpt", text=excerpt)
    if q:
        if q["product"]:
            result = discovery.run(home,store,task,owner,stop)
            if result:
                return result
            if discovery.option(db,task,scope,q):
                raise ValueError("已定位原会话。请点「只读查证」检查当前来源，无需准备表格。")
        return automatic(db, scope, q)
    return None
