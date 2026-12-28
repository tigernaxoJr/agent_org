"""Identity and policy boundary of the shared gateway. No real credentials or model."""

import asyncio
import os
import re
import socket
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest
from test_attachments import _finish

from agent_org import attachments, cortex
from agent_org.accounts import ENTERPRISE, Accounts
from agent_org.board import Board
from agent_org.mcp_stdio import ToolServer
from agent_org.tenants import app
from agent_org.ui import server
from agent_org.ui.auth import EXAMPLE_PASSWORD, WebConfig
from agent_org.workers import Workers

ORIGIN = "http://127.0.0.1:8766"
PASSWORD = "local-fixture-only"


async def login(application, name):
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application),
        base_url=ORIGIN,
        headers={"Origin": ORIGIN},
    )
    assert (
        await client.post(
            "/api/auth/login", json={"username": name, "password": PASSWORD}
        )
    ).is_success
    page = (await client.get("/")).text
    for key in ("view", "token"):
        client.headers["x-org-" + key] = re.search(
            f'name="org-{key}" content="([^"]+)"', page
        )[1]
    return client


def test_gateway(tmp_path):
    asyncio.run(check_gateway(tmp_path))


async def check_gateway(tmp_path):
    class Pool(Workers):
        def publish(self, user):
            pass

        async def start(self, user):
            pass

        def client(self, uid):
            def respond(request):
                assert (
                    "cookie" not in request.headers
                    and "x-org-token" not in request.headers
                )
                if request.url.path == "/api/tokens":
                    return httpx.Response(
                        200, json={"token": "org_fixture", "name": "test"}
                    )
                return httpx.Response(200, json={"uid": uid})

            return httpx.AsyncClient(
                transport=httpx.MockTransport(respond), base_url=ORIGIN
            )

    accounts = Accounts(tmp_path / "test.db", "admin")
    pool = Pool(tmp_path, accounts, "")
    with pytest.raises(ValueError):
        app(pool, WebConfig())
    application = app(pool, WebConfig(admin_password=PASSWORD))
    admin = await login(application, "admin")
    url = "/api/workspace"

    async def update(client, code=200, **data):
        assert (await client.post(url, json=data)).status_code == code

    for key, mode in (("cortex", "optional"), ("agent_api", "default")):
        await update(admin, action="default", key=key, mode=mode)
    for name in ("a", "b"):
        await update(admin, action="create", name=name, password=PASSWORD)
    await update(admin, 400, action="create", name="admin", password=PASSWORD)
    await update(admin, 400, action="policy", name="a", key="unknown", mode="default")
    await update(admin, action="default", key="cortex", mode="off")
    a, b = await login(application, "a"), await login(application, "b")
    assert "accounts" not in (await a.get(url)).json()
    await update(a, 403, action="policy", key="cortex", mode="default", name="b")
    await update(a, action="choose", name="b", key="cortex", enabled=True)
    assert (await a.get(url)).json()["capabilities"]["cortex"]["enabled"]
    assert not (await b.get(url)).json()["capabilities"]["cortex"]["enabled"]
    assert (await a.get("/api/board?user=b")).json()["uid"] != (
        await b.get("/api/board")
    ).json()["uid"]
    assert (
        await a.get(url, headers={"x-org-view": b.headers["x-org-view"]})
    ).status_code == 401
    assert (
        await a.post(url, json={}, headers={"x-org-token": b.headers["x-org-token"]})
    ).status_code == 403
    assert (
        await a.post(url, json={}, headers={"Origin": "http://elsewhere"})
    ).status_code == 403
    await update(admin, action="policy", name="a", key="cortex", mode="off")
    await update(a, 403, action="choose", key="cortex", enabled=True)
    token = (await a.post("/api/tokens", json={"name": "test"})).json()["token"]
    headers = {"Authorization": "Bearer " + token}
    assert (await b.get("/api/v1/status", headers=headers)).json() == (
        await a.get("/api/board")
    ).json()
    await update(a, action="choose", key="agent_api", enabled=False)
    assert (await a.post("/api/tokens", json={})).status_code == 403
    await update(a, action="choose", key="agent_api", enabled=True)
    assert (await b.get("/api/v1/status", headers=headers)).status_code == 401
    await update(admin, action="active", name="a", active=False)
    assert (await a.get(url)).status_code == 401
    assert not accounts.verify("a", PASSWORD)
    await update(b, action="password", old=PASSWORD, password=PASSWORD + "-new")
    assert (await b.get(url)).status_code == 401
    assert Accounts(accounts.path, "admin").verify("b", PASSWORD + "-new")

    await a.aclose()
    await b.aclose()
    await admin.aclose()


def visitor(application, client=None, **headers):
    """A browser that opens a plain link, or a program: no header of the page itself."""
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application),
        base_url=ORIGIN,
        headers=headers,
        cookies=client.cookies if client else None,
    )


def test_files_pass_the_gateway(tmp_path, card, monkeypatch):
    asyncio.run(check_files(tmp_path, card, monkeypatch))


async def check_files(tmp_path, card, monkeypatch):
    stores, servers = {}, {}

    class Pool(Workers):
        def publish(self, user):
            pass

        async def start(self, user):
            pass

        def client(self, uid):
            if uid not in servers:
                listener = socket.create_server(("127.0.0.1", 0))
                port = listener.getsockname()[1]
                monkeypatch.setenv("ORG_LISTENER_FD", str(listener.detach()))
                stores[uid] = Board(tmp_path / str(uid) / "board.db")
                http = server(stores[uid], tmp_path, 8766)
                Thread(target=http.serve_forever, daemon=True).start()
                servers[uid] = http, port
            return httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{servers[uid][1]}",
                headers={"Host": "127.0.0.1:8766"},
                trust_env=False,
            )

    accounts = Accounts(tmp_path / "accounts.db", "admin")
    application = app(
        Pool(tmp_path, accounts, ""), WebConfig(admin_password=PASSWORD)
    )
    try:
        admin = await login(application, "admin")
        url = "/api/workspace"
        await admin.post(
            url, json={"action": "default", "key": "agent_api", "mode": "default"}
        )
        for name in ("a", "b"):
            data = {"action": "create", "name": name, "password": PASSWORD}
            assert (await admin.post(url, json=data)).is_success
        a, b = await login(application, "a"), await login(application, "b")

        name = quote("報表 100%.csv")
        sent = await a.post(
            "/api/attachments", content=b"a,b\n1,2\n", headers={"X-Filename": name}
        )
        assert (sent.status_code, sent.json()["name"]) == (201, "報表 100%.csv")
        file = "/api/attachments/" + sent.json()["id"]
        link = visitor(application, a)
        got = await link.get(file + "?inline=1")
        assert (got.status_code, got.content) == (200, b"a,b\n1,2\n")
        assert got.headers["content-type"] == "text/csv; charset=utf-8"
        assert got.headers["content-disposition"].startswith("inline;")
        assert name in got.headers["content-disposition"]
        assert got.headers["content-length"] == "8"
        assert got.headers["x-content-type-options"] == "nosniff"

        store = stores[accounts.lookup("a")["uid"]]
        run = _finish(store, card, "out/第 1 季.html")
        kept = store.path.parent / "runs" / run / "artifacts" / "out"
        kept.mkdir(parents=True)
        (kept / "第 1 季.html").write_text("<h1>hi</h1>", encoding="utf-8")
        for path in (quote("out/第 1 季.html"), quote("out/第 1 季.html", safe="")):
            got = await link.get(f"/api/runs/{run}/artifacts/{path}?inline=1")
            assert (got.status_code, got.text) == (200, "<h1>hi</h1>"), path
            assert got.headers["content-disposition"].startswith("attachment;")
        promote = {"run_id": run, "path": "out/第 1 季.html"}
        kept_too = await a.post("/api/attachments/from-artifact", json=promote)
        assert (kept_too.status_code, kept_too.json()["name"]) == (201, "第 1 季.html")

        # Only opening a file does without the page's headers, and only from this site.
        for path in ("/api/board", "/api/attachments", f"/api/runs/{run}%2Fartifacts%2Fx"):
            assert (await link.get(path)).status_code == 401, path
        assert (await visitor(application).get(file)).status_code == 401
        assert (await b.get(file)).status_code == 404
        view = {"X-Org-View": b.headers["x-org-view"]}
        assert (await link.get(file, headers=view)).status_code == 401
        site = {"Sec-Fetch-Site": "cross-site"}
        assert (await link.get(file, headers=site)).status_code == 403
        for headers in (
            {"X-Org-Token": "wrong"},
            {"Origin": "http://elsewhere"},
            {"Sec-Fetch-Site": "same-site"},
        ):
            sent = await a.post("/api/attachments", content=b"x", headers=headers)
            assert sent.status_code == 403, headers
        too_big = {"Content-Length": str(attachments.MAX_FILE_BYTES + 1)}
        sent = await a.post("/api/attachments", content=b"x", headers=too_big)
        assert sent.status_code == 413
        assert len(attachments.list_attachments(store)) == 2

        # The second path is the only one that agents had before /api/v1 covered files.
        token = (await a.post("/api/tokens", json={"name": "bot"})).json()["token"]
        agent = visitor(application, Authorization=f"Bearer {token}")
        stranger = visitor(application, a, Authorization="Bearer wrong")
        for path in ("/api/v1/attachments", "/api/attachments"):
            sent = await agent.post(path, content=b"x", headers={"X-Filename": "n.txt"})
            assert sent.status_code == 201, path
            assert (await agent.get(f"{path}/{sent.json()['id']}")).content == b"x"
            assert (await stranger.post(path, content=b"x")).status_code == 401
            assert (await stranger.get(f"{path}/{sent.json()['id']}")).status_code == 401
        assert attachments.list_attachments(stores[ENTERPRISE]) == []

        events = {"turn": "999", "view": a.headers["x-org-view"]}
        assert (await a.get("/api/chat/stream", params=events)).status_code == 404
    finally:
        for http, _ in servers.values():
            http.shutdown()
            http.server_close()


def test_worker_cannot_show_a_page_from_the_gateway(tmp_path):
    """An account's own programs run as the same user as its worker, so they can change its answers."""

    class Pool(Workers):
        async def start(self, user):
            pass

        def client(self, uid):
            page = {"Content-Type": "text/html", "Content-Disposition": "inline; filename=x"}
            return httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _: httpx.Response(200, headers=page)),
                base_url=ORIGIN,
            )

    async def check():
        accounts = Accounts(tmp_path / "accounts.db", "admin")
        application = app(
            Pool(tmp_path, accounts, ""), WebConfig(admin_password=PASSWORD)
        )
        admin = await login(application, "admin")
        got = await admin.get("/api/attachments/a_0123456789abcdef?inline=1")
        assert got.headers["content-disposition"] == "attachment; filename=x"
        assert (await admin.get("/api/board")).headers["content-type"] == "application/json"

    asyncio.run(check())


def test_one_broken_home_leaves_the_others_working(tmp_path):
    started = []

    class Pool(Workers):
        def publish(self, user):
            pass

        async def _spawn(self, user):
            if user["name"] == "a":
                (tmp_path / str(user["uid"])).mkdir(mode=0o755, exist_ok=True)
                await super()._spawn(user)
            started.append(user["name"])

    async def check():
        accounts = Accounts(tmp_path / "accounts.db", "admin")
        pool = Pool(tmp_path, accounts, "")
        for name in ("a", "b"):
            accounts.manage({"action": "create", "name": name, "password": PASSWORD})
            pool._mark(accounts.lookup(name)["uid"], True)
        application = app(pool, WebConfig(admin_password=PASSWORD))
        async with application.router.lifespan_context(application):
            assert started == ["admin", "b"]
            admin, a = await login(application, "admin"), await login(application, "a")
            rows = (await admin.get("/api/workspace")).json()["accounts"]
            problems = {row["name"]: row["problem"] for row in rows}
            assert "工作區無法啟動" in problems["a"] and problems["b"] is None
            refused = await a.get("/api/board")
            assert (refused.status_code, refused.json()["error"]) == (503, problems["a"])
        # An error after the process had started must not mark a working account for good.
        user = accounts.lookup("a")
        pool.running[user["uid"]] = SimpleNamespace(returncode=None)
        await pool.start(user)
        assert not pool.problems

    asyncio.run(check())


def test_gateway_behind_a_published_port_or_a_prefix(tmp_path):
    accounts = Accounts(tmp_path / "accounts.db", "admin")
    with pytest.raises(ValueError, match="範例"):
        app(Workers(tmp_path, accounts, ""), WebConfig(admin_password=EXAMPLE_PASSWORD))
    config = WebConfig("https://example.com", "/ai", admin_password=PASSWORD)
    application = app(Workers(tmp_path, accounts, ""), config)

    async def check():
        client = visitor(application)
        data = {"username": "admin", "password": "wrong"}
        for host, origin, code in (
            ("127.0.0.1:9999", "http://127.0.0.1:9999", 401),
            ("example.com", "https://example.com", 401),
            ("127.0.0.1:9999", "http://127.0.0.1:1", 403),
            ("evil.example:9999", "http://evil.example:9999", 403),
            ("127.0.0.1.evil.example", "http://127.0.0.1.evil.example", 403),
        ):
            headers = {"Host": host, "Origin": origin}
            for prefix in ("", "/ai"):  # Some proxies strip it, others do not.
                sent = await client.post(
                    prefix + "/api/auth/login", json=data, headers=headers
                )
                assert sent.status_code == code, (host, prefix)
        codes = []
        for made_up, address in [(n, 10) for n in range(6)] + [(0, 11)]:
            headers = {
                "Host": "example.com",
                "Origin": "https://example.com",
                "X-Forwarded-For": f"198.51.100.{made_up}, 203.0.113.{address}",
            }
            sent = await client.post("/api/auth/login", json=data, headers=headers)
            codes.append(sent.status_code)
        assert codes == [401] * 4 + [429] * 2 + [401]
        assert (await client.get("/ai")).headers["location"] == "/ai/"
        for path, code in (
            ("/ai/", 200),
            ("/ai/css/base.css", 200),
            ("/ai/api/board", 401),
            ("/ai/api/%76%31/status", 400),
            ("/ai/api/v1%2Fboard", 400),
        ):
            assert (await client.get(path)).status_code == code, path

    asyncio.run(check())


@pytest.mark.skipif(os.name == "nt", reason="Only a workspace in the Linux container has a policy")
def test_policy_checked_on_every_call(board, tmp_path, monkeypatch):
    url = "https://example.org/mcp"
    policy = {"enabled": True, "url": url, "revision": 1}
    monkeypatch.setattr(cortex, "_policy", lambda: policy)
    monkeypatch.setattr(cortex.os, "getuid", lambda: 20001, raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "user"))
    tool = "list_project_members"

    async def exchange(url, token, name=None, arguments=None):
        assert not name
        return {tool: {"description": "", "schema": {}}}

    monkeypatch.setattr(cortex, "_exchange", exchange)
    role = "orchestrator"
    with pytest.raises(ValueError):
        cortex.connect(board, role, url, "mcp_test", [])
    tool = "list_my_tasks"
    cortex.connect(board, role, url, "mcp_test", [])
    server = ToolServer("local")
    cortex.attach(server, board, role, [], board.start_interactive(role, "mcp"), None)
    assert "cortex_list_my_tasks" in server.tools
    policy["enabled"] = False
    with pytest.raises(PermissionError):
        server.call("cortex_list_my_tasks", {})
    policy.update(enabled=True, revision=2)
    assert not cortex.names(board, role)


def test_login_reminder_does_not_keep_worker_alive(tmp_path, card):
    from agent_org.board import Board
    from agent_org.ui import worker_idle

    board = Board(tmp_path / "board.db")
    board.create_card({**card, "id": "provider-login", "kind": "human_action"})
    assert worker_idle(board)
    board.create_card(card)
    assert not worker_idle(board)
    board.waiting_capacity(card["id"], reset_at=None, hold="dispatch_error")
    assert not worker_idle(board)  # It is tried again without anybody.


def test_oidc_approval(tmp_path, monkeypatch):
    import time
    from urllib.parse import parse_qs, urlsplit

    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    from agent_org import oidc

    issuer = "https://id.example"
    monkeypatch.setenv("ORG_OIDC_ISSUER", issuer)
    monkeypatch.setenv("ORG_OIDC_CLIENT_ID", "agent")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(
        oidc,
        "keys",
        lambda _: SimpleNamespace(
            get_signing_key_from_jwt=lambda _: SimpleNamespace(key=key.public_key())
        ),
    )
    claims = {
        "sub": "admin",
        "iss": issuer,
        "aud": "agent",
        "roles": ["superadmin"],
        "email": "alice@example.org",
        "email_verified": True,
        "iat": int(time.time()),
        "exp": int(time.time()) + 300,
    }

    async def provider(request):
        if request.url.path == "/token":
            assert "code_verifier" in parse_qs(request.content.decode())
            return httpx.Response(
                200, json={"id_token": jwt.encode(claims, key, algorithm="RS256")}
            )
        return httpx.Response(
            200,
            json={
                "issuer": issuer,
                "authorization_endpoint": issuer + "/auth",
                "token_endpoint": issuer + "/token",
                "jwks_uri": issuer + "/keys",
                "scopes_supported": ["openid", "email"],
            },
        )

    monkeypatch.setattr(
        oidc,
        "httpx",
        SimpleNamespace(
            USE_CLIENT_DEFAULT=httpx.USE_CLIENT_DEFAULT,
            AsyncClient=lambda **kwargs: httpx.AsyncClient(
                transport=httpx.MockTransport(provider)
            ),
        ),
    )

    class Pool(Workers):
        def publish(self, user):
            pass

        async def start(self, user):
            pytest.fail("A login must not start a worker")

    async def check():
        users = Accounts(tmp_path / "accounts.db", "admin")
        application = app(
            Pool(tmp_path, users, ""),
            WebConfig(public_origin=ORIGIN, admin_password=PASSWORD),
        )
        admin = await login(application, "admin")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application), base_url=ORIGIN
        ) as browser:
            assert 'id="oidc-login" hidden' not in (await browser.get("/")).text

            async def signin(outcome, invalid=False):
                start = await browser.get("/oauth/login")
                args = parse_qs(urlsplit(start.headers["location"]).query)
                assert args["redirect_uri"] == [ORIGIN + oidc.CALLBACK]
                assert args["code_challenge_method"] == ["S256"]
                claims["nonce"] = "invalid" if invalid else args["nonce"][0]
                url = oidc.CALLBACK + "?code=example&state=" + args["state"][0]
                result = await browser.get(url)
                assert result.headers["location"] == "/" + outcome
                return url

            url = "/api/workspace"
            await signin("?login=failed", invalid=True)
            assert not users.listing()["pending"]
            replay = await signin("?login=pending")
            assert (await browser.get(replay)).headers["location"] == "/?login=failed"
            await signin("?login=pending")
            assert (await browser.get("/api/board")).status_code == 401
            data = (await admin.get(url)).json()
            assert not data["accounts"] and len(data["pending"]) == 1
            pending = data["pending"][0]
            assert pending["email"] == "alice@example.org"
            approve = {"id": pending["id"], "action": "approve", "name": "admin"}
            assert (await admin.post(url, json=approve)).status_code == 400
            users.manage({"action": "default", "key": "cortex", "mode": "default"})
            approve["name"] = "alice"
            users.manage({"action": "create", "name": "reviewer", "password": PASSWORD})
            reviewer = await login(application, "reviewer")
            assert (await reviewer.post(url, json=approve)).status_code == 403
            assign = {"action": "admin", "name": "reviewer", "enabled": True}
            assert (await admin.post(url, json=assign)).is_success
            view_data = (await reviewer.get(url)).json()
            assert view_data["pending"] and "accounts" not in view_data
            assert (await reviewer.post(url, json=assign)).status_code == 403
            assert (await reviewer.post(url, json=approve)).is_success
            assert (await admin.post(url, json=assign | {"enabled": False})).is_success
            assert (await reviewer.post(url, json=approve)).status_code == 403
            await reviewer.aclose()
            assert (await admin.post(url, json=approve)).status_code == 400
            assert not users.verify("alice", "")
            await signin("")
            page = (await browser.get("/")).text
            view = re.search('name="org-view" content="([^"]+)"', page)[1]
            info = (await browser.get(url, headers={"x-org-view": view})).json()
            assert info["name"] == "alice" and info["oidc"] and "accounts" not in info
            assert info["capabilities"]["cortex"]["enabled"]
            assert (
                await admin.post(
                    url, json={"action": "active", "name": "alice", "active": False}
                )
            ).is_success
            assert (
                await browser.get(url, headers={"x-org-view": view})
            ).status_code == 401
            await signin("?login=failed")
            assert not users.listing()["pending"]
        await admin.aclose()

    asyncio.run(check())
