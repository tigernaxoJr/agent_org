"""Role-specific Cortex tools and tenant-scoped connection management."""

import asyncio
import getpass
import json
import os
import re
import sys
import tempfile
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from agent_org import api
from agent_org.accounts import ENTERPRISE
from agent_org.board import Board
from agent_org.mcp_stdio import Tool, ToolServer

POLICIES = Path("/run/agent-org")
_PERSONAL = {"list_my_tasks", "create_my_task", "report_my_progress", "search_knowledge"}
_COMPANY = {"list_project_tasks", "list_project_members", "request_human_action"}


def _policy() -> dict[str, Any] | None:
    # The root-owned policy survives CLI clients stripping environment variables.
    if sys.platform == "win32" or not POLICIES.is_dir():
        return None
    try:
        return dict(json.loads((POLICIES / str(os.getuid())).read_text()))
    except (ValueError, OSError):
        return {}


def _tools_for_owner() -> set[str]:
    if sys.platform == "win32":  # Only a tenant workspace has a policy.
        raise NotImplementedError
    return _COMPANY if os.getuid() == ENTERPRISE else _PERSONAL


def _path(store: Board, role: str, *, create: bool = False) -> Path | None:
    # A new runtime directory at a previously used location must not inherit the old credential.
    marker = store.path.parent / ".cortex-id"
    if create and not marker.exists():
        with marker.open("x", encoding="ascii") as file:
            file.write(uuid4().hex)
    if not marker.is_file():
        return None
    key = sha256(f"{store.path}:{marker.read_text(encoding='ascii')}:{role}".encode()).hexdigest()
    return Path.home() / ".agent-org" / "cortex" / f"{key}.json"


def _load(store: Board, role: str) -> dict[str, Any]:
    try:
        path = _path(store, role)
        if path:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("tools"), dict):
                policy = _policy()
                if policy is None:
                    return data if "revision" not in data else {}
                allowed = _tools_for_owner()
                if (policy.get("enabled") and policy.get("url") == data.get("url")
                        and data.get("revision") == policy.get("revision")
                        and set(data["tools"]) <= allowed):
                    return data
    except (OSError, ValueError):
        pass
    return {}


def names(store: Board, role: str) -> list[str]:
    return [f"cortex_{name}" for name in _load(store, role).get("tools", {})]


async def _exchange(
    url: str, token: str, name: str | None = None, arguments: dict[str, Any] | None = None,
) -> Any:
    # Import the SDK only on a Cortex request, not on every card startup.
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    address = urlsplit(url)
    if not address.hostname or address.username is not None or address.query or address.fragment or not (
        address.scheme == "https" or (address.scheme == "http" and address.hostname in {"localhost", "127.0.0.1", "::1"})
    ):
        raise ValueError("Cortex 只允許 HTTPS 或本機回環 HTTP，網址不得含帳密或查詢參數。")
    try:
        async with asyncio.timeout(30), httpx.AsyncClient(
            headers={"Authorization": f"Bearer {token}"}, timeout=20, trust_env=False, follow_redirects=False,
        ) as http, streamable_http_client(url, http_client=http) as (reader, writer, _), ClientSession(reader, writer) as session:
            info = await session.initialize()
            if info.serverInfo.name != "cortex":
                raise ValueError("Unexpected server")
            if name is None:
                return {tool.name: {"description": tool.description or "", "schema": tool.inputSchema}
                        for tool in (await session.list_tools()).tools}
            result = await session.call_tool(name, arguments or {})
            if not result.isError and result.content and result.content[0].type == "text":
                return result.content[0].text
    except (ExceptionGroup, httpx.HTTPError, ValueError, OSError):
        raise ValueError("Cortex 連線或授權失敗，請確認狀態後再操作，勿重複送出。") from None
    raise ValueError("Cortex 無法執行，請檢查工具參數與授權。")


def configure(store: Board, role: str, action: str, url: str | None, tools: list[str]) -> None:
    if action == "disconnect":
        path = _path(store, role)
        if path:
            path.unlink(missing_ok=True)
        print("已移除本機連線。請在 Cortex 撤銷原授權。")
        return
    if action == "list":
        print(", ".join(names(store, role)) or "未連接")
        return
    if not url or not tools or any(not re.fullmatch(r"[a-z][a-z0-9_]{0,54}", t) for t in tools):
        raise ValueError("請提供 Cortex MCP 的 --url 與至少一項 --tool。")
    connect(store, role, url, getpass.getpass("Cortex MCP 授權碼：").strip(), tools)
    print(f"已連接 {role}：" + ", ".join(names(store, role)))


def connect(store: Board, role: str, url: str, token: str, tools: list[str]) -> None:
    policy = _policy()
    if policy is not None and (not policy.get("enabled") or policy.get("url") != url):
        raise ValueError("此工作區尚未開啟 Cortex。")
    if not re.fullmatch(r"mcp_[A-Za-z0-9_-]{1,512}", token):
        raise ValueError("需要專用的 Cortex MCP 授權碼。")
    available = asyncio.run(_exchange(url, token))
    if policy is not None:
        allowed = _tools_for_owner()
        if not available or not set(available) <= allowed:
            raise ValueError("請使用符合此工作區身分的 Cortex 授權碼。")
        if not tools:
            tools = list(available)
    if not set(tools) <= available.keys():
        raise ValueError("工具未獲授權。可用工具：" + ", ".join(available))
    path = _path(store, role, create=True)
    assert path is not None
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as file:
        data = {"url": url, "token": token, "tools": {t: available[t] for t in tools}}
        if policy is not None:
            data["revision"] = policy["revision"]
        json.dump(data, file)
    try:
        os.replace(file.name, path)
    finally:
        Path(file.name).unlink(missing_ok=True)


def links(store: Board, root: Path, config_path: Path | None = None) -> list[dict[str, Any]]:
    return [{"role": r["id"], "tools": names(store, r["id"])}
            for r in api.roles(root, config_path) if r["status"] == "active"]


def change_link(store: Board, root: Path, body: dict[str, Any], config_path: Path | None = None) -> None:
    role = body.get("role")
    if not isinstance(role, str) or not role:
        raise ValueError("請選擇職位。")
    api.role_package(root, role, config_path=config_path)
    if body.get("action") == "disconnect":
        configure(store, role, "disconnect", None, [])
        return
    policy = _policy() or {}
    if "revision" in body and body["revision"] != policy.get("revision"):
        raise ValueError("授權設定已變更。")
    token = body.get("token")
    if body.get("action") != "connect" or not policy.get("url") or not isinstance(token, str):
        raise ValueError("請檢查管理員提供的 Cortex 連線與授權碼。")
    connect(store, role, policy["url"], token.strip(), [])


def attach(
    server: ToolServer, store: Board, role: str, denied: list[str], run_id: str, card_id: str | None,
) -> None:
    data = _load(store, role)

    def call(name: str, /, **kwargs: Any) -> Any:
        if _load(store, role) != data:
            raise PermissionError("Cortex 授權已變更，請重新啟動此輪。")
        # Also validates the active role, run and card lease before any remote effect.
        store.record_retrieval(role, run_id, {
            "tool": f"cortex_{name}", "query": "", "ids": [], "index_version": None,
        }, card_id=card_id)
        return asyncio.run(_exchange(data["url"], data["token"], name, kwargs))

    for name, tool in data.get("tools", {}).items():
        local = f"cortex_{name}"
        if local not in denied:
            server.tools[local] = Tool(local, tool["description"], tool["schema"], partial(call, name))
