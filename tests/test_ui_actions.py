import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.client import HTTPConnection
from pathlib import Path
from threading import Event, Thread
from time import sleep
from typing import ClassVar

import pytest
import yaml

from agent_org.adapters.base import Capability, RunResult, Usage
from agent_org.adapters.fake import FakeAdapter
from agent_org.adapters.registry import PROVIDERS, AdapterRegistry
from agent_org.board import Board
from agent_org.cli import main
from agent_org.config import load_config
from agent_org.runner.worktree import git
from agent_org.state import RuntimeState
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
def running(org: Org, registry: AdapterRegistry | None = None) -> Iterator["Client"]:
    def launcher(argv: list[str], cwd: Path) -> bool:
        org.launches.append(argv)
        return org.launched

    with server(org.store, org.root, 0, launcher=launcher, registry=registry) as http:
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

    def events(self, turn: int, *, release: Event | None = None) -> list[tuple[str, object]]:
        self.conn.request("GET", f"/api/chat/stream?turn={turn}")
        response = self.conn.getresponse()
        assert response.status == 200
        assert response.getheader("Content-Type").startswith("text/event-stream")
        if release is not None:
            release.set()
        return [
            (lines[0].removeprefix("event: "), json.loads(lines[1].removeprefix("data: ")))
            for block in response.read().decode().strip().split("\n\n")
            if (lines := block.splitlines())
        ]


def test_onboarding_and_project_registration(org, tmp_path):
    path = org.root / "runner" / "projects.yaml"
    original = "# Keep this comment\nprojects: [] # and this one\n"
    path.write_text(original, encoding="utf-8")
    target = tmp_path / "product"
    target.mkdir()
    (target / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    git(target, "init", "-b", "trunk")
    git(target, "-c", "user.name=Tests", "-c", "user.email=test@example.org",
        "commit", "--allow-empty", "-m", "initial")
    with running(org) as client:
        assert client.get("/onboarding") == (200, {"steps": [
            {"id": "login", "done": False}, {"id": "project", "done": False},
            {"id": "chat", "done": False},
        ]})
        state = RuntimeState(org.store.path.parent)
        state.auth("agy", "default", None, True)
        assert not client.get("/onboarding")[1]["steps"][0]["done"]
        state.auth("codex", "default", None, True)
        assert client.get("/onboarding")[1]["steps"][0]["done"]
        body = {"id": "product", "repo": str(target), "test": "pytest"}
        assert client.post("/projects", {**body, "auto_merge": "yes"})[0] == 400
        assert path.read_text(encoding="utf-8") == original
        assert client.post("/projects", body, Origin="https://outside.example")[0] == 403
        assert client.post("/projects", {**body, "repo": "relative"})[0] == 400
        status, created, raw = client.post("/projects", body)
        assert (status, created) == (201, {
            "id": "product", "default_branch": "trunk", "test": "pytest", "lint": None,
            "setup": "uv sync", "auto_merge": True, "repo_exists": True, "repo_display": "product",
        })
        assert str(target).encode() not in raw and "repo" not in created
        assert client.get("/projects") == (200, [created])
        assert client.get("/onboarding")[1]["steps"][1]["done"]
        before = path.read_bytes()
        assert b"# Keep this comment" in before and b"# and this one" in before
        assert client.post("/projects", body)[0] == 409
        assert path.read_bytes() == before


def test_chat_busy_resume_new_stop_and_sse(org, card):
    root = org.root
    (root / "runner" / "projects.yaml").write_text(
        "projects: [{id: example, repo: ../target, default_branch: main}]\n", encoding="utf-8",
    )
    (root / "roles" / "orchestrator" / "soul.md").write_text("Plan tasks.", encoding="utf-8")
    (root / "runner" / "providers.yaml").write_text(
        "tiers: [low, medium, high]\nproviders:\n  codex:\n"
        "    tiers: {medium: {model: requested-model, effort: medium}}\n",
        encoding="utf-8",
    )
    entered, release = Event(), Event()
    requests = []

    class Agent(FakeAdapter):
        provider = "codex"
        manifest: ClassVar = {"capabilities": {"effort": {"args": ["{effort}"]}}}
        capabilities = FakeAdapter.capabilities | {
            Capability.AUTH_STATUS, Capability.HEADLESS_TEXT_STREAM, Capability.RESUME,
        }

        def version(self, *, config_dir=None):
            return "codex 1.2.3"

        def run_headless(self, request, *, tools=None):
            requests.append(request)
            position = len(requests)
            if position == 1:
                context = request.prompt.split("## Current org context\n\n", 1)[1]
                context = json.loads(context.split("\n\n## User message", 1)[0])
                assert context["registered_project_ids"] == ["example"]
                assert "orchestrator" in context["active_role_ids"]
                entered.set()
                assert release.wait(8)
                request.on_text("First ")
                request.on_text("reply")
                run_id = request.mcp_cmd[request.mcp_cmd.index("--run-id") + 1]
                org.store.create_card({**card, "id": "T-9876"}, interactive_run=run_id)
            elif position == 4:
                entered.set()
                for _ in range(100):
                    if request.cancelled():
                        break
                    sleep(0.02)
                assert request.cancelled()
                return RunResult(130, stderr="C:\\private\\path session123")
            elif position == 5:
                return RunResult(1, stdout="C:\\private\\path session123")
            return RunResult(0, message="reply", session_id=f"session-{position}",
                             model="observed-model" if position == 1 else None,
                             usage=Usage(1, 2, 3), resumed=bool(request.session_id))

    registry = AdapterRegistry()
    for provider in PROVIDERS:
        registry.register(provider, lambda: FakeAdapter([]))
    registry.register("codex", lambda: Agent([]))
    with running(org, registry) as client:
        assert client.post("/chat", {"text": "private prompt"}, token="bad")[0] == 403
        assert client.post("/chat", {"text": "private prompt"}, Origin="http://elsewhere")[0] == 403
        status, body, _ = client.post("/chat", {"text": "private prompt"})
        assert status == 202 and entered.wait(5)
        turn = body["turn"]
        live_route = {"provider": "codex", "profile": "default", "model": "requested-model", "effort": "medium"}
        live_history = client.get("/chat")[1]
        assert live_history["busy"]
        assert live_history["provider"] == live_route
        assert client.post("/chat", {"text": "overlap"})[0] == 409
        assert client.post("/chat/new")[0] == 409
        events = client.events(turn, release=release)
        assert events[0][0] == "route"
        assert [data for event, data in events if event == "route"] in [
            [live_route], [{**live_route, "model": "observed-model"}],
        ]
        assert [event for event, _ in events][-2:] == ["card", "done"]
        assert "".join(data["text"] for event, data in events if event == "delta") == "First reply"
        assert events[-2][1]["id"] == "T-9876"
        completed = client.get(f"/chat?after={turn}")[1]
        assert completed["provider"] == {**live_route, "model": "observed-model"}
        reply = completed["messages"][0]
        assert reply["text"] == "First reply"
        assert {key: reply[key] for key in live_route} == completed["provider"]
        assert requests[0].model == "requested-model" and requests[0].effort == "medium"
        assert client.get("/onboarding")[1]["steps"][2]["done"]
        assert org.store.measured_runs(0)[0]["uncached_input_tokens"] == 2

        second = client.post("/chat", {"text": "next"})[1]["turn"]
        assert client.events(second)[-1] == ("done", {"status": "ok"})
        assert client.get("/chat")[1]["provider"] == live_route
        assert requests[1].session_id == "session-1"
        assert client.post("/chat/new")[0] == 200
        fresh = client.post("/chat", {"text": "fresh"})[1]["turn"]
        assert client.events(fresh)[-1] == ("done", {"status": "ok"})
        assert requests[2].session_id is None and "Previous session handoff" in requests[2].prompt

        entered.clear()
        stopping = client.post("/chat", {"text": "stop me"})[1]["turn"]
        assert entered.wait(5)
        assert client.post("/chat/stop")[1] == {"stopping": True}
        assert client.events(stopping) == [("route", live_route), ("done", {"status": "stopped"})]
        failed = client.post("/chat", {"text": "fail safely"})[1]["turn"]
        events = client.events(failed)
        assert [event for event, _ in events] == ["route", "error", "done"]
        assert "private" not in str(events) and "session123" not in str(events)
    audit_text = (org.store.path.parent / "audit.jsonl").read_text(encoding="utf-8")
    assert "chat_send" in audit_text and "private prompt" not in audit_text


def test_org_start_stops_dispatch_before_closing_ui(org, monkeypatch):
    dispatched = Event()
    addresses = []

    class Runner:
        def __init__(self, *args):
            pass

        def run(self, shutdown):
            dispatched.set()
            assert shutdown.wait(5)

    def open_browser(address):
        assert dispatched.wait(5)
        connection = HTTPConnection("127.0.0.1", int(address.rsplit(":", 1)[1]), timeout=5)
        connection.request("GET", "/")
        response = connection.getresponse()
        assert response.status == 200
        response.read()
        connection.close()
        addresses.append(address)
        raise KeyboardInterrupt

    monkeypatch.setattr("agent_org.cli.Runner", Runner)
    monkeypatch.setattr("agent_org.cli.webbrowser.open", open_browser)
    assert main(["start", "--root", str(org.root), "--port", "0"]) == 130
    assert org.store.is_stopped() and len(addresses) == 1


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


def test_role_routing_updates_draft_and_active_and_keeps_comments(org):
    role_path = org.root / "roles" / "reviewer" / "role.yaml"
    registry_path = org.root / "roles" / "registry.yaml"
    original = ROLE.replace(
        "allowed_cli: [codex, claude]",
        "allowed_cli: # allowed\n    - codex # first\n    - claude",
    ).replace("timeout_seconds: 600", "timeout_seconds: 600 # time limit")
    role_path.write_bytes(original.replace("\n", "\r\n").encode())
    registry_path.write_text(REGISTRY.replace("preferred_cli: codex", "preferred_cli: codex # mirror"), encoding="utf-8")
    (org.root / "runner" / "providers.yaml").write_text(
        "tiers: [low, medium, high]\nproviders:\n"
        "  codex: {tiers: {low: {model: tier-low, effort: low}}}\n"
        "  claude: {tiers: {low: {model: haiku}}}\n",
        encoding="utf-8",
    )
    with running(org) as client:
        path = "/roles/reviewer/routing"
        status, body, _ = client.post(path, {
            "allowed_cli": ["claude", "codex", "agy"], "preferred_cli": "claude",
            "fallback_cli": "codex", "model_tier": "low",
            "models": {"codex": {"model": "custom/model", "effort": "high"}, "claude": {"effort": "high"}},
        })
        assert status == 200
        assert body["routing"]["model_tier"] == "low"
        written = role_path.read_bytes()
        assert b'# allowed\r\n  # first\r\n' in written
        assert b'version: "0.1.0"\r\n' in written
        assert b"timeout_seconds: 600 # time limit\r\n  models: {" in written
        registry = registry_path.read_text(encoding="utf-8")
        assert 'preferred_cli: "claude" # mirror' in registry
        old, draft = yaml.safe_load(registry)["roles"]
        assert (old["preferred_cli"], old["model_tier"]) == ("codex", "medium")
        assert (draft["preferred_cli"], draft["model_tier"]) == ("claude", "low")
        roles = {entry["id"]: entry for entry in client.get("/roles")[1]}
        assert roles["reviewer"]["resolved"] == {
            "codex": {"model": "custom/model", "effort": "high", "source": "override"},
            "claude": {"model": "haiku", "effort": None, "source": "tier"},
            "agy": {"model": None, "effort": None, "source": "tier"},
        }
        assert roles["reviewer"]["supports_effort"] == {"codex": True, "claude": False, "agy": False}
        assert client.get("/roles/defaults")[1]["codex"]["tiers"]["low"]["model"] == "tier-low"
        assert client.post(path, {"models": {"codex": {"model": ""}}})[1]["routing"]["models"]["codex"] == {
            "effort": "high",
        }
        assert client.post(path, {"models": {"codex": {"effort": ""}}})[1]["routing"]["models"] == {
            "claude": {"effort": "high"},
        }
        assert client.post("/roles/orchestrator/routing", {"model_tier": "high"})[0] == 200
    assert validate_files(org.root, []) == []
    assert [(row["action"], row["target"]) for row in audit(org)] == [
        ("set_role_routing", "role:reviewer"),
        ("set_role_routing", "role:reviewer"),
        ("set_role_routing", "role:reviewer"),
        ("set_role_routing", "role:orchestrator"),
    ]


@pytest.mark.parametrize("body", [
    {"allowed_cli": ["claude"]},
    {"models": {"codex": {"model": "bad name\npreferred_cli: agy"}}},
    {"models": {"agy": {"model": "gemini"}}},
    {"models": {"codex": {"effort": 'high" --x'}}},
    {"models": {"codex": {"effort": "High"}}},
])
def test_role_routing_rejects_invalid_updates(org, body):
    role_path = org.root / "roles" / "reviewer" / "role.yaml"
    before = role_path.read_bytes()
    with running(org) as client:
        assert client.post("/roles/reviewer/routing", body)[0] == 400
    assert role_path.read_bytes() == before
    assert audit(org) == []


def test_role_routing_reports_validation_errors_from_staged_copy(org, tmp_path):
    other_role = org.root / "roles" / "orchestrator" / "role.yaml"
    other_role.write_text("broken", encoding="utf-8")
    role_path = org.root / "roles" / "reviewer" / "role.yaml"
    registry_path = org.root / "roles" / "registry.yaml"
    before = role_path.read_bytes(), registry_path.read_bytes()
    with running(org) as client:
        status, body, raw = client.post("/roles/reviewer/routing", {"model_tier": "high"})
        assert status == 422
        assert any(line.startswith("roles/orchestrator/role.yaml") for line in body["details"])
        assert str(tmp_path).encode() not in raw and b"org-role-" not in raw
    assert (role_path.read_bytes(), registry_path.read_bytes()) == before
    assert audit(org) == []


def test_role_routing_rolls_back_when_registry_write_fails(org, monkeypatch):
    from agent_org.api.actions import atomic_write

    role_path = org.root / "roles" / "reviewer" / "role.yaml"
    registry_path = org.root / "roles" / "registry.yaml"
    before = role_path.read_bytes(), registry_path.read_bytes()

    def fail_registry(path, text):
        if path == registry_path:
            raise OSError("simulated registry write failure")
        atomic_write(path, text)

    monkeypatch.setattr("agent_org.api.actions.atomic_write", fail_registry)
    with running(org) as client:
        assert client.post("/roles/reviewer/routing", {"model_tier": "low"})[0] == 500
    assert (role_path.read_bytes(), registry_path.read_bytes()) == before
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


def test_chat_without_mcp_registers_project_from_outbox(org, tmp_path):
    root = org.root
    role_path = root / "roles" / "orchestrator" / "role.yaml"
    role_path.write_text(
        role_path.read_text(encoding="utf-8").replace("  allow: []", "  allow: [register_project]"),
        encoding="utf-8",
    )
    (root / "roles" / "orchestrator" / "soul.md").write_text("Plan tasks.", encoding="utf-8")
    (root / "runner" / "providers.yaml").write_text(
        "tiers: [low, medium, high]\nproviders:\n  codex:\n"
        "    tiers: {medium: {model: requested-model}}\n",
        encoding="utf-8",
    )
    target = tmp_path / "home-prism"
    target.mkdir()
    git(target, "init", "-b", "main")
    git(target, "-c", "user.name=Tests", "-c", "user.email=test@example.org",
        "commit", "--allow-empty", "-m", "initial")

    class Agent(FakeAdapter):
        provider = "codex"
        capabilities = (FakeAdapter.capabilities - {Capability.MCP_STDIO}) | {Capability.AUTH_STATUS}

        def version(self, *, config_dir=None):
            return "codex 1.2.3"

        def run_headless(self, request, *, tools=None):
            assert not request.mcp_cmd
            outbox = request.cwd / ".org-outbox"
            outbox.mkdir()
            (outbox / "project.json").write_text(json.dumps(
                {"kind": "project", "project": {"id": "home-prism", "repo": str(target)}},
            ), encoding="utf-8")
            return RunResult(0, message="Registered.", session_id="s1", usage=Usage(1, 2, 3))

    registry = AdapterRegistry()
    for provider in PROVIDERS:
        registry.register(provider, lambda: FakeAdapter([]))
    registry.register("codex", lambda: Agent([]))
    with running(org, registry) as client:
        status, body, _ = client.post("/chat", {"text": "register home-prism"})
        assert status == 202
        events = client.events(body["turn"])
        assert events[-1] == ("done", {"status": "ok"})
        reply = client.get("/chat")[1]["messages"][-1]
        assert reply["text"] == "Registered.\n\n系統處理結果：\n- 已登記專案 home-prism。"
        assert [project["id"] for project in client.get("/projects")[1]] == ["home-prism"]


def test_role_routing_accepts_cli_specific_effort(org):
    with running(org) as client:
        status, body, _ = client.post(
            "/roles/reviewer/routing", {"models": {"codex": {"model": "gpt-6.2-sol", "effort": "xhigh"}}},
        )
    assert status == 200
    assert body["routing"]["models"] == {"codex": {"model": "gpt-6.2-sol", "effort": "xhigh"}}
