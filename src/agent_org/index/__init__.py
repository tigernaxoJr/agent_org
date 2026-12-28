"""Rebuildable local knowledge index derived from the board and runtime handoffs."""

import json
import math
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from fnmatch import fnmatchcase
from functools import partial
from pathlib import Path
from typing import Any, Literal

from agent_org.board import Board

Kind = Literal["card", "lesson", "handoff"]
_CHINESE = re.compile(r"[\u3400-\u9fff]")
_WORDS = re.compile(r"[\u3400-\u9fff]+|[^\W\u3400-\u9fff]+")
_MAX_TERMS = 64

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    id INTEGER PRIMARY KEY CHECK (id = 1), index_version INTEGER NOT NULL
);
INSERT OR IGNORE INTO meta VALUES (1, 0);
CREATE TABLE IF NOT EXISTS documents (
    id TEXT NOT NULL, kind TEXT NOT NULL, card_id TEXT NOT NULL,
    source TEXT NOT NULL, project TEXT NOT NULL, role_id TEXT NOT NULL,
    paths TEXT NOT NULL, labels TEXT NOT NULL, outcome TEXT, created_at REAL NOT NULL,
    summary TEXT NOT NULL, body TEXT NOT NULL, UNIQUE (kind, id)
);
CREATE INDEX IF NOT EXISTS documents_by_card ON documents (card_id);
CREATE INDEX IF NOT EXISTS documents_by_project ON documents (project, kind);
CREATE VIRTUAL TABLE IF NOT EXISTS terms USING fts5(
    body, content='documents', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS documents_insert AFTER INSERT ON documents BEGIN
    INSERT INTO terms (rowid, body) VALUES (new.rowid, new.body);
END;
CREATE TRIGGER IF NOT EXISTS documents_delete AFTER DELETE ON documents BEGIN
    INSERT INTO terms (terms, rowid, body) VALUES ('delete', old.rowid, old.body);
END;
"""


@dataclass(frozen=True)
class Filters:
    project: str | None = None
    role_id: str | None = None
    paths: list[str] | None = None
    labels: list[str] | None = None
    outcome: Literal["done", "blocked"] | None = None
    since: float | str | None = None


def _since(value: float | str) -> float:
    if isinstance(value, str):
        stamp = datetime.fromisoformat(value)
        value = (stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)).timestamp()
    if not math.isfinite(value):
        raise ValueError("since must be a finite Unix timestamp or ISO date")
    return value


def _overlap(first: str, second: str) -> bool:
    a, b = (
        path.replace("\\", "/").removeprefix("./").rstrip("/")
        for path in (first, second)
    )
    return (
        a == b
        or a in (".", "**")
        or b in (".", "**")
        or a.startswith(b + "/")
        or b.startswith(a + "/")
        or fnmatchcase(a, b)
        or fnmatchcase(b, a)
        or (a.endswith("/**") and a[:-3] == b)
        or (b.endswith("/**") and b[:-3] == a)
    )


def _terms(query: str) -> tuple[list[str], list[str]]:
    """Split a query into terms for the trigram index, and shorter ones it cannot find.

    Chinese has no spaces between words, so longer runs become overlapping parts of three.
    """
    found = [query, *query.split()]
    for word in _WORDS.findall(query):
        found += (
            [word[i : i + 3] for i in range(len(word) - 2)]
            if _CHINESE.match(word) and len(word) > 3 else [word]
        )
    terms = list(dict.fromkeys(term.casefold() for term in found))
    long = [term for term in terms if len(term) >= 3][:_MAX_TERMS]
    short = [term for term in terms if len(term) == 2][:_MAX_TERMS]
    return long, short if long or short else [query]


def _summary(text: str) -> str:
    return " ".join(text.split())[:300]


def _document(
    card: dict[str, Any],
    outcome: str | None,
    id: str,
    kind: Kind,
    source: str,
    body: str,
    summary: str,
    stamp: float,
    scope: dict[str, Any],
) -> tuple[Any, ...]:
    return (
        id,
        kind,
        card["id"],
        source,
        card["project"],
        card["role_id"],
        json.dumps(scope["paths"], ensure_ascii=False),
        json.dumps(scope["labels"], ensure_ascii=False),
        outcome,
        stamp,
        _summary(summary),
        body,
    )


class KnowledgeIndex:
    def __init__(self, runtime_root: Path) -> None:
        self.runtime_root = runtime_root.resolve()
        self.path = self.runtime_root / "index" / "knowledge.db"

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.create_function("path_overlap", 2, _overlap, deterministic=True)
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name = 'documents_delete'"
            ).fetchone():
                db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + "\nCOMMIT;")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db

    @staticmethod
    def _version(db: sqlite3.Connection) -> int:
        return int(
            db.execute("SELECT index_version FROM meta WHERE id = 1").fetchone()[0]
        )

    def version(self) -> int:
        if not self.path.is_file():
            return 0
        with self._connect() as db:
            return self._version(db)

    def _documents(
        self, board: Board, card_id: str | None
    ) -> Iterator[tuple[Any, ...]]:
        cards, transitions, runs = board.index_snapshot(card_id)
        history: dict[str, list[dict[str, Any]]] = defaultdict(list)
        by_card: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        for transition in transitions:
            history[transition["card_id"]].append(transition)
        for run in runs:
            by_card[run["card_id"]][run["run_id"]] = run

        for card in cards:
            card_id = card["id"]
            timeline = history[card_id]
            terminal_event = next(
                (
                    event
                    for event in reversed(timeline)
                    if event["to_state"] in ("done", "blocked")
                ),
                None,
            )
            terminal = (
                terminal_event["to_state"] if terminal_event is not None else None
            )
            card_runs = by_card[card_id]
            document = partial(_document, card, terminal)
            scope = {"paths": card["scope"]["paths"], "labels": card["labels"]}
            if terminal_event is not None:
                rejections = card["rejections"]
                reason = terminal_event["reason"]
                submission = (
                    card_runs.get(terminal_event["run_id"], {}).get("submission") or {}
                )
                result = submission.get("summary", "")
                summary = " — ".join(
                    filter(
                        None,
                        [
                            card["title"],
                            terminal,
                            reason or (rejections or [result])[-1],
                        ],
                    )
                )
                body = "\n".join(
                    [
                        card_id,
                        card["title"],
                        card["description"],
                        *card["acceptance"],
                        terminal_event["to_state"],
                        reason or "",
                        result,
                        *rejections,
                    ]
                )
                yield document(
                    card_id,
                    "card",
                    f"board:card:{card_id}",
                    body,
                    summary,
                    timeline[0]["occurred_at"],
                    scope,
                )
            for event in timeline:
                if lesson := event["lesson"]:
                    summary = lesson["summary"]
                    yield document(
                        f"lesson:{event['id']}",
                        "lesson",
                        f"board:transition:{event['id']}",
                        summary,
                        summary,
                        event["occurred_at"],
                        lesson["applies_to"],
                    )
            for run in card_runs.values():
                run_id = run["run_id"]
                source = Path("runs") / run_id / "handoff.txt"
                path = self.runtime_root / source
                if (
                    len(source.parts) != 3
                    or source.parts[:1] != ("runs",)
                    or path.resolve() != path
                ):
                    continue
                if path.is_file() and (
                    body := path.read_text(encoding="utf-8").strip()
                ):
                    yield document(
                        f"handoff:{run_id}",
                        "handoff",
                        source.as_posix(),
                        body,
                        body,
                        run["claimed_at"],
                        scope,
                    )

    def _update(self, board: Board, card_id: str | None = None) -> int:
        # Serialize index writers before taking a board snapshot, including rebuilds.
        with self._connect(write=True) as db:
            if card_id is None:
                db.execute("DELETE FROM documents")
                db.execute("UPDATE meta SET index_version = index_version + 1")
            else:
                db.execute("DELETE FROM documents WHERE card_id = ?", (card_id,))
            db.executemany(
                """INSERT INTO documents
                   (id, kind, card_id, source, project, role_id, paths, labels, outcome,
                    created_at, summary, body) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                self._documents(board, card_id),
            )
            return self._version(db)

    def update_card(self, board: Board, card_id: str) -> None:
        self._update(board, card_id)

    def update_finished(self, board: Board) -> None:
        """Add the cards that ended without the Runner, for example because a person closed them."""
        with self._connect() as db:
            indexed = {row["card_id"]: row["outcome"] for row in db.execute(
                "SELECT card_id, outcome FROM documents WHERE kind = 'card'"
            )}
        for card_id, state in board.ended_cards():
            if indexed.get(card_id) != state:
                self.update_card(board, card_id)

    def rebuild(self, board: Board) -> int:
        return self._update(board)

    def search(
        self,
        query: str,
        filters: Filters = Filters(),
        *,
        kind: Kind | None = None,
        k: int = 10,
    ) -> tuple[int, list[dict[str, str]]]:
        if not 1 <= k <= 100:
            raise ValueError("k must be between 1 and 100")
        with self._connect() as db:
            version = self._version(db)
            query = query.replace("\0", " ").strip()
            if not query:
                return version, []
            long, short = _terms(query)
            args: list[Any] = []
            matched = "SELECT NULL AS id, NULL AS score"
            if long:
                matched = "SELECT rowid AS id, bm25(terms) AS score FROM terms WHERE terms MATCH ?"
                args.append(" OR ".join('"' + term.replace('"', '""') + '"' for term in long))
            partial = " + ".join(["(d.body LIKE ? ESCAPE '!')"] * len(short)) or "0"
            for term in short:
                escaped = term.replace("!", "!!").replace("%", "!%").replace("_", "!_")
                args.append(f"%{escaped}%")
            clauses = ["(score IS NOT NULL OR partial > 0)"]
            for column, value in (
                ("kind", kind),
                ("project", filters.project),
                ("role_id", filters.role_id),
                ("outcome", filters.outcome),
            ):
                if value is not None:
                    clauses.append(f"d.{column} = ?")
                    args.append(value)
            if filters.since is not None:
                clauses.append("d.created_at >= ?")
                args.append(_since(filters.since))
            for column, values, compare in (
                ("paths", filters.paths, "path_overlap(a.value, b.value)"),
                ("labels", filters.labels, "a.value = b.value"),
            ):
                if values:
                    clauses.append(
                        f"EXISTS (SELECT 1 FROM json_each(d.{column}) AS a, "
                        f"json_each(?) AS b WHERE {compare})"
                    )
                    args.append(json.dumps(values))
            hits = db.execute(
                f"WITH matched AS MATERIALIZED ({matched}) "
                f"SELECT id, summary FROM (SELECT d.*, score, {partial} AS partial "
                "FROM documents AS d LEFT JOIN matched ON matched.id = d.rowid) AS d "
                f"WHERE {' AND '.join(clauses)} ORDER BY score IS NULL, score, partial DESC, "
                "d.created_at DESC, d.id, d.kind LIMIT ?",
                (*args, k),
            )
            return version, [dict(row) for row in hits]
