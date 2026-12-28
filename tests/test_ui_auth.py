"""Tests for optional admin login, public origin, subpath, and .env loading."""

import json
import os
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPConnection
from threading import Thread
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
import yaml

from agent_org.api.tokens import issue_token
from agent_org.board import Board
from agent_org.ui import server
from agent_org.ui.auth import WebConfig, load_dotenv


@contextmanager
def running(store: Board, root, web_config: WebConfig) -> Iterator[HTTPConnection]:
    with server(store, root, 0, web_config=web_config) as http:
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        conn = HTTPConnection("127.0.0.1", http.server_port, timeout=5)
        try:
            yield conn
        finally:
            conn.close()
            http.shutdown()
            thread.join(timeout=5)


def request(
    conn: HTTPConnection, method: str, path: str, *, body: bytes = b"", headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn.request(method, path, body=body, headers=headers or {})
    response = conn.getresponse()
    return response.status, dict(response.getheaders()), response.read()


@pytest.fixture
def org(tmp_path, card):
    (tmp_path / "roles").mkdir()
    (tmp_path / "roles" / "registry.yaml").write_text(
        yaml.safe_dump({"roles": [{"id": card["role_id"], "version": "1", "status": "active"}]}),
        encoding="utf-8",
    )
    return Board(tmp_path / "runtime" / "board.db"), tmp_path


def test_public_origin_requires_admin_password(monkeypatch):
    monkeypatch.setenv("ORG_PUBLIC_ORIGIN", "https://tigernaxo.com")
    monkeypatch.delenv("ORG_ADMIN_PASSWORD", raising=False)
    with pytest.raises(ValueError, match="ORG_ADMIN_PASSWORD"):
        WebConfig.from_env()

    monkeypatch.setenv("ORG_ADMIN_PASSWORD", "s3cr3t-pass")
    monkeypatch.setenv("ORG_BASE_PATH", "/ai/")
    config = WebConfig.from_env()
    assert config.public_origin == "https://tigernaxo.com"
    assert config.public_host == "tigernaxo.com"
    assert config.base_path == "/ai"
    assert config.cookie_path == "/ai/"
    assert config.admin_user == "admin"
    assert config.auth_enabled is True


def test_load_dotenv_sets_only_unset_variables(tmp_path, monkeypatch):
    import os

    env_file = tmp_path / ".env"
    env_file.write_text(
        "# comment\n"
        "ORG_ADMIN_USER=admin\n"
        'ORG_ADMIN_PASSWORD="quoted-value"\n'
        "ORG_BASE_PATH=/ai\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ORG_ADMIN_USER", "existing")
    for key in ("ORG_ADMIN_PASSWORD", "ORG_BASE_PATH"):
        monkeypatch.setenv(key, "")
        os.environ.pop(key, None)

    load_dotenv(env_file)
    assert WebConfig.from_env().admin_user == "existing"
    assert WebConfig.from_env().admin_password == "quoted-value"
    assert WebConfig.from_env().base_path == "/ai"


def test_auth_gate_login_logout_public_origin_and_healthz(org):
    store, root = org
    agent_token = issue_token(store, "external-bot")
    web = WebConfig(
        public_origin="https://tigernaxo.com",
        base_path="/ai",
        admin_user="admin",
        admin_password="super-secret-password",
    )
    pub = {"Host": "tigernaxo.com"}

    with running(store, root, web) as conn:
        # /healthz works even with a pod-IP Host header and without cookies.
        status, _, body = request(conn, "GET", "/healthz", headers={"Host": "10.42.0.15:8766"})
        assert status == 200 and json.loads(body) == {"ok": True}

        # Unknown host is still rejected.
        assert request(conn, "GET", "/", headers={"Host": "evil.example"})[0] == 403

        # Unauthenticated browser gets login.html without X-Org-Token and cannot call /api/*.
        status, _, body = request(conn, "GET", "/", headers=pub)
        assert status == 200 and b"login-form" in body and b"org-token" not in body
        assert request(conn, "GET", "/api/board", headers=pub)[0] == 401
        assert request(conn, "GET", "/app.js", headers=pub)[0] == 401
        assert request(conn, "GET", "/login.js", headers=pub)[0] == 200
        assert request(conn, "GET", "/css/base.css", headers=pub)[0] == 200

        # OpenAPI reflects public origin + base path, and Bearer API still works independently.
        status, _, body = request(conn, "GET", "/api/v1/openapi.json", headers=pub)
        assert status == 200
        assert json.loads(body)["servers"] == [{"url": "https://tigernaxo.com/ai/api/v1"}]
        assert request(
            conn, "GET", "/api/v1/cards",
            headers={**pub, "Authorization": f"Bearer {agent_token}"},
        )[0] == 200

        # Login requires matching Origin; wrong password fails; 5 failures trigger 429 lockout.
        login_headers = {
            **pub,
            "Origin": "https://tigernaxo.com",
            "Content-Type": "application/json",
            "X-Forwarded-Proto": "https",
        }
        assert request(
            conn, "POST", "/api/auth/login",
            body=json.dumps({"username": "admin", "password": "super-secret-password"}).encode(),
            headers={**login_headers, "Origin": "https://evil.example"},
        )[0] == 403

        for attempt in range(5):
            code, _, _ = request(
                conn, "POST", "/api/auth/login",
                body=json.dumps({"username": "admin", "password": "wrong"}).encode(),
                headers={**login_headers, "X-Forwarded-For": "203.0.113.10"},
            )
            assert code == (429 if attempt == 4 else 401)

        # Valid login from another IP succeeds and sets a hardened cookie scoped to /ai/.
        status, headers, body = request(
            conn, "POST", "/api/auth/login",
            body=json.dumps({"username": "admin", "password": "super-secret-password"}).encode(),
            headers={**login_headers, "X-Forwarded-For": "203.0.113.11"},
        )
        assert status == 200 and json.loads(body) == {"ok": True}
        cookie = headers["Set-Cookie"]
        assert "HttpOnly" in cookie and "SameSite=Lax" in cookie and "Secure" in cookie
        assert "Path=/ai/" in cookie
        session_cookie = cookie.split(";", 1)[0]

        # Authenticated browser receives index.html with both org-token and org-auth meta tags.
        status, _, body = request(conn, "GET", "/", headers={**pub, "Cookie": session_cookie})
        assert status == 200
        token_match = re.search(rb'<meta name="org-token" content="([^"]+)">', body)
        assert token_match is not None and b'<meta name="org-auth" content="1">' in body
        page_token = token_match.group(1).decode()
        assert request(conn, "GET", "/api/board", headers={**pub, "Cookie": session_cookie})[0] == 200

        # Logout clears the session immediately.
        status, headers, _ = request(
            conn, "POST", "/api/auth/logout",
            body=b"{}",
            headers={**login_headers, "Cookie": session_cookie, "X-Org-Token": page_token},
        )
        assert status == 200 and "Max-Age=0" in headers["Set-Cookie"]
        assert request(conn, "GET", "/api/board", headers={**pub, "Cookie": session_cookie})[0] == 401


def test_project_registration_clones_git_url_and_redacts_creds(tmp_path, monkeypatch):
    from agent_org.api import projects as projects_mod
    from agent_org.config import load_effective_projects
    from agent_org.runner.worktree import git

    assert projects_mod.is_git_url("https://github.com/org/repo.git")
    assert projects_mod.is_git_url("git@github.com:org/repo.git")
    assert not projects_mod.is_git_url("-uext::sh")
    assert not projects_mod.is_git_url("C:\\work\\repo")

    source = tmp_path / "upstream"
    source.mkdir()
    (source / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    git(source, "init", "-b", "main")
    git(source, "add", "uv.lock")
    git(source, "-c", "user.name=T", "-c", "user.email=t@e", "commit", "-m", "init")

    workspace = tmp_path / "workspace"
    monkeypatch.setenv("ORG_WORKSPACE_DIR", str(workspace))

    cloned_urls: list[str] = []

    def fake_clone(url, destination):
        cloned_urls.append(url)
        git(tmp_path, "clone", str(source), str(destination))
        return destination.resolve()

    monkeypatch.setattr(projects_mod, "_clone_repo", fake_clone)
    root = tmp_path / "org"
    (root / "runner").mkdir(parents=True)
    config_path = root / "runner" / "config.yaml"
    runtime = tmp_path / "runtime"
    runtime.mkdir()

    project = projects_mod.add_project(
        config_path, root, runtime, {"id": "demo-app", "repo": "https://github.com/acme/demo-app.git"},
    )
    assert cloned_urls == ["https://github.com/acme/demo-app.git"]
    assert project.repo == (workspace / "demo-app").resolve()
    assert project.default_branch == "main"
    assert project.setup == "uv sync"
    assert load_effective_projects(root, config_path)["demo-app"].repo == project.repo

    monkeypatch.undo()
    with pytest.raises(ValueError) as exc:
        projects_mod._clone_repo("https://user:topsecret@127.0.0.1:1/nope.git", tmp_path / "bad-clone")
    assert "topsecret" not in str(exc.value)


def test_web_login_relays_url_code_input_and_updates_auth(tmp_path, monkeypatch):
    import sys
    from time import sleep

    from agent_org.adapters.base import Capability
    from agent_org.adapters.fake import FakeAdapter
    from agent_org.adapters.registry import AdapterRegistry
    from agent_org.runner.web_login import (
        WebLoginManager,
        clean_terminal_text,
        extract_device_code,
        extract_urls,
    )
    from agent_org.state import provider_records

    sample = "\x1b[32mOpen https://auth.example.com/device.\x1b[0m\nEnter code: WXYZ-9876\n"
    cleaned = clean_terminal_text(sample)
    assert extract_urls(cleaned) == ["https://auth.example.com/device"]
    assert extract_device_code(cleaned) == "WXYZ-9876"

    script = tmp_path / "fake_login.py"
    script.write_text(
        "import sys\n"
        "print('\\x1b[1mVisit https://auth.example.com/login and enter code: ABCD-1234\\x1b[0m', flush=True)\n"
        "line = sys.stdin.readline().strip()\n"
        "sys.exit(0 if line == 'verify-ok' else 2)\n",
        encoding="utf-8",
    )

    class LoginAdapter(FakeAdapter):
        provider = "codex"
        capabilities = frozenset({Capability.LOGIN, Capability.AUTH_STATUS})

        def __init__(self):
            super().__init__([])
            self.manifest = {"capabilities": {"login": {"web_cmd": [sys.executable, str(script)]}}}
            self.logged_in = False

        def auth_status(self, *, config_dir=None):
            return self.logged_in

    adapter = LoginAdapter()
    registry = AdapterRegistry()
    registry.register("codex", lambda: adapter)

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    manager = WebLoginManager(timeout_seconds=15)
    try:
        started = manager.start(runtime, adapter, "default")
        assert started["status"] == "running"
        for _ in range(40):
            snap = manager.status(started["id"])
            assert snap is not None
            if snap["urls"] and snap["code"]:
                break
            sleep(0.05)
        assert snap["urls"] == ["https://auth.example.com/login"]
        assert snap["code"] == "ABCD-1234"
        adapter.logged_in = True
        manager.send_input(started["id"], "verify-ok")
        for _ in range(40):
            snap = manager.status(started["id"])
            assert snap is not None
            if snap["status"] != "running":
                break
            sleep(0.05)
        assert snap["status"] == "ok"
        profiles = provider_records(runtime)["profiles"]
        assert any(row["provider"] == "codex" and row["auth_status"] == "ok" for row in profiles)
    finally:
        manager.close()


def test_web_codex_login_relays_only_the_current_browser_callback(tmp_path, monkeypatch):
    import sys
    from socket import socket
    from time import sleep
    from urllib.parse import urlencode

    from agent_org.adapters.base import Capability
    from agent_org.adapters.fake import FakeAdapter
    from agent_org.runner import web_login
    from agent_org.state import provider_records

    with socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    monkeypatch.setattr(web_login, "_CODEX_CALLBACK_PORTS", {port})
    redirect = f"http://127.0.0.1:{port}/auth/callback"
    auth_url = "https://auth.openai.com/oauth/authorize?" + urlencode(
        {"redirect_uri": redirect, "state": "fixture-state"}
    )
    marker = tmp_path / "signed-in"
    script = tmp_path / "browser_login.py"
    script.write_text(
        """import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == '/auth/callback?code=fixture-code&state=fixture-state':
            self.server.accepted = True
            self.send_response(302)
            self.send_header('Location', '/success?id_token=fixture-value')
        elif self.path == '/success' and self.server.accepted:
            Path(sys.argv[3]).touch()
            self.send_response(200)
        else:
            self.send_response(400)
        self.end_headers()

with HTTPServer(('127.0.0.1', int(sys.argv[1])), Handler) as server:
    server.accepted = False
    print('Open ' + sys.argv[2], flush=True)
    while not Path(sys.argv[3]).is_file():
        server.handle_request()
""",
        encoding="utf-8",
    )

    class LoginAdapter(FakeAdapter):
        provider = "codex"
        capabilities = frozenset({Capability.LOGIN, Capability.AUTH_STATUS, Capability.CONFIG_DIR})

        def __init__(self):
            super().__init__([])
            self.manifest = {"capabilities": {"login": {"web_callback": True}}}

        def auth_status(self, *, config_dir=None):
            return marker.is_file()

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    adapter = LoginAdapter()
    manager = web_login.WebLoginManager(timeout_seconds=15)
    try:
        argv = [sys.executable, str(script), str(port), auth_url, str(marker)]
        started = manager.start(runtime, adapter, "default", command=argv)
        session_id = started["id"]
        for _ in range(60):
            snap = manager.status(session_id)
            assert snap is not None
            if snap["urls"]:
                break
            sleep(0.05)
        assert snap["browser_callback"] is True
        assert snap["urls"] == [auth_url] and snap["code"] is None and not snap["output"]

        with pytest.raises(ValueError, match="profile"):
            manager.start(runtime, adapter, "another", command=argv)
        for invalid_url in (
            f"{redirect}?code=fixture-code&state=stale-state",
            f"{redirect}?state=fixture-state",
            f"{redirect}?code=x&code=y&state=fixture-state",
            f"http://127.0.0.1:{port}/success?code=fixture-code&state=fixture-state",
            f"http://127.0.0.1:{port + 1}/auth/callback?code=fixture-code&state=fixture-state",
            "https://example.com/auth/callback?code=fixture-code&state=fixture-state",
        ):
            with pytest.raises(ValueError):
                manager.send_input(session_id, invalid_url)
        callback = f"{redirect}?code=fixture-code&state=fixture-state"
        pending = manager.send_input(session_id, callback)
        assert "fixture-code" not in json.dumps(pending)
        for _ in range(60):
            snap = manager.status(session_id)
            assert snap is not None
            if snap["status"] != "running":
                break
            sleep(0.05)
        assert snap["status"] == "ok"
        assert not snap["urls"] and not snap["callback_pending"]
        assert provider_records(runtime)["profiles"][0]["auth_status"] == "ok"
        with pytest.raises(ValueError):
            manager.send_input(session_id, callback)
    finally:
        manager.close()


def test_silent_login_without_a_terminal_ends_at_its_limit(tmp_path, monkeypatch):
    """Windows relays a login through pipes, and reading a pipe blocks while the CLI is silent."""
    from agent_org.adapters.fake import FakeAdapter
    from agent_org.runner import web_login

    monkeypatch.setattr(web_login, "sys", SimpleNamespace(platform="win32"))
    (taskkill := tmp_path / "taskkill").write_text('#!/bin/sh\nkill "$4"\n', encoding="utf-8")
    taskkill.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    manager = web_login.WebLoginManager(timeout_seconds=0.2)
    session = manager.start(
        tmp_path / "runtime", FakeAdapter([]), "default",
        command=[sys.executable, "-c", "import time; time.sleep(30)"],
    )
    try:
        deadline = monotonic() + 5
        while (last := manager.status(session["id"]))["status"] == "running" and monotonic() < deadline:
            sleep(0.05)
        assert last["status"] == "error" and "登入逾時" in last["error"]
    finally:
        manager.close()


def test_install_runs_the_command_file_of_npm_without_our_secrets(tmp_path, monkeypatch):
    """Windows has npm.cmd, which cannot be started as ``npm``."""
    from agent_org.runner import web_login

    npm = tmp_path / "npm.cmd"
    npm.write_text(
        "@echo %* %ORG_ADMIN_PASSWORD%\n" if os.name == "nt" else '#!/bin/sh\necho "$@" $ORG_ADMIN_PASSWORD\n',
        encoding="utf-8",
    )
    npm.chmod(0o755)
    monkeypatch.setattr(web_login.shutil, "which", lambda name, path: str(npm) if name == "npm" else None)
    monkeypatch.setenv("ORG_ADMIN_PASSWORD", "server-secret")
    assert web_login.install_cli("codex").split()[:3] == ["install", "-g", "@openai/codex"]
    assert "server-secret" not in web_login.install_cli("codex")


def test_install_cli_endpoint_validates_provider_and_refreshes(tmp_path, monkeypatch):
    from agent_org.api.actions import ActionError, Actions
    from agent_org.config import load_config

    monkeypatch.setattr("agent_org.config._temp_roots", lambda: set())
    root = tmp_path / "org"
    (root / "runner").mkdir(parents=True)
    config_path = root / "runner" / "config.yaml"
    config_path.write_text(
        f"runtime_root: {(tmp_path / 'runtime').as_posix()}\n"
        "limits:\n  tokens_per_card: 1000\n  tokens_per_day: 5000\n  max_concurrency: 2\n",
        encoding="utf-8",
    )
    store = Board.from_config(load_config(config_path))
    installed: list[str] = []
    refreshed: list[list[str]] = []
    monkeypatch.setattr("agent_org.api.actions.install_cli", lambda p: installed.append(p) or "ok")
    monkeypatch.setattr(
        "agent_org.api.actions.ProviderRouter.refresh",
        lambda self, providers=None, **kw: refreshed.append(list(providers or [])),
    )

    actions = Actions(store, root, config_path)
    with pytest.raises(ActionError) as exc:
        actions.handle("/cli/install", {"provider": "unknown"})
    assert exc.value.status == 400
    assert actions.handle("/cli/install", {"provider": "agy"}) == {
        "ok": True, "provider": "agy", "version": None,
    }
    assert installed == ["agy"] and refreshed == [["agy"]]
