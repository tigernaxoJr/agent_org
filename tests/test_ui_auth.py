"""Tests for optional admin login, public origin, subpath, and .env loading."""

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPConnection
from threading import Thread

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
