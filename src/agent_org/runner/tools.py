"""Run tools: for due schedules, without AI unless a tool asks for it, and for roles at work."""

import http.client
import ipaddress
import json
import logging
import socket
import sqlite3
import ssl
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

from agent_org.board import Board
from agent_org.library import Library, result
from agent_org.runner import sandbox

LOG = logging.getLogger(__name__)
FAILURES_BEFORE_PAUSE = 3
_PAGE_LIMIT = 1 << 20
_CALL_LIMIT = 20_000  # characters that a role gets to read
_PAGE_TIMEOUT = 15  # for each wait
_PAGE_DEADLINE = 45  # for a whole answer


def _remaining(deadline: float, url: str) -> float:
    left = deadline - monotonic()
    if left <= 0:
        raise ValueError(f"{url} 太久沒有傳完。")
    return min(_PAGE_TIMEOUT, left)


def fetch(url: str) -> str:
    """Read one public https page. Redirects may only stay on the same host."""
    for _ in range(4):
        parts = urlsplit(url)
        host = parts.hostname or ""
        connection = http.client.HTTPSConnection(host, timeout=_PAGE_TIMEOUT)
        deadline = monotonic() + _PAGE_DEADLINE
        try:
            # Check the address that is really used, so a name cannot lead into the local network.
            raw = socket.create_connection((host, 443), _PAGE_TIMEOUT)
            if not ipaddress.ip_address(raw.getpeername()[0].partition("%")[0]).is_global:
                raw.close()
                raise ValueError(f"{host} 不是公開網站。")
            secure = ssl.create_default_context().wrap_socket(
                raw, server_hostname=host, do_handshake_on_connect=False,
            )
            connection.sock = secure
            try:
                secure.settimeout(_remaining(deadline, url))
                secure.do_handshake()
                path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
                secure.settimeout(_remaining(deadline, url))
                connection.request("GET", path, headers={"User-Agent": "Mozilla/5.0 (compatible; org-tool)"})
                secure.settimeout(_remaining(deadline, url))
                response = connection.getresponse()
                if response.status in (301, 302, 303, 307, 308):
                    target = urljoin(url, response.getheader("Location", ""))
                    if urlsplit(target)[:2] != ("https", parts.netloc):
                        raise ValueError(f"{url} 轉到其他網站，沒有繼續讀取。")
                    url = target
                    continue
                if response.status != 200:
                    raise ValueError(f"{url} 回應 HTTP {response.status}。")
                chunks = bytearray()
                while len(chunks) <= _PAGE_LIMIT:
                    secure.settimeout(_remaining(deadline, url))
                    chunk = response.read1(min(65536, _PAGE_LIMIT + 1 - len(chunks)))
                    if not chunk:
                        break
                    chunks.extend(chunk)
                data = bytes(chunks)
            except TimeoutError:
                if monotonic() >= deadline:
                    raise ValueError(f"{url} 太久沒有傳完。") from None
                raise
            if len(data) > _PAGE_LIMIT:
                raise ValueError(f"{url} 的內容超過 1 MB。")
            try:
                return data.decode(response.headers.get_content_charset() or "utf-8", errors="replace")
            except LookupError:
                return data.decode("utf-8", errors="replace")
        finally:
            connection.close()
    raise ValueError(f"{url} 轉址太多次。")


def _board(store: Board, project: str) -> dict[str, Any]:
    cards = []
    for card in store.recent_cards(project=project, limit=100):
        row: dict[str, Any] = {key: card.get(key) for key in ("id", "title", "kind", "state", "role_id", "lane_id", "labels")}
        row["history"] = [
            {key: event[key] for key in ("from_state", "to_state", "reason", "occurred_at")}
            for event in store.history(card["id"])
        ]
        cards.append(row)
    return {"cards": cards}


def _output(
    store: Board, tool: dict[str, Any], given: dict[str, Any], project: str | None,
    zone: ZoneInfo | None = None, previous: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Collect what the tool may read, and run it."""
    payload: dict[str, Any] = {
        "input": {**tool.get("input", {}), **given},
        "now": datetime.now().astimezone(zone).isoformat(timespec="seconds"),
        "previous": previous,
    }
    if tool.get("board"):
        if project is None:
            raise ValueError("這個工具要讀取任務卡，請指定 project。")
        payload["board"] = _board(store, project)
    if tool.get("web"):
        with ThreadPoolExecutor(len(tool["web"])) as pool:
            payload["web"] = dict(zip(tool["web"], pool.map(fetch, tool["web"]), strict=True))
    return result(sandbox.run(tool["code"], payload))


def call(
    store: Board, library: Library, id: str, given: dict[str, Any], *, role_id: str, project: str | None,
    own_project: str | None, card_id: str | None,
) -> dict[str, Any]:
    """Run a tool for a role that may use it. Returns its result, or why there is none."""
    item = next((item for item in library.visible(role_id, own_project) if item["id"] == id), None)
    if item is None or not (tool := item["current"]["spec"].get("tool")):
        return {"ok": False, "error": f"沒有可用的工具「{id}」。"}
    version, started = item["current"]["version"], monotonic()
    try:
        output = _output(store, tool, given, project)
        if len(json.dumps(output, ensure_ascii=False)) > _CALL_LIMIT:
            raise ValueError(f"工具的輸出超過 {_CALL_LIMIT} 字，沒有回傳。請縮小輸入範圍。")
        status, summary = output["status"], output["summary"]
    except Exception as error:  # noqa: BLE001 - the role then does the work itself
        output = None
        status, summary = "failed", str(error)[:1000] or type(error).__name__
    # No pause after failures: the input may be at fault, and the role sees the error.
    try:
        store.schedules.record_call(
            id, version=version, role_id=role_id, card_id=card_id, status=status, summary=summary,
            seconds=monotonic() - started,
        )
    except sqlite3.Error:
        LOG.warning("Could not record the use of tool %s", id, exc_info=True)
    return {"ok": True, "version": version, **output} if output else {"ok": False, "error": summary}


def _run(store: Board, library: Library, run: dict[str, Any]) -> None:
    started = monotonic()
    item = library.get(run["tool_id"])
    current = item["current"] if item else None
    if not item or item["paused"] or not current or not current["spec"].get("tool"):
        reason = "工具等待權限。" if item and item["asked"] else "工具目前停用。"
        store.schedules.finish_tool(run["id"], version=None, status="unavailable", summary=reason)
        return
    tool, version, template = current["spec"]["tool"], current["version"], run["body"]
    output = None
    try:
        output = _output(
            store, tool, (template.get("tool") or {}).get("input", {}), run["project"],
            ZoneInfo(template["timezone"]),
            run["previous"],
        )
        status, summary = output["status"], output["summary"]
    except Exception as error:  # noqa: BLE001 - the work must still be done, by an AI
        LOG.warning("Tool %s failed: %s", run["tool_id"], error)
        status, summary = "failed", str(error)[:1000] or type(error).__name__
    store.schedules.finish_tool(
        run["id"], version=version, status=status, summary=summary, output=output,
        seconds=monotonic() - started,
    )
    recent = store.schedules.tool_runs(run["tool_id"], FAILURES_BEFORE_PAUSE)
    if len(recent) == FAILURES_BEFORE_PAUSE and all(
        row["status"] == "failed" and row["version"] == version for row in recent
    ):
        library.pause(run["tool_id"], "failures")


def run_pending(store: Board, root: Path, config_path: Path) -> None:
    library = Library(root, config_path)
    for run in store.schedules.pending_tools():
        try:
            _run(store, library, run)
        except Exception:  # One tool must not hold up the others, nor its own work.
            LOG.exception("Could not finish tool %s", run["tool_id"])
            with suppress(Exception):
                store.schedules.finish_tool(
                    run["id"], version=None, status="failed", summary="工具的結果無法儲存。",
                )
