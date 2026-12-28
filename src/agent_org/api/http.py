"""Loopback JSON views for the web UI."""

import json
import logging
import math
import os
import re
from datetime import UTC, datetime, tzinfo
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent_org import api
from agent_org.adapters.registry import AdapterRegistry, default_registry
from agent_org.board import Board

LOG = logging.getLogger(__name__)
_IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,99}")
_SECRET = re.compile(
    r"(?i)(?:sk-|ghp_|github_pat_|xox[baprs]-|ya29\.|eyJ[A-Za-z0-9]{12}|AKIA[A-Z0-9]{16})"
)
# lib/public-text.js follows the same rules for streamed text. test_ui.py compares the two.
_PRIVATE_TEXT = re.compile(
    r"[\w.+-]+@[\w.-]+\.[\w-]+"
    r"|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"
    r"|(?:sk-|ghp_|github_pat_|xox[baprs]-|ya29\.|eyJ[A-Za-z0-9]{12}|AKIA)[\w.-]+"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|\bBearer[ \t]+\S+"
    r"|(?:\b(?:org(?:anization)?(?:[ _-]name)?|session[ _-]?id|config(?:uration)?[ _-]?(?:dir(?:ectory)?|path))"
    r"|組織名稱|工作階段識別碼)\s*[:：=][^\r\n]*"
    # 「忘記密碼：可以重設」 is a sentence. Only something that could be a secret is hidden.
    r"|(?P<label>(?:api[ _-]?key|password|token|憑證|密碼|權杖)[\"']?\s*[:：=]\s*)[!-~]{3}[^\r\n]*"
    # A folder name may contain spaces when a separator follows it.
    # Chinese punctuation ends a path, because no space follows it.
    r"|(?:\b[A-Z]:|(?<![\w\\])\\{2}[\w.$-]+)\\+(?:[^\\/:*?\"<>|\r\n]+\\+)*[^\s\"'<>，。；：、）」]*"
    r"|(?:\b[A-Z]:/|(?<![\w/])/(?=(?:home|Users|var|etc|tmp|opt|srv|root|mnt|media|Volumes)/))"
    r"(?:(?:home|Users)/[^\s/\"'<>]+(?: [^\s/\"'<>]+){0,2}/[^\s\"'<>，。；：、）」]*|[^\s\"'<>，。；：、）」]+)"
    r"|\bfile://[^\s\"'<>，。；：、）」]*",
    # ASCII: a path or an address may follow a Chinese word without a space.
    re.IGNORECASE | re.ASCII,
)
_LOCAL_LINK = re.compile(
    r"!?\[([^[\]\n]*)\]\((?:file:|[a-z]:[\\/]|\\\\|[/~])[^()\s]*\)",
    re.IGNORECASE,
)
_CHECK_FAILURE = re.compile(r"^(setup|test|lint|check-\d+-\d+) failed \(exit (-?\d+)\):.*$")
_CHECK_ERROR = re.compile(r"^(setup|test|lint|check-\d+-\d+): ")
_CHECK_LABELS = {"setup": "環境準備", "test": "測試", "lint": "程式碼檢查"}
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
        "rejection_count": row.get("rejection_count", len(row.get("rejections", []))),
        "has_lesson": row.get("has_lesson", bool(row.get("lesson"))),
        "waiting_for": row.get("waiting_for", []),
        "can_accept": bool(row.get("can_accept")),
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
    cleaned = _LOCAL_LINK.sub(r"\1", value)
    return _PRIVATE_TEXT.sub(lambda match: f"{match['label'] or ''}[redacted]", cleaned)[:limit]


_SAFE_FAILURE_PREFIXES = (
    "執行失敗：",
    "這個 repo ",
    ".org-",
    "執行結束後，Runner ",
    "改到任務範圍以外的檔案",
)


def _rejection_reason(reason: str, run: dict[str, Any]) -> str | None:
    if run.get("exit_code") not in (None, 0) or run.get("error_kind"):
        first = (reason or "").strip().splitlines()[0] if reason else ""
        if first.startswith(_SAFE_FAILURE_PREFIXES):
            return _public_text(reason, 500)
        return "執行失敗，沒有進入自動檢查。"
    summary = []
    for line in reason.splitlines():
        if match := _CHECK_FAILURE.fullmatch(line):
            label = _CHECK_LABELS.get(match[1], "自訂檢查")
            summary.append(f"{label}沒有通過（錯誤代碼 {match[2]}）")
        elif match := _CHECK_ERROR.match(line):
            label = _CHECK_LABELS.get(match[1], "自訂檢查")
            summary.append(f"{label}未完成。")
        elif line.lower().startswith(("fatal:", "error:")):
            summary.append("無法檢查專案的版本紀錄。")
        else:
            summary.append(line)
    return _public_text("\n".join(summary), 500)


def _blocked_reason(row: dict[str, Any], runs: dict[str, dict[str, Any]]) -> str | None:
    if row["to_state"] != "blocked" or not row["reason"]:
        return None
    if row["from_state"] == "in_review":  # One rejection too many.
        return _rejection_reason(row["reason"], runs.get(row["run_id"], {}))
    return _public_text(row["reason"], 500)


def _person_note(row: dict[str, Any]) -> str | None:
    """What a person wrote when they brought a card back or answered it."""
    if row["from_state"] in ("blocked", "cancelled") and row["to_state"] in ("queued", "in_review"):
        return _public_text(row["reason"], 500)
    if row["to_state"] == "done" and row["reason"]:
        return _public_text(row["reason"].partition("\n")[2], 500) or None
    return None


def _since(value: str, tz: tzinfo | None) -> float:
    try:
        seconds = float(value)
    except ValueError:
        stamp = datetime.fromisoformat(value)
        seconds = (stamp if stamp.tzinfo else stamp.replace(tzinfo=tz)).timestamp()
    if not math.isfinite(seconds):
        raise ValueError("since must be finite")
    return seconds


def _response(
    store: Board, root: Path, request: str, registry: AdapterRegistry | None = None,
    *, config_path: Path | None = None,
) -> tuple[int, object]:
    url = urlsplit(request)
    if url.path == "/board":
        every = parse_qs(url.query).get("done") == ["all"]
        board = api.board(store, done_limit=None if every else 50)
        board["cards"] = {
            state: [_card(row) for row in rows]
            for state, rows in board["cards"].items()
        }
        board["active_runs"] = [
            _fields(
                row,
                "card_id run_id state role_id provider profile model started_at elapsed_seconds phase",
            )
            for row in board["active_runs"]
        ]
        return 200, board
    if url.path.startswith("/cards/"):
        card = api.get_card(store, unquote(url.path.removeprefix("/cards/")))
        if card is None:
            return 404, {"error": "card not found"}
        return 200, {
            **_card(card),
            "description": _public_text(card.get("description"), 2000),
            "acceptance": [_public_text(item) for item in card.get("acceptance", [])],
            "attachments": list(card.get("attachments") or []),
        }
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
        blocked = [reason for row in history["transitions"] if (reason := _blocked_reason(row, runs))]
        return 200, {
            "card": {
                **_card(card),
                "blocked_reason": blocked[-1] if blocked and card["state"] == "blocked" else None,
                "merged_sha": card["merged_sha"],
                "description": _public_text(card.get("description"), 2000),
                "acceptance": [
                    _public_text(item) for item in card.get("acceptance", [])
                ],
                "depends_on": card.get("depends_on", []),
            },
            "rejections": rejections,
            "transitions": [
                {
                    **_fields(row, "id card_id run_id from_state to_state occurred_at merged_sha"),
                    "has_reason": bool(row["reason"]),
                    "reason": _blocked_reason(row, runs),
                    "has_lesson": bool(row["lesson"]),
                    "note": _person_note(row),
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
                "title": _public_text(str(row["title"]), 60) if row.get("title") else None,
                **({"problem": _public_text(row["problem"], 300)} if row.get("problem") else {}),
                **{
                    key: row[key]
                    for key in ("routing", "resolved", "supports_effort", "supports_write_sandbox")
                    if key in row
                },
            }
            for row in api.role_routing(root, registry, config_path=config_path)
        ]
    if url.path == "/roles/defaults":
        return 200, api.role_defaults(root, registry)
    if url.path == "/roles/models":
        args = parse_qs(url.query, max_num_fields=4)
        return 200, api.model_options(
            root, store.observed_models(), refresh=args.get("refresh", ["0"])[0] == "1", registry=registry,
        )
    if match := re.fullmatch(r"/roles/([a-z0-9][a-z0-9-]{0,63})", url.path):
        # The person edits this text, so it is not masked: saving it back would keep the mask.
        document = api.role_document(root, match[1], config_path=config_path)
        return (200, document) if document else (404, {"error": "role not found"})
    if url.path == "/usage":
        args = parse_qs(url.query, keep_blank_values=True, max_num_fields=8)
        group = args.get("group_by", ["date"])[0]
        zone = args.get("tz", [None])[0] if group in ("date", "phase") else None
        try:
            tz = ZoneInfo(zone) if zone is not None else None
        except (OSError, ZoneInfoNotFoundError) as error:  # The name is also looked up as a file.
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


# A container port can be published under another number, so any port counts. No other name does:
# its owner could point it at this computer (DNS rebinding).
LOOPBACK_HOST = re.compile(r"(?:localhost|127\.0\.0\.1)(?::[0-9]{1,5})?")


class LoopbackServer(ThreadingHTTPServer):
    # On Windows this option lets a second instance take the same port without an error.
    allow_reuse_address = os.name != "nt"


def server(
    store: Board, root: Path, port: int, *, host: str = "127.0.0.1", config_path: Path | None = None,
) -> ThreadingHTTPServer:
    registry = default_registry()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if not LOOPBACK_HOST.fullmatch(self.headers.get("Host", "").lower()):
                self._reply(403, {"error": "invalid host"})
                return
            try:
                status, value = _response(store, root, self.path, registry, config_path=config_path)
            except (OverflowError, ValueError):
                status, value = 400, {"error": "invalid request"}
            except Exception:
                LOG.exception("Request failed: GET %s", urlsplit(self.path).path)
                status, value = 500, {"error": "internal error"}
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

    return LoopbackServer((host, port), Handler)
