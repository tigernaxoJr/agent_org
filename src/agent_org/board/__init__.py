"""SQLite storage for the Runner and the future board MCP server."""

import builtins
import json
import math
import re
import sqlite3
from collections.abc import Callable, Container, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from itertools import count
from pathlib import Path
from threading import Lock
from time import monotonic, sleep, time
from typing import Any, Literal, Self, cast
from uuid import uuid4

from jsonschema import ValidationError

from agent_org.artifacts import QUOTA_HOLD
from agent_org.board.schedules import ScheduleStore
from agent_org.config import Limits, RunnerConfig
from agent_org.validation import (
    card_error,
    valid_card_id,
    validate_card,
    validate_lesson,
)

type State = Literal["queued", "claimed", "in_review", "done", "blocked", "cancelled"]
type Card = dict[str, Any]
type TemporaryFailure = Literal["auth", "quota", "session_busy"]

_BUSY_TIMEOUT_MS = 5000
# How often in a row a refused login or a used-up quota sends a card back without counting.
MAX_FREE_REQUEUES = 4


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
_TOKENS = """COALESCE(cached_input_tokens, 0) + COALESCE(uncached_input_tokens, 0)
             + COALESCE(output_tokens, 0)"""
MAX_TURN = 2**63 - 1  # What SQLite can hold.
_UNFINISHED = "('queued', 'claimed', 'in_review', 'blocked')"
# The cards that a queued row of ``cards`` still waits for. A cancelled one holds nothing back.
_WAITING_FOR = f"""FROM json_each(cards.body, '$.depends_on') AS need
    JOIN cards AS earlier ON earlier.id = need.value
    WHERE cards.state = 'queued' AND earlier.state IN {_UNFINISHED}"""
# Whether transition t ended the review of run r without a verdict. A rejection has a lesson and
# needs the executor again, and so does a run that asked for help.
_UNJUDGED = """(t.from_state = 'in_review' AND t.lesson IS NULL AND r.exit_code = 0 AND r.error_kind IS NULL
    AND COALESCE(json_extract(r.submission, '$.outcome'), 'done') != 'blocked')"""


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
        self._watcher: tuple[str, sqlite3.Connection] | None = None
        self._watcher_lock = Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            self._enable_wal(db)
            schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
            self._add_columns(db, schema)
            self._add_cancelled(db, schema)
            db.executescript(f"BEGIN IMMEDIATE;\n{schema}\nCOMMIT;")
            # Work that ended before this moment must not all ask to be reviewed.
            with db:
                db.execute("INSERT OR IGNORE INTO request_acceptances VALUES ('', ?)", (time(),))

    @classmethod
    def from_config(cls, config: RunnerConfig) -> Self:
        return cls(
            config.board_path,
            max_retries=config.limits.max_retries,
            review_default=config.review_enabled,
        )

    @property
    def schedules(self) -> ScheduleStore:
        return ScheduleStore(self)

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

    @staticmethod
    def _add_cancelled(db: sqlite3.Connection, schema: str) -> None:
        """Rebuild the cards of an older board, because SQLite cannot change a CHECK."""
        table = db.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'cards'").fetchone()
        if table is None or "'cancelled'" in table[0]:
            return
        columns = ", ".join(row["name"] for row in db.execute("PRAGMA table_info(cards)"))
        db.executescript(f"""
            PRAGMA foreign_keys = OFF;
            PRAGMA legacy_alter_table = ON; -- The other tables keep referring to "cards".
            BEGIN IMMEDIATE;
            ALTER TABLE cards RENAME TO cards_before;
            DROP INDEX IF EXISTS card_leases;
            DROP INDEX IF EXISTS cards_by_state;
            {schema}
            INSERT INTO cards (rowid, {columns}) SELECT rowid, {columns} FROM cards_before;
            DROP TABLE cards_before;
            COMMIT;
            PRAGMA legacy_alter_table = OFF;
            PRAGMA foreign_keys = ON;
        """)

    @staticmethod
    def _add_columns(db: sqlite3.Connection, schema: str) -> None:
        """Give the tables of an older board the columns that were added since."""
        with closing(sqlite3.connect(":memory:")) as current:
            current.executescript(schema)
            tables = [name for (name,) in current.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
            wanted = {name: current.execute(f"PRAGMA table_info({name})").fetchall() for name in tables}
        with db:
            db.execute("BEGIN IMMEDIATE")  # Another process may be opening the same board.
            for table, columns in wanted.items():
                present = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                for _, name, kind, required, default, _ in columns if present else ():
                    if name in present:
                        continue
                    if required and default is None:
                        raise RuntimeError(
                            "這個執行資料是太舊的版本建立的，無法升級。"
                            "請在設定頁建立新的執行資料，或先用建立它的版本開啟。"
                        )
                    db.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {kind}"
                        + (f" NOT NULL DEFAULT {default}" if required else "")
                    )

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
        if row["branch"]:
            body["branch"] = row["branch"]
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

    def create_card(
        self, card: Card, *, run_id: str | None = None, card_id: str | None = None,
        check: Callable[[Card], None] | None = None,
    ) -> Card:
        """Queue a card, numbering it when it has no id.

        run_id is the run that opens it and card_id the card which that run executes.
        check raises ValueError for a valid card that nobody could work on.
        """
        with self._write() as db:
            project = self._card_author(db, run_id, card_id)
            created = self._create_card(db, card, project)
            self._check_scope(created)
            if check:
                check(created)
            self._link_origin(db, created["id"], run_id, card_id)
            return created

    def create_cards(
        self, cards: Sequence[Card], *, run_id: str | None = None, card_id: str | None = None,
        check: Callable[[Card], None] | None = None,
    ) -> builtins.list[dict[str, str]]:
        """Queue a batch in which ids only name the cards to each other.

        An id that is missing, malformed or taken becomes the next number, and references
        within the batch follow it, where depends_on may only name earlier cards. An invalid
        card does not stop the others. Returns {"id": ...} or {"error": ...} for each, in order.
        """
        with self._write() as db:
            project = self._card_author(db, run_id, card_id)
            results: builtins.list[dict[str, str]] = []
            created: builtins.list[Card] = []
            names: dict[str, str | None] = {}
            for card in cards:
                name = card.get("id")
                fields = {key: value for key, value in card.items() if key != "id"}
                actual: str | None = None
                taken = {row["id"] for row in results if "id" in row}
                try:
                    self._check_new_card(fields, project)
                    self._check_scope(fields)
                    if check:
                        check(fields)
                    if needs := fields.get("depends_on"):
                        needs = [names.get(name) or name for name in needs]
                        fields["depends_on"] = needs
                        self._check_needs(db, needs, project, taken)
                except ValidationError as error:
                    results.append({"error": card_error(error)})
                except ValueError as error:
                    results.append({"error": str(error)})
                else:
                    if valid_card_id(name) and name not in taken and not db.execute(
                        "SELECT 1 FROM cards WHERE id = ?", (name,)
                    ).fetchone():
                        actual = str(name)
                    else:
                        actual = self._next_card_id(db, taken)
                    results.append({"id": actual})
                    created.append({**fields, "id": actual})
                if isinstance(name, str):
                    names.setdefault(name, actual)
            for card in created:
                related = [names.get(ref, ref) for ref in card["context"]["related_cards"]]
                card["context"] = {
                    **card["context"], "related_cards": [ref for ref in related if ref is not None],
                }
                self._create_card(db, card, project)
                self._link_origin(db, card["id"], run_id, card_id)
            return results

    def _card_author(
        self, db: sqlite3.Connection, run_id: str | None, card_id: str | None
    ) -> str | None:
        """Check that a run may still open cards. Return the project it is limited to."""
        if card_id is not None:
            row = self._require_run(db, card_id, "claimed", run_id, time())
            return cast(str, json.loads(row["body"])["project"])
        if run_id is not None and not db.execute(
            "SELECT 1 FROM interactive_runs WHERE run_id = ? AND finished_at IS NULL", (run_id,)
        ).fetchone():
            raise PermissionError("Only an active run can change the board")
        return None

    @staticmethod
    def _next_card_id(db: sqlite3.Connection, taken: Container[str] = ()) -> str:
        # Longer numbers are left out because they would overflow SQLite's integers.
        last = db.execute(
            """SELECT COALESCE(MAX(CAST(substr(id, 3) AS INTEGER)), 0) FROM cards
               WHERE id GLOB 'T-[0-9]*' AND substr(id, 3) NOT GLOB '*[^0-9]*'
                 AND length(id) <= 17"""
        ).fetchone()[0]
        return next(
            card_id for number in count(last + 1) if (card_id := f"T-{number:04d}") not in taken
        )

    def _link_origin(
        self, db: sqlite3.Connection, created: str, run_id: str | None, parent: str | None,
    ) -> None:
        if parent is not None:
            db.execute("INSERT OR IGNORE INTO card_parents VALUES (?, ?)", (created, parent))
        elif run_id is not None:
            self._link_chat_card(db, run_id, created)

    @staticmethod
    def _link_chat_card(db: sqlite3.Connection, run_id: str, card_id: str) -> None:
        db.execute(
            """INSERT OR IGNORE INTO chat_cards SELECT ?, ?
               WHERE EXISTS (SELECT 1 FROM chat_messages
                             WHERE run_id = ? AND status = 'running')""",
            (run_id, card_id, run_id),
        )

    @staticmethod
    def _check_scope(card: Card) -> None:
        """Refuse a pattern that no file can match, before a run is spent on it.

        Only for what somebody enters now: a schedule from before this check has to go on.
        """
        for path in card["scope"]["paths"]:
            if path.startswith(("/", "\\", "!")) or ".." in re.split(r"[\\/]", path) or re.search("[{},]", path):
                raise ValueError(
                    f"scope.paths 的「{path}」不會符合任何檔案。請逐項填寫專案內的相對路徑，"
                    "例如 src/**，不要用開頭的 /、!、..、大括號或逗號。"
                )

    @staticmethod
    def _check_new_card(card: Card, project: str | None = None) -> None:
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
        if project is not None and card["project"] != project:
            raise ValueError(f"這次執行只能在專案 {project} 開卡")

    @staticmethod
    def _check_needs(
        db: sqlite3.Connection, needs: Sequence[str], project: str | None, batch: Container[str] = (),
    ) -> None:
        """Only cards that exist can come first, so the order can never become a circle."""
        for name in needs:
            if name in batch:
                continue
            row = db.execute(
                "SELECT state, json_extract(body, '$.project') AS project FROM cards WHERE id = ?", (name,)
            ).fetchone()
            if row is None:
                raise ValueError(f"depends_on 的任務 {name} 不存在。請先建立前面的任務，再建立等它的任務。")
            if row["state"] == "cancelled":
                raise ValueError(f"depends_on 的任務 {name} 已經取消。")
            if project not in (None, row["project"]):
                raise ValueError(f"depends_on 的任務 {name} 不屬於專案 {project}。")

    def _create_card(
        self, db: sqlite3.Connection, card: Card, project: str | None = None
    ) -> Card:
        self._check_new_card(card, project)
        self._check_needs(db, card.get("depends_on", ()), project)
        card_id = card["id"] if "id" in card else self._next_card_id(db)
        body = json.dumps(
            {**card, "id": card_id, "retry_count": 0, "rejections": []}, ensure_ascii=False
        )
        row = db.execute(
            "INSERT INTO cards (id, body, state) VALUES (?, ?, 'queued') RETURNING *",
            (card_id, body),
        ).fetchall()[0]
        self._transition(db, card_id, None, None, "queued", time())
        return self._card(row)

    def get(self, card_id: str) -> Card | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
            return self._card(row) if row is not None else None

    def list(self, *, state: State | None = None) -> list[Card]:
        """Cards in the order they were created."""
        with self._connect() as db:
            if state is None:
                rows = db.execute("SELECT * FROM cards ORDER BY rowid")
            else:
                rows = db.execute(
                    "SELECT * FROM cards WHERE state = ? ORDER BY rowid", (state,)
                )
            return [self._card(row) for row in rows]

    def startable(self) -> builtins.list[Card]:
        """Queued cards that do not wait for another card."""
        with self._connect() as db:
            return [self._card(row) for row in db.execute(
                f"""SELECT * FROM cards WHERE state = 'queued'
                    AND NOT EXISTS (SELECT 1 {_WAITING_FOR}) ORDER BY rowid"""
            )]

    def waiting_for(self, card_id: str) -> builtins.list[str]:
        """The unfinished cards that a queued card depends on."""
        with self._connect() as db:
            row = db.execute(
                f"SELECT (SELECT json_group_array(earlier.id) {_WAITING_FOR}) FROM cards WHERE id = ?", (card_id,)
            ).fetchone()
            return json.loads(row[0]) if row else []

    def recent_cards(
        self, *, state: State | None = None, project: str | None = None, limit: int = 50,
    ) -> builtins.list[Card]:
        """Cards newest first, without reading the whole board."""
        where: builtins.list[str] = []
        params: builtins.list[object] = []
        if state is not None:
            where.append("state = ?")
            params.append(state)
        if project is not None:
            where.append("json_extract(body, '$.project') = ?")
            params.append(project)
        condition = f"WHERE {' AND '.join(where)}" if where else ""
        with self._connect() as db:
            rows = db.execute(
                f"SELECT * FROM cards {condition} ORDER BY rowid DESC LIMIT ?", (*params, limit)
            )
            return [self._card(row) for row in rows]

    def board_cards(self, *, done_limit: int | None = 50) -> builtins.list[Card]:
        """What the board shows of each card, without reading the bodies.

        Unfinished cards come in creation order, then the last finished ones, newest last.
        Cancelled cards are only part of the full list.
        """
        fields = """id, title, kind, state, run_id, lease_expires_at, waiting_capacity,
            capacity_reset_at, dispatch_hold, review_skipped,
            json_extract(body, '$.project') AS project, json_extract(body, '$.role_id') AS role_id,
            json_extract(body, '$.model_tier') AS model_tier,
            json_extract(body, '$.retry_count') AS retry_count,
            json_array_length(body, '$.rejections') AS rejection_count,
            json_type(body, '$.lesson') IS NOT NULL AS has_lesson"""
        waiting = f"(SELECT json_group_array(earlier.id) {_WAITING_FOR}) AS waiting_for"
        with self._connect() as db:
            db.execute("BEGIN")
            rows = db.execute(
                f"SELECT {fields}, {waiting} FROM cards WHERE state IN {_UNFINISHED} ORDER BY rowid"
            ).fetchall()
            if done_limit is None:
                rows += db.execute(
                    f"SELECT {fields}, '[]' AS waiting_for FROM cards WHERE state = 'cancelled' ORDER BY rowid"
                )
            rows += db.execute(
                f"""SELECT {fields}, '[]' AS waiting_for FROM cards JOIN (
                        SELECT card_id, MAX(id) AS finished FROM transitions
                        WHERE to_state = 'done' GROUP BY card_id ORDER BY finished DESC LIMIT ?
                    ) ON card_id = id
                    WHERE state = 'done' ORDER BY finished""",
                (-1 if done_limit is None else done_limit,),
            ).fetchall()
        return [
            {
                **dict(row),
                **{key: bool(row[key]) for key in ("waiting_capacity", "review_skipped", "has_lesson")},
                "outcome": row["state"] if row["state"] in ("done", "blocked") else None,
                "waiting_for": json.loads(row["waiting_for"]),
            }
            for row in rows
        ]

    def card_summaries(
        self, *, state: State | None = None, project: str | None = None, limit: int = 50
    ) -> tuple[int, builtins.list[dict[str, Any]]]:
        """Count the matching cards and describe the first ones in one line each.

        Without a state, finished cards are left out. Queued cards come last.
        """
        where = f"state IN {_UNFINISHED}" if state is None else "state = :state"
        if project is not None:
            where += " AND json_extract(body, '$.project') = :project"
        params = {"state": state, "project": project, "limit": limit}
        with self._connect() as db:
            db.execute("BEGIN")
            total = db.execute(f"SELECT COUNT(*) FROM cards WHERE {where}", params).fetchone()[0]
            return total, [dict(row) for row in db.execute(
                f"""SELECT id, title, state, json_extract(body, '$.project') AS project,
                           json_extract(body, '$.role_id') AS role_id,
                           CASE WHEN state = 'blocked' THEN (
                                    SELECT substr(reason, 1, 300) FROM transitions
                                    WHERE card_id = cards.id AND to_state = 'blocked'
                                    ORDER BY transitions.id DESC LIMIT 1)
                                WHEN dispatch_hold IS NOT NULL THEN dispatch_hold
                                WHEN waiting_capacity THEN 'waiting_capacity'
                                WHEN state = 'queued' THEN (
                                    SELECT 'waiting_for ' || group_concat(earlier.id, ', ') {_WAITING_FOR})
                                END AS reason
                    FROM cards WHERE {where} ORDER BY state = 'queued', rowid DESC LIMIT :limit""",
                params,
            )]

    def card_counts(self) -> dict[str, int]:
        with self._connect() as db:
            counts = dict(db.execute("SELECT state, COUNT(*) FROM cards GROUP BY state").fetchall())
        return {state: counts.get(state, 0) for state in (
            "queued", "claimed", "in_review", "done", "blocked", "cancelled")}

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
                budget = self._apply_budget(
                    db, card_id, limits, self._card_spent(db, card_id), self._day_spent(db, now), now
                )
                if budget <= 0:
                    return None
                if (
                    db.execute(
                        "SELECT COUNT(*) FROM cards WHERE state IN ('claimed', 'in_review') AND dispatch_hold IS NOT ?",
                        (QUOTA_HOLD,),
                    ).fetchone()[0]
                    >= limits.max_concurrency
                ):
                    return None
            rows = db.execute(
                f"""
                UPDATE cards
                SET state = 'claimed', run_id = :run_id, lease_expires_at = :expires_at,
                    waiting_capacity = 0, capacity_reset_at = NULL, dispatch_hold = NULL
                WHERE id = :card_id AND state = 'queued'
                  AND (waiting_capacity = 0 OR capacity_reset_at <= :now)
                  AND (SELECT stopped FROM board_settings WHERE id = 1) = 0
                  AND NOT EXISTS (SELECT 1 {_WAITING_FOR})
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
    def _card_spent(db: sqlite3.Connection, card_id: str) -> int:
        """Tokens that a card used since a person last unblocked it."""
        return cast(int, db.execute(
            f"""SELECT COALESCE((SELECT SUM({_TOKENS}) FROM runs WHERE card_id = :id), 0)
                     - COALESCE((SELECT budget_base FROM cards WHERE id = :id), 0)""",
            {"id": card_id},
        ).fetchone()[0])

    @staticmethod
    def _day_spent(db: sqlite3.Connection, now: float) -> int:
        """Tokens of all runs that ended since midnight in the local time zone."""
        midnight = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0)
        return cast(int, db.execute(
            f"""SELECT COALESCE(SUM(spent), 0) FROM (
                SELECT {_TOKENS} AS spent FROM runs WHERE recorded_at >= :since
                UNION ALL SELECT {_TOKENS} FROM interactive_runs WHERE finished_at >= :since
            )""",
            {"since": midnight.timestamp()},
        ).fetchone()[0])

    def _apply_budget(
        self, db: sqlite3.Connection, card_id: str, limits: Limits,
        card_spent: int, day_spent: int, now: float,
    ) -> int:
        """Block or hold a queued card without budget. Return the tokens it may still use."""
        card_left = limits.tokens_per_card - card_spent
        day_left = limits.tokens_per_day - day_spent
        row = db.execute(
            "SELECT * FROM cards WHERE id = ? AND state = 'queued'", (card_id,)
        ).fetchone()
        if row is not None and card_left <= 0:
            # Only a person can give the card more, so it must not wait in the queue.
            self._move(
                db, row, "blocked", now, hold="card_token_budget",
                reason=f"這個任務已用 {card_spent:,} 個 token，達到單一任務上限 {limits.tokens_per_card:,}。"
                       "重新開始後會再給一份相同的額度。",
            )
        elif row is not None:
            hold = "daily_token_budget" if day_left <= 0 else None
            if row["dispatch_hold"] != hold:
                db.execute("UPDATE cards SET dispatch_hold = ? WHERE id = ?", (hold, card_id))
        return min(card_left, day_left)

    @contextmanager
    def watch(self) -> Iterator[sqlite3.Connection]:
        """Keep a connection open to observe other connections' commits via data_version."""
        with self._connect() as db:
            yield db

    def version(self) -> str:
        """A marker that changes with every commit to the board, for cheap change checks.

        It only compares with markers from the same Board object.
        """
        with self._watcher_lock:
            if self._watcher is None:
                db = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
                self._watcher = uuid4().hex[:8], db
            prefix, db = self._watcher
            return f"{prefix}-{db.execute('PRAGMA data_version').fetchone()[0]}"

    def close(self) -> None:
        """Release the file that version() keeps open. Windows cannot delete it before that."""
        with self._watcher_lock:
            if self._watcher is not None:
                self._watcher[1].close()
                self._watcher = None

    def refresh_budget_holds(self, limits: Limits) -> None:
        with self._write() as db:
            held = db.execute(
                f"""SELECT id, COALESCE((SELECT SUM({_TOKENS}) FROM runs WHERE card_id = cards.id), 0)
                           - budget_base AS spent
                    FROM cards WHERE state = 'queued'
                      AND dispatch_hold IN ('card_token_budget', 'daily_token_budget')"""
            ).fetchall()
            if not held:
                return
            now = time()
            day_spent = self._day_spent(db, now)
            for row in held:
                self._apply_budget(db, row["id"], limits, row["spent"], day_spent, now)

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
        run_id: str | None,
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
        hold: str | None = None,
        run_id: str | None = None,
    ) -> Card:
        run_id = run_id or row["run_id"]
        updated = db.execute(
            """
            UPDATE cards SET state = ?, run_id = ?, lease_expires_at = NULL,
                body = COALESCE(?, body), waiting_capacity = ?, capacity_reset_at = ?,
                dispatch_hold = ?
            WHERE id = ? RETURNING *
            """,
            (
                state,
                run_id if state == "in_review" else None,
                body,
                waiting,
                reset_at,
                hold,
                row["id"],
            ),
        ).fetchall()[0]
        self._transition(
            db,
            row["id"],
            run_id,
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
        self, card_id: str, run_id: str, *, reason: str, lesson: dict[str, Any] | None
    ) -> Card:
        """Send a card back. A run that never got to the work teaches nothing, so it has no lesson."""
        if not reason.strip():
            raise ValueError("A rejection requires a reason")
        if lesson is not None:
            validate_lesson(lesson)
            if lesson["source_card"] != card_id:
                raise ValueError("lesson.source_card must identify the rejected card")
        with self._write() as db:
            now = time()
            row = self._require_run(db, card_id, "in_review", run_id, now)
            body = json.loads(row["body"])
            body["retry_count"] += 1
            body["rejections"].append(reason)
            if lesson is not None:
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
                lesson=json.dumps(lesson, ensure_ascii=False) if lesson is not None else None,
                body=json.dumps(body, ensure_ascii=False),
            )

    def requeue_no_penalty(
        self,
        card_id: str,
        run_id: str,
        *,
        reason: TemporaryFailure,
        retry_at: float | None = None,
        give_up: str | None = None,
    ) -> Card:
        """Queue a card that its CLI could not work on.

        Too many times in a row for the same reason, it is blocked with ``give_up`` instead.
        """
        if reason not in ("auth", "quota", "session_busy"):
            raise ValueError(f"Invalid temporary failure: {reason}")
        with self._write() as db:
            now = time()
            row = self._require_run(db, card_id, "claimed", run_id, now)
            # A busy session has a wait of its own. Dispatches that never started a run do not count.
            earlier = [] if reason == "session_busy" else db.execute(
                """SELECT reason FROM transitions WHERE card_id = ? AND from_state = 'claimed'
                   AND (to_state != 'queued' OR reason IN ('auth', 'quota'))
                   ORDER BY id DESC LIMIT ?""",
                (card_id, MAX_FREE_REQUEUES),
            ).fetchall()
            if [item["reason"] for item in earlier] == [reason] * MAX_FREE_REQUEUES:
                return self._move(db, row, "blocked", now, reason=give_up or reason)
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
        self,
        card_id: str,
        *,
        reset_at: float | None,
        run_id: str | None = None,
        hold: str | None = None,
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
                    hold=hold,
                )
            self._require(db, card_id, "queued")
            rows = db.execute(
                """
                UPDATE cards SET waiting_capacity = 1, capacity_reset_at = ?, dispatch_hold = ?
                WHERE id = ?
                RETURNING *
                """,
                (reset_at, hold, card_id),
            ).fetchall()
            return self._card(rows[0])

    def clear_waiting_capacity(self, card_id: str) -> Card:
        """Make a queued card eligible when capacity returns before a known reset."""
        with self._write() as db:
            self._require(db, card_id, "queued")
            rows = db.execute(
                """
                UPDATE cards
                SET waiting_capacity = 0,
                    capacity_reset_at = NULL,
                    dispatch_hold = CASE
                        WHEN dispatch_hold IN ('card_token_budget', 'daily_token_budget')
                        THEN dispatch_hold
                        ELSE NULL
                    END
                WHERE id = ?
                RETURNING *
                """,
                (card_id,),
            ).fetchall()
            return self._card(rows[0])

    def renew_lease(self, card_id: str, run_id: str, until: float) -> bool:
        """Extend the lease of a run that still holds its card. Never shortens it."""
        if not math.isfinite(until):
            raise ValueError("until must be finite")
        with self._write() as db:
            return bool(db.execute(
                """UPDATE cards SET lease_expires_at = MAX(lease_expires_at, ?)
                   WHERE id = ? AND run_id = ? AND state = 'claimed'""",
                (until, card_id, run_id),
            ).rowcount)

    def reclaim(self, card_id: str, run_id: str, *, reason: str = "lease_expired") -> bool:
        """Move on a card whose run nobody executes any more, whatever its lease says.

        The caller holds the card lock, which proves that the run has ended. A successful
        result that was recorded before goes to review. Otherwise the card is queued again.
        """
        with self._write() as db:
            row = db.execute(
                "SELECT * FROM cards WHERE id = ? AND run_id = ? AND state = 'claimed'",
                (card_id, run_id),
            ).fetchone()
            if row is None:
                return False
            finished = db.execute(
                """SELECT 1 FROM runs WHERE run_id = ? AND recorded_at IS NOT NULL
                   AND exit_code = 0 AND error_kind IS NULL""",
                (run_id,),
            ).fetchone()
            if finished:
                self._move(db, row, "in_review", time())
            else:
                self._move(db, row, "queued", time(), reason=reason)
            return True

    def block(self, card_id: str, *, reason: str) -> Card:
        if not reason.strip():
            raise ValueError("Blocking requires a reason")
        with self._write() as db:
            now = time()
            row = self._require(db, card_id, "queued", "claimed", "in_review")
            return self._move(db, row, "blocked", now, reason=reason)

    def unblock(self, card_id: str) -> Card:
        return self.unblock_by_human(card_id)

    def resolve_card(self, card_id: str, *, by: str, note: str | None = None) -> Card:
        """Finish a card that asks a person for something, which the Runner never runs."""
        with self._write() as db:
            row = self._require_request(db, card_id, "queued", "blocked")
            return self._move(
                db, row, "done", time(), reason=f"resolved by {by}" + (f"\n{note}" if note else "")
            )

    def cancel(self, card_id: str, *, by: str, run_id: str | None = None) -> builtins.list[str]:
        """Take back an unfinished card and those that wait for it. Return all of their ids.

        The Runner stops the CLI of a running card when it sees that the card moved on. What
        the card has committed so far stays on its branch. run_id is the conversation that asks.
        """
        with self._write() as db:
            now = time()
            if run_id is not None:
                self._card_author(db, run_id, None)
            row = self._require(db, card_id, "queued", "claimed", "in_review", "blocked")
            merging = db.execute(
                """SELECT json_extract(merge_progress, '$.candidate'), json_extract(merge_progress, '$.submodules_pending')
                   FROM runs WHERE card_id = ? AND phase = 'execute' ORDER BY rowid DESC LIMIT 1""", (card_id,),
            ).fetchone()
            # With submodules pending, the project already has the work even if the card is blocked.
            if merging and (merging[0] and row["state"] == "in_review" or merging[1] and row["state"] == "blocked"):
                raise InvalidTransition(f"{card_id} is being merged")
            cancelled: builtins.list[str] = []
            rows = [row]
            for row in rows:  # Grows while it runs.
                if row["id"] in cancelled:
                    continue
                self._move(db, row, "cancelled", now, reason=f"cancelled by {by}")
                cancelled.append(row["id"])
                rows += self._dependents(db, row["id"])
            return cancelled

    @staticmethod
    def _dependents(db: sqlite3.Connection, card_id: str) -> builtins.list[sqlite3.Row]:
        return db.execute(
            """SELECT * FROM cards WHERE state IN ('queued', 'blocked') AND EXISTS (
                   SELECT 1 FROM json_each(cards.body, '$.depends_on') WHERE value = ?) ORDER BY rowid""",
            (card_id,),
        ).fetchall()

    def dependents(self, card_id: str) -> builtins.list[str]:
        """The cards that have not started and name this one in depends_on."""
        with self._connect() as db:
            return [row["id"] for row in self._dependents(db, card_id)]

    def open_role_requests(self, role_id: str) -> builtins.list[str]:
        """Unanswered cards that ask a person for this role. A description may name others that it works with."""
        name = re.compile(rf"(?<![a-z0-9-]){re.escape(role_id)}(?![a-z0-9-])")
        with self._connect() as db:
            return [row["id"] for row in db.execute(
                """SELECT id, title FROM cards
                   WHERE kind = 'role_request' AND state IN ('queued', 'blocked') ORDER BY rowid"""
            ) if name.search(row["title"])]

    def holds(self, card_id: str, run_id: str) -> bool:
        """Whether a run still has its card, which a person can take back at any time."""
        with self._connect() as db:
            return db.execute(
                "SELECT 1 FROM cards WHERE id = ? AND run_id = ?", (card_id, run_id)
            ).fetchone() is not None

    def reopen_card(self, card_id: str, *, reason: str) -> Card:
        """Ask again after a resolved request, instead of opening a second card."""
        with self._write() as db:
            row = self._require_request(db, card_id, "done", "cancelled")
            return self._move(db, row, "queued", time(), reason=reason)

    def _require_request(
        self, db: sqlite3.Connection, card_id: str, *states: State
    ) -> sqlite3.Row:
        row = self._require(db, card_id, *states)
        if row["kind"] == "task":
            raise InvalidTransition(f"{card_id} is a task; only its checks can finish it")
        return row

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
        """Start the review of finished work, or return None if today's tokens are used up.

        The card's own limit does not count here. Its executor may have used all of it, and
        without a verdict that work would be paid for again and again.
        """
        with self._write() as db:
            now = time()
            row = self._require_run(db, card_id, "in_review", executor_run, now)
            # The Runner holds the card lock. Any unfinished reviewer is orphaned.
            db.execute(
                """UPDATE runs SET recorded_at = ?, error_kind = 'other'
                   WHERE review_of = ? AND recorded_at IS NULL""",
                (now, executor_run),
            )
            budget = min(limits.tokens_per_card, limits.tokens_per_day - self._day_spent(db, now))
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

    def hold_review(self, card_id: str, run_id: str, *, limits: Limits, reviewer: bool) -> bool:
        """Whether a card has to stay in review until there are tokens and an AI to judge it."""
        with self._write() as db:
            now = time()
            row = self._require_run(db, card_id, "in_review", run_id, now)
            hold = (
                "daily_token_budget" if self._day_spent(db, now) >= limits.tokens_per_day
                else None if reviewer else "no_reviewer"
            )
            self._set_review_hold(db, row, hold)
            return hold is not None

    @staticmethod
    def _set_review_hold(db: sqlite3.Connection, row: sqlite3.Row, hold: str | None) -> None:
        if row["dispatch_hold"] != hold:
            db.execute("UPDATE cards SET dispatch_hold = ? WHERE id = ?", (hold, row["id"]))

    def save_review_artifacts(
        self, card_id: str, run_id: str, *, hold: str, submission: dict[str, Any] | None,
    ) -> None:
        """Keep the same execution in review until its files can be stored."""
        with self._write() as db:
            row = self._require_run(db, card_id, "in_review", run_id, time())
            if submission is None:
                self._set_review_hold(db, row, hold)
                return
            db.execute("UPDATE runs SET submission = ? WHERE run_id = ?", (
                json.dumps(submission, ensure_ascii=True), run_id,
            ))
            if row["dispatch_hold"] == hold:
                self._set_review_hold(db, row, None)

    @staticmethod
    def _unjudged(db: sqlite3.Connection, card_id: str) -> sqlite3.Row | None:
        """The finished run of a card that left the review without a verdict."""
        return cast(sqlite3.Row | None, db.execute(
            f"""SELECT r.run_id, r.merge_error FROM transitions AS t JOIN runs AS r USING (run_id)
                WHERE t.id = (SELECT MAX(id) FROM transitions WHERE card_id = ?) AND {_UNJUDGED}""",
            (card_id,),
        ).fetchone())

    def can_accept(self, card_id: str) -> bool:
        """Whether a person may pass the finished work of a blocked card without another review."""
        with self._connect() as db:
            row = db.execute("SELECT state FROM cards WHERE id = ?", (card_id,)).fetchone()
            found = self._unjudged(db, card_id) if row and row["state"] == "blocked" else None
            return found is not None and found["merge_error"] is None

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

    def set_branch(self, card_id: str, run_id: str, branch: str) -> None:
        """Remember the branch before it is created, so that a restart finds it again."""
        with self._write() as db:
            self._require_run(db, card_id, "claimed", run_id, time())
            db.execute("UPDATE cards SET branch = ? WHERE id = ?", (branch, card_id))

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

    def add_api_token(self, name: str, digest: str) -> bool:
        """Store a token's hash, or return False if the name is taken."""
        with self._write() as db:
            return bool(db.execute(
                "INSERT OR IGNORE INTO api_tokens (name, hash, created_at) VALUES (?, ?, ?)",
                (name, digest, time()),
            ).rowcount)

    def api_tokens(self) -> builtins.list[dict[str, Any]]:
        with self._connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT name, created_at, last_used_at FROM api_tokens ORDER BY created_at, name"
            )]

    def revoke_api_token(self, name: str) -> bool:
        with self._write() as db:
            return bool(db.execute("DELETE FROM api_tokens WHERE name = ?", (name,)).rowcount)

    def use_api_token(self, digest: str) -> str | None:
        """The name of the token with this hash, noting its use at most once a minute."""
        now = time()
        with self._connect() as db:
            row = db.execute(
                "SELECT name, last_used_at FROM api_tokens WHERE hash = ?", (digest,)
            ).fetchone()
        if row is None:
            return None
        if row["last_used_at"] is None or now - row["last_used_at"] >= 60:
            with self._write() as db:
                db.execute("UPDATE api_tokens SET last_used_at = ? WHERE hash = ?", (now, digest))
        return cast(str, row["name"])

    def request_data(self, turns: Sequence[int] = ()) -> dict[str, Any]:
        """What the views of requests need, read at one moment in a fixed number of queries.

        Of the messages without cards only the latest is included, and the given turns.
        """
        with self._connect() as db:
            db.execute("BEGIN")
            cards = db.execute(
                f"""WITH moves AS (
                       SELECT card_id, MIN(occurred_at) AS created_at, MAX(occurred_at) AS updated_at,
                              MAX(CASE WHEN to_state IN ('done', 'cancelled') THEN occurred_at END) AS finished_at,
                              MAX(CASE WHEN to_state = 'blocked' THEN id END) AS blocked_id
                       FROM transitions GROUP BY card_id)
                   SELECT c.id, c.title, c.description, c.kind, c.state, c.run_id, c.lease_expires_at,
                          c.waiting_capacity, c.capacity_reset_at, c.dispatch_hold, c.review_skipped,
                          json_extract(c.body, '$.depends_on') AS depends_on,
                          json_extract(c.body, '$.project') AS project,
                          json_extract(c.body, '$.role_id') AS role_id,
                          json_extract(c.body, '$.retry_count') AS retry_count,
                          m.created_at, m.updated_at, m.finished_at,
                          t.reason AS blocked_reason, t.from_state AS blocked_from,
                          r.exit_code, r.error_kind,
                          c.state = 'blocked' AND r.merge_error IS NULL AND {_UNJUDGED} AS can_accept
                   FROM cards AS c LEFT JOIN moves AS m ON m.card_id = c.id
                   LEFT JOIN transitions AS t ON t.id = m.blocked_id
                   LEFT JOIN runs AS r ON r.run_id = t.run_id
                   -- An expired login has its own notice and closes by itself.
                   WHERE c.id NOT LIKE 'provider-login-%' ORDER BY c.rowid"""
            ).fetchall()
            return {
                "cards": [
                    {**dict(row), **{
                        key: bool(row[key]) for key in ("waiting_capacity", "review_skipped", "can_accept")
                    }}
                    for row in cards
                ],
                "links": [dict(row) for row in db.execute(
                    "SELECT run_id, card_id FROM chat_cards ORDER BY rowid"
                )],
                "parents": dict(db.execute(
                    "SELECT card_id, parent_id FROM card_parents"
                ).fetchall()),
                "turns": [dict(row) for row in db.execute(
                    """WITH latest AS (SELECT MAX(turn) AS turn FROM chat_messages WHERE role = 'user')
                       SELECT m.turn, m.run_id, m.text, m.at, m.status, m.error, r.request_id,
                              substr(reply.text, -1500) AS reply
                       FROM chat_messages AS m JOIN latest
                       LEFT JOIN request_revisions AS r ON r.run_id = m.run_id
                       LEFT JOIN chat_messages AS reply ON reply.reply_to = m.turn AND m.turn = latest.turn
                       WHERE m.role = 'user' AND (r.request_id IS NOT NULL
                         OR m.run_id IN (SELECT run_id FROM chat_cards)
                         OR 'c' || m.turn IN (SELECT request_id FROM request_revisions)
                         OR m.turn = latest.turn OR m.turn IN (SELECT value FROM json_each(?)))
                       ORDER BY m.turn""", (json.dumps([*turns]),)
                )],
                "accepted": dict(db.execute(
                    "SELECT request_id, accepted_at FROM request_acceptances"
                ).fetchall()),
            }

    def request_messages(self, run_ids: builtins.list[str]) -> builtins.list[dict[str, Any]]:
        with self._connect() as db:
            return [
                {**dict(row), "attachments": json.loads(row["attachments"] or "[]")}
                for row in db.execute(
                    """SELECT turn, role, text, at, status, error, author, attachments FROM chat_messages
                       WHERE run_id IN (SELECT value FROM json_each(?)) ORDER BY turn""",
                    (json.dumps(run_ids),),
                )
            ]

    def accept_request(self, request_id: str) -> None:
        with self._write() as db:
            db.execute(
                """INSERT INTO request_acceptances VALUES (?, ?)
                   ON CONFLICT (request_id) DO UPDATE SET accepted_at = excluded.accepted_at""",
                (request_id, time()),
            )

    def delivery_base(self, run_id: str) -> str | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT base_sha FROM run_deliveries WHERE run_id = ?", (run_id,)
            ).fetchone()
            return row[0] if row else None

    def chat_request(self, turn: int) -> str | None:
        """The request that this turn follows up on, if any."""
        with self._connect() as db:
            row = db.execute(
                """SELECT r.request_id FROM request_revisions AS r
                   JOIN chat_messages AS m USING (run_id) WHERE m.turn = ?""", (turn,)
            ).fetchone()
            return row[0] if row else None

    def request_at(self, moment: float) -> str | None:
        """The request that the orchestrator worked on at that time. It has only one turn at a time."""
        with self._connect() as db:
            row = db.execute(
                """SELECT COALESCE(r.request_id, 'c' || m.turn) FROM chat_messages AS m
                   LEFT JOIN request_revisions AS r USING (run_id)
                   WHERE m.role = 'user' AND m.at <= ? ORDER BY m.turn DESC LIMIT 1""", (moment,)
            ).fetchone()
            return row[0] if row else None

    def begin_chat(
        self,
        lane: str,
        text: str,
        author: str | None = None,
        request: str | None = None,
        attachments: Sequence[str] | None = None,
        queued: int | None = None,
    ) -> tuple[int, str]:
        """Start a turn while holding the OS lock for this lane.

        queued is the waiting message that this turn sends. LookupError if it is gone.
        """
        encoded_attachments = json.dumps(list(attachments or []))
        with self._write() as db:
            if queued is not None and not db.execute("DELETE FROM chat_queue WHERE id = ?", (queued,)).rowcount:
                raise LookupError("The waiting message was taken back")
            self._recover_chat(db, lane)
            run_id = uuid4().hex
            now = time()
            db.execute(
                """INSERT INTO interactive_runs (run_id, role_id, provider, started_at)
                   VALUES (?, 'orchestrator', 'unknown', ?)""",
                (run_id, now),
            )
            turn = db.execute(
                """INSERT INTO chat_messages (lane, role, text, at, run_id, status, author, attachments)
                   VALUES (?, 'user', ?, ?, ?, 'running', ?, ?) RETURNING turn""",
                (lane, text, now, run_id, author, encoded_attachments),
            ).fetchone()[0]
            if request is not None:
                db.execute("INSERT INTO request_revisions VALUES (?, ?)", (run_id, request))
            return turn, run_id

    def queue_chat(
        self, lane: str, text: str, *, provider: str | None = None, request: str | None = None,
        attachments: Sequence[str] | None = None,
    ) -> int:
        """Keep a message until the turn that is running has ended."""
        with self._write() as db:
            return cast(int, db.execute(
                """INSERT INTO chat_queue (lane, text, at, provider, request_id, attachments)
                   VALUES (?, ?, ?, ?, ?, ?) RETURNING id""",
                (lane, text, time(), provider, request, json.dumps(list(attachments or []))),
            ).fetchone()[0])

    def queued_chats(self, lane: str) -> builtins.list[dict[str, Any]]:
        with self._connect() as db:
            return [
                {**dict(row), "attachments": json.loads(row["attachments"])}
                for row in db.execute("SELECT * FROM chat_queue WHERE lane = ? ORDER BY id", (lane,))
            ]

    def unqueue_chat(self, lane: str, queued: int) -> bool:
        """Take a waiting message back. False if it has already started."""
        with self._write() as db:
            return bool(db.execute(
                "DELETE FROM chat_queue WHERE lane = ? AND id = ?", (lane, queued)
            ).rowcount)

    def chat_running_since(self) -> float | None:
        """When the turn that the orchestrator works on began."""
        with self._connect() as db:
            row = db.execute("SELECT MIN(at) FROM chat_messages WHERE status = 'running'").fetchone()
            return cast("float | None", row[0])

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
        log: RunLog, session_key: tuple[str, ...] | None, error: str | None = None,
    ) -> None:
        """End a turn. The reply to an unfinished turn carries the turn's status."""
        with self._write() as db:
            run = db.execute(
                """SELECT provider, profile, model, effort, retrieval FROM interactive_runs
                   WHERE run_id = ?""", (run_id,)
            ).fetchone()
            if db.execute(
                "SELECT stop_requested FROM chat_messages WHERE turn = ?", (turn,)
            ).fetchone()[0]:
                status, session_key, error = "stopped", None, None
            fields = asdict(log)
            for key in ("provider", "profile", "model", "effort"):
                if fields[key] is None:
                    fields[key] = run[key]
            fields["retrieval"] = (*json.loads(run["retrieval"] or "[]"), *log.retrieval)
            self._record_log(db, "interactive_runs", "finished_at", run_id, RunLog(**fields))
            db.execute(
                "UPDATE chat_messages SET status = ?, session_key = ?, error = ? WHERE turn = ?",
                (status, json.dumps(session_key) if session_key else None, error, turn),
            )
            if text or status == "ok":
                db.execute(
                    """INSERT INTO chat_messages (lane, role, text, at, run_id, reply_to, status)
                       VALUES (?, 'orchestrator', ?, ?, ?, ?, ?)""",
                    (lane, text, time(), run_id, turn, None if status == "ok" else status),
                )
            if status == "ok":
                db.execute("DELETE FROM chat_handoffs WHERE lane = ?", (lane,))

    def chat_rows(
        self, lane: str, after: int = 0, limit: int | None = None, before: int = MAX_TURN,
    ) -> builtins.list[dict[str, Any]]:
        """Messages between two turns, oldest first, each with the cards that its run opened.

        limit keeps the most recent rounds, where a round is one message and its reply.
        """
        with self._connect() as db:
            db.execute("BEGIN")
            if limit is not None:
                oldest = db.execute(
                    """SELECT turn FROM chat_messages WHERE lane = ? AND turn > ? AND turn < ? AND role = 'user'
                       ORDER BY turn DESC LIMIT 1 OFFSET ?""",
                    (lane, after, before, limit - 1),
                ).fetchone()
                if oldest is not None:
                    after = oldest["turn"] - 1
            cards: dict[str, builtins.list[dict[str, Any]]] = {}
            for row in db.execute(
                """SELECT l.run_id, c.id, substr(c.title, 1, 120) AS title, c.state
                   FROM chat_cards AS l JOIN cards AS c ON c.id = l.card_id
                   WHERE l.run_id IN (SELECT run_id FROM chat_messages WHERE lane = ? AND turn > ?)
                   ORDER BY l.rowid""",
                (lane, after),
            ):
                card = dict(row)
                cards.setdefault(card.pop("run_id"), []).append(card)
            return [
                {
                    **dict(row),
                    "attachments": json.loads(row["attachments"] or "[]"),
                    "cards": cards.get(row["run_id"], []),
                }
                for row in db.execute(
                    """SELECT m.*, r.provider, r.profile, r.model, r.effort, q.request_id
                       FROM chat_messages AS m JOIN interactive_runs AS r
                       ON m.run_id = r.run_id
                       LEFT JOIN request_revisions AS q ON q.run_id = m.run_id
                       WHERE m.lane = ? AND m.turn > ? AND m.turn < ? ORDER BY m.turn""",
                    (lane, after, before),
                )
            ]

    def chat_finished(self, lane: str) -> bool:
        """Whether any turn in this lane has succeeded."""
        with self._connect() as db:
            return db.execute(
                "SELECT 1 FROM chat_messages WHERE lane = ? AND status = 'ok' LIMIT 1", (lane,)
            ).fetchone() is not None

    def chat_turn(self, lane: str, turn: int) -> dict[str, Any] | None:
        with self._connect() as db:
            row = db.execute(
                """SELECT m.*, reply.text AS reply, r.provider, r.profile, r.model, r.effort
                   FROM chat_messages AS m JOIN interactive_runs AS r ON m.run_id = r.run_id
                   LEFT JOIN chat_messages AS reply ON reply.reply_to = m.turn
                   WHERE m.lane = ? AND m.turn = ? AND m.role = 'user'""",
                (lane, turn),
            ).fetchone()
            return (
                {**dict(row), "attachments": json.loads(row["attachments"] or "[]")}
                if row
                else None
            )

    def chat_cards(self, run_id: str) -> builtins.list[dict[str, Any]]:
        with self._connect() as db:
            return [dict(row) for row in db.execute(
                """SELECT c.id, substr(c.title, 1, 120) AS title, c.state
                   FROM chat_cards AS l JOIN cards AS c ON c.id = l.card_id
                   WHERE l.run_id = ? ORDER BY l.rowid""",
                (run_id,),
            )]

    def stop_request(self, lane: str, request: str) -> bool:
        """Take back the waiting messages of a request, and stop the turn if it works on that one."""
        with self._write() as db:
            dropped = db.execute(
                "DELETE FROM chat_queue WHERE lane = ? AND request_id = ?", (lane, request)
            ).rowcount
            stopped = db.execute(
                """UPDATE chat_messages SET stop_requested = 1
                   WHERE lane = ? AND status = 'running' AND COALESCE(
                       (SELECT request_id FROM request_revisions AS r WHERE r.run_id = chat_messages.run_id),
                       'c' || turn) = ?""", (lane, request),
            ).rowcount
            return bool(dropped or stopped)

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

    def artifact_history(self) -> builtins.list[dict[str, Any]]:
        """Deliveries in run order, including historical paths removed from disk."""
        with self._connect() as db:
            rows = db.execute("""
                WITH needed AS (
                    SELECT DISTINCT dependency.value AS id
                    FROM cards c, json_each(c.body, '$.depends_on') dependency
                    WHERE c.state IN ('queued', 'claimed', 'in_review', 'blocked')
                )
                SELECT r.run_id, r.card_id, r.role_id, r.claimed_at, r.submission,
                       c.title, c.state, json_extract(c.body, '$.project') AS project,
                       needed.id IS NOT NULL AS needed
                FROM runs r JOIN cards c ON c.id = r.card_id
                LEFT JOIN needed ON needed.id = c.id
                WHERE r.phase = 'execute' AND json_array_length(r.submission, '$.artifacts') > 0
                    AND (c.run_id IS NOT r.run_id OR c.dispatch_hold IS NOT ?)
                ORDER BY r.claimed_at, r.run_id
            """, (QUOTA_HOLD,))
            return [dict(row) | {"submission": json.loads(row["submission"])} for row in rows]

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

    def ended_cards(self) -> builtins.list[tuple[str, str]]:
        with self._connect() as db:
            return [tuple(row) for row in db.execute("SELECT id, state FROM cards WHERE state IN ('done', 'blocked')")]

    def latest_errors(self, provider: str, profile: str, limit: int) -> builtins.list[str | None]:
        """How the last finished runs of an account ended, the newest first."""
        with self._connect() as db:
            rows = db.execute(
                """SELECT error_kind FROM runs WHERE provider = ? AND profile = ?
                   AND recorded_at IS NOT NULL ORDER BY recorded_at DESC LIMIT ?""",
                (provider, profile, limit),
            )
            return [row["error_kind"] for row in rows]

    def active_runs(self) -> builtins.list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                """SELECT runs.*, cards.state FROM cards JOIN runs
                     ON (cards.run_id = runs.review_of AND runs.recorded_at IS NULL)
                       OR (cards.run_id = runs.run_id AND NOT EXISTS (
                         SELECT 1 FROM runs AS reviews
                         WHERE reviews.review_of = cards.run_id AND reviews.recorded_at IS NULL
                       ))
                   WHERE cards.state IN ('claimed', 'in_review')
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
            db.execute("UPDATE cards SET review_skipped = ? WHERE id = ?", (review_skipped, card_id))
            db.execute(
                """INSERT OR REPLACE INTO run_deliveries
                   SELECT run_id, json_extract(merge_progress, '$.base') FROM runs
                   WHERE run_id = ? AND json_extract(merge_progress, '$.base') IS NOT NULL
                     -- A person may have merged another commit, which starts elsewhere.
                     AND json_extract(merge_progress, '$.candidate') = ?""",
                (run_id, sha),
            )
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

    def unblock_by_human(
        self, card_id: str, *, note: str | None = None, accepted_by: str | None = None,
    ) -> Card:
        """Go on with a blocked or cancelled card, keeping retry_count and recording the note.

        The tokens used so far stop counting, so the card gets a full budget again. Finished
        work that only lacks a verdict or its merge returns to review instead of being done
        again, unless the note asks for something else. accepted_by names the person who
        looked at it, which replaces the independent review.
        """
        with self._write() as db:
            now = time()
            row = self._require(db, card_id, "blocked", "cancelled")
            finished = self._unjudged(db, card_id)
            if accepted_by is not None:
                if finished is None or row["state"] != "blocked":
                    raise InvalidTransition(f"{card_id} has no finished work to accept")
                db.execute(
                    "UPDATE runs SET accepted_by = ? WHERE run_id = ?", (accepted_by, finished["run_id"])
                )
            db.execute(
                f"""UPDATE cards SET budget_base = COALESCE(
                        (SELECT SUM({_TOKENS}) FROM runs WHERE card_id = cards.id), 0)
                    WHERE id = ?""",
                (card_id,),
            )
            if finished and (accepted_by is not None or finished["merge_error"] is not None or not note):
                return self._move(
                    db, row, "in_review", now, reason=note or None, run_id=finished["run_id"]
                )
            return self._move(db, row, "queued", now, reason=note or None)
