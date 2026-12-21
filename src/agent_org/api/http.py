"""Loopback JSON views for the web UI."""

import json
import math
import re
from datetime import UTC, datetime, tzinfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent_org import api
from agent_org.board import Board

_IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,99}")
_SECRET = re.compile(
    r"(?i)(?:sk-|ghp_|github_pat_|xox[baprs]-|ya29\.|eyJ[A-Za-z0-9]{12}|AKIA[A-Z0-9]{16})"
)
_PRIVATE_TEXT = re.compile(
    r"[\w.+-]+@[\w.-]+\.[\w-]+"
    r"|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"
    r"|(?:sk-|ghp_|github_pat_|xox[baprs]-|ya29\.|eyJ[A-Za-z0-9]{12}|AKIA)[\w.-]+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|\bBearer[ \t]+\S+"
    r"|\b(?:org(?:anization)?(?:[ _-]name)?|session[ _-]?id|config(?:uration)?[ _-]?(?:dir(?:ectory)?|path)"
    r"|api[ _-]?key|password|(?:access[ _-]?)?token)\s*[:=]\s*[^\r\n]+"
    r"|(?:\b[A-Z]:[/\\]|(?<![\w/])/(?:home|Users|var|etc|tmp|opt)/)[^\s\"'<>]+",
    re.IGNORECASE,
)
_CHECK_FAILURE = re.compile(r"^(test|lint|check-\d+-\d+) failed \(exit (-?\d+)\):.*$")
_CHECK_ERROR = re.compile(r"^(test|lint|check-\d+-\d+): ")
_ENUMS = {
    "kind",
    "state",
    "outcome",
    "dispatch_hold",
    "from_state",
    "to_state",
    "provider",
    "model_tier",
    "error_kind",
    "status",
    "auth_status",
    "capability",
    "source",
}


def _fields(row: dict[str, Any], keys: str) -> dict[str, Any]:
    projected = {}
    for key in keys.split():
        value = row.get(key)
        if isinstance(value, str):
            if key == "run_id":
                try:
                    UUID(value)
                except ValueError:
                    value = None
            elif (
                not _IDENTIFIER.fullmatch(value)
                or _SECRET.search(value)
                or (key not in _ENUMS and len(value) > 64)
            ):
                value = None
        projected[key] = value
    return projected


def _card(row: dict[str, Any]) -> dict[str, Any]:
    return {
        **_fields(
            row,
            "id kind project role_id state run_id outcome model_tier retry_count "
            "waiting_capacity capacity_reset_at dispatch_hold lease_expires_at review_skipped",
        ),
        "title": _public_text(row.get("title"), 120),
        "rejection_count": len(row.get("rejections", [])),
        "has_lesson": bool(row.get("lesson")),
    }


def _run(row: dict[str, Any]) -> dict[str, Any]:
    return {
        **_fields(
            row,
            "run_id card_id role_id role_version claimed_at recorded_at profile provider model model_tier effort "
            "cli_version exit_code resumed forked cached_input_tokens uncached_input_tokens output_tokens "
            "error_kind exploration_usage modification_usage phase merged_sha "
            "explore_tokens modify_tokens first_edit_at phase_split_method",
        ),
        "submitted": row["submission"] is not None,
        "retrieval_count": len(row["retrieval"]),
    }


def _public_text(value: str | None, limit: int | None = None) -> str | None:
    if value is None:
        return None
    return _PRIVATE_TEXT.sub("[redacted]", value)[:limit]


def _rejection_reason(reason: str, run: dict[str, Any]) -> str | None:
    if run.get("exit_code") not in (None, 0) or run.get("error_kind"):
        return "Executor failed before automatic checks."
    summary = []
    for line in reason.splitlines():
        if match := _CHECK_FAILURE.fullmatch(line):
            summary.append(f"{match[1]} failed (exit {match[2]})")
        elif match := _CHECK_ERROR.match(line):
            summary.append(f"{match[1]} could not complete")
        elif line.lower().startswith(("fatal:", "error:")):
            summary.append("Repository verification failed.")
        else:
            summary.append(line)
    return _public_text("\n".join(summary), 500)


def _since(value: str, tz: tzinfo | None) -> float:
    try:
        seconds = float(value)
    except ValueError:
        stamp = datetime.fromisoformat(value)
        seconds = (stamp if stamp.tzinfo else stamp.replace(tzinfo=tz)).timestamp()
    if not math.isfinite(seconds):
        raise ValueError("since must be finite")
    return seconds


def _response(store: Board, root: Path, request: str) -> tuple[int, object]:
    url = urlsplit(request)
    if url.path == "/board":
        board = api.board(store)
        board["cards"] = {
            state: [_card(row) for row in rows]
            for state, rows in board["cards"].items()
        }
        board["active_runs"] = [
            _fields(
                row,
                "card_id run_id state role_id provider profile model elapsed_seconds phase",
            )
            for row in board["active_runs"]
        ]
        return 200, board
    if url.path.startswith("/card_history/"):
        history = api.card_history(
            store, unquote(url.path.removeprefix("/card_history/"))
        )
        if history["card"] is None:
            return 404, {"error": "card not found"}
        card = history["card"]
        runs = {row["run_id"]: row for row in history["runs"]}
        rejections = [
            {
                **_fields(row, "run_id occurred_at"),
                "reason": _rejection_reason(row["reason"], runs.get(row["run_id"], {})),
            }
            for row in history["transitions"]
            if row["from_state"] == "in_review" and row["reason"] and row["lesson"]
        ]
        return 200, {
            "card": {
                **_card(card),
                "merged_sha": card["merged_sha"],
                "description": _public_text(card.get("description"), 2000),
                "acceptance": [
                    _public_text(item) for item in card.get("acceptance", [])
                ],
            },
            "rejections": rejections,
            "transitions": [
                {
                    **_fields(row, "id card_id run_id from_state to_state occurred_at merged_sha"),
                    "has_reason": bool(row["reason"]),
                    "has_lesson": bool(row["lesson"]),
                    # Only a person unblocks a card; that reason is their own note.
                    "note": _public_text(row["reason"], 500)
                    if row["from_state"] == "blocked" and row["to_state"] == "queued"
                    else None,
                }
                for row in history["transitions"]
            ],
            "runs": [_run(row) for row in history["runs"]],
        }
    if url.path == "/providers":
        data = api.providers(store.path.parent, root=root)
        observed = {
            provider: [
                public
                for model in models
                if (public := _fields({"model": model}, "model")["model"]) is not None
            ]
            for provider, models in store.observed_models().items()
            if _fields({"provider": provider}, "provider")["provider"] is not None
        }
        return 200, {
            "available_models": observed,
            "profiles": [
                {
                    **_fields(
                        row,
                        "provider profile auth_status login_expires_at checked_at tiers",
                    ),
                    "tier_models": _fields(row["tier_models"], " ".join(row["tiers"])),
                }
                for row in data["profiles"]
            ],
            "buckets": [
                _fields(
                    row,
                    "provider profile bucket remaining resets_at state source observed_at",
                )
                for row in data["buckets"]
            ],
            "adapters": [
                _fields(
                    row,
                    "provider capability state cli_version verified_with checked_at",
                )
                for row in data["adapters"]
            ],
        }
    if url.path == "/roles":
        return 200, [
            {
                **_fields(row, "id version status model_tier preferred_cli"),
                **{key: row[key] for key in ("routing", "resolved", "supports_effort") if key in row},
            }
            for row in api.role_routing(root)
        ]
    if url.path == "/roles/defaults":
        return 200, api.role_defaults(root)
    if url.path == "/roles/models":
        args = parse_qs(url.query, max_num_fields=4)
        return 200, api.model_options(
            root, store.observed_models(), refresh=args.get("refresh", ["0"])[0] == "1",
        )
    if url.path == "/usage":
        args = parse_qs(url.query, keep_blank_values=True, max_num_fields=8)
        group = args.get("group_by", ["date"])[0]
        zone = args.get("tz", [None])[0] if group in ("date", "phase") else None
        try:
            tz = ZoneInfo(zone) if zone is not None else None
        except ZoneInfoNotFoundError as error:
            raise ValueError("Unknown IANA time zone") from error
        since = _since(args.get("since", ["0"])[0], tz if group in ("date", "phase") else UTC)
        rows = api.usage(store, cast(api.UsageGroup, group), since, tz=tz)
        return 200, {
            "group_by": group,
            "since": since,
            "rows": [
                _fields(
                    row,
                    "group runs measured_runs cache_hit_rate "
                    + " ".join(api.TOKEN_FIELDS),
                )
                for row in rows
            ],
        }
    return 404, {"error": "endpoint not found"}


def server(store: Board, root: Path, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            host = self.headers.get("Host", "").lower()
            port = cast(ThreadingHTTPServer, self.server).server_port
            if host not in {
                "localhost",
                "127.0.0.1",
                f"localhost:{port}",
                f"127.0.0.1:{port}",
            }:
                self._reply(403, {"error": "invalid host"})
                return
            try:
                status, value = _response(store, root, self.path)
            except (OverflowError, ValueError):
                status, value = 400, {"error": "invalid request"}
            self._reply(status, value)

        def _reply(self, status: int, value: object) -> None:
            data = json.dumps(value, ensure_ascii=False, allow_nan=False).encode(
                "utf-8"
            )
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
