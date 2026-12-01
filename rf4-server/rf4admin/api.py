"""Loopback-only authenticated control endpoint for the native desktop console."""
from __future__ import annotations

import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import secrets
import threading

from rf4state import accounts, dbutil

log = logging.getLogger(__name__)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            dbutil.close_cached()


def build_server(service, port, token):
    if not isinstance(token, str) or len(token) < 32:
        raise ValueError("管理密钥至少32字符。")

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, *_):
            pass  # Never log Authorization or submitted passwords.

        def reply(self, status, obj):
            raw = json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.wfile.write(raw)

        def do_POST(self):
            try:
                hosts = self.headers.get_all("Host", [])
                expected = f"127.0.0.1:{self.server.server_address[1]}"
                auth = self.headers.get_all("Authorization", [])
                if (hosts != [expected] or self.headers.get("Origin") is not None
                        or len(auth) != 1 or not hmac.compare_digest(auth[0].encode(), ("Bearer " + token).encode())):
                    self.reply(403, {"error": "管理身份验证失败。"})
                    return
                lengths = self.headers.get_all("Content-Length", [])
                if (self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
                        or not lengths[0].isascii() or not lengths[0].isdigit()
                        or not 0 < int(lengths[0]) <= 16384
                        or self.headers.get_content_type() != "application/json"):
                    self.reply(400, {"error": "管理请求格式无效。"})
                    return
                raw = self.rfile.read(int(lengths[0]))
                data = json.loads(raw.decode("utf-8"))
                if not isinstance(data, dict):
                    raise ValueError("管理请求必须是对象。")
                routes = {"/status": lambda: service.status(),
                          "/search": lambda: service.search(**data),
                          "/account": lambda: service.account(**data),
                          "/audit": lambda: service.audit(**data),
                          "/player-data": lambda: service.player_data(**data),
                          "/execute": lambda: service.execute(data),
                          "/backup": lambda: service.backup(),
                          "/logs": lambda: service.logs(**data)}
                if self.path not in routes:
                    self.reply(404, {"error": "没有此接口。"})
                    return
                self.reply(200, {"result": routes[self.path]()})
            except (ValueError, TypeError, KeyError, OverflowError) as exc:
                self.reply(400, {"error": str(exc)[:300]})
            except Exception:
                log.exception("管理操作失败")
                self.reply(500, {"error": "操作失败，检查服务端日志；修改若已提交，使用同一操作编号重试。"})

        def do_GET(self):
            self.reply(405, {"error": "仅接受桌面管理端 POST 请求。"})

    return Server(("127.0.0.1", port), Handler)


def start(service, port, config_path=None):
    path = Path(config_path or Path(accounts.DB).parent / "admin-control.json")
    if path.exists():
        config = json.loads(path.read_text(encoding="utf-8"))
        token = config["token"]
    else:
        token = secrets.token_urlsafe(48)
    server = build_server(service, port, token)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        config = dict(host="127.0.0.1", port=server.server_address[1], token=token)
        # Written only on the server, never bundled into the software release.
        temp = path.with_suffix(".tmp")
        descriptor = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(config, stream, indent=2)
        os.replace(temp, path)
    except BaseException:
        server.server_close()
        raise
    worker = threading.Thread(target=server.serve_forever, name="admin-control", daemon=True)
    worker.start()
    log.info("管理接口已启用，仅监听 127.0.0.1:%d", server.server_address[1])
    return server, worker
