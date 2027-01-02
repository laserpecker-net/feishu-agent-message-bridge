"""One owner, site and day. The live catalogue can remove capabilities but cannot grant one."""

import ipaddress
import json
from pathlib import Path
import re
from sys import platform
import time

from . import business_read as br, case_feed, tool_transport as wire

FILE = "business-tools.json"
TOKEN = "business-tools.token"
INVALID = "本机业务网关登记有变化，请在设置中核对后重新授权"
UNLISTED = "当前目录未提供该工具或工具定义有变，请由管理员核对"
EMPTY = "该日未返回报表行，不能当作零"
GA = "GA4 会话与电商购买"
TRAFFIC = "Meta 主账户展示与点击"
SOURCES = {"ga4": GA, "traffic": TRAFFIC, "extra1": "业务汇总一", "extra2": "业务汇总二",
           "extra3": "业务汇总三"}


def _validate(item):
    key, name = item["key"], item["name"]
    if key not in SOURCES or not re.fullmatch("[0-9a-f]{64}", item["schema"]):
        raise ValueError(INVALID)
    if key == "ga4":
        if name != "ga4_report" or not re.fullmatch("[0-9]{4,20}", item["asset"]):
            raise ValueError(INVALID)
    elif key == "traffic":
        if name != "meta_insights" or not re.fullmatch("act_[0-9]{4,30}", item["asset"]):
            raise ValueError(INVALID)
    else:
        if (not re.fullmatch("read_aggregate_[a-z0-9_]{1,40}", name)
                or not re.fullmatch("[a-zA-Z0-9_-]{1,60}", item["asset"])
                or not re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9 ]{2,20}", item["title"])):
            raise ValueError(INVALID)
    return item


def load(home, *, staging=None):
    folder = staging or Path(home).resolve()
    path, file = folder / FILE, folder / TOKEN
    try:
        info = json.loads(br.private_file(path), object_pairs_hook=wire.unique)
        route = info["route"]
        ip = ipaddress.IPv4Address(route["host"])
        if (platform != "darwin" or str(ip) != route["host"] or not ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_unspecified or not re.fullmatch("[a-z_][a-z0-9_-]{0,31}", route["user"])
                or route["user"] == "root" or type(route["port"]) is not int or not 1024 <= route["port"] <= 65535
                or info["binding"] != br.binding(home) or info["version"] != "aggregate-v1"):
            raise ValueError(INVALID)
        stamp = br.private_file(file, stamp=True)
        groups = {}
        for entry in info["sites"]:
            site = entry["site"]
            items = entry["tools"]
            if (site in groups or not re.fullmatch(r"[A-Za-z0-9_\u4e00-\u9fff-]{1,18}", site)
                    or not 1 <= len(items) <= 5 or len({x["key"] for x in items}) != len(items)
                    or len({x["name"] for x in items}) != len(items)):
                raise ValueError(INVALID)
            groups[site] = (entry["profile"], {i["key"]: _validate(i) for i in items})
        if not 1 <= len(groups) <= 24:
            raise ValueError(INVALID)
        return dict(route=route, file=file, stamp=stamp, groups=groups, version=case_feed.digest(info, stamp))
    except (br.Unavailable, *br.READ_ERRORS):
        raise ValueError(INVALID) from None


def name(item):
    return item["title"] if item["key"].startswith("extra") else SOURCES[item["key"]]


def attach(access, p):
    cfg = p["config"]
    digest, items = access["groups"].get(cfg["site"], ("", {}))
    if digest != case_feed.digest(cfg) or ("traffic" in items and items["traffic"]["asset"] != cfg.get("account")):
        raise ValueError(INVALID)
    return dict(access, items=items, proofs={
        key: case_feed.digest(access["version"], p["key"], key) for key in items
    })


def menu(home, profiles):
    try:
        access = load(home)
    except ValueError:
        access = None
    out = []
    for p in profiles:
        public = {k: v for k, v in p.items() if k in ("key", "label", "site", "date", "ads", "pageZone", "tools", "gatewayOnly")}
        if access:
            try:
                selected = attach(access, p)
                public["gateway"] = dict(proofs=selected["proofs"], names={k: name(v) for k, v in selected["items"].items()})
            except ValueError:
                pass
        if p["allowed"] or public.get("gateway"):
            out.append(public)
    return out


def directory(access, guard):
    index = {}
    for t in wire.rpc(access, guard):
        tool = t["name"]
        if not isinstance(tool, str) or tool in index or len(index) >= 256:
            raise br.Unavailable(wire.FAILED)
        index[tool] = t
    return index


def matches(item, index):
    t = index.get(item["name"])
    return bool(t and isinstance(t.get("inputSchema"), dict) and item["schema"] == case_feed.digest(t)
                and (not item["key"].startswith("extra") or (isinstance(t.get("annotations"), dict)
                    and t["annotations"].get("readOnlyHint") is True)))


def args(item, day):
    key, asset = item["key"], item["asset"]
    if key == "ga4":
        return dict(property_id=asset, metrics=["sessions", "ecommercePurchases"], dimensions=["date"],
                    start_date=day, end_date=day, limit=2)
    if key == "traffic":
        return dict(account_id=asset, fields=["account_id", "impressions", "clicks"], level="account",
                    since=day, until=day, limit=2)
    return dict(asset=asset, day=day)


def count(value):
    if isinstance(value, str) and re.fullmatch("[0-9]{1,13}", value):
        value = int(value)
    return br.count(value)


def extract(item, day, doc):
    key, asset = item["key"], item["asset"]
    if doc.get("truncated") or doc.get("has_more") or doc.get("error") or doc.get("next"):
        raise br.Unavailable("报表覆盖不完整")
    if key.startswith("extra"):
        if doc["asset"] != asset or doc["day"] != day or doc["complete"] is not True:
            raise br.Unavailable("业务汇总的资产、日期或完整性不符")
        return {name(item): count(doc["count"])}
    if key == "ga4":
        if (doc["property_id"] != asset or doc["date_range"] != [day, day] or doc["dimensions"] != ["date"]
                or doc["metrics"] != ["sessions", "ecommercePurchases"]):
            raise br.Unavailable("分析属性或报表口径不符")
    elif doc["account_id"] != asset or doc["level"] != "account":
        raise br.Unavailable("广告账户或层级不符")
    rows = doc["rows"]
    if not isinstance(rows, list) or br.count(doc["count"]) != len(rows) or len(rows) > 1:
        raise br.Unavailable("报表范围不完整或不唯一")
    if not rows:
        raise br.Unavailable(EMPTY)
    row = rows[0]
    if key == "ga4":
        if row["date"] != day.replace("-", ""):
            raise br.Unavailable("统计日期不符")
        return {"会话": count(row["sessions"]), "电商购买": count(row["ecommercePurchases"])}
    if ("act_" + row["account_id"] != asset or row["date_start"] != day or row["date_stop"] != day):
        raise br.Unavailable("广告来源或日期不符")
    return {"主账户展示": count(row["impressions"]), "主账户点击": count(row["clicks"])}


class Investigation:
    """Per-round cache of definitions only. No account data or credentials in model context."""

    def __init__(self, profile, guard):
        self.access = profile["gateway"]
        self.guard = guard
        self.day = profile["day"]
        self.done = set()
        self.reason = ""
        self.index = {}
        guard()
        try:
            self.index = directory(self.access, guard)
        except br.Unavailable as exc:
            self.reason = str(exc)
        except br.READ_ERRORS:
            self.reason = wire.FAILED
        guard()

    def choices(self):
        return {key: name(value) for key, value in self.access["items"].items() if key not in self.done}

    def read(self, key):
        if key not in self.choices():
            raise ValueError(INVALID)
        self.done.add(key)
        item = self.access["items"][key]
        metrics, error = {}, ""
        self.guard()
        try:
            if self.reason:
                raise br.Unavailable(self.reason)
            if not matches(item, self.index):
                raise br.Unavailable(UNLISTED)
            params = dict(name=item["name"], arguments=args(item, self.day))
            metrics = extract(item, self.day, wire.rpc(self.access, self.guard, params))
        except br.Unavailable as exc:
            error = str(exc)
            if error in (wire.DENIED, wire.LIMITED):
                self.reason = error
        except br.READ_ERRORS:
            error = wire.FAILED
        self.guard()
        return dict(tool=key, metrics=metrics, error=error, at=int(time.time()))


def select(home, p, proof, keys):
    access = attach(load(home), p)
    if (not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k in access["items"] for k in keys)
            or len(keys) != len(set(keys))):
        raise ValueError(INVALID)
    expected = ",".join(access["proofs"][key] for key in keys)
    if not isinstance(proof, str) or proof != expected:
        raise ValueError(INVALID)
    access["proof"] = expected
    access["items"] = {key: access["items"][key] for key in keys}
    return access


def inspect(service, scope):
    """User-triggered inventory. Never query business records while checking a connection."""
    from . import desk_flow

    home = service.home
    access = load(home)

    def guard():
        if service.held() or desk_flow.identity(service)[2] != scope or load(home)["version"] != access["version"]:
            raise ValueError(INVALID)
        cfg = br.personal.config(home)
        if not all(br.personal.allowed(cfg, k) for k in ("receive", "execute")):
            raise ValueError(INVALID)

    guard()
    try:
        index = directory(access, guard)
    except br.Unavailable as exc:
        raise ValueError(str(exc)) from None
    except br.READ_ERRORS:
        raise ValueError(wire.FAILED) from None
    guard()
    sites = {}
    for p in br.profiles(home, time.time(), with_secrets=True):
        site = p["config"]["site"]
        if site in access["groups"] and site not in sites:
            try:
                bound = attach(access, p)
                sites[site] = [dict(label=name(item), ready=matches(item, index)) for item in bound["items"].values()]
            except (ValueError, AttributeError):
                raise ValueError(INVALID) from None
    if not sites:
        raise ValueError(INVALID)
    guard()
    return dict(sites=sites)
