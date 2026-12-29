"""Read one explicitly requested slice of the existing campaign cache, never a CRM."""
import contextlib
import json
import os
from pathlib import Path
import re
import stat

from .desk_inputs import interval, PRODUCT, SITE

MAX = 4 * 1024 * 1024


@contextlib.contextmanager
def folder(parent, component):
    fd = os.open(component, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def report_for(root, site, date):
    with contextlib.ExitStack() as stack:
        loc = None
        from .access import secure_read
        project = secure_read(Path(root) / ".feishu-assistant-report-project", 128).strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}", project):
            raise ValueError("本机报表来源无效，请重新核对。")
        for part in (root, "Documents", "code", project, "outputs"):
            loc = stack.enter_context(folder(loc, part))
        reports = []
        for name in os.listdir(loc):
            if not re.fullmatch("[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}", name):
                continue
            try:
                dest = loc
                with contextlib.ExitStack() as walk:
                    for child in (name, "meta-multisite", site, date):
                        dest = walk.enter_context(folder(dest, child))
                    fd = os.open("campaigns-link-clicks.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                 dir_fd=dest)
                    with os.fdopen(fd, "rb") as report:
                        meta = os.fstat(fd)
                        if meta.st_nlink != 1 or not stat.S_ISREG(meta.st_mode) or meta.st_size > MAX:
                            raise ValueError("报表文件不符合本机读取条件，请提供独立的日汇总。")
                        raw = report.read(MAX+1)
                        if len(raw) != meta.st_size or os.fstat(fd).st_mtime_ns != meta.st_mtime_ns:
                            raise ValueError("报表正在更改，请稍后重新核对。")
                        reports.append(raw)
                        if len(reports) > 1:
                            raise ValueError("同一天存在多份广告报表，无法决定版本，请选择一份日汇总。")
            except FileNotFoundError:
                continue
        if not reports:
            raise FileNotFoundError()
        try:
            obj = json.loads(reports[0])
            params = obj["params"]
            period = json.loads(params["time_range"])
            if (params["level"] != "campaign" or str(params["time_increment"]) != "1"
                    or period != {"since":date, "until":date} or obj["has_next_page"] is not False
                    or not isinstance(obj["data"], list)):
                raise ValueError()
            return obj
        except (TypeError, KeyError, ValueError, RecursionError):
            raise ValueError("广告报表日期、粒度或分页不完整，请更新后再查。") from None


def daily(root, site, date):
    return report_for(root, site, date)["data"]


def campaign_sheet(body):
    """Exact 'lead' actions only. Absence, partial coverage and zero are distinct."""
    product, site = body.get("product",""), body.get("site","")
    if (body.get("metric") != "广告归因" or not re.fullmatch(PRODUCT,product)
            or not re.fullmatch(SITE, site)):
        raise ValueError("本机 Meta 缓存只核对广告归因，请填写产品和站点代码。")
    token = re.compile(r"(?<![a-z0-9])"+re.escape(product)+r"(?![a-z0-9])", re.I)
    days, accounts, attribution = {}, set(), set()
    for date in interval(body.get("start",""), body.get("end",""), 31):
        try:
            rows = daily(Path.home(), site, date)
        except PermissionError:
            raise ValueError("当前应用无权读取报表。可以改用脱敏汇总，不必开放整个目录。") from None
        except FileNotFoundError:
            raise ValueError(f"本机没有 {site} 在 {date} 的 Meta 日报。请补充日汇总或核对日期。") from None
        except OSError:
            raise ValueError("报表路径不安全或无法读取。请改用脱敏日汇总。") from None
        seen = set()
        for row in rows:
            if (not isinstance(row,dict) or not isinstance(row.get("campaign_name"),str)
                    or row.get("date_start") != date or row.get("date_stop") != date):
                raise ValueError("广告报表缺少名称或日期不符，无法确认范围。")
            if not token.search(row["campaign_name"]):
                continue
            identity = (row.get("account_id"), row.get("campaign_id"), row.get("attribution_setting"))
            if not all(isinstance(v, str) and v for v in identity) or identity[1] in seen:
                raise ValueError("广告系列重复或缺少归因设置，无法可靠合计。")
            seen.add(identity[1])
            accounts.add(identity[0])
            attribution.add(identity[2])
            if len(accounts)>1 or len(attribution)>1:
                raise ValueError("多个广告账号或归因窗口混用，请拆分后提供日汇总。")
            actions = row.get("actions")
            values = [a.get("value") for a in actions if isinstance(a,dict)
                      and a.get("action_type")=="lead"] if isinstance(actions,list) else []
            if len(values)!=1 or not re.fullmatch("[0-9]{1,9}",str(values[0])):
                raise ValueError(f"{date} 找到了相关广告系列，但缺少唯一可核实的 lead 转化值。点击、浏览和名称不等于留资，未按零计算。")
            if not re.search(r"(?<![a-z0-9_-])"+re.escape(product)+r"(?![a-z0-9_-])",row["campaign_name"],re.I):
                raise ValueError("产品代码可能是其他型号的一部分，无法自动归类，请提供已核实的产品日汇总。")
            days[date] = days.get(date,0)+int(values[0])
        if not seen:
            raise ValueError(f"{date} 未找到产品代码匹配的系列，无法确认是零。")
    return dict(product=product,site=site,metric="广告归因",days=days)
