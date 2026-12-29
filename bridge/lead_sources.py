"""Read minimal evidence from the authorized origin. No URL from message content is opened."""
import datetime as dt
import re
import time
from urllib.parse import urlsplit

from . import desk_inputs, desk_origin, signup
from .identity.base import TransportError


class Unavailable(ValueError):
    pass


def document(results, product, kind):
    found = []
    for row in results:
        meta = row["result_meta"]
        title = re.sub("<[^>]*>", "", row["title_highlighted"])
        label = r"看板|Dashboard" if kind == "DOCX" else r"Tracking|追踪"
        if (meta.get("doc_types") != kind or not signup.product_match(product, title)
                or not re.search(label, title, re.I)):
            continue
        url = urlsplit(meta["url"])
        if (meta.get("is_cross_tenant") or url.scheme != "https" or url.query or url.fragment
                or not re.fullmatch(r"[a-zA-Z0-9-]+\.(?:feishu\.cn|larksuite\.com)", url.netloc)
                or not re.fullmatch(r"/(?:docx|wiki|sheets)/[a-zA-Z0-9]+", url.path)
                or url.path.split("/")[-1] != meta["token"]):
            raise Unavailable("关联文档的租户或标识待核对。")
        found.append(meta)
    if len(found) != 1:
        name = "看板定义" if kind == "DOCX" else "市场追踪表"
        raise Unavailable(name + ("有多个候选，请先核对当前版本。" if found else "未定位，请核对群关联和文档授权。"))
    return found[0]


def mapping(data, book):
    if (data["revision"] != book["revision"] or data.get("has_more") is not False
            or len(data["ranges"]) != 1):
        raise Unavailable("追踪表版本变化或分页未完成。")
    part = data["ranges"][0]
    rows = part["cells"]
    if (part.get("truncated") is not False or part["col_indices"] != ["A", "B"]
            or part["row_indices"] != list(range(1, len(rows)+1))
            or [c.get("value") for c in rows[0]] != ["市场", "Meta 账户ID"]):
        raise Unavailable("追踪表列定义、截断或隐藏行待核对。")
    accounts = {}
    for cells in rows[1:]:
        site, raw = [c.get("value") for c in cells]
        if site in (None, "") and raw in (None, ""):
            continue
        if (not isinstance(site, str) or not re.fullmatch("[A-Z]{2}", site) or site in accounts
                or not isinstance(raw, str) or not re.fullmatch(r"(?:act_)?[0-9]{7,22}", raw)):
            raise Unavailable("市场或账户缺失、重复或格式有变化。")
        accounts[site] = re.sub("^act_", "", raw)
    if not accounts or len(set(accounts.values())) != len(accounts):
        raise Unavailable("无法确定独立的市场与广告账户。")
    return accounts


def collect(transport, owner, origin, product, guard, lines):
    stage = "本人身份"
    deadline = time.monotonic()+65

    def check():
        guard()
        if time.monotonic() > deadline:
            raise Unavailable("本次查证超过时间预算，请稍后重查。")

    def run(*args):
        check()
        if transport.identity().get("openId") != owner:
            raise Unavailable("当前飞书身份已变化。")
        check()
        obj = transport.run([*args, "--as", "user"], timeout=9)
        if obj.get("ok") is not True or obj.get("identity") != "user":
            raise Unavailable("无法确认本人读取身份。")
        check()
        return obj["data"]

    try:
        stage = "原消息"
        messages = run("im", "+messages-mget", "--message-ids", origin["origin_mid"],
                       "--no-reactions", "--format", "json")["messages"]
        if (len(messages) != 1 or messages[0]["message_id"] != origin["origin_mid"]
                or not desk_origin._view(origin, messages[0])):
            raise Unavailable("原消息已删除、变化或不可读，未扩大搜索范围。")
        original = messages[0]["content"]
        if (not signup.product_match(product, original)
                or not re.search(r"(?i)leads?|回传|留资|线索|signup", original)):
            raise Unavailable("原消息未同时指向该产品和线索问题，请核对引用。")
        tracking = re.search("tracking|追踪|回传|埋点", original, re.I)
        lines.append("原群提到"+("追踪问题" if tracking else "线索问题")+"。仅作线索，修复效果仍需原路径复验。")
        stage = "原群线索"
        end = dt.datetime.now().astimezone().replace(microsecond=0)
        start = end-dt.timedelta(days=21)
        history = run("im", "+messages-search", "--chat-id", origin["chat_id"], "--query", "leads",
                      "--start", start.isoformat(), "--end", end.isoformat(), "--no-reactions",
                      "--page-size", "25", "--json")
        hits = {m["message_id"]: m["content"] for m in history["messages"]
                if m.get("deleted") is False and m["chat_id"] == origin["chat_id"]
                and signup.product_match(product, m.get("content", ""))}
        lines.append("原群近 21 天检索到 %d 条同产品候选%s。%s" % (
            len(hits), "，只看首批" if history.get("has_more") else "",
            "有 Meta 相关讨论，不能据此认定丢数。" if any(re.search("meta", c, re.I) for c in hits.values()) else ""))
        stage = "关联文档目录"
        result = run("drive", "+search", "--query", product, "--only-title", "--page-size", "15",
                     "--json", "--chat-ids", origin["chat_id"])
        if result.get("has_more") is not False:
            raise Unavailable("关联文档目录分页未读完，无法唯一选源。")
        design, sheet = [document(result["results"], product, kind) for kind in ("DOCX","SHEET")]
        if urlsplit(design["url"]).netloc != urlsplit(sheet["url"]).netloc:
            raise Unavailable("文档和映射表不在同一租户。")
        def resolve(meta, kind):
            prefix = urlsplit(meta["url"]).path.split("/")[1]
            if prefix == "wiki":
                node = run("wiki", "+node-get", "--node-token", meta["url"], "--format", "json")
                if (node["node_token"] != meta["token"] or node["obj_type"] != kind
                        or not re.fullmatch(r"[A-Za-z0-9]+",node["obj_token"])):
                    raise Unavailable("Wiki 节点未指向对应业务资料。")
                return node["obj_token"]
            if prefix != ("docx" if kind=="docx" else "sheets"):
                raise Unavailable("关联文档类型不符。")
            return meta["token"]
        stage = "Wiki 节点"
        design_id, sheet_id = resolve(design,"docx"), resolve(sheet,"sheet")
        stage = "看板定义"
        doc = run("docs", "+fetch", "--doc", design["url"], "--scope", "keyword",
                  "--keyword", "Leads|Klaviyo|SignUp|去重|Meta|表单|邮箱", "--doc-format", "markdown")["document"]
        content = doc["content"]
        events = set(re.findall(r"offsite_conversion\.fb_pixel_custom\.[\w-]+", content, re.ASCII))
        if (doc["document_id"] != design_id or type(doc["revision_id"]) is not int
                or events != {signup.EVENT} or "conversions" not in content):
            raise Unavailable("看板版本、事件定义有冲突或缺失，未沿用旧口径。")
        lines.append("看板设计 v%d 指向 Meta conversions 中的 SignUp。实际表单提交、去重订阅和广告归因需分开核对。" % doc["revision_id"])
        stage = "市场映射"
        book = run("sheets", "+workbook-info", "--url", sheet["url"], "--json")
        tabs = [s for s in book["sheets"] if s["resource_type"] == "sheet" and s["is_hidden"] is False]
        if (book["token"] != sheet_id or len(tabs) != 1 or type(book["revision"]) is not int
                or not signup.product_match(product, book["title"])
                or not re.fullmatch("[a-zA-Z0-9_-]+", tabs[0]["sheet_id"])):
            raise Unavailable("追踪表存在多个工作表或版本未核实。")
        data = run("sheets", "+cells-get", "--url", sheet["url"], "--sheet-id", tabs[0]["sheet_id"],
                   "--range", "A1:B7", "--include", "value", "--skip-hidden", "--json")
        accounts = mapping(data, book)
        check()
        if transport.identity().get("openId") != owner:
            raise Unavailable("飞书登录已变化。")
        lines.append("追踪表 v%d 的前两列样本核到 %s。仅证明账户对应关系。" %
                     (book["revision"], "、".join(accounts)))
        revision = desk_inputs.digest([owner, origin["chat_id"], origin["origin_mid"], original, product,
                                      design_id, doc["revision_id"], sheet_id,
                                      book["revision"], accounts, signup.EVENT])
        return revision, accounts
    except TransportError as error:
        denied = error.kind in ("authorization", "permission") or error.code in (403, 99991672)
        raise Unavailable(stage+("读取被拒绝，请核对飞书登录和只读授权。" if denied
                                  else "暂时无法读取，请稍后重查。")) from None
    except Unavailable:
        raise
    except (TypeError, KeyError, ValueError, IndexError, AttributeError, RuntimeError, OSError):
        raise Unavailable(stage+"返回内容或读取条件变化，请刷新并核对。") from None

