import json

import pytest
import yaml
from jsonschema import ValidationError

from agent_org.cli import main
from agent_org.validation import validate_card, validate_role


@pytest.fixture
def role_files(tmp_path):
    role_dir = tmp_path / "roles" / "backend-dev"
    role_dir.mkdir(parents=True)
    role = {
        "id": "backend-dev",
        "version": "0.1.0",
        "status": "active",
        "title": "Backend Developer",
        "capabilities": ["billing"],
        "routing": {
            "model_tier": "medium",
            "allowed_cli": ["codex", "claude"],
            "preferred_cli": "codex",
            "fallback_cli": "claude",
            "timeout_seconds": 600,
        },
        "tools": {"allow": [], "deny": ["write_roles"]},
        "context_budget": {"max_input_files": 20},
        "session": {
            "reuse": "task",
            "max_idle_seconds": 3000,
            "auto_compact_tokens": 150000,
            "rotate_after_compactions": 2,
        },
        "skills": [{"path": "org-skills/git-workflow"}],
    }
    (role_dir / "role.yaml").write_text(yaml.safe_dump(role), encoding="utf-8")
    return role, role_dir


def test_validate_cli_checks_real_files(tmp_path, role_files, card, capsys):
    card_path = tmp_path / "card.json"
    card_path.write_text(json.dumps(card), encoding="utf-8")
    args = ["validate", "--root", str(tmp_path), str(card_path)]
    assert main(args) == 0
    assert "Validation passed" in capsys.readouterr().out

    _, role_dir = role_files
    role_dir.rename(role_dir.with_name("incorrect-name"))
    card_path.write_text(
        json.dumps({**card, "model_tier": "incorrect"}), encoding="utf-8"
    )
    assert main(args) == 1
    errors = capsys.readouterr().err
    assert "id 'backend-dev' does not match the name of its folder" in errors
    assert "card.json $.model_tier" in errors


def test_validate_cli_requires_roles(tmp_path, capsys):
    assert main(["validate", "--root", str(tmp_path)]) == 1
    assert "--root" in capsys.readouterr().err


def test_validate_cli_checks_what_the_service_uses(tmp_path, role_files, monkeypatch, capsys):
    """The data directory comes from .env, like for every other command."""
    role, role_dir = role_files
    data = tmp_path / "data"
    monkeypatch.setenv("ORG_DATA_DIR", "")
    monkeypatch.delenv("ORG_DATA_DIR")
    (tmp_path / ".env").write_text(f"ORG_DATA_DIR={data.as_posix()}\n", encoding="utf-8")
    own = data / "roles" / "backend-dev"
    own.mkdir(parents=True)
    (own / "role.yaml").write_text(yaml.safe_dump({**role, "title": "Mine", "version": "0.0.1"}), encoding="utf-8")
    assert main(["validate", "--root", str(tmp_path)]) == 0
    assert "backend-dev：程式附了新的第 0.1.0 版" in capsys.readouterr().out
    (own / "role.yaml").write_text("id: broken\n", encoding="utf-8")
    assert main(["validate", "--root", str(tmp_path)]) == 1
    assert str(own) in capsys.readouterr().err
    assert (role_dir / "role.yaml").is_file()


@pytest.mark.parametrize(
    "updates",
    [
        {"model_tier": "large"},
        {"provider_pref": ["invalid"]},
        {"retry_count": -1},
        {"outcome": "queued"},
        {"scope": {"paths": "src/**"}},
        {"context": {"related_cards": [], "lessons": [{"id": "L-1"}]}},
        {"state": "done"},
    ],
)
def test_task_schema_rejects_invalid_values(card, updates):
    with pytest.raises(ValidationError):
        validate_card({**card, **updates})


def test_role_requires_valid_routing(role_files):
    role, _ = role_files
    validate_role(role)
    role["routing"]["fallback_cli"] = "agy"
    with pytest.raises(ValidationError, match="allowed_cli"):
        validate_role(role)
    role["routing"]["fallback_cli"] = "claude"
    role["skills"][0]["preload"] = "yes"
    with pytest.raises(ValidationError, match="boolean"):
        validate_role(role)
