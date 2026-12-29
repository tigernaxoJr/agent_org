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
from jsonschema import ValidationError

from agent_org import api
from agent_org.runner.prompt import load_skills
from agent_org.runner.worktree import card_lock, safe_component
from agent_org.settings import roles_dirs
from agent_org.validation import validate_role

LOG = logging.getLogger(__name__)
ROLE_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")


@contextmanager
def role_registry_lock(runtime_root: Path) -> Iterator[bool]:
    with card_lock(runtime_root / "role-admin", "registry") as acquired:
        yield acquired


def replace_file(source: str | Path, target: Path) -> None:
    # Windows refuses to replace a file while another process reads it, which takes a moment.
    for _ in range(25):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            sleep(0.02)
    os.replace(source, target)


def atomic_write(path: Path, content: str | bytes) -> None:
    handle, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as file:
            file.write(content.encode("utf-8") if isinstance(content, str) else content)
        replace_file(temp, path)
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


def changed_version(entry: dict[str, Any], own: Path) -> str:
    """The version of a role after a change. The first change of the program's version 7 is 7.1.

    The number of the program stays in front, so its own next version never has the same
    number, and `shipped_version` can tell that a newer one has arrived.
    """
    return next_version(entry["version"]) if entry["path"].parent == own else f"{entry['version']}.1"


def role_error(role_id: str, error: ValidationError) -> str:
    return f"roles/{role_id}/role.yaml {error.json_path}: {error.message}"


def publish(
    files: dict[str, str], folder: Path, source: Path | None, runtime_root: Path, version: str,
    *, who: str, action: str,
) -> None:
    """Write files of a role into the person's own folder, or leave everything as it was.

    Pass role.yaml last: a run that starts in between must not pair the new version with the
    old text, and a folder without role.yaml is not a role yet.
    """
    first = source != folder  # Until now the role came from the program, or did not exist.
    created = not folder.exists()
    previous = {} if first else {
        name: (folder / name).read_bytes().decode("utf-8") if (folder / name).exists() else None for name in files
    }
    try:
        if first:
            (folder / "role.yaml").unlink(missing_ok=True)  # An old copy that nobody changed.
            folder.mkdir(parents=True, exist_ok=True)
        if first and source:
            shutil.copytree(
                source, folder, ignore=shutil.ignore_patterns("role.yaml"),
                copy_function=shutil.copyfile, dirs_exist_ok=True,
            )
        for name, text in files.items():
            atomic_write(folder / name, text)
        append_audit(runtime_root, who, action, f"role:{folder.name}", version=version)
    except BaseException:
        if created:
            shutil.rmtree(folder, ignore_errors=True)
        elif first:
            (folder / "role.yaml").unlink(missing_ok=True)
        for name, old in previous.items():
            if old is None:
                (folder / name).unlink(missing_ok=True)
            else:
                atomic_write(folder / name, old)
        raise


def propose_role(
    spec: dict[str, Any], *, root: Path, runtime_root: Path, who: str, config_path: Path | None = None,
) -> dict[str, Any]:
    """Propose a draft from a role.yaml mapping and a Markdown soul string."""
    if who != "orchestrator":
        raise PermissionError("Only orchestrator can propose roles")
    try:
        return _propose(spec, root.resolve(), runtime_root, config_path)
    except (OSError, TypeError, ValueError, yaml.YAMLError) as error:
        return {"ok": False, "errors": [str(error)]}


def _propose(
    spec: dict[str, Any], root: Path, runtime_root: Path, config_path: Path | None,
) -> dict[str, Any]:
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
    own, _ = roles_dirs(root, config_path)
    folder = own / role_id
    with role_registry_lock(runtime_root) as acquired:
        if not acquired:
            raise ValueError("The role registry is busy. Retry the proposal.")
        for path in (folder, folder / "role.yaml", folder / "soul.md"):
            if path.is_symlink() or path.resolve() != path:
                raise ValueError("Role proposals require files at their canonical roles/ paths")
        entry = next((entry for entry in api.roles(root, config_path) if entry["id"] == role_id), None)
        if entry and entry["status"] != "draft":
            raise ValueError("Only a draft can be updated")
        if entry is None and folder.exists():
            raise ValueError(f"The folder {folder} already exists without a role.yaml")
        version = changed_version(entry, own) if entry else "1"
        role = {**role, "version": version, "status": "draft"}
        role.setdefault("skills", [])
        try:
            validate_role(role)
        except ValidationError as error:
            return {"ok": False, "errors": [role_error(role_id, error)]}
        load_skills(root, role, config_path)
        publish(
            {"soul.md": soul, "role.yaml": yaml.safe_dump(role, allow_unicode=True, sort_keys=False)},
            folder, entry["path"] if entry else None, runtime_root, version, who="orchestrator", action="propose_role",
        )
    return {"ok": True, "role": role_id, "status": "draft", "version": version}
