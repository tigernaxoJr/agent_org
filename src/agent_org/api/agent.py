"""The versioned JSON API for agents and scripts outside Agent Org.

A person issues a named access token. The board stores only its hash, so a card's
executor, which may read the runtime directory, cannot find a usable one there.
Approving roles, choosing models, signing in, issuing tokens and managing runtimes
stay with a person and are not part of this API.
"""

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode

from agent_org import api, artifacts, attachments
from agent_org.api import requests
from agent_org.api.actions import ActionError, Actions
from agent_org.api.http import _blocked_reason, _public_text, _rejection_reason
from agent_org.api.tokens import token_hash
from agent_org.board import MAX_TURN, Board, State
from agent_org.runner.chat import Chat
from agent_org.settings import SettingsStore

PREFIX = "/api/v1"
MAX_BODY = 150_000
MAX_WAIT = 60
MAX_CARDS = 200
MAX_TURNS = 200
MAX_LISTED_FILES = 100
_POLL_SECONDS = 0.5
_FILE_PATH = re.compile(r"/api/(?:attachments(?:/[^/]+)?|runs/[^/]+/artifacts/.+)/?")

Schema = dict[str, Any]
_TEXT: Schema = {"type": "string", "minLength": 1}
_TEXTS: Schema = {"type": "array", "items": _TEXT}
_WAIT: Schema = {"type": "integer", "minimum": 0, "maximum": MAX_WAIT, "default": 0}
_INLINE: Schema = {"enum": ["1"], "description": "Let a browser show the file instead of saving it."}
_ATTACHMENTS: Schema = {**_TEXTS, "description": "The `id`s that POST /attachments returned."}


@dataclass(frozen=True)
class Call:
    """One authenticated request."""

    who: str
    path: dict[str, str]
    query: dict[str, str]
    body: dict[str, Any]


@dataclass(frozen=True)
class Download:
    """A file that is the answer itself, not JSON."""

    path: Path
    name: str
    mime: str | None = None
    inline: bool = False


@dataclass(frozen=True)
class ArtifactZip:
    name: str
    files: list[tuple[str, Path, int]]


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    summary: str
    handler: str
    description: str = ""
    query: dict[str, Schema] = field(default_factory=dict)
    body: dict[str, Schema] = field(default_factory=dict)
    required: tuple[str, ...] = ()
    status: int = 200
    upload: bool = False  # The request body is the file itself. ui.server reads it.
    download: bool = False

    @property
    def pattern(self) -> re.Pattern[str]:
        # Only {path} spans folders, whether or not its slashes are encoded.
        return re.compile(re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", self.path).replace("<path>[^/]+", "<path>.+"))


ROUTES = (
    Route(
        "GET", "/status", "Dispatch state, card counts, running and blocked cards", "status",
        "Start here. Lists the project and role ids that a new card may use, and the "
        "provider capacity last observed.",
    ),
    Route(
        "GET", "/cards", "List cards, newest first", "cards",
        query={
            "state": {"enum": list(api.STATES)},
            "project": _TEXT,
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_CARDS, "default": 50},
        },
    ),
    Route(
        "POST", "/cards", "Create a card and queue it", "create_card",
        "One card is one deliverable for one role in one project. The Runner starts it, "
        "checks the result against the card and merges it. Send your own id to make a "
        "retry safe: a repeated id returns 409 and creates nothing.",
        body={
            "id": {**_TEXT, "description": "Letters, digits, - and _. Generated when omitted."},
            "title": _TEXT,
            "description": {**_TEXT, "description": "Everything the executor needs to know. It sees no other context."},
            "acceptance": {**_TEXTS, "minItems": 1, "description": "Checkable conditions for done."},
            "project": {**_TEXT, "description": "A project id from /status."},
            "role_id": {**_TEXT, "description": "An active role id from /status."},
            "paths": {**_TEXTS, "description": "Globs the card may change, such as src/billing/**. "
                      "Omitted means the whole repository, which runs no other card of the project meanwhile."},
            "labels": _TEXTS,
            "related_cards": _TEXTS,
            "depends_on": {**_TEXTS, "description": "Ids of cards that must be done first. The executor "
                           "gets their reports and files."},
            "model_tier": {"enum": ["high", "medium", "low"]},
            "provider_pref": {"type": "array", "items": {"enum": ["codex", "claude", "agy"]}},
            "lane_id": _TEXT,
            "attachments": _ATTACHMENTS,
        },
        required=("title", "description", "acceptance", "project", "role_id"),
        status=201,
    ),
    Route(
        "GET", "/cards/{id}", "One card with its result, history and runs", "card",
        "`result` is what the executor submitted, `blocked_reason` says why a blocked card "
        "needs attention and `merged_sha` is the commit on the project's default branch. Fetch each "
        "of `result.artifacts` from /runs/{result.run_id}/artifacts/{path}. Secrets, email addresses "
        "and local paths in any text read [redacted].",
        query={"wait": {**_WAIT, "description": "Wait up to this many seconds for the card to become "
                        "done, blocked or cancelled."}},
    ),
    Route(
        "POST", "/cards/{id}/cancel", "Take back an unfinished card", "cancel",
        "Stops it if it runs and cancels the cards that wait for it. `cancelled` lists all of "
        "them. Finished work is not undone. Unblocking a cancelled card queues it again.",
    ),
    Route(
        "POST", "/cards/{id}/unblock", "Queue a blocked or cancelled card again", "unblock",
        body={"note": {"type": "string", "maxLength": 500, "description": "Instructions for the next attempt."}},
    ),
    Route(
        "GET", "/messages", "The conversation with the orchestrator", "messages",
        "The conversation that the person, all agents and the orchestrator share. Returns the most recent "
        "turns, oldest first. Nothing is summarised; only secrets and local paths are hidden. `earlier` is "
        "the path in this API that reads what came before them, or null. `author` is the token's name, or null for the person and the "
        "orchestrator. `request` names the work that a message belongs to.",
        query={
            "after": {"type": "integer", "minimum": 0, "default": 0, "description": "Only turns after this one."},
            "before": {"type": "integer", "minimum": 1, "description": "Only turns before this one."},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_TURNS, "default": 50},
        },
    ),
    Route(
        "POST", "/messages", "Ask the orchestrator in plain language", "send_message",
        "The orchestrator can break a request into cards. The person sees this message in the "
        "same conversation, under your token's name. One turn runs at a time; 409 means wait. "
        "To follow up on earlier work, send its `request`. The orchestrator then gets the original "
        "request, its cards and their results. It can look up everything else that was said before.",
        body={
            "text": {**_TEXT, "maxLength": 12000},
            "request": {**_TEXT, "description": "Follow up on this work: the `request` of an earlier message."},
            "provider": {"enum": ["codex", "claude", "agy"], "description": "Chosen automatically when omitted."},
            "attachments": _ATTACHMENTS,
            "attachment_ids": {**_TEXTS, "deprecated": True, "description": "The former name of `attachments`."},
        },
        required=("text",),
        status=202,
    ),
    Route(
        "GET", "/messages/{turn}", "One turn: its status, the reply and the cards it created", "message",
        "`error` says why a turn failed.",
        query={"wait": {**_WAIT, "description": "Wait up to this many seconds for the turn to finish."}},
    ),
    Route("POST", "/messages/stop", "Stop the turn that is running", "stop_message"),
    Route(
        "POST", "/attachments", "Upload one file", "upload_attachment",
        "Send the file itself as the request body, not a form. Use the returned `id` in `attachments` "
        f"of a card or message. At most {attachments.MAX_FILE_BYTES // (1024 * 1024)} MB. Files that nothing "
        "refers to are removed after a day.",
        status=201, upload=True,
    ),
    Route(
        "GET", "/attachments", "List uploaded files, pinned first, then newest first", "attachments",
        f"At most {MAX_LISTED_FILES}. `truncated` says that there are more.",
    ),
    Route(
        "GET", "/attachments/{id}", "Download an uploaded file", "attachment",
        query={"inline": _INLINE}, download=True,
    ),
    Route(
        "GET", "/runs/{run_id}/artifacts/{path}", "Download a file that a run delivered", "artifact",
        "`run_id` and `path` come from `result.run_id` and `result.artifacts` of the card. "
        "`path` may contain slashes, plain or as %2F.",
        query={"inline": _INLINE}, download=True,
    ),
    Route(
        "GET", "/artifacts", "List saved artifacts, newest first", "artifacts",
        "At most 2,000 files. `total_bytes` is the usage of the entire artifact library.",
        query={"card": {**_TEXT, "description": "Only show files from this card ID."}},
    ),
    Route(
        "GET", "/cards/{id}/artifacts.zip", "Download the latest delivery of a card as ZIP", "artifacts_zip",
        "Returns 404 when the latest submission has no saved files.", download=True,
    ),
    Route("GET", "/projects", "Registered projects and their commands", "projects"),
    Route(
        "POST", "/projects", "Register a Git repository", "add_project",
        "setup, test and lint are detected from the repository when omitted.",
        body={
            "id": {**_TEXT, "description": "Lowercase letters, digits and hyphens."},
            "repo": {**_TEXT, "description": "Absolute path to the repository root on this computer, or the "
                     "Git URL of one to clone into the workspace."},
            "setup": {"type": "string"}, "test": {"type": "string"}, "lint": {"type": "string"},
            "auto_merge": {"type": "boolean", "default": True},
        },
        required=("id", "repo"),
        status=201,
    ),
    Route(
        "POST", "/dispatch", "Pause or resume starting new cards", "dispatch",
        "Cards that are already running finish either way.",
        body={"enabled": {"type": "boolean"}},
        required=("enabled",),
    ),
)


_FILE = {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}


def agent_path(path: str, authorization: str, fetch_site: str | None) -> str:
    """The path under PREFIX when an agent uses one of the page's file paths, as it had to before PREFIX had them.

    A browser sends Sec-Fetch-Site. Its token is not ours then, but from a proxy that signs people in.
    """
    if fetch_site is None and authorization[:7].lower() == "bearer " and _FILE_PATH.fullmatch(path):
        return PREFIX + path.removeprefix("/api").rstrip("/")
    return path


def attachment_list(store: Board) -> dict[str, Any]:
    rows = attachments.list_attachments(store, limit=MAX_LISTED_FILES + 1)
    return {"attachments": rows[:MAX_LISTED_FILES], "truncated": len(rows) > MAX_LISTED_FILES}


def _masked(value: Any) -> Any:
    """Free text leaves this API the way the page shows it, at any depth."""
    if isinstance(value, str):
        return _public_text(value)
    if isinstance(value, list):
        return [_masked(item) for item in value]
    if isinstance(value, dict):
        return {key: _masked(item) for key, item in value.items()}
    return value


def _reason(row: dict[str, Any], runs: dict[str, dict[str, Any]]) -> str | None:
    if row["from_state"] == "in_review" and row["to_state"] in ("queued", "blocked") and row["reason"]:
        return _rejection_reason(row["reason"], runs.get(row["run_id"], {}))
    return _public_text(row["reason"])


def openapi(origin: str) -> dict[str, Any]:
    """An OpenAPI description of ROUTES, so the document cannot fall behind the code."""
    paths: dict[str, dict[str, Any]] = {}
    for route in ROUTES:
        operation: dict[str, Any] = {"operationId": route.handler, "summary": route.summary}
        if route.description:
            operation["description"] = route.description
        parameters = [
            {"name": name, "in": "path", "required": True, "schema": _TEXT}
            for name in re.findall(r"\{(\w+)\}", route.path)
        ] + [
            {"name": name, "in": "query", "schema": schema} for name, schema in route.query.items()
        ] + ([{
            "name": "X-Filename", "in": "header", "required": True, "schema": _TEXT,
            "description": "The file's name as percent-encoded UTF-8, such as report.csv or %E5%A0%B1%E8%A1%A8.csv.",
        }] if route.upload else [])
        if parameters:
            operation["parameters"] = parameters
        if route.body:
            operation["requestBody"] = {
                "required": bool(route.required),
                "content": {"application/json": {"schema": {
                    "type": "object", "additionalProperties": False,
                    "properties": route.body, "required": list(route.required),
                }}},
            }
        if route.upload:
            operation["requestBody"] = {"required": True, "content": _FILE}
        operation["responses"] = {
            str(route.status): {"description": "OK", **({"content": _FILE} if route.download else {})},
            "default": {
                "description": "The request was refused; `error` says why.",
                "content": {"application/json": {"schema": {
                    "type": "object", "required": ["error"], "properties": {"error": {"type": "string"}},
                }}},
            },
        }
        paths.setdefault(route.path, {})[route.method.lower()] = operation
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "Agent Org",
            "version": "1",
            "description": (
                "Give work to a team of AI roles and follow it to a merged result. Create cards "
                "directly when you know the work, or ask the orchestrator to plan it. Read GET /messages "
                "first to learn what was said and decided before you came. Read a card "
                "with ?wait=60 instead of polling quickly. Times are Unix seconds. A person "
                "issues the token on the settings page; every write is logged under its name. "
                "Role approval, sign-in and runtime management are only available to a person."
            ),
        },
        "servers": [{"url": f"{origin}{PREFIX}"}],
        "security": [{"token": []}],
        "paths": paths,
        "components": {"securitySchemes": {"token": {"type": "http", "scheme": "bearer"}}},
    }


class AgentApi:
    def __init__(
        self, store: Board, root: Path, actions: Actions, chat: Chat, closing: Event | None = None,
    ) -> None:
        self.store = store
        self.root = root
        self.actions = actions
        self.chat = chat
        self.closing = closing or Event()

    def authenticate(self, header: str) -> str | None:
        """The token's name, or None."""
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return None
        return self.store.use_api_token(token_hash(token.strip()))

    def handle(self, method: str, path: str, query: str, body: dict[str, Any], who: str) -> tuple[int, object]:
        allowed = []
        # Fixed paths come before those with a parameter, so /messages/stop is not a turn.
        for route in sorted(ROUTES, key=lambda item: "{" in item.path):
            match = route.pattern.fullmatch(path)
            if match is None:
                continue
            if route.method != method:
                allowed.append(route.method)
                continue
            if unknown := body.keys() - route.body.keys():
                raise ActionError(400, f"不認得的欄位：{'、'.join(sorted(unknown))}。")
            if missing := [name for name in route.required if name not in body]:
                raise ActionError(400, f"缺少欄位：{'、'.join(missing)}。")
            values = parse_qs(query, keep_blank_values=True, max_num_fields=8)
            if unknown := values.keys() - route.query.keys():
                raise ActionError(400, f"不認得的查詢參數：{'、'.join(sorted(unknown))}。")
            call = Call(
                f"agent:{who}",
                {key: unquote(value) for key, value in match.groupdict().items()},
                {key: value[-1] for key, value in values.items()},
                body,
            )
            handler: Callable[[Call], object] = getattr(self, f"_{route.handler}")
            return route.status, handler(call)
        if allowed:
            raise ActionError(405, f"這個路徑只接受 {'、'.join(sorted(allowed))}。")
        raise ActionError(404, f"沒有這個路徑。請讀 {PREFIX}/openapi.json。")

    # ---------- helpers ----------

    @staticmethod
    def _number(call: Call, name: str, default: int, minimum: int, maximum: int) -> int:
        value = call.query.get(name, str(default))
        if not value.isascii() or not value.isdecimal() or not minimum <= int(value) <= maximum:
            raise ActionError(400, f"{name} 必須是 {minimum} 到 {maximum} 的整數。")
        return int(value)

    def _until(
        self, call: Call, read: Callable[[], dict[str, Any]], settled: Callable[[dict[str, Any]], bool],
    ) -> dict[str, Any]:
        deadline = monotonic() + self._number(call, "wait", 0, 0, MAX_WAIT)
        value = read()
        while not settled(value) and (left := deadline - monotonic()) > 0:
            if self.closing.wait(min(left, _POLL_SECONDS)):
                break
            value = read()
        return value

    def _blocked_reason(self, card_id: str) -> str | None:
        runs = {run["run_id"]: run for run in self.store.runs_for_card(card_id)}
        return next(
            (_blocked_reason(row, runs) for row in reversed(self.store.history(card_id))
             if row["to_state"] == "blocked"),
            None,
        )

    @staticmethod
    def _summary(card: dict[str, Any]) -> dict[str, Any]:
        return {**{key: card.get(key) for key in (
            "id", "title", "state", "project", "role_id", "labels", "retry_count",
            "waiting_capacity", "capacity_reset_at", "dispatch_hold",
        )}, "title": _public_text(card.get("title"))}

    # ---------- handlers ----------

    def _status(self, call: Call) -> dict[str, Any]:
        blocked = self.store.recent_cards(state="blocked", limit=20)
        return {
            "dispatch_enabled": not self.store.is_stopped(),
            "review_enabled": self.store.review_enabled(),
            "counts": self.store.card_counts(),
            "running": api.active_runs(self.store),
            "blocked": [
                {**self._summary(card), "blocked_reason": self._blocked_reason(card["id"])} for card in blocked
            ],
            "projects": [project["id"] for project in self.actions.projects()],
            "roles": [
                {"id": role["id"], "title": role.get("title"), "capabilities": role.get("capabilities", [])}
                for role in api.roles(self.root, self.actions.config_path)
                if role.get("status") == "active" and role["id"] != "orchestrator"  # Takes messages, not cards.
            ],
            "capacity": api.capacity_summary(self.store.path.parent, root=self.root),
        }

    def _cards(self, call: Call) -> dict[str, Any]:
        state: State | None = next((item for item in api.STATES if item == call.query.get("state")), None)
        if "state" in call.query and state is None:
            raise ActionError(400, f"state 必須是 {'、'.join(api.STATES)}。")
        cards = self.store.recent_cards(
            state=state, project=call.query.get("project"),
            limit=self._number(call, "limit", 50, 1, MAX_CARDS),
        )
        return {"cards": [self._summary(card) for card in cards]}

    def _create_card(self, call: Call) -> object:
        return self.actions.handle("/cards", call.body, who=call.who)

    def _card(self, call: Call) -> dict[str, Any]:
        card_id = call.path["id"]

        def read() -> dict[str, Any]:
            card = self.store.get(card_id)
            if card is None:
                raise ActionError(404, "找不到這個任務。")
            return card

        card = self._until(call, read, lambda value: value["state"] in ("done", "blocked", "cancelled"))
        history = api.card_history(self.store, card_id)
        runs = history["runs"]
        by_id = {run["run_id"]: run for run in runs}
        reasons = {row["reason"]: _reason(row, by_id) for row in history["transitions"]}
        delivered = next((run for run in reversed(runs) if run["submission"]), None)
        waiting = card.get("dispatch_hold") == artifacts.QUOTA_HOLD
        result = None
        if delivered:
            result = _masked(delivered["submission"])
            for key in ("artifact_limit_error", "artifacts_unsaved"):
                result.pop(key, None)
            result.update(artifacts.result_paths(self.store, delivered, waiting=waiting), run_id=delivered["run_id"])
        blocked_reason = self._blocked_reason(card_id) if card["state"] == "blocked" else None
        return {
            **self._summary(card),
            **{key: card.get(key) for key in ("scope", "depends_on", "attachments")},
            **{key: _masked(card.get(key)) for key in ("description", "acceptance", "context")},
            "rejections": [reasons.get(item) or _public_text(item) for item in card.get("rejections", [])],
            "waiting_for": history["card"]["waiting_for"],
            "blocked_reason": artifacts.QUOTA_REASON if waiting else blocked_reason,
            "merged_sha": history["card"]["merged_sha"],
            "result": result,
            "history": [
                {**{key: row[key] for key in ("occurred_at", "from_state", "to_state")},
                 "reason": _reason(row, by_id)}
                for row in history["transitions"]
            ],
            "runs": [
                {key: run[key] for key in (
                    "run_id", "phase", "role_id", "provider", "model", "claimed_at", "recorded_at",
                    "exit_code", "error_kind", "cached_input_tokens", "uncached_input_tokens", "output_tokens",
                )}
                for run in runs
            ],
        }

    def _cancel(self, call: Call) -> object:
        return self.actions.handle(f"/cards/{call.path['id']}/cancel", call.body, who=call.who)

    def _unblock(self, call: Call) -> object:
        return self.actions.handle(f"/cards/{call.path['id']}/unblock", call.body, who=call.who)

    def _messages(self, call: Call) -> object:
        after, limit = self._number(call, "after", 0, 0, MAX_TURN), self._number(call, "limit", 50, 1, MAX_TURNS)
        history = self.chat.history(after, limit, self._number(call, "before", MAX_TURN, 1, MAX_TURN))
        messages = [
            {**row, "request": row.get("request") or f"c{row['reply_to'] or row['turn']}",
             "text": _public_text(row["text"]), "cards": self._chat_cards(row["cards"]),
             **({"error": _public_text(row["error"])} if row.get("error") else {})}
            for row in history["messages"]
        ]
        earlier = None
        if history["earlier"]:  # Like the paths in the reference, so it also holds behind a base path.
            earlier = "/messages?" + urlencode({"after": after, "before": messages[0]["turn"], "limit": limit})
        return {"busy": history["busy"], "earlier": earlier, "messages": messages}

    def _request(self, turn: int) -> str:
        return self.store.chat_request(turn) or f"c{turn}"

    @staticmethod
    def _chat_cards(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{**card, "title": _public_text(card["title"])} for card in cards]

    def _send_message(self, call: Call) -> object:
        body = dict(call.body)
        if "attachments" in body:
            if "attachment_ids" in body:
                raise ActionError(400, "attachments 與 attachment_ids 是同一個欄位，請只填 attachments。")
            body["attachment_ids"] = body.pop("attachments")
        sent = self.actions.handle("/chat", body, who=call.who)
        return sent | {"request": self._request(sent["turn"])}

    def _message(self, call: Call) -> dict[str, Any]:
        value = call.path["turn"]
        turn = int(value) if value.isascii() and value.isdecimal() and len(value) < 19 else -1

        def read() -> dict[str, Any]:
            row = self.chat.turn(turn)
            if row is None:
                raise ActionError(404, "找不到這則訊息。")
            return row

        row = self._until(call, read, lambda current: current["status"] != "running")
        return {
            "turn": turn, "request": self._request(turn), "status": row["status"], "reply": _public_text(row["reply"]),
            "error": _public_text(row["error"]),
            "cards": self._chat_cards(self.store.chat_cards(row["run_id"])),
        }

    def _stop_message(self, call: Call) -> object:
        return self.actions.handle("/chat/stop", {}, who=call.who)

    def _attachments(self, call: Call) -> dict[str, Any]:
        return attachment_list(self.store)

    def _attachment(self, call: Call) -> Download:
        found = attachments.attachment_file(self.store, call.path["id"])
        if found is None:
            raise ActionError(404, "找不到這個附件。")
        meta, target = found
        return Download(target, meta["name"], meta["mime"], call.query.get("inline") == "1")

    def _artifact(self, call: Call) -> Download:
        target = requests.artifact_file(self.store, call.path["run_id"], call.path["path"])
        if target is None:
            raise ActionError(404, "找不到這個產出檔案。")
        return Download(target, target.name, inline=call.query.get("inline") == "1")

    def _artifacts(self, call: Call) -> dict[str, Any]:
        return artifacts.listing(
            self.store, SettingsStore.for_config(self.actions.config_path), card=call.query.get("card"),
        )

    def _artifacts_zip(self, call: Call) -> ArtifactZip:
        card_id = call.path["id"]
        if not (files := artifacts.latest_files(self.store, card_id)):
            raise ActionError(404, "找不到這張任務的成果檔案。")
        return ArtifactZip(f"{card_id}.zip", files)

    def _projects(self, call: Call) -> dict[str, Any]:
        return {"projects": self.actions.projects()}

    def _add_project(self, call: Call) -> object:
        return self.actions.handle("/projects", call.body, who=call.who)

    def _dispatch(self, call: Call) -> object:
        return self.actions.handle("/dispatch", call.body, who=call.who)
