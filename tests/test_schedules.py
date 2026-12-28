from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

from agent_org.board import Board
from agent_org.schedules import Calendar, schedule_template


def stamp(value):
    return datetime.fromisoformat(value).timestamp()


def template(card, **change):
    fields = {key: value for key, value in card.items() if key != "id"}
    return schedule_template({
        "card": fields,
        "timezone": "Asia/Taipei",
        "start_date": "2026-12-28",
        "time": "19:00",
        **change,
    })


def test_weekly_schedule_keeps_local_time_across_dst():
    schedule = Calendar.parse({
        "timezone": "America/New_York", "start_date": "2026-03-02",
        "time": "09:00", "weekdays": [1],
    })
    before = stamp("2026-03-02T09:00:00-05:00")
    after = stamp("2026-03-09T09:00:00-04:00")
    assert schedule.next_after(before - 1) == before
    assert schedule.next_after(before) == after
    assert schedule.latest_due(after + 1, before) == after


def test_single_schedule_releases_once_after_restart_with_concurrent_runner(tmp_path, card):
    path = tmp_path / "board.db"
    initial = Board(path)
    saved = initial.schedules.create(template(card), now=stamp("2026-12-28T18:00:00+08:00"))
    due = stamp("2026-12-28T19:00:00+08:00")
    assert saved["next_at"] == due
    assert not initial.schedules.needs_release(due - 1)

    reopened = Board(path)
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(
            lambda store: store.schedules.release_due(due + 3600, [card["project"]], [card["role_id"]]),
            (initial, reopened),
        ))
    [task] = reopened.list()
    [row] = reopened.schedules.list(card["project"])
    assert (row["status"], row["next_at"], row["last_at"], row["last_card_id"], row["last_card_state"]) == (
        "ended", None, due, task["id"], "queued",
    )
    assert task["role_id"] == card["role_id"] and task["acceptance"] == card["acceptance"]
    assert "2026-12-28T19:00+08:00" in task["description"]


def test_weekly_schedule_skips_unfinished_work_and_catches_up_only_once(tmp_path, card):
    board = Board(tmp_path / "board.db")
    start = stamp("2026-12-28T18:00:00+08:00")
    monday = stamp("2026-12-28T19:00:00+08:00")
    wednesday = stamp("2026-12-30T19:00:00+08:00")
    last_day = stamp("2027-01-06T19:00:00+08:00")
    project, role = card["project"], card["role_id"]
    schedule = board.schedules.create(template(card, weekdays=[1, 3], end_date="2027-01-06"), now=start)
    board.schedules.release_due(monday, [project], [role])
    [task] = board.list()
    board.block(task["id"], reason="請先補資料")
    board.schedules.release_due(wednesday, [project], [role])
    skipped = board.schedules.get(project, schedule["id"])
    assert (skipped["last_skipped"], skipped["last_at"], skipped["last_card_id"]) == (1, wednesday, task["id"])
    board.unblock(task["id"])
    run = board.claim(task["id"], lease_seconds=60)
    board.complete(task["id"], run["run_id"])
    board.review(task["id"], run["run_id"])
    board.schedules.release_due(last_day, [project], [role])
    final = board.schedules.get(project, schedule["id"])
    assert len(board.list()) == 2
    assert (final["status"], final["last_at"], final["last_skipped"]) == ("ended", last_day, 0)


def test_pause_resume_and_missing_role(tmp_path, card):
    board = Board(tmp_path / "board.db")
    start = stamp("2026-12-28T18:00:00+08:00")
    due = stamp("2026-12-28T19:00:00+08:00")
    later = stamp("2027-01-04T19:00:00+08:00")
    project, role = card["project"], card["role_id"]
    schedule = board.schedules.create(template(card, weekdays=[1]), now=start)
    id = schedule["id"]
    board.set_stopped()
    board.schedules.release_due(due, [project], [role])
    assert board.schedules.get(project, id)["next_at"] == due
    board.set_stopped(False)
    board.schedules.release_due(due, [project], [])
    assert board.schedules.get(project, id)["problem"] == "role"
    assert board.schedules.change(project, id, "resume", now=due)["next_at"] == later
    board.schedules.change(project, id, "pause", now=due)
    board.schedules.release_due(later, [project], [role])
    assert not board.list()
    board.schedules.change(project, id, "end", now=later)
    with pytest.raises(ValueError, match="已結束"):
        board.schedules.change(project, id, "resume", now=later)


def test_expired_weekly_schedule_does_not_run_after_end_date(tmp_path, card):
    board = Board(tmp_path / "board.db")
    schedule = board.schedules.create(
        template(card, weekdays=[1], end_date="2026-12-28"), now=stamp("2026-12-28T18:00:00+08:00"),
    )
    board.schedules.release_due(stamp("2026-12-29T09:00:00+08:00"), [card["project"]], [card["role_id"]])
    assert not board.list()
    assert board.schedules.get(card["project"], schedule["id"])["status"] == "ended"


def test_tool_occurrence_waits_for_previous_tool(tmp_path, card):
    board = Board(tmp_path / "board.db")
    start = stamp("2026-12-28T18:00:00+08:00")
    due = stamp("2026-12-28T19:00:00+08:00")
    spec = template(card, weekdays=[1])
    spec["tool"] = {"id": "test-tool"}
    board.schedules.create(spec, now=start)
    board.schedules.release_due(due, [card["project"]], [card["role_id"]])
    board.schedules.release_due(due + 7 * 86400, [card["project"]], [card["role_id"]])
    assert len(board.schedules.pending_tools()) == 1


def test_a_schedule_that_cannot_open_its_card_does_not_stop_the_others(tmp_path, card):
    board = Board(tmp_path / "board.db")
    start = stamp("2026-12-28T18:00:00+08:00")
    due = stamp("2026-12-28T19:00:00+08:00")
    fields = {key: value for key, value in card.items() if key != "id"}
    with pytest.raises(ValueError, match="missing"):
        board.schedules.create(template({**card, "depends_on": ["missing"]}), now=start)
    first = board.create_card(fields)["id"]
    broken = board.schedules.create(template({**card, "depends_on": [first]}), now=start)
    good = board.schedules.create(template(card), now=start)
    tool = board.schedules.create(template({**card, "depends_on": [first]}, tool={"id": "look"}), now=start)
    board.cancel(first, by="human")
    board.schedules.release_due(due, [card["project"]], [card["role_id"]])
    [run] = board.schedules.pending_tools()
    assert board.schedules.finish_tool(run["id"], version=1, status="needs_ai", summary="Something is new") is None
    project = card["project"]
    states = {id: board.schedules.get(project, id) for id in (broken["id"], good["id"], tool["id"])}
    assert [(row["status"], row["problem"]) for row in states.values()] == [
        ("paused", "card"), ("ended", None), ("paused", "card"),
    ]
    assert [row["state"] for row in board.list()] == ["cancelled", "queued"]
    assert not board.schedules.needs_release(due) and not board.schedules.pending_tools()
