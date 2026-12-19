"""Import the file channel only for the current run and its allowed board tools."""

from pathlib import Path
from typing import Any

from agent_org.adapters.outbox import OUTBOX_DIRECTORY, read_outbox
from agent_org.board import Board, Card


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
) -> None:
    access = set(role["tools"]["allow"]) - set(role["tools"]["deny"])
    cards: list[Card] = []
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
        else:
            raise PermissionError(
                "Outbox message is outside the role's tool permissions"
            )
    archive(workdir, directory / "outbox")
    if cards or submission is not None:
        store.submit_outbox(run_id, cards, card_id=card_id, submission=submission)
