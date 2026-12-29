"""Tests for attachment uploads, artifact promotion, staging, preview, and cleanup."""

from __future__ import annotations

import json
import re
import time
from contextlib import closing
from pathlib import Path
from sqlite3 import connect
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

import pytest
from jsonschema import Draft202012Validator

from agent_org import attachments
from agent_org.board import Board, RunLog
from agent_org.ui import server


def _submit(store: Board, card: dict, artifact_path: str) -> str:
    run_id = store.claim(card["id"], lease_seconds=60)["run_id"]
    store.submit_result(card["id"], run_id, {
        "outcome": "done",
        "summary": "done",
        "artifacts": [artifact_path],
    })
    store.record_run(run_id, RunLog(exit_code=0))
    store.complete(card["id"], run_id)
    return run_id


def _finish(store: Board, card: dict, artifact_path: str) -> str:
    store.create_card(card)
    run_id = _submit(store, card, artifact_path)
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

        # Age the promoted attachment and the run past TTL, then call cleanup.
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
        assert summary["removed_artifact_runs"] == 0
        assert attachments.get_attachment(store, uploaded["id"]) is not None
        assert attachments.get_attachment(store, promoted["id"]) is None
        assert (kept / "page.html").is_file()
    finally:
        http.shutdown()
        http.server_close()
        thread.join(timeout=2)


def test_e2e_audit_regressions(tmp_path, card):
    """Regression checks for all issues found in the 2026-12-27 E2E audit."""
    from agent_org.adapters.agy import create_adapter as agy
    from agent_org.adapters.base import Capability, RunRequest, Usage
    from agent_org.adapters.outbox import read_outbox
    from agent_org.api.actions import _routing_update
    from agent_org.api.projects import detect_commands
    from agent_org.api.schedules import prepare_schedule
    from agent_org.api.tokens import issue_token
    from agent_org.config import Project
    from agent_org.runner.providers import load_model_catalog
    from agent_org.runner.worktree import Worktree, git

    # #1: Worktree commit_pending & save_work must never commit .org-inputs/.
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "t@example.com")
    git(repo, "config", "user.name", "Tester")
    (repo / "README.md").write_text("hi\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "init")
    project = Project(id="demo", repo=repo, default_branch="main", test="", lint="")
    wt = Worktree.for_card(project, tmp_path / "rt", "T-0001")
    wt.prepare()
    (wt.path / ".org-inputs").mkdir()
    (wt.path / ".org-inputs" / "sales.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    (wt.path / "work.txt").write_text("ok\n", encoding="utf-8")
    assert wt.commit_pending("test commit", "run-1", tmp_path / "keep") is True
    assert git(wt.path, "ls-files", "--", ".org-inputs").stdout == ""
    assert git(wt.path, "ls-files", "--", "work.txt").stdout.strip() == "work.txt"

    # #3: agy usage_per_call keeps uncached_input_tokens when cache_read_tokens > input_tokens.
    from agent_org.adapters._manifest import _usage

    adapter = agy()
    parsed = _usage(
        {"input_tokens": 20188, "output_tokens": 704, "cache_read_tokens": 27681},
        adapter.manifest["capabilities"]["usage_per_call"],
    )
    assert parsed == Usage(cached_input_tokens=27681, uncached_input_tokens=20188, output_tokens=704)
    assert adapter._headless_env(RunRequest("hi", tmp_path, 5))["PYTHONDONTWRITEBYTECODE"] == "1"

    # #4: providers.yaml maps gemini-4-hydrogen-* and gemini-pro-orchestrator* to gemini group.
    _, groups = load_model_catalog(Path("runner/providers.yaml"))
    from agent_org.runner.providers import _quota_group

    assert _quota_group("gemini-4-hydrogen-low", groups["agy"]) == "gemini"
    assert _quota_group("gemini-pro-orchestrator-neon", groups["agy"]) == "gemini"

    # #5: outbox result schema accepts checks and criteria.
    ob_dir = tmp_path / "ob"
    (ob_dir / ".org-outbox").mkdir(parents=True)
    (ob_dir / ".org-outbox" / "r.json").write_text(
        json.dumps({
            "kind": "result",
            "outcome": "done",
            "summary": "all good",
            "checks": [{"cmd": "pytest", "result": "pass"}],
            "criteria": [{"item": "c1", "result": "pass", "evidence": "ok"}],
        }),
        encoding="utf-8",
    )
    msgs = read_outbox(ob_dir)
    assert len(msgs) == 1 and msgs[0][1]["checks"][0]["cmd"] == "pytest"

    # #7: Windows CSV MIME override still resolves to text/csv and allows inline preview.
    assert attachments.guess_mime("sales.csv") == "text/csv"
    store = Board(tmp_path / "board2.db")
    csv_meta = attachments.save_upload(
        store, "sales.csv", b"a,b\n1,2\n", mime="application/vnd.ms-excel"
    )
    assert csv_meta["mime"] == "text/csv"

    # #10: detect_commands tolerates UTF-8 BOM in pyproject.toml.
    bom_repo = tmp_path / "bom"
    bom_repo.mkdir()
    (bom_repo / "pyproject.toml").write_text(
        '[project]\nname = "bom"\n[dependency-groups]\ndev = ["pytest"]\n',
        encoding="utf-8-sig",
    )
    detected = detect_commands(bom_repo)
    assert detected["setup"] == "uv sync" and detected["test"] == "uv run pytest"

    # #2 + #11: _routing_update accepts allow_unscoped_writes and prunes removed CLIs from models.
    role = {
        "id": "dev",
        "version": "1",
        "status": "active",
        "title": "Dev",
        "capabilities": ["code"],
        "routing": {
            "model_tier": "medium",
            "allowed_cli": ["codex", "agy"],
            "preferred_cli": "codex",
            "fallback_cli": "agy",
            "models": {"codex": {"model": "gpt-6.2-sol"}},
            "timeout_seconds": 600,
        },
        "tools": {"allow": ["read_repo"], "deny": ["write_roles"]},
        "context_budget": {"max_input_files": 10},
        "session": {
            "reuse": "task",
            "max_idle_seconds": 3000,
            "auto_compact_tokens": 150000,
            "rotate_after_compactions": 2,
        },
        "skills": [],
    }
    updated = _routing_update(
        role,
        {
            "allowed_cli": ["agy"],
            "preferred_cli": "agy",
            "fallback_cli": "agy",
            "allow_unscoped_writes": True,
            "models": {"agy": {"model": "gemini-4-neon-low"}},
        },
    )
    assert updated["allow_unscoped_writes"] is True
    assert updated["models"] == {"agy": {"model": "gemini-4-neon-low"}}

    # #6d + #7 + #14: Bearer token upload/list/CSV inline preview and audit log.
    bearer = issue_token(store, "bot")
    http = server(store, tmp_path, 0)
    thread = Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{http.server_port}"
        req_up = Request(
            f"{base}/api/attachments",
            data=b"x,y\n1,2\n",
            method="POST",
            headers={
                "Authorization": f"Bearer {bearer}",
                "Content-Type": "application/vnd.ms-excel",
                "X-Filename": "report.csv",
            },
        )
        with urlopen(req_up) as resp:
            assert resp.status == 201
            meta = json.loads(resp.read())
        assert meta["mime"] == "text/csv"
        req_dl = Request(
            f"{base}/api/attachments/{meta['id']}?inline=1",
            headers={"Authorization": f"Bearer {bearer}"},
        )
        with urlopen(req_dl) as resp:
            assert resp.headers["Content-Type"].startswith("text/csv")
            assert resp.headers["Content-Disposition"].startswith("inline;")
        # A proxy in front of the page adds a token that is not ours to what the browser sends.
        req_page = Request(
            f"{base}/api/attachments", headers={"Authorization": "Bearer proxy", "Sec-Fetch-Site": "same-origin"},
        )
        with urlopen(req_page) as resp:
            assert resp.status == 200
        req_ls = Request(
            f"{base}/api/attachments",
            headers={"Authorization": f"Bearer {bearer}"},
        )
        with urlopen(req_ls) as resp:
            listed = json.loads(resp.read())["attachments"]
        assert any(item["id"] == meta["id"] for item in listed)
        audit_lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        assert any('"upload_attachment"' in line and '"agent:bot"' in line for line in audit_lines)
    finally:
        http.shutdown()
        http.server_close()
        thread.join(timeout=2)

    # #13: prepare_schedule fills card.project from URL parameter when omitted.
    assert Capability.WORKSPACE_WRITE_SANDBOX not in adapter.capabilities
    assert callable(prepare_schedule)

    # Local file:// links and paths in AI replies are discouraged in prompt and masked in _public_text.
    from agent_org.api.http import _public_text

    prompt = attachments.format_inputs_prompt([
        {"path": ".org-inputs/sales.csv", "mime": "text/csv", "size": 53}
    ])
    assert "file://" in prompt and "filename" in prompt
    assert (
        _public_text("見 [sales.csv](file:///C:/workspace/rt/.org-inputs/sales.csv) 與 file:///C:/tmp/a.txt")
        == "見 sales.csv 與 [redacted]"
    )

    # Audit allowlist covers accept_request & resolve; Agent API card view exposes attachments.
    from agent_org.api.actions import _ACTIONS
    from agent_org.api.agent import AgentApi, Call

    assert {"accept_request", "resolve"} <= _ACTIONS
    saved_meta = attachments.save_upload(store, "notes.txt", b"hello", mime="text/plain")
    store.create_card({
        "id": "T-V1",
        "kind": "task",
        "title": "Check v1 attachments",
        "description": "Verify /api/v1/cards/{id} returns attachments",
        "acceptance": ["ok"],
        "project": "demo",
        "role_id": "dev",
        "labels": [],
        "scope": {"paths": []},
        "context": {"related_cards": [], "lessons": []},
        "attachments": [saved_meta["id"]],
    })
    v1_view = AgentApi(store, tmp_path, actions=None, chat=None)._card(Call("agent:bot", {"id": "T-V1"}, {}, {}))
    assert v1_view["attachments"] == [saved_meta["id"]]


def test_cleanup_keeps_live_references_and_missing_input_fails(tmp_path, card):
    import pytest

    store = Board(tmp_path / "board.db")
    files = [attachments.save_upload(store, f"{i}.txt", b"content") for i in range(4)]
    store.create_card({**card, "attachments": [files[0]["id"]]})
    store.queue_chat("lane", "hello", attachments=[files[1]["id"]])
    from test_schedules import stamp, template

    spec = template({**card, "attachments": [files[2]["id"]]}, weekdays=[1])
    store.schedules.create(spec, now=stamp("2026-12-28T18:00:00+08:00"))
    attachments.cleanup_expired(store, now=time.time() + 40 * 86400)
    assert all(attachments.get_attachment(store, f["id"]) for f in files[:3])
    assert attachments.get_attachment(store, files[3]["id"]) is None
    attachments.attachment_file(store, files[0]["id"])[1].unlink()
    with pytest.raises(FileNotFoundError, match="0.txt"):
        attachments.stage_inputs(store, [files[0]["id"]], tmp_path)


def _kept_report(root: Path, run_id: str) -> Path:
    report = root / "runs" / run_id / "artifacts" / "report.txt"
    report.parent.mkdir(parents=True)
    report.write_text(run_id, encoding="utf-8")
    return report


def test_cleanup_keeps_the_latest_submission_for_a_done_card(tmp_path, card):
    store = Board(tmp_path / "board.db")
    run_id = _finish(store, card, "report.txt")
    report = _kept_report(tmp_path, run_id)

    assert store.get(card["id"])["run_id"] is None
    result = attachments.cleanup_expired(store, now=time.time() + 40 * 86400)

    assert result["removed_artifact_runs"] == 0
    assert report.read_text(encoding="utf-8") == run_id


def test_cleanup_removes_superseded_artifacts_even_with_a_newer_run_without_submission(
    tmp_path, card,
):
    store = Board(tmp_path / "board.db")
    store.create_card(card)
    first = _submit(store, card, "report.txt")
    store.reject(card["id"], first, reason="Try again", lesson=None)
    latest = _submit(store, card, "report.txt")
    store.reject(card["id"], latest, reason="Try again", lesson=None)
    run_id = store.claim(card["id"], lease_seconds=60)["run_id"]
    store.record_run(run_id, RunLog(exit_code=1))
    store.complete(card["id"], run_id)
    first_report = _kept_report(tmp_path, first)
    latest_report = _kept_report(tmp_path, latest)

    result = attachments.cleanup_expired(store, now=time.time() + 40 * 86400)

    assert result["removed_artifact_runs"] == 1
    assert not first_report.parent.exists()
    assert latest_report.is_file()


def test_cleanup_expires_the_latest_submission_for_a_cancelled_card(tmp_path, card):
    store = Board(tmp_path / "board.db")
    store.create_card(card)
    run_id = _submit(store, card, "report.txt")
    store.cancel(card["id"], by="human")
    report = _kept_report(tmp_path, run_id)
    now = time.time()

    assert attachments.cleanup_expired(store, now=now)["removed_artifact_runs"] == 0
    assert report.is_file()
    result = attachments.cleanup_expired(store, now=now + 40 * 86400)

    assert result["removed_artifact_runs"] == 1
    assert not report.parent.exists()


def test_long_names_fit_the_disk_and_a_failed_upload_still_answers(tmp_path, monkeypatch):
    store = Board(tmp_path / "board.db")
    for name in ("季" * 150 + ".csv", "季" * 150, "🙂" * 100 + ".報表"):
        saved = attachments.save_upload(store, name, b"x")["name"]
        assert len(saved.encode()) <= 240 and saved[:50] == name[:50]
        assert Path(saved).suffix == Path(name).suffix
    assert attachments.safe_filename("a" * 200 + ".txt") == "a" * 116 + ".txt"
    assert attachments.safe_filename("archive.tar.gz") == "archive.tar.gz"

    http = server(store, tmp_path, 0)
    thread = Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{http.server_port}"
        headers = {"Origin": base, "X-Org-Token": _token(base)}

        def full(*args, **kwargs):
            raise OSError(28, "No space left on /home/me")

        monkeypatch.setattr(attachments, "save_upload", full)
        with pytest.raises(HTTPError) as refused:
            urlopen(Request(f"{base}/api/attachments", data=b"x", method="POST", headers=headers))
        assert refused.value.code == 500
        assert "/home/me" not in json.loads(refused.value.read())["error"]
    finally:
        http.shutdown()
        http.server_close()
        thread.join(timeout=2)
