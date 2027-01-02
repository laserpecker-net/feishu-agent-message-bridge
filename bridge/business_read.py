"""Fixed, read-only business operations. Credentials and raw responses never reach DSH."""

import datetime as dt
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import stat
import time
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from . import case_feed, personal
from subprocess import TimeoutExpired

FILE = "business-read.json"
VERSION = "pixel-read-1"
NAMES = {
    "orders": "Shopify 新建订单总数",
    "ads": "Meta 指定广告账户",
    "pixel": "Pixel 事件统计",
    "events": "授权目录事件汇总",
    "manager": "事件管理器购物图表",
    "compare": "广告对照期（独立口径）",
}
INVALID = "后台来源或账号已变化，请核对本机只读配置并重新授权。"
LIMIT = 65536


def private_file(path, *, stamp=False, expected=None):
    """Reject links at every level, devices, writable copies and credential hard links."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError(INVALID)
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:-1]:
            nxt = os.open(part, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
        with os.fdopen(
            os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb"
        ) as f:
            st = os.fstat(f.fileno())
            if (
                not stat.S_ISREG(st.st_mode)
                or st.st_uid != os.getuid()
                or st.st_nlink != 1
                or st.st_mode & 0o077
                or not 0 < st.st_size <= LIMIT
            ):
                raise ValueError(INVALID)
            meta = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)
            if stamp:
                return meta
            if expected is not None and expected != meta:
                raise ValueError(INVALID)
            raw = f.read(LIMIT + 1)
            if not raw or len(raw) > LIMIT:
                raise ValueError(INVALID)
            return raw
    finally:
        os.close(fd)


def binding(home):
    return case_feed.digest(VERSION, str(Path(home).resolve()), personal.config(home).get("target_open_id"))


def profiles(home, now, *, selected=None, with_secrets=False, candidate=None):
    """Only the local owner can provision metadata. Never select destinations from a prompt."""
    from . import experience, teach

    cfg = personal.config(home)
    owner = cfg.get("target_open_id")
    chat = teach.enabled_chat(home)
    if not owner or not chat or not all(personal.allowed(cfg, k) for k in ("receive", "execute")):
        return []
    path = Path(home).resolve() / FILE
    if candidate is None and not path.exists():
        return []
    try:
        settings = json.loads(private_file(path)) if candidate is None else candidate
        if not isinstance(settings["profiles"], list) or not 1 <= len(settings["profiles"]) <= 24:
            raise ValueError(INVALID)
        if settings["binding"] != binding(home) or settings["version"] != VERSION:
            raise ValueError(INVALID)
        out = []
        for p in settings["profiles"]:
            if set(p) - {
                "site",
                "gatewayOnly",
                "day",
                "zone",
                "shop",
                "shopFile",
                "account",
                "additional",
                "business",
                "managerZone",
                "pixel",
                "metaFile",
                "events",
                "sample",
            }:
                raise ValueError(INVALID)
            if not re.fullmatch(r"[A-Za-z0-9_\u4e00-\u9fa5-]{1,18}", p["site"]):
                raise ValueError(INVALID)
            zone = ZoneInfo(p["zone"])
            today = dt.datetime.fromtimestamp(now, zone).date()
            day = {"today": today.isoformat(), "yesterday": (today - dt.timedelta(days=1)).isoformat()}.get(
                p["day"], p["day"]
            )
            if selected:
                day = selected["day"]
            date = today if day == "recent" else dt.date.fromisoformat(day)
            if not 0 <= (today - date).days <= (36 if selected else 30) or (day != "recent" and date.isoformat() != day):
                raise ValueError(INVALID)
            shop, account, pixel = p.get("shop"), p.get("account"), p.get("pixel")
            if shop and not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}\.myshopify\.com", shop):
                raise ValueError(INVALID)
            if account and not re.fullmatch(r"act_\d{4,30}", account):
                raise ValueError(INVALID)
            if pixel and not re.fullmatch(r"\d{5,30}", pixel):
                raise ValueError(INVALID)
            tools = [n for n, x in (("orders", shop), ("ads", account), ("pixel", pixel), ("events", p.get("events"))) if x]
            additional = p.get("additional", [])
            if not isinstance(additional, list) or len(additional) > 4 or (additional and not account):
                raise ValueError(INVALID)
            seen = {account}
            for item in additional:
                if (set(item) != {"account", "zone"} or not re.fullmatch(r"act_\d{4,30}", item["account"])
                        or item["account"] in seen):
                    raise ValueError(INVALID)
                ZoneInfo(item["zone"])
                seen.add(item["account"])
            if "business" in p or "managerZone" in p:
                if not pixel or not re.fullmatch(r"\d{5,30}", p["business"]):
                    raise ValueError(INVALID)
                ZoneInfo(p["managerZone"])
            if "gatewayOnly" in p:
                if p["gatewayOnly"] is not True or tools:
                    raise ValueError(INVALID)
            elif not tools:
                raise ValueError(INVALID)
            if p.get("sample") and (not p.get("events") or not re.fullmatch("[a-f0-9]{64}", p["sample"])):
                raise ValueError(INVALID)
            files = {}
            for key, required in (
                ("shopFile", shop),
                ("metaFile", account or pixel),
                ("events", p.get("events")),
            ):
                if not required:
                    continue
                f = Path(p[key])
                if not any(
                    root in f.parents
                    for root in (Path.home() / "Documents", Path(home).resolve() / "business")
                ):
                    raise ValueError(INVALID)
                if key != "events":
                    files[key] = private_file(f, stamp=True)
            scope = experience.scope_key(owner, chat)
            days = [(today - dt.timedelta(days=n)).isoformat() for n in range(28)] if day == "recent" else [day]
            for day in days:
                token = case_feed.digest(binding(home), scope, p, day, files)
                label = f"{p['site']} · {day} · {zone.key}"
                item = dict(
                    key=token,
                    label=label,
                    tools="、".join(
                        "DSH 历史局部样本" if t == "events" and p.get("sample") else NAMES[t] for t in tools
                    ),
                )
                if selected and token != selected["profile"]:
                    continue
                if not tools:
                    item["tools"] = "仅限本人勾选的网关汇总"
                    item["gatewayOnly"] = True
                if not tools or account or p.get("business") or len(settings["profiles"]) > 8 or any(x["day"]=="recent" for x in settings["profiles"]):
                    item["site"] = p["site"]
                    item["date"] = day
                    if account:
                        item["ads"] = True
                        item["tools"] += "，广告共%d户，按各账户当地日期（%s）" % (
                            len(seen), "、".join(x["zone"] for x in [p, *additional]))
                    if p.get("business"):
                        item["pageZone"] = p["managerZone"]
                if with_secrets:
                    item.update(config=p, stamps=files, allowed=tools, day=day, scope=scope)
                out.append(item)
        if len(out) > 168 or len({i["label"] for i in out}) != len(out):
            raise ValueError(INVALID)
        return out
    except (OSError, TypeError, KeyError, ValueError, OverflowError, RecursionError, AttributeError, IndexError):
        raise ValueError(INVALID) from None


class Unavailable(Exception):
    pass


def request(host, path, headers, guard, body=None):
    # No inherited proxy, cookie jar or redirects. TLS trust is the operating system default.
    c = http.client.HTTPSConnection(host, timeout=12)
    try:
        guard()
        c.request("GET" if body is None else "POST", path, body=body, headers=headers)
        r = c.getresponse()
        if r.status in (401, 403):
            raise Unavailable("权限不足或登录失效")
        if r.status == 429:
            raise Unavailable("限流")
        if r.status == 400:
            try:
                error = json.loads(r.read(LIMIT)).get("error", {})
                if re.search("permission|missing perms", str(error.get("message", "")), re.I) or error.get("code") in (
                    10,
                    190,
                    200,
                ):
                    raise Unavailable("缺统计权限或令牌失效")
            except (ValueError, AttributeError):
                pass
        if r.status != 200:
            raise Unavailable("接口未返回成功状态")
        raw = r.read(LIMIT + 1)
        if len(raw) > LIMIT:
            raise Unavailable("响应超限")
        obj = json.loads(raw)
        if not isinstance(obj, dict) or "errors" in obj or "error" in obj:
            raise Unavailable("接口拒绝或查询失败")
        if (obj.get("paging") or {}).get("next"):
            raise Unavailable("分页不完整")
        return obj
    finally:
        c.close()


def count(x):
    if type(x) is not int or not 0 <= x <= 10**12:
        raise Unavailable("计数异常")
    return x


def credential(profile, key):
    return private_file(profile["config"][key], expected=profile["stamps"][key]).decode()


def orders(profile, guard):
    shop = profile["config"]["shop"]
    kv = {}
    for line in credential(profile, "shopFile").splitlines():
        key, sep, val = line.partition("=")
        if sep and key.strip() in ("Client-Id", "Client-Secret"):
            kv[key.strip()] = val.strip().strip("'\"")
    auth = request(
        shop,
        "/admin/oauth/access_token",
        {"Content-Type": "application/x-www-form-urlencoded"},
        guard,
        urlencode(
            dict(
                grant_type="client_credentials",
                client_id=kv["Client-Id"],
                client_secret=kv["Client-Secret"],
            )
        ),
    )
    zone = ZoneInfo(profile["config"]["zone"])
    start = dt.datetime.fromisoformat(profile["day"]).replace(tzinfo=zone)
    end = start + dt.timedelta(days=1)
    query = "query($q:String!){ordersCount(query:$q){count precision}}"
    q = "created_at:>='%s' created_at:<'%s'" % (start.isoformat(), end.isoformat())
    obj = request(
        shop,
        "/admin/api/2026-07/graphql.json",
        {"Content-Type": "application/json", "X-Shopify-Access-Token": auth["access_token"]},
        guard,
        json.dumps(dict(query=query, variables=dict(q=q))),
    )
    data = obj["data"]["ordersCount"]
    if data["precision"] != "EXACT" or (obj.get("extensions") or {}).get("search"):
        raise Unavailable("无法确认完整订单口径")
    return {"新建订单": count(data["count"])}


def graph(profile, path, args, guard):
    token = credential(profile, "metaFile").strip()
    return request(
        "graph.facebook.com",
        "/v25.0/" + path + "?" + urlencode(args),
        {"Authorization": "Bearer " + token},
        guard,
    )


def pixel_stats(profile, guard):
    pid = profile["config"]["pixel"]
    zone = ZoneInfo(profile["config"]["zone"])
    start = dt.datetime.fromisoformat(profile["day"]).replace(tzinfo=zone)
    end = start + dt.timedelta(days=1)
    rows = graph(
        profile,
        pid + "/stats",
        dict(
            aggregation="event_total_counts",
            start_time=int(start.timestamp()),
            end_time=int(end.timestamp()),
        ),
        guard,
    )["data"]
    if not rows:
        raise Unavailable("无事件记录")
    values = []
    intervals = []
    for row in rows:
        if not isinstance(row["data"], list):
            raise Unavailable("统计格式待核对")
        lo, hi = (
            dt.datetime.fromisoformat(row[k].replace("Z", "+00:00")) for k in ("start_time", "end_time")
        )
        if lo.tzinfo is None or hi.tzinfo is None:
            raise Unavailable("缺少时区")
        intervals.append((lo.timestamp(), hi.timestamp()))
        matches = [item for item in row["data"] if item.get("value") == "Purchase"]
        if len(matches) != 1:
            raise Unavailable("缺少购买事件记录")
        values.append(count(matches[0]["count"]))
    edge = start.timestamp()
    for lo, hi in sorted(intervals):
        if lo != edge or hi <= lo or hi > end.timestamp():
            raise Unavailable("事件时间窗不完整")
        edge = hi
    if edge != end.timestamp():
        raise Unavailable("未覆盖完整业务日")
    return {"Purchase 接收": count(sum(values))}


def pixel(profile, guard):
    pid = profile["config"]["pixel"]
    meta = graph(profile, pid, dict(fields="id,last_fired_time"), guard)
    if meta.get("id") != pid:
        raise Unavailable("Pixel 身份不一致")
    metrics = {}
    stamp = meta.get("last_fired_time")
    if stamp:
        ts = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if ts.tzinfo and 0 < ts.timestamp() <= time.time() + 60:
            metrics["最近任意事件"] = ts.astimezone(ZoneInfo(profile["config"]["zone"])).isoformat()
    try:
        metrics.update(pixel_stats(profile, guard))
    except Unavailable as exc:
        return metrics, "Purchase " + str(exc)
    return metrics, ""


def events(profile, guard):
    guard()
    p = profile["config"]
    raw = private_file(p["events"])
    obj = json.loads(raw)
    if p.get("sample"):
        if (
            hashlib.sha256(raw).hexdigest() != p["sample"]
            or obj["kind"] != "historical"
            or obj["day"] != profile["day"]
            or obj["site"] != p["site"]
            or obj["zone"] != p["zone"]
            or not re.fullmatch("[a-f0-9]{64}", obj["evidence"])
        ):
            raise Unavailable("历史样本来源变化")
        lo, hi = (dt.datetime.fromisoformat(obj[k]) for k in ("begin", "end"))
        z = ZoneInfo(p["zone"])
        if (
            not lo.tzinfo
            or not hi.tzinfo
            or hi <= lo
            or hi.timestamp() > time.time()
            or not all(t.astimezone(z).date().isoformat() == profile["day"] for t in (lo, hi))
        ):
            raise Unavailable("历史样本时间范围不符")
        window = lo.astimezone(z).strftime("%H:%M") + "–" + hi.astimezone(z).strftime("%H:%M")
        return {
            "历史局部窗口": window,
            "历史浏览器 Purchase": count(obj["browser"]),
            "历史服务端 Purchase": count(obj["server"]),
        }
    if (
        obj["site"] != p["site"]
        or obj["day"] != profile["day"]
        or obj["zone"] != p["zone"]
        or obj["complete"] is not True
        or type(obj["at"]) is not int
        or not 0 <= time.time() - obj["at"] <= 3600
    ):
        raise Unavailable("本机汇总过期、范围不符或不完整")
    return {"浏览器 Purchase": count(obj["browser"]), "服务端 Purchase": count(obj["server"])}


def manager(profile, guard):
    from . import event_manager
    return event_manager.perform(profile, guard)


READ_ERRORS = (OSError, http.client.HTTPException, ArithmeticError, ValueError, TypeError,
               KeyError, AttributeError, RecursionError, IndexError, TimeoutExpired)


def ads(profile, guard):
    from . import ads_read
    return ads_read.read(profile, guard)


def contrast(profile, guard):
    from . import ads_read
    return ads_read.read(profile, guard, control=True)


OPERATIONS = {"orders": orders, "ads": ads, "pixel": pixel, "events": events,
              "manager": manager, "compare": contrast}


def perform(profile, name, guard):
    if name not in profile["allowed"] or (
        name in ("manager", "compare") and not profile.get("options", {}).get(name)
    ):
        raise ValueError(INVALID)
    guard()
    try:
        metrics = OPERATIONS[name](profile, guard)
        if isinstance(metrics, tuple):
            metrics, error = metrics
        else:
            error = ""
    except Unavailable as exc:
        metrics, error = {}, str(exc)
    except READ_ERRORS:
        metrics, error = {}, "读取失败或响应无法核实"
    guard()
    return dict(tool=name, metrics=metrics, error=error, at=int(time.time()))
