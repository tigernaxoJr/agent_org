"""Loopback server: the web UI with its own JSON API, and the API for outside agents."""

import hmac
import json
import logging
import re
import secrets
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event
from typing import Any, cast
from urllib.parse import parse_qs, unquote, urlsplit

from agent_org.adapters.registry import AdapterRegistry, default_registry
from agent_org.api.actions import ActionError, Actions, Launcher, RuntimeControl
from agent_org.api.agent import MAX_BODY, PREFIX, AgentApi, openapi
from agent_org.api.http import LoopbackServer, _response
from agent_org.board import Board
from agent_org.dev import static_versions
from agent_org.runner.chat import Chat

LOG = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("static")
_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
}
_TOKEN_META = b'<meta name="org-token" content="">'
_DEV_SCRIPT = b'<script type="module" src="dev.js"></script>'
_MAX_BODY = 4096
_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; font-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


# Views that only change when the board does; a page polls them every few seconds.
_BOARD_VIEW = re.compile(r"/api/(board|chat|card_history/.+)")


class UiServer(LoopbackServer):
    # Each tab opens several connections at once; the default backlog of 5 refuses some of them.
    request_queue_size = 128
    chat: Chat
    actions: Actions

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Browsers drop connections on every page change; that is not worth a traceback.
        if not isinstance(sys.exception(), ConnectionError):
            super().handle_error(request, client_address)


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
    host: str = "127.0.0.1",
    static: Path = STATIC,
    config_path: Path | None = None,
    launcher: Launcher | None = None,
    registry: AdapterRegistry | None = None,
    runtime: RuntimeControl | None = None,
    closing: Event | None = None,
    dev: bool = False,
) -> UiServer:
    """Serve the UI and the agent API.

    The page writes through POST /api/... with the per-process token from index.html.
    Everything under /api/v1 needs an access token issued by a person instead.
    """
    token = secrets.token_urlsafe(32)
    generation = secrets.token_urlsafe(12)
    config_path = config_path or root / "runner" / "config.yaml"
    registry = registry or default_registry()
    chat = Chat(store, root, config_path, registry)
    actions = Actions(store, root, config_path, launcher, chat, runtime)
    agents = AgentApi(store, root, actions, chat, closing)

    class Handler(BaseHTTPRequestHandler):
        timeout = 5
        etag: str | None = None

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
            url = urlsplit(self.path)
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            large = url.path.rstrip("/") == "/api/chat" or url.path.startswith(f"{PREFIX}/")
            maximum = MAX_BODY if large else _MAX_BODY
            payload = b""
            if 0 < length <= maximum:
                # Closing a Windows socket with unread bytes can discard a rejection response.
                self.connection.settimeout(5)
                try:
                    payload = self.rfile.read(length)
                except OSError:
                    return
                finally:
                    self.connection.settimeout(self.timeout)
            if not self._host_ok():
                return
            if url.path.startswith(f"{PREFIX}/"):
                self._agent("POST", url.path, url.query, payload if length == len(payload) else None)
                return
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
            if length != len(payload) or not url.path.startswith("/api/"):
                self._json(400, {"error": "請求格式不正確。"})
                return
            try:
                body: Any = json.loads(payload or b"{}")
                if not isinstance(body, dict):
                    raise ActionError(400, "請求格式不正確。")
                path = unquote(url.path.removeprefix("/api"))
                value = actions.handle(path, body)
                status = {"/chat": 202, "/projects": 201, "/settings/runtime": 202}.get(path.rstrip("/"), 200)
            except ActionError as error:
                status, value = error.status, {"error": str(error)}
                if error.details:
                    value["details"] = error.details
            except ValueError:
                status, value = 400, {"error": "請求格式不正確。"}
            except Exception:
                LOG.exception("Request failed: POST %s", url.path)
                status, value = 500, {"error": "寫入失敗，請查看 Agent Org 的終端機。"}
            self._json(status, value)

        def do_GET(self) -> None:
            if not self._host_ok():
                return
            url = urlsplit(self.path)
            value: object
            if url.path in (PREFIX, f"{PREFIX}/", f"{PREFIX}/openapi.json"):
                port = cast(ThreadingHTTPServer, self.server).server_port
                self._json(200, openapi(f"http://127.0.0.1:{port}"))
                return
            if url.path.startswith(f"{PREFIX}/"):
                self._agent("GET", url.path, url.query, b"")
                return
            # Reads cannot leak to another site, but some of them start a CLI.
            if url.path.startswith("/api/") and self.headers.get("Sec-Fetch-Site") not in (
                None, "same-origin", "none",
            ):
                self._json(403, {"error": "跨來源請求被拒絕。"})
                return
            self.etag = f'"{store.version()}"' if _BOARD_VIEW.fullmatch(url.path) else None
            if self.etag and self.headers.get("If-None-Match") == self.etag:
                self._send(304, b"", "application/json; charset=utf-8")
                return
            if dev and url.path == "/api/dev":
                self._json(200, static_versions(static))
                return
            if url.path in ("/api/onboarding", "/api/projects", "/api/chat", "/api/chat/stream"):
                if url.path == "/api/chat/stream":
                    self._chat_stream(url.query)
                    return
                try:
                    after = self._turn_param(url.query, "after", "0")
                    limit = self._turn_param(url.query, "limit", "0")
                except ValueError:
                    self._json(400, {"error": "invalid request"})
                    return
                try:
                    if url.path == "/api/chat":
                        value = history = chat.history(after, limit or None)
                        if history["busy"]:
                            self.etag = None  # Reading a running turn also ends one whose server died.
                    else:
                        value = actions.projects() if url.path == "/api/projects" else actions.onboarding()
                    self._json(200, value)
                except Exception:
                    LOG.exception("Request failed: GET %s", url.path)
                    self._json(500, {"error": "internal error"})
                return
            if url.path in ("/api/settings", "/api/audit"):
                try:
                    self._json(
                        200,
                        actions.settings()
                        if url.path == "/api/settings"
                        else actions.audit(),
                    )
                except Exception:
                    LOG.exception("Request failed: GET %s", url.path)
                    self._json(500, {"error": "internal error"})
                return
            if url.path == "/api" or url.path.startswith("/api/"):
                request = url.path.removeprefix("/api") + (
                    f"?{url.query}" if url.query else ""
                )
                try:
                    status, value = _response(store, root, request, registry, config_path=config_path)
                except (OverflowError, ValueError):
                    status, value = 400, {"error": "invalid request"}
                except Exception:
                    LOG.exception("Request failed: GET %s", url.path)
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
                    f'<meta name="org-token" content="{token}">'.encode()
                    + (_DEV_SCRIPT if dev else b""),
                )
            self._send(200, data, _TYPES[path.suffix])

        def _agent(self, method: str, path: str, query: str, payload: bytes | None) -> None:
            value: object
            # Browsers send Origin on writes from any page; an agent has no reason to.
            origin = self.headers.get("Origin")
            if origin is not None and origin not in self._origins():
                self._json(403, {"error": "跨來源請求被拒絕。"})
                return
            who = agents.authenticate(self.headers.get("Authorization", ""))
            if who is None:
                self._json(401, {
                    "error": "需要有效的存取權杖：Authorization: Bearer <token>。"
                    "請使用者在 Agent Org 的設定頁建立。",
                })
                return
            try:
                if payload is None:
                    raise ActionError(400, "請求內容太大或不完整。")
                body: Any = json.loads(payload or b"{}")
                if not isinstance(body, dict):
                    raise ActionError(400, "請求內容必須是 JSON 物件。")
                status, value = agents.handle(method, path.removeprefix(PREFIX), query, body, who)
            except ActionError as error:
                status, value = error.status, {"error": str(error)}
            except ValueError:
                status, value = 400, {"error": "請求內容不是有效的 JSON，或參數格式不正確。"}
            except Exception:
                LOG.exception("Agent API request failed: %s %s", method, path)
                status, value = 500, {"error": "處理失敗，請查看 Agent Org 的終端機。"}
            self._json(status, value)

        def _json(self, status: int, value: object) -> None:
            data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
            self._send(status, data, "application/json; charset=utf-8")

        @staticmethod
        def _turn_param(query: str, name: str, default: str) -> int:
            values = parse_qs(query, keep_blank_values=True).get(name, [default])
            if len(values) != 1 or not values[0].isascii() or not values[0].isdecimal():
                raise ValueError("invalid turn")
            value = int(values[0])
            if not 0 <= value < 2**63:
                raise ValueError("invalid turn")
            return value

        def _chat_stream(self, query: str) -> None:
            try:
                turn = self._turn_param(query, "turn", "")
            except ValueError:
                self._json(400, {"error": "invalid turn"})
                return
            if chat.turn(turn) is None:
                self._json(404, {"error": "unknown turn"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                for event, value in chat.events(turn, closing=closing):
                    data = json.dumps(value, ensure_ascii=False)
                    message = ": ping" if event == "ping" else f"event: {event}\ndata: {data}"
                    self.wfile.write(f"{message}\n\n".encode())
                    self.wfile.flush()
            except OSError:
                return

        def _send(self, status: int, data: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if status != 304:
                self.send_header("Content-Length", str(len(data)))
            if self.etag and status in (200, 304):
                self.send_header("ETag", self.etag)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", _POLICY)
            self.send_header("X-Org-Generation", generation)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            pass

    http = UiServer((host, port), Handler)
    http.chat = chat
    http.actions = actions
    if runtime is not None:
        http.daemon_threads = False
    return http
