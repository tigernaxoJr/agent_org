import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread

import pytest
import yaml

from agent_org.board import Board
from agent_org.cli import main
from agent_org.ui import STATIC, server, static_file


@contextmanager
def running(store: Board, root: Path) -> Iterator[HTTPConnection]:
    with server(store, root, 0) as http:
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        conn = HTTPConnection("127.0.0.1", http.server_port, timeout=5)
        try:
            yield conn
        finally:
            conn.close()
            http.shutdown()
            thread.join(timeout=5)


def fetch(
    conn: HTTPConnection, path: str, **headers: str
) -> tuple[int, dict[str, str], bytes]:
    conn.request("GET", path, headers=headers)
    response = conn.getresponse()
    return response.status, dict(response.getheaders()), response.read()


@pytest.fixture
def org(tmp_path, card):
    (tmp_path / "roles").mkdir()
    (tmp_path / "roles" / "registry.yaml").write_text(
        yaml.safe_dump(
            {"roles": [{"id": card["role_id"], "version": "1", "status": "active"}]}
        ),
        encoding="utf-8",
    )
    store = Board(tmp_path / "runtime" / "board.db")
    store.create_card({**card, "title": "private title ghp_secret"})
    return store, tmp_path


def test_ui_serves_static_files_and_api(org, card):
    store, root = org
    with running(store, root) as conn:
        status, headers, body = fetch(conn, "/")
        assert status == 200
        assert headers["Content-Type"].startswith("text/html")
        assert "default-src 'none'" in headers["Content-Security-Policy"]
        assert headers["X-Content-Type-Options"] == "nosniff"
        page = body.decode()
        assert 'class="brand" href="#/chat"' in page
        for asset in re.findall(r'(?:src|href)="([^"#]+)"', page):
            status, headers, _ = fetch(conn, f"/{asset}")
            assert status == 200, asset
        status, headers, _ = fetch(conn, "/app.js")
        assert headers["Content-Type"].startswith("text/javascript")

        for path in (
            "/api/board",
            f"/api/card_history/{card['id']}",
            "/api/providers",
            "/api/roles",
            "/api/roles/defaults",
            "/api/usage?group_by=date&since=2000-01-01",
        ):
            status, headers, body = fetch(conn, path)
            assert status == 200, path
            assert headers["Content-Type"].startswith("application/json")
            assert b"ghp_secret" not in body
            json.loads(body)
        status, _, body = fetch(conn, "/api/board")
        board = json.loads(body)
        assert board["counts"]["queued"] == 1
        assert board["cards"]["queued"][0]["title"] == "private title [redacted]"
        _, _, body = fetch(conn, "/api/roles")
        assert json.loads(body) == [{
            "id": card["role_id"], "version": "1", "status": "active",
            "model_tier": None, "preferred_cli": None,
        }]

        for path, expected in (
            ("/api/card_history/unknown", 404),
            ("/api/nope", 404),
            ("/api/usage?group_by=bogus", 400),
            ("/api/usage?tz=Invalid%2FZone", 400),
            ("/missing.js", 404),
            ("/../pyproject.toml", 404),
            ("/%2e%2e/pyproject.toml", 404),
            ("/lib/..%2f..%2fapi%2fhttp.py", 404),
        ):
            assert fetch(conn, path)[0] == expected, path
        assert fetch(conn, "/", Host="evil.example")[0] == 403
        assert fetch(conn, "/api/board", Host="evil.example")[0] == 403


def test_static_file_mapping_stays_inside_static_dir():
    assert static_file(STATIC, "/") == (STATIC / "index.html").resolve()
    assert static_file(STATIC, "/pages/board.js") is not None
    assert static_file(STATIC, "/pages/chat.js") is not None
    assert static_file(STATIC, "/pages/projects.js") is not None
    for path in ("/../__init__.py", "/pages/../../__init__.py", "/a\\b.js", "//x.js"):
        assert static_file(STATIC, path) is None


def test_static_modules_import_existing_files():
    for script in STATIC.rglob("*.js"):
        text = script.read_text(encoding="utf-8")
        for target in re.findall(r'from "(\.[^"]+)"', text):
            assert (script.parent / target).resolve().is_file(), (script, target)
        assert "innerHTML" not in text, script


def test_ui_command_rejects_bad_port(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("agent_org.config._temp_roots", set)
    (tmp_path / "runner").mkdir()
    config = tmp_path / "runner" / "config.yaml"
    config.write_text(
        f"runtime_root: {(tmp_path.parent / 'ui-runtime').as_posix()}\n"
        "limits: {tokens_per_card: 1, tokens_per_day: 1, max_concurrency: 1}\n",
        encoding="utf-8",
    )
    assert main(["ui", "--root", str(tmp_path), "--port", "70000"]) == 1
    assert "port must be between" in capsys.readouterr().err
