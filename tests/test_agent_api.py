import json
import re
from contextlib import closing
from http.client import HTTPConnection
from threading import Timer
from urllib.parse import quote

import pytest
import yaml
from test_ui_actions import ChatAgent, chatting, org, running  # noqa: F401 - org is a fixture

from agent_org.adapters.base import RunResult
from agent_org.api import agent
from agent_org.board import RunLog
from agent_org.cli import main
from agent_org.runner.worktree import git

CARD = {
    "title": "Add a health endpoint", "description": "Return 200 from /health.",
    "acceptance": ["GET /health returns 200"], "project": "billing-service",
    "role_id": "reviewer", "paths": ["src/**"],
}


class Agent:
    def __init__(self, port, token):
        self.port, self.token = port, token

    def __call__(self, method, path, body=None, **headers):
        status, _, answer = self.raw(method, path, None if body is None else json.dumps(body), headers)
        return status, json.loads(answer)

    def raw(self, method, path, body=None, headers=None):
        sent = {**({"Authorization": f"Bearer {self.token}"} if self.token else {}), **(headers or {})}
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as conn:
            conn.request(method, f"/api/v1{path}", body, sent)
            response = conn.getresponse()
            return response.status, response.headers, response.read()


@pytest.fixture
def api(org):  # noqa: F811
    repo = org.root.parent / "billing"
    repo.mkdir()
    git(repo, "init", "--initial-branch=main")
    (org.root / "runner" / "projects.yaml").write_text(yaml.safe_dump({"projects": [{
        "id": "billing-service", "repo": repo.as_posix(), "default_branch": "main", "test": "", "lint": "",
    }]}), encoding="utf-8")
    with running(org) as client:
        assert client.post("/roles/reviewer/approve")[0] == 200
        code, made, _ = client.post("/tokens", {"name": "claude-code"})
        assert code == 200
        yield org, client, Agent(client.conn.port, made["token"])


def audit(place):
    lines = (place.store.path.parent / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_token_is_required_shown_once_and_revocable(api):
    place, client, call = api
    assert call("GET", "/status")[0] == 200
    stored = b"".join(path.read_bytes() for path in place.store.path.parent.glob("board.db*"))
    assert call.token.encode() not in stored
    assert client.get("/settings")[1]["tokens"][0]["name"] == "claude-code"
    assert call.token not in json.dumps(client.get("/settings")[1])

    anonymous = Agent(call.port, None)
    assert anonymous("GET", "/status")[0] == 401
    assert anonymous("GET", "/status", Authorization="Bearer wrong")[0] == 401
    assert anonymous("POST", "/cards", CARD)[0] == 401
    # A web page on another site cannot use it even with a token, and the token is not a page token.
    assert call("POST", "/dispatch", {"enabled": False}, Origin="https://evil.example")[0] == 403
    assert client.post("/settings/review", {"enabled": True}, token=call.token)[0] == 403

    assert client.post("/tokens", {"name": "claude-code"})[0] == 409
    assert client.post("/tokens", {"name": "Bad Name"})[0] == 400
    assert client.post("/tokens/claude-code/revoke", {})[0] == 200
    assert call("GET", "/status")[0] == 401
    assert client.post("/tokens/claude-code/revoke", {})[0] == 404


def test_only_a_person_can_do_the_reserved_actions(api):
    _, _, call = api
    for path in ("/roles/reviewer/approve", "/roles/reviewer/routing", "/settings/runtime", "/login", "/tokens"):
        assert call("POST", path, {})[0] == 404, path


def test_description_matches_the_routes(api):
    _, _, call = api
    status, document = Agent(call.port, None)("GET", "/openapi.json")
    assert status == 200 and document["servers"][0]["url"].endswith(f":{call.port}/api/v1")
    described = {(method.upper(), path) for path, item in document["paths"].items() for method in item}
    assert described == {(route.method, route.path) for route in agent.ROUTES}
    for method, path in sorted(described):
        path = re.sub(r"\{\w+\}", "1", path)
        # Every described route exists: it may refuse this empty request, but it is known.
        status, body = call(method, path, {} if method == "POST" else None)
        assert status != 500 and "沒有這個路徑" not in body.get("error", ""), path
        assert call("GET" if method == "POST" else "POST", path)[0] in (200, 400, 404, 405)


def test_agent_creates_follows_and_unblocks_a_card(api):
    place, _, call = api
    status, overview = call("GET", "/status")
    assert overview["projects"] == ["billing-service"]
    assert [role["id"] for role in overview["roles"]] == ["reviewer"]  # Not the one who hands out work.
    assert overview["dispatch_enabled"] is True

    status, created = call("POST", "/cards", CARD)
    assert status == 201 and created["state"] == "queued" and created["id"] == "T-0124"
    card_id = created["id"]
    assert place.store.get(card_id)["scope"] == {"paths": ["src/**"]}
    assert call("POST", "/cards", {**CARD, "id": card_id})[0] == 409
    for change, message in (
        ({"project": "nope"}, "billing-service"),
        ({"role_id": "nobody"}, "reviewer"),
        ({"role_id": "orchestrator"}, "執行長"),
        ({"acceptance": "one"}, "acceptance"),
        ({"id": "../x"}, "ID"),
        ({"retry_count": 0}, "retry_count"),
    ):
        status, body = call("POST", "/cards", {**CARD, **change})
        assert status == 400 and message in body["error"], change
    assert "title" in call("POST", "/cards", {})[1]["error"]

    # Waiting returns as soon as the card needs attention, long before the limit.
    Timer(0.3, lambda: place.store.block(card_id, reason="needs a database")).start()
    status, card = call("GET", f"/cards/{card_id}?wait=30")
    assert (card["state"], card["blocked_reason"]) == ("blocked", "needs a database")
    assert call("GET", "/status")[1]["blocked"][0]["blocked_reason"] == "needs a database"
    assert call("POST", f"/cards/{card_id}/unblock", {"note": "use sqlite"})[1]["state"] == "queued"
    assert call("GET", f"/cards/{card_id}")[1]["history"][-1]["reason"] == "use sqlite"
    assert call("GET", "/cards/none")[0] == 404

    newest = call("GET", "/cards?limit=1")[1]["cards"]
    assert [row["id"] for row in newest] == [card_id]
    assert len(call("GET", "/cards?state=queued&project=billing-service")[1]["cards"]) == 2
    for query in ("limit=0", "limit=x", "state=nope", "unknown=1"):
        assert call("GET", f"/cards?{query}")[0] == 400, query
    assert ("agent:claude-code", "create_card", f"card:{card_id}") in [
        (row["who"], row["action"], row["target"]) for row in audit(place)
    ]


def test_agent_orders_and_cancels_cards(api):
    place, _, call = api
    first = call("POST", "/cards", CARD)[1]["id"]
    second = call("POST", "/cards", {**CARD, "depends_on": [first]})[1]["id"]
    status, body = call("POST", "/cards", {**CARD, "depends_on": ["T-0404"]})
    assert status == 400 and "T-0404" in body["error"]
    waiting = call("GET", f"/cards/{second}")[1]
    assert (waiting["depends_on"], waiting["waiting_for"]) == ([first], [first])

    Timer(0.3, lambda: place.store.cancel(second, by="human-ui")).start()
    assert call("GET", f"/cards/{second}?wait=30")[1]["state"] == "cancelled"
    assert call("POST", f"/cards/{first}/cancel") == (200, {"ok": True, "cancelled": [first]})
    assert call("POST", f"/cards/{first}/cancel")[0] == 409
    assert audit(place)[-1]["who"] == "agent:claude-code"
    assert {row["id"] for row in call("GET", "/cards?state=cancelled")[1]["cards"]} == {first, second}


def test_pausing_dispatch_is_shared_with_the_page(api):
    place, client, call = api
    assert call("POST", "/dispatch", {"enabled": False})[0] == 200
    assert place.store.is_stopped() and client.get("/settings")[1]["stopped"]
    assert client.post("/dispatch", {"enabled": True})[0] == 200
    assert call("GET", "/status")[1]["dispatch_enabled"] is True
    assert call("POST", "/dispatch", {"enabled": "yes"})[0] == 400
    whos = [row["who"] for row in client.get("/audit")[1] if row["action"] == "set_dispatch"]
    assert whos == ["human-ui", "agent:claude-code"]


def test_the_orchestrator_is_told_which_tool_sent_a_message(org):  # noqa: F811
    agent = ChatAgent(lambda request: RunResult(0, message="ok", session_id="s1"))
    with chatting(org, agent) as client:
        call = Agent(client.conn.port, client.post("/tokens", {"name": "claude-code"})[1]["token"])
        sent = call("POST", "/messages", {"text": "plan it"})[1]
        assert call("GET", f"/messages/{sent['turn']}?wait=10")[1]["status"] == "ok"
    assert "## User message\n\nSent by the outside tool `claude-code`" in agent.seen[0].prompt


def test_message_is_marked_with_its_sender(api, monkeypatch):
    _, client, call = api

    def execute(self, turn, run_id, text, provider, profile, stream):
        from agent_org.board import RunLog
        return "ok", f"heard {text}", RunLog(exit_code=0), None

    monkeypatch.setattr("agent_org.runner.chat.Chat._execute", execute)
    status, sent = call("POST", "/messages", {"text": "plan it"})
    assert status == 202
    status, turn = call("GET", f"/messages/{sent['turn']}?wait=10")
    assert (turn["status"], turn["reply"], turn["cards"]) == ("ok", "heard plan it", [])
    messages = client.get("/chat")[1]["messages"]
    assert [(row["role"], row["author"]) for row in messages] == [("user", "claude-code"), ("orchestrator", None)]
    sent = call("POST", "/messages", {"text": "again"})[1]
    call("GET", f"/messages/{sent['turn']}?wait=10")
    recent = call("GET", "/messages?limit=1")[1]
    assert recent["earlier"] and [row["text"] for row in recent["messages"]] == ["again", "heard again"]
    before = call("GET", recent["earlier"].removeprefix("/api/v1"))[1]
    assert [row["text"] for row in before["messages"]] == ["plan it", "heard plan it"] and before["earlier"] is None
    # Every message names its work, also in a page that starts with a reply, so an agent can go on with it.
    assert {row["request"] for row in before["messages"]} == {turn["request"]} == {f"c{turn['turn']}"}
    assert before["messages"][1]["reply_to"] == turn["turn"]
    assert call("GET", f"/messages?after={turn['turn']}&before={sent['turn']}")[1]["messages"][0]["request"] == turn["request"]
    follow = call("POST", "/messages", {"text": "more of it", "request": turn["request"]})[1]
    assert call("GET", f"/messages/{follow['turn']}?wait=10")[1]["request"] == follow["request"] == turn["request"]
    assert call("GET", "/messages?limit=1")[1]["messages"][0]["request"] == turn["request"]
    assert call("POST", "/messages", {"text": "x", "request": "c999"})[0] == 404
    assert not call("GET", "/messages")[1]["earlier"]
    assert call("GET", "/messages/999")[0] == call("GET", "/messages/x")[0] == 404
    assert call("POST", "/messages", {"text": ""})[0] == 400


def test_agent_sends_and_fetches_files_as_described(api, card, monkeypatch):
    place, client, call = api
    paths = Agent(call.port, None)("GET", "/openapi.json")[1]["paths"]
    upload = paths["/attachments"]["post"]
    assert [item["name"] for item in upload["parameters"]] == ["X-Filename"]
    assert "application/octet-stream" in upload["requestBody"]["content"]

    # What `curl --data-binary` calls a body when nobody tells it the type.
    headers = {"Content-Type": "application/x-www-form-urlencoded", "X-Filename": quote("報表.csv")}
    status, _, answer = call.raw("POST", "/attachments", b"a,b\n", headers)
    made = json.loads(answer)
    assert (status, made["name"], made["mime"]) == (201, "報表.csv", "text/csv")
    status, sent, answer = call.raw("GET", f"/attachments/{made['id']}")
    assert (status, answer) == (200, b"a,b\n") and sent["Content-Disposition"].startswith("attachment;")
    status, body = call("POST", "/attachments", {}, **{"Content-Type": "multipart/form-data; boundary=x"})
    assert status == 415 and "--data-binary" in body["error"]
    assert json.loads(Agent(call.port, "wrong").raw("POST", "/attachments", b"x")[2])["error"]

    listed = call("GET", "/attachments")[1]
    assert [row["id"] for row in listed["attachments"]] == [made["id"]] and not listed["truncated"]
    monkeypatch.setattr(agent, "MAX_LISTED_FILES", 1)
    call.raw("POST", "/attachments", b"x")
    assert call("GET", "/attachments")[1]["truncated"] and client.get("/attachments")[1]["truncated"]

    # Cards and messages name the field alike. The former name of the second one still works.
    file = [made["id"]]
    assert call("POST", "/cards", {**CARD, "attachments": file})[0] == 201
    monkeypatch.setattr(
        "agent_org.runner.chat.Chat._execute", lambda *args: ("ok", "seen", RunLog(exit_code=0), None),
    )
    for name in ("attachments", "attachment_ids"):
        status, turn = call("POST", "/messages", {"text": "look", name: file})
        assert status == 202, name
        call("GET", f"/messages/{turn['turn']}?wait=10")
        assert call("GET", "/messages")[1]["messages"][-2]["attachments"][0]["id"] == made["id"]
    assert call("POST", "/messages", {"text": "x", "attachments": file, "attachment_ids": file})[0] == 400

    store = place.store
    store.create_card({**card, "id": "T-7"})
    run_id = store.claim("T-7", lease_seconds=60)["run_id"]
    store.submit_result("T-7", run_id, {"outcome": "done", "summary": "done", "artifacts": ["out/第 1 季.md"]})
    kept = store.path.parent / "runs" / run_id / "artifacts" / "out"
    kept.mkdir(parents=True)
    (kept / "第 1 季.md").write_text("# hi", encoding="utf-8")
    result = call("GET", "/cards/T-7")[1]["result"]
    for safe in ("/", ""):
        path = f"/runs/{result['run_id']}/artifacts/{quote(result['artifacts'][0], safe=safe)}"
        assert call.raw("GET", path)[2] == b"# hi"
    assert call("GET", f"/runs/{result['run_id']}/artifacts/..%2F..%2Fboard.db")[0] == 404


def test_answers_hide_what_the_page_hides(api, card, monkeypatch):
    place, _, call = api
    secret = "寄到 me@example.com，金鑰 sk-abc123，見 /home/me/.codex/auth.json"

    def fail(*args):
        from agent_org.runner.chat import _TurnFailed
        raise _TurnFailed(f"no plan: {secret}")

    monkeypatch.setattr("agent_org.runner.chat.Chat._execute", fail)
    turn = call("POST", "/messages", {"text": secret})[1]["turn"]
    message = call("GET", f"/messages/{turn}?wait=10")[1]
    assert message["status"] == "error" and message["error"].startswith("no plan: ")

    store = place.store
    store.create_card({**card, "id": "T-7", "title": secret, "description": secret, "acceptance": [secret]})
    run_id = store.claim("T-7", lease_seconds=60)["run_id"]
    store.submit_result("T-7", run_id, {
        "outcome": "done", "summary": secret, "checks": [{"cmd": "x", "result": "passed", "evidence": secret}],
    })
    store.record_run(run_id, RunLog(exit_code=0))
    store.complete("T-7", run_id)
    store.reject("T-7", run_id, reason=secret, lesson={
        "summary": "x", "applies_to": {"paths": ["a"], "labels": []}, "source_card": "T-7",
    })
    store.block("T-7", reason=secret)
    answers = [message, *(call("GET", path)[1] for path in ("/cards/T-7", "/cards", "/status", "/messages"))]
    text = json.dumps(answers, ensure_ascii=False)
    assert answers[1]["result"]["summary"] == "寄到 [redacted]，金鑰 [redacted]，見 [redacted]"
    for part in ("example.com", "sk-abc", ".codex", "log_directory"):
        assert part not in text, part


def test_token_command(org, capsys):  # noqa: F811
    root = ["--root", str(org.root)]
    assert main(["token", "create", "codex", *root]) == 0
    token = capsys.readouterr().out.strip()
    assert org.store.use_api_token(agent.token_hash(token)) == "codex"
    assert main(["token", "create", "codex", *root]) == 1
    assert main(["token", "list", *root]) == 0
    assert "codex" in capsys.readouterr().out
    assert main(["token", "revoke", "codex", *root]) == 0
    assert main(["token", "revoke", "codex", *root]) == 1
    assert org.store.use_api_token(agent.token_hash(token)) is None
