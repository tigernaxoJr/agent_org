"""Role-scoped stdio tools for Agent Org."""

import sys
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from agent_org import api
from agent_org.board import Board, Card, State
from agent_org.runner.prompt import load_skills
from agent_org.validation import validate_lesson


def mcp_command(
    root: Path, config: Path, role_id: str, run_id: str, card_id: str | None = None
) -> tuple[str, ...]:
    command = (
        sys.executable,
        "-m",
        "agent_org",
        "mcp",
        "--root",
        str(root.resolve()),
        "--config",
        str(config.resolve()),
        "--role",
        role_id,
        "--run-id",
        run_id,
    )
    return command if card_id is None else (*command, "--card", card_id)


def create_server(
    store: Board, root: Path, role_id: str, run_id: str, card_id: str | None = None
) -> FastMCP:
    _, role = api.role_package(root, role_id)
    allowed = set(role["tools"]["allow"]) - set(role["tools"]["deny"])
    if card_id is not None:
        card = api.get_card(store, card_id)
        if card is None or card["role_id"] != role_id or card["run_id"] != run_id:
            raise PermissionError("Card is not assigned to this role and run")
    server = FastMCP("agent-org-board")

    def write_task_card(card: Card) -> Card:
        """Create a queued task or role request from structured card content."""
        return store.create_card(card)

    def get_card(card_id: str) -> Card | None:
        """Get the current state of a card."""
        return api.get_card(store, card_id)

    def list_cards(state: State | None = None) -> list[Card]:
        """List cards, optionally filtered by their current state."""
        return api.list_cards(store, state)

    def submit_result(
        outcome: Literal["done", "blocked"],
        summary: str,
        checks: list[dict[str, str]] | None = None,
        criteria: list[dict[str, str]] | None = None,
        artifacts: list[str] | None = None,
        blocked_reason: str = "",
        lesson: dict[str, Any] | None = None,
    ) -> dict[str, bool]:
        """Record the assigned run's self-assessment for Runner review."""
        if card_id is None:
            raise PermissionError("A task run is required")
        if not summary.strip() or (outcome == "blocked" and not blocked_reason.strip()):
            raise ValueError(
                "A summary and, for blocked results, a reason are required"
            )
        if lesson is not None:
            validate_lesson(lesson)
            if lesson["source_card"] != card_id:
                raise ValueError("lesson.source_card must match the assigned card")
        store.submit_result(
            card_id,
            run_id,
            {
                "outcome": outcome,
                "summary": summary,
                "checks": checks or [],
                "criteria": criteria or [],
                "artifacts": artifacts or [],
                "blocked_reason": blocked_reason,
                "lesson": lesson,
            },
        )
        return {"submitted": True}

    def get_skill(name: str) -> str:
        """Load a skill by its catalog name, and record the version used."""
        skill = skills.get(name)
        if skill is None:
            raise PermissionError(f"Skill is outside the role's allow list: {name}")
        store.record_skill(role_id, run_id, skill.log_entry(), card_id=card_id)
        return skill.text

    def get_capacity() -> str:
        """Read a one-line summary of recorded provider capacity."""
        return api.capacity_summary(store.path.parent, root=root)

    skills = load_skills(root, role) if "get_skill" in allowed else {}
    for tool in (
        write_task_card,
        get_card,
        list_cards,
        submit_result,
        get_skill,
        get_capacity,
    ):
        if tool.__name__ in allowed and (
            tool is not submit_result or card_id is not None
        ):
            server.add_tool(tool)
    return server
