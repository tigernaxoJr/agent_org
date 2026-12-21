"""Role-scoped stdio tools for Agent Org."""

import logging
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

from agent_org import api
from agent_org.api.projects import register_project as save_project
from agent_org.board import Board, Card, State
from agent_org.index import Filters, Kind, KnowledgeIndex
from agent_org.roles_admin import propose_role as save_role_proposal
from agent_org.runner.prompt import load_skills
from agent_org.validation import validate_lesson

LOG = logging.getLogger(__name__)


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
    store: Board, root: Path, role_id: str, run_id: str, card_id: str | None = None,
    config_path: Path | None = None,
) -> FastMCP:
    _, role = api.role_package(root, role_id)
    allowed = set(role["tools"]["allow"]) - set(role["tools"]["deny"])
    project = None
    if card_id is not None:
        card = api.get_card(store, card_id)
        if card is None or card["role_id"] != role_id or card["run_id"] != run_id:
            raise PermissionError("Card is not assigned to this role and run")
        project = card["project"]
    server = FastMCP("agent-org-board")
    index = KnowledgeIndex(store.path.parent)

    def index_version() -> int | None:
        try:
            return index.version()
        except (OSError, sqlite3.Error):
            LOG.warning("Could not read the knowledge index version", exc_info=True)
            return None

    def audit(tool: str, query: str, ids: list[str], version: int | None) -> None:
        store.record_retrieval(
            role_id,
            run_id,
            {"tool": tool, "query": query, "ids": ids, "index_version": version},
            card_id=card_id,
        )

    def write_task_card(card: Card) -> Card:
        """Create a queued task or role request from structured card content."""
        return store.create_card(card, interactive_run=run_id if card_id is None else None)

    def propose_role(spec: dict[str, Any]) -> dict[str, Any]:
        """Submit a draft for human approval. Pass role.yaml fields in spec.role and Markdown in
        spec.soul. Include optional skill references in spec.role.skills.
        Status and version are assigned by the server.
        """
        return save_role_proposal(spec, root=root, runtime_root=store.path.parent, who=role_id)

    def register_project(
        id: str, repo: str, setup: str | None = None, test: str | None = None,
        lint: str | None = None,
    ) -> dict[str, Any]:
        """Register a local Git repository as a project so cards can target it.
        id: lowercase letters, digits and hyphens. repo: absolute path to the repository root.
        Leave setup, test and lint empty to detect them from the repository.
        """
        body: dict[str, Any] = {"id": id, "repo": repo}
        body.update({key: value for key, value in (("setup", setup), ("test", test), ("lint", lint)) if value})
        try:
            project = save_project(
                root, config_path or root / "runner" / "config.yaml", store.path.parent, body,
                who=role_id,
            )
        except FileExistsError:
            return {"ok": False, "error": "This project id already exists."}
        except (OSError, TypeError, ValueError) as error:
            return {"ok": False, "error": str(error)}
        return {"ok": True, "project": project}

    def get_card(id: str | None = None, *, card_id: str | None = None) -> Card | None:
        """Get a card and its transition history within the assigned project."""
        target = id or card_id
        if not target or (id and card_id and id != card_id):
            raise ValueError("Provide one card id")
        card = (
            api.get_card(store, target)
            if project is not None or role_id == "orchestrator"
            else None
        )
        if card is not None and project is not None and card["project"] != project:
            card = None
        result = (
            {**card, "history": store.history(target)} if card is not None else None
        )
        audit("get_card", target, [target] if card is not None else [], index_version())
        return result

    def list_cards(state: State | None = None) -> list[Card]:
        """List cards, optionally filtered by their current state."""
        return [
            card
            for card in api.list_cards(store, state)
            if project is None or card["project"] == project
        ]

    def search(
        tool: str, query: str, filters: Filters, kind: Kind, k: int
    ) -> list[dict[str, str]]:
        if project is None and (role_id != "orchestrator" or not filters.project):
            raise ValueError(
                "Search without an assigned card requires an orchestrator project"
            )
        if project is not None and filters.project not in (None, project):
            audit(tool, query, [], index_version())
            return []
        try:
            version, hits = index.search(
                query,
                replace(filters, project=project or filters.project),
                kind=kind,
                k=k,
            )
        except (OSError, sqlite3.Error):
            audit(tool, query, [], index_version())
            raise
        audit(tool, query, [hit["id"] for hit in hits], version)
        return hits

    def search_history(
        query: str, filters: Filters | None = None, k: int = 10
    ) -> list[dict[str, str]]:
        """Find historical cards and return only their IDs and one-line summaries."""
        return search("search_history", query, filters or Filters(), "card", k)

    def search_lessons(
        query: str,
        paths: list[str] | None = None,
        labels: list[str] | None = None,
        k: int = 10,
        project: str | None = None,
    ) -> list[dict[str, str]]:
        """Find lessons by text and optional scope. Supply a project when opening cards."""
        return search(
            "search_lessons",
            query,
            Filters(project=project, paths=paths, labels=labels),
            "lesson",
            k,
        )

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
        search_history,
        search_lessons,
        list_cards,
        submit_result,
        get_skill,
        get_capacity,
    ):
        if tool.__name__ in allowed and (
            tool is not submit_result or card_id is not None
        ):
            server.add_tool(tool)
    if role_id == "orchestrator" and "propose_role" in allowed:
        server.add_tool(propose_role)
    if role_id == "orchestrator" and "register_project" in allowed:
        server.add_tool(register_project)
    return server
