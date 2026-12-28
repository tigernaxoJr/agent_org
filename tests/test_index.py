import json
import sqlite3
from contextlib import closing

from agent_org.cli import main
from agent_org.index import Filters, KnowledgeIndex


def test_index_rebuilds_cards_lessons_and_handoffs(board, card, lesson, tmp_path):
    index = KnowledgeIndex(tmp_path)
    card_id = card["id"]
    claim = board.claim(card_id, lease_seconds=60)
    run_id = claim["run_id"]
    board.complete(card_id, run_id)
    board.reject(
        card_id, run_id, reason="A duplicate debit happened (%_).", lesson=lesson
    )
    handoff = tmp_path / "runs" / run_id / "handoff.txt"
    handoff.parent.mkdir(parents=True)
    handoff.write_text(
        "Handoff for the next attempt.\nPending ledger checks.", encoding="utf-8"
    )
    other = board.create_card(
        {**card, "id": "T-0999", "project": "other", "title": "重試失敗重複扣款"}
    )
    board.block(other["id"], reason="Missing approval")

    assert index.version() == 0
    index.update_card(board, card_id)
    assert index.search("payment", kind="card") == (0, [])
    assert (
        index.search("idempotency", kind="lesson")[1][0]["summary"] == lesson["summary"]
    )
    assert index.search("pending ledger", kind="handoff")[1] == [
        {
            "id": f"handoff:{run_id}",
            "summary": "Handoff for the next attempt. Pending ledger checks.",
        }
    ]

    claim = board.claim(card_id, lease_seconds=60)
    board.submit_result(card_id, claim["run_id"], {"summary": "重試失敗時保護扣款。"})
    board.complete(card_id, claim["run_id"])
    board.review(card_id, claim["run_id"])
    assert index.rebuild(board) == 1
    filters = Filters(
        project=card["project"],
        role_id=card["role_id"],
        outcome="done",
        since="2000-01-01",
    )
    for query in ("PAYMENT", "重試失敗", "扣款", "%_"):
        version, hits = index.search(query, filters, kind="card")
        assert version == 1
        assert [hit["id"] for hit in hits] == [card_id]
        assert set(hits[0]) == {"id", "summary"}
    assert (
        index.search("重試", Filters(project="other"), kind="card")[1][0]["id"]
        == other["id"]
    )
    assert index.search("approval", kind="card")[1][0]["id"] == other["id"]
    assert index.search("_a", kind="card")[1] == []
    assert index.search("payment", Filters(since="2099-01-01"))[1] == []
    assert index.search(
        "payment",
        Filters(paths=["*.txt"], labels=["retry"], outcome="done"),
        kind="lesson",
    )[1]
    assert index.search("payment", Filters(paths=["other/"]), kind="lesson")[1] == []
    assert index.search("payment", Filters(labels=["other"]), kind="lesson")[1] == []
    with closing(sqlite3.connect(index.path)) as connection:
        sources = dict(connection.execute("SELECT id, source FROM documents"))
        assert sources[card_id] == f"board:card:{card_id}"
        assert sources[f"handoff:{run_id}"] == f"runs/{run_id}/handoff.txt"
        assert {
            source.split(":")[1]
            for source in sources.values()
            if source.startswith("board:")
        } == {"card", "transition"}
    assert index.rebuild(board) == 2
    index.update_card(board, card_id)
    assert index.search("扣款", kind="card")[0] == 2


def test_index_cli(board, card, tmp_path, monkeypatch, capsys):
    runtime = board.path.parent
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    config = config_dir / "runner.yaml"
    config.write_text(
        json.dumps(
            {
                "runtime_root": str(runtime),
                "limits": {
                    "tokens_per_card": 100,
                    "tokens_per_day": 100,
                    "max_concurrency": 1,
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("agent_org.config._temp_roots", set)
    board.block(card["id"], reason="Missing approval")
    assert main(["index", "--config", str(config), "rebuild"]) == 0
    assert "index_version=1" in capsys.readouterr().out
    assert (
        main(
            [
                "index",
                "search",
                "approval",
                "--config",
                str(config),
                "--project",
                card["project"],
                "--kind",
                "card",
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["index_version"] == 1
    assert [hit["id"] for hit in result["results"]] == [card["id"]]


def test_search_finds_separate_words_and_parts_of_chinese_sentences(board, card, tmp_path):
    index = KnowledgeIndex(tmp_path)

    def finish(number, title, description):
        created = board.create_card({
            **card, "id": number, "title": title, "description": description, "acceptance": [],
        })
        board.block(created["id"], reason="-")

    finish("T-0201", "登入逾時後要重新導向", "使用者停在空白頁，session cookie 已經過期。")
    finish("T-0202", "付款重試要沿用冪等鍵", "Retry the payment without a second debit.")
    finish("T-0203", "匯出報表", "CSV 檔案的欄位順序錯誤。")
    index.rebuild(board)

    def ids(query, **options):
        return [hit["id"] for hit in index.search(query, kind="card", **options)[1]]

    for query, expected in (
        ("登入逾時的處理方式", "T-0201"),
        ("登入 逾時", "T-0201"),
        ("cookie expired session", "T-0201"),
        ("重試付款時怎麼避免重複扣款？沿用冪等鍵", "T-0202"),
        ("payment retry debit", "T-0202"),
        ("報表／欄位", "T-0203"),
        ("CSV: 'missing' OR \"columns\" *", "T-0203"),
        ("T-0203", "T-0203"),
    ):
        assert ids(query)[:1] == [expected], query
    assert ids("payment retry session") == ["T-0202", "T-0201"]
    assert ids("payment retry session", k=1) == ["T-0202"]
    assert ids("完全無關") == ids("kubernetes helm") == []
    assert ids("很長的查詢" * 2000) == []


def test_maintenance_indexes_person_resolved_card(board, card, tmp_path):
    index = KnowledgeIndex(tmp_path)
    request = board.create_card({**card, "id": "request-1", "kind": "human_action"})
    board.block(request["id"], reason="請處理")
    index.update_finished(board)
    board.resolve_card(request["id"], by="person", note="已修好")
    index.update_finished(board)
    assert index.search(card["title"], Filters(outcome="done"), kind="card")[1]
