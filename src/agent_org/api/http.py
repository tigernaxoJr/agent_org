"""Loopback JSON views for the web UI."""

import json
import math
import re
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID

from agent_org import api
from agent_org.board import Board

_IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,99}")
_SECRET = re.compile(
    r"(?i)(?:sk-|ghp_|github_pat_|xox[baprs]-|ya29\.|eyJ[A-Za-z0-9]{12}|AKIA[A-Z0-9]{16})"
)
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
            "waiting_capacity capacity_reset_at dispatch_hold lease_expires_at",
        ),
        "rejection_count": len(row.get("rejections", [])),
        "has_lesson": bool(row.get("lesson")),
    }


def _run(row: dict[str, Any]) -> dict[str, Any]:
    return {
        **_fields(
            row,
            "run_id card_id role_id role_version claimed_at recorded_at profile provider model model_tier "
            "cli_version exit_code resumed forked cached_input_tokens uncached_input_tokens output_tokens "
            "error_kind exploration_usage modification_usage",
        ),
        "submitted": row["submission"] is not None,
        "retrieval_count": len(row["retrieval"]),
    }


def _since(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        stamp = datetime.fromisoformat(value)
        seconds = (stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)).timestamp()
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
                "card_id run_id state role_id provider profile model elapsed_seconds",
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
        return 200, {
            "card": _card(history["card"]),
            "transitions": [
                {
                    **_fields(row, "id card_id run_id from_state to_state occurred_at"),
                    "has_reason": bool(row["reason"]),
                    "has_lesson": bool(row["lesson"]),
                }
                for row in history["transitions"]
            ],
            "runs": [_run(row) for row in history["runs"]],
        }
    if url.path == "/providers":
        data = api.providers(store.path.parent, root=root)
        return 200, {
            "profiles": [
                _fields(
                    row,
                    "provider profile auth_status login_expires_at checked_at tiers",
                )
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
            _fields(row, "id version status model_tier preferred_cli")
            for row in api.roles(root)
        ]
    if url.path == "/usage":
        args = parse_qs(url.query, keep_blank_values=True, max_num_fields=8)
        group = args.get("group_by", ["date"])[0]
        since = _since(args.get("since", ["0"])[0])
        rows = api.usage(store, cast(api.UsageGroup, group), since)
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
