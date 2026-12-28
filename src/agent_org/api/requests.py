"""One request of the person and every card that came out of it.

The status is derived from the cards, so it cannot disagree with the board.
"""

import json
import re
import subprocess
from collections import Counter
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

from agent_org.api.http import _card, _public_text, _rejection_reason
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
_PASSED = {"pass", "passed", "ok", "done", "success", "true"}
_FAILED = {"fail", "failed", "error", "false"}


def _group(store: Board) -> list[dict[str, Any]]:
    """Every request with its raw rows, newest first."""
    data = store.request_data()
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
    for turn in data["turns"]:
        if group := groups.get(turn["request_id"] or f"c{turn['turn']}"):
            group["turns"].append(turn)
    for group in groups.values():
        cards = group["cards"]
        root = next((turn for turn in group["turns"] if f"c{turn['turn']}" == group["id"]), None)
        text = root["text"] if root else cards[0]["title"]
        group["text"] = text
        group["title"] = next((line.strip() for line in text.splitlines() if line.strip()), text).rstrip("。.")
        group["at"] = root["at"] if root else cards[0]["created_at"]
        group["accepted_at"] = accepted = data["accepted"].get(group["id"])
        # What was cancelled is neither done nor missing, unless nothing else is left.
        kept = [card for card in cards if card["state"] != "cancelled"]
        done = [card for card in kept if card["state"] == "done"]
        finished = max((card["finished_at"] or 0 for card in done or cards), default=0) or None
        group["finished_at"] = finished if len(done) == len(kept) else None
        group["done"], group["total"] = len(done), len(kept)
        group["updated_at"] = max(
            [card["updated_at"] or 0 for card in cards] + [turn["at"] for turn in group["turns"]]
        )
        if any(needs_person(card) for card in cards):
            group["status"] = "needs_you"
        elif len(done) < len(kept) or any(turn["status"] == "running" for turn in group["turns"]):
            group["status"] = "running"
        elif not done:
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
        "origin": "chat" if group["id"].startswith("c") else "card",
        "projects": sorted({card["project"] for card in cards if card["project"]}),
        "cards": cards,
    }


def listing(store: Board, *, everything: bool = False) -> dict[str, Any]:
    kept = []
    counts = Counter[str]()
    for group in _group(store):
        counts[group["status"]] += 1
        closed = group["status"] in ("accepted", "cancelled")
        if everything or not closed or counts[group["status"]] <= _CLOSED_LIMIT:
            kept.append(_view(group))
    return {"requests": kept, "counts": {status: counts[status] for status in STATUSES}}


def find(store: Board, request_id: str) -> dict[str, Any] | None:
    return next((group for group in _group(store) if group["id"] == request_id), None)


def detail(store: Board, request_id: str, projects: dict[str, Project]) -> dict[str, Any] | None:
    group = find(store, request_id)
    if group is None:
        return None
    value = _view(group)
    for card, row in zip(value["cards"], group["cards"], strict=True):
        full = store.get(row["id"]) or {}
        runs = store.runs_for_card(row["id"])
        card["description"] = _public_text(full.get("description"), 2000)
        card["acceptance"] = [_public_text(item) for item in full.get("acceptance", [])]
        card["merged_sha"] = next((run["merged_sha"] for run in reversed(runs) if run["merged_sha"]), None)
        card["result"] = _result(store, full | {"can_accept": card["can_accept"]}, runs,
                                 projects.get(full.get("project", "")))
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
