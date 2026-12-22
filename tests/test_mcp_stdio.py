import io
import json
import sys

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent_org.mcp_stdio import PROTOCOLS, ToolServer

SCRIPT = """
from agent_org.mcp_stdio import ToolServer

def greet(name: str, times: int = 1) -> dict:
    '''Greet someone.'''
    print("a stray print must not reach the client")
    if name == "nobody":
        raise ValueError("no one to greet")
    return {"text": "你好 " * times + name}

server = ToolServer("test")
server.add(greet, {"name": {"type": "string"}, "times": {"type": "integer", "minimum": 1}}, ("name",))
server.serve()
"""


def test_official_client_can_use_the_server() -> None:
    async def talk() -> None:
        parameters = StdioServerParameters(command=sys.executable, args=["-c", SCRIPT])
        async with stdio_client(parameters) as (reader, writer), ClientSession(reader, writer) as session:
            started = await session.initialize()
            assert started.protocolVersion in PROTOCOLS
            assert started.serverInfo.name == "test"
            await session.send_ping()
            (tool,) = (await session.list_tools()).tools
            assert (tool.name, tool.description) == ("greet", "Greet someone.")
            assert tool.inputSchema["required"] == ["name"]
            good = await session.call_tool("greet", {"name": "小明", "times": None})
            assert not good.isError
            assert json.loads(good.content[0].text) == {"text": "你好 小明"}  # type: ignore[union-attr]
            for arguments, reason in (
                ({"name": "nobody"}, "no one to greet"),
                ({}, "'name' is a required property"),
                ({"name": "x", "times": 0}, "times: 0 is less than the minimum of 1"),
                ({"name": "x", "other": 1}, "'other' was unexpected"),
            ):
                bad = await session.call_tool("greet", arguments)
                assert bad.isError and reason in bad.content[0].text  # type: ignore[union-attr]
            assert (await session.call_tool("missing", {})).isError

    anyio.run(talk)


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        (b"not json", {"id": None, "code": -32700}),
        (b"[]", {"id": None, "code": -32600}),
        (b'{"jsonrpc":"2.0","id":1,"method":"resources/list"}', {"id": 1, "code": -32601}),
        (b'{"jsonrpc":"2.0","id":"a","method":"tools/call","params":{"name":3}}', {"id": "a", "code": -32602}),
        (b'{"jsonrpc":"2.0","method":"notifications/initialized"}', None),
        (b'{"jsonrpc":"2.0","id":4,"result":{}}', None),
    ],
)
def test_bad_messages_do_not_stop_the_server(sent: bytes, expected: dict[str, object] | None) -> None:
    out = io.BytesIO()
    ping = b'{"jsonrpc":"2.0","id":9,"method":"ping"}'
    ToolServer("test").serve(io.BytesIO(sent + b"\n\n" + ping + b"\n"), out)
    *first, last = [json.loads(line) for line in out.getvalue().splitlines()]
    assert last == {"jsonrpc": "2.0", "id": 9, "result": {}}
    assert [{"id": item["id"], "code": item["error"]["code"]} for item in first] == ([expected] if expected else [])


def test_an_unknown_protocol_version_gets_the_newest() -> None:
    out = io.BytesIO()
    hello = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "1999-01-01"}}
    ToolServer("test").serve(io.BytesIO(json.dumps(hello).encode()), out)
    assert json.loads(out.getvalue())["result"]["protocolVersion"] == PROTOCOLS[0]
