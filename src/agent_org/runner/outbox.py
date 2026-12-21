"""Import the file channel only for the current run and its allowed board tools."""

from pathlib import Path
from typing import Any

from agent_org.adapters.outbox import OUTBOX_DIRECTORY, read_outbox
from agent_org.api.projects import register_project
from agent_org.board import Board, Card
from agent_org.roles_admin import propose_role


def archive(workdir: Path, destination: Path) -> None:
    path = workdir.resolve() / OUTBOX_DIRECTORY
    if (
        path.resolve() != path
        or path.is_symlink()
        or (path.exists() and not path.is_dir())
    ):
        raise ValueError("Outbox must be a real directory under the working directory")
    if path.exists():
        destination.parent.mkdir(parents=True, exist_ok=True)
        path.rename(destination)


def ingest(
    store: Board,
    workdir: Path,
    directory: Path,
    role: dict[str, Any],
    run_id: str,
    card_id: str | None = None,
    *,
    root: Path | None = None,
    config_path: Path | None = None,
) -> list[str]:
    """Apply the run's outbox and return one plain-text note per role or project request."""
    access = set(role["tools"]["allow"]) - set(role["tools"]["deny"])
    cards: list[Card] = []
    projects: list[dict[str, Any]] = []
    roles: list[dict[str, Any]] = []
    submission = None
    for _, message in read_outbox(workdir):
        if message["kind"] == "card" and "write_task_card" in access:
            cards.append(message["card"])
        elif message["kind"] == "result" and card_id and "submit_result" in access:
            if submission is not None or not message["summary"].strip():
                raise ValueError("The outbox must contain at most one nonempty result")
            submission = {
                "outcome": None,
                "summary": message["summary"],
                "artifacts": message.get("artifacts", []),
            }
        elif message["kind"] == "project" and root and "register_project" in access:
            projects.append(message["project"])
        elif message["kind"] == "role" and root and "propose_role" in access:
            roles.append(message["spec"])
        else:
            raise PermissionError(
                "Outbox message is outside the role's tool permissions"
            )
    archive(workdir, directory / "outbox")
    notes = []
    runtime = store.path.parent
    if root is not None:
        config = config_path or root / "runner" / "config.yaml"
        for body in projects:
            try:
                project = register_project(root, config, runtime, body, who=role["id"])
                notes.append(f"已登記專案 {project['id']}。")
            except FileExistsError:
                notes.append(f"專案 {body.get('id')} 已經登記過。")
            except (OSError, TypeError, ValueError) as error:
                notes.append(f"專案 {body.get('id')} 登記失敗：{error}")
        for spec in roles:
            outcome = propose_role(spec, root=root, runtime_root=runtime, who=role["id"])
            role_spec = spec.get("role") if isinstance(spec, dict) else None
            name = role_spec.get("id") if isinstance(role_spec, dict) else None
            if outcome.get("ok"):
                notes.append(f"已建立職位草稿 {outcome['role']} v{outcome['version']}，待核准。")
            else:
                notes.append(f"職位草稿 {name} 未通過驗證：{'; '.join(outcome.get('errors', []))[:500]}")
    if cards or submission is not None:
        store.submit_outbox(run_id, cards, card_id=card_id, submission=submission)
    return notes
