"""Pure, local review heuristics for a private delivery draft.

``review`` never calls a model, a network service, or the filesystem.  It does
not echo the submitted request or draft back to the caller.  The returned
``issues`` are *risk hints*: an empty list means "none of these inference risks
were matched", never "the draft has been verified as correct".

The module keeps the checks deliberately small: distinguish observed facts from
inferences, and make the human re-check the evidence instead of trusting a
single metric or a single sentence.
"""

from __future__ import annotations

import re
import unicodedata
from typing import List, Optional

_MAX_CHECKS = 4

# ---------------------------------------------------------------------------
# Text normalisation
# ---------------------------------------------------------------------------

_MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_MD_HEADING = re.compile(r"(?m)^[ \t]*#{1,6}[ \t]*")
_MD_BLOCK = re.compile(r"(?m)^[ \t]*(?:[-+*>|]|\d+\.)[ \t]+")
_MD_EMPHASIS = re.compile(r"[`*_~]+")
_WS = re.compile(r"[ \t\u3000]+")
_CLAUSE = re.compile(r"[^。！？!?\n]+[？?]?")
_CONTENT = re.compile(r"[0-9A-Za-z\u3400-\u4dbf\u4e00-\u9fff]")


def _normalize(text: str) -> str:
    """Fold formatting noise without changing the meaning of the words."""
    text = unicodedata.normalize("NFKC", text or "")
    text = text.replace("\u200b", "").replace("\ufeff", "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _MD_LINK.sub(r"\1", text)
    text = _MD_HEADING.sub(" ", text)
    text = _MD_BLOCK.sub(" ", text)
    text = _MD_EMPHASIS.sub(" ", text)
    text = _WS.sub(" ", text)
    text = re.sub(r"\s*\n\s*", " ", text)
    text = _WS.sub(" ", text)
    return text.strip()


def _clauses(text: str):
    for match in _CLAUSE.finditer(text):
        clause = match.group(0)
        if clause.strip():
            yield clause


# ---------------------------------------------------------------------------
# Hedges, negations and corrections
# ---------------------------------------------------------------------------

_HEDGE = re.compile(
    r"不能|无法|不足以|未能|尚未|没有证据|缺乏证据|无证据|无数据|"
    r"未证实|未经证实|未验证|未核实|未确认|不成立|错误|有误|误判|"
    r"并非|不等于|不代表|不构成|不支持|不应|不宜|不可|不得|"
    r"未必|不一定|不确定|存疑|疑似|可能|或许|大概|"
    r"待验证|待核实|待确认|待补充|待定|需核对|需验证|需要核对|需要验证|"
    r"需进一步|仍需|尚需|如果|假如|假设|倘若|是否|能否|可否|"
    r"cannot|can't|can not|doesn't|don't|isn't|aren't|wasn't|weren't|won't|"
    r"not\s+(?:necessarily|prove|mean|equal|confirm|support|show)|"
    r"no\s+evidence|unclear|uncertain|may\b|might\b|pending|"
    r"needs?\s+(?:verification|checking)|not\s+yet|rather\s+than|does\s+not",
    re.IGNORECASE,
)

_SUFFIX_HEDGE = re.compile(
    r"待验证|待核实|待确认|待定|不确定|存疑|未必|不一定|"
    r"尚未|未完成|未通过|未验证|未恢复|"
    r"not\s+yet|pending|unclear",
    re.IGNORECASE,
)

_BETWEEN_NEG = re.compile(
    r"不是|并非|不等于|不代表|不属于|不构成|不能|无法|未|没有|未必|不一定|"
    r"\bnot\b|\bnever\b|\bno\b|cannot|can't|isn't|aren't|doesn't|don't|"
    r"rather\s+than|instead\s+of",
    re.IGNORECASE,
)

_CORRECTION = re.compile(
    r"(?:更正|纠正|撤回|此前|上述|原结论|原说法).{0,30}"
    r"(?:不成立|错误|有误|误判|作废|无效|修正|incorrect|wrong|retract)",
    re.IGNORECASE,
)


def _asserted(
    clause: str,
    link_start: int,
    link_end: int,
    conclusion_start: Optional[int],
) -> bool:
    """Whether an inference link is used as an assertion, not a denial."""
    if clause.rstrip().endswith(("？", "?", "吗", "么", "呢")):
        return False
    if link_start > 0 and clause[link_start - 1] in "不未无非否":
        return False

    prefix = clause[max(0, link_start - 18) : link_start]
    for separator in "，,，:":
        cut = prefix.rfind(separator)
        if cut != -1:
            prefix = prefix[cut + 1 :]
    if _HEDGE.search(prefix):
        return False

    if conclusion_start is not None and conclusion_start >= link_end:
        if _BETWEEN_NEG.search(clause[link_end:conclusion_start]):
            return False

    suffix = re.split(r"[,，]", clause[link_end : link_end + 12], maxsplit=1)[0]
    if _SUFFIX_HEDGE.search(suffix):
        return False
    if _CORRECTION.search(clause):
        return False
    return True


# ---------------------------------------------------------------------------
# 1. Source / attribution overreach
# ---------------------------------------------------------------------------

_WEB = re.compile(r"(?<![a-z0-9])web(?![a-z0-9])|website|网页|网站", re.IGNORECASE)
_SOURCE_HINT = re.compile(
    r"来源|渠道|source|channel|referrer|medium|订单|流量|traffic",
    re.IGNORECASE,
)
_DIRECT = re.compile(
    r"直接访问|直接流量|direct\s+traffic|(?<![a-z0-9])direct(?![a-z0-9])|"
    r"自然流量|(?<![a-z0-9])organic(?![a-z0-9])",
    re.IGNORECASE,
)
_DIRECT_HEALTH = re.compile(
    r"^\s*(?:正常|可用|已恢复|恢复|异常|故障|不通|畅通|稳定|"
    r"normal|available|up|down|healthy|unhealthy)",
    re.IGNORECASE,
)
_AD = re.compile(
    r"广告点击|广告流量|广告来源|付费点击|paid\s+clicks?|ad\s+clicks?|"
    r"(?<![a-z])ads?(?![a-z])|广告",
    re.IGNORECASE,
)
_POS_LINK = re.compile(
    r"所以|因此|从而|可见|说明|证明|表明|意味着|就是|即为|属于|算作|视为|"
    r"故为|故(?=直接|为|属|是|可)|归为|归类为|"
    r"(?<![立随])即(?=直接|为|属于|视为|算作)|"
    r"认定(?:为)?|判定(?:为)?|断定|确认|"
    r"therefore|thus|hence|\bso\b|means?|proves?|shows?|indicates?|confirms?|"
    r"must\s+be|equals?|counts?\s+as|treat(?:ed)?\s+as",
    re.IGNORECASE,
)
_EXCLUDE_LINK = re.compile(
    r"排除|剔除|去掉|不算|不是|并非|exclud(?:e|es|ed|ing)|rules?\s+out|"
    r"ruled\s+out|count(?:ed)?\s+out",
    re.IGNORECASE,
)


def _has_attribution_issue(text: str) -> bool:
    for clause in _clauses(text):
        low = clause.lower()
        if not (_WEB.search(low) and _SOURCE_HINT.search(low)):
            continue

        for link in _POS_LINK.finditer(low):
            tail = low[link.end() : link.end() + 40]
            conclusion = _DIRECT.search(tail)
            if not conclusion:
                continue
            # "direct access is back up" is an availability statement, not a
            # traffic-source conclusion.
            if _DIRECT_HEALTH.search(tail[conclusion.end() : conclusion.end() + 12]):
                continue
            if _asserted(
                clause,
                link.start(),
                link.end(),
                link.end() + conclusion.start(),
            ):
                return True

        for link in _EXCLUDE_LINK.finditer(low):
            tail = low[link.end() : link.end() + 30]
            conclusion = _AD.search(tail)
            if not conclusion:
                continue
            # "not an ad click" must be an immediate exclusion, not "not web
            # but an ad click".
            if link.group(0) in ("不是", "并非") and tail[: conclusion.start()].strip():
                continue
            # "exclude ad clicks from the analysis" / "排除广告点击后统计"
            # describes a filtering step, not an attribution conclusion.
            after_conclusion = tail[conclusion.end() : conclusion.end() + 14]
            if re.match(
                r"\s*(?:后|之后|以后|的|之外|以外|from\b|when\b|during\b|"
                r"before\b|after\b|in\s+the\s+analysis)",
                after_conclusion,
            ):
                continue
            if _asserted(
                clause,
                link.start(),
                link.end(),
                link.end() + conclusion.start(),
            ):
                return True
    return False


# ---------------------------------------------------------------------------
# 2. Proxy behaviour used as proof of attribution
# ---------------------------------------------------------------------------

_PROXY = re.compile(
    r"purchase|购买事件|事件回传|事件接收|加购|加入购物车|加购物车|加入购物袋|收藏|浏览|曝光|点击|访问|注册|"
    r"add[-\s]?to[-\s]?cart|\batc\b|cart\s+additions?|views?|clicks?|"
    r"impressions?|visits?|sign[-\s]?ups?",
    re.IGNORECASE,
)
_ATTRIBUTION = re.compile(r"归因|attribution|attributed|attribute", re.IGNORECASE)
_POSITIVE = re.compile(
    r"恢复|正常|没问题|没有问题|正确|准确|无误|可靠|成立|通过|"
    r"\bfine\b|\bcorrect\b|\bokay\b|\bvalid\b|\bsound\b|\bgood\b",
    re.IGNORECASE,
)
_CAUSAL_LINK = re.compile(
    r"说明|证明|表明|意味着|所以|因此|从而|可见|就是|即为|代表|"
    r"因为|由于|肯定|一定|必然|"
    r"since|because|therefore|thus|\bso\b|means?|proves?|shows?|"
    r"indicates?|confirms?",
    re.IGNORECASE,
)


def _has_proxy_issue(text: str) -> bool:
    for clause in _clauses(text):
        low = clause.lower()
        if not _ATTRIBUTION.search(low):
            continue

        for link in _CAUSAL_LINK.finditer(low):
            before = low[max(0, link.start() - 45) : link.start()].rsplit(";", 1)[-1]
            after = low[link.end() : link.end() + 45].split(";", 1)[0]
            before_conclusion = bool(_ATTRIBUTION.search(before) and _POSITIVE.search(before))
            after_conclusion = bool(_ATTRIBUTION.search(after) and _POSITIVE.search(after))

            conclusion_start: Optional[int] = None
            # Read the direction of the inference. "应说明原因（无点击标识）"
            # is a request for evidence, never "归因正常，因为有点击".
            if link[0] in {"因为", "由于", "because", "since"}:
                cause, comma, effect = after.partition(",")
                if comma and _PROXY.search(cause) and _ATTRIBUTION.search(effect) and _POSITIVE.search(effect):
                    # Fronted cause, e.g. "因为有加购，广告归因正常".
                    conclusion_start = link.end() + len(cause) + 1 + _POSITIVE.search(effect).start()
                elif not (before_conclusion and _PROXY.search(cause)):
                    continue
            elif _PROXY.search(before) and after_conclusion:
                conclusion_start = link.end() + _POSITIVE.search(after).start()
            else:
                continue

            if _asserted(clause, link.start(), link.end(), conclusion_start):
                return True
    return False


# ---------------------------------------------------------------------------
# 3. Counting observations as duplicate business events
# ---------------------------------------------------------------------------

_SIDE_A = re.compile(r"浏览器|前端|客户端|browser|client|frontend", re.IGNORECASE)
_SIDE_B = re.compile(r"服务器|服务端|后端|server|backend", re.IGNORECASE)
_COUNT = re.compile(
    r"(?<![\d.])(?:[2-9]|[1-9]\d{1,2})(?![\d.])\s*(?:次|条|笔|个|events?|times?|records?)?|"
    r"两\s*次|二\s*次|多\s*次|几\s*次|\b(?:two|twice|multiple|several)\b",
    re.IGNORECASE,
)
_DUPLICATE = re.compile(
    r"重复扣|重复扣款|重复支付|重复计费|重复上报|重复入库|重复发送|"
    r"重复转化|重复计|"
    r"duplicate\s+(?:charge|payment|report|conversion)|"
    r"double[-\s]?(?:charge|count|report)",
    re.IGNORECASE,
)
_DUPLICATE_LINK = re.compile(
    r"必然|一定|肯定|就是|即为|说明|证明|表明|意味着|因此|所以|可见|"
    r"断定|认定|属于|视为|"
    r"must|proves?|shows?|means?|therefore|thus|\bso\b|confirms?|concludes?|"
    r"counts?\s+as",
    re.IGNORECASE,
)


def _side_has_count(low: str, side: "re.Pattern[str]") -> bool:
    for match in side.finditer(low):
        window = low[max(0, match.start() - 45) : match.end() + 45]
        if _COUNT.search(window):
            return True
    return False


def _has_dedup_issue(text: str) -> bool:
    for clause in _clauses(text):
        low = clause.lower()
        if not (_SIDE_A.search(low) and _SIDE_B.search(low) and _DUPLICATE.search(low)):
            continue
        if not (
            (_side_has_count(low, _SIDE_A) and _side_has_count(low, _SIDE_B))
            or re.search("都有|都收|均收|各收|均有|同时收|同时上报", low)
        ):
            continue

        for link in _DUPLICATE_LINK.finditer(low):
            duplicate = _DUPLICATE.search(low, link.end())
            if duplicate and _asserted(
                clause,
                link.start(),
                link.end(),
                duplicate.start(),
            ):
                return True
    return False


# ---------------------------------------------------------------------------
# 4. Missing markers treated as a real zero
# ---------------------------------------------------------------------------

_DASH = re.compile(
    r"横杠|横线|短横线|破折号|连字符|占位符|空缺|空白|空值|缺失值|缺失|"
    r"未填|未录|未采集|[是为显列：:]\s*[-—–]|"
    r"(?<![\w])[-—–](?![\w])|\bn/?a\b|\bnull\b|\bnil\b",
    re.IGNORECASE,
)
_ZERO = re.compile(
    r"为零|零成交|成交为零|无成交|没有成交|无购买|没有购买|"
    r"(?<![\d.])0(?![\d.])|\bzero\b|no\s+(?:sales|purchases|transactions)",
    re.IGNORECASE,
)
_EQUIV_LINK = re.compile(
    r"等于|等同于|就是|即为|说明|证明|表明|代表|意味着|视为|视作|当作|"
    r"按[^。！？!?;\n]{0,10}?处理|所以|因此|=|[—–]{2,}|--|"
    r"equals?|means?|proves?|shows?|indicates?|therefore|thus|\bso\b|"
    r"treat(?:ed)?\s+as",
    re.IGNORECASE,
)


def _has_dash_issue(text: str) -> bool:
    for clause in _clauses(text):
        low = clause.lower()
        if not (_DASH.search(low) and _ZERO.search(low)):
            continue

        for link in _EQUIV_LINK.finditer(low):
            zero = _ZERO.search(low, link.end())
            if zero and _asserted(clause, link.start(), link.end(), zero.start()):
                return True
    return False


# ---------------------------------------------------------------------------
# 5. Partial recovery described as full-chain recovery
# ---------------------------------------------------------------------------

_FULL_SCOPE = re.compile(
    r"全链路|全量|端到端|完整链路|整体链路|全部|全站|"
    r"end[-\s]?to[-\s]?end|full[-\s]?(?:chain|pipeline|stack)|"
    r"all\s+(?:components|links|services)",
    re.IGNORECASE,
)
_RECOVER = re.compile(r"恢复|复原|recovered|restored|back\s+to\s+normal", re.IGNORECASE)
_PARTIAL = re.compile(
    r"部分恢复|仅恢复|只恢复|局部恢复|单点恢复|"
    r"恢复[^,，。！？!?;\n]{0,4}(?:一半|部分|局部)|"
    r"事件接收(?:已|已经|仅)?恢复|已恢复[^,，。！？!?;\n]{0,2}(?:事件接收|接收侧)|"
    r"partial(?:ly)?\s+recover|only\s+(?:the\s+)?(?:event\s+)?"
    r"(?:ingestion|reception)\s+(?:is\s+)?recovered",
    re.IGNORECASE,
)
_VERIFIED = re.compile(
    r"已验证|经核实|经确认|复核通过|验证通过|回归通过|压测通过|抽查通过|"
    r"逐项核对|verified|validated",
    re.IGNORECASE,
)
_COMPONENT = re.compile(
    r"事件接收|事件上报|购买归因|归因|扣款|支付|上报|接收|监控|告警|日志|"
    r"链路|ingestion|attribution|payment|billing|monitoring",
    re.IGNORECASE,
)


def _recovery_kind(text: str) -> Optional[str]:
    low_all = text.lower()
    partial = bool(_PARTIAL.search(low_all))

    for clause in _clauses(text):
        low_clause = clause.lower()
        if not (_FULL_SCOPE.search(low_clause) and _RECOVER.search(low_clause)):
            continue

        # The scope word and the recovery word must belong to the same
        # comma-delimited statement, otherwise "not yet full recovery, only
        # ingestion recovered" would be paired across the comma.
        for segment in re.finditer(r"[^,，]+", low_clause):
            piece = segment.group(0)
            if not (_FULL_SCOPE.search(piece) and _RECOVER.search(piece)):
                continue
            for recover in _RECOVER.finditer(piece):
                full = _FULL_SCOPE.search(piece, max(0, recover.start() - 25))
                if full is None or abs(full.start() - recover.start()) > 25:
                    continue
                start = segment.start() + recover.start()
                end = segment.start() + recover.end()
                if not _asserted(clause, start, end, None):
                    continue
                if (
                    not partial
                    and _VERIFIED.search(low_clause)
                    and len(set(_COMPONENT.findall(low_clause))) >= 2
                ):
                    continue
                return "contradiction" if partial else "unqualified"
    return None


# ---------------------------------------------------------------------------
# 6. Delivery treated as business acceptance / positive effect
# ---------------------------------------------------------------------------

_DELIVERY = re.compile(
    r"已上线|已经上线|上线完成|完成上线|上线了|已交付|已经交付|交付完成|"
    r"开发完成|完成开发|发布完成|功能已实现|已实现|已部署|已发布|"
    r"shipped|deployed|released|launched|delivered|development\s+complete",
    re.IGNORECASE,
)
_EFFECT = re.compile(
    r"验收通过|业务验收通过|效果达标|达成目标|目标达成|效果显著|效果良好|"
    r"效果不错|效果很好|显著提升|转化提升|增长显著|达到预期|超出预期|"
    r"验证有效|有效提升|成功|effective|successful|achieved|"
    r"conversion\s+increased|roi\s+improved",
    re.IGNORECASE,
)
_DELIVERY_LINK = re.compile(
    r"所以|因此|说明|证明|表明|意味着|等于|等同于|视为|代表|可见|"
    r"因为|由于|therefore|thus|since|because|\bso\b|means?|proves?|shows?|"
    r"indicates?|equals?|confirms?",
    re.IGNORECASE,
)


def _has_delivery_issue(text: str) -> bool:
    for clause in _clauses(text):
        low = clause.lower()
        if not (_DELIVERY.search(low) and _EFFECT.search(low)):
            continue

        for link in _DELIVERY_LINK.finditer(low):
            before = low[max(0, link.start() - 50) : link.start()]
            after = low[link.end() : link.end() + 50]
            conclusion_start: Optional[int] = None

            if _DELIVERY.search(before) and _EFFECT.search(after):
                effect = _EFFECT.search(after)
                if effect is not None:
                    conclusion_start = link.end() + effect.start()
            elif _EFFECT.search(before) and _DELIVERY.search(after):
                conclusion_start = None
            else:
                continue

            if _asserted(clause, link.start(), link.end(), conclusion_start):
                return True
    return False


# ---------------------------------------------------------------------------
# 7. A single narrow result used as business acceptance
# ---------------------------------------------------------------------------

_ACCEPTANCE = re.compile(
    r"验收通过|业务验收通过|验收合格|效果达标|达成目标|目标达成|效果显著|"
    r"达到预期|超出预期|effective|successful|achieved",
    re.IGNORECASE,
)
_ACCEPTANCE_NARROW = (
    ("attribution", re.compile(r"归因|attribution", re.IGNORECASE)),
    ("recovery", re.compile(r"恢复|recovered", re.IGNORECASE)),
    ("dedup", re.compile(r"去重|幂等|dedup", re.IGNORECASE)),
)
_RECOVERY_DRILL = re.compile(r"演练|预案|drill", re.IGNORECASE)


def _acceptance_overreach_kind(text: str) -> Optional[str]:
    for clause in _clauses(text):
        low = clause.lower()
        if not _ACCEPTANCE.search(low):
            continue
        # Delivery-to-acceptance is already covered by the delivery rule.
        if _DELIVERY.search(low):
            continue

        for kind, narrow in _ACCEPTANCE_NARROW:
            if not narrow.search(low):
                continue
            if kind == "recovery" and _RECOVERY_DRILL.search(low):
                continue
            for link in _DELIVERY_LINK.finditer(low):
                before = low[max(0, link.start() - 45) : link.start()]
                after = low[link.end() : link.end() + 45]
                conclusion_start: Optional[int] = None
                if narrow.search(before) and _ACCEPTANCE.search(after):
                    acceptance = _ACCEPTANCE.search(after)
                    if acceptance is not None:
                        conclusion_start = link.end() + acceptance.start()
                elif _ACCEPTANCE.search(before) and narrow.search(after):
                    conclusion_start = None
                else:
                    continue
                if _asserted(clause, link.start(), link.end(), conclusion_start):
                    return kind
    return None


# ---------------------------------------------------------------------------
# Output copy.  All strings are constant: nothing from the draft is echoed.
# ---------------------------------------------------------------------------

_AD_CONTEXT = re.compile(
    r"广告|投放|归因|attribution|advertis|campaign|paid\s+(?:click|traffic|media)|"
    r"click\s*id|utm|roi|ctr|cvr|订单来源|来源|渠道|source|referrer|订单",
    re.IGNORECASE,
)

_ISSUES = {
    "empty": (
        "交付正文为空或仅有格式符号，无法据此通过验收。请补充实际交付内容，"
        "或明确说明本次为空交付的原因与可核查依据。"
    ),
    "attribution": (
        "来源字段为网页渠道不足以推出“直接访问”或“排除广告点击”，来源标记、"
        "访问旅程和归因窗口是不同层级的证据。请先核对 referrer、UTM/点击标识"
        "与归因窗口，再写归因结论。"
    ),
    "proxy": (
        "看到加购或收到购买事件，不能单独证明购买归因正确。"
        "请用订单级来源、归因窗口、去重与回传结果复核购买归因。"
    ),
    "dedup": (
        "浏览器端与服务器端各出现多条记录，只能说明观测到多条日志，"
        "不能直接推出重复扣款或重复上报。请先按事件标识或幂等键去重，"
        "再比对扣款与上报流水是否指向同一业务事件。"
    ),
    "dash": (
        "横杠、空白或占位符通常表示缺失、未采集或不适用，不等于真实成交为零。"
        "请回查数据源与采集/ETL 状态，区分缺失值与零值后再使用该口径。"
    ),
    "recovery_partial": (
        "草稿同时出现“部分恢复”和“全链路恢复”，范围互相矛盾。部分恢复只能"
        "支持部分结论。请逐项列出已恢复组件、验证记录和仍缺失项，再判断是否"
        "达到全链路恢复。"
    ),
    "recovery_full": (
        "草稿直接给出全链路恢复结论，但未列明覆盖组件与验证记录。请按接收、"
        "归因、上报、扣款等环节逐项核对后再确认恢复范围。"
    ),
    "delivery": (
        "交付完成或上线只证明产出存在，不能推出业务验收通过或效果达标。"
        "请把交付物清单、验收标准与效果数据分开核对。"
    ),
    "acceptance_attribution": (
        "广告归因正确不能推出业务验收通过。归因质量与业务验收标准是两套"
        "结论。请分别核对归因结果、验收标准和效果数据。"
    ),
    "acceptance_recovery": (
        "事件恢复只说明该环节重新可用，不能推出业务验收通过。请分别核对恢复范围与业务验收标准。"
    ),
    "acceptance_dedup": (
        "去重结果只能说明记录口径，不能推出业务验收通过。请分别核对去重后的数据与验收标准。"
    ),
}

_CHECKS = {
    "empty": [
        "确认请求与交付内容是否对应。如属空交付，要求补充正文或给出可核查的空交付说明。",
    ],
    "attribution": [
        "拉取该结论涉及订单的访问旅程（referrer、UTM、点击标识）与广告平台点击记录，按归因窗口逐单比对。",
        "确认来源字段的写入规则与更新时机，排除默认值或覆盖写造成的误标。",
    ],
    "proxy": [
        "按授权订单样本核对购买事件、归因窗口、广告账户、时区和回传结果。",
    ],
    "dedup": [
        "用事件标识或幂等键（订单号加商品/支付单号）对两侧记录去重，再逐条比对扣款与上报流水。",
    ],
    "dash": [
        "回查该字段对应的原始数据源与埋点/ETL 状态，确认是未采集、不适用还是零值，并在口径中标注。",
    ],
    "recovery_partial": [
        "按接收、归因、上报、扣款等组件列出恢复状态与验证记录，标出仍缺失或仅部分恢复的环节。",
        "用故障时间窗内的端到端样本回放或对账，确认全链路而非单点恢复。",
    ],
    "recovery_full": [
        "按接收、归因、上报、扣款等组件列出恢复状态与验证记录，确认全链路恢复有逐项证据。",
    ],
    "delivery": [
        "分别核对交付物清单与业务验收标准，再单独查看效果指标的数据来源、基线与时窗。",
    ],
    "acceptance_attribution": [
        "把归因结果、交付物清单和业务验收标准分开核对，确认验收结论有独立依据。",
    ],
    "acceptance_recovery": [
        "列出恢复范围与业务验收标准，逐项核对，避免用单点恢复替代整体验收。",
    ],
    "acceptance_dedup": [
        "确认去重口径后，再单独核对业务验收标准与效果数据。",
    ],
}

_CHECK_MANUAL = "人工复核上述问题涉及的原始记录与统计口径，确认修正后再给出结论。本轮提示不替代验收。"
_CHECK_BASELINE = (
    "在飞书工作台人工复核请求与交付是否对应，并确认关键结论有独立证据支撑。未发现风险不等于已验证。"
)

_LESSONS = {
    "empty": ("交付审阅先确认正文是否为空或只有格式符号，再评估内容质量。空交付不能按通过处理。"),
    "attribution": (
        "来源标记、访问路径和归因范围属于不同层级的证据，来源字段只能支持"
        "来源判断，不能单独支撑访问方式或归因结论。"
    ),
    "proxy": ("区分加购、收到购买事件、广告归因和业务效果。分别核对订单、事件去重、归因窗口与原始验收目标。"),
    "dedup": ("看到多处记录时先去重再计数，把观测条数与业务事件条数分开，再判断是否真的重复。"),
    "dash": ("遇到缺失或占位值时，先确认采集状态和统计口径，再决定它属于缺失、不适用还是有效数值。"),
    "recovery_partial": (
        "恢复结论按组件和范围逐项陈述，部分恢复只写成部分恢复，不把局部证据扩展成全链路结论。"
    ),
    "recovery_full": (
        "恢复结论按组件和范围逐项陈述，范围未界定时只写成阶段性恢复，不把局部证据扩展成全链路结论。"
    ),
    "delivery": ("交付状态与业务效果分开陈述，各自给出验收标准、数据来源和观察时窗。"),
    "acceptance_attribution": (
        "归因、恢复、去重与业务验收属于不同层面的结论，单个环节的结果不能替代整体验收。"
    ),
    "acceptance_recovery": ("归因、恢复、去重与业务验收属于不同层面的结论，单个环节的结果不能替代整体验收。"),
    "acceptance_dedup": ("归因、恢复、去重与业务验收属于不同层面的结论，单个环节的结果不能替代整体验收。"),
    "none": ("未发现风险只代表本轮未触发检查项，不等于结论正确。保留人工复验记录并写明证据边界。"),
}

_LESSON_SUFFIX = (
    "。把这条做法作为候选方法，先在人工复核中试用，确认适用边界后再沉淀，不把个别例外写成长期规则。"
)


def _lesson(key: str) -> str:
    core = _LESSONS.get(key, _LESSONS["none"]).rstrip("。")
    return core + _LESSON_SUFFIX


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def review(request: str, draft: str) -> dict:
    """Review a private delivery draft for dangerous inference patterns.

    Args:
        request: The original workbench request (used only for domain context).
        draft: The draft delivery text to review.

    Returns:
        ``{"issues": [...], "checks": [...], "lesson": "..."}``.
        ``issues`` are de-duplicated, actionable Chinese hints.  An empty list
        means none of the known risks matched, not that the draft is correct.
        ``checks`` contains at most four manual re-verification steps.
        ``lesson`` is a generic method candidate with no draft content, numbers,
        identities, file paths or links.
    """
    request_text = _normalize(request if isinstance(request, str) else "")
    draft_text = _normalize(draft if isinstance(draft, str) else "")

    if not _CONTENT.search(draft_text):
        return {
            "issues": [_ISSUES["empty"]],
            "checks": list(_CHECKS["empty"]),
            "lesson": _lesson("empty"),
        }

    context = (request_text + "\n" + draft_text).lower()
    keys: List[str] = []

    if _AD_CONTEXT.search(context) and _has_attribution_issue(draft_text):
        keys.append("attribution")
    if _AD_CONTEXT.search(context) and _has_proxy_issue(draft_text):
        keys.append("proxy")
    if _has_dedup_issue(draft_text):
        keys.append("dedup")
    if _has_dash_issue(draft_text):
        keys.append("dash")

    recovery = _recovery_kind(draft_text)
    if recovery == "contradiction":
        keys.append("recovery_partial")
    elif recovery == "unqualified":
        keys.append("recovery_full")

    if _has_delivery_issue(draft_text):
        keys.append("delivery")

    acceptance = _acceptance_overreach_kind(draft_text)
    if acceptance is not None:
        keys.append("acceptance_" + acceptance)

    issues = [_ISSUES[key] for key in keys]

    checks: List[str] = []
    for key in keys:
        for check in _CHECKS[key]:
            if check not in checks:
                checks.append(check)
    manual = _CHECK_MANUAL if keys else _CHECK_BASELINE
    if manual not in checks and len(checks) < _MAX_CHECKS:
        checks.append(manual)
    checks = checks[:_MAX_CHECKS]

    return {
        "issues": issues,
        "checks": checks,
        "lesson": _lesson(keys[0] if keys else "none"),
    }


_SELF_REPORT = re.compile(
    r"(?:(?:上轮|上次|此前|之前|前一轮)(?:已|已经)?(?:确认|核实|验证|查明|核对完)|"
    r"(?:我们|我|本人|双方)(?:确认|核实|验证|查明|核对完)(?!一下|后|再|时|前)|"
    r"(?:确认无误|经核实)(?!后|再|方可|才能)|"
    r"已(?:经)?(?:确认|核实|验证|查明|核对完)|"
    r"已(?:经)?(?:在飞书|向同事|向对方|成功)?"
    r"(?:发给|发送|通知|回复|联系|转告|上线|处理完|修改预算|调整预算|登录后台|解决|修复|恢复))"
)


_NO_EVIDENCE = re.compile(r"(?:没有|无|未见|缺少|缺乏|不含|不存在|尚无)(?:任何|可供|足够|可用|新的|新增|相关|一项|一条|可采信的|经核实的|的)*$")
_CAUTION = re.compile(
    r"(?:不要|请勿|切勿|严禁|避免)(?:直接|提前|轻易)?(?:对外|向同事)?"
    r"(?:声明|宣称|声称|认定|断言|判定|说|写成|当作|视为)(?:该)?(?:问题|事件|业务|故障|系统|数据|回传|链路)?$"
)


def claims_action(text: str) -> bool:
    """Read-only analysis may ask about or deny completion but cannot certify it."""
    for line in text.splitlines():
        for clause in _clauses(_normalize(line)):
            for part in re.split(r"[,，;；]|(?:但是|不过|然而)", clause):
                part = re.sub(r"\s+", "", part)
                for match in _SELF_REPORT.finditer(part):
                    # A later question does not negate an earlier declaration.
                    # First-person side effects are never a capability of this role.
                    prefix = part[:match.start()]
                    if _NO_EVIDENCE.search(prefix) or _CAUTION.search(prefix):
                        continue
                    first_person = re.search(r"(?:我|助手|本人)(?:刚才)?$", prefix)
                    outbound = re.search(r"发给|发送|通知|回复|转告|联系", match.group())
                    if (first_person and outbound) or _asserted(part, match.start(), match.end(), None):
                        return True
    return False
