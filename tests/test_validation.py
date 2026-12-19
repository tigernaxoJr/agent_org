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
    entry = {
        key: role[key] for key in ("id", "version", "status", "title", "capabilities")
    }
    entry.update(path="roles/backend-dev", model_tier="medium", preferred_cli="codex")
    registry_path = role_dir.parent / "registry.yaml"
    registry_path.write_text(yaml.safe_dump({"roles": [entry]}), encoding="utf-8")
    (role_dir / "role.yaml").write_text(yaml.safe_dump(role), encoding="utf-8")
    return role, registry_path


def test_validate_cli_checks_real_files(tmp_path, role_files, card, capsys):
    card_path = tmp_path / "card.json"
    card_path.write_text(json.dumps(card), encoding="utf-8")
    args = ["validate", "--root", str(tmp_path), str(card_path)]
    assert main(args) == 0
    assert "Validation passed" in capsys.readouterr().out

    _, registry_path = role_files
    registry = yaml.safe_load(registry_path.read_text(encoding="utf-8"))
    registry["roles"][0]["path"] = "roles/incorrect-path"
    registry_path.write_text(yaml.safe_dump(registry), encoding="utf-8")
    card_path.write_text(
        json.dumps({**card, "model_tier": "incorrect"}), encoding="utf-8"
    )
    assert main(args) == 1
    errors = capsys.readouterr().err
    assert "path does not match role.yaml" in errors
    assert "card.json $.model_tier" in errors


def test_validate_cli_requires_registry(tmp_path, capsys):
    assert main(["validate", "--root", str(tmp_path)]) == 1
    assert "registry.yaml" in capsys.readouterr().err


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
