"""Runtime sessions, account profiles and observed provider capacity."""

import json
import math
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from time import time
from typing import Any

from agent_org.adapters.base import Quota, Usage
from agent_org.board import Board

QUOTA_RECHECK_SECONDS = 60

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    role_id TEXT NOT NULL, role_version TEXT NOT NULL, provider TEXT NOT NULL,
    profile TEXT NOT NULL, model TEXT NOT NULL, lane_id TEXT NOT NULL,
    session_id TEXT, last_cwd TEXT, last_used_at REAL, usage_cumulative TEXT,
    compactions INTEGER NOT NULL DEFAULT 0, lease_holder TEXT, lease_expires_at REAL,
    handoff TEXT,
    PRIMARY KEY (role_id, role_version, provider, profile, model, lane_id)
);
CREATE INDEX IF NOT EXISTS sessions_by_cli_session ON sessions (provider, session_id);
CREATE TABLE IF NOT EXISTS profiles (
    provider TEXT NOT NULL, profile TEXT NOT NULL, config_dir TEXT,
    auth_status TEXT NOT NULL, auth_method TEXT, plan TEXT, login_expires_at REAL,
    checked_at REAL, PRIMARY KEY (provider, profile)
);
CREATE TABLE IF NOT EXISTS provider_status (
    provider TEXT NOT NULL, profile TEXT NOT NULL, bucket TEXT NOT NULL,
    remaining REAL, resets_at REAL, state TEXT NOT NULL, source TEXT NOT NULL,
    observed_at REAL NOT NULL, PRIMARY KEY (provider, profile, bucket)
);
CREATE TABLE IF NOT EXISTS adapter_status (
    provider TEXT NOT NULL, capability TEXT NOT NULL, state TEXT NOT NULL,
    cli_version TEXT, verified_with TEXT, checked_at REAL NOT NULL,
    PRIMARY KEY (provider, capability)
);
CREATE TABLE IF NOT EXISTS path_locks (
    project TEXT NOT NULL, card_id TEXT NOT NULL, run_id TEXT NOT NULL,
    paths TEXT NOT NULL, lease_expires_at REAL NOT NULL,
    PRIMARY KEY (project, card_id)
);
CREATE TABLE IF NOT EXISTS session_forks (
    provider TEXT NOT NULL, session_id TEXT NOT NULL, holder TEXT NOT NULL,
    lease_expires_at REAL NOT NULL, PRIMARY KEY (provider, session_id, holder)
);
"""
_LEASES = (("path_locks", "run_id"), ("sessions", "lease_holder"), ("session_forks", "holder"))
_KEY = "(role_id, role_version, provider, profile, model, lane_id)"
_MATCH = f"{_KEY} = (?, ?, ?, ?, ?, ?)"


def _path_prefix(path: str) -> tuple[str, ...]:
    pattern = PurePosixPath(path.replace("\\", "/").casefold())
    if pattern.is_absolute() or any(
        part == ".." or ":" in part for part in pattern.parts
    ):
        return ()
    parts: list[str] = []
    for part in pattern.parts:
        if any(char in part for char in "*?["):
            break
        parts.append(part)
    return tuple(parts)


def _paths_overlap(paths: list[str], other: list[str]) -> bool:
    # Only literal prefixes can prove disjointness. A path may cover descendants.
    for left in map(_path_prefix, paths or ["."]):
        for right in map(_path_prefix, other or ["."]):
            shared = min(len(left), len(right))
            if left[:shared] == right[:shared]:
                return True
    return False


@dataclass(frozen=True)
class SessionKey:
    role_id: str
    role_version: str
    provider: str
    profile: str
    model: str
    lane_id: str

    def values(self) -> tuple[str, ...]:
        return (
            self.role_id,
            self.role_version,
            self.provider,
            self.profile,
            self.model,
            self.lane_id,
        )


def lane_session_id(lane: str) -> str:
    # Keep user-provided lanes distinct from generated task keys and their escaping.
    return f"lane:{lane}" if lane.startswith(("task:", "lane:")) else lane


@dataclass(frozen=True)
class Session:
    session_id: str | None
    last_cwd: str | None
    last_used_at: float | None
    usage_cumulative: Usage | None
    compactions: int
    handoff: str | None

    def fresh(
        self, max_idle: float, cwd: Path | None, *, now: float | None = None
    ) -> bool:
        now = time() if now is None else now
        return bool(
            self.session_id
            and self.last_used_at is not None
            and now - self.last_used_at < max_idle
            and (cwd is None or self.last_cwd == str(cwd))
        )


class RuntimeState:
    def __init__(self, runtime_root: Path) -> None:
        self.path = runtime_root / "state.db"
        runtime_root.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            Board._enable_wal(db)
            db.executescript(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def paths_busy(self, project: str, paths: list[str]) -> bool:
        with self._connect() as db:
            return self._paths_busy(db, project, paths, time())

    @staticmethod
    def _paths_busy(
        db: sqlite3.Connection, project: str, paths: list[str], now: float
    ) -> bool:
        rows = db.execute(
            "SELECT paths FROM path_locks WHERE project = ? AND lease_expires_at > ?",
            (project, now),
        )
        return any(_paths_overlap(paths, json.loads(row["paths"])) for row in rows)

    def acquire_paths(
        self,
        project: str,
        card_id: str,
        run_id: str,
        paths: list[str],
        expires_at: float,
    ) -> bool:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time()
            # A card that goes on to its checks replaces its own claim, so nobody takes it in between.
            db.execute("DELETE FROM path_locks WHERE lease_expires_at <= ? OR run_id = ?", (now, run_id))
            if expires_at <= now or self._paths_busy(db, project, paths, now):
                return False
            db.execute(
                "INSERT INTO path_locks VALUES (?, ?, ?, ?, ?)",
                (project, card_id, run_id, json.dumps(paths), expires_at),
            )
            return True

    def release_paths(self, project: str, card_id: str, run_id: str) -> None:
        with self._connect() as db:
            db.execute(
                "DELETE FROM path_locks WHERE project = ? AND card_id = ? AND run_id = ?",
                (project, card_id, run_id),
            )

    def reclaim_expired_paths(self) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM path_locks WHERE lease_expires_at <= ?", (time(),))

    def renew(self, run_id: str, until: float) -> None:
        """Extend every lease of a run. Never shortens one."""
        with self._connect() as db:
            for table, holder in _LEASES:
                db.execute(
                    f"""UPDATE {table} SET lease_expires_at = MAX(lease_expires_at, ?)
                        WHERE {holder} = ?""",
                    (until, run_id),
                )

    def release_run(self, run_id: str) -> None:
        """Drop every lease of a run that ended without doing so itself."""
        with self._connect() as db:
            db.execute("DELETE FROM path_locks WHERE run_id = ?", (run_id,))
            db.execute("DELETE FROM session_forks WHERE holder = ?", (run_id,))
            db.execute(
                """UPDATE sessions SET lease_holder = NULL, lease_expires_at = NULL
                   WHERE lease_holder = ?""",
                (run_id,),
            )

    @staticmethod
    def _session(row: sqlite3.Row) -> Session:
        total = row["usage_cumulative"]
        return Session(
            row["session_id"],
            row["last_cwd"],
            row["last_used_at"],
            Usage(**json.loads(total)) if total else None,
            row["compactions"],
            row["handoff"],
        )

    def session(self, key: SessionKey) -> Session | None:
        with self._connect() as db:
            row = db.execute(
                f"SELECT * FROM sessions WHERE {_MATCH}", key.values()
            ).fetchone()
            return self._session(row) if row else None

    def acquire(
        self, key: SessionKey, holder: str, expires_at: float
    ) -> Session | None:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time()
            db.execute(
                f"INSERT OR IGNORE INTO sessions {_KEY} VALUES (?, ?, ?, ?, ?, ?)",
                key.values(),
            )
            row = db.execute(
                f"SELECT * FROM sessions WHERE {_MATCH}", key.values()
            ).fetchone()
            if row["lease_holder"] and row["lease_expires_at"] > now:
                return None
            if (
                row["session_id"]
                and db.execute(
                    """SELECT 1 FROM sessions WHERE provider = ? AND session_id = ?
                   AND lease_expires_at > ?
                   UNION ALL SELECT 1 FROM session_forks
                   WHERE provider = ? AND session_id = ? AND lease_expires_at > ?""",
                    (key.provider, row["session_id"], now) * 2,
                ).fetchone()
            ):
                return None
            db.execute(
                """DELETE FROM sessions WHERE role_id = ? AND lane_id = ?
                   AND (role_version != ? OR (provider = ? AND profile = ? AND model != ?))
                   AND (lease_expires_at IS NULL OR lease_expires_at <= ?)""",
                (
                    key.role_id,
                    key.lane_id,
                    key.role_version,
                    key.provider,
                    key.profile,
                    key.model,
                    now,
                ),
            )
            db.execute(
                f"UPDATE sessions SET lease_holder = ?, lease_expires_at = ? WHERE {_MATCH}",
                (holder, expires_at, *key.values()),
            )
            return self._session(row)

    def release_lane(self, role_id: str, lane_id: str, *, keep_session: bool) -> None:
        """Drop leases that a process which ended without finishing left in this lane.

        Without keep_session its session is given up too, for when its CLI may still run.
        """
        with self._connect() as db:
            db.execute(
                """UPDATE sessions SET lease_holder = NULL, lease_expires_at = NULL,
                       session_id = CASE WHEN ? THEN session_id END
                   WHERE role_id = ? AND lane_id = ? AND lease_holder IS NOT NULL""",
                (keep_session, role_id, lane_id),
            )

    def acquire_fork(
        self,
        key: SessionKey,
        holder: str,
        expires_at: float,
        *,
        max_idle: int,
    ) -> Session | None:
        """Take a shared lease and read the parent's accounting baseline atomically."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            now = time()
            db.execute("DELETE FROM session_forks WHERE lease_expires_at <= ?", (now,))
            row = db.execute(
                f"SELECT * FROM sessions WHERE {_MATCH}", key.values()
            ).fetchone()
            if row is None or expires_at <= now:
                return None
            session = self._session(row)
            if (
                not session.fresh(max_idle, None, now=now)
                or db.execute(
                    "SELECT 1 FROM sessions WHERE provider = ? AND session_id = ? AND lease_expires_at > ?",
                    (key.provider, session.session_id, now),
                ).fetchone()
            ):
                return None
            db.execute(
                "INSERT INTO session_forks VALUES (?, ?, ?, ?)",
                (key.provider, session.session_id, holder, expires_at),
            )
            return session

    def finish_fork(self, provider: str, session_id: str | None, holder: str) -> None:
        with self._connect() as db:
            db.execute(
                "DELETE FROM session_forks WHERE provider = ? AND session_id = ? AND holder = ?",
                (provider, session_id, holder),
            )

    def finish(
        self, key: SessionKey, holder: str, *, update: Session | None = None
    ) -> None:
        with self._connect() as db:
            now = time()
            if update is not None:
                db.execute(
                    f"""UPDATE sessions SET session_id = ?, last_cwd = ?, last_used_at = ?,
                        usage_cumulative = ?, compactions = ?, handoff = ?
                        WHERE {_MATCH} AND lease_holder = ? AND lease_expires_at > ?""",
                    (
                        update.session_id,
                        update.last_cwd,
                        update.last_used_at,
                        json.dumps(asdict(update.usage_cumulative))
                        if update.usage_cumulative
                        else None,
                        update.compactions,
                        update.handoff,
                        *key.values(),
                        holder,
                        now,
                    ),
                )
            db.execute(
                f"""UPDATE sessions SET lease_holder = NULL, lease_expires_at = NULL
                    WHERE {_MATCH} AND lease_holder = ?""",
                (*key.values(), holder),
            )

    def accounts(self, provider: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            return [
                dict(row)
                for row in db.execute(
                    "SELECT * FROM profiles WHERE provider = ? ORDER BY profile",
                    (provider,),
                )
            ]

    def auth(
        self, provider: str, profile: str, config_dir: Path | None, status: bool | None,
        *, refused_at: float | None = None,
    ) -> None:
        """Save a login state. ``refused_at`` is when the service turned down a stored login."""
        with self._connect() as db:
            db.execute(
                """INSERT INTO profiles
                   (provider, profile, config_dir, auth_status, checked_at, login_expires_at)
                   VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (provider, profile) DO UPDATE SET
                   config_dir = excluded.config_dir, auth_status = excluded.auth_status,
                   checked_at = excluded.checked_at, login_expires_at = excluded.login_expires_at""",
                (
                    provider,
                    profile,
                    str(config_dir) if config_dir else None,
                    {True: "ok", False: "expired", None: "unknown"}[status],
                    time(),
                    refused_at,
                ),
            )

    def quota(
        self,
        provider: str,
        profile: str,
        observations: tuple[Quota, ...],
        *,
        source: str,
        low_at: float,
        observed_at: float | None = None,
    ) -> None:
        """Save quota readings. One taken before a newer reading of the same bucket is dropped.

        A probe is timed from when it was asked, so it also yields to a reading with the same
        time: a coarse clock cannot tell which of the two came first.
        """
        now = time() if observed_at is None else observed_at
        with self._connect() as db:
            for observation in observations:
                remaining, resets_at = observation.remaining, observation.resets_at
                if resets_at is not None and (
                    not math.isfinite(resets_at) or not 0 <= resets_at <= 253402300799
                ):
                    resets_at = None
                if observation.used_up:
                    state = "exhausted"
                elif remaining is None:
                    state = "unknown"
                else:
                    state = "low" if remaining <= low_at else "ok"
                db.execute(
                    """INSERT INTO provider_status VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT (provider, profile, bucket) DO UPDATE SET
                       remaining = excluded.remaining, resets_at = excluded.resets_at,
                       state = excluded.state, source = excluded.source, observed_at = excluded.observed_at
                       WHERE excluded.observed_at > provider_status.observed_at
                       OR (excluded.observed_at = provider_status.observed_at AND excluded.source != 'probe')""",
                    (
                        provider,
                        profile,
                        observation.bucket,
                        remaining,
                        resets_at,
                        state,
                        source,
                        now,
                    ),
                )

    def adapter_report(
        self,
        provider: str,
        version: str | None,
        verified: str | None,
        statuses: dict[str, str],
    ) -> None:
        with self._connect() as db:
            db.executemany(
                """INSERT INTO adapter_status VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT (provider, capability) DO UPDATE SET state = excluded.state,
                   cli_version = excluded.cli_version, verified_with = excluded.verified_with,
                   checked_at = excluded.checked_at""",
                [
                    (provider, name, status, version, verified, time())
                    for name, status in statuses.items()
                ],
            )


    def model_report(self, provider: str, version: str | None, listed: dict[str, bool]) -> None:
        """Replace the rows that say which models of the catalogue the CLI still lists."""
        with self._connect() as db:
            db.execute(
                "DELETE FROM adapter_status WHERE provider = ? AND capability LIKE 'model:%'", (provider,)
            )
            db.executemany(
                "INSERT INTO adapter_status VALUES (?, ?, ?, ?, NULL, ?)",
                [
                    (provider, f"model:{name}", "ok" if found else "unknown", version, time())
                    for name, found in listed.items()
                ],
            )


def provider_records(runtime_root: Path) -> dict[str, list[dict[str, Any]]]:
    """Read public account metadata, omitting the profile directory and raw probe output."""
    path = runtime_root / "state.db"
    fields = {
        "profiles": "provider, profile, auth_status, auth_method, plan, login_expires_at, checked_at",
        "provider_status": "provider, profile, bucket, remaining, resets_at, state, source, observed_at",
        "adapter_status": "provider, capability, state, cli_version, verified_with, checked_at",
    }
    tables: dict[str, list[dict[str, Any]]] = {table: [] for table in fields}
    if path.is_file():
        with closing(
            sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        ) as db:
            db.row_factory = sqlite3.Row
            existing = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            for table, columns in fields.items():
                if table in existing:
                    tables[table] = [
                        dict(row)
                        for row in db.execute(
                            f"SELECT {columns} FROM {table} ORDER BY 1, 2, 3"
                        )
                    ]
    return tables
