import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from multiprocessing import get_context
from threading import Barrier

import pytest
from jsonschema import ValidationError

from agent_org import api
from agent_org.api.http import _response
from agent_org.artifacts import QUOTA_HOLD
from agent_org.board import Board, InvalidTransition, RunLog
from agent_org.config import Limits
from agent_org.runner.worktree import safe_component
from agent_org.validation import card_error, valid_card_id


def test_existing_board_adds_request_tables_without_losing_cards(board, card):
    with closing(sqlite3.connect(board.path)) as db:
        db.execute("DROP TABLE request_revisions")
        db.execute("DROP TABLE request_acceptances")
        db.commit()

    reopened = Board(board.path)
    assert reopened.get(card["id"])["title"] == card["title"]
    with closing(sqlite3.connect(board.path)) as db:
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master")}
    assert {"request_revisions", "request_acceptances"} <= names


def test_submit_and_review(board, card):
    card_id = card["id"]
    assert board.get(card_id)["state"] == "queued"
    assert board.get("unknown") is None
    assert board.list(state="queued")[0]["id"] == card_id
    claim = board.claim(card_id, lease_seconds=60)
    run_id = claim["run_id"]
    assert claim["state"] == "claimed"
    assert claim["lease_expires_at"] is not None
    assert board.claim(card_id, lease_seconds=60) is None
    with pytest.raises(InvalidTransition):
        board.review(card_id, run_id)
    with pytest.raises(InvalidTransition):
        board.complete(card_id, "unrelated-run")
    assert board.complete(card_id, run_id)["lease_expires_at"] is None
    assert board.get(card_id)["state"] == "in_review"
    assert board.review(card_id, run_id)["outcome"] == "done"
    with pytest.raises(InvalidTransition):
        board.block(card_id, reason="already done")

    history = board.history(card_id)
    assert [entry["from_state"] for entry in history] == [
        None,
        "queued",
        "claimed",
        "in_review",
    ]
    assert [entry["to_state"] for entry in history] == [
        "queued",
        "claimed",
        "in_review",
        "done",
    ]
    assert [entry["run_id"] for entry in history[1:]] == [run_id] * 3


def test_reject_requires_lesson_and_blocks_after_three_retries(board, card, lesson):
    card_id = card["id"]
    for count in range(1, 5):
        run_id = board.claim(card_id, lease_seconds=60)["run_id"]
        board.complete(card_id, run_id)
        with pytest.raises(ValidationError):
            board.reject(card_id, run_id, reason="no lesson", lesson={})
        with pytest.raises(ValueError, match="source_card"):
            board.reject(
                card_id,
                run_id,
                reason="wrong card",
                lesson={**lesson, "source_card": "X"},
            )
        rejected = board.reject(
            card_id, run_id, reason=f"failure {count}", lesson=lesson
        )
        assert rejected["state"] == ("blocked" if count == 4 else "queued")
        assert rejected["retry_count"] == count
        assert rejected["rejections"] == [f"failure {i}" for i in range(1, count + 1)]
        assert rejected["lesson"] == lesson
        assert board.history(card_id)[-1]["lesson"] == lesson
    assert rejected["outcome"] == "blocked"
    assert board.claim(card_id, lease_seconds=60) is None
    unblocked = board.unblock(card_id)
    assert unblocked["state"] == "queued"
    assert unblocked["retry_count"] == 4
    assert "outcome" not in unblocked


@pytest.mark.parametrize("reason", ["auth", "quota", "session_busy"])
def test_temporary_failure_does_not_count_as_rejection(board, card, reason):
    card_id = card["id"]
    run_id = board.claim(card_id, lease_seconds=60)["run_id"]
    requeued = board.requeue_no_penalty(card_id, run_id, reason=reason)
    assert requeued["state"] == "queued"
    assert requeued["retry_count"] == 0
    assert requeued["rejections"] == []
    assert requeued["run_id"] is None
    assert board.history(card_id)[-1]["reason"] == reason


def test_same_refusal_in_a_row_blocks_with_the_reason(board, card):
    card_id = card["id"]

    def refuse(reason):
        run_id = board.claim(card_id, lease_seconds=60)["run_id"]
        return board.requeue_no_penalty(card_id, run_id, reason=reason, give_up="請重新登入。")["state"]

    states = [refuse(reason) for reason in ("auth", "quota", "auth", "auth", "auth")]
    # A dispatch that never started a run neither counts nor starts the count again.
    board.release_dispatch(card_id, board.claim(card_id, lease_seconds=60)["run_id"], reason="path_busy")
    states += [refuse("auth"), refuse("auth")]
    assert states == ["queued"] * 6 + ["blocked"]
    assert board.history(card_id)[-1]["reason"] == "請重新登入。" and board.get(card_id)["retry_count"] == 0
    board.unblock(card_id)
    assert [refuse("auth"), refuse("session_busy")] == ["queued"] * 2


def test_waiting_capacity(board, card, monkeypatch):
    card_id = card["id"]
    monkeypatch.setattr("agent_org.board.time", lambda: 100.0)
    run_id = board.claim(card_id, lease_seconds=60)["run_id"]
    waiting = board.waiting_capacity(card_id, run_id=run_id, reset_at=120.0)
    assert waiting["state"] == "queued"
    assert waiting["waiting_capacity"] is True
    assert waiting["capacity_reset_at"] == 120.0
    assert waiting["retry_count"] == 0
    assert board.claim(card_id, lease_seconds=60) is None
    monkeypatch.setattr("agent_org.board.time", lambda: 120.0)
    claimed = board.claim(card_id, lease_seconds=60)
    assert claimed["waiting_capacity"] is False
    assert claimed["capacity_reset_at"] is None

    board.requeue_no_penalty(card_id, claimed["run_id"], reason="quota")
    board.waiting_capacity(card_id, reset_at=None)
    assert board.claim(card_id, lease_seconds=60) is None
    assert board.clear_waiting_capacity(card_id)["waiting_capacity"] is False
    assert board.claim(card_id, lease_seconds=60) is not None


def test_lease_expiry_fences_old_run(board, card, monkeypatch):
    card_id = card["id"]
    monkeypatch.setattr("agent_org.board.time", lambda: 100.0)
    old_run = board.claim(card_id, lease_seconds=10)["run_id"]
    other = board.create_card({**card, "id": "T-0124"})
    other_run = board.claim(other["id"], lease_seconds=20)["run_id"]
    monkeypatch.setattr("agent_org.board.time", lambda: 110.0)
    with pytest.raises(InvalidTransition, match="expired"):
        board.complete(card_id, old_run)
    assert not board.reclaim(card_id, other_run)
    assert board.reclaim(card_id, old_run)
    assert not board.reclaim(card_id, old_run)
    assert board.get(other["id"])["state"] == "claimed"
    assert board.get(card_id)["retry_count"] == 0
    assert board.history(card_id)[-1]["reason"] == "lease_expired"
    run_id = board.claim(card_id, lease_seconds=60)["run_id"]
    assert run_id != old_run
    with pytest.raises(InvalidTransition, match="another run"):
        board.complete(card_id, old_run)
    board.complete(card_id, run_id)
    assert not board.reclaim(card_id, run_id)
    assert board.review(card_id, run_id)["state"] == "done"


def test_stop_and_manual_block(board, card):
    card_id = card["id"]
    board.set_stopped()
    reopened = Board(board.path)
    assert reopened.is_stopped()
    assert reopened.claim(card_id, lease_seconds=60) is None
    reopened.set_stopped(False)
    assert not board.is_stopped()
    run_id = board.claim(card_id, lease_seconds=60)["run_id"]
    board.set_stopped()
    assert board.block(card_id, reason="operator hold")["outcome"] == "blocked"
    with pytest.raises(InvalidTransition):
        board.complete(card_id, run_id)
    assert board.unblock(card_id)["state"] == "queued"
    with pytest.raises(InvalidTransition):
        board.unblock(card_id)
    assert board.claim(card_id, lease_seconds=60) is None


def test_create_validates_and_run_id_conflict_rolls_back(board, card):
    with pytest.raises(ValidationError):
        board.create_card({**card, "id": "invalid", "session_id": "never-on-a-card"})
    assert board.get("invalid") is None
    with pytest.raises(ValueError, match="prior"):
        board.create_card({**card, "id": "historical", "retry_count": 1})
    board.claim(card["id"], lease_seconds=60, run_id="run-1")
    board.create_card({**card, "id": "T-0124"})
    with pytest.raises(sqlite3.IntegrityError):
        board.claim("T-0124", lease_seconds=60, run_id="run-1")
    assert board.get("T-0124")["state"] == "queued"
    assert len(board.history("T-0124")) == 1
    assert board.claim("T-0124", lease_seconds=60) is not None


def test_sqlite_settings_and_run_log(board, card):
    with closing(sqlite3.connect(board.path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    with board._connect() as db:
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 5000

    run_id = board.claim(card["id"], lease_seconds=60)["run_id"]
    assert board.get_run(run_id)["cached_input_tokens"] is None
    log = RunLog(
        provider="fake",
        profile="default",
        model="test-model",
        model_tier="medium",
        cli_version="1",
        session_id="test-session",
        resumed=True,
        forked=False,
        cached_input_tokens=0,
        uncached_input_tokens=120,
        output_tokens=30,
        role_version="1",
        skill_commit_sha="test-sha",
        exit_code=0,
        artifact_path="result.txt",
        skills=({"path": "verification-gate", "version": "1"},),
        retrieval=(
            {
                "tool": "search_history",
                "query": "billing",
                "ids": [],
                "index_version": "1",
            },
        ),
    )
    board.record_run(run_id, log)
    stored = Board(board.path).get_run(run_id)
    assert stored["role_id"] == card["role_id"]
    assert stored["card_id"] == card["id"]
    assert stored["recorded_at"] >= stored["claimed_at"]
    assert stored["retrieval"] == list(log.retrieval)
    assert stored["skills"] == list(log.skills)
    assert stored["resumed"] is True
    assert stored["cached_input_tokens"] == 0
    assert stored["uncached_input_tokens"] == 120
    assert stored["output_tokens"] == 30
    assert stored["model_tier"] == "medium"


def test_simultaneous_threads_claim_once(board, card):
    barrier = Barrier(8)

    def claim():
        barrier.wait(timeout=15)
        return board.claim(card["id"], lease_seconds=60)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: claim(), range(8)))
    assert sum(result is not None for result in results) == 1
    assert [event["to_state"] for event in board.history(card["id"])] == [
        "queued",
        "claimed",
    ]


def _claim_in_process(path, card_id, barrier, output):
    board = Board(path)
    barrier.wait(timeout=20)
    claim = board.claim(card_id, lease_seconds=60)
    output.put(claim["run_id"] if claim is not None else None)


def test_simultaneous_spawned_processes_claim_once(board, card):
    ctx = get_context("spawn")
    output = ctx.Queue()
    barrier = ctx.Barrier(3)
    processes = [
        ctx.Process(
            target=_claim_in_process, args=(board.path, card["id"], barrier, output)
        )
        for _ in range(3)
    ]
    try:
        for process in processes:
            process.start()
        results = [output.get(timeout=25) for _ in processes]
        for process in processes:
            process.join(timeout=10)
            assert process.exitcode == 0
        assert sum(run_id is not None for run_id in results) == 1
        assert board.get(card["id"])["run_id"] in results
        assert [event["to_state"] for event in board.history(card["id"])] == [
            "queued",
            "claimed",
        ]
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
        output.close()
        output.join_thread()


def test_board_numbers_cards_without_an_id(board, card):
    fields = {key: value for key, value in card.items() if key != "id"}
    created = board.create_card(fields)  # The fixture is T-0123.
    assert created["id"] == "T-0124" and board.get("T-0124")["title"] == card["title"]
    # Only plain numbers count, and one too long for an integer is ignored.
    for used in ("T-0abc", "T-99999999999999999999", "X-9000", "T-10007"):
        board.create_card({**card, "id": used})
    assert board.create_card(fields)["id"] == "T-10008"
    with pytest.raises(sqlite3.IntegrityError):
        board.create_card(card)


@pytest.mark.parametrize("card_id", ["付款-001", "T-1.2", "billing/T-1", "-x", "con", "T-1\n", "", "a" * 129, 7])
def test_card_id_follows_the_worktree_rule(board, card, card_id):
    with pytest.raises(ValueError):
        safe_component(str(card_id) if isinstance(card_id, str) else "")
    with pytest.raises(ValidationError) as error:
        board.create_card({**card, "id": card_id})
    assert card_error(error.value).startswith("ID 只能用")
    assert valid_card_id("CONSOLE-1") and valid_card_id("a" * 128)


def test_batch_renumbers_cards_and_their_references(board, card):
    def linked(*related, **changes):
        return {**card, "context": {"related_cards": list(related), "lessons": []}, **changes}

    _, run_id = board.begin_chat("human:test", "open some cards")
    unnumbered = linked("T-0123", "T-0001")
    del unnumbered["id"]
    results = board.create_cards([
        linked("付款", id="T-0123"),  # Taken by the fixture.
        linked("T-0123", "T-0999", id="付款"),
        linked("T-0125", id="T-0125"),  # Taken by the number that 付款 got.
        linked(id="broken", scope={"paths": "src"}),
        unnumbered,
        linked("broken", id="T-0125", title="Same name again"),
    ], run_id=run_id)
    assert [row.get("id") for row in results] == ["T-0124", "T-0125", "T-0126", None, "T-0127", "T-0128"]
    assert results[3]["error"].startswith("scope.paths：")
    related = {row["id"]: board.get(row["id"])["context"]["related_cards"] for row in results if "id" in row}
    assert related == {
        "T-0124": ["T-0125"], "T-0125": ["T-0124", "T-0999"], "T-0126": ["T-0126"],
        "T-0127": ["T-0124", "T-0001"], "T-0128": [],
    }
    assert [row["id"] for row in board.chat_cards(run_id)] == [row["id"] for row in results if "id" in row]


def test_only_an_active_run_opens_cards_in_its_own_project(board, card):
    fields = {key: value for key, value in card.items() if key != "id"}
    run_id = board.claim(card["id"], lease_seconds=60)["run_id"]
    owner = {"run_id": run_id, "card_id": card["id"]}
    assert board.create_card(fields, **owner)["id"] == "T-0124"
    other = {**fields, "project": "elsewhere"}
    with pytest.raises(ValueError, match="billing-service"):
        board.create_card(other, **owner)
    assert "billing-service" in board.create_cards([other], **owner)[0]["error"]
    board.block(card["id"], reason="stopped by a person")
    for create in (lambda: board.create_card(fields, **owner), lambda: board.create_cards([fields], **owner)):
        with pytest.raises(InvalidTransition):
            create()
    chat = board.start_interactive("orchestrator", "codex")
    assert board.create_card(other, run_id=chat)["project"] == "elsewhere"
    board.finish_interactive(chat, 0)
    with pytest.raises(PermissionError):
        board.create_card(fields, run_id=chat)


def test_lease_renewal_needs_the_holding_run(board, card, monkeypatch):
    monkeypatch.setattr("agent_org.board.time", lambda: 100.0)
    run_id = board.claim(card["id"], lease_seconds=10)["run_id"]
    assert board.renew_lease(card["id"], run_id, 200.0)
    assert board.renew_lease(card["id"], run_id, 150.0)
    assert board.get(card["id"])["lease_expires_at"] == 200.0
    assert not board.renew_lease(card["id"], "another-run", 300.0)
    monkeypatch.setattr("agent_org.board.time", lambda: 199.0)
    board.complete(card["id"], run_id)
    assert not board.renew_lease(card["id"], run_id, 300.0)


def test_requests_to_a_person_can_be_resolved_and_asked_again(board, card):
    with pytest.raises(InvalidTransition, match="task"):
        board.resolve_card(card["id"], by="human-ui")
    request = board.create_card({**card, "id": "login", "kind": "human_action"})
    assert board.resolve_card(request["id"], by="human-ui")["outcome"] == "done"
    assert board.history("login")[-1]["reason"] == "resolved by human-ui"
    with pytest.raises(InvalidTransition):
        board.resolve_card("login", by="human-ui")
    assert board.reopen_card("login", reason="expired again")["state"] == "queued"
    board.block("login", reason="waiting")
    assert board.resolve_card("login", by="runner")["state"] == "done"


def test_chat_rows_page_by_round_and_carry_their_cards(board, card):
    lane, runs = "human:test", []
    for number in range(4):
        turn, run_id = board.begin_chat(lane, f"question {number}")
        runs.append((turn, run_id))
        if number == 2:
            board.create_card({**card, "id": "T-0200"}, run_id=run_id)
        board.finish_chat(lane, turn, run_id, "ok", f"answer {number}", RunLog(), None)
    board.begin_chat(lane, "still running")
    everything = board.chat_rows(lane)
    assert len(everything) == 9
    recent = board.chat_rows(lane, limit=3)
    assert [row["text"] for row in recent] == [
        "question 2", "answer 2", "question 3", "answer 3", "still running",
    ]
    assert recent == everything[-5:]
    assert recent[1]["cards"] == board.chat_cards(runs[2][1]) == [
        {"id": "T-0200", "title": card["title"], "state": "queued"}
    ]
    assert recent[2]["cards"] == []
    assert board.chat_rows(lane, after=recent[3]["turn"]) == recent[4:]
    assert board.chat_rows(lane, after=recent[1]["turn"], limit=50) == recent[2:]


def _limits(card=100, day=10_000):
    return Limits(tokens_per_card=card, tokens_per_day=day, max_concurrency=5)


def test_artifact_quota_holds_the_lane_without_using_a_concurrency_slot(tmp_path, card):
    board = Board(tmp_path / "board.db")
    card_id = card["id"]
    board.create_card(card | {"lane_id": "lane-a"})
    board.create_card(card | {"id": "T-0124", "lane_id": "lane-a"})
    board.create_card(card | {"id": "T-0125", "lane_id": "lane-b"})
    limits = Limits(tokens_per_card=100, tokens_per_day=1000, max_concurrency=1)
    run_id = board.claim(card_id, lease_seconds=60, limits=limits, serialize_lane=True)["run_id"]
    board.record_run(run_id, RunLog(exit_code=0))
    board.complete(card_id, run_id)
    board.save_review_artifacts(card_id, run_id, hold=QUOTA_HOLD, submission=None)

    assert board.claim("T-0124", lease_seconds=60, limits=limits, serialize_lane=True) is None
    assert board.claim("T-0125", lease_seconds=60, limits=limits, serialize_lane=True) is not None


def _spend(board, card_id, tokens, limits=None):
    """Run a card once and put it back in the queue."""
    run_id = board.claim(card_id, lease_seconds=60, limits=limits)["run_id"]
    board.record_run(run_id, RunLog(provider="fake", exit_code=0, output_tokens=tokens))
    board.release_dispatch(card_id, run_id, reason="retry")


def test_spent_card_is_blocked_and_unblocking_gives_a_new_budget(board, card):
    card_id, limits = card["id"], _limits()
    _spend(board, card_id, 1234, limits)
    assert board.claim(card_id, lease_seconds=60, limits=limits) is None
    blocked = board.get(card_id)
    assert (blocked["state"], blocked["dispatch_hold"]) == ("blocked", "card_token_budget")
    reason = board.history(card_id)[-1]["reason"]
    assert "1,234" in reason and "上限 100" in reason and "重新開始" in reason

    for note in ("continue", "once more"):
        assert board.unblock_by_human(card_id, note=note)["dispatch_hold"] is None
        claimed = board.claim(card_id, lease_seconds=60, limits=limits)
        assert claimed["token_budget"] == 100
        board.record_run(claimed["run_id"], RunLog(provider="fake", exit_code=0, output_tokens=100))
        board.release_dispatch(card_id, claimed["run_id"], reason="retry")
        assert board.claim(card_id, lease_seconds=60, limits=limits) is None
        assert board.get(card_id)["state"] == "blocked"


def test_schema_includes_all_run_log_fields(board):
    expected = set(RunLog.__dataclass_fields__)
    with board._connect() as db:
        for table in ("runs", "interactive_runs"):
            columns = {row["name"] for row in db.execute(f"PRAGMA table_xinfo({table})")}
            assert expected <= columns, f"{table} missing {sorted(expected - columns)}"


def test_daily_limit_starts_again_at_local_midnight(board, card, monkeypatch):
    clock = [datetime(2026, 3, 5, 23, 59).timestamp()]
    monkeypatch.setattr("agent_org.board.time", lambda: clock[0])
    limits = _limits(day=50)
    _spend(board, card["id"], 50, limits)
    assert board.claim(card["id"], lease_seconds=60, limits=limits) is None
    board.refresh_budget_holds(limits)
    held = board.get(card["id"])
    assert (held["state"], held["dispatch_hold"]) == ("queued", "daily_token_budget")
    clock[0] += 120
    board.refresh_budget_holds(limits)
    assert board.get(card["id"])["dispatch_hold"] is None
    assert board.claim(card["id"], lease_seconds=60, limits=limits)["token_budget"] == 50


def test_refreshing_holds_reads_the_usage_of_the_day_once(board, card, monkeypatch):
    others = board.create_cards([card] * 30)
    limits = _limits(day=1)
    _spend(board, card["id"], 5)
    for row in others:
        assert board.claim(row["id"], lease_seconds=60, limits=limits) is None
    reads, day_spent = [], board._day_spent
    monkeypatch.setattr(board, "_day_spent", lambda *args: reads.append(1) or day_spent(*args))
    board.refresh_budget_holds(limits)
    assert len(reads) == 1
    assert {row["dispatch_hold"] for row in board.list() if row["id"] != card["id"]} == {"daily_token_budget"}
    with board._connect() as db:
        for query in (
            "SELECT run_id FROM runs WHERE recorded_at >= 5",
            "SELECT run_id FROM interactive_runs WHERE finished_at >= 5",
            "SELECT id FROM cards WHERE state = 'queued'",
        ):
            assert "INDEX" in db.execute(f"EXPLAIN QUERY PLAN {query}").fetchone()["detail"], query


def _finish(board, card_id):
    run_id = board.claim(card_id, lease_seconds=60)["run_id"]
    board.complete(card_id, run_id)
    board.review(card_id, run_id)


def test_board_view_has_all_open_cards_and_the_last_finished(board, card, tmp_path):
    rows = [card["id"], *(row["id"] for row in board.create_cards([card] * 55))]
    for card_id in [*rows[1:53], rows[0]]:  # The oldest card finishes last.
        _finish(board, card_id)
    board.block(rows[53], reason="needs a person")

    status, view = _response(board, tmp_path, "/board")
    assert status == 200
    assert view["counts"] == {"queued": 2, "claimed": 0, "in_review": 0, "done": 53, "blocked": 1, "cancelled": 0}
    assert [row["id"] for row in view["cards"]["done"]] == [*rows[4:53], rows[0]]
    assert [row["id"] for row in view["cards"]["queued"]] == rows[54:]
    everything = _response(board, tmp_path, "/board?done=all")[1]
    assert len(everything["cards"]["done"]) == 53 and everything["counts"] == view["counts"]
    # The short rows show the same as the full card does in its history.
    for shown in (view["cards"]["done"][-1], view["cards"]["blocked"][0]):
        full = _response(board, tmp_path, f"/card_history/{shown['id']}")[1]["card"]
        assert shown == {key: full[key] for key in shown}
    assert not {"description", "body"} & board.board_cards()[0].keys()


def test_version_changes_with_every_kind_of_write(board, card, tmp_path):
    seen = [board.version()]
    turn, run_id = board.begin_chat("human:test", "hello")

    def changed(write):
        write()
        seen.append(board.version())
        assert seen[-1] not in seen[:-1], write

    changed(lambda: board.set_stopped(True))
    changed(lambda: board.set_stopped(False))
    changed(lambda: board.set_review_enabled(True))
    changed(lambda: board.chat_provider(run_id, "codex", model="m"))
    changed(lambda: board.create_card({**card, "id": "T-0200"}, run_id=run_id))
    changed(lambda: board.stop_chat("human:test"))
    changed(lambda: board.finish_chat("human:test", turn, run_id, "ok", "hi", RunLog(), None))
    changed(lambda: board.waiting_capacity("T-0200", reset_at=5.0))
    changed(lambda: Board(board.path).block(card["id"], reason="elsewhere"))
    board.chat_rows("human:test")
    api.board(board)
    assert board.version() == seen[-1]
    assert len(seen[-1]) < 40
    # Another process, or this one after a restart, must not repeat a marker.
    assert Board(board.path).version().split("-")[0] != seen[-1].split("-")[0]


def test_closed_board_releases_its_file(tmp_path):
    board = Board(tmp_path / "gone" / "board.db")
    board.version()
    board.close()
    board.close()
    for path in board.path.parent.iterdir():
        path.unlink()
    board.path.parent.rmdir()


def test_card_summaries_put_what_needs_attention_first(board, card):
    rows = [card["id"], *(row["id"] for row in board.create_cards([card] * 5))]
    other = board.create_card({**card, "id": "T-0900", "project": "elsewhere"})
    _finish(board, rows[0])
    board.block(rows[1], reason="first")
    board.unblock(rows[1])
    board.block(rows[1], reason="x" * 1000)
    board.waiting_capacity(rows[2], reset_at=5.0)
    total, cards = board.card_summaries(limit=3)
    assert total == 6
    assert [row["id"] for row in cards] == [rows[1], other["id"], rows[5]]
    assert cards[0]["reason"] == "x" * 300 and cards[1]["reason"] is None
    assert cards[1].keys() == {"id", "title", "state", "project", "role_id", "reason"}
    total, cards = board.card_summaries(project=card["project"])
    assert total == 5 and cards[-1]["reason"] == "waiting_capacity"
    assert [row["id"] for row in board.card_summaries(state="done")[1]] == [rows[0]]
    assert len(json.dumps(board.card_summaries())) < 3000


def test_new_card_rejects_unmatchable_scope(board, card):
    for path in ("src/**/*.{ts,tsx}", "/src", "../src", "src/a,src/b", "!src/a"):
        with pytest.raises(ValueError, match="scope.paths"):
            board.create_card({**card, "id": "invalid-scope", "scope": {"paths": [path]}})
