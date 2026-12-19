"""Read validated messages from the per-workdir file channel."""

import json
from pathlib import Path
from typing import Any, cast

from jsonschema import Draft202012Validator, ValidationError

from agent_org.validation import validate_card

OUTBOX_DIRECTORY = ".org-outbox"
OUTBOX_INSTRUCTIONS = """## Outbox file channel
Write each result or new task card as one UTF-8 JSON file in .org-outbox/ under
the working directory. Use a unique name, write a temporary file first, and
rename it to *.json after completing it. For results use
{"kind":"result","summary":"...","artifacts":["relative/path"]}.
For new cards use {"kind":"card","card":{...}} with a complete Agent Org task
card. The runner reads these as submissions for validation and acceptance.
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
}
_validators = {kind: Draft202012Validator(schema) for kind, schema in _SCHEMAS.items()}


def _validate(message: Any) -> None:
    kind = message.get("kind") if isinstance(message, dict) else None
    if kind not in _validators:
        raise ValueError('"kind" must be "result" or "card"')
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
