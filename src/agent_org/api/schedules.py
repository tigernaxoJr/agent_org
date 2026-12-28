"""Validate the targets of tasks and schedules against the project's and role's current settings."""

from pathlib import Path
from typing import Any

from agent_org import api
from agent_org.config import load_effective_projects
from agent_org.library import Library
from agent_org.schedules import NOT_AN_EXECUTOR, schedule_template


def check_target(root: Path, config: Path, card: dict[str, Any]) -> None:
    """Refuse a card that nobody could work on. Every way to create one should come through here."""
    projects = load_effective_projects(root, config)
    if card["project"] not in projects:
        raise ValueError(f"沒有這個專案。已登記：{'、'.join(projects) or '無，請先登記專案'}。")
    if card.get("kind", "task") == "task" and card["role_id"] == "orchestrator":
        raise ValueError(NOT_AN_EXECUTOR)
    active = [role["id"] for role in api.roles(root, config) if role.get("status") == "active"]
    if card["role_id"] not in active:
        usable = "、".join(role for role in active if role != "orchestrator")
        raise ValueError(f"請選擇已啟用的執行職位。可用：{usable or '無'}。")


def prepare_schedule(
    root: Path, config: Path, body: dict[str, Any], *, project: str | None = None,
) -> dict[str, Any]:
    if project is not None and isinstance(body.get("card"), dict) and not body["card"].get("project"):
        body = {**body, "card": {**body["card"], "project": project}}
    template = schedule_template(body)
    card = template["card"]
    if project is not None and card["project"] != project:
        raise ValueError("排程須屬於目前這個專案。")
    check_target(root, config, card)
    if tool := template.get("tool"):
        item = Library(root, config).get(tool["id"])
        if item is None or not any(version["spec"].get("tool") for version in item["versions"]):
            raise ValueError("找不到排程指定的工具。")
    return template
