"""Local lessons. Evidence selects checks, never a free-text fragment from the source."""

import re
import uuid
from collections import Counter
import time

from . import experience


_PIXEL = r"(?<![a-z])(?:pixel|capi|conversions api)(?![a-z])|像素[事件回传]"
_PIXEL_CONTEXT = "事件|回传|埋点|购买|归因|去重|上报|转化|异常|故障"


def methods(text):
    text = experience.normalize(text)

    def has(pattern):
        return re.search(pattern, text)

    pixel = has(_PIXEL)
    if pixel and has(_PIXEL_CONTEXT):
        yield (
            "Pixel 事件核查",
            (
                "按站点、事件名和观察时间分开核查。先查浏览器 Pixel 的购买事件，再查服务端 CAPI 的接收与诊断。"
                "用同一测试订单和事件标识核对两端去重，分别记录未查、异常和已复验。单端恢复后仍要复验原购买路径。"
            ),
        )
    if has("归因|roas|广告转化") and (pixel or has("广告|投放|订单|转化")):
        yield (
            "广告归因",
            (
                "先核对投放目标、归因窗口、时区和订单口径。分开验证事件接收、去重和广告平台认领。"
                "订单渠道 web 不能单独排除广告，报表缺值先查权限与延迟。记录未验证项与下次复核时间。"
            ),
        )
    if has(
        r"(?:结账|checkout|直接购买).{0,12}(?:故障|失败|异常|复验|打不开)|(?:复验|修复).{0,8}(?:结账|checkout|直接购买)"
    ):
        yield (
            "结账故障",
            (
                "按原站点、设备和入口复现，分别记录替代路径与原路径的结果。"
                "能从购物车结账或总转化率回升都不足以证明原入口恢复。复验原路径后再判断。"
            ),
        )
    if has("对账|核账") and has("退款|币种|净额|账单明细"):
        yield (
            "对账",
            "先统一时区、币种和订单状态，分列已支付、退款与净额。抽样回查明细，列明差异和未覆盖的时间段。",
        )
    if has("留资|leads") and has("来源|广告|注册|线索|口径"):
        yield (
            "留资核查",
            "先区分注册、表单提交与平台归因线索，再对齐站点、时间和去重口径。按授权核实汇总来源，不用客户明细替代。",
        )
    if has("投放|广告") and has("新客|引流|成交") and has("复盘|目标|计划|波动"):
        yield (
            "投放复盘",
            "先查投放计划和验证目标。引流与成交分开看，缺失目标会改变结论时再追问。同期波动不能直接判定因果。",
        )


# Two fixed candidates that may be added from a real read-only receipt. They only
# describe the shape of a check: no reading, account, identifier or model wording
# ever enters the text, so a hostile metric or error cannot rewrite the method.
PIXEL_SPLIT = (
    "Pixel 分端核查",
    "仅在本人授权范围内只读核查。分别查看接口统计的 Purchase 与事件管理器的浏览器 Purchase、"
    "服务端接收，按站点、事件、业务日逐端记录读数与缺失原因。两端数字不可相加，"
    "也不能据此声称已去重或数量一致。缺一端时标记未查，补齐授权或读数后再复验。",
)
ADS_PURCHASE = (
    "广告购买口径",
    "仅在本人授权范围内只读核对。先确认所选广告账户与业务时区，再区分指定网站购买字段与购买、"
    "全渠道口径，按账户逐一核对。缺少购买字段的账户标记缺字段，不记为零，也不跨口径相加或替换。"
    "保留口径、账户与缺失项供本人复核。",
)
EVIDENCE_TOPICS = (PIXEL_SPLIT[0], ADS_PURCHASE[0])


def readings(record):
    """Only the fixed read-only tool rows count as readings. Anything else is prose."""
    from .case_diagnosis import NAMES

    rows = record.get("business")
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        tool, metrics, error = row.get("tool"), row.get("metrics"), row.get("error")
        if not isinstance(tool, str) or tool not in NAMES or not isinstance(metrics, dict) or not isinstance(error, str):
            continue
        out.append((tool, metrics, error))
    return out


def _count(value):
    # `True` is an int in Python but never a reading. Strings and floats are not counts.
    return type(value) is int and value >= 1


def evidence_methods(record):
    """Candidates justified by this round's readings alone, in a fixed safe wording."""
    rows = readings(record)
    found = []
    if any(
        "缺统计权限" in error or "缺少购买事件记录" in error
        for tool, _, error in rows
        if tool == "pixel"
    ) and any(
        _count(metrics.get("浏览器 Purchase")) and _count(metrics.get("服务端 Purchase"))
        for tool, metrics, _ in rows
        if tool == "manager"
    ):
        found.append(PIXEL_SPLIT)
    for tool, metrics, _ in rows:
        if tool != "ads" or not _count(metrics.get("有效账户")):
            continue
        if any(
            isinstance(key, str) and _count(value)
            and re.fullmatch(r"购买字段缺失账户|(?:账户[1-9][0-9]*·)?(?:普通购买参考|全渠道购买参考)", key)
            for key, value in metrics.items()
        ):
            found.append(ADS_PURCHASE)
            break
    return found


_THEME_HINTS = {
    experience.normalize(PIXEL_SPLIT[0]): (_PIXEL, r"购买|purchase|分端|两端|服务端|浏览器"),
    experience.normalize(ADS_PURCHASE[0]): (r"广告|投放|ads|meta", r"购买|口径|字段"),
}


def theme_related(topic, text):
    """Confirmed evidence themes keep their own narrow trigger; unrelated ads/pixel stay out."""
    if topic.endswith(_ROUTES):
        subject = domain(text)
        return bool(subject and topic in (subject + suffix for suffix in _ROUTES))
    hints = _THEME_HINTS.get(experience.normalize(topic))
    if not hints:
        return False
    text = experience.normalize(text)
    return all(re.search(pattern, text, re.I) for pattern in hints)


# Only labels from this vocabulary may be carried between turns. They describe
# what to verify, never whether a system is healthy or a person approved it.
SIGNALS = (
    (r"权限|授权|只读|401|403", "授权范围"),
    (r"时区|时间窗|观察期|归因窗口", "时间口径"),
    (r"对照组|基线|同比|环比|上周同期", "对照基线"),
    (r"浏览器|browser|pixel", "浏览器事件"),
    (r"服务端|服务器|capi|server.side", "服务端回传"),
    (r"订单号|抽样|样本|逐笔", "样本回查"),
    (r"事件标识|去重|event[_ ]?id", "去重依据"),
    (r"延迟|滞后|次日|隔夜", "延迟观察"),
    (r"复验|复测|回归验证", "原路径复验"),
)
_SIGNALS_BY_DOMAIN = {
    "Pixel 事件核查": (0, 1, 3, 4, 5, 6, 7, 8),
    "广告归因": (0, 1, 2, 5, 6, 7, 8),
    "留资核查": (0, 1, 2, 5, 6, 7),
    "投放复盘": (0, 1, 2, 5, 7),
    "对账": (0, 1, 5, 7),
    "结账故障": (0, 2, 5, 8),
}


def cues(topic, text):
    matches = []
    for index in _SIGNALS_BY_DOMAIN.get(topic, ()):
        pattern, label = SIGNALS[index]
        hit = re.search(pattern, text, re.I)
        if hit:
            matches.append((hit.start(), label))
    return [label for _, label in sorted(matches)]


def with_cues(body, labels):
    selected = list(dict.fromkeys(labels))
    return body + (
        " 同类案例依次提到" + "、".join(selected) + "。" if len(selected) >= 2 else ""
    )


ORIGINS = {
    "case": "飞书协助核查",
    "close": "协助办结",
    "dsh": "本人指定的 DSH 会话",
    "work": "本机执行结果",
    "accept": "本人验收",
    "effect": "本人效果复验",
    "manual": "本人办结依据",
    "gap": "本机任务受阻",
    "return": "本人退回",
    "desk": "工作台",
}


def origin(source):
    if source.startswith("dsh:") and source.split(":")[1].isdigit():
        return "本人指定的 DSH 会话 · 核对 %s 轮" % source.split(":")[1]
    return ORIGINS.get(source.partition(":")[0], "本人私聊")


def propose(db, scope, source, pairs, now, *, card=None, attempt=None):
    """At most one live version per subject. Never resurrect an ignored revision."""
    count = 0
    for topic, body in dict(pairs).items():
        if db.execute(
            """SELECT 1 FROM desk_method WHERE scope=? AND
                (body=? OR topic_key=?)""",
            (scope, body, experience.normalize(topic)),
        ).fetchone():
            continue
        experience._new(
            db,
            scope,
            source + ":" + uuid.uuid4().hex,
            now,
            topic,
            body,
            card=card,
            attempt=attempt,
        )
        count += 1
    return count


def capture_allowed(*texts):
    from .knowledge_miner import filter_hits

    return not any(filter_hits(text) for text in texts)


# Only a controlled vocabulary and the order of recorded calls can enter a draft.
_DOMAINS = (
    ("购买事件", r"pixel|capi|购买|purchase"),
    ("广告成效", r"广告|投放|归因|roas"),
    ("访问流量", r"ga4|会话数|访问量|流量"),
    ("库存核对", r"库存|备货|补货"),
    ("线索核对", r"leads|留资|线索数"),
    ("订单履约", r"订单|履约|发货"),
)
_PATHS = {"orders": "店铺新建订单", "ads": "广告认领", "manager": "购物图表",
          "pixel": "事件接口", "events": "站点汇总", "ga4": "分析属性日汇总",
          "traffic": "广告主账户流量"}
_ROUTES = ("取证方法", "受阻复查", "执行复查")


def domain(text):
    return next((label for label, pattern in _DOMAINS if re.search(pattern, text, re.I)), "")


def investigation_methods(record, prompt):
    from .gateway_tools import SOURCES

    rows = readings(record)
    subject = domain(prompt)
    if not subject or not any(key in SOURCES for key, _, _ in rows):
        return []
    result = []
    sources = list(dict.fromkeys(
        _PATHS.get(key, SOURCES.get(key, "本人授权的业务汇总")) for key, metrics, _ in rows
        if key != "compare" and any(type(n) is int and n >= 0 for n in metrics.values())
    ))
    if record["state"] == "done" and len(sources) >= 2:
        result.append((subject + _ROUTES[0], "核对" + subject + "时，上次取得读数的顺序为"
                       + "、".join(sources) + "。仅参考取证顺序，每次重新核对授权、资产和日期。"
                       "同源报告不能视为独立验证。按原目标复验，缺失不作零，不能凭相等认定恢复。"))
    issues = []
    for key, metrics, error in rows:
        if not error or key == "compare":
            continue
        if "未提供" in error or "权限" in error or "授权" in error or "凭据" in error:
            hint = "先核对本人授权、目录和版本，不借用其他身份"
        elif "报表行" in error or "缺少" in error:
            hint = "区分空报表、缺字段与明确零，分开核对日期和延迟"
        elif "超时" in error or "限流" in error:
            hint = "等待服务恢复再按原范围复验，避免连续重试"
        else:
            hint = "核对连接和报表口径，无法确认覆盖时保留未知"
        issues.append(_PATHS.get(key, SOURCES.get(key, "业务汇总")) + "需复查，" + hint)
    if issues:
        result.append((subject + _ROUTES[1], "上次遇到以下取证缺口。" +
                       "。".join(list(dict.fromkeys(issues))[:3]) +
                       "。再次遇到同类情况才适用。对照期不能代替目标日，未解决时交本人判断。"))
    return result


def resolution(db, scope, text, now, card, attempt):
    if not capture_allowed(text):
        return 0
    return propose(db, scope, "manual", methods(text), now, card=card, attempt=attempt)


def work_result(db, task, record, now):
    blocked = record.get("state") == "blocked" and record.get("kind") in (
        "tool_unverified", "input", "stalled", "incomplete")
    if not blocked and record.get("state") != "done":
        return
    row = db.execute(
        """SELECT l.scope,l.parent,l.request,c.card_no FROM desk_local l JOIN cards c ON c.task_id=l.task_id
                        WHERE l.task_id=?""",
        (task["id"],),
    ).fetchone()
    if not row:
        return
    # Only a topic in the owner's task may qualify. Generated text cannot expand scope.
    prompt = task.get("card") or task["title"]
    if not capture_allowed(prompt, task["title"], record.get("answer")):
        return
    if blocked and record["kind"] != "tool_unverified":
        # Linked group investigations have their own acceptance-based learning.
        # A revoked follow-up can also surface as "input", never treat it as a business gap.
        if row["parent"] or row["request"].startswith("case-"):
            return
        subject = domain(prompt)
        if subject:
            step = {"input": "先核对已授权资料和缺少的业务口径，仍不明确时只问影响核查的问题",
                    "stalled": "先检查上次进度和已有产物，确认没有在途操作后再决定是否重试",
                    "incomplete": "先对照交付要求逐项检查缺少的证据和文件，补齐前保持未完成"}[record["kind"]]
            propose(db, row["scope"], "gap", [(subject + "执行复查", subject + "再次遇到同类受阻时，" + step + "。")],
                    now, card=row["card_no"], attempt=record["attempt"])
        return
    proposed = investigation_methods(record, prompt)
    if proposed:
        propose(db, row["scope"], "work", proposed, now, card=row["card_no"], attempt=record["attempt"])
    if blocked:
        return
    requested = dict(methods(prompt))
    answer = (record.get("answer") or "")[:16000]
    present = dict(methods(answer))
    pairs = [
        (k, with_cues(v, cues(k, answer)))
        for k, v in requested.items()
        if k in present
    ]
    # An ad-only task cannot create a Pixel lesson from an unrelated result.
    pixel = "Pixel 事件核查" in requested
    if pixel or "广告归因" in requested:
        pairs.extend(pair for pair in evidence_methods(record) if pixel or pair == ADS_PURCHASE)
    propose(
        db,
        row["scope"],
        "work",
        pairs,
        now,
        card=row["card_no"],
        attempt=record["attempt"],
    )


def summary(service, owner, methods, tips, catalog, mining):
    from . import desk_flow, knowledge_miner, knowledge_sync, personal

    cfg = knowledge_sync.read_config(service.home)
    bound = (
        cfg["enabled"]
        and cfg["open_id"] == owner
        and cfg.get("label")
        and not cfg.get("personal_pull")
    )
    allowed = bool(
        bound
        and mining["enabled"]
        and mining["authorized"]
        and not service.held()
        and personal.permits(service.home, "receive", owner)
    )
    stats = service.store.meta("miner_summary") if bound else None
    at = service.store.meta("miner_last_run_ms") if bound else None
    current = stats if stats and stats.get("at_ms") == at else {}

    def stamp(ms):
        return desk_flow.stamp(ms / 1000) if ms else ""

    counts = Counter(m["km"] for m in methods)
    return dict(
        cached=len(catalog),
        paths=sum(m["state"] != "retired" and m["topic"].endswith(_ROUTES[0]) for m in methods),
        gaps=sum(m["state"] != "retired" and m["topic"].endswith(_ROUTES[1]) for m in methods),
        drafts=len(tips) + sum(m["state"] == "draft" for m in methods),
        active=sum(m["state"] == "active" and not m["revisit"] for m in methods),
        revisit=sum(m["state"] == "active" and m["revisit"] for m in methods),
        refs=sum(m["refs"] for m in methods),
        positive=sum(m["positive"] for m in methods),
        votes=sum(m["votes"] for m in methods),
        submitted=counts["submitted"],
        pending=counts["queued"] + counts["retry"],
        rejected=counts["rejected"],
        mining=allowed,
        last=stamp(at),
        group=mining["include_group"],
        next=stamp(at + knowledge_miner.MINER_INTERVAL_MS) if allowed and at else "",
        lastState=current.get("state", ""),
        scanned=current.get("scanned"),
        eligible=current.get("eligible_pairs"),
        produced=current.get("candidates"),
        skipped=explain(current.get("skipped", {})),
        waiting=mining["pending_uploads"] if bound else 0,
        uploadError=bool(bound and mining["last_error"]),
        checkDevice=bool(bound and mining["last_error"] == "binding_changed"),
        score=mining["min_score"],
        limit=mining["max_questions"],
    )


def explain(skips):
    labels = {
        "outside_scope": "非当前本人会话",
        "group_other": "群内他人",
        "sender_not_owner": "非本人",
        "group_not_allowed": "群聊未纳入",
        "no_reply": "缺少答复",
        "greeting": "寒暄",
        "too_short": "内容过短或超限",
        "no_text": "缺少文字",
        "duplicate": "重复",
        "over_limit": "超过本轮上限",
    }
    counts = Counter()
    for name, count in skips.items():
        if count:
            counts[labels.get(name, "隐私或敏感内容")] += count
    return "、".join("%s %d 条" % part for part in counts.items())


def handle(service, data):
    """No transcripts, session ids or raw failure details in desk_request."""
    from . import desk_flow, knowledge_mining, knowledge_miner, knowledge_sync, personal
    from . import dsh_lessons

    ctx = desk_flow.identity(service)
    owner, chat, scope = ctx
    op = data.get("op")

    def check():
        if (
            service.held()
            or service.stop.is_set()
            or desk_flow.identity(service) != ctx
            or not personal.permits(service.home, "receive", owner)
        ):
            raise ValueError("请先核对本人账号和助理接收状态。")

    check()
    if op == "dsh":
        if data.get("confirm") != personal.ACK:
            raise ValueError("需本人单次授权读取这一个会话。")
        turns, pairs = dsh_lessons.read(data.get("session", "").strip())
        with service.store._transaction() as db:
            check()
            added = propose(db, scope, "dsh:%d" % turns, pairs, time.time())
        return dict(
            message="已检查 %d 轮已结束的答复，识别 %d 种方法，新增 %d 条本机草稿。%s"
            % (
                turns,
                len(pairs),
                added,
                "" if added else "没有新的适用步骤，已跳过重复或停用项。",
            )
        )
    cfg = knowledge_sync.read_config(service.home)
    mining = knowledge_mining.status(service.home)
    if (
        not cfg["enabled"]
        or not cfg.get("label")
        or cfg["open_id"] != owner
        or cfg.get("personal_pull")
        or not mining["enabled"]
        or not mining["authorized"]
    ):
        raise ValueError("请核查本人问答提炼授权、公司模型和 KM 双向连接。")
    if op == "inspect":
        stats, _ = knowledge_miner.mine(
            service.home / "state.sqlite3",
            service.home,
            days=14,
            include_group=mining["include_group"],
            dry_run=True,
            repo=service.home,
        )
        check()
        if stats.get("state") != "dry_run":
            raise ValueError("提炼授权或数据源已变化。")
        return dict(
            scanned=stats["scanned"],
            eligible=stats["eligible_pairs"],
            skipped=explain(stats["skipped"]),
        )
    if op == "mine" and data.get("confirm") == personal.ACK:
        check()
        outcome = knowledge_mining.service_tick(service, force=True)
        if outcome.get("mining") != "scheduled":
            raise ValueError("未启动，请核查提炼授权。")
        return dict(
            message="已请求增量提炼。若已有任务运行将合并，请稍后查看最近一轮结果。"
        )
    raise ValueError("请核对本次操作。")
