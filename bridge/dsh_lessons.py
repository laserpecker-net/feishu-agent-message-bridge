"""Single-session, local DSH v4 reader. No shell, transcript cache or model."""

from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import re
import stat

from .learning import methods, cues, with_cues

LIMIT = 32 * 1024 * 1024
SESSION = re.compile(r"session-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


@contextmanager
def selected(session):
    """Walk by directory handles. Only open the named session in this OS user's home."""
    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY

        def directory(name, parent=None, owner=stack):
            fd = os.open(name, flags, dir_fd=parent)
            owner.callback(os.close, fd)
            if os.fstat(fd).st_uid != os.getuid():
                raise ValueError("会话目录不属于当前系统账号。")
            return fd

        home = directory(Path.home())
        root = directory("sessions", directory(".dsh", home))
        selected_fd = None
        for name in os.listdir(root):
            if not stat.S_ISDIR(
                os.stat(name, dir_fd=root, follow_symlinks=False).st_mode
            ):
                continue
            with ExitStack() as project_scope:
                project = directory(name, root, project_scope)
                try:
                    current = directory(session, project)
                except FileNotFoundError:
                    continue
            if selected_fd is not None:
                raise ValueError("本机存在多个同名会话，未读取。")
            selected_fd = current
        if selected_fd is None:
            raise ValueError("本机未找到这个 DSH 会话，请检查会话编号。")
        fd = os.open(
            "session.v4.jsonl.zstd",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=selected_fd,
        )
        buf = stack.enter_context(os.fdopen(fd, "rb"))
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.getuid()
            or before.st_nlink != 1
            or not 0 < before.st_size <= LIMIT
        ):
            raise ValueError("会话文件不安全、为空或超过 32 MB。")
        yield buf
        after = os.fstat(fd)
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError("会话仍在写入，请稍后重试。")


def extract(stream, session):
    """Bound decompressed input. Keep only known methods for the final reply in each turn."""
    turns, size = 0, 0
    found, signals = {}, {}
    current, result = None, {}
    for index in range(50001):
        line = stream.readline(4 * 1024 * 1024 + 1)
        if not line:
            break
        size += len(line)
        if size > 96 * 1024 * 1024 or index == 50000 or len(line) > 4 * 1024 * 1024:
            raise ValueError("会话展开后过大。")
        r = json.loads(line)
        kind, data = r["type"], r.get("data", {})
        if not index:
            if kind != "session" or r["version"] != 4 or r["id"] != session:
                raise ValueError("会话标识或版本不符。")
        elif kind == "session":
            raise ValueError("会话边界异常。")
        elif kind == "turn/start":
            current, result = data["turn"], {}
        elif (
            kind == "assistant/message"
            and current is not None
            and data["turn"] == current
        ):
            message = data["message"]
            blocks = message.get("content", [])
            result = {}
            if message["role"] == "assistant" and all(
                b["type"] in ("text", "reasoning") for b in blocks
            ):
                text = " ".join(b["text"] for b in blocks if b["type"] == "text")
                text = text[:32000]
                result = {k: (body, cues(k, text)) for k, body in methods(text)}
        elif kind == "turn/end" and current is not None and data["turn"] == current:
            if data["reason"]["kind"] == "completed":
                turns += 1
                for topic, (body, labels) in result.items():
                    found[topic] = body
                    signals.setdefault(topic, {}).update(dict.fromkeys(labels))
            current, result = None, {}
    if not turns:
        raise ValueError("没有已完成的 DSH 轮次。")
    return turns, [(k, with_cues(v, signals[k])) for k, v in found.items()]


def read(session):
    if not SESSION.fullmatch(session):
        raise ValueError("请仅粘贴一个以 session- 开头的 DSH 会话编号。")
    try:
        from compression import zstd
    except ImportError:
        try:
            import zstandard as zstd
        except ImportError:
            raise ValueError(
                "当前运行环境缺少 Zstandard 读取能力，请使用含该组件的安装包。"
            ) from None
    try:
        with selected(session) as buf, zstd.open(buf, "rb") as stream:
            return extract(stream, session)
    except (
        OSError,
        TypeError,
        KeyError,
        AttributeError,
        EOFError,
        RecursionError,
        zstd.ZstdError,
        json.JSONDecodeError,
        UnicodeError,
    ):
        raise ValueError(
            "无法核对本机 DSH 会话，请检查文件完整性和访问权限。"
        ) from None
