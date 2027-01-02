"""Narrow, explainable operations on trusted private conversations. Unmatched text stays with the model."""

import json
import re

from . import desk, desk_flow, experience

_DAY = r"(?:今天|明天|后天|下周[一二三四五六日天]|周[一二三四五六日天]|星期[一二三四五六日天]|\d{4}-\d{2}-\d{2})"
_WATCH = re.compile(
    r"(?:请|麻烦)?(?:帮我|给我)?(?:在)?("
    + _DAY
    + r"[^，,。！？]{0,18}?)?(?:，|,)?(?:请)?(?:帮我|给我)?(提醒我(?:再)?|盯一下|盯着|跟进一下|跟进|跟踪一下|跟踪)(.*)"
)
_PICK = re.compile(r"(?:就|选)?第([一二三四五六七八九1-9])(?:个|份|项|条|件|张)")
_REF = re.compile(
    r"^(?:(?:请|麻烦|帮我|看看|查查|一下|刚才|刚刚|上次|之前|那个|那份|那张|这个|这份|这张|这件|最后|关于|的|我交代的|你做的|你发的|把|我的|，|,| )+)"
)


# Keep compound requests and negations on the conversation path.
_LOOKUP = re.compile(
    r"(?:(?:请问|请|麻烦|帮我|在)\s*)*(?:"
    r"(?:知识库|KM)\s*(?:里|中)?\s*[，,]?\s*(?:有没有|查一下|查查|查询|搜一下|找一下|搜索|看看|查)|"
    r"(?:查一下|查查|查询|搜一下|找一下|搜索|看看|查)\s*(?:知识库|KM)\s*(?:里|中)?\s*的?)"
    r"\s*[：:]?\s*(?:有没有)?\s*(?:关于|有关)?\s*(.+)", re.I,
)


def lookup_term(text):
    if re.search(r"如果|假如|不要|不用|不必|发给|并(?:且|生成|发|做|写|整理|汇总|转给|告诉|回复)|"
                 r"再(?:生成|发|做|写|整理|汇总|转|告诉|回复)|然后|接着|顺便|同时|另外", text):
        return None
    match = _LOOKUP.fullmatch(text)
    if not match:
        return None
    term = re.sub(r"(?:的资料|的内容|的信息|相关资料|相关信息|相关内容)$", "", match[1]).strip(' “”"')
    if term.strip("里中的") and len(term) <= 64 and not re.search(r"[，,。；;！!？?、]", term):
        return term


_CASE_WATCH = r"(?:盯着|关注|跟进|盯一下|留意).{0,36}(?:的消息|的回复|飞书私聊|飞书消息|的来信)"
# "全程/持续跟进" is an explicit owner request, but a query about its progress is not.
_CASE_FULL = (
    r"(?:全程|持续|一直)(?:地)?(?:跟进|跟踪|关注|盯着|盯一下|留意)"
    r"(?![^，。！？]{0,4}(?:得)?(?:怎么样了|怎么样|怎样|如何|进度如何|进展如何|到哪了|到哪一步|"
    r"什么程度|办完了吗|做好了吗|做完了吗|处理完了吗|交付了吗|什么情况))"
)
_CASE_ASSIGN = r"^(?:请|麻烦|帮我|给我|你)+(?:全程|持续|一直)?跟进(?:一下)?[^，。！？?]{1,60}(?:进展|进度)[。！! ]*$"
CASE_INTENT = _CASE_WATCH + "|" + _CASE_FULL + "|" + _CASE_ASSIGN
# Shared with the workbench JS. Keep it free of Python-only regex syntax.
CASE_CANCEL = (
    r"不必|不要|不需要|无需|没必要|不打算|没打算|不跟进|暂停|停止|别再|取消|"
    r"不用|不再|别盯|先别|暂不|暂时不|暂时别|不想|"
    r"别(?:再|盯|跟进|跟|管|关注|全程|持续|一直|去)|"
    r"已(?:经)?(?:办结|解决|处理完|完成|结束)|办结了|解决完了|处理完了"
)


_CASE_UNSAFE = (
    r"""["'“”‘’「」『』《》]|如果|假如|假设|要是|一旦|能否|是否|例如|转述|原话|据说|听说|"""
    r"(?:同事|对方|有人|用户|他|她).{0,6}(?:说|让我|要求)|"
    r"发给|发到|发群|转发|发送|回复对方|替我回复|外发|删除|付款|转账|下单|然后|顺便|同时|另外"
)
CASE_CANCEL += "|" + _CASE_UNSAFE
_PROGRESS = r"进度|进展|到哪一步|到哪了|什么情况|怎么样了|进展如何"
_DIRECTIONS = {
    "pause": r"暂停|停一下|停一停|挂起|放一放",
    "finish": r"结束掉?|到此为止|关掉",
    "recheck": r"重新核查|复验|复核|再(?:帮我)?(?:核对|核实|核查|查|确认)(?:一次|一遍|一下)?",
    "progress": _PROGRESS,
}


def case_command(text):
    """A local lookup hint only. A match never authorizes work or selects the newest case."""
    s = re.sub(r"\s+", "", text.strip()).rstrip("。！!？?.")
    if not s or len(s) > 180 or re.search(_CASE_UNSAFE, s):
        return "", ""
    s = s.replace("不用再跟了，关掉", "关掉").replace("放一放，先不推进", "放一放")
    if re.search(r"别|不要|不用|不必|不能|无需|取消|先不|暂不|不想|不许|不再|还没|"
                 r"提醒|新建|告诉我|汇报|报告|生成|整理|制作|分析|导出|计划|执行|[吗呢]$", s):
        return "", ""
    matches = [(op, pattern) for op, pattern in _DIRECTIONS.items() if re.search(pattern, s)]
    if re.search(_CASE_ASSIGN, text.strip()) and not re.search(
            r"查看|查一下|现在|目前|看看|看下|上次|之前|跟进的进展|跟进的进度", text):
        return "", ""
    if len(matches) != 1:
        return "", ""
    op, pattern = matches[0]
    if op != "progress" and (re.search(r"[？?]", text) or re.search(r"怎么|为什么|能不能|可不可以", s)):
        return "", ""
    if op == "pause" and s in ("停一下", "停一停", "暂停", "先停一下"):
        return "", ""
    if op == "finish" and not re.search("跟进|协助|这件事|那件事", s):
        return "", ""
    hint = re.sub(pattern, "", s)
    hint = re.sub(r"等我回来再说|上次说的|请问|麻烦|帮我|请|查一下|看看|看下|看一下|刚才|之前|上次|"
                  r"查看|目前|现在|后来|一直|这件事|那件事|[这那][个项份]|全程|持续|跟进|协助|一下|正式|暂时|"
                  r"如何|情况|到哪|一次|一遍|[，,的把吧了]", "", hint)
    return op, re.sub(r"^先|先$", "", hint)


def case_guide(db, scope, text, now):
    from .casework import stage, work

    op, hint = case_command(text)
    choices = []
    if op:
        for c in db.execute("""SELECT * FROM desk_case WHERE scope=? AND state='active'
                               AND expires>? ORDER BY created DESC""", (scope, now)):
            if hint and experience.normalize(hint) not in re.sub(r"\s+", "", experience.normalize(c["objective"])):
                continue
            jobs = work(db, c)
            label = ("读取受阻" if c["problem"] else "到时间复验" if c["due"] and c["due"] <= now
                     else stage(db, c, jobs) or "跟进中")
            choices.append(dict(id=c["id"], revision=str(c["revision"]), stage=label))
    return dict(op=op, choices=choices)


def owner_plan(text, parent):
    plan = classify(text)
    if parent or (plan and plan[0] != "进展"):
        return plan
    op, _ = case_command(text)
    if op and len(text) <= 320:
        return ["已有协助", text, plan]
    return plan


def classify(text):
    text = text.strip()
    if not text or len(text) > 500:
        return
    s = text.rstrip("。.！!？? ").strip()
    if re.search(CASE_INTENT, s) and not re.search(CASE_CANCEL, s) and not case_command(text)[0]:
        return ["飞书跟进", s]
    if re.fullmatch(
        r"(?:今天|现在|我|还有|今天我|目前|帮我看看今天|今天还有|目前还有)?(?:有什么|有哪些|哪些|有什么事|哪些事|什么事|什么|有啥|有哪几件事|有啥事)?(?:事情|事|任务)?(?:等我决定|需要我(?:处理|确认|关注|决定|跟进|做)|待办|要处理|要我处理|要我做|要跟进)(?:的事|的事情|的任务|吗|呢)?",
        s,
    ) or s in (
        "今天忙什么",
        "今天先做什么",
        "今天做什么",
        "我的工作台",
        "看看工作台",
        "看看待办",
        "今天有什么事",
        "有哪些待办",
        "我还有哪些待办",
        "今天有哪些事",
        "还有哪些事没做完",
    ):
        return ["今日重点", ""]
    if s in ("我教过你什么", "你记住了哪些经验", "看看工作经验", "有哪些经验", "我的经验"):
        return ["经验", ""]
    term = lookup_term(s)
    if term:
        return ["查证", term]
    m = _PICK.fullmatch(s)
    if m:
        return ["选择", str("一二三四五六七八九".find(m[1]) + 1 or int(m[1]))]
    if re.search(
        r"进度|进展|怎么样了|到哪了|到哪一步|做到哪|办完了吗|做好了吗|做完了吗|处理完了吗|交付了吗|什么情况了",
        s,
    ) and not re.search(r"生成|制作|整理|分析|导出|执行|撤销|取消|不要", s):
        if re.search(r"(?:进展|进度)(?:报告|汇报|表|文件|管理|安排|计划)", s):
            return
        prefix = re.split(
            r"(?:做得|办得|处理得|进展|进度|到哪|做到哪|怎么样了|做完了吗|做好了吗|处理完了吗|办完了吗|交付了吗|什么情况了)",
            s,
        )[0]
        return [
            "进展",
            re.sub(r"(现在|目前|已经|到哪|的|在|进行|做|进度| )+$", "", _REF.sub("", prefix)),
        ]
    # Questions, negation, quoted statements and conditional language never authorize a mutation.
    if re.search(
        r'[？?]|不要|不用|先别|别再|不能|取消|没通过|假如|如果|能否|是否|他说|她说|可以吗|别帮|还没|还未|别记|不同意|暂不|不想|建议你|例如|帮我写|怎么|怎样|示例|[吗呢吧]$',
        text.rstrip("。！!"),
    ):
        return
    if re.search(
        r"上次|上回|昨天|刚才说|之前|曾经|当时|原来|别把|能不能|还不|一旦|是不是|要是|先不|暂时|可能|用户说|例如|假设|不许|据说|问下|问问|听说|转述|上周|下次再",
        s,
    ):
        return
    # Only literal values inside a proposed format may be quoted. They can
    # create a private draft, never confirm, cancel, reschedule or accept.
    quotes = r'[「」“”"『』]'
    quoted = re.search(quotes, text)
    if quoted:
        values = r'(?:「[\w .-]{1,24}」|“[\w .-]{1,24}”|"[\w .-]{1,24}"|『[\w .-]{1,24}』)'
        if re.search(quotes, re.sub(r"(?:写|标为|注明|代号|标题|前缀|字段|格式|开头)" + values, "", text)):
            return
    revision = re.fullmatch(
        r"(?:以后|今后)(.{2,30}?(?:对账|核账|周报|汇总表|简报|退款统计))(?:时)?[，, ]*(?:统一|一律|都|要|请|改为|改成|应该)?(按.{2,160})",
        s,
    )
    if revision:
        return ["起草", revision[1], revision[2]]
    if s in (
        "以后也这么做",
        "以后也这么算",
        "以后就按这个办",
        "今后都这样做",
        "以后都这样处理",
        "就这么记",
        "以后都按这个来",
        "确认这个经验",
    ):
        return ["采用", ""]
    if s == "确认改用新做法":
        return ["换用", ""]
    if s in ("只用这一次", "仅本次", "只用这次", "这次就好"):
        return ["仅本次", ""]
    m = re.fullmatch(
        r"(?:请记住[，,：:]?)?(?:以后|今后|下次)(?:做|处理)?(.{2,26}?)(?:时|[，,：:])(?:[，,])?(.{3,260})",
        s,
    )
    if m and experience.infer_topic(m[1]):
        return ["起草", m[1].strip(), m[2].strip()]
    m = re.fullmatch(
        r"(.{2,26}?(?:对账|周报|汇总表|简报|退款统计))(?:时)?(?:以后|今后|下次)(.{3,260})", s
    )
    if m:
        return ["起草", m[1], m[2]]
    if quoted:
        return
    m = re.fullmatch(
        r"(?:我看过了[，,]?|已核对[，,]?|我确认[，,]?)?([^，,。]{0,45}?)(?:可以验收了?|验收通过|确认验收|确认收货|我验收了|确认没问题了?)",
        s,
    )
    if m and not re.search(r"不|没验|待|未|再|后|打算|准备|等|否|通知|让|说|确认收货", s):
        return ["验收", _REF.sub("", m[1])]
    m = re.fullmatch(r"([^，,]{0,35}?)(?:退回修改|退回重做|退回)[，,：: ]+(.{1,200})", s)
    if m and not re.search(
        r"不|没|拟|已|待|未|再|后|打算|准备|等|否|通知|让|说|要求|希望|曾|先|被", m[1]
    ):
        return ["退回", _REF.sub("", m[1]), m[2]]
    m = re.fullmatch(
        r"(?:帮我|请)?(?:把)?(.{1,50}?)(?:已经补齐了?|已补齐了?|都收到了|跟进完了|已经办完了|已办结|不用再跟进了|已经解决了|已解决|已完成跟进)",
        s,
    )
    if m:
        key = _REF.sub("", m[1])
        if not key or key in ("这个", "那个", "它", "他", "她"):
            return
        return ["完成跟进", key]
    m = _WATCH.fullmatch(s)
    if m and m[3]:
        title = re.sub(r"^(?:跟进一下|跟进|再看看|看看|一下|[ ，,])+", "", m[3]).strip()
        if m[2].startswith("提醒我") and (not m[1] or not re.match(r"(?:跟进|再看看|看看)", m[3])):
            return
        if title and not re.search(r"汇报|报告|流程|怎么|方法|计划书", title):
            return ["跟进事项", title, (m[1] or "").strip(), m[2].startswith("提醒我")]
    if s in ("把这次的做法记下来", "把这次经验记下来", "帮我总结一下这次的经验", "记住这次的做法"):
        return ["提炼", ""]


def remember(db, scope, plan, now):
    db.execute(
        "INSERT OR REPLACE INTO desk_dialog VALUES(?,?,?)",
        (scope, json.dumps(plan, ensure_ascii=False), now + 600),
    )


def candidates(db, scope, chat, plan, parent=None):
    what, hint = plan[:2]
    generic = hint in (
        "",
        "事",
        "事情",
        "任务",
        "工作",
        "件事",
        "这件事",
        "结果",
        "交付",
        "文件",
        "进展",
        "跟进",
    )
    if what == "完成跟进":
        rows = db.execute(
            "SELECT id,title,created AS version FROM desk_follow WHERE scope=? AND closed IS NULL ORDER BY id DESC",
            (scope,),
        )
    elif what in ("采用", "仅本次"):
        rows = db.execute(
            "SELECT id,topic AS title,created AS version FROM desk_method WHERE scope=? AND state='draft' ORDER BY id DESC",
            (scope,),
        )
    else:
        rows = db.execute(
            """SELECT c.card_no AS id,t.title,t.attempts AS version,t.id AS tid,t.origin_mid,t.state
                FROM tasks t JOIN cards c ON c.task_id=t.id LEFT JOIN desk_local l ON t.id=l.task_id
                WHERE t.chat_id=? AND (l.task_id IS NULL OR l.scope=?) AND t.state!='cancelled'
                ORDER BY t.created_at DESC""",
            (chat, scope),
        )
    options = []
    for r in rows:
        if parent:
            if "tid" not in r.keys():
                continue
            if (
                r["origin_mid"] != parent
                and not db.execute(
                    """SELECT 1 FROM task_messages WHERE task_id=? AND message_id=?
               UNION SELECT 1 FROM work_delivery w JOIN outbox o ON w.row_id=o.row_id
               WHERE w.task_id=? AND w.attempt=? AND o.reply_id=?""",
                    (r["tid"], parent, r["tid"], r["version"], parent),
                ).fetchone()
            ):
                continue
        if (
            what in ("验收", "退回")
            and not parent
            and generic
            and (
                r["state"] != "done"
                or desk._review(db, scope, {"id": r["tid"], "attempts": r["version"]})
            )
        ):
            continue
        if not generic:
            name = experience.normalize(r["title"])
            if hint in ("表", "报表", "表格"):
                if not re.search("表|csv|xlsx|对账", name):
                    continue
            elif experience.normalize(hint) not in name:
                continue
        options.append([r["id"], r["version"], r["title"]])
    return options


def execute(
    store,
    db,
    home,
    owner,
    chat,
    plan,
    mid,
    now,
    *,
    parent=None,
    created_ms=None,
    selected=None,
    web=False,
):
    scope = experience.scope_key(owner, chat)
    created = created_ms or int(now * 1000)

    def run(op, arg):
        return desk.respond(store, db, home, owner, chat, (op, arg), mid, now, created)

    action = plan[0]
    if action == "已有协助":
        if plan[2] and not re.search("跟进|协助", plan[1]) and (
            candidates(db, scope, chat, plan[2], parent)
            or db.execute("SELECT 1 FROM desk_dialog WHERE scope=? AND expires>?", (scope, now)).fetchone()
        ):
            return execute(store, db, home, owner, chat, plan[2], mid, now, created_ms=created)
        guide = case_guide(db, scope, plan[1], now)
        rows = guide["choices"]
        if not rows:
            if plan[2]:
                return execute(store, db, home, owner, chat, plan[2], mid, now, created_ms=created)
            return "未匹配到正在跟进的飞书协助。请带上原目标中的关键词，或从工作台选择事项。没有派活。"
        if guide["op"] == "progress":
            return ("匹配到 %d 件飞书协助。" % len(rows) +
                    "、".join(x["stage"] for x in rows[:5]) + "。请到工作台查看对应事项和依据。")
        db.execute("DELETE FROM desk_case_intent WHERE scope=? AND expires<=?", (scope, now))
        saved = db.execute("INSERT OR IGNORE INTO desk_case_intent VALUES(?,?,?)",
                           (scope, plan[1], now + 86400)).rowcount
        return ("匹配到 %d 件飞书协助。" % len(rows) +
                ("请在工作台核对目标和操作。" if saved else "工作台已有待确认请求，请先核对。") +
                "尚未改变跟进或授权。")
    if action == "飞书跟进":
        db.execute("DELETE FROM desk_case_intent WHERE scope=? AND expires<=?", (scope, now))
        if not db.execute("INSERT OR IGNORE INTO desk_case_intent VALUES(?,?,?)",
                          (scope,plan[1][:320],now+86400)).rowcount:
            return "工作台有待确认的跟进请求，请先确认或忽略。新请求未派活。"
        return "已在本机收件箱准备跟进。请点「跟进飞书」选中同事和原始需求，确认前不会读取对方消息或派活。"
    pending = db.execute(
        "SELECT plan FROM desk_dialog WHERE scope=? AND expires>?", (scope, now)
    ).fetchone()
    if not web:
        db.execute("DELETE FROM desk_dialog WHERE scope=?", (scope,))
    if action in ("今日重点", "经验", "查证"):
        return run(action, plan[1])
    if action == "跟进事项":
        return desk_flow.follow(
            db, scope, mid, created / 1000, plan[1], plan[2], notify=plan[3] and not web
        )
    if action == "起草":
        prior = db.execute(
            """SELECT id,body,state FROM desk_method WHERE scope=? AND topic_key=?
                       AND state IN ('active','draft')""",
            (scope, experience.normalize(plan[1])),
        ).fetchone()
        if prior and prior["state"] == "active" and not web:
            if prior["body"] == plan[2]:
                return "这条做法已经生效，未重复保存。"
            remember(db, scope, {"replace": [prior["id"], plan[2]]}, now)
            return "要把「%s」改为「%s」吗？回复「确认改用新做法」生效。未确认前保留原规则。" % (
                plan[1],
                plan[2],
            )
        result = experience._new(db, scope, mid, now, plan[1], plan[2])
        if result.startswith("草稿"):
            created_id = db.execute(
                "SELECT id,created FROM desk_method WHERE scope=? AND source=?", (scope, mid)
            ).fetchone()
            if not web:
                remember(db, scope, {"draft": list(created_id)}, now)
            return (
                result.split("尚未生效")[0]
                + "这条做法仅在本机生效。确认请说「以后也这么做」，或说「只用这一次」。"
            )
        return result
    if action == "换用":
        current = json.loads(pending["plan"]) if pending and not web and not parent else {}
        if "replace" not in current:
            return "没有刚刚提出的修订，未改变已有经验。"
        no, body = current["replace"]
        row = db.execute(
            "SELECT * FROM desk_method WHERE id=? AND scope=? AND state='active'", (no, scope)
        ).fetchone()
        if not row:
            return "原做法已变化，请重新核对。"
        run("纠正经验", "E%d " % no + body)
        newer = db.execute(
            "SELECT id FROM desk_method WHERE previous=? AND scope=? AND source=?", (no, scope, mid)
        ).fetchone()
        if not newer:
            raise ValueError("修订没有保存。")
        return run("确认经验", "E%d" % newer["id"])
    if action == "选择":
        if not pending or web or parent:
            return "没有可继续的选择，请说明是哪件事。"
        old = json.loads(pending["plan"])
        if "choices" not in old:
            return "请说明是哪项工作，没有修改。"
        n = int(plan[1])
        if not 1 <= n <= len(old["choices"]):
            return "这个选项不存在，请重新说明任务。"
        plan = old["operation"]
        action = plan[0]
        selected = old["choices"][n - 1]
    if action in ("采用", "仅本次") and not selected:
        if not pending or "draft" not in json.loads(pending["plan"]):
            return "没有刚刚提议的做法，未改变已有经验。请在工作经验中核对。"
        selected = json.loads(pending["plan"])["draft"]
    options = candidates(db, scope, chat, plan, parent)
    if (
        not selected
        and not parent
        and pending
        and not plan[1]
        and action in ("提炼", "进展")
        and not web
    ):
        selected = json.loads(pending["plan"]).get("focus")
    if selected is not None:
        options = [o for o in options if o[:2] == selected[:2]]
    if not options:
        return "没有找到能对应的本轮记录。请带上名称，或打开工作台核对，没有修改。"
    if len(options) > 1 or (
        action == "完成跟进"
        and plan[1] in ("事", "任务", "工作", "事情", "这件事", "跟进")
        and not selected
    ):
        if not web:
            remember(db, scope, {"operation": plan, "choices": options[:5]}, now)
        lines = ["有多条记录，你指哪一条？" if len(options) > 1 else "是要办结这件事吗？"] + [
            "%d. %s" % (i + 1, desk.short_text(o[2], 55)) for i, o in enumerate(options[:5])
        ]
        return "\n".join(
            lines + ["请打开对应的详情。" if web else "请在十分钟内说「第一个」或「第二个」等。"]
        )
    no, _, title = options[0]
    if action == "进展":
        result = run("复盘", str(no))
        if not web:
            remember(db, scope, {"focus": options[0][:2]}, now)
        return result
    if action == "提炼":
        return run("沉淀", str(no) + " " + (experience.infer_topic(title) or desk.short_text(title, 36)))
    if action in ("采用", "仅本次"):
        return run("确认经验" if action == "采用" else "停用经验", "E%d" % no)
    if action == "完成跟进":
        return run(action, "F%d" % no)
    return run(action, str(no) + (" " + plan[2] if action == "退回" else ""))
