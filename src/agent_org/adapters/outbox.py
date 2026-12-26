"""Read validated messages from the per-workdir file channel."""

import json
from pathlib import Path
from typing import Any, cast

from jsonschema import Draft202012Validator

OUTBOX_DIRECTORY = ".org-outbox"
OUTBOX_INSTRUCTIONS = """## Outbox file channel
Board MCP tools are not loaded in this session. This file channel replaces them,
so never ask the user to do something because a tool is missing: write the file.
Write each message as one UTF-8 JSON file in .org-outbox/ under the working
directory. Use a unique name, write a temporary file first, and rename it to
*.json after completing it. Use only the kinds whose tool your role allows:
- submit_result: {"kind":"result","outcome":"done","summary":"...","artifacts":["relative/path"]}
  If you could not finish, use "outcome":"blocked" and say why in "blocked_reason".
  Work reported as done is reviewed and merged.
- write_task_card: {"kind":"card","card":{...}} with a complete Agent Org task card.
  Leave out "id", because the board numbers cards. Give one only so that another card
  in the same reply can name it in "related_cards".
- propose_role: {"kind":"role","spec":{"role":{...},"soul":"..."}}
  role.title is a job title in the language of the user, such as 帳務專員, not a task name.
- register_project: {"kind":"project","project":{"id":"...","repo":"<absolute path>"}}
  with optional "setup", "test" and "lint" commands.
- create_schedule (orchestrator with permission to open cards): {"kind":"schedule",
  "schedule":{"card":{...},"timezone":"Asia/Taipei","start_date":"YYYY-MM-DD","time":"19:00"}}
  Omit weekdays for one execution. For weekly execution set "weekdays":[1,3,5] (Monday=1),
  and optionally "end_date":"YYYY-MM-DD". The card must name a registered project and
  an active execution role. The runner reports the resulting schedule and next time.
The runner applies them after your reply, in the order projects, roles, schedules, cards,
results, so a card may target a project registered in the same reply. The
runner reports each outcome to the user.
"""

_SCHEMAS = {
    "result": {
        "type": "object",
        "additionalProperties": False,
        "required": ["kind", "summary"],
        "properties": {
            "kind": {"const": "result"},
            "outcome": {"enum": ["done", "blocked"]},
            "summary": {"type": "string", "minLength": 1},
            "blocked_reason": {"type": "string"},
            "artifacts": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
            },
        },
    },
    "card": {
        "type": "object",
        "additionalProperties": False,
        "required": ["kind", "card"],
        "properties": {"kind": {"const": "card"}, "card": {"type": "object"}},
    },
    "role": {
        "type": "object",
        "additionalProperties": False,
        "required": ["kind", "spec"],
        "properties": {"kind": {"const": "role"}, "spec": {"type": "object"}},
    },
    "project": {
        "type": "object",
        "additionalProperties": False,
        "required": ["kind", "project"],
        "properties": {"kind": {"const": "project"}, "project": {"type": "object"}},
    },
    "schedule": {
        "type": "object",
        "additionalProperties": False,
        "required": ["kind", "schedule"],
        "properties": {
            "kind": {"const": "schedule"},
            "schedule": {"type": "object"},
        },
    },
}
_validators = {kind: Draft202012Validator(schema) for kind, schema in _SCHEMAS.items()}


def _validate(message: Any) -> None:
    kind = message.get("kind") if isinstance(message, dict) else None
    if kind not in _validators:
        raise ValueError('"kind" must be one of: ' + ", ".join(sorted(_validators)))
    # Validating against the matching schema names the offending field, unlike a oneOf.
    error = next(iter(_validators[kind].iter_errors(message)), None)
    if error is not None:
        raise ValueError(error.message.split("\n")[0][:300])


def read_outbox(
    workdir: Path, rejected: list[str] | None = None
) -> list[tuple[Path, dict[str, Any]]]:
    """Return submissions in filename order.

    An invalid file fails the read, or is described in rejected when that is given.
    The board validates the cards themselves.
    """
    root = workdir.resolve()
    directory = root / OUTBOX_DIRECTORY
    if directory.resolve() != directory:
        raise ValueError(f"Outbox must be a real directory: {directory}")
    if directory.exists() and not directory.is_dir():
        raise ValueError(f"Expected an outbox directory: {directory}")
    messages = []
    for path in sorted(directory.glob("*.json")):
        try:
            if path.is_symlink() or path.resolve() != path or not path.is_file():
                raise ValueError("Expected a regular file")
            # PowerShell 5.1 writes a byte order mark with "-Encoding utf8".
            message = json.loads(path.read_text(encoding="utf-8-sig"))
            _validate(message)
            for artifact in message.get("artifacts", []):
                relative = Path(artifact)
                if relative.anchor or not (root / relative).resolve().is_relative_to(root):
                    raise ValueError("Artifact paths must stay inside the working directory")
        except (OSError, ValueError, RecursionError) as error:
            if rejected is None:
                raise ValueError(f"Invalid outbox file {path.name}: {error}") from error
            rejected.append(f"檔案 {path.name} 的格式不對，沒有處理：{error}")
            continue
        messages.append((path, cast(dict[str, Any], message)))
    return messages
