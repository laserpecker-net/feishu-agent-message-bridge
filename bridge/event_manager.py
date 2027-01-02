"""Read only the visible Purchase chart in a dedicated, short-lived ego task."""

import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid
from zoneinfo import ZoneInfo

from .business_read import Unavailable, count

NOT_READY = "请在本机 ego 浏览器核对登录、业务资产及事件管理器访问权限"
LOADING = "未能确认网页就绪，请先检查登录、网络和中文页面，页面正常后再核查"
UNKNOWN = "购物图表的日期、分端或覆盖无法核实，请本人查看事件管理器"


def binary():
    return Path.home() / ".local/bin/ego-browser"


def marker():
    if sys.platform != "darwin":
        return None
    try:
        file = binary().resolve(strict=True)
        info = file.stat()
        if not file.is_file() or not os.access(file, os.X_OK) or info.st_uid not in (0, os.getuid()) or info.st_mode & 0o002:
            return None
        return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
    except (OSError, RuntimeError):
        return None


def window(profile):
    zone = ZoneInfo(profile["config"]["zone"])
    ui = ZoneInfo(profile["config"]["managerZone"])
    start = dt.datetime.fromisoformat(profile["day"]).replace(tzinfo=zone)
    end = start + dt.timedelta(days=1)
    first = start.astimezone(ui).date()
    last = min((end - dt.timedelta(seconds=1)).astimezone(ui).date(), dt.datetime.now(ui).date())
    if not 0 <= (last - first).days <= 1 or start.minute or start.timestamp() % 3600 or end.timestamp() % 3600:
        raise Unavailable(UNKNOWN)
    return start, end, first, last


def chart(data, profile):
    """Take hourly rows from the selected business day only. Missing buckets do not imply zero."""
    start, end, first, last = window(profile)
    ui = ZoneInfo(profile["config"]["managerZone"])
    rows = data.get("rows")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 50:
        raise Unavailable(UNKNOWN)
    points = {}
    for stamp, browser, server in rows:
        if type(stamp) is not int or stamp % 3600 or stamp in points or stamp > time.time():
            raise Unavailable(UNKNOWN)
        if not first <= dt.datetime.fromtimestamp(stamp, ui).date() <= last:
            raise Unavailable(UNKNOWN)
        points[stamp] = (count(browser), count(server))
    selected = [s for s in points if start.timestamp() <= s < end.timestamp()]
    if not selected:
        raise Unavailable("目标业务日没有可核对的购物时段")
    return {
        "覆盖": "仅图表所列小时，未列时段未知",
        "浏览器 Purchase": count(sum(points[s][0] for s in selected)),
        "服务端 Purchase": count(sum(points[s][1] for s in selected)),
        "有记录的小时数": len(selected),
        "最近购物时段": dt.datetime.fromtimestamp(max(selected), start.tzinfo).strftime("%H:00"),
    }


def perform(profile, guard):
    cfg = profile["config"]
    saved = profile["options"].get("manager")
    if not saved or saved != marker():
        raise Unavailable(NOT_READY)
    _, _, first, last = window(profile)
    payload = dict(pixel=cfg["pixel"], business=cfg["business"], zone=cfg["managerZone"],
                   first=first.isoformat(), last=last.isoformat(), task="FPA-read-" + uuid.uuid4().hex)
    file = binary().resolve(strict=True)
    rule = 'anchor apple generic and identifier "com.citrolabs.ego.ego-browser" and certificate leaf[subject.OU] = "JGQLC6YQYJ"'
    if subprocess.run(["/usr/bin/codesign", "--verify", "--strict", "-R=" + rule, str(file)],
                      capture_output=True, timeout=6).returncode or marker() != saved:
        raise Unavailable(NOT_READY)
    guard()
    script = "const input=" + json.dumps(payload) + ";\n" + SCRIPT
    env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "TMPDIR", "LANG") if k in os.environ}
    env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
    started = time.monotonic()
    with subprocess.Popen([str(file), "nodejs"], cwd=Path.home(), env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            buf = script.encode()
            while True:
                try:
                    out, _ = proc.communicate(input=buf, timeout=1)
                    break
                except subprocess.TimeoutExpired:
                    buf = None
                    guard()
                    if time.monotonic() - started > 65:
                        raise Unavailable(LOADING)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    guard()
    lines = [v[9:] for v in out.splitlines() if v.startswith(b"FPA_ROWS ")]
    if proc.returncode or len(lines) != 1 or len(lines[0]) > 4096:
        raise Unavailable("本机网页工具未返回有效结果，请检查 ego 浏览器")
    return report(json.loads(lines[0]), profile)


def report(data, profile):
    if data.get("reason") == "loading":
        raise Unavailable(LOADING)
    if data.get("reason") == "date":
        raise Unavailable("未能确认事件管理器日期范围，请核对所选日期和网页时区后再核查")
    if data.get("reason") == "chart":
        raise Unavailable("购物图表未返回完整的分端小时数据，请核对网页加载情况后再核查")
    if data.get("reason") == "format":
        raise Unavailable(UNKNOWN)
    if data.get("reason") == "identity":
        raise Unavailable(NOT_READY)
    if data.get("reason") == "missing":
        raise Unavailable("所选日期未显示购物行，不能推断零事件")
    return chart(data, profile)


# Fixed interaction only. No arbitrary link, page code, credentials or raw network capture.
SCRIPT = r"""
const task=await createTaskSpace(input.task)
const page=task.page('p1')
const ok=async()=>page.evaluate(({business,pixel})=>{
 const u=new URL(location.href)
 return u.origin==='https://eventsmanager.facebook.com' &&
  ['dataset','pixel'].some(k=>u.pathname==='/events_manager2/list/'+k+'/'+pixel+'/overview') &&
  u.searchParams.get('business_id')===business && document.body.innerText.includes(pixel)
},input)
const label=day=>day.split('-').map((v,i)=>Number(v)+['年','月','日'][i]).join('')
const dayName=day=>new Date(day+'T12:00:00Z').toLocaleDateString('en-GB',
 {timeZone:'UTC',day:'numeric',month:'long',year:'numeric',weekday:'long'})
const shown=()=>page.evaluate(()=>[...document.querySelectorAll('[role=button]')]
 .map(x=>x.innerText.trim()).filter(s=>/^(?:(?:昨天|今天|过去 ?\d+ ?天)：)?\d{4}年\d{1,2}月\d{1,2}日(?: [–-] \d{4}年\d{1,2}月\d{1,2}日)?$/.test(s)))
let stage='loading'
async function load(){
 await page.goto("https://eventsmanager.facebook.com/events_manager2/list/pixel/"+input.pixel+"/overview")
 await page.waitForFunction(id=>location.origin!=='https://eventsmanager.facebook.com' ||
  (document.body.innerText.includes(id)&&document.body.innerText.includes('事件总数')&&
   [...document.querySelectorAll('[role=button]')].some(x=>/\d{4}年\d{1,2}月\d{1,2}日$/.test(x.innerText.trim()))),
  input.pixel,{timeout:18000})
 if(!await ok()) return {reason:'identity'}
 stage='date'
 const dates=await shown()
 if(dates.length!==1)return {reason:'format'}
 await page.click('role:button[name="'+dates[0]+'"]')
 await page.waitForFunction(()=>document.body.innerText.split('\n').some(s=>s.startsWith('时区：')),undefined,{timeout:5000})
 const valid=await page.evaluate(zone=>document.body.innerText.split('\n').includes('时区：'+zone),input.zone)
 if(!await ok())return {reason:'identity'}
 if(!valid)return {reason:'format'}
 const days=input.first===input.last?[input.first]:[input.first,input.last]
 for(const d of days)await page.click('role:button[name="'+dayName(d)+'"]')
 const expected=label(input.first)+' - '+label(input.last)
 await page.waitForFunction(e=>document.body.innerText.split('\n').includes(e),expected,{timeout:4500})
 if(!await ok())return {reason:'identity'}
 await page.click('role:button[name="更新"]')
 const goal=days.map(label).join(' – ')
 await page.waitForFunction(g=>[...document.querySelectorAll('[role=button]')].some(x=>x.innerText.trim()===g),goal,{timeout:12000})
 if(!await ok())return {reason:'identity'}
 stage='chart'
 const row='text="购物"'
 try{await page.waitForSelector(row,{timeout:11000})}catch{return {reason:'missing'}}
 await page.click(row)
 // Other panels and a partial render must not satisfy the readiness check.
 await page.waitForFunction(()=>{
  const list=[...document.querySelectorAll('[role=region] table')]
   .filter(t=>t.closest('[role=listitem]')?.innerText.split('\n')[0]==='购物')
  if(list.length!==1||list[0].rows.length!==3)return false
  const [x,...series]=[...list[0].rows]
  const labels=series.map(r=>r.cells[0]?.textContent.trim())
  return x.cells.length>1&&x.cells.length<=51&&[x,...series].every(r=>
    r.cells.length===x.cells.length&&[...r.cells].slice(1).every(c=>/^\d{1,12}$/.test(c.textContent.trim())))&&
    labels.includes('browserProcessedCount')&&labels.includes('serverProcessedCount')
 },undefined,{timeout:13000})
 const tables=await page.evaluate(()=>[...document.querySelectorAll('[role=region] table')]
  .filter(t=>t.closest('[role=listitem]')?.innerText.split('\n')[0]==='购物')
  .map(t=>[...t.rows].map(r=>[...r.cells].map(c=>c.textContent.trim()))))
 if(tables.length!==1||tables[0].length!==3||!await ok()||(await shown()).join('')!==goal)return {reason:'format'}
 const [x,...series]=tables[0]
 const b=series.find(r=>r[0]==='browserProcessedCount'),s=series.find(r=>r[0]==='serverProcessedCount')
 if(!b||!s||x.length<2||x.length>51||x.length!==b.length||x.length!==s.length||
    ![x,b,s].every(a=>a.slice(1).every(v=>/^\d{1,12}$/.test(v))))return {reason:'format'}
 return {rows:x.slice(1).map((v,i)=>[+v,+b[i+1],+s[i+1]])}
}
let result
try{result=await load()}catch{
 const login=await page.evaluate(()=>location.origin!=='https://eventsmanager.facebook.com'||
  /^\/(login|checkpoint)([./]|$)/.test(location.pathname)||
  !!document.querySelector('form[action*="login"]')).catch(()=>false)
 result={reason:login?'identity':stage}
}
await task.finish({keep:[]})
console.log('FPA_ROWS '+JSON.stringify(result))
"""
