import os
import tempfile
from pathlib import Path

import pytest
import yaml

from agent_org.board import Board
from agent_org.config import load_config, load_projects, read_yaml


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
    sample = load_projects()
    assert sample["example"].repo == (Path.cwd().parent / "example-test-repo").resolve()
    assert sample["example"].default_branch == "main"
    assert sample["example"].test == "uv run pytest"
    assert sample["example"].lint == "uv run ruff check"
    assert sample["example"].setup == "uv sync"

    path = tmp_path / "projects.yaml"
    entry = {
        "id": "example",
        "repo": "./repo",
        "default_branch": "main",
        "test": "test",
        "lint": "lint",
    }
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
