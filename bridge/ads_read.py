"""One visible line per account and report period, without combining attribution models."""

import json
import re

from . import business_read as br

PURCHASE = {
    "offsite_conversion.fb_pixel_purchase": "网站购买归因",
    "purchase": "普通购买参考",
    "omni_purchase": "全渠道购买参考",
}


def account(p, spec, begin, end, guard):
    acct = spec["account"]
    meta = br.graph(p, acct, dict(fields="timezone_name"), guard)
    if meta["id"] != acct or meta["timezone_name"] != spec["zone"]:
        raise br.Unavailable("账户或业务时区不一致")
    rows = br.graph(
        p, acct + "/insights",
        dict(level="account", time_range=json.dumps(dict(since=begin, until=end)),
             fields="account_id,date_start,date_stop,impressions,actions"), guard,
    )["data"]
    if not isinstance(rows, list):
        raise br.Unavailable("无效报表")
    if not rows:
        raise br.Unavailable("无报表行")
    if len(rows) != 1 or rows[0]["date_start"] != begin or rows[0]["date_stop"] != end or (
        "act_" + rows[0]["account_id"] != acct
    ):
        raise br.Unavailable("广告范围不一致")
    row = rows[0]
    if not re.fullmatch(r"[0-9]+", row["impressions"]):
        raise br.Unavailable("展示数格式异常")
    metrics = {"展示": br.count(int(row["impressions"]))}
    for key, title in PURCHASE.items():
        values = [item["value"] for item in row.get("actions", []) if item["action_type"] == key]
        if len(values) == 1 and re.fullmatch(r"[0-9]+(?:\.0+)?", values[0]):
            metrics[title] = br.count(int(values[0].split(".")[0]))
    return metrics


def read(p, guard, *, control=False):
    cfg = p["config"]
    begin, end = p["options"]["compare"] if control else (p["day"], p["day"])
    specs = [cfg, *cfg.get("additional", [])]
    valid = missing = 0
    metrics, issues = {}, []
    for i, spec in enumerate(specs):
        guard()
        prefix = "" if not i else f"账户{i + 1}·"
        label = f"账户{i + 1} " + spec["zone"]
        try:
            data = account(p, spec, begin, end, guard)
        except br.Unavailable as exc:
            issues.append(label + " " + str(exc))
            continue
        except br.READ_ERRORS:
            issues.append(label + " 无法核实")
            continue
        valid += 1
        if "网站购买归因" not in data:
            missing += 1
            issues.append(label + " 缺少网站购买归因字段")
        metrics[prefix + "时区"] = spec["zone"]
        metrics.update({prefix + k: v for k, v in data.items()})
    if valid:
        metrics.update({"有效账户": valid, "登记账户": len(specs), "购买字段缺失账户": missing})
        if control:
            metrics["广告对照期"] = begin + " 至 " + end
    return metrics, "，".join(issues)
