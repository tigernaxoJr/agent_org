"""Validate schedule targets against the project's and role's current settings."""

from pathlib import Path
from typing import Any

from agent_org import api
from agent_org.config import load_effective_projects
from agent_org.library import Library
from agent_org.schedules import schedule_template


def prepare_schedule(
    root: Path, config: Path, body: dict[str, Any], *, project: str | None = None,
) -> dict[str, Any]:
    if project is not None and isinstance(body.get("card"), dict) and not body["card"].get("project"):
        body = {**body, "card": {**body["card"], "project": project}}
    template = schedule_template(body)
    card = template["card"]
    if project is not None and card["project"] != project:
        raise ValueError("排程須屬於目前這個專案。")
    if card["project"] not in load_effective_projects(root, config):
        raise ValueError("找不到排程指定的專案。")
    if not any(role["id"] == card["role_id"] and role["status"] == "active" for role in api.roles(root)):
        raise ValueError("請選擇已啟用的執行職位。")
    if tool := template.get("tool"):
        item = Library(root, config).get(tool["id"])
        if item is None or not any(version["spec"].get("tool") for version in item["versions"]):
            raise ValueError("找不到排程指定的工具。")
    return template
