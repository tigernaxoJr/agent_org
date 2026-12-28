"""The order of tasks, what one hands to the next, and taking work back."""

import json
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier, Event, Thread
from time import monotonic, sleep
from types import SimpleNamespace

import pytest
from test_requests import LANE, ask, finish, status
from test_runner import (  # noqa: F401 - org_repo is a fixture
    CommitAdapter,
    _commit,
    _run_until,
    _runner,
    _work_runner,
    org_repo,
)

import agent_org.board as board_module
from agent_org.adapters.base import RunResult
from agent_org.api import requests
from agent_org.api.actions import ActionError, Actions
from agent_org.board import Board, InvalidTransition, RunLog
from agent_org.runner import handoff
from agent_org.runner.worktree import git


def new(card, *needs, **fields):
    return {key: value for key, value in card.items() if key != "id"} | {"depends_on": list(needs)} | fields


@pytest.fixture
def store(tmp_path):
    return Board(tmp_path / "board.db")


@pytest.fixture
def actions(tmp_path, store):
    return Actions(store, tmp_path, config_path=tmp_path / "config.yaml")


# ---------- order ----------


def test_a_card_waits_for_the_cards_it_depends_on(store, card):
    first = store.create_card(new(card))["id"]
    second = store.create_card(new(card, first))["id"]

    assert [row["id"] for row in store.startable()] == [first]
    assert store.claim(second, lease_seconds=60) is None
    waiting = {row["id"]: row["waiting_for"] for row in store.board_cards()}
    assert waiting == {first: [], second: [first]}
    assert next(row["reason"] for row in store.card_summaries()[1] if row["id"] == second) == f"waiting_for {first}"

    finish(store, first)
    assert [row["id"] for row in store.startable()] == [second]
    assert store.claim(second, lease_seconds=60)["id"] == second


def test_an_answer_from_the_person_can_come_first(store, card):
    question = store.create_card(new(card, kind="human_action"))["id"]
    task = store.create_card(new(card, question))["id"]
    follow_up = store.create_card(new(card, task, kind="human_action"))["id"]

    # The person is not asked about the follow-up before its time.
    needs = {row["id"] for group in requests.listing(store)["requests"] for row in group["cards"]
             if group["status"] == "needs_you"}
    assert needs == {question}
    store.resolve_card(question, by="human-ui", note="用測試環境的帳號")
    assert [row["id"] for row in store.startable()] == [task]
    finish(store, task)
    assert follow_up in {row["id"] for row in store.startable()}


def test_dependencies_must_exist_and_stay_in_the_project_of_a_running_card(store, card):
    with pytest.raises(ValueError, match="T-0404"):
        store.create_card(new(card, "T-0404"))
    other = store.create_card(new(card, project="other"))["id"]
    own = store.create_card(new(card))["id"]
    run_id = store.claim(own, lease_seconds=60)["run_id"]
    with pytest.raises(ValueError, match=other):
        store.create_card(new(card, other), run_id=run_id, card_id=own)
    # The orchestrator may order work across projects.
    assert store.create_card(new(card, other))["depends_on"] == [other]


def test_a_batch_names_earlier_cards(store, card):
    results = store.create_cards([
        {**new(card), "id": "api"},
        new(card, "api"),
        new(card, "later"),
        {**new(card), "id": "later", "title": ""},
        new(card, "later"),
    ])
    assert store.get(results[1]["id"])["depends_on"] == [results[0]["id"]]
    assert "later" in results[2]["error"]
    assert "error" in results[3] and "later" in results[4]["error"]


def test_the_next_card_gets_the_report_and_the_files(org_repo, card):  # noqa: F811
    seen = {}

    def work(cwd, attempt):
        inputs = cwd / ".org-inputs"
        seen[attempt] = {path.relative_to(inputs).as_posix(): path.read_text(encoding="utf-8")
                         for path in inputs.rglob("*") if path.is_file()} if inputs.exists() else {}
        if attempt == 1:
            (cwd / "report.csv").write_text("month,total\n", encoding="utf-8")
            _commit(cwd, {"source.txt": "first", ".gitignore": "report.csv\n"})
        else:
            _commit(cwd, {"second.txt": "second"})

    runner, adapter = _work_runner(org_repo, work)
    runner.store.create_card({**card, "id": "first", "scope": {"paths": []}})
    runner.store.create_card(new(card, "first", id="second", scope={"paths": []}))
    submitted, prompts = adapter.run_headless, []

    def submit(request, *, tools=None):
        prompts.append(request.prompt)
        result = submitted(request, tools=tools)
        if adapter.attempts == 1:
            run_id = runner.store.get("first")["run_id"]
            runner.store.submit_result("first", run_id, {
                "outcome": "done", "summary": "整理好每月總額。", "artifacts": ["report.csv", "source.txt"],
            })
        return result

    adapter.run_headless = submit
    runner.run_once()
    assert runner.store.get("second")["state"] == "queued" and adapter.attempts == 1
    _run_until(runner, "second", "done", passes=1)

    assert seen[2] == {"first/report.csv": "month,total\n"}  # source.txt was merged.
    assert "整理好每月總額。" in prompts[1] and ".org-inputs/first/report.csv" in prompts[1]
    _, target = org_repo
    assert ".org-inputs" not in git(target, "ls-files").stdout


def test_work_that_was_not_merged_is_named_by_its_branch(org_repo, card):  # noqa: F811
    runner, adapter = _work_runner(
        org_repo, lambda cwd, attempt: _commit(cwd, {f"{attempt}.txt": "x"}), auto_merge=False,
    )
    runner.store.create_card({**card, "id": "first", "scope": {"paths": []}})
    runner.store.create_card(new(card, "first", id="second", scope={"paths": []}))
    run_headless, prompts = adapter.run_headless, []
    adapter.run_headless = lambda request, *, tools=None: (
        prompts.append(request.prompt) or run_headless(request, tools=tools)
    )
    runner.run_once()
    runner.run_once()
    assert "org/first" not in prompts[0] and "org/first" in prompts[1]


def test_an_attachment_may_have_the_name_of_an_earlier_card(store, card, tmp_path):
    first = store.create_card(new(card))["id"]
    run_id = finish(store, first, {"artifacts": ["result.txt"]})
    source = tmp_path / "runs" / run_id / "artifacts" / "result.txt"
    source.parent.mkdir(parents=True)
    source.write_text("from the first card", encoding="utf-8")
    inputs = tmp_path / "worktree" / ".org-inputs"
    inputs.mkdir(parents=True)
    (inputs / first).write_text("attached", encoding="utf-8")
    text = handoff.stage(store, store.create_card(new(card, first)), tmp_path / "worktree")
    [copy] = inputs.glob("*/result.txt")
    assert copy.read_text(encoding="utf-8") == "from the first card" and copy.parent.name in text


# ---------- cancelling ----------


def test_cancelling_takes_back_the_card_and_what_waits_for_it(store, card):
    first = store.create_card(new(card))["id"]
    second = store.create_card(new(card, first))["id"]
    third = store.create_card(new(card, second))["id"]
    other = store.create_card(new(card))["id"]

    assert store.cancel(first, by="human-ui") == [first, second, third]
    assert [row["id"] for row in store.startable()] == [other]
    assert store.history(first)[-1]["reason"] == "cancelled by human-ui"
    assert store.card_counts()["cancelled"] == 3
    with pytest.raises(InvalidTransition):
        store.cancel(first, by="human-ui")
    # It does not hold back new or restored work.
    with pytest.raises(ValueError, match=first):
        store.create_card(new(card, first))
    store.unblock_by_human(second)
    assert second in {row["id"] for row in store.startable()}


def test_finished_or_merging_work_cannot_be_cancelled(store, card):
    done = store.create_card(new(card))["id"]
    finish(store, done)
    with pytest.raises(InvalidTransition):
        store.cancel(done, by="human-ui")
    merging = store.create_card(new(card))["id"]
    run_id = store.claim(merging, lease_seconds=60)["run_id"]
    store.record_run(run_id, RunLog(exit_code=0))
    store.complete(merging, run_id)
    store.record_merge(merging, run_id, progress={"original": "a"})
    store.record_merge(merging, run_id, progress={"original": "a", "candidate": "b"})
    with pytest.raises(InvalidTransition):
        store.cancel(merging, by="human-ui")


def test_cancelling_stops_the_running_cli_and_keeps_its_work(org_repo, card):  # noqa: F811
    started, stopped = Event(), []

    class Slow(CommitAdapter):
        def run_headless(self, request, *, tools=None):
            _commit(request.cwd, {"source.txt": "committed"})
            (request.cwd / "draft.txt").write_text("not committed", encoding="utf-8")
            started.set()
            deadline = monotonic() + 20
            while not request.cancelled() and monotonic() < deadline:
                sleep(0.02)
            stopped.append(request.cancelled())
            return RunResult(130, stderr="stopped")

    runner = _runner(org_repo, Slow(passing=True))
    runner.store.create_card(card)
    worker = Thread(target=runner.run_once)
    worker.start()
    assert started.wait(10)
    assert runner.store.cancel(card["id"], by="human-ui") == [card["id"]]
    worker.join(10)
    assert not worker.is_alive() and stopped == [True]

    current = runner.store.get(card["id"])
    assert (current["state"], current["retry_count"], current["run_id"]) == ("cancelled", 0, None)
    assert not (runner.config.runtime_root / "worktrees" / card["id"]).exists()
    _, target = org_repo
    files = git(target, "ls-tree", "--name-only", f"org/{card['id']}").stdout.split()
    assert "draft.txt" in files and git(target, "show", "main:source.txt").stdout == "original\n"
    # The lock of its paths is free for other work.
    assert not runner.router.state.paths_busy(card["project"], [])


def test_restored_work_continues_from_what_was_kept(org_repo, card):  # noqa: F811
    seen = []

    def work(cwd, attempt):
        seen.append((cwd / "source.txt").read_text(encoding="utf-8"))
        _commit(cwd, {"source.txt": f"attempt {attempt}"})
        if attempt == 1:
            runner.store.cancel(card["id"], by="human-ui")
            return RunResult(130)

    runner, _ = _work_runner(org_repo, work)
    runner.store.create_card(card)
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "cancelled"
    runner.store.unblock_by_human(card["id"], note="還是需要")
    _run_until(runner, card["id"], "done", passes=1)
    assert seen == ["original\n", "attempt 1"]


def test_a_schedule_does_not_wait_for_a_cancelled_card(store, card):
    from agent_org.schedules import schedule_template

    schedule = store.schedules.create(schedule_template({
        "card": {key: value for key, value in card.items() if key != "id"}, "timezone": "UTC",
        "start_date": "2020-01-01", "time": "00:00", "weekdays": [1, 2, 3, 4, 5, 6, 7],
    }), now=0)
    day, start = 86400, 1_600_000_000
    store.schedules.release_due(start, [card["project"]], [card["role_id"]])
    [opened] = store.list()
    store.cancel(opened["id"], by="human-ui")
    store.schedules.release_due(start + day, [card["project"]], [card["role_id"]])
    assert len(store.list()) == 2
    assert store.schedules.get(card["project"], schedule["id"])["last_card_id"] != opened["id"]


# ---------- requests ----------


def test_a_request_can_be_cancelled_as_a_whole(store, card, actions):
    root, (first, second) = ask(store, card, "做兩件事", count=2)
    question = store.create_card(new(card, kind="human_action"))["id"]
    finish(store, first)
    result = actions.handle("/requests/cancel", {"id": root})
    assert result == {"ok": True, "cancelled": [second]}
    [group] = [row for row in requests.listing(store)["requests"] if row["id"] == root]
    # What was finished before still waits for the person.
    assert (group["status"], group["done"], group["total"]) == ("to_review", 1, 1)
    with pytest.raises(ActionError) as error:
        actions.handle("/requests/cancel", {"id": root})
    assert error.value.status == 409
    assert actions.handle("/requests/cancel", {"id": f"t{question}"})["cancelled"] == [question]
    assert status(store, f"t{question}") == "cancelled"
    assert requests.listing(store)["counts"]["cancelled"] == 1


def test_one_card_can_be_cancelled_and_brought_back(store, card, actions):
    first = store.create_card(new(card))["id"]
    second = store.create_card(new(card, first))["id"]
    assert actions.handle(f"/cards/{first}/cancel", {}) == {"ok": True, "cancelled": [first, second]}
    entries = [json.loads(line) for line in (store.path.parent / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    assert (entries[-1]["action"], entries[-1]["target"]) == ("cancel_card", f"card:{first}")
    assert actions.handle(f"/cards/{first}/unblock", {})["state"] == "queued"
    for path, code in ((f"/cards/{first[:-1]}9/cancel", 404), ("/cards/a b/cancel", 400)):
        with pytest.raises(ActionError) as error:
            actions.handle(path, {})
        assert error.value.status == code


def test_a_finished_turn_does_not_revive_a_cancelled_request(store, card):
    root, [only] = ask(store, card, "做一件事")
    store.cancel(only, by="human-ui")
    assert status(store, root) == "cancelled"
    turn, run_id = store.begin_chat(LANE, "還是做吧", None, root)
    assert status(store, root) == "running"
    store.create_card(new(card), run_id=run_id)
    store.finish_chat(LANE, turn, run_id, "ok", "好", RunLog(exit_code=0), None)
    assert status(store, root) == "running"


# ---------- upgrade ----------


def test_a_board_from_before_cancelling_is_upgraded(tmp_path, card, monkeypatch):
    schema = (Path(board_module.__file__).with_name("schema.sql")).read_text(encoding="utf-8")
    old = schema.replace(", 'cancelled')", ")")
    assert old != schema
    # Neither did the first boards have these columns, one of which has an index.
    old = re.sub(r"^ +(review_of|cli_version) .*\n", "", old, flags=re.MULTILINE)
    old = re.sub(r"CREATE UNIQUE INDEX IF NOT EXISTS active_review_by_executor.*?;", "", old, flags=re.DOTALL)
    path = tmp_path / "board.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(old)
        for number in (2, 1):
            db.execute("INSERT INTO cards (id, state, body, budget_base) VALUES (?, 'queued', ?, 7)",
                       (f"T-{number}", json.dumps({**card, "id": f"T-{number}", "retry_count": 0, "rejections": []})))
            db.execute("INSERT INTO transitions (card_id, to_state, occurred_at) VALUES (?, 'queued', 1)", (f"T-{number}",))
        db.commit()

    for _ in range(2):
        store = Board(path)
    assert [row["id"] for row in store.list()] == ["T-2", "T-1"]  # The order they were created in.
    assert store.cancel("T-2", by="human-ui") == ["T-2"]
    run_id = store.claim("T-1", lease_seconds=60)["run_id"]
    assert store.get_run(run_id)["card_id"] == "T-1"
    assert {"review_of", "cli_version"} <= store.get_run(run_id).keys()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("SELECT budget_base FROM cards WHERE id = 'T-1'").fetchone() == (7,)
        assert "cards_before" not in " ".join(row[0] or "" for row in db.execute("SELECT sql FROM sqlite_master"))


def test_two_programs_can_open_an_older_board_at_once(tmp_path, monkeypatch):
    path = tmp_path / "board.db"
    Board(path)
    ready = Barrier(2)

    def add_columns(db, schema, original=Board._add_columns):
        ready.wait(5)
        original(db, schema)

    monkeypatch.setattr(Board, "_add_columns", staticmethod(add_columns))
    for _ in range(3):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("ALTER TABLE runs DROP COLUMN accepted_by")
        with ThreadPoolExecutor(2) as pool:
            assert len(list(pool.map(Board, [path, path]))) == 2


def test_only_the_turn_of_a_cancelled_request_is_stopped(store, card, actions):
    chat = actions.chat = SimpleNamespace(lane=LANE)
    ids = [store.queue_chat(chat.lane, text, request=request) for text, request in (("改大一點", "c1"), ("別的事", None))]
    first, run_id = store.begin_chat(LANE, "幫登入頁加上忘記密碼")
    assert store.stop_request(LANE, "c1") and store.chat_cancelled(LANE, first)
    assert [row["id"] for row in store.queued_chats(LANE)] == ids[1:]
    store.finish_chat(LANE, first, run_id, "stopped", "", RunLog(), None)
    other, _ = store.begin_chat(LANE, "別的事", queued=ids[1])
    assert not store.stop_request(LANE, "c1") and not store.chat_cancelled(LANE, other)


def test_work_that_is_in_the_project_cannot_be_cancelled(store, card):
    id = store.create_card({key: value for key, value in card.items() if key != "id"})["id"]
    run_id = store.claim(id, lease_seconds=60)["run_id"]
    store.record_run(run_id, RunLog(exit_code=0))
    store.complete(id, run_id)
    store.record_merge(id, run_id, progress={"candidate": "a" * 40, "submodules_pending": True}, error="lib")
    store.block_review(id, run_id, reason="lib")
    with pytest.raises(InvalidTransition):
        store.cancel(id, by="human")
    assert store.unblock_by_human(id)["state"] == "in_review"
    store.record_merge(id, run_id, progress={"candidate": "a" * 40}, error="conflict")
    store.block_review(id, run_id, reason="conflict")
    assert store.cancel(id, by="human") == [id]


def test_a_finished_conversation_cannot_cancel(store, card):
    id = store.create_card({key: value for key, value in card.items() if key != "id"})["id"]
    turn, run_id = store.begin_chat(LANE, "幫忙看一下")
    store.finish_chat(LANE, turn, run_id, "ok", "好", RunLog(), None)
    with pytest.raises(PermissionError):
        store.cancel(id, by="orchestrator", run_id=run_id)
    _, run_id = store.begin_chat(LANE, "不做了")
    assert store.cancel(id, by="orchestrator", run_id=run_id) == [id]
