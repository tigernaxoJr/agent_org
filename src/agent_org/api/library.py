"""The skills and tools of the org, for the person who oversees them."""

import logging
from pathlib import Path
from typing import Any

from jsonschema import ValidationError
from yaml import YAMLError

from agent_org import api
from agent_org.api.http import _public_text
from agent_org.board import Board
from agent_org.library import Library, permissions
from agent_org.runner.prompt import load_skills

LOG = logging.getLogger(__name__)
BUILT_IN = "org-skills"


def _built_in(root: Path, config_path: Path) -> list[dict[str, Any]]:
    """The skills that come with Agent Org. role.yaml says which roles use them."""
    used: dict[str, list[str]] = {}
    for entry in api.roles(root, config_path):
        try:
            for skill in api.role_definition(root, entry, config_path=config_path)[1]["skills"]:
                used.setdefault(Path(skill["path"]).as_posix(), []).append(entry["id"])
        except (OSError, TypeError, ValueError, ValidationError, YAMLError) as error:
            LOG.warning("Could not read the skills of role %s: %s", entry["id"], error)
    rows = []
    for file in sorted((root / BUILT_IN).glob("*/SKILL.md")):
        path = file.parent.relative_to(root).as_posix()
        try:
            [skill] = load_skills(root, {"skills": [{"path": path}]}).values()
        except (OSError, TypeError, ValueError, YAMLError) as error:
            LOG.warning("Could not read %s: %s", path, error)
            continue
        rows.append({
            "id": path, "title": skill.name, "description": skill.description, "path": BUILT_IN, "kind": "skill",
            "built_in": True, "roles": used.get(path, []), "asked": [], "schedules": [],
            "text": skill.text.partition("\n---\n")[2].strip(),
        })
    return rows


def _row(item: dict[str, Any], usage: dict[str, Any], schedules: list[dict[str, Any]]) -> dict[str, Any]:
    shown = item["current"] or item["versions"][0]
    spec = shown["spec"]
    used = {name for row in item["versions"] if not row["withdrawn"] for name in permissions(row["spec"])}
    return {
        **{key: item[key] for key in ("id", "role_id", "path", "requested_path", "paused", "asked")},
        "title": _public_text(spec["title"]), "description": _public_text(spec["description"]),
        "kind": "tool" if spec.get("tool") else "skill",
        "version": item["current"]["version"] if item["current"] else None,
        "newest": item["versions"][0]["version"], "updated_at": item["versions"][0]["created_at"],
        "can_withdraw": bool(item["current"]) and sum(not row["withdrawn"] for row in item["versions"]) > 1
        and item["current"]["version"] == next(row["version"] for row in item["versions"] if not row["withdrawn"]),
        "permissions": sorted(used), "denied": sorted(name for name in used if item["grants"].get(name) is False),
        "usage": usage.get(item["id"]),
        "schedules": [
            {"id": row["id"], "project": row["project"], "title": _public_text(row["card"]["title"], 120)}
            for row in schedules if (row.get("tool") or {}).get("id") == item["id"]
        ],
    }


def listing(store: Board, root: Path, config_path: Path) -> list[dict[str, Any]]:
    usage, schedules = store.schedules.tool_usage(), store.schedules.list()
    return [
        *(_row(item, usage, schedules) for item in Library(root, config_path).items()),
        *({key: value for key, value in row.items() if key != "text"} for row in _built_in(root, config_path)),
    ]


def detail(store: Board, root: Path, config_path: Path, id: str) -> dict[str, Any] | None:
    if id.startswith(f"{BUILT_IN}/"):
        return next((row for row in _built_in(root, config_path) if row["id"] == id), None)
    item = Library(root, config_path).get(id)
    if item is None:
        return None
    spec = (item["current"] or item["versions"][0])["spec"]
    return {
        **_row(item, store.schedules.tool_usage(), store.schedules.list()),
        "text": _public_text(spec["text"]), "code": _public_text((spec.get("tool") or {}).get("code")),
        "cases": len((spec.get("tool") or {}).get("cases", [])),
        "versions": [{key: row[key] for key in ("version", "who", "created_at", "withdrawn")} for row in item["versions"]],
        "runs": [{**row, "summary": _public_text(row["summary"])} for row in store.schedules.tool_history(id)],
    }
