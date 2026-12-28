import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from shutil import which
from socket import create_connection
from threading import Thread

import pytest
import yaml

from agent_org.api.http import _public_text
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
    folder = tmp_path / "roles" / card["role_id"]
    folder.mkdir(parents=True)
    (folder / "role.yaml").write_text(yaml.safe_dump({
        "title": "後端工程師 ghp_secret", "version": "1", "status": "active", "capabilities": [],
        "routing": {"model_tier": "medium", "preferred_cli": "codex"},
    }), encoding="utf-8")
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
        assert 'class="brand" href="#/home"' in page
        for asset in re.findall(r'(?:src|href)="([^"#]+)"', page):
            status, headers, _ = fetch(conn, f"/{asset}")
            assert status == 200, asset
        status, headers, _ = fetch(conn, "/app.js")
        assert headers["Content-Type"].startswith("text/javascript")
        status, headers, _ = fetch(conn, "/fonts/plex-sans-400.woff2")
        assert (status, headers["Content-Type"]) == (200, "font/woff2")
        assert "font-src 'self'" in headers["Content-Security-Policy"]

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
        [role] = json.loads(body)
        assert role.pop("problem").startswith("role.yaml $")  # Without the parts that this test does not need.
        assert role == {
            "id": card["role_id"], "version": "1", "status": "active", "title": "後端工程師 [redacted]",
            "model_tier": "medium", "preferred_cli": "codex",
        }

        for path, expected in (
            ("/api/card_history/unknown", 404),
            ("/api/nope", 404),
            ("/api/usage?group_by=bogus", 400),
            ("/api/usage?tz=Invalid%2FZone", 400),
            (f"/api/usage?tz={'x' * 3000}", 400),
            ("/missing.js", 404),
            ("/../pyproject.toml", 404),
            ("/%2e%2e/pyproject.toml", 404),
            ("/lib/..%2f..%2fapi%2fhttp.py", 404),
        ):
            assert fetch(conn, path)[0] == expected, path
        assert fetch(conn, "/", Host="evil.example")[0] == 403
        assert fetch(conn, "/api/board", Host="evil.example")[0] == 403


def test_ui_accepts_the_connections_of_several_tabs(org):
    store, root = org
    with server(store, root, 0) as http:
        # Nothing accepts yet, so every connection has to fit in the listen backlog.
        waiting = [create_connection(("127.0.0.1", http.server_port), timeout=5) for _ in range(40)]
        for sock in waiting:
            sock.close()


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


def test_stylesheets_only_use_local_files():
    # The CSP blocks other origins, so a wrong path would fail silently in the browser.
    for sheet in (STATIC / "css").glob("*.css"):
        for target in re.findall(r"url\(\"?([^)\"]+)\"?\)", sheet.read_text(encoding="utf-8")):
            assert (sheet.parent / target).resolve().is_file(), (sheet, target)


def test_a_first_start_names_what_is_missing_and_what_to_do(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr("agent_org.config._temp_roots", set)
    monkeypatch.chdir(tmp_path)

    def refused(*command):
        assert main(list(command)) == 1
        return capsys.readouterr().err

    assert "--root" in refused("start", "--no-browser")  # Also where a wheel runs without the repo.
    assert list(tmp_path.iterdir()) == []
    (tmp_path / "roles" / "orchestrator").mkdir(parents=True)
    (tmp_path / "roles" / "orchestrator" / "role.yaml").touch()
    (tmp_path / "runner").mkdir()
    (tmp_path / "runner" / "config.yaml").write_text(
        f"runtime_root: {(tmp_path.parent / 'ui-runtime').as_posix()}\n"
        "limits: {tokens_per_card: 1, tokens_per_day: 1, max_concurrency: 1}\n",
        encoding="utf-8",
    )
    assert "port must be between" in refused("ui", "--port", "70000")
    board = Board(tmp_path.parent / "ui-runtime" / "board.db").path
    board.chmod(0o444)
    assert "可以寫入這個資料夾" in refused("status")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    assert "git-scm.com" in refused("start", "--no-browser")
    assert "帳號與額度" in refused("login", "codex")


def test_reads_from_another_site_are_refused(org, monkeypatch):
    store, root = org
    # The page and the API share the adapters of the server instead of loading them per request.
    monkeypatch.setattr("agent_org.api.default_registry", lambda: pytest.fail("loaded the adapters again"))
    with running(store, root) as conn:
        for site, status in (("cross-site", 403), ("same-site", 403), ("same-origin", 200), ("none", 200)):
            for path in ("/api/board", "/api/roles", "/api/roles/defaults"):
                assert fetch(conn, path, **{"Sec-Fetch-Site": site})[0] == status, (site, path)
        assert fetch(conn, "/", **{"Sec-Fetch-Site": "cross-site"})[0] == 200
        assert fetch(conn, "/api/v1/openapi.json", **{"Sec-Fetch-Site": "cross-site"})[0] == 200


PUBLIC_TEXT = [
    (r"see C:\Users\Mary Ann\notes\a.txt now", "see [redacted] now"),
    ("see C:/Users/Mary Ann/notes/a.txt now", "see [redacted] now"),
    (r"open \\server\team share\plan.md please", "open [redacted] please"),
    ("cat /srv/data/a /root/.x and /home/mary/b", "cat [redacted] [redacted] and [redacted]"),
    ("C:/work/app.py and src/x.py", "[redacted] and src/x.py"),
    ("https://example.org/srv/ and a/home/b stay", "https://example.org/srv/ and a/home/b stay"),
    (r"檔案在C:\work\a.txt，另一份在/home/mary/b.txt。", "檔案在[redacted]，另一份在[redacted]。"),
    ("加上 /login 與 /api/v1/users，忘記密碼：可以重設", "加上 /login 與 /api/v1/users，忘記密碼：可以重設"),
    ("資料庫密碼：hunter2 不要外流\n下一行", "資料庫密碼：[redacted]\n下一行"),
    ("API_KEY=abcd1234 和 access_token: 'xyz98765'", "API_KEY=[redacted]"),
    ('{"password": "hunter2"}', '{"password": [redacted]'),
    ("寄給mary@example.org，用 Bearer abc.def", "寄給[redacted]，用 [redacted]"),
    ("組織名稱：某公司\nsession id: 12", "[redacted]\n[redacted]"),
]


@pytest.mark.parametrize(("text", "public"), PUBLIC_TEXT)
def test_public_text_hides_secrets_and_local_paths(text, public):
    assert _public_text(text) == public


@pytest.mark.skipif(which("node") is None, reason="needs Node.js")
def test_the_browser_hides_the_same_text():
    module = (STATIC / "lib/public-text.js").as_uri()
    texts = json.dumps([text for text, _ in PUBLIC_TEXT])
    script = f"import {{ publicText }} from {json.dumps(module)}; console.log(JSON.stringify({texts}.map(publicText)))"
    shown = subprocess.run(
        ["node", "--input-type=module", "-e", script], capture_output=True, encoding="utf-8", check=True,
    ).stdout
    assert json.loads(shown) == [public.replace("[redacted]", "［已遮蔽］") for _, public in PUBLIC_TEXT]


@pytest.mark.skipif(os.name == "nt", reason="npm on Windows installs into a folder on PATH")
def test_commands_find_a_cli_that_the_page_installed(tmp_path, monkeypatch):
    program = tmp_path / ".local" / "npm" / "bin" / "codex"
    program.parent.mkdir(parents=True)
    program.touch(mode=0o755)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin")
    assert main(["validate", "--root", str(Path(__file__).resolve().parents[1])]) == 0
    assert shutil.which("codex") == str(program)
