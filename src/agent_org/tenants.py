"""Shared Agent Org login, capabilities and request routing for one company."""

import asyncio
import hmac
import json
import logging
import os
import re
import sys
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager, closing, suppress
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
import jwt
import uvicorn
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import (
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route

from agent_org import oidc
from agent_org.accounts import ENTERPRISE, Accounts
from agent_org.api.agent import MAX_BODY, PREFIX, agent_path, openapi
from agent_org.api.tokens import token_hash
from agent_org.attachments import MAX_FILE_BYTES, PREVIEW_TYPES
from agent_org.cortex import POLICIES
from agent_org.cortex_oauth import CALLBACK, CortexOAuth
from agent_org.ui import (
    _POLICY,
    _PUBLIC_STATIC,
    _TOKEN_META,
    _TYPES,
    STATIC,
    static_file,
)
from agent_org.ui.auth import EXAMPLE_PASSWORD, AuthManager, WebConfig
from agent_org.workers import Unavailable, Workers

LOG = logging.getLogger(__name__)
_UPLOADS = ("/api/attachments", f"{PREFIX}/attachments")
# As the worker matches them, so nothing else passes for a file here.
_DOWNLOAD = re.compile(
    r"/api/(?:v1/)?(?:attachments/[^/]+|runs/[^/]+/artifacts/.+)"
)


def error(status: int, message: str) -> Response:
    return JSONResponse({"error": message}, status)


def payload(raw: bytes) -> dict[str, Any]:
    value = json.loads(raw or b"{}")
    if not isinstance(value, dict):
        raise TypeError("請提供 JSON 物件。")
    return value


def binding(session: str, tag: str) -> str:
    return sha256(f"{tag}:{session}".encode()).hexdigest()


class Gateway:
    def __init__(self, config: WebConfig, workers: Workers) -> None:
        if not config.auth_enabled:
            raise ValueError("多租戶需要 ORG_ADMIN_PASSWORD。")
        if config.admin_password == EXAMPLE_PASSWORD:
            raise ValueError(
                "ORG_ADMIN_PASSWORD 還是範例檔公開的密碼，請換成自己的長隨機密碼。"
            )
        self.config = config
        self.workers = workers
        self.oauth = CortexOAuth(workers.url)
        self.login = oidc.Login(config)
        self.accounts = workers.accounts
        self.password_jobs = asyncio.Semaphore(1)
        self.auth = AuthManager(config, self.accounts.verify)

    async def _account_job(self, operation: Any, *args: Any) -> Any:
        # Limit simultaneous memory-hard password checks across sessions.
        async with self.password_jobs:
            return await asyncio.to_thread(operation, *args)

    async def handle(self, request: Request) -> Response:
        try:
            response = await self.dispatch(request)
        except (
            TypeError,
            ValueError,
            RecursionError,
            httpx.InvalidURL,
            ClientDisconnect,
        ):
            response = error(400, "請求格式不正確。")
        except PermissionError:
            response = error(403, "沒有操作權限。")
        except Unavailable as problem:
            response = error(503, str(problem))
        except (httpx.HTTPError, OSError):
            response = error(503, "工作區暫時無法連線。")
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "Content-Security-Policy": _POLICY,
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            }
        )
        return response

    async def oidc_login(self, request: Request, path: str) -> Response:
        config = self.config
        if not self.login.issuer:
            return error(404, "未啟用企業登入。")
        if request.headers["host"].lower() != config.public_host:
            return error(403, "請從正式網址登入。")
        home = config.cookie_path
        try:
            if path == "/oauth/login":
                cookie, url = await self.login.begin()
                response = RedirectResponse(url, status_code=303)
                response.set_cookie(
                    oidc.COOKIE,
                    cookie,
                    max_age=600,
                    path=home,
                    secure=config.secure_cookie_default,
                    httponly=True,
                    samesite="lax",
                )
                return response
            params = request.query_params
            if len(params.multi_items()) != len(params):
                raise ValueError
            subject, email = await self.login.finish(
                request.cookies.get(oidc.COOKIE, ""), dict(params)
            )
            name = self.accounts.identify(self.login.issuer, subject, email)
            response = RedirectResponse(
                home if name else home + "?login=pending", status_code=303
            )
            if name:
                response.headers["Set-Cookie"] = self.auth.cookie_header(
                    self.auth.oidc_session(name), secure=config.secure_cookie_default
                )
        except (
            KeyError,
            TypeError,
            ValueError,
            PermissionError,
            jwt.PyJWTError,
            httpx.HTTPError,
        ):
            response = RedirectResponse(home + "?login=failed", status_code=303)
        response.delete_cookie(
            oidc.COOKIE, path=home, secure=config.secure_cookie_default, httponly=True
        )
        return response

    async def dispatch(self, request: Request) -> Response:
        headers = request.headers
        authorization = headers.get("authorization", "")
        raw_path = agent_path(
            self.config.local_path(request.scope["raw_path"].decode("latin-1")),
            authorization,
            headers.get("sec-fetch-site"),
        )
        path = unquote(raw_path)
        if path == "/healthz":
            return JSONResponse({"ok": True})
        origins = self.config.origins(headers.get("host", ""))
        if not origins:
            return error(403, "無效的主機。")
        write = request.method == "POST"
        external = path.startswith(PREFIX + "/")
        # The worker tells its routes apart before decoding them. A name that only reads the same
        # once decoded could pass here as one thing and be another to the worker.
        fixed = 4 if external else 3
        if path.split("/")[:fixed] != raw_path.split("/")[:fixed]:
            return error(400, "無效的路徑。")
        if headers.get("origin") not in (
            origins if write and not external else origins | {None}
        ):
            return error(403, "跨來源請求被拒絕。")
        if (
            write
            and not external
            and headers.get("sec-fetch-site") not in (None, "same-origin")
        ):
            return error(403, "跨來源請求被拒絕。")
        if path.startswith("/api/") and headers.get("sec-fetch-site") not in (
            None,
            "same-origin",
            "none",
        ):
            return error(403, "跨來源請求被拒絕。")
        upload = write and path.rstrip("/") in _UPLOADS
        raw = bytearray()
        if upload:
            size = headers.get("content-length", "")
            if not size.isdigit():
                return error(411, "請附上檔案大小（Content-Length 標頭）。")
            if int(size) > MAX_FILE_BYTES:
                limit = MAX_FILE_BYTES // (1024 * 1024)
                return error(413, f"檔案太大，上限是 {limit} MB。")
        elif write:
            if (
                headers.get("content-type", "").split(";")[0].strip()
                != "application/json"
            ):
                return error(415, "需要 JSON。")
            async for part in request.stream():
                if len(raw) + len(part) > MAX_BODY:
                    return error(413, "請求過大。")
                raw.extend(part)
        elif self.config.base_path and path == self.config.base_path:
            return RedirectResponse(self.config.cookie_path)
        body = None if upload else bytes(raw)
        if not write and path in (PREFIX, PREFIX + "/", PREFIX + "/openapi.json"):
            return JSONResponse(
                openapi(
                    (self.config.public_origin or str(request.base_url).rstrip("/"))
                    + self.config.base_path
                )
            )
        if external:
            digest = token_hash(authorization.partition(" ")[2].strip())
            with closing(self.accounts.connect()) as db:
                row = db.execute(
                    """SELECT account, revision FROM tokens WHERE hash=?""",
                    (digest,),
                ).fetchone()
            user = self.accounts.lookup(row["account"] if row else self.accounts.admin)
            policy = user["capabilities"]["agent_api"]
            if row and (
                not user["active"]
                or not policy["enabled"]
                or policy["revision"] != row["revision"]
            ):
                return error(401, "權杖已停用。")
            return await self.forward(user, request, raw_path, body, authorization)
        if write and path == "/api/auth/login":
            data = payload(bytes(raw))
            name, password = data.get("username"), data.get("password")
            if (
                not isinstance(name, str)
                or not isinstance(password, str)
                or len(password) > 1024
            ):
                return error(400, "請輸入帳號與密碼。")
            session_id, limited = await self._account_job(
                self.auth.login,
                name.strip(),
                password,
                self.config.client_address(
                    request.client.host if request.client else "local",
                    headers.getlist("x-forwarded-for"),
                ),
                headers.get("cookie"),
            )
            if not session_id:
                return error(
                    429 if limited else 401,
                    "請稍後再試。" if limited else "帳號或密碼不正確。",
                )
            return self.cookie(session_id, name.strip())
        cookie = headers.get("cookie")
        name = self.auth.principal(cookie)
        session = self.auth.extract_session(cookie) or ""
        if not write and path in ("/oauth/login", oidc.CALLBACK):
            if name:
                return RedirectResponse(self.config.cookie_path, status_code=303)
            return await self.oidc_login(request, path)
        if not write and path == CALLBACK:
            outcome = "failed"
            if name and len(request.query_params.multi_items()) == len(
                request.query_params
            ):
                try:
                    user = self.accounts.lookup(name)
                    result = await self.oauth.finish(
                        session, user, dict(request.query_params)
                    )
                    if not result:
                        outcome = "cancelled"
                    elif self.auth.principal(cookie) == name:
                        role, token = result
                        await self.workers.start(user)
                        async with self.workers.client(user["uid"]) as client:
                            saved = await client.post(
                                "/api/cortex",
                                headers={"Origin": "http://127.0.0.1:8766"},
                                json={
                                    "action": "connect",
                                    "role": role,
                                    "token": token,
                                    "revision": user["capabilities"]["cortex"][
                                        "revision"
                                    ],
                                },
                            )
                        if saved.is_success:
                            outcome = "connected"
                except (
                    ValueError,
                    PermissionError,
                    httpx.HTTPError,
                    Unavailable,
                ):
                    pass
            return RedirectResponse(
                self.config.cookie_path + "#/settings/workspace?cortex=" + outcome,
                status_code=303,
            )
        if not write and not path.startswith("/api"):
            return self.page(path, name, session)
        if name is None:
            return error(401, "請先登入。")
        user = self.accounts.lookup(name)
        if not user["active"]:
            return error(401, "帳號已停用。")
        if write:
            if not hmac.compare_digest(
                headers.get("x-org-token", "").encode(),
                binding(session, "csrf").encode(),
            ):
                return error(403, "請重新整理頁面。")
            if path == "/api/auth/logout":
                self.oauth.pending.pop(session, None)
                self.auth.logout(cookie)
                return self.cookie(None)
        else:
            # Tabs opened before an account switch must never render the new user's data.
            view = (
                request.query_params.get("view")
                if path == "/api/chat/stream"
                else headers.get("x-org-view")
            )
            # A plain link to a file cannot send the header, and it opens nothing of the page.
            link = view is None and _DOWNLOAD.fullmatch(raw_path)
            if not link and view != binding(session, "view"):
                return error(401, "請重新登入。")
        if write and path == "/api/cortex/start":
            origin = self.config.public_origin or headers["origin"]
            if origin != headers["origin"]:
                return error(400, "請從工作區的正式網址開啟連線。")
            try:
                url = await self.oauth.begin(
                    session,
                    user,
                    payload(bytes(raw)).get("role", ""),
                    origin + self.config.base_path,
                )
            except (ValueError, httpx.HTTPError, KeyError):
                return error(
                    400,
                    "無法取得 Cortex 授權資訊，請確認管理員設定，或改用手動授權碼。",
                )
            return JSONResponse({"url": url})
        if path == "/api/workspace":
            if write:
                data = payload(bytes(raw))
                try:
                    if name == self.accounts.admin or (
                        user.get("is_admin") and data.get("action") == "approve"
                    ):
                        await self._account_job(self.accounts.manage, data)
                        if data.get("action") != "default":
                            changed = self.accounts.lookup(data["name"])
                            self.workers.publish(changed)
                            if not changed["active"]:
                                self.auth.invalidate(changed["name"])
                                await self.workers.stop(changed["uid"])
                    elif data.get("action") == "choose":
                        self.accounts.choose(name, data.get("key"), data.get("enabled"))
                        self.workers.publish(self.accounts.lookup(name))
                    elif data.get("action") == "password":
                        await self._account_job(
                            self.accounts.change_password, name, data
                        )
                        self.auth.invalidate(name)
                        return self.cookie(None)
                    else:
                        return error(403, "僅 superadmin 可管理帳號。")
                except ValueError as exc:
                    return error(400, str(exc))
                return JSONResponse({"ok": True})
            info = {}
            if name == self.accounts.admin or user.get("is_admin"):
                info = self.accounts.listing(approvals_only=name != self.accounts.admin)
                for row in info.get("accounts", []):
                    row["problem"] = self.workers.problems.get(row["name"])
            return JSONResponse(
                {
                    **info,
                    "name": name,
                    "oidc": bool(user.get("oidc")),
                    "capabilities": user["capabilities"],
                    "configured": bool(self.workers.url),
                }
            )
        if (
            not path.startswith("/api/")
            or path.startswith("/api/auth/")
            or path == "/api/idle"
        ):
            return error(404, "未知的請求。")
        if (
            path.rstrip("/") == "/api/tokens"
            and not user["capabilities"]["agent_api"]["enabled"]
        ):
            return error(403, "此外部工具 API 尚未開啟。")
        return await self.forward(user, request, raw_path, body)

    def cookie(self, session: str | None, name: str = "") -> Response:
        response = JSONResponse({"ok": True})
        secure = self.config.secure_cookie_default
        response.headers["Set-Cookie"] = self.auth.cookie_header(session, secure=secure)
        if name:
            response.headers.append(
                "Set-Cookie", self.auth.device_header(name, secure=secure)
            )
        return response

    def page(self, path: str, name: str | None, session: str) -> Response:
        if path in ("/", "/login", "/index.html"):
            path = "/index.html" if name else "/login.html"
        if (
            not name
            and path.lstrip("/") not in _PUBLIC_STATIC
            and not path.startswith("/fonts/")
        ):
            return error(401, "請先登入。")
        file = static_file(STATIC, path)
        if file is None:
            return error(404, "找不到檔案。")
        data = file.read_bytes()
        if file.name == "login.html" and self.login.issuer:
            data = data.replace(b' id="oidc-login" hidden', b' id="oidc-login"')
        if file.name == "index.html":
            data = data.replace(
                _TOKEN_META,
                (
                    f'<meta name="org-token" content="{binding(session, "csrf")}">'
                    f'<meta name="org-view" content="{binding(session, "view")}">'
                    '<meta name="org-auth" content="1">'
                ).encode(),
            )
        return Response(data, media_type=_TYPES[file.suffix])

    async def forward(
        self,
        user: dict[str, Any],
        request: Request,
        raw_path: str,
        body: bytes | None,
        authorization: str = "",
    ) -> Response:
        """Pass a checked request on. Without a body it is an upload, sent on as it arrives."""
        path = unquote(raw_path)
        if any(part in (".", "..") for part in path.split("/")):
            return error(400, "無效的路徑。")
        await self.workers.start(user)
        uid = user["uid"]
        headers = httpx.Headers(
            {"Origin": "http://127.0.0.1:8766", "Authorization": authorization},
            encoding="latin-1",
        )
        passed = ["If-None-Match"]
        if body is None:
            passed += ["Content-Length", "Content-Type", "X-Filename"]
        else:
            headers["Content-Type"] = "application/json"
        for key in passed:
            if key in request.headers:
                headers[key] = request.headers[key]
        query = request.scope["query_string"]
        target = httpx.URL(
            raw_path=raw_path.encode("latin-1") + (b"?" + query if query else b"")
        )
        reads = request.method == "GET"
        events = reads and path == "/api/chat/stream"

        async def exchange() -> AsyncGenerator[Any]:
            # The response itself comes first: its status decides what is sent on.
            async with (
                self.workers.client(uid) as client,
                client.stream(
                    request.method,
                    target,
                    headers=headers,
                    content=request.stream() if body is None else body,
                    timeout=30 if events else 210,
                ) as response,
            ):
                yield response
                async for part in response.aiter_bytes():
                    yield part

        source = exchange()
        result: httpx.Response = await anext(source)
        if result.is_success and events:
            return StreamingResponse(source, media_type="text/event-stream")
        if result.is_success and reads and _DOWNLOAD.fullmatch(raw_path):
            kind = result.headers.get("content-type", "application/octet-stream")
            disposition = result.headers.get("content-disposition", "attachment")
            if kind.split(";")[0] not in PREVIEW_TYPES:
                # The account's own programs can change what its worker says, and a page shown
                # from this origin could act as whoever opens it.
                disposition = "attachment" + "".join(disposition.partition(";")[1:])
            passed_on = {"Content-Type": kind, "Content-Disposition": disposition}
            if length := result.headers.get("content-length"):
                passed_on["Content-Length"] = length
            return StreamingResponse(source, headers=passed_on)
        content = b"".join([part async for part in source])
        if uid != ENTERPRISE and request.method == "POST" and result.is_success:
            with closing(self.accounts.connect()) as db, db:
                if path.rstrip("/") == "/api/tokens":
                    issued = json.loads(content)
                    db.execute(
                        """INSERT INTO tokens VALUES(?,?,?,?) ON CONFLICT(account,name)
                           DO UPDATE SET hash=excluded.hash, revision=excluded.revision""",
                        (
                            token_hash(issued["token"]),
                            user["name"],
                            issued["name"],
                            user["capabilities"]["agent_api"]["revision"],
                        ),
                    )
                elif match := re.fullmatch("/api/tokens/([^/]+)/revoke/?", path):
                    db.execute(
                        "DELETE FROM tokens WHERE account=? AND name=?",
                        (user["name"], match[1]),
                    )
        return Response(
            content,
            status_code=result.status_code,
            media_type="application/json",
            headers={
                k: result.headers[k]
                for k in ("etag", "x-org-generation")
                if k in result.headers
            },
        )


def app(workers: Workers, config: WebConfig) -> Starlette:
    gateway = Gateway(config, workers)

    async def sweep() -> None:
        while True:
            await asyncio.sleep(60)
            try:
                await workers.maintain()
            except Exception:
                LOG.exception("Worker maintenance failed")

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        await workers.maintain()
        task = asyncio.create_task(sweep())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            await asyncio.gather(*(workers.stop(uid) for uid in list(workers.running)))

    return Starlette(
        routes=[Route("/{path:path}", gateway.handle, methods=["GET", "POST"])],
        lifespan=lifespan,
    )


if __name__ == "__main__":
    if sys.platform != "linux" or os.getuid() != 0:
        raise SystemExit("多租戶入口需要 Linux 專用容器，請依部署說明設定。")
    os.umask(0o077)
    base = Path("/tenants")
    for directory in (base, POLICIES):
        directory.mkdir(exist_ok=True)
        if directory.stat().st_uid != 0:
            raise SystemExit("控制目錄必須由 root 擁有。")
        directory.chmod(0o711)
    for private_path in ("/data", "/workspace", "/home/org"):
        if (
            os.stat(private_path).st_uid != ENTERPRISE
            or os.stat(private_path).st_mode & 0o077
        ):
            raise SystemExit(f"{private_path} 需要 UID 1000 與權限 0700。")
    config = WebConfig.from_env()
    accounts = Accounts(base / "accounts.db", config.admin_user)
    workers = Workers(base, accounts, os.environ.get("ORG_CORTEX_URL", ""))
    uvicorn.run(
        app(workers, config),
        host="0.0.0.0",
        port=8766,
        access_log=False,
        proxy_headers=False,
    )
