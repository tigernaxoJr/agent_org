"""Shared read-only views for the CLI, MCP and future UI."""

import sqlite3
from contextlib import closing
from pathlib import Path
from time import time
from typing import Any, cast

from agent_org.board import Board, Card, State
from agent_org.config import read_yaml
from agent_org.validation import validate_role

STATES: tuple[State, ...] = ("queued", "claimed", "in_review", "done", "blocked")


def get_card(store: Board, card_id: str) -> Card | None:
    return store.get(card_id)


def list_cards(store: Board, state: State | None = None) -> list[Card]:
    return store.list(state=state)


def active_runs(store: Board, *, now: float | None = None) -> list[dict[str, Any]]:
    now = time() if now is None else now
    return [
        {
            **{
                key: row[key]
                for key in (
                    "card_id",
                    "run_id",
                    "state",
                    "role_id",
                    "provider",
                    "model",
                )
            },
            "elapsed_seconds": max(0.0, now - row["claimed_at"]),
        }
        for row in store.active_runs()
    ]


def board(store: Board) -> dict[str, Any]:
    groups: dict[State, list[Card]] = {state: [] for state in STATES}
    for card in list_cards(store):
        groups[card["state"]].append(card)
    return {
        "cards": groups,
        "counts": {state: len(cards) for state, cards in groups.items()},
        "active_runs": active_runs(store),
        "stopped": store.is_stopped(),
    }


def card_history(store: Board, card_id: str) -> dict[str, Any]:
    return {"transitions": store.history(card_id), "runs": store.runs_for_card(card_id)}


def roles(root: Path) -> list[dict[str, Any]]:
    registry = read_yaml(root / "roles" / "registry.yaml")
    if not isinstance(registry, dict) or not isinstance(registry.get("roles"), list):
        raise TypeError("Role registry must contain a roles list")
    return cast(list[dict[str, Any]], registry["roles"])


def role_package(root: Path, role_id: str) -> tuple[Path, dict[str, Any]]:
    entry = next((entry for entry in roles(root) if entry["id"] == role_id), None)
    if entry is None:
        raise ValueError(f"Unknown role: {role_id}")
    roles_root = (root / "roles").resolve()
    path = (root / entry["path"] / "role.yaml").resolve()
    if not path.is_relative_to(roles_root):
        raise ValueError(f"Role package is outside roles/: {role_id}")
    definition = read_yaml(path)
    validate_role(definition)
    role = cast(dict[str, Any], definition)
    if (
        role["id"] != role_id
        or role["status"] != "active"
        or entry["status"] != "active"
    ):
        raise ValueError(
            f"Role is not active or does not match the registry: {role_id}"
        )
    return path.parent, role


def capacity_summary(runtime_root: Path) -> str:
    state_db = runtime_root / "state.db"
    if not state_db.is_file():
        return "unknown"
    with closing(
        sqlite3.connect(f"{state_db.resolve().as_uri()}?mode=ro", uri=True)
    ) as db:
        if (
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'provider_status'"
            ).fetchone()
            is None
        ):
            return "unknown"
        rows = db.execute(
            """
            SELECT provider, state, COUNT(*) FROM provider_status
            GROUP BY provider, state ORDER BY provider, state
            """
        )
        return (
            ", ".join(f"{provider} {state}={count}" for provider, state, count in rows)
            or "unknown"
        )
