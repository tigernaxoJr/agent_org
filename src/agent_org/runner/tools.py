"""Run the tools of due schedules. No AI takes part unless a tool asks for it."""

import http.client
import ipaddress
import logging
import socket
import ssl
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from threading import Event, Timer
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
_PAGE_TIMEOUT = 15  # for each wait
_PAGE_DEADLINE = 45  # for a whole answer


def _cut(connection: socket.socket, late: Event) -> None:
    """End a transfer that another thread waits for."""
    late.set()
    with suppress(OSError):
        socket.socket.shutdown(connection, socket.SHUT_RDWR)


def fetch(url: str) -> str:
    """Read one public https page. Redirects may only stay on the same host."""
    for _ in range(4):
        parts = urlsplit(url)
        host = parts.hostname or ""
        connection = http.client.HTTPSConnection(host, timeout=_PAGE_TIMEOUT)
        timer, late = None, Event()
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
            timer = Timer(_PAGE_DEADLINE, _cut, (secure, late))
            timer.daemon = True
            timer.start()
            secure.do_handshake()
            path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
            connection.request("GET", path, headers={"User-Agent": "Mozilla/5.0 (compatible; org-tool)"})
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308):
                target = urljoin(url, response.getheader("Location", ""))
                if urlsplit(target)[:2] != ("https", parts.netloc):
                    raise ValueError(f"{url} 轉到其他網站，沒有繼續讀取。")
                url = target
                continue
            if response.status != 200:
                raise ValueError(f"{url} 回應 HTTP {response.status}。")
            data = response.read(_PAGE_LIMIT + 1)
            if late.is_set():
                raise ValueError(f"{url} 太久沒有傳完。")
            if len(data) > _PAGE_LIMIT:
                raise ValueError(f"{url} 的內容超過 1 MB。")
            try:
                return data.decode(response.headers.get_content_charset() or "utf-8", errors="replace")
            except LookupError:
                return data.decode("utf-8", errors="replace")
        finally:
            if timer:
                timer.cancel()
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
        payload: dict[str, Any] = {
            "input": {**tool.get("input", {}), **(template.get("tool") or {}).get("input", {})},
            "now": datetime.now(ZoneInfo(template["timezone"])).isoformat(timespec="seconds"),
            "previous": run["previous"],
        }
        if tool.get("board"):
            payload["board"] = _board(store, run["project"])
        if tool.get("web"):
            payload["web"] = {url: fetch(url) for url in tool["web"]}
        output = result(sandbox.run(tool["code"], payload))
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
