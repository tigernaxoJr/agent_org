import json
import socket
import sqlite3
from datetime import datetime

import pytest
import yaml

from agent_org import library as library_module
from agent_org.api.actions import ActionError, Actions
from agent_org.board import Board
from agent_org.library import CATALOG_LIMIT, GUIDE, Library, LibraryError
from agent_org.mcp_server import create_server
from agent_org.runner import sandbox, tools
from agent_org.runner.outbox import ingest
from agent_org.runner.tools import run_pending

needs_sandbox = pytest.mark.skipif(not sandbox.supported(), reason="needs Landlock ABI 6 on x86-64")
ROLE = "backend-dev"

# Reminds a person about the card they have open, and asks an AI once that changes.
CODE = """
import json, sys
given = json.load(sys.stdin)
waiting = {
    card["id"]: len(card["history"]) for card in given["board"]["cards"]
    if card["kind"] == "human_action" and card["state"] != "done"
}
before = ((given.get("previous") or {}).get("data") or {}).get("waiting")
if not waiting or (before is not None and before != waiting):
    result = {"status": "needs_ai", "summary": "有新的進展", "data": {"waiting": waiting}}
else:
    result = {"status": "ok", "summary": "仍在等待回覆", "data": {"waiting": waiting}}
print(json.dumps(result, ensure_ascii=False))
"""


def human(id, events=1):
    return {"id": id, "kind": "human_action", "state": "queued", "history": [{}] * events}


@pytest.fixture
def spec():
    waiting = {"status": "ok", "summary": "仍在等待回覆", "data": {"waiting": {"T-1": 1}}}
    changed = {"status": "needs_ai", "summary": "有新的進展"}
    return {
        "id": "waiting-on-person", "title": "等人回覆", "description": "確認要人處理的卡片有沒有新進展",
        "text": "# 等人回覆\n", "tool": {"code": CODE, "board": True, "cases": [
            {"given": {"board": {"cards": [human("T-1")]}, "previous": None}, "expect": waiting},
            {"given": {"board": {"cards": []}}, "expect": {**changed, "data": {"waiting": {}}}},
            {"given": {"board": {"cards": [human("T-1", 2)]}, "previous": waiting},
             "expect": {**changed, "data": {"waiting": {"T-1": 2}}}},
        ]},
    }


@pytest.fixture
def org(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_org.config._temp_roots", set)
    root = tmp_path / "org"
    entries = []
    for role_id in ("orchestrator", ROLE):
        role = {
            "id": role_id, "version": "1", "status": "active", "title": "Test role", "capabilities": [],
            "routing": {
                "model_tier": "medium", "allowed_cli": ["codex"], "preferred_cli": "codex",
                "fallback_cli": "codex", "timeout_seconds": 20,
            },
            "tools": {"allow": ["get_card", "submit_result"], "deny": []},
            "context_budget": {"max_input_files": 5},
            "session": {
                "reuse": "none", "max_idle_seconds": 1, "auto_compact_tokens": 10, "rotate_after_compactions": 1,
            },
            "skills": [],
        }
        (root / "roles" / role_id).mkdir(parents=True)
        (root / "roles" / role_id / "role.yaml").write_text(yaml.safe_dump(role), encoding="utf-8")
        entries.append({
            "id": role_id, "path": f"roles/{role_id}", "title": "Test role", "capabilities": [],
            "status": "active", "version": "1", "model_tier": "medium", "preferred_cli": "codex",
        })
    (root / "roles" / "registry.yaml").write_text(yaml.safe_dump({"roles": entries}), encoding="utf-8")
    (root / "runner").mkdir()
    (root / "runner" / "config.yaml").write_text("runtime_root: ../../runtime\n", encoding="utf-8")
    store = Board(tmp_path / "runtime" / "board.db")
    return root, store, Library(root)


def skill(id, text="內容", **more):
    return {"id": id, "title": id, "description": f"{id} 的說明", "text": text, **more}


def propose(org, spec, who=ROLE):
    return org[2].propose(spec, who=who, runtime_root=org[1].path.parent)


def scheduled(store, card, tool=None):
    template = {
        "timezone": "Asia/Taipei", "start_date": "2026-12-28", "time": "19:00", "weekdays": [1, 3, 5],
        "end_date": None, "card": {key: value for key, value in card.items() if key != "id"},
        **({"tool": {"id": tool}} if tool else {}),
    }
    return store.schedules.create(template, now=datetime.fromisoformat("2026-12-28T18:00:00+08:00").timestamp())


def release(org, day):
    root, store, _ = org
    at = datetime.fromisoformat(f"{day}T19:00:00+08:00").timestamp()
    store.schedules.release_due(at, ["billing-service"], [ROLE])
    run_pending(store, root, root / "runner" / "config.yaml")


def test_a_skill_starts_with_its_role_and_the_orchestrator_shares_it(org, card):
    root, store, library = org
    saved = propose(org, skill("daily-check", path="org/daily"))
    assert (saved["path"], saved["requested_path"], saved["in_use"]) == (f"roles/{ROLE}", "org/daily", True)
    assert library.skill(ROLE, None, "daily-check").text == "內容"
    assert library.skill("other", "billing-service", "daily-check") is None

    server = create_server(store, root, "orchestrator", "chat")
    assert server.call("assign_skill", {"id": "daily-check", "path": "org/daily"})["ok"]
    assert library.skill("other", None, "daily-check") and not library.get("daily-check")["requested_path"]
    library.move("daily-check", "projects/billing-service")
    assert library.skill("other", "billing-service", "daily-check")
    assert library.skill("other", "another", "daily-check") is None
    library.move("daily-check", "projects/billing")  # A prefix of a name is another project.
    assert library.skill("other", "billing-service", "daily-check") is None
    for path in ("org/../x", "/org", "roles/none", "org/a/b/c", "elsewhere"):
        with pytest.raises(LibraryError):
            library.move("daily-check", path)


def test_only_the_role_in_charge_publishes_versions(org):
    _, _, library = org
    propose(org, skill("daily-check"))
    assert propose(org, skill("daily-check"))["version"] == 1  # Nothing changed.
    with pytest.raises(LibraryError, match="其他職位"):
        propose(org, skill("daily-check", "別的"), who="reviewer")
    with pytest.raises(LibraryError, match="只有執行長"):
        propose(org, skill("another", role_id="orchestrator"))
    assert propose(org, skill("daily-check", "新版"))["version"] == 2
    library.withdraw("daily-check", 2)
    assert library.skill(ROLE, None, "daily-check").text == "內容"
    with pytest.raises(LibraryError, match="沒有更早"):
        library.withdraw("daily-check", 1)


def test_a_large_library_lists_what_fits_the_task(org):
    _, _, library = org
    for index in range(CATALOG_LIMIT):
        propose(org, skill(f"other-{index}"))
    assert library.catalog(ROLE, None, "x").count("\n- ") == CATALOG_LIMIT
    propose(org, {**skill("invoice"), "title": "發票整理", "description": "整理每月發票"})
    text = library.catalog(ROLE, None, "請把這個月的發票整理好")
    assert "- invoice (skill" in text and "other-1" not in text and "search_skills" in text
    assert [item["id"] for item in library.search(ROLE, None, "發票")] == ["invoice"]
    assert "### Skill invoice\n\n內容" in library.catalog(ROLE, None, "發票整理", inline=True)


def test_mcp_offers_the_library_to_a_card(org, card, spec):
    root, store, _ = org
    store.create_card(card)
    run = store.claim(card["id"], lease_seconds=60)
    server = create_server(store, root, ROLE, run["run_id"], card["id"])
    assert "propose_skill" in server.tools and not {"assign_skill", "search_skills"} & set(server.tools)
    assert server.call("get_skill", {"name": "making-skills"}) == GUIDE
    assert server.call("propose_skill", {"spec": {"id": "x"}})["ok"] is False
    assert server.call("propose_skill", {"spec": skill("daily-check")})["in_use"]
    assert server.call("get_skill", {"name": "daily-check"}) == "內容"


def test_outbox_saves_a_skill_and_reports_problems(org, card, tmp_path):
    _, store, library = org
    store.create_card(card)
    run = store.claim(card["id"], lease_seconds=60)
    outbox = tmp_path / "work" / ".org-outbox"
    outbox.mkdir(parents=True)
    for index, message in enumerate((
        {"kind": "skill", "spec": skill("daily-check")}, {"kind": "skill", "spec": {"id": "x"}},
        {"kind": "result", "outcome": "done", "summary": "完成"},
    )):
        (outbox / f"{index}.json").write_text(json.dumps(message, ensure_ascii=False), encoding="utf-8")
    role = {"id": ROLE, "tools": {"allow": ["submit_result"], "deny": []}}
    notes = ingest(store, tmp_path / "work", tmp_path / "run", role, run["run_id"], card["id"], library=library)
    assert "第 1 版" in notes[0] and "沒有儲存" in notes[1]
    assert library.skill(ROLE, None, "daily-check")
    assert "第 1 版" in store.get_run(run["run_id"])["submission"]["summary"]


@needs_sandbox
def test_a_schedule_uses_no_ai_until_the_tool_asks_for_it(org, card, spec):
    root, store, _ = org
    config = root / "runner" / "config.yaml"
    person = store.create_card({**card, "id": "T-1", "kind": "human_action"})
    # This role may not read the board, so a person is asked. Until then an AI does the work.
    _write_role(root, ["submit_result"])
    assert propose(org, spec)["waiting_for_permission"] == ["board"]
    schedule = scheduled(store, card, "waiting-on-person")
    release(org, "2026-12-28")
    [first] = [item for item in store.list() if item["kind"] == "task"]
    assert "等待權限" in first["description"]
    _finish(store, first["id"])

    actions = Actions(store, root, config)
    actions.handle("/library/waiting-on-person/allow", {"permissions": ["board"]})
    release(org, "2026-12-30")
    row = store.schedules.get("billing-service", schedule["id"])
    assert (row["last_tool_status"], row["last_tool_summary"], row["last_skipped"]) == ("ok", "仍在等待回覆", 0)
    assert len(store.list()) == 2

    store.resolve_card(person["id"], by="human-ui")
    release(org, "2027-01-01")
    task = store.list()[-1]
    assert "有新的進展" in task["description"] and task["role_id"] == ROLE and len(store.list()) == 3
    [item] = actions.library()
    assert item["usage"]["runs"] == 3 and item["usage"]["without_ai"] == 1
    assert [run["status"] for run in actions.library(item["id"])["runs"]] == ["needs_ai", "ok", "unavailable"]


@needs_sandbox
def test_a_tool_gets_what_its_role_has_and_a_refusal_keeps_the_old_version(org, spec):
    root, _, library = org
    assert propose(org, spec)["in_use"]  # get_card already lets this role read the board.
    page = {**spec, "tool": {**spec["tool"], "web": ["https://example.com/a"]}}
    saved = propose(org, page)
    assert saved["waiting_for_permission"] == ["web:https://example.com/a"] and not saved["in_use"]
    assert library.get(spec["id"])["current"]["version"] == 1
    library.answer(spec["id"], ["web:https://example.com/a"], False)
    item = library.get(spec["id"])
    assert (item["current"]["version"], item["asked"]) == (1, [])
    _write_role(root, ["get_card", "web"])
    assert library.get(spec["id"])["current"]["version"] == 1  # The refusal still counts.
    library.answer(spec["id"], ["web:https://example.com/a"], True)
    assert library.get(spec["id"])["current"]["version"] == 2
    with pytest.raises(LibraryError):
        library.answer(spec["id"], ["web:https://example.com/b"], True)


@needs_sandbox
def test_untested_tools_are_refused(org, spec):
    def refused(match, **change):
        with pytest.raises(LibraryError, match=match):
            propose(org, {**spec, "tool": {**spec["tool"], **change}})

    cases = spec["tool"]["cases"]
    refused("語法", code="def")
    refused("至少要有一個案例", cases=cases[:1] * 3)
    refused("案例 1 的結果不符", cases=[{**cases[0], "expect": cases[1]["expect"]}, *cases])
    refused("案例 1 沒有通過", code="raise SystemExit(1)")
    refused("https", web=["http://example.com"])
    refused("https", web=["https://user@example.com"])
    refused("cases", cases=cases[:2])
    assert not org[2].items()


@needs_sandbox
def test_a_broken_tool_leaves_the_work_to_an_ai_and_is_paused(org, card, spec):
    _, store, library = org
    propose(org, {**spec, "tool": {**spec["tool"], "code": CODE.replace(
        "given = json.load(sys.stdin)", "given = json.load(sys.stdin)\nassert 'now' not in given",
    )}})
    scheduled(store, card, spec["id"])
    for day in ("2026-12-28", "2026-12-30", "2027-01-01", "2027-01-04"):
        release(org, day)
        task = store.list()[-1]
        assert "照原本的方式處理" in task["description"]
        _finish(store, task["id"])
    assert len(store.list()) == 4 and library.get(spec["id"])["paused"] == "failures"
    propose(org, spec)  # A corrected version is used again.
    assert library.get(spec["id"])["paused"] is None
    release(org, "2027-01-06")
    assert store.schedules.tool_runs(limit=1)[0]["status"] == "needs_ai"


@needs_sandbox
def test_a_repeating_card_is_asked_for_a_tool_once_and_then_uses_it(org, card, spec):
    root, store, _ = org
    schedule = scheduled(store, card)
    hinted = []
    for day in ("2026-12-28", "2026-12-30", "2027-01-01", "2027-01-04"):
        release(org, day)
        task = store.list()[-1]
        hinted.append("propose_skill" in task["description"])
        if len(hinted) == 4:
            run = store.claim(task["id"], lease_seconds=60)
            server = create_server(store, root, ROLE, run["run_id"], task["id"])
            assert server.call("propose_skill", {"spec": spec})["schedule"] == schedule["id"]
        else:
            _finish(store, task["id"])
    assert hinted == [False, False, True, False]
    assert store.schedules.get("billing-service", schedule["id"])["tool"] == {"id": spec["id"]}


@needs_sandbox
def test_a_tool_can_ask_a_person(org, card, spec):
    _, store, _ = org
    code = 'import json; print(json.dumps({"status": "needs_person", "summary": "請確認金額"}))'
    case = {"given": {}, "expect": {"status": "needs_person", "summary": "請確認金額"}}
    propose(org, {**spec, "tool": {"code": code, "cases": [case] * 3}})
    scheduled(store, card, spec["id"])
    release(org, "2026-12-28")
    [task] = store.list()
    assert task["kind"] == "human_action" and task["description"].startswith("請確認金額")


@needs_sandbox
def test_a_change_during_the_tests_of_a_tool_counts(org, spec, monkeypatch):
    library = org[2]
    propose(org, spec)
    real = library_module._tested

    def meanwhile(value):
        real(value)
        with library._write() as db:
            db.execute("UPDATE library SET role_id = 'orchestrator', path = 'org'")

    monkeypatch.setattr(library_module, "_tested", meanwhile)
    with pytest.raises(LibraryError, match="其他職位"):
        propose(org, {**spec, "title": "新版"})
    item = library.get(spec["id"])
    assert (item["role_id"], item["path"], len(item["versions"])) == ("orchestrator", "org", 1)


@needs_sandbox
def test_a_result_that_cannot_be_stored_does_not_block_other_tools(org, card, spec, monkeypatch):
    store = org[1]
    propose(org, spec)
    propose(org, {**spec, "id": "second"})
    scheduled(store, card, spec["id"])
    scheduled(store, {**card, "title": "Second"}, "second")
    real, calls = tools.sandbox.run, []

    def broken(code, payload):
        calls.append(1)
        return {"status": "ok", "summary": "\ud800"} if len(calls) == 1 else real(code, payload)

    monkeypatch.setattr(tools.sandbox, "run", broken)
    release(org, "2026-12-28")
    assert [run["status"] for run in store.schedules.tool_runs()] == ["needs_ai", "failed"]
    assert len(store.list()) == 2


@needs_sandbox
def test_editing_stopping_and_ending_a_schedule_with_a_run_waiting(org, card, spec):
    root, store, _ = org
    config = root / "runner" / "config.yaml"
    propose(org, spec)
    schedule = scheduled(store, card, spec["id"])
    at = datetime.fromisoformat("2026-12-28T19:00:00+08:00").timestamp()
    store.schedules.release_due(at, ["billing-service"], [ROLE])
    template = {key: schedule[key] for key in ("timezone", "start_date", "time", "weekdays", "end_date", "card")}
    store.schedules.change("billing-service", schedule["id"], "edit", template=template, now=at)
    store.set_stopped()
    run_pending(store, root, config)
    assert store.schedules.tool_runs()[0]["status"] == "pending"
    store.set_stopped(False)
    run_pending(store, root, config)
    assert store.schedules.tool_runs()[0]["status"] == "needs_ai"

    other = scheduled(store, {**card, "title": "Other"}, spec["id"])
    store.schedules.release_due(at, ["billing-service"], [ROLE])
    store.schedules.change("billing-service", other["id"], "end")
    run_pending(store, root, config)
    assert len(store.list()) == 1


@needs_sandbox
def test_old_runs_go_but_each_schedule_keeps_its_last(org, card, spec, monkeypatch):
    store = org[1]
    monkeypatch.setattr("agent_org.board.schedules.TOOL_RUNS_KEPT", 1)
    propose(org, spec)
    store.create_card({**card, "id": "T-1", "kind": "human_action"})
    for title in ("One", "Two"):
        scheduled(store, {**card, "title": title}, spec["id"])
    for day in ("2026-12-28", "2026-12-30"):
        release(org, day)
    assert len(store.schedules.tool_runs()) == 2
    assert all(not row["last_skipped"] and row["last_tool_status"] == "ok" for row in store.schedules.list())


@needs_sandbox
def test_a_role_runs_a_shared_tool_while_it_works(org, card, spec, monkeypatch):
    root, store, library = org
    store.create_card({**card, "id": "T-1", "kind": "human_action"})
    store.create_card(card)
    run = store.claim(card["id"], lease_seconds=60)

    def session():
        return create_server(store, root, ROLE, run["run_id"], card["id"])

    propose(org, {**spec, "role_id": "orchestrator"}, who="orchestrator")
    assert library.get(spec["id"])["path"] == "roles/orchestrator"
    assert "run_tool" not in session().tools
    library.move(spec["id"], "org")
    server = session()
    assert "run_tool runs" in library.catalog(ROLE, card["project"], "x")
    assert "run_tool" not in library.catalog(ROLE, card["project"], "x", inline=True)
    assert "Default input: {}" in server.call("get_skill", {"name": spec["id"]})
    done = server.call("run_tool", {"id": spec["id"]})
    assert (done["ok"], done["status"], done["data"]) == (True, "ok", {"waiting": {"T-1": 1}})
    assert not server.call("run_tool", {"id": spec["id"], "project": "another"})["ok"]

    code = 'import json, sys; g = json.load(sys.stdin)["input"]; print(json.dumps({"status": "needs_ai", "summary": str(g["a"] + g["b"])}))'
    case = {"given": {"input": {"a": 1, "b": 2}}, "expect": {"status": "needs_ai", "summary": "3"}}
    propose(org, {**spec, "id": "add", "tool": {"code": code, "input": {"a": 1, "b": 2}, "cases": [case] * 3}})
    assert server.call("run_tool", {"id": "add", "input": {"b": 5}})["summary"] == "6"
    for _ in range(4):
        assert not server.call("run_tool", {"id": "add", "input": {"b": None}})["ok"]
    assert library.get("add")["paused"] is None  # The input was wrong, not the tool.
    library.pause("add", "person")
    assert "沒有可用" in server.call("run_tool", {"id": "add"})["error"]

    item = Actions(store, root, root / "runner" / "config.yaml").library("add")
    assert (item["usage"]["runs"], item["usage"]["calls"], item["usage"]["failures"]) == (0, 5, 4)
    assert (item["runs"][0]["role_id"], item["runs"][0]["card_id"]) == (ROLE, card["id"])

    chat = create_server(store, root, "orchestrator", "chat")
    assert "project" in chat.call("run_tool", {"id": spec["id"]})["error"]
    assert "找不到專案" in chat.call("run_tool", {"id": spec["id"], "project": "no-such-project"})["error"]
    monkeypatch.setattr("agent_org.mcp_server.load_effective_projects", lambda *_: {card["project"]: None})
    assert chat.call("run_tool", {"id": spec["id"], "project": card["project"]})["ok"]

    def locked(*_, **__):
        raise sqlite3.OperationalError("database is locked")

    library.pause("add", None)
    monkeypatch.setattr(type(store.schedules), "record_call", locked)
    assert server.call("run_tool", {"id": "add"})["ok"]
    monkeypatch.setattr(tools, "_CALL_LIMIT", 10)
    assert "縮小" in server.call("run_tool", {"id": "add"})["error"]


def test_a_slow_page_is_cut_off(monkeypatch):
    class Peer(socket.socket):
        def getpeername(self):
            return ("93.184.216.34", 443)

        def do_handshake(self):
            pass

    class Context:
        def wrap_socket(self, raw, **_):
            return raw

    ours, theirs = socket.socketpair()
    peer = Peer(fileno=ours.detach())
    monkeypatch.setattr(tools.socket, "create_connection", lambda *_: peer)
    monkeypatch.setattr(tools.ssl, "create_default_context", Context)
    monkeypatch.setattr(tools, "_PAGE_DEADLINE", 0.3)
    theirs.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\npart")
    with theirs, pytest.raises(ValueError, match="太久"):
        tools.fetch("https://slow.example/")


def test_pages_come_only_from_public_sites(monkeypatch):
    class Peer:
        def getpeername(self):
            return ("10.0.0.5", 443)

        def close(self):
            pass

    monkeypatch.setattr(tools.socket, "create_connection", lambda *_: Peer())
    with pytest.raises(ValueError, match="不是公開網站"):
        tools.fetch("https://internal.example/")


def test_people_oversee_the_library(org):
    root, store, library = org
    actions = Actions(store, root, root / "runner" / "config.yaml")
    propose(org, skill("daily-check", path="org"))
    [item] = actions.library()
    assert (item["kind"], item["requested_path"], item["version"]) == ("skill", "org", 1)
    actions.handle("/library/daily-check/assign", {"path": None})
    assert actions.library("daily-check")["path"] == f"roles/{ROLE}"
    actions.handle("/library/daily-check/pause", {})
    propose(org, skill("daily-check", "新版"))
    assert not library.visible(ROLE, None)  # A person's pause outlasts new versions.
    actions.handle("/library/daily-check/resume", {})
    actions.handle("/library/daily-check/withdraw", {"version": 2})
    assert actions.library("daily-check")["text"] == "內容"
    for path, body, status in (
        ("none/pause", {}, 404), ("daily-check/other", {}, 404), ("daily-check/assign", {"path": 3}, 400),
        ("daily-check/allow", {"permissions": ["board"]}, 400), ("daily-check/allow", {"permissions": [[]]}, 400),
    ):
        with pytest.raises(ActionError) as error:
            actions.handle(f"/library/{path}", body)
        assert error.value.status == status
    assert [row["action"] for row in actions.audit()][:2] == ["withdraw_skill", "resume_skill"]


def _finish(store, card_id):
    run = store.claim(card_id, lease_seconds=60)
    store.complete(card_id, run["run_id"])
    store.review(card_id, run["run_id"])


def _write_role(root, allow):
    path = root / "roles" / ROLE / "role.yaml"
    role = yaml.safe_load(path.read_text(encoding="utf-8"))
    role["tools"] = {"allow": allow, "deny": []}
    path.write_text(yaml.safe_dump(role), encoding="utf-8")


def test_people_can_read_the_built_in_skills(org):
    root, store, _ = org
    folder = root / "org-skills" / "review"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: review\ndescription: 怎麼審查\n---\n\n先看驗收標準。\n", encoding="utf-8")
    actions = Actions(store, root, root / "runner" / "config.yaml")
    assert [(row["id"], row["built_in"]) for row in actions.library()] == [("org-skills/review", True)]
    assert actions.library("org-skills/review")["text"] == "先看驗收標準。"
