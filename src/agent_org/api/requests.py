"""One request of the person and every card that came out of it.

The status is derived from the cards, so it cannot disagree with the board.
"""

import json
import re
import subprocess
from collections import Counter
from collections.abc import Collection, Mapping
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any, cast

from agent_org.api.http import _card, _person_note, _public_text, _rejection_reason
from agent_org.board import Board
from agent_org.config import Project
from agent_org.runner.worktree import git

REQUEST_ID = re.compile(r"c[1-9][0-9]{0,17}|t[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
STATUSES = ("needs_you", "running", "to_review", "accepted", "cancelled")
_ASKS = ("human_action", "role_request")  # Never dispatched: only a person can finish them.
_CLOSED_LIMIT = 50
_FILE_LIMIT = 200
_CONTEXT_LIMIT = 6000
_NOTHING: Mapping[str, bool] = {}
_PASSED = {"pass", "passed", "ok", "done", "success", "true"}
_FAILED = {"fail", "failed", "error", "false"}


def _question(text: str | None) -> bool:
    """Whether a reply ends by asking something, judged by its last lines."""
    # ponytail: a question mark is only a hint; the person can dismiss the reply.
    lines = (text or "").strip().splitlines()[-3:]
    return any("？" in line or line.rstrip(" *_`」』）)\"'").endswith("?") for line in lines)


def _open_reply(turn: dict[str, Any] | None, opened: set[str], seen: float) -> dict[str, Any] | None:
    """What the orchestrator's last answer still needs from the person, if anything."""
    if turn is None or turn["at"] <= seen:
        return None
    if turn["status"] == "error":
        return {"turn": turn["turn"], "failed": True, "text": turn["error"]}
    if turn["status"] == "ok" and turn["run_id"] not in opened and _question(turn["reply"]):
        return {"turn": turn["turn"], "failed": False, "text": turn["reply"]}
    return None


def _group(store: Board, ids: Collection[str] = (), awaiting: Mapping[str, bool] = _NOTHING) -> list[dict[str, Any]]:
    """Every request with its raw rows, newest first.

    A message without cards counts while it is answered or asks the person something, or when
    it is in `awaiting`: another message goes on with it (False), or does once a person has
    approved a new role (True).
    """
    data = store.request_data([int(name[1:]) for name in {*ids, *awaiting} if name.startswith("c")])
    states = {card["id"]: card["state"] for card in data["cards"]}
    turns = {row["run_id"]: row for row in data["turns"]}
    groups: dict[str, dict[str, Any]] = {}
    owner: dict[str, str] = {}
    for link in data["links"]:
        turn = turns.get(link["run_id"])
        if turn is not None:
            owner.setdefault(link["card_id"], turn["request_id"] or f"c{turn['turn']}")
    cutoff = data["accepted"].get("", 0)
    for card in data["cards"]:
        card["waiting_for"] = [
            name for name in json.loads(card["depends_on"] or "[]")
            if card["state"] == "queued" and states.get(name, "done") not in ("done", "cancelled")
        ]
        first = card["id"]
        while first not in owner and first in data["parents"]:  # A parent is always older.
            first = data["parents"][first]
        key = owner.get(first, f"t{first}")
        groups.setdefault(key, {"id": key, "cards": [], "turns": []})["cards"].append(card)
    opened = {link["run_id"] for link in data["links"]}
    for row in data["turns"]:
        key = row["request_id"] or f"c{row['turn']}"
        groups.setdefault(key, {"id": key, "cards": [], "turns": []})["turns"].append(row)
    for group in groups.values():
        cards = group["cards"]
        root = next((row for row in group["turns"] if f"c{row['turn']}" == group["id"]), None)
        text = root["text"] if root else cards[0]["title"] if cards else group["turns"][0]["text"]
        group["text"] = text
        group["title"] = next((line.strip() for line in text.splitlines() if line.strip()), text).rstrip("。.")
        group["at"] = root["at"] if root else cards[0]["created_at"] if cards else group["turns"][0]["at"]
        group["accepted_at"] = accepted = data["accepted"].get(group["id"])
        # What was cancelled is neither done nor missing, unless nothing else is left.
        kept = [card for card in cards if card["state"] != "cancelled"]
        done = [card for card in kept if card["state"] == "done"]
        finished = max((card["finished_at"] or 0 for card in done or cards), default=0) or None
        group["finished_at"] = finished if len(done) == len(kept) else None
        busy = any(row["status"] == "running" for row in group["turns"])
        group["reply"] = None if busy else _open_reply(
            group["turns"][-1] if group["turns"] else None, opened, accepted or cutoff,
        )
        group["done"], group["total"] = len(done), len(kept)
        group["updated_at"] = max(
            [card["updated_at"] or 0 for card in cards] + [row["at"] for row in group["turns"]]
        )
        if group["reply"] or any(needs_person(card) for card in cards):
            group["status"] = "needs_you"
        elif len(done) < len(kept) or busy or (group["id"] in awaiting and not cards):
            group["status"] = "running"
            group["awaits_role"] = awaiting.get(group["id"], False) and not cards and not busy
        elif cards and not done:
            group["status"] = "cancelled"
        elif (finished or 0) > (accepted or cutoff):
            group["status"] = "to_review"
        else:
            group["status"] = "accepted"
    return sorted(groups.values(), key=lambda group: group["updated_at"], reverse=True)


def needs_person(card: dict[str, Any]) -> bool:
    return card["state"] == "blocked" or (
        card["state"] == "queued" and card["kind"] in _ASKS and not card["waiting_for"]
    )


def _view(group: dict[str, Any]) -> dict[str, Any]:
    cards = []
    for row in group["cards"]:
        card = _card(row)
        blocked = row["state"] == "blocked"
        reason = row["blocked_reason"] if blocked else None
        if reason and row["blocked_from"] == "in_review":
            reason = _rejection_reason(reason, row)
        cards.append({
            key: card[key] for key in (
                "id", "title", "state", "kind", "role_id", "project", "waiting_capacity",
                "dispatch_hold", "retry_count", "waiting_for", "can_accept",
            )
        } | {
            "updated_at": row["updated_at"],
            "blocked_reason": _public_text(reason, 500),
            # A person can only act on such a card after reading what it asks for.
            **({"description": _public_text(row["description"], 2000)}
               if row["kind"] in _ASKS else {}),
        })
    return {
        **{key: group[key] for key in (
            "id", "at", "status", "updated_at", "finished_at", "accepted_at", "done", "total",
        )},
        "title": _public_text(group["title"], 120),
        "text": _public_text(group["text"], 2000),
        "reply": {**group["reply"], "text": _public_text(group["reply"]["text"], 1500)} if group["reply"] else None,
        "origin": "chat" if group["id"].startswith("c") else "card",
        **({"awaits_role": True} if group.get("awaits_role") else {}),
        "projects": sorted({card["project"] for card in cards if card["project"]}),
        "cards": cards,
    }


def listing(store: Board, *, everything: bool = False, awaiting: Mapping[str, bool] = _NOTHING) -> dict[str, Any]:
    kept = []
    counts = Counter[str]()
    for group in _group(store, awaiting=awaiting):
        if not group["cards"] and group["status"] == "accepted":
            continue  # Only talk: nothing was made and nothing is open.
        counts[group["status"]] += 1
        closed = group["status"] in ("accepted", "cancelled")
        if everything or not closed or counts[group["status"]] <= _CLOSED_LIMIT:
            kept.append(_view(group))
    return {"requests": kept, "counts": {status: counts[status] for status in STATUSES}}


def find(store: Board, request_id: str, awaiting: Mapping[str, bool] = _NOTHING) -> dict[str, Any] | None:
    return next((group for group in _group(store, [request_id], awaiting) if group["id"] == request_id), None)


def of_card(store: Board, card_id: str) -> str | None:
    """The request that a card belongs to."""
    return next((
        cast(str, group["id"]) for group in _group(store)
        if any(card["id"] == card_id for card in group["cards"])
    ), None)


def titles(store: Board) -> dict[str, str | None]:
    return {group["id"]: _public_text(group["title"], 120) for group in _group(store)}


def detail(
    store: Board, request_id: str, projects: dict[str, Project], awaiting: Mapping[str, bool] = _NOTHING,
) -> dict[str, Any] | None:
    group = find(store, request_id, awaiting)
    if group is None:
        return None
    value = _view(group)
    for card, row in zip(value["cards"], group["cards"], strict=True):
        full = store.get(row["id"]) or {}
        runs = store.runs_for_card(row["id"])
        card["description"] = _public_text(full.get("description"), 2000)
        card["acceptance"] = [_public_text(item) for item in full.get("acceptance", [])]
        # What the person already said about this card, so nobody has to remember it.
        card["answers"] = [
            {"at": row["occurred_at"], "text": note}
            for row in store.history(row["id"]) if (note := _person_note(row))
        ]
        card["merged_sha"] = next((run["merged_sha"] for run in reversed(runs) if run["merged_sha"]), None)
        card["result"] = _result(store, full | {"can_accept": card["can_accept"]}, runs,
                                 projects.get(full.get("project", "")))
        # Cards of an older version did not record it, but their changes were found on this branch.
        found = card["result"] and card["result"]["files"]
        card["branch"] = full.get("branch") or (f"org/{row['id']}" if found else None)
    messages = store.request_messages([turn["run_id"] for turn in group["turns"]])
    from agent_org import attachments as att

    def msg_attachments(ids: object) -> list[dict[str, Any]]:
        if not isinstance(ids, list):
            return []
        items = []
        for aid in ids:
            if isinstance(aid, str) and (meta := att.get_attachment(store, aid)):
                items.append({key: meta[key] for key in ("id", "name", "mime", "size")})
        return items

    return {
        **value,
        "text": _public_text(group["text"]),
        "messages": [
            {
                "turn": row["turn"], "role": row["role"], "text": _public_text(row["text"]),
                "at": row["at"], "status": row["status"] or "ok",
                **({"author": row["author"]} if row["author"] else {}),
                **({"error": _public_text(row["error"], 500)} if row["error"] else {}),
                **({"attachments": items} if (items := msg_attachments(row.get("attachments"))) else {}),
            }
            for row in messages
        ],
    }


def _status(value: object) -> str:
    text = str(value).strip().lower()
    return "passed" if text in _PASSED else "failed" if text in _FAILED else "unknown"


def _text(value: object, limit: int) -> str | None:
    return _public_text(value, limit) if isinstance(value, str) and value.strip() else None


def _rows(value: object) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)][:50] if isinstance(value, list) else []


def _criteria(rows: list[dict[str, Any]], acceptance: list[str]) -> list[dict[str, Any]]:
    """Match what the executor said to the card's criteria: by text, or by order if complete."""
    places = {" ".join(text.split()): index for index, text in enumerate(acceptance, 1)}
    ordered = len(rows) == len(acceptance)
    result = []
    for position, row in enumerate(rows, 1):
        item = row.get("item") or row.get("criterion") or ""
        index = places.get(" ".join(str(item).split())) or (position if ordered else None)
        if index is not None:
            result.append({
                "index": index,
                "status": _status(row.get("result", row.get("status"))),
                "evidence": _text(row.get("evidence") or row.get("reason"), 1000),
            })
    return result


def _artifact(value: object) -> str | None:
    if not isinstance(value, str) or "\\" in value or ":" in value or "\0" in value:
        return None
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or _public_text(value) != value:
        return None
    return value[:300]


def artifact_file(store: Board, run_id: str, value: str) -> Path | None:
    """Resolve a submitted artifact inside the run's kept artifacts directory."""
    if not _RUN_ID.fullmatch(run_id):
        return None
    relative = _artifact(value)
    if relative is None:
        return None
    parts = PurePosixPath(relative).parts
    if not parts or any(part.casefold() == ".git" for part in parts):
        return None
    run = store.get_run(run_id)
    if run is None:
        return None
    allowed = (run.get("submission") or {}).get("artifacts") or []
    if relative not in allowed:
        return None
    root = (store.path.parent / "runs" / run_id / "artifacts").resolve()
    try:
        target = (root / PurePosixPath(relative)).resolve(strict=True)
    except OSError:
        return None
    if not target.is_relative_to(root) or not target.is_file():
        return None
    return target


def _result(
    store: Board, card: dict[str, Any], runs: list[dict[str, Any]], project: Project | None,
) -> dict[str, Any] | None:
    run = next((run for run in reversed(runs) if run["submission"]), None)
    if run is None:
        return None
    submission = run["submission"]
    review = next((
        row["review_result"] for row in reversed(runs)
        if row["review_of"] == run["run_id"] and row["review_result"]
    ), None)
    files = _files(store, card, run, project)
    checks: list[dict[str, Any]] = []
    if card.get("state") == "done" and project is not None and run.get("artifact_path"):
        run_dir = Path(run["artifact_path"])
        for kind in ("test", "lint"):
            cmd = getattr(project, kind, "")
            if cmd and (run_dir / f"{kind}.log").is_file():
                checks.append({"name": _text(cmd, 300) or kind, "status": "passed", "verified": True,
                               "evidence": "交回成果後由系統重新執行"})
    verified = {check["name"] for check in checks}
    checks += [
        {"name": name, "status": _status(row.get("result", row.get("status"))), "verified": False,
         "evidence": _text(row.get("evidence") or row.get("detail"), 1000)}
        for row in _rows(submission.get("checks"))
        if (name := _text(row.get("cmd") or row.get("name"), 300) or "檢查") not in verified
    ]
    return {
        "run_id": run["run_id"],
        "outcome": submission.get("outcome"),
        "summary": _text(submission.get("summary"), 4000),
        "checks": checks,
        "criteria": _criteria(_rows(submission.get("criteria")), card.get("acceptance", [])),
        "artifacts": [
            path for value in (submission.get("artifacts") or [])[:50]
            if (path := _artifact(value)) is not None
        ],
        "blocked_reason": _text(submission.get("blocked_reason"), 500),
        "review": {
            "status": _status(review.get("status")), "reason": _text(review.get("reason"), 1000),
        } if review else None,
        "files": files[:_FILE_LIMIT] if files is not None else None,
        "files_truncated": files is not None and len(files) > _FILE_LIMIT,
    }


def _files(
    store: Board, card: dict[str, Any], run: dict[str, Any], project: Project | None,
) -> list[dict[str, Any]] | None:
    if project is None or run["read_only"]:
        return None
    if card.get("state") not in ("done", "in_review") and not card.get("can_accept"):
        return None
    try:
        if run["merged_sha"]:
            # Results merged before the base was recorded cannot be told apart from others.
            base = store.delivery_base(run["run_id"])
            return _changes(project.repo, base, run["merged_sha"]) if base else None
        branch = f"refs/heads/{card.get('branch') or 'org/' + card['id']}"
        head = git(project.repo, "rev-parse", "--verify", "--quiet", branch, timeout=5).stdout.strip()
        base = git(
            project.repo, "merge-base", f"refs/heads/{project.default_branch}", head, timeout=5,
        ).stdout.strip()
        return _changes(project.repo, base, head) if base != head else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


@lru_cache(maxsize=256)
def _changes(repo: Path, base: str, head: str) -> list[dict[str, Any]]:
    """Files between two commits. Both are fixed, so the answer never changes."""
    options = ("diff", "--no-ext-diff", "--no-textconv", "--no-renames", "-z")
    kinds = git(repo, *options, "--name-status", base, head, "--", timeout=5).stdout.split("\0")
    names = {"A": "added", "D": "deleted"}
    status = {path: names.get(kind, "modified") for kind, path in zip(kinds[::2], kinds[1::2], strict=False)}
    files = []
    for line in git(repo, *options, "--numstat", base, head, "--", timeout=5).stdout.split("\0"):
        if line.count("\t") < 2:
            continue
        added, deleted, path = line.split("\t", 2)
        files.append({
            "path": _public_text(path, 300),
            "status": status.get(path, "modified"),
            # Git prints "-" for binary files.
            "added": int(added) if added.isdigit() else None,
            "deleted": int(deleted) if deleted.isdigit() else None,
        })
    return files


def prompt_context(store: Board, request_id: str) -> str:
    """What the orchestrator needs to know when a person follows up on a request."""
    value = detail(store, request_id, {})
    if value is None:
        return ""
    lines = [f"原始需求：{(value['text'] or '')[:1500]}", "任務："]
    for card in value["cards"]:
        lines.append(f"- {card['id']}（{card['state']}）{card['title']}")
        if card["blocked_reason"]:
            lines.append(f"  停下來的原因：{card['blocked_reason']}")
        if card["result"] and card["result"]["summary"]:
            lines.append(f"  成果摘要：{card['result']['summary'][:800]}")
    return "\n".join(lines)[:_CONTEXT_LIMIT]
