"""Loopback server: the web UI with its own JSON API, and the API for outside agents."""

import hmac
import json
import logging
import os
import re
import secrets
import shutil
import socket
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from tempfile import TemporaryFile
from threading import Event
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from agent_org import artifacts, attachments, cortex
from agent_org.adapters.registry import AdapterRegistry, default_registry
from agent_org.api import requests
from agent_org.api.actions import ActionError, Actions, Launcher, RuntimeControl
from agent_org.api.agent import (
    MAX_BODY,
    PREFIX,
    AgentApi,
    ArtifactZip,
    Download,
    agent_path,
    attachment_list,
    openapi,
)
from agent_org.api.http import LoopbackServer, _response
from agent_org.board import Board
from agent_org.config import load_effective_projects
from agent_org.dev import static_versions
from agent_org.roles_admin import append_audit
from agent_org.runner.chat import Chat
from agent_org.runner.worktree import card_lock
from agent_org.settings import SettingsStore
from agent_org.ui.auth import AuthManager, WebConfig

LOG = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("static")
_PUBLIC_STATIC = frozenset({
    "login.html",
    "login.js",
    "favicon.svg",
    "css/base.css",
    "css/pages.css",
})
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


_NEEDS_TOKEN = "需要有效的存取權杖：Authorization: Bearer <token>。請使用者在 Agent Org 的設定頁建立。"
_RAW_UPLOAD = (
    "這裡不收表單（multipart）。請把檔案內容直接當成請求內容送出，檔名放在 X-Filename 標頭，"
    "例如：curl --data-binary @report.csv -H 'X-Filename: report.csv'。"
)
# Views that only change when the board does; a page polls them every few seconds.
_BOARD_VIEW = re.compile(r"/api/(board|chat|requests|card_history/.+)")


class UiServer(LoopbackServer):
    # Each tab opens several connections at once; the default backlog of 5 refuses some of them.
    request_queue_size = 128
    chat: Chat
    actions: Actions

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Browsers drop connections on every page change; that is not worth a traceback.
        if not isinstance(sys.exception(), ConnectionError):
            super().handle_error(request, client_address)


def worker_idle(store: Board) -> bool:
    # Waiting for a person (including a provider login) needs no running process.
    return not (
        store.active_runs() or store.list(state="in_review")
        # An error while dispatching is tried again without anybody.
        or any(card["kind"] == "task" and (card["dispatch_hold"] or "dispatch_error") == "dispatch_error"
               for card in store.startable())
        or any(schedule["next_at"] for schedule in store.schedules.list())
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
    host: str = "127.0.0.1",
    static: Path = STATIC,
    config_path: Path | None = None,
    launcher: Launcher | None = None,
    registry: AdapterRegistry | None = None,
    runtime: RuntimeControl | None = None,
    closing: Event | None = None,
    dev: bool = False,
    web_config: WebConfig | None = None,
) -> UiServer:
    """Serve the UI and the agent API.

    The page writes through POST /api/... with the per-process token from index.html.
    Everything under /api/v1 needs an access token issued by a person instead.
    When ``ORG_ADMIN_PASSWORD`` is set, the web UI requires signing in first.
    """
    listener = os.environ.pop("ORG_LISTENER_FD", None)
    if listener:
        runtime = None  # Managed accounts always stay on their own board.
    web = web_config or WebConfig.from_env()
    auth = AuthManager(web)
    token = secrets.token_urlsafe(32)
    generation = secrets.token_urlsafe(12)
    config_path = config_path or root / "runner" / "config.yaml"
    registry = registry or default_registry()
    chat = Chat(store, root, config_path, registry)
    actions = Actions(store, root, config_path, launcher, chat, runtime, registry=registry)
    agents = AgentApi(store, root, actions, chat, closing)
    settings = SettingsStore.for_config(config_path)

    class Handler(BaseHTTPRequestHandler):
        timeout = 5
        etag: str | None = None
        extra_headers: tuple[tuple[str, str], ...] = ()

        def parse_request(self) -> bool:
            if not super().parse_request():
                return False
            self.path = web.local_path(self.path)
            return True

        def _origins(self) -> set[str]:
            return web.origins(self.headers.get("Host", ""))

        def _host_ok(self) -> bool:
            if self._origins():
                return True
            self._json(403, {"error": "invalid host"})
            return False

        def _is_https(self) -> bool:
            proto = self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
            return proto == "https" or web.secure_cookie_default

        def _authenticated(self) -> bool:
            return auth.is_authenticated(self.headers.get("Cookie"))

        def _public_asset(self, request_path: str) -> bool:
            name = request_path.lstrip("/") or "index.html"
            return name in _PUBLIC_STATIC or name.startswith("fonts/")

        def _agent_path(self, path: str) -> str:
            return agent_path(path, self.headers.get("Authorization", ""), self.headers.get("Sec-Fetch-Site"))

        def do_POST(self) -> None:
            self.extra_headers = ()
            url = urlsplit(self.path)
            files = self._agent_path(url.path).rstrip("/")
            if files in ("/api/attachments", f"{PREFIX}/attachments"):
                self._upload_attachment(agent=files.startswith(PREFIX))
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            large = (
                url.path.rstrip("/") in ("/api/chat", "/api/artifacts/delete")
                or url.path.startswith(f"{PREFIX}/")
                or re.fullmatch(r"/api/projects/[^/]+/schedules(?:/[^/]+/edit)?/?", url.path)
                or re.fullmatch(r"/api/roles/[^/]+/definition/?", url.path)
            )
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
            content_type = self.headers.get("Content-Type", "").split(";")[0].strip()
            if content_type != "application/json":
                self._json(415, {"error": "需要 JSON 請求。"})
                return
            if length != len(payload) or not url.path.startswith("/api/"):
                self._json(400, {"error": "請求格式不正確。"})
                return
            if url.path.rstrip("/") == "/api/auth/login":
                self._login(payload)
                return
            if not self._authenticated():
                self._json(401, {"error": "請先登入。"})
                return
            supplied = self.headers.get("X-Org-Token", "")
            if not listener and not hmac.compare_digest(supplied.encode(), token.encode()):
                self._json(403, {"error": "操作權杖無效，請重新整理頁面。"})
                return
            if url.path.rstrip("/") == "/api/auth/logout":
                auth.logout(self.headers.get("Cookie"))
                self.extra_headers = (
                    ("Set-Cookie", auth.cookie_header(None, secure=self._is_https())),
                )
                self._json(200, {"ok": True})
                return
            try:
                body: Any = json.loads(payload or b"{}")
                if not isinstance(body, dict):
                    raise ActionError(400, "請求格式不正確。")
                path = unquote(url.path.removeprefix("/api"))
                if listener and path == "/cortex":
                    try:
                        cortex.change_link(store, root, body, config_path)
                    except ValueError as error:
                        raise ActionError(400, str(error)) from error
                    value: dict[str, Any] = {"ok": True}
                elif path.rstrip("/") == "/attachments/from-artifact":
                    run_id = body.get("run_id")
                    rel = body.get("path")
                    if not isinstance(run_id, str) or not isinstance(rel, str):
                        raise ActionError(400, "需要 run_id 與 path。")
                    try:
                        value = attachments.save_from_artifact(store, run_id, rel)
                    except FileNotFoundError as error:
                        raise ActionError(404, str(error)) from error
                    except ValueError as error:
                        raise ActionError(400, str(error)) from error
                    append_audit(store.path.parent, "human-ui", "promote_artifact", f"attachment:{value['id']}")
                elif (pin_match := re.fullmatch(r"/attachments/([^/]+)/pin/?", path)):
                    pinned = body.get("pinned")
                    if not isinstance(pinned, bool):
                        raise ActionError(400, "pinned 必須是布林值。")
                    found = attachments.pin_attachment(store, unquote(pin_match[1]), pinned)
                    if found is None:
                        raise ActionError(404, "找不到這個附件。")
                    append_audit(
                        store.path.parent, "human-ui", "pin_attachment", f"attachment:{found['id']}", after=pinned
                    )
                    value = found
                elif path.rstrip("/") == "/artifacts/cleanup":
                    value = attachments.cleanup_expired(store)
                    append_audit(store.path.parent, "human-ui", "cleanup_artifacts", "runtime:attachments")
                elif path.rstrip("/") == "/artifacts/delete":
                    value = self._delete_artifacts(body.get("files"))
                elif path.rstrip("/") == "/artifacts/quota":
                    value = self._set_artifact_quota(body.get("bytes"))
                else:
                    value = actions.handle(path, body)
                status = {
                    "/chat": 202,
                    "/projects": 201,
                    "/settings/runtime": 202,
                    "/attachments/from-artifact": 201,
                }.get(path.rstrip("/"), 200)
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

        def _login(self, payload: bytes) -> None:
            if not auth.enabled:
                self._json(404, {"error": "沒有啟用帳號登入。"})
                return
            try:
                body: Any = json.loads(payload or b"{}")
            except ValueError:
                self._json(400, {"error": "請求格式不正確。"})
                return
            if (
                not isinstance(body, dict)
                or not isinstance(body.get("username"), str)
                or not isinstance(body.get("password"), str)
            ):
                self._json(400, {"error": "請輸入帳號與密碼。"})
                return
            username = body["username"].strip()
            client = web.client_address(
                str(self.client_address[0]), self.headers.get_all("X-Forwarded-For") or []
            )
            try:
                session_id, limited = auth.login(username, body["password"], client, self.headers.get("Cookie"))
            except UnicodeEncodeError:  # JSON can hold half a character, which is no text.
                self._json(400, {"error": "請輸入帳號與密碼。"})
                return
            if session_id is None:
                if limited:
                    self._json(429, {"error": "嘗試次數過多，請一分鐘後再試。"})
                else:
                    self._json(401, {"error": "帳號或密碼不正確。"})
                return
            self.extra_headers = (
                ("Set-Cookie", auth.device_header(username, secure=self._is_https())),
                ("Set-Cookie", auth.cookie_header(session_id, secure=self._is_https())),
            )
            self._json(200, {"ok": True})

        def do_GET(self) -> None:
            self.extra_headers = ()
            url = urlsplit(self.path)
            if url.path == "/healthz":
                self._json(200, {"ok": True})
                return
            if not self._host_ok():
                return
            if web.base_path and url.path == web.base_path:  # The page's own links need the final slash.
                self.extra_headers = (("Location", web.cookie_path),)
                self._send(302, b"", "text/plain; charset=utf-8")
                return
            value: object
            if url.path in (PREFIX, f"{PREFIX}/", f"{PREFIX}/openapi.json"):
                origin = web.public_origin or f"http://{self.headers.get('Host', '')}"
                self._json(200, openapi(f"{origin}{web.base_path}"))
                return
            agent = self._agent_path(url.path)
            if agent.startswith(f"{PREFIX}/"):
                self._agent("GET", agent, url.query, b"")
                return
            # Reads cannot leak to another site, but some of them start a CLI.
            if url.path.startswith("/api/") and self.headers.get("Sec-Fetch-Site") not in (
                None, "same-origin", "none",
            ):
                self._json(403, {"error": "跨來源請求被拒絕。"})
                return
            if url.path == "/api" or url.path.startswith("/api/"):
                if not self._authenticated():
                    self._json(401, {"error": "請先登入。"})
                    return
            elif auth.enabled and not self._authenticated():
                if url.path in ("/", "/index.html", "/login"):
                    login_path = static_file(static, "/login.html")
                    if login_path is None:
                        self._send(404, b"Not found", "text/plain; charset=utf-8")
                        return
                    self._send(200, login_path.read_bytes(), _TYPES[".html"])
                    return
                if not self._public_asset(url.path):
                    self._json(401, {"error": "請先登入。"})
                    return
            elif url.path == "/login":
                self.extra_headers = (("Location", web.cookie_path),)
                self._send(302, b"", "text/plain; charset=utf-8")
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
            project_remote = re.fullmatch(r"/api/projects/([^/]+)/remote", url.path)
            if project_remote:
                try:
                    self._json(200, actions.project_remote(unquote(project_remote[1])))
                except ActionError as error:
                    self._json(error.status, {"error": str(error)})
                return
            project_schedules = re.fullmatch(r"/api/projects/([^/]+)/schedules", url.path)
            if project_schedules:
                try:
                    self._json(200, actions.project_schedules(unquote(project_schedules[1])))
                except ActionError as error:
                    self._json(error.status, {"error": str(error)})
                return
            library = re.fullmatch(r"/api/library(?:/([^/]+))?", url.path)
            if library:
                try:
                    self._json(200, actions.library(unquote(library[1]) if library[1] else None))
                except ActionError as error:
                    self._json(error.status, {"error": str(error)})
                except Exception:
                    LOG.exception("Request failed: GET %s", url.path)
                    self._json(500, {"error": "internal error"})
                return
            if url.path == "/api/login/status":
                session_id = parse_qs(url.query, max_num_fields=4).get("id", [""])[0]
                status_data = actions.login_status(session_id) if session_id else None
                if status_data is None:
                    self._json(404, {"error": "找不到這個登入流程。"})
                else:
                    self._json(200, status_data)
                return
            if url.path == "/api/requests" or url.path.startswith("/api/requests/"):
                try:
                    status, value = self._requests(url.path.removeprefix("/api/requests"), url.query)
                except Exception:
                    LOG.exception("Request failed: GET %s", url.path)
                    status, value = 500, {"error": "internal error"}
                self._json(status, value)
                return
            artifact = re.fullmatch(r"/api/runs/([^/]+)/artifacts/(.+)", url.path)
            if artifact:
                inline = parse_qs(url.query).get("inline") == ["1"]
                self._artifact(unquote(artifact[1]), unquote(artifact[2]), inline=inline)
                return
            if url.path.rstrip("/") == "/api/artifacts":
                self._json(200, artifacts.listing(store, settings))
                return
            if archive := re.fullmatch(r"/api/cards/([^/]+)/artifacts\.zip", url.path):
                card_id = unquote(archive[1])
                self._send_artifact_zip(f"{card_id}.zip", artifacts.latest_files(store, card_id))
                return
            if url.path.rstrip("/") == "/api/attachments":
                self._json(200, attachment_list(store))
                return
            attachment = re.fullmatch(r"/api/attachments/([^/]+)", url.path)
            if attachment:
                inline = parse_qs(url.query).get("inline") == ["1"]
                self._download_attachment(unquote(attachment[1]), inline=inline)
                return
            if listener and url.path == "/api/cortex":
                self._json(200, cortex.links(store, root, config_path))
                return
            if listener and url.path == "/api/idle":
                self._json(200, not chat.live and worker_idle(store))
                return
            if url.path in ("/api/settings", "/api/audit"):
                try:
                    self._json(
                        200,
                        actions.settings()
                        if url.path == "/api/settings"
                        else actions.audit_log(),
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
                auth_meta = b'<meta name="org-auth" content="1">' if auth.enabled else b""
                data = data.replace(
                    _TOKEN_META,
                    f'<meta name="org-token" content="{token}">'.encode()
                    + auth_meta
                    + (_DEV_SCRIPT if dev else b""),
                )
            self._send(200, data, _TYPES[path.suffix])

        def _requests(self, path: str, query: str) -> tuple[int, object]:
            if chat.history(limit=1)["busy"]:
                self.etag = None  # Reading a running turn also ends one whose server died.
            if not path:
                every = parse_qs(query).get("all") == ["1"]
                return 200, requests.listing(store, everything=every, awaiting=actions.open_talk())
            projects = load_effective_projects(root, actions.config_path)
            found = requests.detail(store, unquote(path[1:]), projects, actions.open_talk())
            return (200, found) if found else (404, {"error": "找不到這件工作。"})

        def _send_file(
            self,
            target: Path,
            *,
            name: str | None = None,
            mime: str | None = None,
            inline: bool = False,
        ) -> None:
            try:
                data = target.read_bytes()
            except OSError:
                self._json(404, {"error": "無法讀取這個檔案。"})
                return
            filename = name or target.name
            media_type = (
                mime if mime and mime in attachments.PREVIEW_TYPES else attachments.guess_mime(filename)
            )
            self._file_disposition(filename, inline=inline and media_type in attachments.PREVIEW_TYPES)
            if media_type.startswith("text/"):
                media_type = f"{media_type}; charset=utf-8"
            self._send(200, data, media_type)

        def _file_disposition(self, filename: str, *, inline: bool = False) -> None:
            disposition_kind = "inline" if inline else "attachment"
            ascii_name = "".join(
                ch if 32 <= ord(ch) < 127 and ch not in '"\\;' else "_" for ch in filename
            )
            self.extra_headers = ((
                "Content-Disposition",
                (
                    f'{disposition_kind}; filename="{ascii_name or "file"}"; '
                    f"filename*=UTF-8''{quote(filename, safe='')}"
                ),
            ),)

        def _send_artifact_zip(self, name: str, files: list[tuple[str, Path, int]]) -> None:
            with TemporaryFile() as archive:
                if not files or not artifacts.write_zip(files, archive):
                    self._json(404, {"error": "找不到這張任務的成果檔案。"})
                    return
                size = archive.tell()
                archive.seek(0)
                self._file_disposition(name)
                self._send_headers(200, size, "application/zip")
                shutil.copyfileobj(archive, self.wfile)

        def _delete_artifacts(self, files: object) -> dict[str, int]:
            if not isinstance(files, list) or len(files) > artifacts.MAX_DELETE_ITEMS or any(
                not isinstance(item, dict) or not isinstance(item.get("run_id"), str)
                or not isinstance(item.get("path"), str) for item in files
            ):
                raise ActionError(400, f"files 必須是包含 run_id 與 path 的清單，一次最多 {artifacts.MAX_DELETE_ITEMS} 筆。")
            with card_lock(store.path.parent, artifacts.STORAGE_LOCK) as locked:
                if not locked:
                    raise ActionError(409, "成果庫正在儲存檔案，請稍後再試。")
                result = artifacts.delete_files(store, [(item["run_id"], item["path"]) for item in files])
                append_audit(store.path.parent, "human-ui", "delete_artifacts", "runtime:artifacts", files=files, **result)
            return result

        def _set_artifact_quota(self, size: object) -> dict[str, int]:
            if type(size) is not int or size < artifacts.MIN_QUOTA_BYTES:
                raise ActionError(400, f"容量上限至少是 {artifacts.MIN_QUOTA_BYTES // artifacts.MIB} MiB。")
            with card_lock(store.path.parent, artifacts.STORAGE_LOCK) as locked:
                if not locked:
                    raise ActionError(409, "成果庫正在儲存檔案，請稍後再試。")
                before = artifacts.quota_bytes(settings)
                settings.set_setting(artifacts.QUOTA_SETTING, size)
                append_audit(store.path.parent, "human-ui", "set_artifact_quota", "runtime:artifacts", before=before, after=size)
            return {"quota_bytes": size}

        def _artifact(self, run_id: str, relative: str, *, inline: bool = False) -> None:
            target = requests.artifact_file(store, run_id, relative)
            if target is None:
                self._json(404, {"error": "找不到這個產出檔案。"})
                return
            self._send_file(target, inline=inline)

        def _download_attachment(self, attachment_id: str, *, inline: bool = False) -> None:
            found = attachments.attachment_file(store, attachment_id)
            if found is None:
                self._json(404, {"error": "找不到這個附件。"})
                return
            meta, target = found
            self._send_file(target, name=meta["name"], mime=meta["mime"], inline=inline)

        def _upload_attachment(self, *, agent: bool) -> None:
            """Store the request body, which is the file itself, for the page or an outside agent."""
            if not self._host_ok():
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            origin = self.headers.get("Origin")
            mime = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            who = agents.authenticate(self.headers.get("Authorization", "")) if agent else None
            supplied = self.headers.get("X-Org-Token", "")
            refusal: tuple[int, str] | None = None
            if origin not in (self._origins() | {None} if agent else self._origins()) or (
                not agent and self.headers.get("Sec-Fetch-Site") not in (None, "same-origin")
            ):
                refusal = 403, "跨來源請求被拒絕。"
            elif agent and who is None:
                refusal = 401, _NEEDS_TOKEN
            elif not agent and not self._authenticated():
                refusal = 401, "請先登入。"
            elif not agent and not listener and not hmac.compare_digest(supplied.encode(), token.encode()):
                refusal = 403, "操作權杖無效，請重新整理頁面。"
            elif mime.startswith("multipart/"):
                refusal = 415, _RAW_UPLOAD
            elif not 0 < length <= attachments.MAX_FILE_BYTES:
                limit = attachments.MAX_FILE_BYTES // (1024 * 1024)
                refusal = 400, f"檔案大小必須介於 1 byte 到 {limit} MB 之間。"
            data = b""
            try:
                if refusal:
                    # While the sender is still uploading, an answer gets lost with the connection.
                    left = min(length, 2 * attachments.MAX_FILE_BYTES)
                    while left > 0 and (part := self.rfile.read(min(left, 65536))):
                        left -= len(part)
                else:
                    self.connection.settimeout(30)
                    data = self.rfile.read(length)
            except OSError:
                return
            finally:
                self.connection.settimeout(self.timeout)
            if refusal:
                self._json(refusal[0], {"error": refusal[1]})
                return
            if len(data) != length:
                self._json(400, {"error": "檔案上傳不完整。"})
                return
            if mime == "application/x-www-form-urlencoded":
                mime = ""  # What curl calls any body, so it says nothing about the file.
            try:
                meta = attachments.save_upload(store, unquote(self.headers.get("X-Filename", "file")), data, mime=mime)
                append_audit(
                    store.path.parent, f"agent:{who}" if agent else "human-ui", "upload_attachment",
                    f"attachment:{meta['id']}",
                )
            except ValueError as error:
                self._json(400, {"error": str(error)})
            except Exception:
                LOG.exception("Upload failed")
                self._json(500, {"error": "檔案沒有存下來。請再試一次，仍然失敗時請查看 Agent Org 的終端機。"})
            else:
                self._json(201, meta)

        def _agent(self, method: str, path: str, query: str, payload: bytes | None) -> None:
            value: object
            # Browsers send Origin on writes from any page; an agent has no reason to.
            origin = self.headers.get("Origin")
            if origin is not None and origin not in self._origins():
                self._json(403, {"error": "跨來源請求被拒絕。"})
                return
            who = agents.authenticate(self.headers.get("Authorization", ""))
            if who is None:
                self._json(401, {"error": _NEEDS_TOKEN})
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
            if isinstance(value, Download):
                self._send_file(value.path, name=value.name, mime=value.mime, inline=value.inline)
            elif isinstance(value, ArtifactZip):
                self._send_artifact_zip(value.name, value.files)
            else:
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
            self._send_headers(status, len(data), content_type)
            self.wfile.write(data)

        def _send_headers(self, status: int, length: int, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if status != 304:
                self.send_header("Content-Length", str(length))
            if self.etag and status in (200, 304):
                self.send_header("ETag", self.etag)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", _POLICY)
            self.send_header("X-Org-Generation", generation)
            for name, value in self.extra_headers:
                self.send_header(name, value)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            pass

    http = UiServer((host, port), Handler, bind_and_activate=not listener)
    if listener:
        http.socket.close()
        http.socket = socket.socket(fileno=int(listener))
        http.socket.set_inheritable(False)
        http.server_port = port
    http.chat = chat
    http.actions = actions
    if listener or runtime is not None:
        http.daemon_threads = False
    chat.resume()  # Messages that were still waiting when the last server closed.
    return http
