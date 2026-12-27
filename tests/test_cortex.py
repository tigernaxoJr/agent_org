import asyncio
from pathlib import Path

import pytest

from agent_org import cortex
from agent_org.board import Board
from agent_org.mcp_stdio import ToolServer


def test_permissions_and_revocation(board, card, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setattr(cortex.getpass, "getpass", lambda _: "mcp_mock")
    calls = []

    async def exchange(url, token, name=None, arguments=None):
        assert token == "mcp_mock"
        if not name:
            return {tool: {"description": "", "schema": {"type": "object", "properties": {}}}
                    for tool in ("list_my_tasks", "search_knowledge")}
        calls.append((name, arguments))
        return "ok"

    monkeypatch.setattr(cortex, "_exchange", exchange)
    role = "orchestrator"
    url = "https://example.org/mcp"
    assert not cortex.names(board, role)
    with pytest.raises(ValueError, match="未獲授權"):
        cortex.configure(board, role, "connect", url, ["anything"])
    cortex.configure(board, role, "connect", url, ["list_my_tasks"])
    tool = "cortex_list_my_tasks"
    assert cortex.names(board, role) == [tool]
    assert not cortex.names(board, "backend-dev")
    assert not cortex.names(Board(tmp_path / "other" / "board.db"), role)
    run = board.start_interactive(role, "mcp")
    server = ToolServer("test")
    cortex.attach(server, board, role, [tool], run, None)
    assert not server.tools
    cortex.attach(server, board, role, [], run, None)
    assert server.call(tool, {}) == "ok"
    board.finish_interactive(run, 0)
    with pytest.raises(PermissionError, match="inactive"):
        server.call(tool, {})
    worker = card["role_id"]
    cortex.configure(board, worker, "connect", url, ["list_my_tasks"])
    claim = board.claim(card["id"], lease_seconds=60)
    stale = ToolServer("worker")
    cortex.attach(stale, board, worker, [], claim["run_id"] + "-stale", card["id"])
    with pytest.raises(ValueError, match="another run"):
        stale.call(tool, {})
    cortex.configure(board, role, "disconnect", None, [])
    with pytest.raises(PermissionError, match="已變更"):
        server.call(tool, {})
    assert calls == [("list_my_tasks", {})]
    assert "mcp_mock" not in capsys.readouterr().out


def test_transport_rejects_insecure_url():
    with pytest.raises(ValueError, match="HTTPS"):
        asyncio.run(cortex._exchange("http://example.org/mcp", "mcp_mock"))
