"""SQLite storage for the Runner and the future board MCP server."""

import builtins
import json
import math
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from time import monotonic, sleep, time
from typing import Any, Literal, Self, cast
from uuid import uuid4

from agent_org.config import Limits, RunnerConfig
from agent_org.validation import validate_card, validate_lesson

type State = Literal["queued", "claimed", "in_review", "done", "blocked"]
type Card = dict[str, Any]
type TemporaryFailure = Literal["auth", "quota", "session_busy"]

_BUSY_TIMEOUT_MS = 5000


class InvalidTransition(ValueError):
    """The card state, lease or run ID does not permit this operation."""


@dataclass(frozen=True)
class RunLog:
    """Observed metadata for one run. Unavailable measurements are None."""

    role_version: str | None = None
    skill_commit_sha: str | None = None
    skills: tuple[dict[str, Any], ...] = ()
    exit_code: int | None = None
    artifact_path: str | None = None
    provider: str | None = None
    profile: str | None = None
    model: str | None = None
    model_tier: Literal["high", "medium", "low"] | None = None
    cli_version: str | None = None
    session_id: str | None = None
    resumed: bool = False
    forked: bool = False
    cached_input_tokens: int | None = None
    uncached_input_tokens: int | None = None
    output_tokens: int | None = None
    retrieval: tuple[dict[str, Any], ...] = ()
    error_kind: str | None = None
    exploration_usage: dict[str, int | None] | None = None
    modification_usage: dict[str, int | None] | None = None
    read_only: bool = False
    explore_tokens: dict[str, int | None] | None = None
    modify_tokens: dict[str, int | None] | None = None
    first_edit_at: float | None = None
    phase_split_method: Literal["exact", "estimated", "unavailable"] | None = None
    effort: str | None = None


_PHASE_TOKEN_COLUMNS = ("explore_tokens", "modify_tokens")
_USAGE_JSON_COLUMNS = ("exploration_usage", "modification_usage", *_PHASE_TOKEN_COLUMNS)


class Board:
    """A process-safe board. Each call opens its own connection.

    All timestamps are Unix seconds in UTC. Pass the run ID from claim()
    to worker/reviewer operations so an old run cannot change a reclaimed card.
    """

    def __init__(
        self, path: Path, *, max_retries: int = 3, review_default: bool = False
    ) -> None:
        if (
            isinstance(max_retries, bool)
            or not isinstance(max_retries, int)
            or max_retries < 0
        ):
            raise ValueError("max_retries must be a non-negative integer")
        self.path = path.resolve()
        self.max_retries = max_retries
        self.review_default = review_default
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            self._enable_wal(db)
            schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
            db.executescript(f"BEGIN IMMEDIATE;\n{schema}\nCOMMIT;")
        with self._write() as db:
            self._ensure_columns(
                db,
                "cards",
                {
                    field: f"TEXT GENERATED ALWAYS AS (json_extract(body, '$.{field}')) VIRTUAL"
                    for field in ("title", "description", "acceptance", "kind")
                }
                | {
                    "dispatch_hold": "TEXT",
                    "review_skipped": "INTEGER NOT NULL DEFAULT 0 CHECK (review_skipped IN (0, 1))",
                },
            )
            self._ensure_columns(
                db,
                "runs",
                {
                    "submission": "TEXT",
                    "effort": "TEXT",
                    "base_head": "TEXT",
                    "error_kind": "TEXT",
                    "exploration_usage": "TEXT",
                    "modification_usage": "TEXT",
                    "explore_tokens": "TEXT",
                    "modify_tokens": "TEXT",
                    "first_edit_at": "REAL",
                    "phase_split_method": "TEXT CHECK (phase_split_method IN ('exact', 'estimated', 'unavailable'))",
                    "read_only": "INTEGER NOT NULL DEFAULT 0",
                    "phase": "TEXT NOT NULL DEFAULT 'execute' CHECK (phase IN ('execute', 'review'))",
                    "review_of": "TEXT REFERENCES runs(run_id)",
                    "review_input": "TEXT",
                    "review_result": "TEXT",
                },
            )
            self._ensure_columns(
                db,
                "board_settings",
                {"review_enabled": "INTEGER CHECK (review_enabled IN (0, 1))"},
            )
            db.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS active_review_by_executor
                   ON runs (review_of) WHERE review_of IS NOT NULL AND recorded_at IS NULL"""
            )
            self._ensure_columns(db, "interactive_runs", {
                field: "TEXT NOT NULL DEFAULT '[]'" if field == "retrieval" else "INTEGER" if field in {
                    "exit_code", "resumed", "forked", "read_only",
                    "cached_input_tokens", "uncached_input_tokens", "output_tokens",
                } else "REAL" if field == "first_edit_at" else "TEXT"
                for field in RunLog.__dataclass_fields__
            })

    @staticmethod
    def _ensure_columns(
        db: sqlite3.Connection, table: str, definitions: dict[str, str]
    ) -> None:
        columns = {row["name"] for row in db.execute(f"PRAGMA table_xinfo({table})")}
        for name, definition in definitions.items():
            if name not in columns:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    @classmethod
    def from_config(cls, config: RunnerConfig) -> Self:
        return cls(
            config.board_path,
            max_retries=config.limits.max_retries,
            review_default=config.review_enabled,
        )

    @staticmethod
    def _enable_wal(db: sqlite3.Connection) -> None:
        # A concurrent first open may briefly lock the journal mode change.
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
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.row_factory = sqlite3.Row
            db.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _card(row: sqlite3.Row) -> Card:
        body = cast(Card, json.loads(row["body"]))
        body.update(
            state=row["state"],
            run_id=row["run_id"],
            lease_expires_at=row["lease_expires_at"],
            waiting_capacity=bool(row["waiting_capacity"]),
            capacity_reset_at=row["capacity_reset_at"],
            dispatch_hold=row["dispatch_hold"],
            review_skipped=bool(row["review_skipped"]),
        )
        if row["state"] in ("done", "blocked"):
            body["outcome"] = row["state"]
        return body

    @staticmethod
    def _transition(
        db: sqlite3.Connection,
        card_id: str,
        run_id: str | None,
        before: str | None,
        after: State,
        now: float,
        *,
        reason: str | None = None,
        lesson: str | None = None,
    ) -> None:
        db.execute(
            """
            INSERT INTO transitions (card_id, run_id, from_state, to_state, occurred_at, reason,
                                     lesson)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (card_id, run_id, before, after, now, reason, lesson),
        )

    def create_card(self, card: Card, *, interactive_run: str | None = None) -> Card:
        with self._write() as db:
            created = self._create_card(db, card)
            if interactive_run:
                self._link_chat_card(db, interactive_run, created["id"])
            return created

    @staticmethod
    def _link_chat_card(db: sqlite3.Connection, run_id: str, card_id: str) -> None:
        db.execute(
            """INSERT OR IGNORE INTO chat_cards SELECT ?, ?
               WHERE EXISTS (SELECT 1 FROM chat_messages
                             WHERE run_id = ? AND status = 'running')""",
            (run_id, card_id, run_id),
        )

    def _create_card(self, db: sqlite3.Connection, card: Card) -> Card:
        validate_card(card)
        if (
            card.get("retry_count")
            or card.get("rejections")
            or card.get("review_skipped")
            or {"lesson", "outcome"} & card.keys()
        ):
            raise ValueError(
                "New cards cannot include prior outcomes, rejections or review flags"
            )
        body = json.dumps(
            {**card, "retry_count": 0, "rejections": []}, ensure_ascii=False
        )
        row = db.execute(
            "INSERT INTO cards (id, body, state) VALUES (?, ?, 'queued') RETURNING *",
            (card["id"], body),
        ).fetchall()[0]
        self._transition(db, card["id"], None, None, "queued", time())
        return self._card(row)

    def submit_outbox(
        self,
        run_id: str,
        cards: builtins.list[Card],
        *,
        card_id: str | None = None,
        submission: dict[str, Any] | None = None,
    ) -> None:
        with self._write() as db:
            if card_id is not None:
                self._require_run(db, card_id, "claimed", run_id, time())
            elif (
                submission is not None
                or not db.execute(
                    "SELECT 1 FROM interactive_runs WHERE run_id = ? AND finished_at IS NULL",
                    (run_id,),
                ).fetchone()
            ):
                raise PermissionError("Outbox requires an active run")
            if submission is not None:
                db.execute(
                    "UPDATE runs SET submission = ? WHERE run_id = ?",
                    (json.dumps(submission, ensure_ascii=False), run_id),
                )
            for card in cards:
                if db.execute(
                    "SELECT 1 FROM cards WHERE id = ?", (card["id"],)
                ).fetchone():
                    raise ValueError(f"Duplicate outbox card: {card['id']}")
                self._create_card(db, card)
                if card_id is None:
                    self._link_chat_card(db, run_id, card["id"])

    def get(self, card_id: str) -> Card | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
            return self._card(row) if row is not None else None

    def list(self, *, state: State | None = None) -> list[Card]:
        with self._connect() as db:
            if state is None:
                rows = db.execute("SELECT * FROM cards ORDER BY id")
            else:
                rows = db.execute(
                    "SELECT * FROM cards WHERE state = ? ORDER BY id", (state,)
                )
            return [self._card(row) for row in rows]

    def claim(
        self,
        card_id: str,
        *,
        lease_seconds: float,
        run_id: str | None = None,
        limits: Limits | None = None,
        provider: str | None = None,
        profile: str | None = None,
        model: str | None = None,
        role_version: str | None = None,
        model_tier: str | None = None,
        serialize_lane: bool = False,
    ) -> Card | None:
        """Atomically claim an eligible queued card or return None."""
        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive and finite")
        run_id = uuid4().hex if run_id is None else run_id
        if not run_id.strip():
            raise ValueError("run_id must be non-empty")
        with self._write() as db:
            now = time()
            if (
                serialize_lane
                and db.execute(
                    """SELECT 1 FROM cards AS active JOIN cards AS candidate ON candidate.id = ?
                   WHERE active.state IN ('claimed', 'in_review')
                     AND json_extract(active.body, '$.lane_id') = json_extract(candidate.body, '$.lane_id')""",
                    (card_id,),
                ).fetchone()
            ):
                return None
            budget: int | None = None
            if limits is not None:
                budget = self._dispatch_budget(db, card_id, limits, now)
                if budget <= 0:
                    return None
                if (
                    db.execute(
                        "SELECT COUNT(*) FROM cards WHERE state IN ('claimed', 'in_review')"
                    ).fetchone()[0]
                    >= limits.max_concurrency
                ):
                    return None
            rows = db.execute(
                """
                UPDATE cards
                SET state = 'claimed', run_id = :run_id, lease_expires_at = :expires_at,
                    waiting_capacity = 0, capacity_reset_at = NULL, dispatch_hold = NULL
                WHERE id = :card_id AND state = 'queued'
                  AND (waiting_capacity = 0 OR capacity_reset_at <= :now)
                  AND (SELECT stopped FROM board_settings WHERE id = 1) = 0
                RETURNING *
                """,
                {
                    "run_id": run_id,
                    "expires_at": now + lease_seconds,
                    "card_id": card_id,
                    "now": now,
                },
            ).fetchall()
            if not rows:
                return None
            card = self._card(rows[0])
            db.execute(
                """
                INSERT INTO runs
                    (run_id, card_id, role_id, claimed_at, provider, profile, model, role_version, model_tier)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    card_id,
                    card["role_id"],
                    now,
                    provider,
                    profile,
                    model,
                    role_version,
                    model_tier,
                ),
            )
            self._transition(db, card_id, run_id, "queued", "claimed", now)
            card["token_budget"] = budget
            return card

    @staticmethod
    def _dispatch_budget(
        db: sqlite3.Connection, card_id: str, limits: Limits, now: float
    ) -> int:
        tokens = """COALESCE(cached_input_tokens, 0) + COALESCE(uncached_input_tokens, 0)
                    + COALESCE(output_tokens, 0)"""
        card_spent = db.execute(
            f"SELECT COALESCE(SUM({tokens}), 0) FROM runs WHERE card_id = ?", (card_id,)
        ).fetchone()[0]
        day_spent = db.execute(
            f"""SELECT COALESCE(SUM(spent), 0) FROM (
                SELECT {tokens} AS spent FROM runs WHERE recorded_at >= ?
                UNION ALL SELECT {tokens} FROM interactive_runs WHERE finished_at >= ?
            )""",
            (now // 86400 * 86400,) * 2,
        ).fetchone()[0]
        card_left = limits.tokens_per_card - card_spent
        day_left = limits.tokens_per_day - day_spent
        reason = None
        if card_left <= 0:
            reason = "card_token_budget"
        elif day_left <= 0:
            reason = "daily_token_budget"
        db.execute(
            "UPDATE cards SET dispatch_hold = ? WHERE id = ? AND state = 'queued'"
            " AND dispatch_hold IS NOT ?",
            (reason, card_id, reason),
        )
        return int(min(card_left, day_left))

    @contextmanager
    def watch(self) -> Iterator[sqlite3.Connection]:
        """Keep a connection open to observe other connections' commits via data_version."""
        with self._connect() as db:
            yield db

    def refresh_budget_holds(self, limits: Limits) -> None:
        with self._write() as db:
            now = time()
            for row in db.execute(
                "SELECT id FROM cards WHERE state = 'queued' AND dispatch_hold IS NOT NULL"
            ).fetchall():
                self._dispatch_budget(db, row["id"], limits, now)

    @staticmethod
    def _require(
        db: sqlite3.Connection,
        card_id: str,
        *states: State,
    ) -> sqlite3.Row:
        row = db.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
        if row is None:
            raise KeyError(card_id)
        if row["state"] not in states:
            raise InvalidTransition(
                f"{card_id} is {row['state']}; expected {' or '.join(states)}"
            )
        return cast(sqlite3.Row, row)

    def _require_run(
        self,
        db: sqlite3.Connection,
        card_id: str,
        state: State,
        run_id: str,
        now: float,
    ) -> sqlite3.Row:
        row = self._require(db, card_id, state)
        if run_id != row["run_id"]:
            raise InvalidTransition(f"{card_id} belongs to another run")
        if state == "claimed" and row["lease_expires_at"] <= now:
            raise InvalidTransition(f"{card_id} has an expired lease")
        return row

    def _move(
        self,
        db: sqlite3.Connection,
        row: sqlite3.Row,
        state: State,
        now: float,
        *,
        reason: str | None = None,
        lesson: str | None = None,
        body: str | None = None,
        waiting: bool = False,
        reset_at: float | None = None,
    ) -> Card:
        updated = db.execute(
            """
            UPDATE cards SET state = ?, run_id = ?, lease_expires_at = NULL,
                body = COALESCE(?, body), waiting_capacity = ?, capacity_reset_at = ?
            WHERE id = ? RETURNING *
            """,
            (
                state,
                row["run_id"] if state == "in_review" else None,
                body,
                waiting,
                reset_at,
                row["id"],
            ),
        ).fetchall()[0]
        self._transition(
            db,
            row["id"],
            row["run_id"],
            row["state"],
            state,
            now,
            reason=reason,
            lesson=lesson,
        )
        return self._card(updated)

    def complete(self, card_id: str, run_id: str) -> Card:
        """Submit a run for acceptance checks."""
        with self._write() as db:
            now = time()
            row = self._require_run(db, card_id, "claimed", run_id, now)
            return self._move(db, row, "in_review", now)

    def review(
        self, card_id: str, run_id: str, *, review_skipped: bool = False
    ) -> Card:
        """Accept a submitted run and mark the card done."""
        with self._write() as db:
            now = time()
            row = self._require_run(db, card_id, "in_review", run_id, now)
            db.execute(
                "UPDATE cards SET review_skipped = ? WHERE id = ?",
                (review_skipped, card_id),
            )
            return self._move(db, row, "done", now)

    def block_review(self, card_id: str, run_id: str, *, reason: str) -> Card:
        with self._write() as db:
            now = time()
            row = self._require_run(db, card_id, "in_review", run_id, now)
            return self._move(db, row, "blocked", now, reason=reason)

    def reject(
        self, card_id: str, run_id: str, *, reason: str, lesson: dict[str, Any]
    ) -> Card:
        if not reason.strip():
            raise ValueError("A rejection requires a reason")
        validate_lesson(lesson)
        if lesson["source_card"] != card_id:
            raise ValueError("lesson.source_card must identify the rejected card")
        with self._write() as db:
            now = time()
            row = self._require_run(db, card_id, "in_review", run_id, now)
            body = json.loads(row["body"])
            body["retry_count"] += 1
            body["rejections"].append(reason)
            body["lesson"] = lesson
            state: State = (
                "blocked" if body["retry_count"] > self.max_retries else "queued"
            )
            return self._move(
                db,
                row,
                state,
                now,
                reason=reason,
                lesson=json.dumps(lesson, ensure_ascii=False),
                body=json.dumps(body, ensure_ascii=False),
            )

    def requeue_no_penalty(
        self,
        card_id: str,
        run_id: str,
        *,
        reason: TemporaryFailure,
        retry_at: float | None = None,
    ) -> Card:
        if reason not in ("auth", "quota", "session_busy"):
            raise ValueError(f"Invalid temporary failure: {reason}")
        with self._write() as db:
            now = time()
            row = self._require_run(db, card_id, "claimed", run_id, now)
            return self._move(
                db,
                row,
                "queued",
                now,
                reason=reason,
                waiting=retry_at is not None,
                reset_at=retry_at,
            )

    def waiting_capacity(
        self, card_id: str, *, reset_at: float | None, run_id: str | None = None
    ) -> Card:
        """Defer a queued card, or requeue its active run without penalty."""
        if reset_at is not None and not math.isfinite(reset_at):
            raise ValueError("reset_at must be finite when known")
        with self._write() as db:
            now = time()
            if run_id is not None:
                row = self._require_run(db, card_id, "claimed", run_id, now)
                return self._move(
                    db,
                    row,
                    "queued",
                    now,
                    reason="waiting_capacity",
                    waiting=True,
                    reset_at=reset_at,
                )
            self._require(db, card_id, "queued")
            rows = db.execute(
                """
                UPDATE cards SET waiting_capacity = 1, capacity_reset_at = ? WHERE id = ?
                RETURNING *
                """,
                (reset_at, card_id),
            ).fetchall()
            return self._card(rows[0])

    def clear_waiting_capacity(self, card_id: str) -> Card:
        """Make a queued card eligible when capacity returns before a known reset."""
        with self._write() as db:
            self._require(db, card_id, "queued")
            rows = db.execute(
                """
                UPDATE cards SET waiting_capacity = 0, capacity_reset_at = NULL WHERE id = ?
                RETURNING *
                """,
                (card_id,),
            ).fetchall()
            return self._card(rows[0])

    def reclaim_expired_leases(self) -> builtins.list[str]:
        with self._write() as db:
            now = time()
            expired = db.execute(
                """
                SELECT * FROM cards WHERE state = 'claimed' AND lease_expires_at <= ?
                ORDER BY lease_expires_at, id
                """,
                (now,),
            ).fetchall()
            for row in expired:
                self._move(db, row, "queued", now, reason="lease_expired")
            return [row["id"] for row in expired]

    def block(self, card_id: str, *, reason: str) -> Card:
        if not reason.strip():
            raise ValueError("Blocking requires a reason")
        with self._write() as db:
            now = time()
            row = self._require(db, card_id, "queued", "claimed", "in_review")
            return self._move(db, row, "blocked", now, reason=reason)

    def unblock(self, card_id: str) -> Card:
        with self._write() as db:
            now = time()
            row = self._require(db, card_id, "blocked")
            return self._move(db, row, "queued", now)

    def set_stopped(self, stopped: bool = True) -> None:
        with self._write() as db:
            db.execute("UPDATE board_settings SET stopped = ? WHERE id = 1", (stopped,))

    def is_stopped(self) -> bool:
        with self._connect() as db:
            return bool(
                db.execute(
                    "SELECT stopped FROM board_settings WHERE id = 1"
                ).fetchone()[0]
            )

    def set_review_enabled(self, enabled: bool) -> None:
        with self._write() as db:
            db.execute(
                "UPDATE board_settings SET review_enabled = ? WHERE id = 1", (enabled,)
            )

    def review_enabled(self) -> bool:
        with self._connect() as db:
            enabled = db.execute(
                "SELECT review_enabled FROM board_settings WHERE id = 1"
            ).fetchone()[0]
            return self.review_default if enabled is None else bool(enabled)

    def start_review_run(
        self,
        card_id: str,
        executor_run: str,
        *,
        limits: Limits,
        review_input: str,
        log: RunLog,
    ) -> tuple[str, int] | None:
        with self._write() as db:
            now = time()
            row = self._require_run(db, card_id, "in_review", executor_run, now)
            # The Runner holds the card lock. Any unfinished reviewer is orphaned.
            db.execute(
                """UPDATE runs SET recorded_at = ?, error_kind = 'other'
                   WHERE review_of = ? AND recorded_at IS NULL""",
                (now, executor_run),
            )
            budget = self._dispatch_budget(db, card_id, limits, now)
            if budget <= 0:
                return None
            run_id = uuid4().hex
            db.execute(
                """INSERT INTO runs
                   (run_id, card_id, role_id, claimed_at, phase, review_of, review_input,
                    provider, profile, model, model_tier, cli_version, role_version)
                   VALUES (?, ?, ?, ?, 'review', ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    card_id,
                    self._card(row)["role_id"],
                    now,
                    executor_run,
                    review_input,
                    log.provider,
                    log.profile,
                    log.model,
                    log.model_tier,
                    log.cli_version,
                    log.role_version,
                ),
            )
            return run_id, budget

    def history(self, card_id: str) -> builtins.list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM transitions WHERE card_id = ? ORDER BY id", (card_id,)
            )
            return [
                {
                    **dict(row),
                    "lesson": json.loads(row["lesson"]) if row["lesson"] else None,
                }
                for row in rows
            ]

    def lane_has_run(self, lane: str) -> bool:
        """Whether a lane has a recorded execution beyond a temporary dispatch failure."""
        with self._connect() as db:
            return db.execute(
                """SELECT 1 FROM cards JOIN runs ON runs.card_id = cards.id
                   WHERE json_extract(cards.body, '$.lane_id') = ?
                     AND runs.phase = 'execute' AND runs.recorded_at IS NOT NULL
                     AND runs.base_head IS NOT NULL
                     AND (runs.error_kind IS NULL
                          OR runs.error_kind NOT IN ('auth', 'quota', 'session_busy'))
                   LIMIT 1""",
                (lane,),
            ).fetchone() is not None

    def record_run(
        self, run_id: str, log: RunLog, *, review_result: dict[str, Any] | None = None
    ) -> None:
        """Save observed results of a claimed run, independently of its card's current state."""
        with self._write() as db:
            self._record_log(db, "runs", "recorded_at", run_id, log, review_result)

    def _record_log(
        self, db: sqlite3.Connection, table: str, end: str, run_id: str, log: RunLog,
        review_result: dict[str, Any] | None = None,
    ) -> None:
        fields = asdict(log)
        del fields["skills"]
        fields["retrieval"] = json.dumps(log.retrieval, ensure_ascii=False)
        if review_result is not None:
            fields["review_result"] = json.dumps(review_result, ensure_ascii=False)
        for field in _USAGE_JSON_COLUMNS:
            if fields[field] is not None:
                fields[field] = json.dumps(fields[field])
        assignments = ", ".join(f"{name} = :{name}" for name in fields)
        result = db.execute(
            f"UPDATE {table} SET {assignments}, {end} = :now WHERE run_id = :run_id",
            {**fields, "run_id": run_id, "now": time()},
        )
        if not result.rowcount:
            raise KeyError(run_id)
        for skill in log.skills:
            self._append_skill(db, table, run_id, skill)

    def prepare_run(self, card_id: str, run_id: str, base_head: str) -> None:
        with self._write() as db:
            self._require_run(db, card_id, "claimed", run_id, time())
            db.execute(
                "UPDATE runs SET base_head = ? WHERE run_id = ?", (base_head, run_id)
            )

    def submit_result(
        self, card_id: str, run_id: str, submission: dict[str, Any]
    ) -> None:
        with self._write() as db:
            self._require_run(db, card_id, "claimed", run_id, time())
            db.execute(
                "UPDATE runs SET submission = ? WHERE run_id = ?",
                (json.dumps(submission, ensure_ascii=False), run_id),
            )

    def start_interactive(self, role_id: str, provider: str) -> str:
        run_id = uuid4().hex
        with self._write() as db:
            db.execute(
                """INSERT INTO interactive_runs (run_id, role_id, provider, started_at)
                   VALUES (?, ?, ?, ?)""",
                (run_id, role_id, provider, time()),
            )
        return run_id

    def finish_interactive(self, run_id: str, exit_code: int) -> None:
        with self._write() as db:
            db.execute(
                "UPDATE interactive_runs SET finished_at = ?, exit_code = ? WHERE run_id = ?",
                (time(), exit_code, run_id),
            )

    def begin_chat(self, lane: str, text: str) -> tuple[int, str]:
        """Start a turn while holding the OS lock for this lane."""
        with self._write() as db:
            self._recover_chat(db, lane)
            run_id = uuid4().hex
            now = time()
            db.execute(
                """INSERT INTO interactive_runs (run_id, role_id, provider, started_at)
                   VALUES (?, 'orchestrator', 'unknown', ?)""",
                (run_id, now),
            )
            turn = db.execute(
                """INSERT INTO chat_messages (lane, role, text, at, run_id, status)
                   VALUES (?, 'user', ?, ?, ?, 'running') RETURNING turn""",
                (lane, text, now, run_id),
            ).fetchone()[0]
            return turn, run_id

    @staticmethod
    def _recover_chat(db: sqlite3.Connection, lane: str) -> None:
        db.execute(
            """UPDATE interactive_runs SET finished_at = ?, exit_code = 1
               WHERE run_id IN (SELECT run_id FROM chat_messages
                                WHERE lane = ? AND status = 'running')""",
            (time(), lane),
        )
        db.execute(
            "UPDATE chat_messages SET status = 'error' WHERE lane = ? AND status = 'running'",
            (lane,),
        )

    def recover_chat(self, lane: str) -> None:
        with self._write() as db:
            self._recover_chat(db, lane)

    def chat_provider(
        self, run_id: str, provider: str, *, profile: str | None = None,
        model: str | None = None, effort: str | None = None,
    ) -> None:
        with self._write() as db:
            db.execute(
                """UPDATE interactive_runs SET provider = ?, profile = ?, model = ?, effort = ?
                   WHERE run_id = ?""",
                (provider, profile, model, effort, run_id),
            )

    def finish_chat(
        self, lane: str, turn: int, run_id: str, status: str, text: str,
        log: RunLog, session_key: tuple[str, ...] | None,
    ) -> None:
        with self._write() as db:
            run = db.execute(
                """SELECT provider, profile, model, effort, retrieval FROM interactive_runs
                   WHERE run_id = ?""", (run_id,)
            ).fetchone()
            if db.execute(
                "SELECT stop_requested FROM chat_messages WHERE turn = ?", (turn,)
            ).fetchone()[0]:
                status, session_key = "stopped", None
            fields = asdict(log)
            for key in ("provider", "profile", "model", "effort"):
                if fields[key] is None:
                    fields[key] = run[key]
            fields["retrieval"] = (*json.loads(run["retrieval"] or "[]"), *log.retrieval)
            self._record_log(db, "interactive_runs", "finished_at", run_id, RunLog(**fields))
            db.execute(
                "UPDATE chat_messages SET status = ?, session_key = ? WHERE turn = ?",
                (status, json.dumps(session_key) if session_key else None, turn),
            )
            if status == "ok":
                db.execute(
                    """INSERT INTO chat_messages (lane, role, text, at, run_id, reply_to)
                       VALUES (?, 'orchestrator', ?, ?, ?, ?)""",
                    (lane, text, time(), run_id, turn),
                )
                db.execute("DELETE FROM chat_handoffs WHERE lane = ?", (lane,))

    def chat_rows(self, lane: str, after: int = 0) -> builtins.list[dict[str, Any]]:
        with self._connect() as db:
            return [dict(row) for row in db.execute(
                """SELECT m.*, r.provider, r.profile, r.model, r.effort
                   FROM chat_messages AS m JOIN interactive_runs AS r
                   ON m.run_id = r.run_id WHERE m.lane = ? AND m.turn > ? ORDER BY m.turn""",
                (lane, after),
            )]

    def chat_turn(self, lane: str, turn: int) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                """SELECT m.*, reply.text AS reply, r.provider, r.profile, r.model, r.effort
                   FROM chat_messages AS m JOIN interactive_runs AS r ON m.run_id = r.run_id
                   LEFT JOIN chat_messages AS reply ON reply.reply_to = m.turn
                   WHERE m.lane = ? AND m.turn = ? AND m.role = 'user'""",
                (lane, turn),
            ).fetchone()
            return dict(row) if row else None

    def chat_cards(self, run_id: str) -> builtins.list[dict[str, Any]]:
        with self._connect() as db:
            return [dict(row) for row in db.execute(
                """SELECT c.id, substr(c.title, 1, 120) AS title, c.state
                   FROM chat_cards AS l JOIN cards AS c ON c.id = l.card_id
                   WHERE l.run_id = ? ORDER BY l.rowid""",
                (run_id,),
            )]

    def stop_chat(self, lane: str) -> bool:
        with self._write() as db:
            return bool(db.execute(
                "UPDATE chat_messages SET stop_requested = 1 WHERE lane = ? AND status = 'running'",
                (lane,),
            ).rowcount)

    def chat_cancelled(self, lane: str, turn: int) -> bool:
        with self._connect() as db:
            row = db.execute(
                "SELECT stop_requested FROM chat_messages WHERE lane = ? AND turn = ?",
                (lane, turn),
            ).fetchone()
            return row is None or bool(row[0])

    def chat_handoff(self, lane: str, summary: str | None = None) -> str | None:
        with self._write() as db:
            if summary is not None:
                db.execute(
                    """INSERT INTO chat_handoffs VALUES (?, ?)
                       ON CONFLICT (lane) DO UPDATE SET summary = excluded.summary""",
                    (lane, summary),
                )
                return summary
            row = db.execute("SELECT summary FROM chat_handoffs WHERE lane = ?", (lane,)).fetchone()
            return row[0] if row else None

    def record_skill(
        self, role_id: str, run_id: str, skill: dict[str, Any], *, card_id: str | None
    ) -> None:
        with self._write() as db:
            if card_id is not None:
                row = self._require_run(db, card_id, "claimed", run_id, time())
                if json.loads(row["body"])["role_id"] != role_id:
                    raise PermissionError("Run belongs to another role")
                table = "runs"
            else:
                active = db.execute(
                    """SELECT 1 FROM interactive_runs
                       WHERE run_id = ? AND role_id = ? AND finished_at IS NULL""",
                    (run_id, role_id),
                ).fetchone()
                if active is None:
                    raise PermissionError(
                        "Interactive run is inactive or belongs to another role"
                    )
                table = "interactive_runs"
            self._append_skill(db, table, run_id, skill)

    @staticmethod
    def _append_skill(
        db: sqlite3.Connection, table: str, run_id: str, skill: dict[str, Any]
    ) -> None:
        skills = json.loads(
            db.execute(
                f"SELECT skills FROM {table} WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
        )
        if skill not in skills:
            skills.append(skill)
            db.execute(
                f"UPDATE {table} SET skills = ? WHERE run_id = ?",
                (json.dumps(skills, ensure_ascii=False), run_id),
            )

    @staticmethod
    def _run(row: sqlite3.Row) -> dict[str, Any]:
        return {
            **dict(row),
            "resumed": bool(row["resumed"]),
            "forked": bool(row["forked"]),
            "read_only": bool(row["read_only"]),
            "skills": json.loads(row["skills"]),
            "retrieval": json.loads(row["retrieval"]),
            "submission": json.loads(row["submission"]) if row["submission"] else None,
            "review_result": json.loads(row["review_result"])
            if row["review_result"]
            else None,
            **{
                field: json.loads(row[field]) if row[field] else None
                for field in _USAGE_JSON_COLUMNS
            },
        }

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            return self._run(row) if row is not None else None

    def runs_for_card(self, card_id: str) -> builtins.list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM runs WHERE card_id = ? ORDER BY claimed_at, run_id",
                (card_id,),
            )
            return [self._run(row) for row in rows]

    def active_runs(self) -> builtins.list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                """SELECT runs.*, cards.state FROM cards JOIN runs
                     ON (cards.run_id = runs.review_of AND runs.recorded_at IS NULL)
                       OR (cards.run_id = runs.run_id AND NOT EXISTS (
                         SELECT 1 FROM runs AS reviews
                         WHERE reviews.review_of = cards.run_id AND reviews.recorded_at IS NULL
                       ))
                   ORDER BY claimed_at, runs.run_id"""
            )
            return [self._run(row) for row in rows]

    def observed_models(self) -> dict[str, builtins.list[str]]:
        """List models observed in successful runs, grouped by provider."""
        with self._connect() as db:
            models: dict[str, builtins.list[str]] = {}
            for provider, model in db.execute(
                """SELECT DISTINCT provider, model FROM runs
                   WHERE recorded_at IS NOT NULL AND exit_code = 0 AND error_kind IS NULL
                     AND provider IS NOT NULL AND model IS NOT NULL
                   ORDER BY provider, model"""
            ):
                models.setdefault(provider, []).append(model)
            return models

    def measured_runs(self, since: float) -> builtins.list[dict[str, Any]]:
        with self._connect() as db:
            return [
                {
                    **dict(row),
                    **{
                        field: json.loads(row[field]) if row[field] else None
                        for field in _PHASE_TOKEN_COLUMNS
                    },
                }
                for row in db.execute(
                    """SELECT role_id, provider, claimed_at, cached_input_tokens,
                          uncached_input_tokens, output_tokens, explore_tokens,
                          modify_tokens, first_edit_at FROM runs
                   WHERE claimed_at >= ? AND recorded_at IS NOT NULL
                   UNION ALL SELECT role_id, provider, started_at, cached_input_tokens,
                          uncached_input_tokens, output_tokens, explore_tokens,
                          modify_tokens, first_edit_at FROM interactive_runs
                   WHERE started_at >= ? AND finished_at IS NOT NULL
                     AND role_version IS NOT NULL""",
                    (since, since),
                )
            ]

    def index_snapshot(
        self, card_id: str | None = None
    ) -> tuple[
        builtins.list[Card], builtins.list[dict[str, Any]], builtins.list[dict[str, Any]]
    ]:
        """Read the board records used to derive knowledge documents in one snapshot."""
        with self._connect() as db:
            db.execute("BEGIN")
            cards_where = " WHERE id = ?" if card_id is not None else ""
            related_where = " WHERE card_id = ?" if card_id is not None else ""
            params = (card_id,) if card_id is not None else ()
            cards = [
                self._card(row)
                for row in db.execute("SELECT * FROM cards" + cards_where, params)
            ]
            transitions = [
                {
                    **dict(row),
                    "lesson": json.loads(row["lesson"]) if row["lesson"] else None,
                }
                for row in db.execute(
                    "SELECT id, card_id, run_id, to_state, occurred_at, reason, lesson"
                    " FROM transitions" + related_where + " ORDER BY id",
                    params,
                )
            ]
            runs = [
                {
                    **dict(row),
                    "submission": json.loads(row["submission"])
                    if row["submission"] else None,
                }
                for row in db.execute(
                    "SELECT run_id, card_id, claimed_at, submission FROM runs" + related_where,
                    params,
                )
            ]
            return cards, transitions, runs

    def release_dispatch(self, card_id: str, run_id: str, *, reason: str) -> None:
        """Return an unstarted or interrupted claim without recording a rejection."""
        with self._write() as db:
            now = time()
            row = self._require_run(db, card_id, "claimed", run_id, now)
            self._move(db, row, "queued", now, reason=reason)

    def record_merge(
        self, card_id: str, run_id: str, *, progress: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        with self._write() as db:
            self._require_run(db, card_id, "in_review", run_id, time())
            self._ensure_columns(db, "runs", {
                "merge_progress": "TEXT", "merged_sha": "TEXT", "merge_error": "TEXT",
            })
            db.execute(
                "UPDATE runs SET merge_progress = ?, merge_error = ? WHERE run_id = ?",
                (json.dumps(progress) if progress is not None else None, error, run_id),
            )

    def finish_merge(
        self, card_id: str, run_id: str, sha: str, *, review_skipped: bool,
    ) -> Card:
        with self._write() as db:
            now = time()
            row = self._require_run(db, card_id, "in_review", run_id, now)
            self._ensure_columns(db, "transitions", {"merged_sha": "TEXT"})
            db.execute("UPDATE cards SET review_skipped = ? WHERE id = ?", (review_skipped, card_id))
            db.execute(
                "UPDATE runs SET merged_sha = ?, merge_progress = NULL, merge_error = NULL"
                " WHERE run_id = ?", (sha, run_id),
            )
            card = self._move(db, row, "done", now)
            db.execute(
                "UPDATE transitions SET merged_sha = ? WHERE card_id = ? AND run_id = ?"
                " AND to_state = 'done'", (sha, card_id, run_id),
            )
            return card

    def record_retrieval(
        self, role_id: str, run_id: str, entry: dict[str, Any], *, card_id: str | None
    ) -> None:
        """Append a query to an active role's run log, including interactive runs."""
        with self._write() as db:
            if card_id is not None:
                card = self._require_run(db, card_id, "claimed", run_id, time())
                if self._card(card)["role_id"] != role_id:
                    raise PermissionError("Run belongs to another role")
                table = "runs"
            else:
                self._ensure_columns(
                    db, "interactive_runs", {"retrieval": "TEXT NOT NULL DEFAULT '[]'"}
                )
                table = "interactive_runs"
            row = db.execute(
                f"SELECT retrieval FROM {table} WHERE run_id = ? AND role_id = ? AND "
                + (
                    "recorded_at IS NULL" if card_id is not None else "finished_at IS NULL"
                ),
                (run_id, role_id),
            ).fetchone()
            if row is None:
                raise PermissionError("Run is inactive or belongs to another role")
            entries = json.loads(row["retrieval"] or "[]")
            entries.append(entry)
            db.execute(
                f"UPDATE {table} SET retrieval = ? WHERE run_id = ?",
                (json.dumps(entries, ensure_ascii=False), run_id),
            )

    def unblock_by_human(self, card_id: str, *, note: str | None = None) -> Card:
        """Requeue a blocked card for a person, keeping retry_count and recording the note."""
        with self._write() as db:
            now = time()
            row = self._require(db, card_id, "blocked")
            return self._move(db, row, "queued", now, reason=note or None)
