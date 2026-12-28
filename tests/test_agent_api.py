import json
import re
from contextlib import closing
from http.client import HTTPConnection
from threading import Timer

import pytest
import yaml
from test_ui_actions import org, running  # noqa: F401 - org is a fixture

from agent_org.api import agent
from agent_org.cli import main
from agent_org.runner.worktree import git

CARD = {
    "title": "Add a health endpoint", "description": "Return 200 from /health.",
    "acceptance": ["GET /health returns 200"], "project": "billing-service",
    "role_id": "orchestrator", "paths": ["src/**"],
}


class Agent:
    def __init__(self, port, token):
        self.port, self.token = port, token

    def __call__(self, method, path, body=None, **headers):
        if self.token:
            headers.setdefault("Authorization", f"Bearer {self.token}")
        with closing(HTTPConnection("127.0.0.1", self.port, timeout=10)) as conn:
            conn.request(method, f"/api/v1{path}", None if body is None else json.dumps(body), headers)
            response = conn.getresponse()
            return response.status, json.loads(response.read())


@pytest.fixture
def api(org):  # noqa: F811
    repo = org.root.parent / "billing"
    repo.mkdir()
    git(repo, "init", "--initial-branch=main")
    (org.root / "runner" / "projects.yaml").write_text(yaml.safe_dump({"projects": [{
        "id": "billing-service", "repo": repo.as_posix(), "default_branch": "main", "test": "", "lint": "",
    }]}), encoding="utf-8")
    with running(org) as client:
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
    for method, path in described:
        path = re.sub(r"\{\w+\}", "1", path)
        # Every described route exists: it may refuse this empty request, but it is known.
        status, body = call(method, path, {} if method == "POST" else None)
        assert status != 500 and "沒有這個路徑" not in body.get("error", ""), path
        assert call("GET" if method == "POST" else "POST", path)[0] in (200, 400, 404, 405)


def test_agent_creates_follows_and_unblocks_a_card(api):
    place, _, call = api
    status, overview = call("GET", "/status")
    assert overview["projects"] == ["billing-service"]
    assert [role["id"] for role in overview["roles"]] == ["orchestrator"]
    assert overview["dispatch_enabled"] is True

    status, created = call("POST", "/cards", CARD)
    assert status == 201 and created["state"] == "queued" and created["id"] == "T-0124"
    card_id = created["id"]
    assert place.store.get(card_id)["scope"] == {"paths": ["src/**"]}
    assert call("POST", "/cards", {**CARD, "id": card_id})[0] == 409
    for change, message in (
        ({"project": "nope"}, "billing-service"),
        ({"role_id": "reviewer"}, "orchestrator"),  # still a draft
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
    assert call("GET", "/messages/999")[0] == call("GET", "/messages/x")[0] == 404
    assert call("POST", "/messages", {"text": ""})[0] == 400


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
