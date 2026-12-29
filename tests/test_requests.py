"""Requests: what the person asked for, the cards it became and what came out of it."""

import json
from contextlib import closing
from sqlite3 import connect

import pytest

from agent_org.api import requests
from agent_org.api.actions import ActionError, Actions
from agent_org.board import Board, RunLog
from agent_org.config import Project
from agent_org.runner.worktree import git

LANE = "human"


def ask(store, card, text, count=1, request=None, **fields):
    """One finished turn that opened some cards."""
    turn, run_id = store.begin_chat(LANE, text, None, request)
    new = {key: value for key, value in card.items() if key != "id"} | fields
    ids = [store.create_card(new, run_id=run_id)["id"] for _ in range(count)]
    store.finish_chat(LANE, turn, run_id, "ok", "已安排", RunLog(exit_code=0), None)
    return f"c{turn}", ids


def finish(store, card_id, submission=None):
    run_id = store.claim(card_id, lease_seconds=60)["run_id"]
    store.submit_result(card_id, run_id, {"outcome": "done", "summary": "ok"} | (submission or {}))
    store.record_run(run_id, RunLog(exit_code=0))
    store.complete(card_id, run_id)
    store.review(card_id, run_id)
    return run_id


def status(store, request_id):
    return next(row["status"] for row in requests.listing(store)["requests"] if row["id"] == request_id)


@pytest.fixture
def store(tmp_path):
    return Board(tmp_path / "board.db")


@pytest.fixture
def actions(tmp_path, store):
    return Actions(store, tmp_path, config_path=tmp_path / "config.yaml")


def test_cards_are_grouped_by_what_the_person_asked_for(store, card):
    root, first = ask(store, card, "\n  幫登入頁加上忘記密碼。\n細節", count=2)
    _, revised = ask(store, card, "按鈕要大一點", request=root)
    single = store.create_card(card)["id"]
    talk, run_id = store.begin_chat(LANE, "只是問問")
    store.finish_chat(LANE, talk, run_id, "ok", "好", RunLog(exit_code=0), None)

    listing = requests.listing(store)

    assert {row["id"]: [item["id"] for item in row["cards"]] for row in listing["requests"]} == {
        root: first + revised, f"t{single}": [single],
    }
    chat = next(row for row in listing["requests"] if row["id"] == root)
    assert (chat["title"], chat["origin"], chat["done"], chat["total"]) == ("幫登入頁加上忘記密碼", "chat", 0, 3)
    detail = requests.detail(store, root, {})
    assert [row["text"].strip()[:4] for row in detail["messages"]] == ["幫登入頁", "已安排", "按鈕要大", "已安排"]
    assert requests.detail(store, f"c{talk}", {})["cards"] == []  # Not listed, but it can be opened.


def test_status_follows_the_cards_until_the_person_accepts(store, card, actions):
    root, (first, second) = ask(store, card, "做兩件事", count=2)
    assert status(store, root) == "running"
    store.block(first, reason="要用哪一種？")
    assert status(store, root) == "needs_you"
    assert requests.listing(store)["requests"][0]["cards"][0]["blocked_reason"] == "要用哪一種？"
    assert actions.handle("/requests/accept", {"ids": [root]}) == {"accepted": [], "skipped": [root]}

    store.unblock_by_human(first)
    finish(store, first)
    finish(store, second)
    assert status(store, root) == "to_review"
    assert actions.handle("/requests/accept", {"ids": [root, root, "c999"]}) == {
        "accepted": [root], "skipped": ["c999"],
    }
    assert status(store, root) == "accepted"

    turn, run_id = store.begin_chat(LANE, "再改一下", None, root)
    assert status(store, root) == "running"
    extra = store.create_card({k: v for k, v in card.items() if k != "id"}, run_id=run_id)["id"]
    store.finish_chat(LANE, turn, run_id, "ok", "好", RunLog(exit_code=0), None)
    finish(store, extra)
    assert status(store, root) == "to_review"


def test_a_request_begins_with_the_message_and_ends_only_when_nothing_is_open(store, card, actions):
    def answer(text, reply, result="ok", request=None, error=None):
        turn, run_id = store.begin_chat(LANE, text, None, request)
        assert status(store, request or f"c{turn}") == "running"
        store.finish_chat(LANE, turn, run_id, result, reply, RunLog(exit_code=0), None, error=error)
        return f"c{turn}"

    root = answer("幫登入頁加上忘記密碼", "可以。\n\n要放在哪一個專案？")
    row = requests.listing(store)["requests"][0]
    assert (row["id"], row["status"], row["reply"]["failed"]) == (root, "needs_you", False)
    assert "哪一個專案" in row["reply"]["text"]

    answer("放在 web", "", "error", root, "額度用完了。")
    row = requests.listing(store)["requests"][0]
    assert (row["id"], row["title"], row["reply"]) == (
        root, "幫登入頁加上忘記密碼", {"turn": 3, "failed": True, "text": "額度用完了。"},
    )
    assert actions.handle("/requests/accept", {"ids": [root]})["accepted"] == [root]
    assert requests.listing(store)["requests"] == []

    answer("目前進度如何？", "都完成了。")
    assert requests.listing(store)["requests"] == []
    ask(store, card, "再做一件")
    assert [row["status"] for row in requests.listing(store)["requests"]] == ["running"]


def test_a_card_for_a_person_needs_them_even_while_queued(store, card):
    store.create_card(card | {"kind": "human_action"})
    row = requests.listing(store)["requests"][0]
    assert row["status"] == "needs_you"
    assert row["cards"][0]["description"] == card["description"]


def test_expired_logins_are_not_requests(store, card):
    store.create_card(card | {"id": "provider-login-codex", "kind": "human_action"})
    assert requests.listing(store)["requests"] == []


def test_results_are_masked_and_never_claim_more_than_was_reported(store, card):
    fields = {"acceptance": ["First rule", "Second rule", "Third rule"]}
    root, (card_id,) = ask(store, card, "聯絡 someone@example.com", **fields)
    finish(store, card_id, {
        "summary": "寫入 C:\\Users\\me\\x.txt，token: abc，POST /password/reset",
        "checks": [{"cmd": "pytest", "result": "pass"}, {"cmd": "lint", "result": "fail"}, {"cmd": "e2e"}, "bad"],
        "criteria": [{"item": "Second rule", "evidence": "ghp_abcdefgh"}],
        "artifacts": ["reports/a.md", "../secret", "/home/me/b", "C:\\c"],
    })

    detail = requests.detail(store, root, {})

    result = detail["cards"][0]["result"]
    for secret in ("someone@example.com", "Users", "abc，", "ghp_abcdefgh"):
        assert secret not in json.dumps(detail, ensure_ascii=False)
    assert [row["status"] for row in result["checks"]] == ["passed", "failed", "unknown"]
    assert not any(row["verified"] for row in result["checks"])  # Only what the Runner ran itself.
    assert [(row["index"], row["status"]) for row in result["criteria"]] == [(2, "unknown")]
    assert result["artifacts"] == []
    assert result["artifacts_gone"] == ["reports/a.md"]
    assert result["review"] is None and result["files"] is None


@pytest.fixture
def project(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "--initial-branch=main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    commit(repo, "base.txt", "base\n")
    return Project("billing-service", repo, "main", "", "")


def commit(repo, name, text):
    (repo / name).write_text(text, encoding="utf-8", newline="\n")
    git(repo, "add", name)
    git(repo, "commit", "-qm", name)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def merge(store, card_id, base, head):
    run_id = store.claim(card_id, lease_seconds=60)["run_id"]
    store.submit_result(card_id, run_id, {"outcome": "done", "summary": "ok"})
    store.record_run(run_id, RunLog(exit_code=0))
    store.complete(card_id, run_id)
    store.record_merge(card_id, run_id, progress={"original": head, "candidate": head} | ({"base": base} if base else {}))
    store.finish_merge(card_id, run_id, head, review_skipped=True)


def test_files_are_only_those_of_the_card(store, card, project):
    root, (first, second, old) = ask(store, card, "三件事", count=3)
    start = git(project.repo, "rev-parse", "HEAD").stdout.strip()
    one = commit(project.repo, "one.txt", "1\n")
    merge(store, first, start, one)
    two = commit(project.repo, "中文 two.txt", "1\n2\n")
    merge(store, second, one, two)
    merge(store, old, None, two)  # Merged before the base was recorded.

    files = [
        card["result"]["files"]
        for card in requests.detail(store, root, {project.id: project})["cards"]
    ]

    assert files == [
        [{"path": "one.txt", "status": "added", "added": 1, "deleted": 0}],
        [{"path": "中文 two.txt", "status": "added", "added": 2, "deleted": 0}],
        None,
    ]


def test_files_waiting_on_a_branch_and_a_missing_repository(store, card, project, tmp_path):
    root, (card_id,) = ask(store, card, "改檔案")
    git(project.repo, "switch", "-qc", f"org/{card_id}")
    commit(project.repo, "base.txt", "changed\n")
    git(project.repo, "switch", "-q", "main")
    finish(store, card_id)

    def files(value):
        return requests.detail(store, root, {project.id: value})["cards"][0]["result"]["files"]

    assert files(project) == [{"path": "base.txt", "status": "modified", "added": 1, "deleted": 1}]
    assert files(Project("billing-service", tmp_path / "gone", "main", "", "")) is None


def test_follow_up_carries_the_earlier_work(store, card):
    root, (card_id,) = ask(store, card, "原本的需求")
    finish(store, card_id, {"summary": "做了甲"})
    text = requests.prompt_context(store, root)
    assert "原本的需求" in text and card_id in text and "做了甲" in text
    turn, _ = store.begin_chat(LANE, "改成乙", None, root)
    assert store.chat_request(turn) == root


def test_cards_opened_by_a_running_card_stay_with_its_request(store, card):
    root, (card_id,) = ask(store, card, "一件事")
    run_id = store.claim(card_id, lease_seconds=60)["run_id"]
    new = {key: value for key, value in card.items() if key != "id"}
    child = store.create_cards([new | {"kind": "human_action"}], run_id=run_id, card_id=card_id)[0]["id"]
    rows = requests.listing(store)["requests"]
    assert [(row["id"], row["status"]) for row in rows] == [(root, "needs_you")]
    assert [item["id"] for item in rows[0]["cards"]] == [card_id, child]


def test_work_finished_before_tracking_began_is_not_waiting(tmp_path, card):
    path = tmp_path / "board.db"
    store = Board(path)
    store.create_card(card)
    finish(store, card["id"])
    with closing(connect(path)) as db:
        db.execute("DROP TABLE request_acceptances")
        db.commit()
    assert status(Board(path), f"t{card['id']}") == "accepted"
    assert status(Board(path), f"t{card['id']}") == "accepted"


def test_a_commit_merged_by_a_person_has_no_known_base(store, card):
    _, (card_id,) = ask(store, card, "改檔案")
    run_id = store.claim(card_id, lease_seconds=60)["run_id"]
    store.record_run(run_id, RunLog(exit_code=0))
    store.complete(card_id, run_id)
    store.record_merge(card_id, run_id, progress={"original": "aaa", "base": "b1", "candidate": "c1"})
    store.finish_merge(card_id, run_id, "aaa", review_skipped=True)
    assert store.delivery_base(run_id) is None


def test_chinese_labels_are_masked(store, card):
    root, _ = ask(store, card, "用這組登入，密碼：hunter2")
    assert "hunter2" not in json.dumps(requests.detail(store, root, {}), ensure_ascii=False)


@pytest.mark.parametrize("ids", [None, [], "c1", ["../x"], [1], ["c1"] * 501])
def test_accept_rejects_malformed_ids(actions, ids):
    with pytest.raises(ActionError) as error:
        actions.handle("/requests/accept", {"ids": ids})
    assert error.value.status == 400


def test_an_older_board_opens_and_keeps_its_cards(tmp_path, card):
    path = tmp_path / "old.db"
    Board(path).create_card(card)
    with closing(connect(path)) as db:
        for table in ("request_revisions", "request_acceptances", "run_deliveries", "card_parents"):
            db.execute(f"DROP TABLE {table}")
        db.commit()
    assert requests.listing(Board(path))["requests"][0]["id"] == f"t{card['id']}"


def test_artifact_download_serves_only_listed_files(tmp_path, store, card):
    from threading import Thread
    from urllib.error import HTTPError
    from urllib.request import urlopen

    from agent_org.ui import server

    root, (card_id,) = ask(store, card, "產生報告")
    run_id = finish(store, card_id, {"artifacts": ["reports/summary.html", "reports/missing.txt"]})
    detail = requests.detail(store, root, {})
    assert detail["cards"][0]["result"]["run_id"] == run_id

    kept = tmp_path / "runs" / run_id / "artifacts"
    (kept / "reports").mkdir(parents=True)
    report = kept / "reports" / "summary.html"
    report.write_text("<h1>ok</h1>", encoding="utf-8")
    (kept / "reports" / "extra.txt").write_text("nope", encoding="utf-8")
    (tmp_path / "runs" / run_id / "stdout.log").write_text("secret log", encoding="utf-8")

    assert requests.artifact_file(store, run_id, "reports/summary.html") == report.resolve()
    assert requests.artifact_file(store, run_id, "reports/extra.txt") is None
    assert requests.artifact_file(store, run_id, "reports/missing.txt") is None
    assert requests.artifact_file(store, run_id, "../stdout.log") is None
    assert requests.artifact_file(store, "../bad", "reports/summary.html") is None
    result = requests.detail(store, root, {})["cards"][0]["result"]
    assert result["artifacts"] == ["reports/summary.html"]
    assert result["artifacts_gone"] == ["reports/missing.txt"]

    http = server(store, tmp_path, 0)
    thread = Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{http.server_port}"
        with urlopen(f"{base}/api/runs/{run_id}/artifacts/reports/summary.html") as response:
            assert response.status == 200
            assert response.read() == b"<h1>ok</h1>"
            assert response.headers["Content-Disposition"].startswith("attachment;")
            assert response.headers["X-Content-Type-Options"] == "nosniff"
        for bad in (
            f"/api/runs/{run_id}/artifacts/reports/extra.txt",
            f"/api/runs/{run_id}/artifacts/%2e%2e/stdout.log",
            f"/api/runs/{run_id}/artifacts/reports/missing.txt",
        ):
            with pytest.raises(HTTPError) as error:
                urlopen(f"{base}{bad}")
            assert error.value.code == 404
    finally:
        http.shutdown()
        http.server_close()
        thread.join(timeout=2)


def test_a_request_shows_what_the_person_already_answered(store, card, actions):
    root, (first, _) = ask(store, card, "做兩件事", count=2)
    store.block(first, reason="要用哪一種？")
    store.unblock_by_human(first, note="用第二種，password: hunter2")
    store.block(first, reason="還是不行")
    store.unblock_by_human(first)
    [shown, other] = requests.detail(store, root, {})["cards"]
    assert [row["text"] for row in shown["answers"]] == ["用第二種，password: [redacted]"]
    assert other["answers"] == []
    actions._audit("unblock_card", f"card:{first}")
    actions._audit("accept_request", f"request:{root}")
    actions._audit("accept_card", "card:gone")
    assert [row["name"] for row in actions.audit_log()] == [None, "做兩件事", card["title"]]
