"""Persistent instance settings stored in a standalone SQLite database.

Keeps machine-local and UI-edited settings (active runtime path, concurrency limit,
registered projects, role routing overrides) out of git-tracked YAML templates and
separate from individual runtime directories so runtimes can be switched or deleted
without losing configuration.

Set ``ORG_DATA_DIR`` (for example ``/data`` in Docker) to store ``settings.db``, the
person's own roles and the default runtime under one mountable directory.
"""

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep
from typing import Any

_BUSY_TIMEOUT_MS = 5000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY NOT NULL,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY NOT NULL,
    repo TEXT NOT NULL,
    default_branch TEXT NOT NULL,
    test TEXT NOT NULL DEFAULT '',
    lint TEXT NOT NULL DEFAULT '',
    setup TEXT NOT NULL DEFAULT '',
    auto_merge INTEGER NOT NULL DEFAULT 1 CHECK (auto_merge IN (0, 1)),
    keep_merged_branch INTEGER NOT NULL DEFAULT 0 CHECK (keep_merged_branch IN (0, 1)),
    keep_merged_worktree INTEGER NOT NULL DEFAULT 0 CHECK (keep_merged_worktree IN (0, 1))
);

CREATE TABLE IF NOT EXISTS role_routing (
    role_id TEXT PRIMARY KEY NOT NULL,
    routing TEXT NOT NULL
);
"""


def data_dir() -> Path | None:
    """Return the configured data directory from ORG_DATA_DIR, if set."""
    raw = os.environ.get("ORG_DATA_DIR", "").strip()
    return Path(raw).expanduser().resolve() if raw else None


def settings_path(config_path: Path) -> Path:
    """Location of settings.db for a given Runner config path."""
    directory = data_dir()
    if directory is not None:
        return directory / "settings.db"
    return config_path.resolve().parent / "settings.db"


def roles_dirs(root: Path, config_path: Path | None = None) -> tuple[Path, Path]:
    """The directory of the person's own roles, beside settings.db, and that of the program.

    Only the first one is ever written, so an update of the program can replace the second.
    """
    own = settings_path(config_path or root / "runner" / "config.yaml").with_name("roles")
    return own.resolve(), (root / "roles").resolve()


def role_revision(definition: str, soul: str) -> str:
    return sha256(f"{definition}\0{soul}".encode()).hexdigest()


# Earlier versions copied the program's roles into ORG_DATA_DIR once and never updated them.
# These are the revisions they can have copied. The list is complete: nothing is copied any more.
_COPIED = (
    "7ed7663eb2a7938e", "9108534b4bb42225", "442a9c20163634b2", "7675a824c46f67d3", "474fffbcb49fc84f",
)


def _is_copy(folder: Path, shipped: Path) -> bool:
    """Whether nobody changed this copy of a role of the program."""
    try:
        if {path.name for path in folder.iterdir()} != {"role.yaml", "soul.md"}:
            return False
        copy, current = (
            role_revision(*((base / name).read_text(encoding="utf-8") for name in ("role.yaml", "soul.md")))
            for base in (folder, shipped)
        )
    except (OSError, ValueError):
        return False
    return copy == current or copy.startswith(_COPIED)


def role_folders(root: Path, config_path: Path | None = None) -> dict[str, Path]:
    """The folder of every role by its id. The person's own version of a role comes first."""
    own, shipped = roles_dirs(root, config_path)
    folders = {path.parent.name: path.parent for path in sorted(shipped.glob("*/role.yaml"))}
    for path in sorted(own.glob("*/role.yaml")):
        folder = path.parent
        if folder.name not in folders or not _is_copy(folder, folders[folder.name]):
            folders[folder.name] = folder
    return folders


class SettingsStore:
    """Process-safe SQLite store for local instance settings.

    Reads return empty defaults without creating the file; the database is created
    on the first write so read-only checks and tests do not leave extra files behind.
    """

    def __init__(self, path: Path) -> None:
        self.path = path.resolve()

    @classmethod
    def for_config(cls, config_path: Path) -> "SettingsStore":
        return cls(settings_path(config_path))

    @staticmethod
    def _enable_wal(db: sqlite3.Connection) -> None:
        deadline = monotonic() + _BUSY_TIMEOUT_MS / 1000
        while True:
            try:
                mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            except sqlite3.OperationalError as error:
                if (
                    error.sqlite_errorcode != sqlite3.SQLITE_BUSY
                    or monotonic() >= deadline
                ):
                    raise
                sleep(0.01)
            else:
                if mode != "wal":
                    raise RuntimeError(f"Could not enable SQLite WAL mode: {mode}")
                return

    @contextmanager
    def _read(self) -> Iterator[sqlite3.Connection | None]:
        if not self.path.is_file():
            yield None
            return
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            yield db

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            self._enable_wal(db)
            db.executescript(f"BEGIN IMMEDIATE;\n{_SCHEMA}\nCOMMIT;")
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            else:
                db.execute("COMMIT")

    def stamp(self) -> tuple[int, int, int, int] | None:
        """Cheap change marker combining DB and WAL file stats, or None if absent."""
        if not self.path.is_file():
            return None
        info = self.path.stat()
        wal = self.path.with_name(f"{self.path.name}-wal")
        if wal.is_file():
            wal_info = wal.stat()
            return (info.st_mtime_ns, info.st_size, wal_info.st_mtime_ns, wal_info.st_size)
        return (info.st_mtime_ns, info.st_size, 0, 0)

    # ---------- key/value settings ----------

    def get_setting(self, key: str) -> Any:
        with self._read() as db:
            if db is None:
                return None
            row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return json.loads(row["value"]) if row is not None else None

    def set_setting(self, key: str, value: Any) -> None:
        encoded = json.dumps(value, ensure_ascii=False)
        with self._write() as db:
            db.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, encoded),
            )

    def delete_setting(self, key: str) -> None:
        if not self.path.is_file():
            return
        with self._write() as db:
            db.execute("DELETE FROM settings WHERE key = ?", (key,))

    # ---------- registered projects ----------

    def project_rows(self) -> list[dict[str, Any]]:
        with self._read() as db:
            if db is None:
                return []
            rows = db.execute(
                "SELECT id, repo, default_branch, test, lint, setup, auto_merge,"
                " keep_merged_branch, keep_merged_worktree FROM projects ORDER BY rowid"
            ).fetchall()
            return [
                {
                    "id": row["id"],
                    "repo": row["repo"],
                    "default_branch": row["default_branch"],
                    "test": row["test"],
                    "lint": row["lint"],
                    "setup": row["setup"],
                    "auto_merge": bool(row["auto_merge"]),
                    "keep_merged_branch": bool(row["keep_merged_branch"]),
                    "keep_merged_worktree": bool(row["keep_merged_worktree"]),
                }
                for row in rows
            ]

    def add_project(self, entry: dict[str, Any]) -> None:
        with self._write() as db:
            try:
                db.execute(
                    """INSERT INTO projects (
                           id, repo, default_branch, test, lint, setup,
                           auto_merge, keep_merged_branch, keep_merged_worktree
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        entry["id"],
                        entry["repo"],
                        entry["default_branch"],
                        entry.get("test", ""),
                        entry.get("lint", ""),
                        entry.get("setup", ""),
                        int(bool(entry.get("auto_merge", True))),
                        int(bool(entry.get("keep_merged_branch", False))),
                        int(bool(entry.get("keep_merged_worktree", False))),
                    ),
                )
            except sqlite3.IntegrityError as error:
                raise FileExistsError("這個專案 ID 已被使用。") from error

    def update_project(self, project_id: str, fields: dict[str, Any]) -> bool:
        if not self.path.is_file() or not fields:
            return False
        allowed = {"test", "lint", "setup", "auto_merge"}
        if fields.keys() - allowed:
            raise ValueError("Unknown project fields")
        assignments = ", ".join(f"{key} = ?" for key in fields)
        values = [
            int(bool(value)) if key == "auto_merge" else value
            for key, value in fields.items()
        ]
        with self._write() as db:
            cursor = db.execute(
                f"UPDATE projects SET {assignments} WHERE id = ?",
                (*values, project_id),
            )
            return cursor.rowcount > 0

    def remove_project(self, project_id: str) -> bool:
        if not self.path.is_file():
            return False
        with self._write() as db:
            cursor = db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            return cursor.rowcount > 0

    # ---------- role routing overrides ----------

    def role_routing(self, role_id: str) -> dict[str, Any] | None:
        with self._read() as db:
            if db is None:
                return None
            row = db.execute(
                "SELECT routing FROM role_routing WHERE role_id = ?", (role_id,)
            ).fetchone()
            return dict(json.loads(row["routing"])) if row is not None else None

    def all_role_routing(self) -> dict[str, dict[str, Any]]:
        with self._read() as db:
            if db is None:
                return {}
            rows = db.execute("SELECT role_id, routing FROM role_routing").fetchall()
            return {row["role_id"]: dict(json.loads(row["routing"])) for row in rows}

    def set_role_routing(self, role_id: str, routing: dict[str, Any]) -> None:
        encoded = json.dumps(routing, ensure_ascii=False)
        with self._write() as db:
            db.execute(
                "INSERT INTO role_routing (role_id, routing) VALUES (?, ?)"
                " ON CONFLICT(role_id) DO UPDATE SET routing = excluded.routing",
                (role_id, encoded),
            )
