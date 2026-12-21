"""Read validated messages from the per-workdir file channel."""

import json
from pathlib import Path
from typing import Any, cast

from jsonschema import Draft202012Validator, ValidationError

from agent_org.validation import validate_card

OUTBOX_DIRECTORY = ".org-outbox"
OUTBOX_INSTRUCTIONS = """## Outbox file channel
Board MCP tools are not loaded in this session. This file channel replaces them,
so never ask the user to do something because a tool is missing: write the file.
Write each message as one UTF-8 JSON file in .org-outbox/ under the working
directory. Use a unique name, write a temporary file first, and rename it to
*.json after completing it. Use only the kinds whose tool your role allows:
- submit_result: {"kind":"result","summary":"...","artifacts":["relative/path"]}
- write_task_card: {"kind":"card","card":{...}} with a complete Agent Org task card.
- propose_role: {"kind":"role","spec":{"role":{...},"soul":"..."}}
- register_project: {"kind":"project","project":{"id":"...","repo":"<absolute path>"}}
  with optional "setup", "test" and "lint" commands.
The runner applies them after your reply, in the order projects, roles, cards,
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
            "summary": {"type": "string", "minLength": 1},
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


def read_outbox(workdir: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Return submissions in filename order. Invalid files fail the read."""
    root = workdir.resolve()
    directory = root / OUTBOX_DIRECTORY
    if directory.resolve() != directory:
        raise ValueError(f"Outbox must be a real directory: {directory}")
    if directory.exists() and not directory.is_dir():
        raise ValueError(f"Expected an outbox directory: {directory}")
    messages = []
    for path in sorted(directory.glob("*.json")):
        if path.is_symlink() or path.resolve() != path or not path.is_file():
            raise ValueError(f"Expected a regular outbox file: {path}")
        try:
            message = json.loads(path.read_text(encoding="utf-8"))
            _validate(message)
            if message["kind"] == "card":
                validate_card(message["card"])
            for artifact in message.get("artifacts", []):
                relative = Path(artifact)
                if relative.anchor or not (root / relative).resolve().is_relative_to(root):
                    raise ValueError("Artifact paths must stay inside the working directory")
        except (ValueError, ValidationError) as error:
            raise ValueError(f"Invalid outbox file {path.name}: {error}") from error
        messages.append((path, cast(dict[str, Any], message)))
    return messages
