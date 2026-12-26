"""Schedule state and atomic release of task cards."""

import json
import sqlite3
from collections.abc import Collection
from datetime import datetime
from time import time
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from agent_org.schedules import Calendar

if TYPE_CHECKING:
    from agent_org.board import Board


_SUMMARY = """
    SELECT s.*, recent.scheduled_at AS last_at,
           opened.card_id AS last_card_id, c.state AS last_card_state,
           recent.scheduled_at IS NOT NULL AND recent.card_id IS NULL AS last_skipped
    FROM schedules s
    LEFT JOIN schedule_occurrences recent ON recent.schedule_id = s.id
        AND recent.scheduled_at = (SELECT MAX(scheduled_at) FROM schedule_occurrences WHERE schedule_id = s.id)
    LEFT JOIN schedule_occurrences opened ON opened.schedule_id = s.id
        AND opened.scheduled_at = (
            SELECT MAX(scheduled_at) FROM schedule_occurrences WHERE schedule_id = s.id AND card_id IS NOT NULL
        )
    LEFT JOIN cards c ON c.id = opened.card_id
"""


def _calendar(template: dict[str, Any]) -> Calendar:
    return Calendar(**{key: value for key, value in template.items() if key != "card"})


def _public(row: sqlite3.Row) -> dict[str, Any]:
    result: dict[str, Any] = dict(row)
    result.update(json.loads(result.pop("body")))
    if row["next_at"] is not None:
        result["next_local"] = datetime.fromtimestamp(
            row["next_at"], ZoneInfo(result["timezone"]),
        ).isoformat(timespec="minutes")
    return result


class ScheduleStore:
    def __init__(self, board: "Board") -> None:
        self.board = board

    def list(self, project: str | None = None) -> list[dict[str, Any]]:
        filters = "WHERE s.project = ?" if project is not None else "WHERE s.status != 'ended'"
        args = (project,) if project is not None else ()
        with self.board._connect() as db:
            return [_public(row) for row in db.execute(f"{_SUMMARY} {filters} ORDER BY s.id DESC", args)]

    def get(self, project: str, id: int) -> dict[str, Any]:
        with self.board._connect() as db:
            row = db.execute(f"{_SUMMARY} WHERE s.id = ? AND s.project = ?", (id, project)).fetchone()
            if row is None:
                raise KeyError("找不到這個排程。")
            return _public(row)

    @staticmethod
    def _next(template: dict[str, Any], now: float) -> int:
        next_at = _calendar(template).next_after(now)
        if next_at is None:
            raise ValueError("請設定未來的執行時間。")
        return next_at

    def create(
        self, template: dict[str, Any], *, run_id: str | None = None, now: float | None = None,
    ) -> dict[str, Any]:
        project = template["card"]["project"]
        self.board._check_new_card(template["card"])
        body = json.dumps(template, ensure_ascii=False, sort_keys=True)
        with self.board._write() as db:
            if run_id is not None and not db.execute(
                """SELECT 1 FROM interactive_runs
                   WHERE run_id = ? AND role_id = 'orchestrator' AND finished_at IS NULL""", (run_id,),
            ).fetchone():
                raise PermissionError("這輪調度對話已結束，無法再建立排程。")
            existing = db.execute(
                f"{_SUMMARY} WHERE s.project = ? AND s.body = ? AND s.status != 'ended' LIMIT 1", (project, body),
            ).fetchone()
            if existing is not None:
                return _public(existing)
            row = db.execute(
                """INSERT INTO schedules(project, body, status, next_at)
                   VALUES (?, ?, 'active', ?) RETURNING id""",
                (project, body, self._next(template, time() if now is None else now)),
            ).fetchone()
            return _public(db.execute(f"{_SUMMARY} WHERE s.id = ?", (row["id"],)).fetchone())

    def change(
        self, project: str, id: int, action: str, *, template: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        with self.board._write() as db:
            row = db.execute("SELECT * FROM schedules WHERE id = ? AND project = ?", (id, project)).fetchone()
            if row is None:
                raise KeyError("找不到這個排程。")
            status, next_at, body = row["status"], row["next_at"], row["body"]
            timestamp = time() if now is None else now
            if status == "ended" and action != "end":
                raise ValueError("排程已結束。")
            if action == "pause":
                status, next_at = "paused", None
            elif action == "resume":
                if status == "paused":
                    status, next_at = "active", self._next(json.loads(body), timestamp)
            elif action == "end":
                status, next_at = "ended", None
            elif action == "edit" and template is not None:
                self.board._check_new_card(template["card"], project)
                when = self._next(template, timestamp)
                next_at = when if status == "active" else None
                body = json.dumps(template, ensure_ascii=False, sort_keys=True)
            else:
                raise ValueError("無法辨識這個排程操作。")
            db.execute(
                "UPDATE schedules SET body = ?, status = ?, next_at = ?, problem = NULL WHERE id = ?",
                (body, status, next_at, id),
            )
            return _public(db.execute(f"{_SUMMARY} WHERE s.id = ?", (id,)).fetchone())

    def needs_release(self, now: float) -> bool:
        with self.board._connect() as db:
            return db.execute(
                """SELECT 1 FROM schedules WHERE status = 'active' AND next_at <= ?
                   AND (SELECT stopped FROM board_settings WHERE id = 1) = 0 LIMIT 1""",
                (now,),
            ).fetchone() is not None

    def release_due(self, now: float, projects: Collection[str], roles: Collection[str]) -> None:
        with self.board._write() as db:
            if db.execute("SELECT stopped FROM board_settings WHERE id = 1").fetchone()[0]:
                return
            due = db.execute(
                "SELECT * FROM schedules WHERE status = 'active' AND next_at <= ? ORDER BY next_at, id",
                (now,),
            ).fetchall()
            for row in due:
                self._release(db, row, now, projects, roles)

    def _release(
        self, db: sqlite3.Connection, row: sqlite3.Row, now: float, projects: Collection[str],
        roles: Collection[str],
    ) -> None:
        template = json.loads(row["body"])
        card = template["card"]
        schedule_id = row["id"]
        calendar = _calendar(template)
        at = calendar.latest_due(now, row["next_at"])
        if at is not None and (row["project"] not in projects or card["role_id"] not in roles):
            problem = "project" if row["project"] not in projects else "role"
            db.execute(
                "UPDATE schedules SET status = 'paused', next_at = NULL, problem = ? WHERE id = ?",
                (problem, schedule_id),
            )
            return
        if at is not None and db.execute(
            """INSERT INTO schedule_occurrences(schedule_id, scheduled_at) VALUES (?, ?)
               ON CONFLICT (schedule_id, scheduled_at) DO NOTHING""",
            (schedule_id, at),
        ).rowcount:
            outstanding = db.execute(
                """SELECT 1 FROM schedule_occurrences o JOIN cards c ON c.id = o.card_id
                   WHERE o.schedule_id = ? AND c.state != 'done' LIMIT 1""", (schedule_id,),
            ).fetchone()
            if outstanding is None:
                local = datetime.fromtimestamp(at, ZoneInfo(calendar.timezone)).isoformat(timespec="minutes")
                created = self.board._create_card(db, {
                    **card,
                    "description": f"{card['description']}\n\n排程預定時間為 {local}（{calendar.timezone}）。",
                })
                db.execute(
                    "UPDATE schedule_occurrences SET card_id = ? WHERE schedule_id = ? AND scheduled_at = ?",
                    (created["id"], schedule_id, at),
                )
        next_at = calendar.next_after(now)
        db.execute(
            "UPDATE schedules SET status = ?, next_at = ? WHERE id = ?",
            ("active" if next_at is not None else "ended", next_at, schedule_id),
        )
