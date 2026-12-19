"""Loopback web UI: static files and the read-only JSON API on one port."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from agent_org.api.http import _response
from agent_org.board import Board

STATIC = Path(__file__).with_name("static")
_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
}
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
    store: Board, root: Path, port: int, *, static: Path = STATIC
) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            host = self.headers.get("Host", "").lower()
            port = cast(ThreadingHTTPServer, self.server).server_port
            if host not in {
                "localhost",
                "127.0.0.1",
                f"localhost:{port}",
                f"127.0.0.1:{port}",
            }:
                self._json(403, {"error": "invalid host"})
                return
            url = urlsplit(self.path)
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
            self._send(200, path.read_bytes(), _TYPES[path.suffix])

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
