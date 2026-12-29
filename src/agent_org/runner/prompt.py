"""Deterministic role instructions and per-card prompt assembly."""

import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

import yaml

from agent_org.artifacts import ARTIFACTS_DIRECTORY, MAX_ARTIFACTS, MAX_RUN_BYTES, MIB
from agent_org.attachments import MAX_FILE_BYTES
from agent_org.board import Card
from agent_org.settings import role_folders


@dataclass(frozen=True)
class Skill:
    path: str
    name: str
    description: str
    text: str
    version: str
    preload: bool

    def log_entry(self) -> dict[str, str]:
        return {"name": self.name, "path": self.path, "version": self.version}


def _read_under(root: Path, path: Path) -> str:
    resolved = path.resolve()
    if not resolved.is_relative_to(root.resolve()):
        raise ValueError(f"File is outside the allowed directory: {path}")
    return resolved.read_text(encoding="utf-8")


def load_skills(root: Path, role: dict[str, Any], config_path: Path | None = None) -> dict[str, Skill]:
    skills: dict[str, Skill] = {}
    folders = {Path("roles", id): folder for id, folder in role_folders(root, config_path).items()}
    for entry in role["skills"]:
        path = Path(entry["path"])
        package = Path(*path.parts[:2])
        base = folders.get(package, root)
        text = _read_under(base, base / (path.relative_to(package) if package in folders else path) / "SKILL.md")
        opening, delimiter, body = text.partition("\n")
        header, closing, _ = body.partition("\n---\n")
        if opening != "---" or not delimiter or not closing:
            raise ValueError(f"Missing skill front matter: {path}")
        metadata = yaml.safe_load(header)
        if not isinstance(metadata, dict):
            raise TypeError(f"Invalid skill front matter: {path}")
        name, description = metadata.get("name"), metadata.get("description")
        if not isinstance(name, str) or not name or not isinstance(description, str):
            raise ValueError(f"Invalid skill name or description: {path}")
        if name in skills:
            raise ValueError(f"Duplicate skill name: {name}")
        skills[name] = Skill(
            path=path.as_posix(),
            name=name,
            description=" ".join(description.split()),
            text=text,
            version=str(
                metadata.get("version") or sha256(text.encode("utf-8")).hexdigest()
            ),
            preload=bool(entry.get("preload")),
        )
    return skills


def fixed_prefix(root: Path, role_dir: Path, skills: dict[str, Skill]) -> str:
    soul = _read_under(role_dir, role_dir / "soul.md")
    catalog = "\n".join(
        f"- {skill.name}: {skill.description}" for skill in skills.values()
    )
    sections = [soul.rstrip(), f"## Skill catalog\n\n{catalog or '(empty)'}"]
    sections.extend(
        f"## Preloaded skill {skill.name}\n\n{skill.text.rstrip()}"
        for skill in skills.values()
        if skill.preload
    )
    architecture = role_dir / "architecture.md"
    if architecture.is_file():
        map_text = _read_under(role_dir, architecture).rstrip()
    else:
        architecture = root / "doc" / "agent-org-bootstrap" / "agent-org-bootstrap.md"
        map_text = (
            _read_under(root, architecture).rstrip()
            if architecture.is_file()
            else "Use the board MCP tools to exchange task state and artifacts."
        )
    sections.append(f"## Architecture map\n\n{map_text}")
    return "\n\n".join(sections) + "\n"


# Without this, an executor whose sandbox protects .git reports finished work as blocked.
_FINISHING = """
## Finishing this card

Commit your work on the card branch, then call submit_result. Your reply alone is not
recorded as the result. A sandbox may refuse `git commit`, or not find the programs that run
the tests. Neither one blocks the card: leave the finished files in the working directory,
submit the outcome "done", and say in the summary which tests you could not run. After your
turn the Runner commits them and runs the project's checks outside the sandbox, so do not
report a refused commit. Submit "blocked" only if the work itself cannot be finished without
a person.
"""


_REPORTING = """
## Finishing this card

This card delivers a report. Nothing that you change in the project is kept, so do not try to
edit it. Use submit_result with the outcome "done" and put the complete answer in the summary,
because your reply alone is not recorded. Submit "blocked" only if the work itself cannot be
finished without a person.
"""

_DELIVERY = f"""
Put finished files for people to read or download in `{ARTIFACTS_DIRECTORY}/`. The Runner
picks them up automatically. Edit the project's own code and documents in their usual
locations. In `artifacts`, list only other finished deliverables. Leave out build output,
dependencies and caches. A delivery can contain up to {MAX_ARTIFACTS} files,
{MAX_FILE_BYTES // MIB} MiB each and {MAX_RUN_BYTES // MIB} MiB in total.
"""


def task_prompt(
    prefix: str,
    card: Card,
    target_context: str = "",
    *,
    human_note: str | None = None,
    report_only: bool = False,
    board: str = "",
    reply_artifacts: bool = False,
    commands: dict[str, str | list[str] | None] | None = None,
) -> str:
    """Keep the saved lesson summaries and related card IDs in the variable suffix."""
    body = json.dumps(card, ensure_ascii=False, indent=2, sort_keys=True)
    suffix = (_REPORTING if report_only else _FINISHING) + _DELIVERY
    if reply_artifacts:
        suffix += (
            '\nFor this read-only CLI, include files in the result message as '
            '`"artifact_files":[{"path":"report.md","text":"file contents"}]`. '
            'For binary files use `"base64"` in place of `"text"`. '
            f'The Runner writes them under `{ARTIFACTS_DIRECTORY}/` for you.\n'
        )
    if given := {name: command for name, command in (commands or {}).items() if command}:
        # The executor cannot see where the project registered them.
        suffix += "\n## Checks of this project\n\n" + "".join(
            f"- {name}: `{command if isinstance(command, str) else ' '.join(command)}`\n"
            for name, command in given.items()
        )
    suffix += f"\n## Task card (including context and rejections)\n\n{body}\n"
    if target_context:
        suffix += f"\n## Target repository instructions\n\n{target_context.rstrip()}\n"
    if board:
        suffix += f"\n{board.rstrip()}\n"
    if human_note:
        suffix += f"\n## 人工指示\n\n{human_note}\n"
    return prefix + suffix
