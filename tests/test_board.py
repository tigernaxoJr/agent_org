import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from multiprocessing import get_context
from threading import Barrier

import pytest
from jsonschema import ValidationError

from agent_org.board import Board, InvalidTransition, RunLog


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
    board.claim(other["id"], lease_seconds=20)
    assert board.reclaim_expired_leases() == []
    monkeypatch.setattr("agent_org.board.time", lambda: 110.0)
    with pytest.raises(InvalidTransition, match="expired"):
        board.complete(card_id, old_run)
    assert board.reclaim_expired_leases() == [card_id]
    assert board.reclaim_expired_leases() == []
    assert board.get(other["id"])["state"] == "claimed"
    assert board.get(card_id)["retry_count"] == 0
    assert board.history(card_id)[-1]["reason"] == "lease_expired"
    run_id = board.claim(card_id, lease_seconds=60)["run_id"]
    assert run_id != old_run
    with pytest.raises(InvalidTransition, match="another run"):
        board.complete(card_id, old_run)
    board.complete(card_id, run_id)
    monkeypatch.setattr("agent_org.board.time", lambda: 500.0)
    assert board.reclaim_expired_leases() == [other["id"]]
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


def test_board_migrates_effort_for_existing_runs(board, card):
    run_id = board.claim(card["id"], lease_seconds=60)["run_id"]
    turn, interactive_id = board.begin_chat("human:test", "hello")
    with closing(sqlite3.connect(board.path)) as db, db:
        db.execute("ALTER TABLE runs DROP COLUMN effort")
        db.execute("ALTER TABLE interactive_runs DROP COLUMN effort")

    migrated = Board(board.path)
    assert migrated.runs_for_card(card["id"])[0]["effort"] is None
    assert migrated.chat_turn("human:test", turn)["effort"] is None
    migrated.record_run(run_id, RunLog(effort="low"))
    migrated.chat_provider(interactive_id, "codex", profile="default", model="fixture", effort="high")
    assert migrated.runs_for_card(card["id"])[0]["effort"] == "low"
    assert migrated.chat_turn("human:test", turn)["effort"] == "high"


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
