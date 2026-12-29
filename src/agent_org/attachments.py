"""Runtime attachment storage, staging into worktrees, and TTL cleanup."""

from __future__ import annotations

import hashlib
import mimetypes
import re
import shutil
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import uuid4

from agent_org.artifacts import artifact_file
from agent_org.board import Board

INPUTS_DIRECTORY = ".org-inputs"
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_PER_ITEM = 10
ORPHAN_TTL_SECONDS = 24 * 3600
DEFAULT_RETENTION_SECONDS = 30 * 24 * 3600

_ATTACHMENT_ID = re.compile(r"a_[0-9a-f]{16}")
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
PREVIEW_TYPES = frozenset({
    "text/plain",
    "text/markdown",
    "text/csv",
    "application/json",
    "image/png",
    "image/jpeg",
    "image/webp",
    "application/pdf",
})
# Deterministic mapping avoids OS registry overrides (e.g. Excel mapping .csv to vnd.ms-excel on Windows).
_EXT_MIME = {
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".pdf": "application/pdf",
    ".html": "text/html",
    ".htm": "text/html",
    ".svg": "image/svg+xml",
}


def guess_mime(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in _EXT_MIME:
        return _EXT_MIME[ext]
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


def safe_filename(raw: str) -> str:
    """Return a single safe filename component suitable for Windows and POSIX."""
    name = Path(raw.replace("\\", "/")).name
    name = _BAD_CHARS.sub("_", name).strip(" .")
    if not name or name.upper().split(".", 1)[0] in _WINDOWS_RESERVED:
        name = "file"
    stem, dot, ext = name.rpartition(".")
    if not dot or len(ext) > 12:
        stem, ext = name, ""
    ext = dot + ext if ext else ""
    # Linux allows 255 bytes, a Chinese character takes three, and stage_inputs may put an ID in front.
    return stem[: 120 - len(ext)].encode()[: 240 - len(ext.encode())].decode(errors="ignore") + ext


def _attachments_root(store: Board) -> Path:
    return (store.path.parent / "attachments").resolve()


def _connect(store: Board) -> sqlite3.Connection:
    db = sqlite3.connect(store.path, isolation_level=None)
    db.row_factory = sqlite3.Row
    return db


def _row_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "mime": row["mime"],
        "size": row["size"],
        "sha256": row["sha256"],
        "source_run_id": row["source_run_id"],
        "source_path": row["source_path"],
        "pinned": bool(row["pinned"]),
        "created_at": row["created_at"],
        "referenced_at": row["referenced_at"],
    }


def save_upload(
    store: Board,
    name: str,
    data: bytes,
    *,
    mime: str | None = None,
    source_run_id: str | None = None,
    source_path: str | None = None,
) -> dict[str, Any]:
    """Store uploaded bytes under <runtime_root>/attachments/<id>/<safe_name>."""
    if not data:
        raise ValueError("檔案內容不能是空的。")
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(f"檔案大小超過上限（{MAX_FILE_BYTES // (1024 * 1024)} MB）。")
    clean = safe_filename(name)
    media = (mime or "").split(";", 1)[0].strip().lower()
    guessed = guess_mime(clean)
    if (
        not media
        or media == "application/octet-stream"
        or (clean.lower().endswith(".csv") and media == "application/vnd.ms-excel")
    ):
        media = guessed
    attachment_id = f"a_{uuid4().hex[:16]}"
    digest = hashlib.sha256(data).hexdigest()
    now = time.time()

    root = _attachments_root(store)
    folder = root / attachment_id
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / clean
    temp = folder / f".tmp-{attachment_id}"
    try:
        temp.write_bytes(data)
        temp.replace(target)
    except OSError:
        shutil.rmtree(folder, ignore_errors=True)
        raise

    with closing(_connect(store)) as db:
        db.execute(
            """
            INSERT INTO attachments
                (id, name, mime, size, sha256, source_run_id, source_path, pinned, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (attachment_id, clean, media, len(data), digest, source_run_id, source_path, now),
        )
        row = db.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
    return _row_dict(row)


def save_from_artifact(store: Board, run_id: str, relative_path: str) -> dict[str, Any]:
    """Promote a kept run artifact into a reusable attachment."""
    target = artifact_file(store, run_id, relative_path)
    if target is None:
        raise FileNotFoundError("找不到這個產出檔案。")
    data = target.read_bytes()
    return save_upload(
        store,
        target.name,
        data,
        source_run_id=run_id,
        source_path=relative_path,
    )


def get_attachment(store: Board, attachment_id: str) -> dict[str, Any] | None:
    if not _ATTACHMENT_ID.fullmatch(attachment_id):
        return None
    with closing(_connect(store)) as db:
        row = db.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
    return _row_dict(row) if row is not None else None


def list_attachments(store: Board, *, limit: int = 100) -> list[dict[str, Any]]:
    with closing(_connect(store)) as db:
        rows = db.execute(
            "SELECT * FROM attachments ORDER BY pinned DESC, created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_row_dict(row) for row in rows]


def attachment_file(store: Board, attachment_id: str) -> tuple[dict[str, Any], Path] | None:
    meta = get_attachment(store, attachment_id)
    if meta is None:
        return None
    root = _attachments_root(store)
    folder = (root / meta["id"]).resolve()
    try:
        target = (folder / meta["name"]).resolve(strict=True)
    except OSError:
        return None
    if not folder.is_relative_to(root) or not target.is_relative_to(folder) or not target.is_file():
        return None
    return meta, target


def mark_referenced(store: Board, ids: list[str]) -> list[dict[str, Any]]:
    """Validate attachment IDs, mark them referenced, and return their metadata."""
    if len(ids) > MAX_PER_ITEM:
        raise ValueError(f"單次最多只能附加 {MAX_PER_ITEM} 個檔案。")
    unique = list(dict.fromkeys(ids))
    metas: list[dict[str, Any]] = []
    for item in unique:
        if not isinstance(item, str) or not _ATTACHMENT_ID.fullmatch(item):
            raise ValueError(f"無效的附件 ID：{item}")
        meta = get_attachment(store, item)
        if meta is None:
            raise ValueError(f"找不到附件：{item}")
        metas.append(meta)
    if metas:
        now = time.time()
        with closing(_connect(store)) as db:
            db.executemany(
                "UPDATE attachments SET referenced_at = COALESCE(referenced_at, ?) WHERE id = ?",
                [(now, meta["id"]) for meta in metas],
            )
    return metas


def pin_attachment(store: Board, attachment_id: str, pinned: bool) -> dict[str, Any] | None:
    if not _ATTACHMENT_ID.fullmatch(attachment_id):
        return None
    with closing(_connect(store)) as db:
        cur = db.execute(
            "UPDATE attachments SET pinned = ? WHERE id = ?",
            (1 if pinned else 0, attachment_id),
        )
        if cur.rowcount == 0:
            return None
        row = db.execute("SELECT * FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
    return _row_dict(row)


def stage_inputs(store: Board, attachment_ids: list[str], worktree: Path) -> list[dict[str, Any]]:
    """Copy referenced attachments into <worktree>/.org-inputs/ for the agent to read."""
    if not attachment_ids:
        return []
    sources = []
    for attachment_id in dict.fromkeys(attachment_ids):
        found = attachment_file(store, attachment_id)
        if found is None:
            meta = get_attachment(store, attachment_id)
            raise FileNotFoundError(f"找不到附件「{meta['name'] if meta else attachment_id}」。請重新附加檔案後再試。")
        sources.append(found)
    dest_dir = worktree.resolve() / INPUTS_DIRECTORY
    dest_dir.mkdir(parents=True, exist_ok=True)
    staged: list[dict[str, Any]] = []
    used_names: set[str] = set()
    for found in sources:
        meta, source = found
        filename = meta["name"]
        if filename.casefold() in used_names:
            filename = f"{meta['id'][:10]}-{filename}"
        used_names.add(filename.casefold())
        shutil.copyfile(source, dest_dir / filename)
        staged.append({
            "id": meta["id"],
            "name": meta["name"],
            "path": f"{INPUTS_DIRECTORY}/{filename}",
            "mime": meta["mime"],
            "size": meta["size"],
        })
    return staged


def format_inputs_prompt(inputs: list[dict[str, Any]]) -> str:
    if not inputs:
        return ""
    lines = [
        "## Attached input files",
        f"These files were copied into `{INPUTS_DIRECTORY}/` inside your working directory.",
        "Read them from those relative paths. Do not commit them into the repository.",
        "When referring to these files in your reply, use only their filename (never local filesystem paths or file:// links).",
        "",
    ]
    for item in inputs:
        lines.append(f"- `{item['path']}` ({item['mime']}, {item['size']} bytes)")
    return "\n".join(lines) + "\n\n"


def format_chat_attachments(metas: list[dict[str, Any]]) -> str:
    if not metas:
        return ""
    lines = ["", "[已附加檔案；開卡時請將 id 填入 card.attachments]"]
    for meta in metas:
        lines.append(f"- {meta['id']}: {meta['name']} ({meta['mime']}, {meta['size']} bytes)")
    return "\n".join(lines)


def _dir_size(path: Path) -> int:
    total = 0
    for child in path.rglob("*"):
        if child.is_file():
            try:
                total += child.stat().st_size
            except OSError:
                pass
    return total


def cleanup_expired(
    store: Board,
    *,
    orphan_ttl: float = ORPHAN_TTL_SECONDS,
    retention_ttl: float = DEFAULT_RETENTION_SECONDS,
    now: float | None = None,
) -> dict[str, int]:
    """Remove unpinned orphan/expired attachments and expired run artifact directories."""
    current = time.time() if now is None else now
    orphan_cutoff = current - orphan_ttl
    retention_cutoff = current - retention_ttl
    removed_attachments = 0
    removed_artifact_runs = 0
    freed_bytes = 0
    root = _attachments_root(store)

    with closing(_connect(store)) as db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute(
            """
            SELECT id, size FROM attachments
            WHERE pinned = 0 AND (
                (referenced_at IS NULL AND created_at < ?)
                OR created_at < ?
            )
            AND NOT EXISTS (SELECT 1 FROM cards c, json_each(c.body, '$.attachments') a
                            WHERE c.state NOT IN ('done', 'cancelled') AND a.value = attachments.id)
            AND NOT EXISTS (SELECT 1 FROM schedules s, json_each(s.body, '$.card.attachments') a
                            WHERE s.status != 'ended' AND a.value = attachments.id)
            AND NOT EXISTS (SELECT 1 FROM chat_queue q, json_each(q.attachments) a
                            WHERE a.value = attachments.id)
            AND NOT EXISTS (SELECT 1 FROM chat_messages m, json_each(m.attachments) a
                            WHERE m.status = 'running' AND a.value = attachments.id)
            """,
            (orphan_cutoff, retention_cutoff),
        ).fetchall()
        for row in rows:
            folder = root / row["id"]
            if folder.exists():
                freed_bytes += _dir_size(folder)
                shutil.rmtree(folder, ignore_errors=True)
            db.execute("DELETE FROM attachments WHERE id = ?", (row["id"],))
            removed_attachments += 1

        old_runs = db.execute(
            """
            SELECT r.run_id FROM runs r
            WHERE r.recorded_at < ?
            AND NOT EXISTS (SELECT 1 FROM cards active WHERE active.run_id = r.run_id)
            AND NOT EXISTS (
                SELECT 1 FROM cards c
                WHERE c.id = r.card_id AND c.state != 'cancelled'
                AND r.run_id = (
                    SELECT latest.run_id FROM runs latest
                    WHERE latest.card_id = c.id AND latest.phase = 'execute'
                        AND json_array_length(latest.submission, '$.artifacts') > 0
                        AND (c.run_id IS NOT latest.run_id OR c.dispatch_hold IS NOT 'artifact_quota')
                    ORDER BY latest.claimed_at DESC, latest.run_id DESC
                    LIMIT 1
                )
            )
            """,
            (retention_cutoff,),
        ).fetchall()
        db.execute("COMMIT")

    runs_root = (store.path.parent / "runs").resolve()
    for row in old_runs:
        artifacts_dir = runs_root / row["run_id"] / "artifacts"
        if artifacts_dir.is_dir():
            freed_bytes += _dir_size(artifacts_dir)
            shutil.rmtree(artifacts_dir, ignore_errors=True)
            removed_artifact_runs += 1

    return {
        "removed_attachments": removed_attachments,
        "removed_artifact_runs": removed_artifact_runs,
        "freed_bytes": freed_bytes,
    }
