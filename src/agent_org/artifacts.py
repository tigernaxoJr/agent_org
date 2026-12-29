"""Saved deliveries, derived from submissions and the files in the runtime."""

from __future__ import annotations

import re
import stat
from collections.abc import Iterator
from logging import getLogger
from pathlib import Path, PurePosixPath
from typing import IO, TYPE_CHECKING, Any
from zipfile import ZIP_DEFLATED, ZipFile

from agent_org.settings import SettingsStore

if TYPE_CHECKING:
    from agent_org.board import Board

ARTIFACTS_DIRECTORY = ".org-artifacts"
MIB = 1024 * 1024
MAX_ARTIFACTS = 50
MAX_RUN_BYTES = 100 * MIB
MIN_QUOTA_BYTES = 100 * MIB
DEFAULT_QUOTA_BYTES = 5 * 1024 * MIB
QUOTA_SETTING = "artifact_quota_bytes"
QUOTA_HOLD = "artifact_quota"
QUOTA_REASON = "成果庫空間不足。刪除成果或提高容量上限後，任務會自動繼續。"
MAX_LIST_ITEMS = 2000
MAX_DELETE_ITEMS = 200
STORAGE_LOCK = "artifact-storage"
LOG = getLogger(__name__)
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
# Reject names that Windows would reinterpret, including NTFS alternate streams.
_RESERVED = re.compile(r"(?i:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])")


def relative_path(value: object) -> PurePosixPath | None:
    if not isinstance(value, str):
        return None
    value = value.replace("\\", "/")
    if re.search(r'[:<>"|?*\x00-\x1f\ud800-\udfff]', value):
        return None
    path = PurePosixPath(value)
    if not path.parts or path.is_absolute() or any(
        part.casefold() in ("..", ".git") or part.endswith((".", " "))
        or _RESERVED.fullmatch(part.partition(".")[0].rstrip()) for part in path.parts
    ):
        return None
    return path


def real_directory(path: Path) -> bool:
    return not (path.is_symlink() or path.is_junction()) and path.is_dir()


def regular_file(root: Path, relative: PurePosixPath) -> tuple[Path, int] | None:
    """Use lstat for the file and each directory below the trusted root."""
    try:
        target = root
        for part in relative.parts[:-1]:
            target /= part
            if not real_directory(target):
                return None
        target /= relative.name
        info = target.lstat()
        if stat.S_ISREG(info.st_mode):
            return target, info.st_size
    except OSError:
        pass
    return None


def run_directory(runtime: Path, run_id: str) -> Path:
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("Invalid artifact run ID")
    return runtime / "runs" / run_id / "artifacts"


def _saved_directory(runtime: Path, run_id: str) -> Path | None:
    root = run_directory(runtime, run_id)
    return root if all(real_directory(path) for path in (root.parent.parent, root.parent, root)) else None


def saved_files(runtime: Path, run: dict[str, Any]) -> Iterator[tuple[str, Path, int]]:
    values = (run.get("submission") or {}).get("artifacts") or []
    if not values:
        return
    if (root := _saved_directory(runtime, run["run_id"])) is None:
        return
    seen = set()
    for value in values:
        relative = relative_path(value)
        if relative is None or (root / relative) in seen:
            continue
        if found := regular_file(root, relative):
            target, size = found
            seen.add(target)
            yield value, target, size


def artifact_file(store: Board, run_id: str, value: str) -> Path | None:
    relative = relative_path(value)
    if not _RUN_ID.fullmatch(run_id) or relative is None:
        return None
    run = store.get_run(run_id)
    if run and value in ((run.get("submission") or {}).get("artifacts") or []):
        root = _saved_directory(store.path.parent, run_id)
        if root is not None and (found := regular_file(root, relative)):
            return found[0]
    return None


def result_paths(store: Board, run: dict[str, Any], *, waiting: bool) -> dict[str, list[str]]:
    existing: list[str] = []
    gone: list[str] = []
    if not waiting:
        existing = [path for path, _, _ in saved_files(store.path.parent, run)]
        sources = (run.get("submission") or {}).get("artifacts") or []
        gone = [path for path in sources if relative_path(path) is not None and path not in existing]
    return {"artifacts": existing, "artifacts_gone": gone}


def quota_bytes(settings: SettingsStore) -> int:
    value = settings.get_setting(QUOTA_SETTING)
    return value if type(value) is int and value >= MIN_QUOTA_BYTES else DEFAULT_QUOTA_BYTES


def used_bytes(store: Board, *, exclude_run: str | None = None) -> int:
    return sum(
        size for run in store.artifact_history() if run["run_id"] != exclude_run
        for _, _, size in saved_files(store.path.parent, run)
    )


def listing(store: Board, settings: SettingsStore, *, card: str | None = None) -> dict[str, Any]:
    versions: dict[str, int] = {}
    items = []
    total = count = 0
    for run in store.artifact_history():
        card_id = run["card_id"]
        version = versions[card_id] = versions.get(card_id, 0) + 1
        for path, _, size in saved_files(store.path.parent, run):
            total += size
            if card is not None and card_id != card:
                continue
            count += 1
            items.append({
                "run_id": run["run_id"], "path": path, "size": size,
                "card_id": card_id, "card_title": run["title"], "project": run["project"],
                "role_id": run["role_id"], "created_at": run["claimed_at"],
                "version": version, "needed": bool(run["needed"]), "state": run["state"],
            })
        # Only retain the newest candidates while counting all files and historical versions.
        if len(items) > 2 * MAX_LIST_ITEMS:
            items = items[-MAX_LIST_ITEMS:]
    items = items[-MAX_LIST_ITEMS:][::-1]
    for item in items:
        latest = item["version"] == versions[item["card_id"]]
        state = item.pop("state")
        item["status"] = (
            "cancelled" if state == "cancelled" else "superseded" if not latest
            else "accepted" if state == "done" else "pending"
        )
        item["needed"] &= latest
    return {
        "items": items, "total_bytes": total, "quota_bytes": quota_bytes(settings),
        "truncated": count > MAX_LIST_ITEMS,
    }


def delete_files(store: Board, files: list[tuple[str, str]]) -> dict[str, int]:
    removed = freed = 0
    for run_id, path in files:
        if (target := artifact_file(store, run_id, path)) is None:
            continue
        try:
            size = target.stat().st_size
            target.unlink()
        except FileNotFoundError:
            continue
        except OSError as error:
            LOG.warning("Could not delete artifact %s of run %s: %s", path, run_id, error)
            continue
        removed += 1
        freed += size
    return {"removed": removed, "freed_bytes": freed}


def latest_files(store: Board, card_id: str) -> list[tuple[str, Path, int]]:
    latest: dict[str, Any] = next((
        run for run in reversed(store.artifact_history()) if run["card_id"] == card_id
    ), {})
    return list(saved_files(store.path.parent, latest))


def write_zip(files: list[tuple[str, Path, int]], output: IO[bytes]) -> bool:
    """Write a download without holding the archive contents in memory."""
    names: set[str] = set()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for value, target, _ in files:
            relative = relative_path(value)
            if relative is None:
                continue
            name = relative.as_posix().removeprefix(f"{ARTIFACTS_DIRECTORY}/")
            while name in names:  # A path outside the delivery folder may have the same name.
                name = f"artifacts/{name}"
            try:
                archive.write(target, name)
            except FileNotFoundError:
                continue  # It was deleted since the request started.
            names.add(name)
    return bool(names)
