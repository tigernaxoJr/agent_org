"""Tests for attachment uploads, artifact promotion, staging, preview, and cleanup."""

from __future__ import annotations

import json
import re
import time
from contextlib import closing
from pathlib import Path
from sqlite3 import connect
from threading import Thread
from urllib.parse import quote
from urllib.request import Request, urlopen

from jsonschema import Draft202012Validator

from agent_org import attachments
from agent_org.board import Board, RunLog
from agent_org.ui import server


def _finish(store: Board, card: dict, artifact_path: str) -> str:
    store.create_card(card)
    run_id = store.claim(card["id"], lease_seconds=60)["run_id"]
    store.submit_result(card["id"], run_id, {
        "outcome": "done",
        "summary": "done",
        "artifacts": [artifact_path],
    })
    store.record_run(run_id, RunLog(exit_code=0))
    store.complete(card["id"], run_id)
    store.review(card["id"], run_id)
    return run_id


def _token(base: str) -> str:
    html = urlopen(f"{base}/").read().decode("utf-8")
    match = re.search(r'<meta name="org-token" content="([^"]+)">', html)
    assert match is not None
    return match.group(1)


def test_upload_promote_preview_pin_stage_and_cleanup(tmp_path, card):
    store = Board(tmp_path / "board.db")
    run_id = _finish(store, card, "reports/page.html")
    kept = tmp_path / "runs" / run_id / "artifacts" / "reports"
    kept.mkdir(parents=True)
    (kept / "page.html").write_text("<h1>hello</h1>", encoding="utf-8")

    # Task schema accepts optional attachments list.
    schema = json.loads(Path("schemas/task.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema).validate(card | {"attachments": ["a_0123456789abcdef"]})

    http = server(store, tmp_path, 0)
    thread = Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{http.server_port}"
        tok = _token(base)
        headers = {"Origin": base, "X-Org-Token": tok}

        # HTML stays attachment even with ?inline=1.
        with urlopen(f"{base}/api/runs/{run_id}/artifacts/reports/page.html?inline=1") as resp:
            assert resp.headers["Content-Disposition"].startswith("attachment;")

        # Upload a text file and verify inline preview is allowed for text/plain.
        upload_req = Request(
            f"{base}/api/attachments",
            data=b"note body",
            method="POST",
            headers=headers | {
                "Content-Type": "text/plain",
                "X-Filename": quote("筆記.txt"),
            },
        )
        with urlopen(upload_req) as resp:
            assert resp.status == 201
            uploaded = json.loads(resp.read())
        assert uploaded["name"] == "筆記.txt"

        with urlopen(f"{base}/api/attachments/{uploaded['id']}?inline=1") as resp:
            assert resp.status == 200
            assert resp.read() == b"note body"
            assert resp.headers["Content-Disposition"].startswith("inline;")

        # Promote artifact into a reusable attachment.
        promote_req = Request(
            f"{base}/api/attachments/from-artifact",
            data=json.dumps({"run_id": run_id, "path": "reports/page.html"}).encode(),
            method="POST",
            headers=headers | {"Content-Type": "application/json"},
        )
        with urlopen(promote_req) as resp:
            assert resp.status == 201
            promoted = json.loads(resp.read())
        assert promoted["source_run_id"] == run_id

        # Stage inputs into a worktree directory.
        wt = tmp_path / "wt"
        wt.mkdir()
        staged = attachments.stage_inputs(store, [uploaded["id"], promoted["id"]], wt)
        assert [item["path"] for item in staged] == [
            ".org-inputs/筆記.txt",
            ".org-inputs/page.html",
        ]
        assert (wt / ".org-inputs" / "筆記.txt").read_bytes() == b"note body"
        assert ".org-inputs/" in attachments.format_inputs_prompt(staged)

        # Pin the uploaded attachment so cleanup skips it.
        pin_req = Request(
            f"{base}/api/attachments/{uploaded['id']}/pin",
            data=json.dumps({"pinned": True}).encode(),
            method="POST",
            headers=headers | {"Content-Type": "application/json"},
        )
        with urlopen(pin_req) as resp:
            assert resp.status == 200
            assert json.loads(resp.read())["pinned"] is True

        # Age unpinned attachment and run artifact past TTL, then call cleanup.
        old = time.time() - 40 * 24 * 3600
        with closing(connect(store.path)) as db:
            db.execute("UPDATE attachments SET created_at = ?", (old,))
            db.execute("UPDATE runs SET recorded_at = ? WHERE run_id = ?", (old, run_id))
            db.commit()

        clean_req = Request(
            f"{base}/api/artifacts/cleanup",
            data=b"{}",
            method="POST",
            headers=headers | {"Content-Type": "application/json"},
        )
        with urlopen(clean_req) as resp:
            assert resp.status == 200
            summary = json.loads(resp.read())
        assert summary["removed_attachments"] == 1
        assert summary["removed_artifact_runs"] == 1
        assert attachments.get_attachment(store, uploaded["id"]) is not None
        assert attachments.get_attachment(store, promoted["id"]) is None
        assert not (tmp_path / "runs" / run_id / "artifacts").exists()
    finally:
        http.shutdown()
        http.server_close()
        thread.join(timeout=2)
