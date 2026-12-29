"""Enforce KM restrictions on the final, recipient-bound text and artifact bytes."""
import hashlib
import json
import re
from pathlib import Path
from . import km, knowledge_sync, teach
from .identity.base import TransportError
from .experience import normalize

# Keep remote body out of SQLite. A rolling comparison detects literal passages,
# not paraphrases. Short sensitive values get a separate comparison.
WINDOW = 16
VALUES = re.compile(r'https?://[^\s，。；、）】<>()\[\]"]+|(?<!\d)\d+(?:,\d{3})*(?:\.\d+)?')
TEXT_FORMATS = {".txt", ".csv", ".tsv", ".json", ".md", ".log", ".yaml", ".yml"}


def _values(text):
    for value in VALUES.findall(normalize(text)):
        if len(value) > 1:
            yield value.rstrip(".,;:!?") if value.startswith("http") else value.replace(",", "")


def _clean(text):
    return "".join(normalize(text).split())


def fingerprints(text, query):
    raw = _clean(text)
    # Compare all full windows and short entries. Supplying a known number as
    # part of a user request is not a release of other numbers in the same note.
    size = min(WINDOW, len(raw))
    return [size, [km.digest(raw[i:i+size]) for i in range(len(raw)-size+1)] if size else [],
            [km.digest(x) for x in set(_values(text)) - set(_values(query))]]


def _reject(reason):
    raise TransportError("KM 拦截，需本人复核：" + reason, "km_review", retryable=False)


def _check(checks, output):
    raw = _clean(output)
    values = {km.digest(x) for x in _values(output)}
    by_size = {}
    for size, hashes, numbers in checks:
        if not values.isdisjoint(numbers):
            _reject("包含受限数字或链接")
        if size:
            by_size.setdefault(size, set()).update(hashes)
    for size, hashes in by_size.items():
        if any(km.digest(raw[j:j+size]) in hashes for j in range(len(raw)-size+1)):
            _reject("包含受限资料原文")


def _file_text(row):
    obj = json.loads(row["attach"])
    path = Path(obj["path"])
    if (path.suffix.lower() not in TEXT_FORMATS or obj["bytes"] > 2*1024*1024
            or path.is_symlink() or not path.is_file()):
        _reject("受限任务附件无法自动核对，请在本机审阅")
    try:
        raw = path.read_bytes()
    except OSError:
        _reject("附件读取失败")
    if hashlib.sha256(raw).hexdigest() != obj["sha256"]:
        _reject("附件已变化")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError:
        _reject("受限任务附件编码无法核对")
    if "\x00" in text:
        _reject("文件含非文本内容")
    return path.name + "\n" + (obj.get("name") or "") + "\n" + text


def validate(service, row):
    if row["kind"] not in ("say", "reply", "file"):
        return
    db = service.store.connection
    mid = row.get("inbox_id")
    target = row.get("chat_id")
    src = db.execute("SELECT chat_id,text FROM inbox WHERE id=?", (mid,)).fetchone()
    if src and src[0]:
        if target and target != src[0]:
            _reject("消息和接收会话不一致")
        target = src[0]
    work = db.execute("""SELECT w.task_id,w.attempt,t.origin_mid FROM work_delivery w
           JOIN tasks t ON t.id=w.task_id WHERE w.row_id=?""", (row["row_id"],)).fetchone()
    ref = km.task_ref(work[0], work[1]) if work else None
    origin = work[2] if work else None
    contexts = db.execute("""SELECT * FROM km_context WHERE
            (stage IN ('问答','查证') AND ref IN (?,?)) OR (stage='执行' AND ref=?)""",
            (mid, origin, ref)).fetchall()
    if not contexts:
        return
    owner = knowledge_sync.read_config(service.home)["open_id"]
    if (not owner or not target or teach.enabled_chat(service.home) != target
            or service.config.get("target_open_id") != owner
            or any(ctx["owner"] != owner or ctx["chat"] != target for ctx in contexts)):
        _reject("本人或接收会话已变化")
    from . import personal
    if not personal.permits(service.home, 'reuse', owner):
        _reject("已关闭知识参考")
    entries, _ = km.for_use(service.home, service.store, owner, target)
    by_id = {e["id"]: e for e in entries}
    checks = []
    for ctx in contexts:
        for item in json.loads(ctx["material"]):
            if item["id"].startswith("ks:"):
                if not item["quote"]:
                    checks.append(item["checks"])
                continue
            current = by_id.get(item["id"])
            if not current or current.get("paused") or km.version(current) != item["v"]:
                _reject("知识已暂停、撤回或修订")
            if not item["quote"]:
                checks.append(fingerprints(current["text"], src[1] if src and src[1] else ""))
    if checks:
        _check(checks, _file_text(row) if row["kind"] == "file" else row["body"])
