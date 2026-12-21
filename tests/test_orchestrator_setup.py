"""The orchestrator can register projects and propose roles without MCP or manual steps."""

import json
import shutil
from pathlib import Path

import anyio
import pytest

from agent_org import api
from agent_org.adapters.outbox import OUTBOX_INSTRUCTIONS
from agent_org.board import Board
from agent_org.config import load_projects, read_yaml
from agent_org.mcp_server import create_server
from agent_org.runner.outbox import ingest
from agent_org.runner.worktree import git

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


def audit_rows(store):
    path = store.path.parent / "audit.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_orchestrator_registers_project_over_mcp(org, repo):
    root, store = org
    server = create_server(store, root, "orchestrator", "chat")
    assert "register_project" in {tool.name for tool in anyio.run(server.list_tools)}
    anyio.run(server.call_tool, "register_project", {"id": "home-prism", "repo": str(repo)})
    projects = load_projects(root / "runner" / "projects.yaml")
    assert projects["home-prism"].repo == repo.resolve()
    assert (root / "runner" / "projects.yaml").read_text(encoding="utf-8").startswith("# keep")
    row = audit_rows(store)[-1]
    assert (row["who"], row["action"], row["target"]) == (
        "orchestrator", "add_project", "project:home-prism",
    )
    _, again = anyio.run(server.call_tool, "register_project", {"id": "home-prism", "repo": str(repo)})
    assert again == {"ok": False, "error": "This project id already exists."}


def test_outbox_registers_project_proposes_roles_and_opens_cards(org, repo, card, tmp_path):
    root, store = org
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
        "已建立職位草稿 architect v1，待核准。",
        "已建立職位草稿 device-engineer v1，待核准。",
    ]
    assert notes[3].startswith("職位草稿 Bad Id 未通過驗證")
    registry = {entry["id"]: entry for entry in read_yaml(root / "roles" / "registry.yaml")["roles"]}
    assert registry["architect"]["status"] == registry["device-engineer"]["status"] == "draft"
    assert store.get(card["id"])["project"] == "home-prism"
    assert not outbox.exists()


def test_outbox_role_request_needs_the_tool(org, tmp_path):
    root, store = org
    workdir = tmp_path / "chat"
    (workdir / ".org-outbox").mkdir(parents=True)
    (workdir / ".org-outbox" / "a.json").write_text(
        json.dumps({"kind": "role", "spec": role_spec("architect")}), encoding="utf-8",
    )
    role = {"id": "worker", "tools": {"allow": ["write_task_card"], "deny": []}}
    with pytest.raises(PermissionError):
        ingest(store, workdir, tmp_path / "run", role, "run", root=root)
