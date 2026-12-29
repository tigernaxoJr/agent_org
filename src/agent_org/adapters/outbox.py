"""Read validated messages from the per-workdir file channel."""

import json
import re
from pathlib import Path
from typing import Any, cast

from jsonschema import Draft202012Validator

from agent_org.artifacts import MAX_ARTIFACTS, relative_path

OUTBOX_DIRECTORY = ".org-outbox"
_KINDS = """Use only the kinds whose tool your role allows:
- submit_result: {"kind":"result","outcome":"done","summary":"...","artifacts":["relative/path"]}
  Optional: "checks":[{"cmd":"...","result":"pass|fail","evidence":"..."}] and
  "criteria":[{"item":"...","result":"pass|fail","evidence":"..."}].
  If you could not finish, use "outcome":"blocked" and say why in "blocked_reason".
  Work reported as done is reviewed and merged.
- write_task_card: {"kind":"card","card":{...}}. A card has these fields:
  {"title":"...","description":"...","acceptance":["..."],"kind":"task","project":"...",
  "role_id":"...","model_tier":"low","scope":{"paths":[]},"labels":[],
  "context":{"related_cards":[],"lessons":[]}}
  Optional: "attachments":["a_..."] when passing uploaded files, "lane_id", or
  "depends_on":["T-0001"] with cards that must be done first. The card then starts after
  them and gets their reports and files.
  kind is task, role_request or human_action. Only a task is run; the others ask a person.
  Leave out "id", because the board numbers cards. Give one only so that a later card
  in the same reply can name it in "depends_on" or "related_cards".
- cancel_card: {"kind":"cancel","id":"T-0001"}. Also cancels the cards that wait for it.
- propose_role: {"kind":"role","spec":{"role":{...},"soul":"..."}}
  A role has these fields, and the soul is Markdown with duties, inputs, outputs and limits:
  {"id":"billing-owner","title":"帳務專員","capabilities":["billing"],
  "routing":{"model_tier":"medium","allowed_cli":["codex","claude"],"preferred_cli":"codex",
  "fallback_cli":"claude","timeout_seconds":1200},
  "tools":{"allow":["read_repo","list_cards","get_card","submit_result"],
  "deny":["destructive_shell","write_roles"]},"context_budget":{"max_input_files":20},
  "session":{"reuse":"task","max_idle_seconds":3000,"auto_compact_tokens":150000,
  "rotate_after_compactions":2},"skills":[]}
  Include "write_repo" and "run_tests" in tools.allow when the role edits code. If allowed_cli
  only has CLIs without a write sandbox (such as agy) and the role writes files, note that
  the user must enable allow_unscoped_writes (or set "allow_unscoped_writes":true in routing).
  Each item in "skills" must be an object {"path":"org-skills/...","preload":true}, or use [].
  role.title is a job title in the language of the user, such as 帳務專員, not a task name.
- register_project: {"kind":"project","project":{"id":"...","repo":"<absolute path>"}}
  with optional "setup", "test" and "lint" commands.
- create_schedule (orchestrator with permission to open cards): {"kind":"schedule",
  "schedule":{"card":{...},"timezone":"Asia/Taipei","start_date":"YYYY-MM-DD","time":"19:00"}}
  Omit weekdays for one execution. For weekly execution set "weekdays":[1,3,5] (Monday=1),
  and optionally "end_date":"YYYY-MM-DD". The card must name a registered project and
  an active execution role. The runner reports the resulting schedule and next time.
- propose_skill: {"kind":"skill","spec":{...}}. Only when the prompt explains the spec.
- assign_skill: {"kind":"skill_path","id":"...","path":"org"}. Leave out path to decline.
The runner applies them after your reply, in the order projects, roles, schedules, cancelled
cards, cards, results, so a card may target a project registered in the same reply. The
runner reports each outcome to the user.
"""
OUTBOX_INSTRUCTIONS = f"""## Outbox file channel
Board MCP tools are not loaded in this session. This file channel replaces them,
so never ask the user to do something because a tool is missing: write the file.
Write each message as one UTF-8 JSON file in .org-outbox/ under the working
directory. Use a unique name, write a temporary file first, and rename it to
*.json after completing it. {_KINDS}"""
REPLY_INSTRUCTIONS = f"""## Reply message channel
Board MCP tools are not loaded and this session is read-only. Do not write files or
an implementation plan, and do not ask for approval to do so. Messages in your final
reply replace the tools, so never ask the user to do something because a tool is
missing: send the message. Put each message in its own fenced block, exactly like this:

```org-outbox
{{"kind":"...", ...}}
```

Each block holds one JSON object. The runner removes the blocks from the reply before
the user sees it, so also say in plain text what you did. {_KINDS}"""
# An unclosed block runs to the end, so that it is reported as invalid instead of ignored.
_BLOCK = re.compile(r"^```org-outbox[ \t]*\n(.*?)(?:^```[ \t]*(?:\n|\Z)|\Z)", re.MULTILINE | re.DOTALL)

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
            "artifact_files": {
                "type": "array", "maxItems": MAX_ARTIFACTS,
                "items": {
                    "type": "object", "additionalProperties": False, "required": ["path"],
                    "oneOf": [{"required": ["text"]}, {"required": ["base64"]}],
                    "properties": {
                        "path": {"type": "string", "minLength": 1},
                        "text": {"type": "string"}, "base64": {"type": "string"},
                    },
                },
            },
            "checks": {
                "type": "array",
                "items": {"type": "object"},
            },
            "criteria": {
                "type": "array",
                "items": {"type": "object"},
            },
        },
    },
    "card": {
        "type": "object",
        "additionalProperties": False,
        "required": ["kind", "card"],
        "properties": {"kind": {"const": "card"}, "card": {"type": "object"}},
    },
    "cancel": {
        "type": "object",
        "additionalProperties": False,
        "required": ["kind", "id"],
        "properties": {"kind": {"const": "cancel"}, "id": {"type": "string"}},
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
    "skill": {
        "type": "object",
        "additionalProperties": False,
        "required": ["kind", "spec"],
        "properties": {"kind": {"const": "skill"}, "spec": {"type": "object"}},
    },
    "skill_path": {
        "type": "object",
        "additionalProperties": False,
        "required": ["kind", "id"],
        "properties": {
            "kind": {"const": "skill_path"}, "id": {"type": "string"}, "path": {"type": "string"},
        },
    },
}
_validators = {kind: Draft202012Validator(schema) for kind, schema in _SCHEMAS.items()}


def save_reply_messages(workdir: Path, reply: str) -> str:
    """Move the message blocks of a reply into the file channel and return the rest."""
    text = reply.replace("\r\n", "\n")
    blocks = _BLOCK.findall(text)
    if not blocks:
        return reply
    directory = workdir.resolve() / OUTBOX_DIRECTORY
    # A fresh directory: nothing that the session left there may be mixed in or followed.
    directory.mkdir()
    for index, block in enumerate(blocks):
        (directory / f"reply-{index:03}.json").write_text(block, encoding="utf-8")
    return _BLOCK.sub("", text).strip()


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
                if relative_path(artifact) is None:
                    raise ValueError("Artifact paths must stay inside the working directory")
        except (OSError, ValueError, RecursionError) as error:
            if rejected is None:
                raise ValueError(f"Invalid outbox file {path.name}: {error}") from error
            rejected.append(f"檔案 {path.name} 的格式不對，沒有處理：{error}")
            continue
        messages.append((path, cast(dict[str, Any], message)))
    return messages
