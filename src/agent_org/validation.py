"""Offline validation of task cards, role definitions and projects."""

import json
import sqlite3
from functools import cache
from pathlib import Path
from typing import Any, cast

from jsonschema import Draft202012Validator, ValidationError
from yaml import YAMLError

from agent_org.config import load_effective_projects, projects_file, read_yaml
from agent_org.settings import role_folders


@cache
def _validator(name: str) -> Draft202012Validator:
    package = Path(__file__).resolve().parent
    schemas = package / "schemas"
    if not schemas.is_dir():
        schemas = package.parents[1] / "schemas"
    schema = json.loads((schemas / f"{name}.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def validate_card(card: object) -> None:
    _validator("task").validate(card)


_RESULT_FIELDS = ("review_skipped", "retry_count", "rejections", "outcome", "lesson")


@cache
def tool_schemas() -> tuple[dict[str, Any], dict[str, Any]]:
    """The schemas of a new card and of a lesson, without references, for a tool description."""
    schema = cast(dict[str, Any], _validator("task").schema)

    def inline(value: Any) -> Any:
        if isinstance(value, list):
            return [inline(item) for item in value]
        if not isinstance(value, dict):
            return value
        if reference := value.get("$ref"):
            rest = {key: item for key, item in value.items() if key != "$ref"}
            return inline({**schema["$defs"][reference.rsplit("/", 1)[-1]], **rest})
        return {key: inline(item) for key, item in value.items()}

    properties = {key: inline(value) for key, value in schema["properties"].items() if key not in _RESULT_FIELDS}
    # Not every client accepts this pattern; the board checks the id anyway.
    del properties["id"]["pattern"]
    card = {
        "type": "object", "properties": properties, "required": schema["required"], "additionalProperties": False,
    }
    return card, inline(schema["$defs"]["lesson"])


def valid_card_id(card_id: object) -> bool:
    validator = _validator("task")
    schema = cast(dict[str, Any], validator.schema)
    return validator.evolve(schema=schema["properties"]["id"]).is_valid(card_id)


def card_error(error: ValidationError) -> str:
    """Name the field of a card that is wrong, for a person or a model to correct."""
    if list(error.absolute_path) == ["id"]:
        return "ID 只能用英文、數字、- 和 _，並以英文或數字開頭"
    field = error.json_path.removeprefix("$").removeprefix(".")
    return f"{field}：{error.message[:300]}" if field else error.message[:300]


def validate_lesson(lesson: object) -> None:
    validator = _validator("task")
    schema = cast(dict[str, Any], validator.schema)
    validator.evolve(schema=schema["$defs"]["lesson"]).validate(lesson)


def validate_role(role: object) -> None:
    _validator("role").validate(role)
    routing = cast(dict[str, Any], role)["routing"]
    for key in ("preferred_cli", "fallback_cli"):
        if routing[key] not in routing["allowed_cli"]:
            raise ValidationError(f"routing.{key} must appear in routing.allowed_cli")
    for cli in routing.get("models", {}):
        if cli not in routing["allowed_cli"]:
            raise ValidationError(f"routing.models.{cli} must appear in routing.allowed_cli")


def _error(path: Path, error: Exception) -> str:
    if isinstance(error, ValidationError):
        return f"{path} {error.json_path}: {error.message}"
    return f"{path}: {error.strerror if isinstance(error, OSError) else error}"


def validate_files(root: Path, cards: list[Path], *, config_path: Path | None = None) -> list[str]:
    """What is wrong with the roles and projects that the service uses, and with these cards."""
    config_path = config_path or root / "runner" / "config.yaml"
    errors = []
    folders = role_folders(root, config_path)
    if not folders:
        errors.append(f"{root / 'roles'} 裡沒有職位。請在 Agent Org 的資料夾裡執行，或用 --root 指定那個資料夾。")
    for role_id, folder in folders.items():
        path = folder / "role.yaml"
        try:
            role = read_yaml(path)
            validate_role(role)
            if (found := cast(dict[str, Any], role)["id"]) != role_id:
                raise ValidationError(f"id {found!r} does not match the name of its folder")
        except (OSError, ValueError, YAMLError, ValidationError) as error:
            errors.append(_error(path, error))
    for path in cards:
        try:
            validate_card(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, ValidationError) as error:
            errors.append(_error(path, error))
    try:
        load_effective_projects(root, config_path)
    except (OSError, TypeError, ValueError, YAMLError, sqlite3.Error) as error:
        errors.append(_error(projects_file(root, config_path), error))
    return errors
