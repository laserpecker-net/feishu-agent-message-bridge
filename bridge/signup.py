"""The SignUp metric has a separate definition from actions.lead and CRM signups."""
import datetime as dt
import json
import os
from pathlib import Path
import re
import stat

from . import desk_inputs, desk_meta

EVENT = "offsite_conversion.fb_pixel_custom.SignUp"
FIELDS = {"account_id", "campaign_id", "campaign_name", "attribution_setting",
          "date_start", "date_stop", "conversions"}


def product_match(product, text):
    return re.search(r"(?<![a-z0-9])"+re.escape(product)+r"(?![a-z0-9])", text, re.I)


def fields(report):
    raw = report.get("params", {}).get("fields", "")
    return set(raw.split(",")) if isinstance(raw, str) else set()


def count_day(report, product, account, date, window, campaigns):
    """Scope is supplied independently of the report rows. No implicit zero."""
    if not campaigns or len(set(campaigns)) != len(campaigns) or not FIELDS <= fields(report):
        raise ValueError("投放范围或请求字段不完整。")
    seen = {}
    for row in report.get("data", []):
        cid = row.get("campaign_id")
        if cid not in campaigns:
            continue
        if (cid in seen or row.get("account_id") != account or row.get("date_start") != date
                or row.get("date_stop") != date or row.get("attribution_setting") != window
                or not product_match(product, row.get("campaign_name", ""))):
            raise ValueError("投放系列重复，或账户、日期、归因窗口和产品不匹配。")
        events = row.get("conversions")
        values = [a.get("value") for a in events if isinstance(a, dict)
                  and a.get("action_type") == EVENT] if isinstance(events, list) else []
        if len(values) != 1 or not re.fullmatch("[0-9]{1,9}", str(values[0])):
            raise ValueError("缺少唯一有效的 SignUp 值，不能按零处理。")
        seen[cid] = int(values[0])
    if set(seen) != set(campaigns):
        raise ValueError("未覆盖全部已确认的广告系列。")
    return sum(seen.values())


def diagnose(product, accounts, date):
    """An existing name-filtered cache is diagnostic only, never a population."""
    result = []
    for site, account in accounts.items():
        try:
            obj = desk_meta.report_for(Path.home(), site, date)
            rows = obj["data"]
            matched = [r for r in rows if r.get("account_id") == account
                       and product_match(product, r.get("campaign_name", ""))]
            detail = "%d 个名称候选" % len(matched) if matched else "无匹配系列"
            if not any(r.get("account_id") == account for r in rows):
                detail = "账户覆盖未证实"
            if "conversions" not in fields(obj):
                detail += "，缺 conversions"
            else:
                detail += "，投放范围待核对"
        except FileNotFoundError:
            detail = "缺日报"
        except PermissionError:
            detail = "无日报读权限"
        except (OSError, ValueError, TypeError, AttributeError, KeyError):
            detail = "日报范围或版本未核实"
        result.append(site+" "+detail)
    return "、".join(result)


def read_export(home, revision, site, date):
    """Fixed administrator-fed drop, outside the executor's work root. Never follow links."""
    if (not re.fullmatch("[a-f0-9]{64}", revision) or not re.fullmatch(desk_inputs.SITE, site)
            or not re.fullmatch(desk_inputs.DATE, date)):
        raise ValueError("来源标识或日期无效。")
    with desk_meta.folder(None, Path(home)) as base, desk_meta.folder(base, "sources") as directory:
        name = f"{revision}-{site}-{date}.json"
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            meta = os.fstat(fd)
            if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_size > desk_meta.MAX
                    or meta.st_mode & 0o077 or meta.st_uid != os.getuid()):
                raise ValueError("汇总文件必须是本人专用的独立文件。")
            raw = stream.read(desk_meta.MAX+1)
            if meta.st_size != len(raw) or os.fstat(fd).st_mtime_ns != meta.st_mtime_ns:
                raise ValueError("正在刷新汇总，请稍后重新核对。")
    return json.loads(raw)


def verify_export(obj, revision, product, site, account, date, now):
    """Only validate a settled, single UTC+8 business day and one approved window."""
    if (not isinstance(obj, dict) or obj.get("revision") != revision or obj.get("product") != product
            or obj.get("market") != site or obj.get("account") != account or obj.get("day") != date
            or obj.get("event") != EVENT or obj.get("timezone") != "Asia/Shanghai"
            or obj.get("window") not in ("7d_click", "7d_click_1d_view", "1d_click")
            or obj.get("grain") != "campaign_day" or obj.get("complete") is not True
            or obj.get("has_next_page") is not False or obj.get("settled") is not True):
        raise ValueError("汇总来源、口径、时区、回传延迟或分页尚未核实。")
    zone = dt.timezone(dt.timedelta(hours=8))
    end = dt.datetime.combine(desk_inputs.day(date)+dt.timedelta(days=1), dt.time(), zone).timestamp()
    if type(obj.get("updated")) is not int or not max(now-86400, end) <= obj["updated"] <= now:
        raise ValueError("汇总尚未覆盖完整日或超过一天未更新。")
    campaigns = obj.get("campaigns")
    if (not isinstance(campaigns, list) or not 1 <= len(campaigns) <= 500
            or not all(isinstance(c, str) and re.fullmatch(r"\d{1,24}", c) for c in campaigns)
            or not isinstance(obj.get("data"), list) or len(obj["data"]) != len(campaigns)):
        raise ValueError("缺少可核对的投放范围。")
    return count_day(obj, product, account, date, obj["window"], campaigns)

