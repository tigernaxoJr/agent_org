"""Offline validation of task cards, role definitions, and the role registry."""

import json
from functools import cache
from pathlib import Path
from typing import Any, cast

from jsonschema import Draft202012Validator, ValidationError
from yaml import YAMLError

from agent_org.config import load_projects, read_yaml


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


_ROLE_FIELDS = ("id", "title", "capabilities", "version", "status")
_ROUTING_FIELDS = ("model_tier", "preferred_cli")


@cache
def _registry_validator() -> Draft202012Validator:
    role_schema = cast(dict[str, Any], _validator("role").schema)
    role_properties = role_schema["properties"]
    routing_properties = role_properties["routing"]["properties"]
    properties = {field: role_properties[field] for field in _ROLE_FIELDS}
    properties.update({field: routing_properties[field] for field in _ROUTING_FIELDS})
    properties["path"] = role_schema["$defs"]["text"]
    return Draft202012Validator(
        {
            "type": "object",
            "$defs": role_schema["$defs"],
            "required": ["roles"],
            "additionalProperties": False,
            "properties": {
                "roles": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": list(properties),
                        "properties": properties,
                        "additionalProperties": False,
                    },
                }
            },
        }
    )


def _validate_registry(
    registry: object, roles: dict[str, tuple[dict[str, Any], str]]
) -> None:
    _registry_validator().validate(registry)
    seen: set[str] = set()
    for entry in cast(dict[str, Any], registry)["roles"]:
        role_id = entry["id"]
        if role_id in seen:
            raise ValidationError(f"Duplicate registry id: {role_id}")
        seen.add(role_id)
        if role_id not in roles:
            raise ValidationError(f"No valid role.yaml for registry id: {role_id}")
        role, path = roles[role_id]
        expected = {field: role[field] for field in _ROLE_FIELDS}
        expected.update({field: role["routing"][field] for field in _ROUTING_FIELDS})
        expected["path"] = path
        for field, value in expected.items():
            if entry[field] != value:
                raise ValidationError(f"{role_id}: {field} does not match role.yaml")
    if missing := roles.keys() - seen:
        raise ValidationError(f"Missing registry entries: {', '.join(sorted(missing))}")


def _error(path: Path, error: Exception) -> str:
    if isinstance(error, ValidationError):
        return f"{path} {error.json_path}: {error.message}"
    return f"{path}: {error.strerror if isinstance(error, OSError) else error}"


def validate_files(
    root: Path, cards: list[Path], *, projects_path: Path | None = None
) -> list[str]:
    errors = []
    roles: dict[str, tuple[dict[str, Any], str]] = {}
    roles_dir = root / "roles"
    for path in sorted(roles_dir.rglob("role.yaml")):
        try:
            role = read_yaml(path)
            validate_role(role)
            definition = cast(dict[str, Any], role)
            role_id = definition["id"]
            if role_id in roles:
                raise ValidationError(f"Duplicate role id: {role_id}")
            roles[role_id] = (definition, path.parent.relative_to(root).as_posix())
        except (OSError, ValueError, YAMLError, ValidationError) as error:
            errors.append(_error(path, error))
    registry_path = roles_dir / "registry.yaml"
    try:
        _validate_registry(read_yaml(registry_path), roles)
    except (OSError, ValueError, YAMLError, ValidationError) as error:
        errors.append(_error(registry_path, error))
    for path in cards:
        try:
            validate_card(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, ValidationError) as error:
            errors.append(_error(path, error))
    path = projects_path or root / "runner" / "projects.yaml"
    if projects_path is not None or path.exists():
        try:
            load_projects(path)
        except (OSError, TypeError, ValueError, YAMLError) as error:
            errors.append(_error(path, error))
    return errors
