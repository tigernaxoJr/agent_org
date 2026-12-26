"""Validate and publish orchestrator role proposals."""

import json
import logging
import os
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import sleep, time
from typing import Any

import yaml

from agent_org.runner.prompt import load_skills
from agent_org.runner.worktree import card_lock, safe_component
from agent_org.settings import roles_dir
from agent_org.validation import validate_files

LOG = logging.getLogger(__name__)
ROLE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")


@contextmanager
def role_registry_lock(runtime_root: Path) -> Iterator[bool]:
    with card_lock(runtime_root / "role-admin", "registry") as acquired:
        yield acquired


def _replace(source: str, target: Path) -> None:
    # Windows refuses to replace a file while another process reads it, which takes a moment.
    for _ in range(25):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            sleep(0.02)
    os.replace(source, target)


def atomic_write(path: Path, text: str) -> None:
    handle, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as file:
            file.write(text)
        _replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def append_audit(
    runtime_root: Path, who: str, action: str, target: str, **detail: object,
) -> None:
    entry: dict[str, object] = {"time": time(), "who": who, "action": action, "target": target}
    if detail:
        entry["detail"] = detail
    try:
        with (runtime_root / "audit.jsonl").open("a", encoding="utf-8") as file:
            file.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as error:
        # The write itself is done; reporting a failure would make the caller repeat it.
        LOG.warning("Could not record %s %s in audit.jsonl: %s", action, target, error)


def next_version(previous: str) -> str:
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)*", previous):
        raise ValueError("Existing role version must be numeric or dot-separated numbers")
    prefix, separator, last = previous.rpartition(".")
    return f"{prefix}{separator}{int(last) + 1}"


def registry_text(original: str, registry: dict[str, Any], index: int | None) -> str:
    """Preserve existing block entries and comments outside the updated entry."""
    document = yaml.compose(original)
    if isinstance(document, yaml.MappingNode) and not document.flow_style:
        entries = document.value[0][1]
        if isinstance(entries, yaml.SequenceNode) and not entries.flow_style and entries.value:
            lines = original.splitlines(keepends=True)
            entry = registry["roles"][-1 if index is None else index]
            indent = entries.start_mark.column
            block = yaml.safe_dump([entry], allow_unicode=True, sort_keys=False)
            rendered = "".join(" " * indent + line for line in block.splitlines(keepends=True))
            if index is None:
                return original.rstrip("\r\n") + "\n" + rendered
            node = entries.value[index]
            start = node.start_mark.line
            end = node.end_mark.line
            if end < len(lines) and lines[end][:node.end_mark.column].strip():
                end += 1
            # The parser includes trailing blank lines and comments in a block node.
            while end > start and (
                not lines[end - 1].strip() or lines[end - 1].lstrip().startswith("#")
            ):
                end -= 1
            return "".join(lines[:start]) + rendered + "".join(lines[end:])
    return yaml.safe_dump(registry, allow_unicode=True, sort_keys=False)


def publish(
    changes: dict[Path, str], runtime_root: Path, role_id: str, version: str,
    *, who: str = "orchestrator", action: str = "propose_role",
) -> None:
    previous = {
        path: path.read_bytes().decode("utf-8") if path.exists() else None for path in changes
    }
    directory = next(iter(changes)).parent
    created = not directory.exists()
    if created:
        directory.mkdir()
    written = []
    try:
        for path, text in changes.items():
            atomic_write(path, text)
            written.append(path)
        append_audit(runtime_root, who, action, f"role:{role_id}", version=version)
    except BaseException:
        for path in reversed(written):
            old = previous[path]
            if old is None:
                path.unlink()
            else:
                atomic_write(path, old)
        if created:
            directory.rmdir()
        raise


def propose_role(
    spec: dict[str, Any], *, root: Path, runtime_root: Path, who: str,
) -> dict[str, Any]:
    """Propose a draft from a role.yaml mapping and a Markdown soul string."""
    if who != "orchestrator":
        raise PermissionError("Only orchestrator can propose roles")
    try:
        return _propose(spec, root.resolve(), runtime_root)
    except (OSError, TypeError, ValueError, yaml.YAMLError) as error:
        return {"ok": False, "errors": [str(error)]}


def _propose(spec: dict[str, Any], root: Path, runtime_root: Path) -> dict[str, Any]:
    role = spec.get("role")
    soul = spec.get("soul")
    if spec.keys() != {"role", "soul"} or not isinstance(role, dict):
        raise ValueError("Provide a role mapping and a soul string")
    if not isinstance(soul, str) or not soul.strip():
        raise ValueError("soul must contain Markdown instructions")
    role_id = role.get("id")
    if not isinstance(role_id, str) or not ROLE_ID.fullmatch(role_id):
        raise ValueError("Role ID must start with a lowercase letter or digit and use a-z, 0-9 or -")
    safe_component(role_id)
    if role_id == "orchestrator":
        raise ValueError("orchestrator cannot propose changes to its own role")
    roles_root = roles_dir(root)
    package = roles_root / role_id
    definition_path = package / "role.yaml"
    soul_path = package / "soul.md"
    registry_path = roles_root / "registry.yaml"

    with role_registry_lock(runtime_root) as acquired:
        if not acquired:
            raise ValueError("The role registry is busy. Retry the proposal.")
        for path in (roles_root, package, definition_path, soul_path, registry_path):
            if path.is_symlink() or path.resolve() != path:
                raise ValueError("Role proposals require files at their canonical roles/ paths")
        errors = validate_files(roles_root.parent, [])
        if errors:
            return {"ok": False, "errors": errors}
        original = registry_path.read_text(encoding="utf-8")
        registry = yaml.safe_load(original)
        entries = registry["roles"]
        index = next((i for i, entry in enumerate(entries) if entry["id"] == role_id), None)
        version = "1"
        if index is not None:
            existing = entries[index]
            if existing["status"] != "draft" or existing["path"] != f"roles/{role_id}":
                raise ValueError("Only a draft at its canonical path can be updated")
            version = next_version(existing["version"])
        elif package.exists():
            raise ValueError("A role directory already exists without a matching registry entry")
        role = {**role, "version": version, "status": "draft"}
        role.setdefault("skills", [])
        definition = yaml.safe_dump(role, allow_unicode=True, sort_keys=False)
        with tempfile.TemporaryDirectory(prefix="org-propose-") as scratch:
            copy = Path(scratch)
            shutil.copytree(roles_root, copy / "roles")
            candidate = copy / "roles" / role_id
            candidate.mkdir(exist_ok=True)
            (candidate / "role.yaml").write_text(definition, encoding="utf-8")
            (candidate / "soul.md").write_text(soul, encoding="utf-8")
            routing = role.get("routing")
            routing = routing if isinstance(routing, dict) else {}
            entry = {
                "id": role_id, "title": role.get("title"), "version": version,
                "status": "draft", "path": f"roles/{role_id}", "capabilities": role.get("capabilities"),
                "model_tier": routing.get("model_tier"), "preferred_cli": routing.get("preferred_cli"),
            }
            if index is None:
                entries.append(entry)
            else:
                entries[index] = entry
            registry_update = registry_text(original, registry, index)
            (copy / "roles" / "registry.yaml").write_text(registry_update, encoding="utf-8")
            errors = validate_files(copy, [])
            if errors:
                return {"ok": False, "errors": [error.replace(str(copy) + os.sep, "") for error in errors]}
        load_skills(root, role)
        publish(
            {definition_path: definition, soul_path: soul, registry_path: registry_update},
            runtime_root, role_id, version,
        )
    return {"ok": True, "role": role_id, "status": "draft", "version": version}
