"""Loopback web UI: static files, the read-only JSON API and human write actions."""

import hmac
import json
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote, urlsplit

from agent_org.api.actions import ActionError, Actions, Launcher
from agent_org.api.http import _response
from agent_org.board import Board

STATIC = Path(__file__).with_name("static")
_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
}
_TOKEN_META = b'<meta name="org-token" content="">'
_MAX_BODY = 4096
_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def static_file(static: Path, request_path: str) -> Path | None:
    """Map a URL path to a packaged static file, or None if it is not one."""
    name = request_path.lstrip("/") or "index.html"
    parts = name.split("/")
    if "\\" in name or any(part in ("", ".", "..") for part in parts):
        return None
    base = static.resolve()
    path = base.joinpath(*parts).resolve()
    if not path.is_relative_to(base) or path.suffix not in _TYPES or not path.is_file():
        return None
    return path


def server(
    store: Board,
    root: Path,
    port: int,
    *,
    static: Path = STATIC,
    config_path: Path | None = None,
    launcher: Launcher | None = None,
) -> ThreadingHTTPServer:
    """Serve the UI. POST /api/... writes need the per-process token from index.html."""
    token = secrets.token_urlsafe(32)
    actions = Actions(store, root, config_path, launcher)

    class Handler(BaseHTTPRequestHandler):
        def _origins(self) -> set[str]:
            port = cast(ThreadingHTTPServer, self.server).server_port
            return {f"http://localhost:{port}", f"http://127.0.0.1:{port}"}

        def _host_ok(self) -> bool:
            host = self.headers.get("Host", "").lower()
            port = cast(ThreadingHTTPServer, self.server).server_port
            if host in {
                "localhost",
                "127.0.0.1",
                f"localhost:{port}",
                f"127.0.0.1:{port}",
            }:
                return True
            self._json(403, {"error": "invalid host"})
            return False

        def do_POST(self) -> None:
            if not self._host_ok():
                return
            url = urlsplit(self.path)
            origin = self.headers.get("Origin")
            site = self.headers.get("Sec-Fetch-Site")
            if origin not in self._origins() or site not in (None, "same-origin"):
                self._json(403, {"error": "跨來源請求被拒絕。"})
                return
            supplied = self.headers.get("X-Org-Token", "")
            if not hmac.compare_digest(supplied.encode(), token.encode()):
                self._json(403, {"error": "操作權杖無效，請重新整理頁面。"})
                return
            content_type = self.headers.get("Content-Type", "").split(";")[0].strip()
            if content_type != "application/json":
                self._json(415, {"error": "需要 JSON 請求。"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if not 0 <= length <= _MAX_BODY or not url.path.startswith("/api/"):
                self._json(400, {"error": "請求格式不正確。"})
                return
            try:
                body: Any = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ActionError(400, "請求格式不正確。")
                path = unquote(url.path.removeprefix("/api"))
                status, value = 200, actions.handle(path, body)
            except ActionError as error:
                status, value = error.status, {"error": str(error)}
                if error.details:
                    value["details"] = error.details
            except ValueError:
                status, value = 400, {"error": "請求格式不正確。"}
            except Exception:  # noqa: BLE001 - never leak paths or tracebacks
                status, value = 500, {"error": "寫入失敗，請查看 Runner 的終端機。"}
            self._json(status, value)

        def do_GET(self) -> None:
            if not self._host_ok():
                return
            url = urlsplit(self.path)
            if url.path in ("/api/settings", "/api/audit"):
                try:
                    self._json(
                        200,
                        actions.settings()
                        if url.path == "/api/settings"
                        else actions.audit(),
                    )
                except Exception:  # noqa: BLE001 - keep the UI polling alive
                    self._json(500, {"error": "internal error"})
                return
            if url.path == "/api" or url.path.startswith("/api/"):
                request = url.path.removeprefix("/api") + (
                    f"?{url.query}" if url.query else ""
                )
                try:
                    status, value = _response(store, root, request)
                except (OverflowError, ValueError):
                    status, value = 400, {"error": "invalid request"}
                except Exception:  # noqa: BLE001 - keep the UI polling alive
                    status, value = 500, {"error": "internal error"}
                self._json(status, value)
                return
            path = static_file(static, url.path)
            if path is None:
                self._send(404, b"Not found", "text/plain; charset=utf-8")
                return
            data = path.read_bytes()
            if path.name == "index.html" and path.parent == static.resolve():
                data = data.replace(
                    _TOKEN_META,
                    f'<meta name="org-token" content="{token}">'.encode(),
                )
            self._send(200, data, _TYPES[path.suffix])

        def _json(self, status: int, value: object) -> None:
            data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
            self._send(status, data, "application/json; charset=utf-8")

        def _send(self, status: int, data: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", _POLICY)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
