import json
import os
import re
import shutil
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from agent_org import api
from agent_org.api import requests
from agent_org.api.actions import ActionError, Actions
from agent_org.board import Board, RunLog
from agent_org.config import read_yaml
from agent_org.mcp_server import create_server
from agent_org.roles_admin import atomic_write, propose_role, role_registry_lock
from agent_org.settings import role_revision
from agent_org.validation import validate_files

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def org(tmp_path):
    root = tmp_path / "org"
    shutil.copytree(ROOT / "roles", root / "roles")
    shutil.copytree(ROOT / "org-skills", root / "org-skills")
    return root, Board(tmp_path / "runtime" / "board.db")


@pytest.fixture
def spec():
    role = read_yaml(ROOT / "roles/orchestrator/role.yaml")
    role.update(id="billing-review", title="帳務審查", tools={"allow": ["propose_role"], "deny": []})
    role["skills"] = [{"path": "org-skills/verification-gate"}]
    return {"role": role, "soul": "審查請款紀錄，回報驗收結果。\n"}


def propose(org, spec, *, who="orchestrator"):
    root, store = org
    return propose_role(spec, root=root, runtime_root=store.path.parent, who=who)


def snapshot(root):
    return {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}


def test_mcp_proposes_draft_and_ui_can_approve(org, spec):
    root, store = org
    server = create_server(store, root, "orchestrator", "chat")
    tools = server.tools
    assert "propose_role" in tools
    turn, run_id = store.begin_chat("human:somebody", "每月審帳單")
    assert "next" in server.call("propose_role", {"spec": spec})
    store.finish_chat("human:somebody", turn, run_id, "ok", "等你核准", RunLog(exit_code=0), None)
    other = store.begin_chat("human:somebody", "別的事")[0]
    directory = root / "runner" / "roles" / "billing-review"
    draft = read_yaml(directory / "role.yaml")
    assert draft["status"] == "draft"
    assert draft["version"] == "1"
    assert draft["skills"] == spec["role"]["skills"]
    assert (directory / "soul.md").read_text(encoding="utf-8") == spec["soul"]
    assert validate_files(root, []) == []
    audit_path = store.path.parent / "audit.jsonl"
    row = json.loads(audit_path.read_text(encoding="utf-8"))
    assert {key: row[key] for key in ("who", "action", "target", "detail")} == {
        "who": "orchestrator", "action": "propose_role",
        "target": "role:billing-review", "detail": {"version": "1"},
    }
    said = []
    actions = Actions(store, root, chat=SimpleNamespace(
        lane="human:somebody", send=lambda text, request: said.append((text, request)),
    ))
    assert actions.audit()[0]["who"] == "orchestrator"

    def job():
        rows = requests.listing(store, awaiting=actions.open_talk())["requests"]
        return next(((row["status"], row.get("awaits_role"), row["title"]) for row in rows if row["id"] == f"c{turn}"), None)

    assert job() == ("running", True, "每月審帳單")
    server.call("propose_role", {"spec": spec})  # Another request changes the draft, so it waits as well.
    approved = actions.approve_role("billing-review")
    assert job() is None
    store.queue_chat("human:somebody", "核准了", request=f"c{turn}")
    assert job() == ("running", None, "每月審帳單")
    # The orchestrator proposed it for some work, so that work goes on, and not as a new request.
    assert (approved["status"], approved["continued"]) == ("active", True)
    assert "billing-review" in said[0][0] and [name for _, name in said] == [f"c{turn}", f"c{other}"]
    assert validate_files(root, []) == []


def test_resubmit_draft_increments_version(org, spec):
    root, _ = org
    assert propose(org, spec)["version"] == "1"
    spec["role"]["version"] = "999"
    spec["soul"] += "逐項檢查驗收。\n"
    assert propose(org, spec)["version"] == "2"
    path = root / "runner" / "roles" / spec["role"]["id"]
    assert (path / "soul.md").read_text(encoding="utf-8") == spec["soul"]
    assert read_yaml(path / "role.yaml")["status"] == "draft"
    assert validate_files(root, []) == []


def test_failed_validation_does_not_write_any_role_files(org, spec):
    root, store = org
    before = snapshot(root)
    spec["role"]["routing"]["preferred_cli"] = "invalid"
    result = propose(org, spec)
    assert not result["ok"]
    assert any("preferred_cli" in error for error in result["errors"])
    assert snapshot(root) == before
    assert not (root / "runner" / "roles" / "billing-review").exists()
    assert not (store.path.parent / "audit.jsonl").exists()


def test_cannot_overwrite_active_role(org, spec):
    root, store = org
    assert propose(org, spec)["ok"]
    Actions(store, root).approve_role("billing-review")
    before = snapshot(root)
    assert not propose(org, spec)["ok"]
    assert snapshot(root) == before


@pytest.mark.parametrize("role_id", ["../other", "Uppercase", "other_role", "nul"])
def test_rejects_unsafe_role_id(org, spec, role_id):
    root, _ = org
    before = snapshot(root)
    spec["role"]["id"] = role_id
    assert not propose(org, spec)["ok"]
    assert snapshot(root) == before


def test_non_orchestrator_cannot_call_propose_role_even_if_allowed(org, spec):
    root, store = org
    assert propose(org, spec)["ok"]
    Actions(store, root).approve_role("billing-review")
    server = create_server(store, root, "billing-review", "run")
    assert "propose_role" not in server.tools
    with pytest.raises((PermissionError, ValueError), match="Unknown tool"):
        server.call("propose_role", {"spec": spec})
    with pytest.raises(PermissionError):
        propose(org, spec, who="billing-review")


def test_orchestrator_needs_allowlist_permission(org):
    root, store = org
    path = root / "roles/orchestrator/role.yaml"
    role = read_yaml(path)
    role["tools"]["deny"].append("propose_role")
    path.write_text(yaml.safe_dump(role), encoding="utf-8")
    server = create_server(store, root, "orchestrator", "chat")
    assert "propose_role" not in server.tools


def test_approval_and_proposals_contend_for_same_lock(org, spec):
    root, store = org
    assert propose(org, spec)["ok"]
    before = snapshot(root)
    with role_registry_lock(store.path.parent) as acquired:
        assert acquired
        assert "busy" in propose(org, spec)["errors"][0]
        with pytest.raises(ActionError, match="職位總表正在更新"):
            Actions(store, root).approve_role("billing-review")
    assert snapshot(root) == before


def test_publish_rolls_back_when_audit_fails(org, spec, monkeypatch):
    root, _ = org
    before = snapshot(root)

    def fail(*args, **kwargs):
        raise OSError("audit unavailable")

    monkeypatch.setattr("agent_org.roles_admin.append_audit", fail)
    assert not propose(org, spec)["ok"]
    assert snapshot(root) == before
    assert not (root / "runner/roles/billing-review").exists()


def test_atomic_write_waits_for_a_reader(tmp_path, monkeypatch):
    target, attempts, replace = tmp_path / "projects.yaml", [], os.replace
    target.write_text("old", encoding="utf-8")

    def busy(source, destination):
        attempts.append(source)
        if len(attempts) < 3:
            raise PermissionError(5, "Access is denied")
        replace(source, destination)

    monkeypatch.setattr("agent_org.roles_admin.sleep", lambda seconds: None)
    monkeypatch.setattr("agent_org.roles_admin.os.replace", busy)
    atomic_write(target, "new")
    assert target.read_text(encoding="utf-8") == "new"

    def locked(source, destination):
        raise PermissionError(5, "Access is denied")

    monkeypatch.setattr("agent_org.roles_admin.os.replace", locked)
    with pytest.raises(PermissionError):
        atomic_write(target, "newer")
    assert [path.name for path in tmp_path.iterdir()] == ["projects.yaml"]


def ship(root, version, soul):
    """Install another version of the orchestrator that comes with the program."""
    folder = root / "roles" / "orchestrator"
    text = (folder / "role.yaml").read_text(encoding="utf-8")
    (folder / "role.yaml").write_text(re.sub(r"(?m)^version:.*$", f'version: "{version}"', text), encoding="utf-8")
    (folder / "soul.md").write_text(soul, encoding="utf-8")


def in_use(root):
    document = api.role_document(root, "orchestrator")
    return document["version"], document["soul"], document["shipped_version"]


def test_an_edited_role_of_the_program_survives_updates_and_can_be_given_up(org):
    root, store = org
    ship(root, "7", "shipped 7\n")
    before = snapshot(root)
    actions = Actions(store, root)
    for text in ("mine\n", "mine too\n"):
        revision = api.role_document(root, "orchestrator")["revision"]
        saved = actions.edit_role("orchestrator", {"soul": text, "revision": revision})
    assert saved["version"] == "7.2"
    assert in_use(root) == ("7.2", "mine too\n", None)
    assert before.items() <= snapshot(root).items()  # Nothing that belongs to the program changed.
    with pytest.raises(ActionError, match="沒有附新的版本"):
        actions.restore_role("orchestrator")
    ship(root, "8", "shipped 8\n")
    assert in_use(root) == ("7.2", "mine too\n", "8")
    assert actions.restore_role("orchestrator")["version"] == "8"
    assert in_use(root) == ("8", "shipped 8\n", None)
    own = root / "runner" / "roles" / "orchestrator"
    assert (own / "soul.md").read_text(encoding="utf-8") == "mine too\n"


def test_an_unchanged_copy_of_an_older_version_does_not_hide_the_program(org, monkeypatch):
    """Earlier versions copied roles/ into ORG_DATA_DIR once, so the copy stayed as old as the installation."""
    root, _ = org
    ship(root, "6", "shipped 6\n")
    data = root / "data"
    monkeypatch.setenv("ORG_DATA_DIR", str(data))
    shutil.copytree(root / "roles", data / "roles")
    copy = data / "roles" / "orchestrator"
    known = role_revision(*((copy / name).read_text(encoding="utf-8") for name in ("role.yaml", "soul.md")))
    monkeypatch.setattr("agent_org.settings._COPIED", (known[:16],))
    ship(root, "8", "shipped 8\n")
    assert in_use(root) == ("8", "shipped 8\n", None)
    # The same copy after a change in the UI of that version: the text of the person stays.
    (copy / "soul.md").write_text("mine\n", encoding="utf-8")
    assert in_use(root) == ("6", "mine\n", "8")


def test_roles_that_an_older_version_wrote_into_the_program_are_found_once(org, spec):
    root, store = org
    assert propose(org, spec)["ok"]
    (root / "runner" / "roles" / "billing-review").rename(root / "roles" / "billing-review")
    old = snapshot(root)
    assert [(row["id"], row["status"]) for row in api.roles(root)] == [
        ("orchestrator", "active"), ("billing-review", "draft"),
    ]
    assert Actions(store, root).approve_role("billing-review")["ok"]
    assert [(row["id"], row["status"], row["version"]) for row in api.roles(root)] == [
        ("orchestrator", "active", "7"), ("billing-review", "active", "1.1"),
    ]
    assert api.role_document(root, "billing-review")["soul"] == spec["soul"]
    assert old.items() <= snapshot(root).items()


def test_the_old_registry_stays_as_released():
    """Nothing reads it, but older installations changed theirs, and git only pulls over a file that is the same."""
    text = (ROOT / "roles" / "registry.yaml").read_text(encoding="utf-8")
    assert sha256(text.encode()).hexdigest() == "08f5f9c76819fed5b45b6933c0091753c748e2454d7a4d40e0fcd6c2845243c4"
