"""Bounded MCP requests to a pre-provisioned host. No shell, proxy, forwarding listener or redirects."""

import http.client
import io
import json
import os
from pathlib import Path
import re
import selectors
import subprocess
import time
import uuid

from .business_read import Unavailable, private_file

TOKEN_FORMAT = rb"[a-zA-Z0-9_.-]{24,240}"
LIMIT = 256 * 1024
FAILED = "未能核实业务网关答复，请检查连接或联系管理员"
LIMITED = "业务网关限流，请稍后核查"
DENIED = "业务网关未授权或凭据已失效，请联系管理员"


def _channel(route, data, guard):
    # One SSH direct-tcpip channel to the designated service on its own loopback.
    args = [
        "/usr/bin/ssh", "-F", "/dev/null", "-oBatchMode=yes", "-oForwardAgent=no",
        "-oIdentitiesOnly=yes", "-oIdentityAgent=none", "-oStrictHostKeyChecking=yes",
        "-oUpdateHostKeys=no", "-oConnectTimeout=5", "-i", str(Path.home() / ".ssh/id_ed25519"),
        "-W", "127.0.0.1:" + str(route["port"]), route["user"] + "@" + route["host"],
    ]
    guard()
    end = time.monotonic() + 18
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home())}) as proc:
        try:
            proc.stdin.write(data)
            proc.stdin.close()
            buf = bytearray()
            with selectors.DefaultSelector() as sel:
                sel.register(proc.stdout, selectors.EVENT_READ)
                while time.monotonic() < end:
                    guard()
                    if not sel.select(.5):
                        continue
                    chunk = os.read(proc.stdout.fileno(), 8192)
                    if not chunk:
                        if proc.wait(timeout=2) != 0:
                            raise Unavailable(FAILED)
                        return bytes(buf)
                    buf.extend(chunk)
                    if len(buf) > LIMIT:
                        raise Unavailable("网关响应超限，未使用部分结果")
                raise Unavailable("网关查询超时，未自动重试")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


class _Reply:
    def __init__(self, data):
        self.data = data

    def makefile(self, *args):
        return io.BytesIO(self.data)


def unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Unavailable(FAILED)
    return obj


def rpc(access, guard, call=None):
    guard()
    secret = private_file(access["file"], expected=access["stamp"])
    if not re.fullmatch(TOKEN_FORMAT, secret):
        raise Unavailable(DENIED)
    rid = uuid.uuid4().hex
    body = json.dumps(dict(id=rid, jsonrpc="2.0", method="tools/call" if call else "tools/list",
                           params=call or {}), separators=(",", ":")).encode()
    if len(body) > 2048:
        raise Unavailable(FAILED)
    wire = (b"POST /mcp HTTP/1.0\r\nHost: localhost\r\nConnection: close\r\nAuthorization: Bearer "
            + secret + b"\r\nContent-Type: application/json\r\nContent-Length: "
            + str(len(body)).encode() + b"\r\n\r\n" + body)
    data = _channel(access["route"], wire, guard)
    guard()
    with http.client.HTTPResponse(_Reply(data)) as res:
        res.begin()
        if res.status in (401, 403):
            raise Unavailable(DENIED)
        if res.status == 429:
            raise Unavailable(LIMITED)
        if res.status != 200:
            raise Unavailable(FAILED)
        obj = json.loads(res.read(), object_pairs_hook=unique)
    if obj.get("id") != rid or obj.get("jsonrpc") != "2.0" or "error" in obj:
        raise Unavailable(FAILED)
    result = obj["result"]
    if result.get("isError") or result.get("nextCursor"):
        raise Unavailable("业务查询被拒绝或结果不完整，请核对该项授权和数据源")
    if not call:
        return result["tools"]
    parts = result["content"]
    if len(parts) != 1 or parts[0]["type"] != "text":
        raise Unavailable(FAILED)
    return json.loads(parts[0]["text"], object_pairs_hook=unique)
