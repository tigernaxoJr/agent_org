"""The orchestrator can register projects and propose roles without MCP or manual steps."""

import json
import shutil
from pathlib import Path

import pytest
import yaml

from agent_org import api
from agent_org.adapters.outbox import OUTBOX_INSTRUCTIONS
from agent_org.board import Board
from agent_org.cli import main
from agent_org.config import load_effective_projects, read_yaml
from agent_org.mcp_server import create_server, mcp_command
from agent_org.mcp_stdio import ToolServer
from agent_org.runner.outbox import ingest
from agent_org.runner.worktree import git
from agent_org.validation import validate_card, validate_role

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def org(tmp_path):
    root = tmp_path / "org"
    shutil.copytree(ROOT / "roles", root / "roles")
    shutil.copytree(ROOT / "org-skills", root / "org-skills")
    (root / "runner").mkdir()
    (root / "runner" / "projects.yaml").write_text("# keep\nprojects: []\n", encoding="utf-8")
    return root, Board(tmp_path / "runtime" / "board.db")


@pytest.fixture
def repo(tmp_path):
    target = tmp_path / "home-prism"
    target.mkdir()
    git(target, "init", "-b", "main")
    git(target, "-c", "user.name=Tests", "-c", "user.email=test@example.org",
        "commit", "--allow-empty", "-m", "initial")
    return target


def role_spec(role_id):
    role = read_yaml(ROOT / "roles/orchestrator/role.yaml")
    role.update(id=role_id, title="架構師", tools={"allow": ["read_repo"], "deny": []})
    role["skills"] = []
    return {"role": role, "soul": "設計架構並拆解工作。\n"}


def staff(root, role_id, *projects):
    """Give the organisation somebody who can work, and projects to work in."""
    role = {**role_spec(role_id)["role"], "version": "1", "status": "active"}
    (root / "roles" / role_id).mkdir()
    (root / "roles" / role_id / "role.yaml").write_text(yaml.safe_dump(role), encoding="utf-8")
    registry = read_yaml(root / "roles" / "registry.yaml")
    registry["roles"].append({
        **{key: role[key] for key in ("id", "title", "version", "status", "capabilities")},
        **{key: role["routing"][key] for key in ("model_tier", "preferred_cli")}, "path": f"roles/{role_id}",
    })
    (root / "roles" / "registry.yaml").write_text(yaml.safe_dump(registry), encoding="utf-8")
    (root / "runner" / "projects.yaml").write_text(yaml.safe_dump({"projects": [
        {"id": name, "repo": f"../{name}", "default_branch": "main"} for name in projects
    ]}), encoding="utf-8")


def audit_rows(store):
    path = store.path.parent / "audit.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_orchestrator_registers_project_over_mcp(org, repo):
    root, store = org
    server = create_server(store, root, "orchestrator", "chat")
    assert "register_project" in server.tools
    server.call("register_project", {"id": "home-prism", "repo": str(repo)})
    projects = load_effective_projects(root, root / "runner" / "config.yaml")
    assert projects["home-prism"].repo == repo.resolve()
    assert (root / "runner" / "projects.yaml").read_text(encoding="utf-8") == "# keep\nprojects: []\n"
    row = audit_rows(store)[-1]
    assert (row["who"], row["action"], row["target"]) == (
        "orchestrator", "add_project", "project:home-prism",
    )
    again = server.call("register_project", {"id": "home-prism", "repo": str(repo)})
    assert again == {"ok": False, "error": "這個專案代號已被使用。"}


def test_mcp_command_keeps_the_same_board_when_client_filters_environment(org, tmp_path, monkeypatch, card):
    root, _ = org
    staff(root, card["role_id"], card["project"])
    data = tmp_path / "instance"
    workspace = tmp_path / "work"
    store = Board(data / "runtime" / "board.db")
    turn, run_id = store.begin_chat("human:test", "請開卡及提議職位")
    monkeypatch.setenv("ORG_DATA_DIR", str(data))
    monkeypatch.setenv("ORG_WORKSPACE_DIR", str(workspace))
    command = mcp_command(root, root / "runner" / "config.yaml", "orchestrator", run_id)
    monkeypatch.delenv("ORG_DATA_DIR")
    monkeypatch.delenv("ORG_WORKSPACE_DIR")
    monkeypatch.setattr("agent_org.config._temp_roots", set)

    def submit(server):
        assert server.call("propose_role", {"spec": role_spec("architect")})["ok"]
        server.call("write_task_card", {"card": card})

    monkeypatch.setattr(ToolServer, "serve", submit)
    assert main(command[3:]) == 0
    assert store.chat_cards(run_id)[0]["id"] == card["id"]
    assert store.chat_turn("human:test", turn)["status"] == "running"
    assert next(entry for entry in api.roles(root) if entry["id"] == "architect")["status"] == "draft"


def test_outbox_registers_project_proposes_roles_and_opens_cards(org, repo, card, tmp_path):
    root, store = org
    staff(root, card["role_id"])
    assert '"kind":"role"' in OUTBOX_INSTRUCTIONS and '"kind":"project"' in OUTBOX_INSTRUCTIONS
    workdir = tmp_path / "chat"
    outbox = workdir / ".org-outbox"
    outbox.mkdir(parents=True)
    messages = [
        {"kind": "card", "card": {**card, "project": "home-prism"}},
        {"kind": "project", "project": {"id": "home-prism", "repo": str(repo)}},
        {"kind": "role", "spec": role_spec("architect")},
        {"kind": "role", "spec": role_spec("device-engineer")},
        {"kind": "role", "spec": {"role": {"id": "Bad Id"}, "soul": "x"}},
    ]
    for index, message in enumerate(messages):
        (outbox / f"{index}.json").write_text(json.dumps(message, ensure_ascii=False), encoding="utf-8")
    run_id = store.start_interactive("orchestrator", "agy")
    _, role = api.role_package(root, "orchestrator")
    notes = ingest(store, workdir, tmp_path / "run", role, run_id, root=root)
    assert notes[0] == "已登記專案 home-prism。"
    assert notes[1:3] == [
        f"已建立職位草稿「{role_spec(name)['role']['title']}」，待核准。"
        for name in ("architect", "device-engineer")
    ]
    assert notes[3].startswith("職位草稿 Bad Id 未通過驗證")
    registry = {entry["id"]: entry for entry in read_yaml(root / "roles" / "registry.yaml")["roles"]}
    assert registry["architect"]["status"] == registry["device-engineer"]["status"] == "draft"
    assert store.get(card["id"])["project"] == "home-prism"
    assert not outbox.exists()


def test_outbox_examples_of_a_card_and_a_role_are_valid():
    decoder = json.JSONDecoder()
    text = OUTBOX_INSTRUCTIONS
    validate_card(decoder.raw_decode(text, text.index('{"title"'))[0] | {"id": "T-1"})
    validate_role(decoder.raw_decode(text, text.index('{"id":"billing-owner"'))[0] | {"version": "1", "status": "draft"})


def test_outbox_role_request_needs_the_tool(org, tmp_path):
    root, store = org
    workdir = tmp_path / "chat"
    (workdir / ".org-outbox").mkdir(parents=True)
    (workdir / ".org-outbox" / "a.json").write_text(
        json.dumps({"kind": "role", "spec": role_spec("architect")}), encoding="utf-8",
    )
    role = {"id": "worker", "tools": {"allow": ["write_task_card"], "deny": []}}
    with pytest.raises(PermissionError):
        ingest(store, workdir, tmp_path / "run", role, "run", "T-0001", root=root)
    # A conversation keeps its reply and learns what was refused.
    [note] = ingest(store, workdir, tmp_path / "run", role, "run", root=root)
    assert "a.json" in note and "role" in note


def test_outbox_applies_what_it_can_in_a_conversation(org, card, tmp_path):
    root, store = org
    staff(root, card["role_id"], card["project"])
    outbox = tmp_path / "chat" / ".org-outbox"
    outbox.mkdir(parents=True)
    store.create_card(card)
    second = {**card, "title": "second", "context": {"related_cards": [card["id"]], "lessons": []}}
    messages = [
        {"kind": "card", "card": card}, {"kind": "card", "card": {**second, "id": "T-next"}},
        {"kind": "card", "card": {"title": "沒寫完的卡"}},
        {"kind": "card", "card": {**card, "id": "T-lost", "title": "沒有這個人", "role_id": "nobody"}},
    ]
    for index, message in enumerate(messages):
        (outbox / f"{index}.json").write_text(json.dumps(message, ensure_ascii=False), encoding="utf-8")
    (outbox / "4.json").write_text("{", encoding="utf-8")
    run_id = store.start_interactive("orchestrator", "agy")
    _, role = api.role_package(root, "orchestrator")
    notes = ingest(store, tmp_path / "chat", tmp_path / "run", role, run_id, root=root)
    assert len(notes) == 3 and "4.json" in notes[0] and "沒寫完的卡" in notes[1]
    assert "沒有這個人" in notes[2] and card["role_id"] in notes[2]  # Names who could do it.
    [renumbered] = [row for row in store.list() if row["id"] not in (card["id"], "T-next")]
    assert store.get("T-next")["context"]["related_cards"] == [renumbered["id"]]


def test_only_the_orchestrator_takes_cards_back(org, card, tmp_path):
    root, store = org
    first = store.create_card(card)["id"]
    second = store.create_card({**card, "id": "T-second", "depends_on": [first]})["id"]
    server = create_server(store, root, "orchestrator", store.start_interactive("orchestrator", "codex"))
    assert server.call("cancel_card", {"id": second}) == {"ok": True, "cancelled": [second]}
    assert second in server.call("cancel_card", {"id": second})["error"]
    assert audit_rows(store)[-1]["action"] == "cancel_card"

    outbox = tmp_path / "chat" / ".org-outbox"
    messages = [{"kind": "cancel", "id": first}, {"kind": "cancel", "id": "T-0404"}]

    def ingest_as(role):
        outbox.mkdir(parents=True, exist_ok=True)
        for index, message in enumerate(messages):
            (outbox / f"{index}.json").write_text(json.dumps(message), encoding="utf-8")
        return ingest(store, tmp_path / "chat", tmp_path / role["id"], role, "run", root=root)

    ingest_as({"id": "worker", "tools": {"allow": ["write_task_card"], "deny": []}})
    assert store.get(first)["state"] == "queued"
    done, unknown = ingest_as(api.role_package(root, "orchestrator")[1])
    assert store.get(first)["state"] == "cancelled" and first in done and "T-0404" in unknown


def test_orchestrator_opens_numbered_cards_and_reads_the_board(org, card):
    root, store = org
    staff(root, card["role_id"], card["project"], "elsewhere")
    run_id = store.start_interactive("orchestrator", "codex")
    server = create_server(store, root, "orchestrator", run_id)

    def call(tool, **arguments):
        return server.call(tool, arguments)

    fields = {key: value for key, value in card.items() if key != "id"}
    call("write_task_card", card=fields)
    call("write_task_card", card={**fields, "project": "elsewhere"})
    assert [row["id"] for row in store.list()] == ["T-0001", "T-0002"]
    for wrong, message in (
        ({**card, "id": "T-0001"}, "T-0001 已經存在"),
        ({**card, "id": "付款-1"}, "ID 只能用"),
        ({**card, "title": ""}, "title"),
        ({**fields, "project": "unknown"}, "已登記：.*elsewhere"),
        ({**fields, "role_id": "nobody"}, "可用：backend-dev"),
        ({**fields, "role_id": "orchestrator"}, "執行長只安排工作"),
    ):
        with pytest.raises((PermissionError, ValueError), match=message) as error:
            call("write_task_card", card=wrong)
        assert len(str(error.value)) < 400  # Not the whole schema.

    store.block("T-0001", reason="缺少資料庫")
    listed = call("list_cards")
    assert listed["total"] == 2
    assert listed["cards"][0] == {
        "id": "T-0001", "title": card["title"], "state": "blocked", "project": card["project"],
        "role_id": card["role_id"], "reason": "缺少資料庫",
    }
    listed = call("list_cards", project="elsewhere", limit=1)
    assert listed["total"] == 1 and listed["cards"][0]["id"] == "T-0002"
    for limit in (0, 101):
        with pytest.raises((PermissionError, ValueError), match="limit"):
            call("list_cards", limit=limit)

    store.finish_interactive(run_id, 0)
    with pytest.raises((PermissionError, ValueError), match="active run"):
        call("write_task_card", card=fields)


def test_worker_reads_and_opens_cards_only_in_its_project(org, card):
    root, store = org
    store.create_card({**card, "role_id": "orchestrator"})
    store.create_card({**card, "id": "T-0200", "project": "elsewhere"})
    run_id = store.claim(card["id"], lease_seconds=60)["run_id"]
    server = create_server(store, root, "orchestrator", run_id, card["id"])

    def call(tool, **arguments):
        return server.call(tool, arguments)

    assert [row["id"] for row in call("list_cards")["cards"]] == [card["id"]]
    assert call("list_cards", project="elsewhere") == {"total": 0, "cards": []}
    with pytest.raises((PermissionError, ValueError), match=card["project"]):
        call("write_task_card", card={**card, "id": "T-0300", "project": "elsewhere"})
    assert store.get("T-0300") is None
