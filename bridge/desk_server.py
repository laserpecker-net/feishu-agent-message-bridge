"""Private loopback UI. Only the owner of the 0600 local launcher can bootstrap a session."""

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import os
import secrets
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import quote

from . import personal, desk_origin, desk_api, desk_flow, desk_view, experience, teach


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_bytes(self, code, body, mime="application/json; charset=utf-8", name=None):
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            getattr(self,'image_policy','')+"default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
        )
        if name:
            self.send_header(
                "Content-Disposition", "attachment; filename*=UTF-8''" + quote(name, safe="")
            )
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Host") != self.server.host:
            return self.send_bytes(403, b"{}")
        asset = {
            "/": (desk_view.HTML, "text/html"),
            "/style.css": (desk_view.CSS, "text/css"),
            "/ui.js": (desk_view.JS, "text/javascript"),
        }.get(self.path)
        if not asset:
            return self.send_bytes(404, b"{}")
        self.send_bytes(200, asset[0].encode(), asset[1] + "; charset=utf-8")

    def do_POST(self):
        if (
            self.path != "/api"
            or self.headers.get("Host") != self.server.host
            or self.headers.get("Origin") != "http://" + self.server.host
            or self.headers.get_content_type() != "application/json"
            or not secrets.compare_digest(
                self.headers.get("Authorization", "").encode(),
                ("Bearer " + self.server.session).encode(),
            )
        ):
            return self.send_bytes(403, b"{}")
        service = self.server.service
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size < 32768:
                raise ValueError("请求长度不合法。")
            data = json.loads(self.rfile.read(size))
            if not isinstance(data, dict) or not all(isinstance(v, str) for v in data.values()):
                raise ValueError("请求格式错误。")
            if data.get("action") == "diagnostics":
                return self.send_bytes(200, json.dumps(personal.diagnostics(service)).encode())
            owner, chat, scope = desk_flow.identity(service)
            with self.server.binding:
                if self.server.scope is None:
                    # Self-chat discovery runs after the HTTP listener starts.
                    self.server.scope = scope
            if scope != self.server.scope:
                raise ValueError("本人会话已变化，请重新启动工作台。")
            op = data["action"]
            if op == "panel":
                from . import routing
                result = routing.panel(service, data)
                if (owner, chat, scope) != desk_flow.identity(service):
                    raise ValueError("本人会话已变化。")
            elif op == "learning":
                from . import learning
                result = learning.handle(service, data)
                if desk_flow.identity(service)[2] != scope:
                    raise ValueError("本人账号已变化。")
            elif op == "case":
                from . import casework
                result = casework.handle(service, data)
                if (owner,chat,scope) != desk_flow.identity(service):
                    raise ValueError("账号已改变，请重新打开。")
            elif op == "sources":
                result = desk_origin.read(service, data.get("keys", "").split(","))
            elif op == "places":
                from . import places
                result = places.handle(service, data)
            elif op == "connections":
                from . import access
                result = access.models(service, data)
                if (owner, chat, scope) != desk_flow.identity(service):
                    raise ValueError("请重新核对本人连接。")
            elif op == "sourceSearch":
                from . import source_search
                result=source_search.search(service,{k:v for k,v in data.items() if k!="action"})
                if (owner,chat,scope)!=desk_flow.identity(service):
                    raise ValueError("账号已改变，请重开工作台。")
            elif op == "businessTools":
                from . import gateway_tools
                result = gateway_tools.inspect(service, scope)
            elif op == "directory":
                from . import company
                result = company.directory(service, data)
                if (owner, chat, scope) != desk_flow.identity(service):
                    raise ValueError("本人身份已变化。")
            elif op == "models":
                from . import desk_models
                result = desk_models.describe(service)
                if (owner, chat, scope) != desk_flow.identity(service):
                    raise ValueError("本人身份已变化。")
            elif op == "check":
                result = personal.check(service)
            elif op == "settings":
                result = personal.save(service, data)
            elif op == "snapshot":
                result = desk_api.snapshot(service)
            elif op == "knowledge":
                result = desk_api.library(service.home, data.get("text", ""), owner=owner,
                                          page=data.get("page", "1"), category=data.get("category", "all"),
                                          store=service.store, chat=chat)
            elif op == "file":
                item = desk_api.resolve(service, data, None)
                private_group = item.get("binding") and item.get("label") in ("待本人核对", "本人已验收")
                if private_group:
                    desk_api._confirm_origin(service, item, unchanged=True)
                if not (item.get("context") or private_group) or not item["key"].startswith("T"):
                    raise ValueError("此处不可打开其他会话的文件。")
                task = service.store.task_by_card_no(int(item["key"][1:]))
                if task["attempts"] != item["attempt"] or (task["chat_id"] != chat and not private_group):
                    raise ValueError("任务已变化，请刷新。")
                name, raw = desk_flow.artifact(service.home, task, int(data["index"]), service.store.connection)
                return self.send_bytes(200, raw, "application/octet-stream", name)
            else:
                result = desk_api.action(service, data)
            response = json.dumps(result, ensure_ascii=False).encode()
        except (KeyError, TypeError, ValueError, IndexError, OverflowError) as exc:
            return self.send_bytes(400, json.dumps({"error": str(exc)[:200]}).encode())
        except OSError:
            return self.send_bytes(409, json.dumps({"error": "文件不可用，请检查交付物。"}).encode())
        except Exception:
            logging.exception("workspace request failed")
            return self.send_bytes(500, json.dumps({"error": "处理异常，请核对工作台记录。"}).encode())
        self.send_bytes(200, response)


class Server(HTTPServer):
    # A Feishu read must not monopolize the workspace. Reuse a bounded number
    # of threads because each thread owns a persistent SQLite connection.
    def __init__(self, *args):
        self.binding = threading.Lock()
        self.slots = threading.BoundedSemaphore(8)
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="desk")
        super().__init__(*args)

    def process_request(self, request, address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        self.pool.submit(self._handle, request, address)

    def _handle(self, request, address):
        try:
            self.finish_request(request, address)
        except (OSError, TimeoutError):
            pass
        finally:
            self.shutdown_request(request)
            self.slots.release()

    def server_close(self):
        super().server_close()
        self.pool.shutdown(wait=True)

    def get_request(self):
        conn, addr = super().get_request()
        conn.settimeout(2)
        return conn, addr


def start(service):
    page = service.home / "workspace.html"
    srv = Server(("127.0.0.1", 0), Handler)
    srv.timeout = 0.3
    srv.service = service
    srv.host = "127.0.0.1:%d" % srv.server_port
    srv.session = secrets.token_urlsafe(36)
    owner = service.config.get("target_open_id")
    chat = teach.enabled_chat(service.home)
    srv.scope = experience.scope_key(owner, chat) if owner and chat else None
    if owner and service.store.meta("workspace_owner") is None:
        service.store.set_meta("workspace_owner", owner)
    url = "http://" + srv.host + "/#" + srv.session
    temp = page.with_name(".launch-" + secrets.token_hex(8))
    try:
        with os.fdopen(
            os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8"
        ) as f:
            f.write(
                '<!doctype html><meta charset="utf-8"><meta name="referrer" content="no-referrer"><meta http-equiv="refresh" content="0;url='
                + url
                + '"><title>飞书助理</title><a href="'
                + url
                + '">打开个人工作台</a>'
            )
        os.replace(temp, page)
    except BaseException:
        srv.server_close()
        raise

    def serve():
        try:
            while not service.stop.is_set():
                srv.handle_request()
        finally:
            srv.server_close()
            if page.exists() and srv.session in page.read_text(encoding="utf-8"):
                page.unlink(missing_ok=True)

    thread = threading.Thread(target=serve, name="personal-workspace", daemon=True)
    service.threads.append(thread)
    thread.start()
    from . import casework
    watcher = threading.Thread(target=casework.run, args=(service,), name="private-casework", daemon=True)
    service.threads.append(watcher)
    watcher.start()
    return srv
