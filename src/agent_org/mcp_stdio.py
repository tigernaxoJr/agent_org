"""A small MCP server over stdio that offers tools and nothing else.

Every card and every chat turn starts one. Importing the MCP Python SDK alone takes
several times longer than all the rest of that start, so only the tests and the optional Cortex
client load it.
"""

import json
import logging
import sys
from collections.abc import Callable
from contextlib import redirect_stdout
from dataclasses import dataclass, field
from importlib.metadata import version
from typing import Any, BinaryIO

from jsonschema import Draft202012Validator

LOG = logging.getLogger(__name__)
# Newest first. A client that asks for another version is offered the newest.
PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

Schema = dict[str, Any]


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: Schema
    run: Callable[..., object]


@dataclass
class ToolServer:
    name: str
    tools: dict[str, Tool] = field(default_factory=dict)

    def add(
        self, run: Callable[..., object], properties: dict[str, Schema], required: tuple[str, ...] = (),
    ) -> None:
        """Offer a function under its own name, described by its docstring."""
        name = run.__name__
        description = " ".join((run.__doc__ or "").split())
        schema: Schema = {
            "type": "object", "properties": properties, "required": list(required), "additionalProperties": False,
        }
        self.tools[name] = Tool(name, description, schema, run)

    def call(self, name: str, arguments: dict[str, Any]) -> object:
        """Run a tool, or raise with a message that the model can act on."""
        tool = self.tools.get(name)
        if tool is None:
            raise ValueError(f"Unknown tool: {name}")
        # An explicit null means the same as leaving an optional argument out.
        optional = tool.input_schema.get("properties", {}).keys() - tool.input_schema.get("required", [])
        given = {key: value for key, value in arguments.items() if value is not None or key not in optional}
        errors = sorted(Draft202012Validator(tool.input_schema).iter_errors(given), key=lambda item: list(item.path))
        if errors:
            details = "; ".join(f"{'.'.join(map(str, item.path)) or 'arguments'}: {item.message}" for item in errors[:5])
            raise ValueError(f"Invalid arguments for {name}. {details}")
        return tool.run(**given)

    def _result(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            asked = params.get("protocolVersion")
            return {
                "protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self.name, "version": version("agent-org")},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [
                {"name": tool.name, "description": tool.description, "inputSchema": tool.input_schema}
                for tool in self.tools.values()
            ]}
        if method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments") or {}
            if not isinstance(name, str) or not isinstance(arguments, dict):
                raise _RpcError(-32602, "Invalid params")
            failed = False
            try:
                value = self.call(name, arguments)
                text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            except Exception as error:  # The model needs the reason to correct the call.
                LOG.warning("Tool %s failed: %s", name, error, exc_info=not isinstance(error, (PermissionError, ValueError)))
                failed, text = True, str(error) or type(error).__name__
            return {"content": [{"type": "text", "text": text}], "isError": failed}
        raise _RpcError(-32601, f"Method not found: {method}")

    def _respond(self, line: bytes) -> dict[str, Any] | None:
        try:
            message = json.loads(line)
        except ValueError:
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        if not isinstance(message, dict) or not isinstance(method := message.get("method"), str):
            if isinstance(message, dict) and ("result" in message or "error" in message):
                return None
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
        if "id" not in message:
            return None
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
        params = message.get("params") or {}
        try:
            if not isinstance(params, dict):
                raise _RpcError(-32602, "Invalid params")
            reply["result"] = self._result(method, params)
        except _RpcError as error:
            reply["error"] = {"code": error.code, "message": str(error)}
        return reply

    def serve(self, reader: BinaryIO | None = None, writer: BinaryIO | None = None) -> None:
        """Answer one message per line until the client closes the input."""
        reader, writer = reader or sys.stdin.buffer, writer or sys.stdout.buffer
        # Anything else printed to stdout would break the protocol.
        with redirect_stdout(sys.stderr):
            for line in reader:
                if line.strip() and (reply := self._respond(line)) is not None:
                    writer.write(json.dumps(reply, ensure_ascii=True).encode() + b"\n")
                    writer.flush()
