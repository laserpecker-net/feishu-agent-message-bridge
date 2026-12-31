"""Local lessons. Evidence selects checks, never a free-text fragment from the source."""

import re
import uuid
from collections import Counter
import time

from . import experience


def methods(text):
    text = experience.normalize(text)

    def has(pattern):
        return re.search(pattern, text)

    pixel = has(r"(?<![a-z])(?:pixel|capi|conversions api)(?![a-z])|像素[事件回传]")
    if pixel and has("事件|回传|埋点|购买|归因|去重|上报|转化|异常|故障"):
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


def work_result(db, task, record, now):
    if record.get("state") != "done":
        return
    row = db.execute(
        """SELECT l.scope,c.card_no FROM desk_local l JOIN cards c ON c.task_id=l.task_id
                        WHERE l.task_id=?""",
        (task["id"],),
    ).fetchone()
    if not row:
        return
    # Only a topic in the owner's task may qualify. Generated text cannot expand scope.
    prompt = task.get("card") or task["title"]
    if not capture_allowed(prompt, task["title"], record.get("answer")):
        return
    requested = dict(methods(prompt))
    answer = (record.get("answer") or "")[:16000]
    present = dict(methods(answer))
    propose(
        db,
        row["scope"],
        "work",
        (
            (k, with_cues(v, cues(k, answer)))
            for k, v in requested.items()
            if k in present
        ),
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
