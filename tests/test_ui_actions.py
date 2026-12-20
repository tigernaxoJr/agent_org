import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread

import pytest
import yaml

from agent_org.board import Board
from agent_org.config import load_config
from agent_org.ui import server
from agent_org.validation import validate_files

ROLE = """\
id: reviewer
version: "0.1.0"
status: draft                   # 草稿：等人核准
title: "Code Reviewer"
capabilities:
  - review
routing:
  model_tier: medium
  allowed_cli: [codex, claude]
  preferred_cli: codex
  fallback_cli: claude
  timeout_seconds: 600
tools:
  allow: []
  deny:
    - write_roles
context_budget:
  max_input_files: 20
session:
  reuse: task
  max_idle_seconds: 3000
  auto_compact_tokens: 150000
  rotate_after_compactions: 2
skills: []
"""

REGISTRY = """\
# 職位總表
roles:
  - id: orchestrator
    title: "Task Orchestrator"
    version: "1"
    status: active
    path: roles/orchestrator
    capabilities: [planning, delegation, acceptance-criteria]
    model_tier: medium
    preferred_cli: codex
  - id: reviewer
    title: "Code Reviewer"
    version: "0.1.0"
    status: draft   # 新職位
    path: roles/reviewer
    capabilities: [review]
    model_tier: medium
    preferred_cli: codex
"""

CONFIG = """\
# Relative paths are resolved from this file's directory.
runtime_root: ../../runtime
verification:
  review: "off"
limits:
  tokens_per_card: 200000
  tokens_per_day: 1000000
  max_concurrency: 2   # 同時執行的卡片數
"""


@dataclass
class Org:
    store: Board
    root: Path
    launches: list[list[str]] = field(default_factory=list)
    launched: bool = True


@pytest.fixture
def org(tmp_path, card, monkeypatch) -> Org:
    monkeypatch.setattr("agent_org.config._temp_roots", set)
    root = tmp_path / "org"
    (root / "roles" / "orchestrator").mkdir(parents=True)
    (root / "roles" / "orchestrator" / "role.yaml").write_text(
        ROLE.replace("id: reviewer", "id: orchestrator")
        .replace('version: "0.1.0"', 'version: "1"')
        .replace("status: draft ", "status: active")
        .replace("Code Reviewer", "Task Orchestrator")
        .replace("  - review", "  - planning\n  - delegation\n  - acceptance-criteria"),
        encoding="utf-8",
    )
    (root / "roles" / "reviewer").mkdir()
    (root / "roles" / "reviewer" / "role.yaml").write_text(ROLE, encoding="utf-8")
    (root / "roles" / "registry.yaml").write_text(REGISTRY, encoding="utf-8")
    (root / "runner").mkdir()
    (root / "runner" / "config.yaml").write_text(CONFIG, encoding="utf-8")
    assert validate_files(root, []) == []
    store = Board.from_config(load_config(root / "runner" / "config.yaml"))
    store.create_card(card)
    return Org(store, root)


@contextmanager
def running(org: Org) -> Iterator["Client"]:
    def launcher(argv: list[str], cwd: Path) -> bool:
        org.launches.append(argv)
        return org.launched

    with server(org.store, org.root, 0, launcher=launcher) as http:
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        client = Client(HTTPConnection("127.0.0.1", http.server_port, timeout=10))
        try:
            yield client
        finally:
            client.conn.close()
            http.shutdown()
            thread.join(timeout=5)


@dataclass
class Client:
    conn: HTTPConnection

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.conn.port}"

    def token(self) -> str:
        self.conn.request("GET", "/")
        page = self.conn.getresponse().read().decode()
        match = re.search(r'<meta name="org-token" content="([^"]+)">', page)
        assert match
        return match[1]

    def get(self, path: str) -> tuple[int, object]:
        self.conn.request("GET", f"/api{path}")
        response = self.conn.getresponse()
        return response.status, json.loads(response.read())

    def post(
        self,
        path: str,
        body: object = None,
        *,
        token: str | None = None,
        **headers: str,
    ) -> tuple[int, dict[str, object], bytes]:
        sent = {
            "Content-Type": "application/json",
            "Origin": self.origin,
            "X-Org-Token": self.token() if token is None else token,
        }
        sent.update({key.replace("_", "-"): value for key, value in headers.items()})
        sent = {key: value for key, value in sent.items() if value != ""}
        self.conn.request(
            "POST", f"/api{path}", body=json.dumps(body or {}), headers=sent
        )
        response = self.conn.getresponse()
        raw = response.read()
        return response.status, json.loads(raw), raw


def audit(org: Org) -> list[dict[str, object]]:
    path = org.store.path.parent / "audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_writes_require_the_page_token(org):
    with running(org) as client:
        first = client.token()
        assert first == client.token()
        assert len(first) >= 32
        for token in ("", "wrong"):
            status, body, _ = client.post(
                "/settings/review", {"enabled": True}, token=token
            )
            assert status == 403
        assert not org.store.review_enabled()
        status, body, _ = client.post("/settings/review", {"enabled": True})
        assert (status, body["review_enabled"]) == (200, True)
    with running(org) as client:
        status, _, _ = client.post("/settings/review", {"enabled": False}, token=first)
        assert status == 403, "a token from another server process must not work"
    assert [entry["action"] for entry in audit(org)] == ["set_review"]


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": ""},
        {"Origin": "http://evil.example"},
        {"Origin": "http://127.0.0.1:1"},
        {"Origin": "null"},
        {"Sec_Fetch_Site": "cross-site"},
        {"Host": "evil.example"},
        {"Content_Type": "text/plain"},
    ],
)
def test_writes_reject_other_origins(org, headers):
    with running(org) as client:
        token = client.token()
        status, _, _ = client.post(
            "/settings/review", {"enabled": True}, token=token, **headers
        )
        assert status in (403, 415)
    assert not org.store.review_enabled()
    assert audit(org) == []


def test_approve_role_moves_draft_to_active(org):
    role_path = org.root / "roles" / "reviewer" / "role.yaml"
    registry_path = org.root / "roles" / "registry.yaml"
    with running(org) as client:
        status, body, _ = client.post("/roles/reviewer/approve")
        assert (status, body) == (
            200,
            {"ok": True, "role": "reviewer", "status": "active"},
        )
        assert re.search(
            r"^status: active\s+# 草稿：等人核准$",
            role_path.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        registry = registry_path.read_text(encoding="utf-8")
        assert "status: active   # 新職位" in registry
        assert registry.startswith("# 職位總表")
        assert validate_files(org.root, []) == []
        _, roles = client.get("/roles")
        assert {row["id"]: row["status"] for row in roles} == {
            "orchestrator": "active",
            "reviewer": "active",
        }
        assert client.post("/roles/reviewer/approve")[0] == 409
        assert client.post("/roles/orchestrator/approve")[0] == 409
        assert client.post("/roles/missing/approve")[0] == 404
        assert client.post("/roles/..%2Fx/approve")[0] == 404
        assert client.post("/roles/Bad_Id/approve")[0] == 400
    entries = audit(org)
    assert [(e["who"], e["action"], e["target"]) for e in entries] == [
        ("human-ui", "approve_role", "role:reviewer")
    ]
    assert isinstance(entries[0]["time"], float)


def test_approve_role_refuses_when_validation_fails(org, tmp_path):
    role_path = org.root / "roles" / "reviewer" / "role.yaml"
    broken = ROLE.replace("preferred_cli: codex", "preferred_cli: agy")
    role_path.write_text(broken, encoding="utf-8")
    registry_before = (org.root / "roles" / "registry.yaml").read_text(encoding="utf-8")
    with running(org) as client:
        status, body, raw = client.post("/roles/reviewer/approve")
    assert status == 422
    assert "org validate" in body["error"]
    assert body["details"]
    assert any(line.startswith("roles/reviewer/role.yaml") for line in body["details"])
    for private in (str(tmp_path), tmp_path.as_posix(), "org-approve-"):
        assert private.encode() not in raw
    assert role_path.read_text(encoding="utf-8") == broken
    assert (org.root / "roles" / "registry.yaml").read_text(
        encoding="utf-8"
    ) == registry_before
    assert audit(org) == []


def test_unblock_requeues_with_note_and_keeps_retry_count(org, card):
    org.store.block(card["id"], reason="review unsure")
    with running(org) as client:
        status, body, _ = client.post(
            f"/cards/{card['id']}/unblock",
            {"note": "補上測試資料，ghp_secret123 可以重跑"},
        )
        assert (status, body["state"]) == (200, "queued")
        _, history = client.get(f"/card_history/{card['id']}")
        last = history["transitions"][-1]
        assert (last["from_state"], last["to_state"]) == ("blocked", "queued")
        assert last["note"] == "補上測試資料，[redacted] 可以重跑"
        assert history["card"]["retry_count"] == 0
        assert client.post(f"/cards/{card['id']}/unblock")[0] == 409
        assert client.post("/cards/nope/unblock")[0] == 404
        assert client.post(f"/cards/{card['id']}/unblock", {"note": 3})[0] == 400
        assert (
            client.post(f"/cards/{card['id']}/unblock", {"note": "x" * 501})[0] == 400
        )
        _, rows = client.get("/audit")
    assert rows[0]["action"] == "unblock_card"
    assert rows[0]["has_note"] is True
    assert "note" not in rows[0]["detail"]
    entry = audit(org)[0]
    assert entry["target"] == f"card:{card['id']}"
    assert entry["detail"]["note"].startswith("補上測試資料")


def test_unblock_without_note_and_retry_count_is_kept(org, card, lesson):
    board = org.store
    while board.get(card["id"])["state"] != "blocked":
        run_id = board.claim(card["id"], lease_seconds=60)["run_id"]
        board.complete(card["id"], run_id)
        board.reject(card["id"], run_id, reason="lint failed", lesson=lesson)
    blocked = board.get(card["id"])
    assert blocked["state"] == "blocked"
    with running(org) as client:
        assert client.post(f"/cards/{card['id']}/unblock", {"note": "  "})[0] == 200
    card_now = board.get(card["id"])
    assert card_now["state"] == "queued"
    assert card_now["retry_count"] == blocked["retry_count"]
    assert board.history(card["id"])[-1]["reason"] is None


def test_concurrency_updates_config_and_keeps_comments(org):
    config = org.root / "runner" / "config.yaml"
    with running(org) as client:
        status, settings = client.get("/settings")
        assert status == 200
        assert settings["max_concurrency"] == 2
        assert settings["config_writable"] is True
        status, body, _ = client.post("/settings/concurrency", {"max_concurrency": 4})
        assert (status, body["changed"]) == (200, True)
        assert "max_concurrency: 4   # 同時執行的卡片數" in config.read_text(
            encoding="utf-8"
        )
        assert load_config(config).limits.max_concurrency == 4
        assert client.get("/settings")[1]["max_concurrency"] == 4
        for value in (0, 33, "3", True, None, 2.5):
            status, _, _ = client.post(
                "/settings/concurrency", {"max_concurrency": value}
            )
            assert status == 400, value
        assert (
            client.post("/settings/concurrency", {"max_concurrency": 4})[1]["changed"]
            is False
        )
    assert load_config(config).limits.max_concurrency == 4
    assert [(e["action"], e["detail"]) for e in audit(org)] == [
        ("set_max_concurrency", {"before": 2, "after": 4})
    ]


def test_concurrency_refuses_when_ui_config_is_not_the_board(org, tmp_path):
    other = Board(tmp_path / "other" / "board.db")
    with running(Org(other, org.root)) as client:
        assert client.get("/settings")[1]["max_concurrency"] is None
        status, _, _ = client.post("/settings/concurrency", {"max_concurrency": 3})
        assert status == 409
    assert load_config(org.root / "runner" / "config.yaml").limits.max_concurrency == 2


def test_review_toggle(org):
    with running(org) as client:
        assert client.post("/settings/review", {"enabled": "on"})[0] == 400
        assert client.post("/settings/review", {"enabled": True})[0] == 200
        _, board = client.get("/board")
        assert board["review_enabled"] is True
        assert client.post("/settings/review", {"enabled": False})[0] == 200
        assert client.get("/settings")[1]["review_enabled"] is False
    assert [e["detail"] for e in audit(org)] == [
        {"before": False, "after": True},
        {"before": True, "after": False},
    ]


def test_login_starts_the_cli_flow_without_exposing_paths(org, tmp_path):
    with running(org) as client:
        status, body, raw = client.post(
            "/login", {"provider": "codex", "profile": "work"}
        )
        assert status == 200
        assert body == {
            "ok": True,
            "provider": "codex",
            "profile": "work",
            "launched": True,
            "command": "org login codex --profile work",
        }
        assert str(tmp_path).encode() not in raw
        assert tmp_path.as_posix().encode() not in raw
        argv = org.launches[0]
        assert argv[1:6] == ["-m", "agent_org", "login", "codex", "--profile"]
        assert argv[argv.index("--root") + 1] == str(org.root.resolve())
        org.launched = False
        status, body, _ = client.post("/login", {"provider": "claude"})
        assert (status, body["launched"], body["profile"]) == (200, False, "default")
        assert client.post("/login", {"provider": "nope"})[0] == 400
        assert client.post("/login", {"provider": "codex", "profile": "../x"})[0] == 400
        assert client.post("/login", {"provider": "codex", "profile": 1})[0] == 400
        _, rows = client.get("/audit")
    assert [(row["action"], row["target"], row["detail"]) for row in rows] == [
        ("login", "profile:claude/default", {"launched": False}),
        ("login", "profile:codex/work", {"launched": True}),
    ]


def test_unknown_write_and_bad_body(org):
    with running(org) as client:
        assert client.post("/nope")[0] == 404
        token = client.token()
        client.conn.request(
            "POST",
            "/api/settings/review",
            body=b"[1]",
            headers={
                "Content-Type": "application/json",
                "Origin": client.origin,
                "X-Org-Token": token,
            },
        )
        response = client.conn.getresponse()
        assert response.status == 400
        response.read()
        client.conn.request(
            "POST",
            "/api/settings/review",
            body=b"{not json",
            headers={
                "Content-Type": "application/json",
                "Origin": client.origin,
                "X-Org-Token": token,
            },
        )
        response = client.conn.getresponse()
        assert response.status == 400
        response.read()


def test_read_only_api_server_has_no_writes(org):
    from agent_org.api.http import server as api_server

    with api_server(org.store, org.root, 0) as http:
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        conn = HTTPConnection("127.0.0.1", http.server_port, timeout=5)
        conn.request("POST", "/settings/review", body=b"{}")
        assert conn.getresponse().status == 501
        conn.close()
        http.shutdown()
        thread.join(timeout=5)
    assert yaml.safe_load(
        (org.root / "runner" / "config.yaml").read_text(encoding="utf-8")
    )
