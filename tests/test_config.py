import os
import tempfile
from pathlib import Path

import pytest
import yaml

from agent_org.board import Board
from agent_org.config import (
    load_config,
    load_effective_projects,
    load_max_concurrency,
    load_projects,
    read_yaml,
)
from agent_org.settings import SettingsStore, settings_path


def _write_config(path, runtime_root, **limits):
    path.parent.mkdir(parents=True, exist_ok=True)
    settings = {
        "runtime_root": str(runtime_root),
        "limits": {
            "tokens_per_card": 100,
            "tokens_per_day": 1000,
            "max_concurrency": 2,
            **limits,
        },
    }
    path.write_text(yaml.safe_dump(settings), encoding="utf-8")


def test_runner_config_defaults_and_board_path(tmp_path, monkeypatch):
    path = tmp_path / "org" / "runner" / "config.yaml"
    runtime = tmp_path / "runtime"
    _write_config(path, "../../runtime")
    monkeypatch.setattr("agent_org.config._temp_roots", lambda: set())
    config = load_config(path)
    assert config.runtime_root == runtime
    assert config.board_path == runtime / "board.db"
    assert config.limits.max_retries == 3
    assert config.limits.max_concurrency == 2
    assert Board.from_config(config).path == config.board_path

    _write_config(path, "../runtime")
    with pytest.raises(ValueError, match="outside the org repo"):
        load_config(path)
    _write_config(path, "../../runtime", max_concurrency=0)
    with pytest.raises(ValueError, match="max_concurrency"):
        load_config(path)


@pytest.mark.parametrize("child", [".", "subdir"])
def test_runtime_root_in_temp_is_rejected(tmp_path, child):
    path = tmp_path / "config.yaml"
    _write_config(path, Path(tempfile.gettempdir()) / child)
    with pytest.raises(ValueError, match="temporary"):
        load_config(path)


def test_projects_load_placeholder_and_reject_duplicate(tmp_path):
    assert load_projects() == {}

    path = tmp_path / "projects.yaml"
    entry = {
        "id": "example",
        "repo": "./repo",
        "default_branch": "main",
        "setup": "uv sync",
        "test": "uv run pytest",
        "lint": "uv run ruff check",
    }
    path.write_text(yaml.safe_dump({"projects": [entry]}), encoding="utf-8")
    loaded = load_projects(path)
    assert loaded["example"].repo == (tmp_path / "repo").resolve()
    assert loaded["example"].default_branch == "main"
    assert loaded["example"].setup == "uv sync"
    assert loaded["example"].test == "uv run pytest"
    assert loaded["example"].lint == "uv run ruff check"

    path.write_text(yaml.safe_dump({"projects": [entry, entry]}), encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate project"):
        load_projects(path)


def test_yaml_is_parsed_again_only_after_a_change(tmp_path, monkeypatch):
    path = tmp_path / "roles.yaml"
    parsed = []
    load = yaml.load
    monkeypatch.setattr("agent_org.config.yaml.load", lambda *args, **options: parsed.append(1) or load(*args, **options))

    def write(text, age):
        path.write_text(text, encoding="utf-8")
        stamp = path.stat().st_mtime_ns - age * 10**9
        os.utime(path, ns=(stamp, stamp))

    write("roles: [1]", 60)
    first = read_yaml(path)
    first["roles"].append("changed by the caller")
    assert read_yaml(path) == {"roles": [1]} and len(parsed) == 1
    write("roles: [2]", 30)
    assert read_yaml(path) == {"roles": [2]}
    # A file that was just written may change again without a new time stamp.
    write("roles: [3]", 0)
    assert read_yaml(path) == {"roles": [3]}
    stamp = path.stat().st_mtime_ns
    path.write_text("roles: [4]", encoding="utf-8")
    os.utime(path, ns=(stamp, stamp))
    assert read_yaml(path) == {"roles": [4]}


def test_org_data_dir_uses_settings_db_without_modifying_yaml(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_org.config._temp_roots", lambda: set())
    data = tmp_path / "data"
    monkeypatch.setenv("ORG_DATA_DIR", str(data))
    root = tmp_path / "org"
    config_path = root / "runner" / "config.yaml"

    # Works even without config.yaml (for example a fresh Docker container with ORG_DATA_DIR).
    config = load_config(config_path)
    assert config.runtime_root == (data / "runtime").resolve()
    assert config.limits.max_concurrency == 2
    assert not settings_path(config_path).exists()

    store = SettingsStore.for_config(config_path)
    assert store.path == (data / "settings.db").resolve()
    other_runtime = (data / "other-runtime").resolve()
    store.set_setting("runtime_root", other_runtime.as_posix())
    store.set_setting("max_concurrency", 6)
    store.add_project({
        "id": "app",
        "repo": str((tmp_path / "app").resolve()),
        "default_branch": "main",
        "test": "pytest",
    })

    updated = load_config(config_path)
    assert updated.runtime_root == other_runtime
    assert updated.limits.max_concurrency == 6
    assert load_max_concurrency(config_path) == 6
    projects = load_effective_projects(root, config_path)
    assert projects["app"].repo == (tmp_path / "app").resolve()
    assert not config_path.exists()


def test_org_data_dir_seeds_and_persists_roles_outside_repo(tmp_path, monkeypatch):
    import shutil

    from agent_org import api
    from agent_org.api.actions import Actions
    from agent_org.roles_admin import propose_role
    from agent_org.runner.prompt import fixed_prefix, load_skills

    monkeypatch.setattr("agent_org.config._temp_roots", lambda: set())
    repo = Path(__file__).resolve().parents[1]
    org_root = tmp_path / "app"
    shutil.copytree(repo / "roles", org_root / "roles")
    shutil.copytree(repo / "org-skills", org_root / "org-skills")
    seed_registry = (org_root / "roles" / "registry.yaml").read_bytes()

    data = tmp_path / "data"
    monkeypatch.setenv("ORG_DATA_DIR", str(data))
    config = load_config(org_root / "runner" / "config.yaml")
    store = Board.from_config(config)

    # First access seeds <ORG_DATA_DIR>/roles from <app>/roles.
    assert [entry["id"] for entry in api.roles(org_root)] == ["orchestrator"]
    assert (data / "roles" / "registry.yaml").is_file()

    # Proposing and approving a role writes only under <ORG_DATA_DIR>/roles.
    role = dict(read_yaml(repo / "roles" / "orchestrator" / "role.yaml"))
    role.update(id="reviewer", title="Reviewer", tools={"allow": ["read_repo"], "deny": []})
    role["skills"] = []
    outcome = propose_role(
        {"role": role, "soul": "Review code carefully.\n"},
        root=org_root,
        runtime_root=config.runtime_root,
        who="orchestrator",
    )
    assert outcome["ok"] is True
    actions = Actions(store, org_root)
    assert actions.approve_role("reviewer")["status"] == "active"

    # Repo's roles/ stays untouched; active role loads and assembles prompts from <ORG_DATA_DIR>/roles.
    assert (org_root / "roles" / "registry.yaml").read_bytes() == seed_registry
    assert not (org_root / "roles" / "reviewer").exists()
    role_dir, active = api.role_package(org_root, "reviewer")
    assert role_dir == (data / "roles" / "reviewer").resolve()
    assert "Review code carefully." in fixed_prefix(org_root, role_dir, load_skills(org_root, active))
