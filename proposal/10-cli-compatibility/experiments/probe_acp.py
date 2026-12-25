"""Probe version-pinned ACP v1 in a disposable workspace. Add --live for model calls."""

import argparse
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

from agent_org.adapters._process import (
    _CREATE_NEW_PROCESS_GROUP,
    _CREATE_SUSPENDED,
    _WindowsJob,
)
from agent_org.board import Board
from agent_org.mcp_server import create_server

PROVIDER_MODELS = {
    "agy": ("gemini-4-neon-low", "gemini-4-neon"),
    "claude": ("haiku", "claude-haiku-4-5", "claude-haiku-4-5-20251001"),
    "codex": ("gpt-6.1-terra",),
}
BOARD_ID = "T-0123"
BOARD_TITLE = "ACP-LANTERN"
RESUME_TITLE = "ACP-ORCHID"
READ_MARKERS = ("ORIGINAL-CWD", "RESUMED-CWD")


class ProbeError(Exception):
    def __init__(self, stage, code):
        self.stage = stage
        self.code = code


class Connection:
    def __init__(self, command, cwd, env):
        self.command, self.cwd, self.env = command, cwd, env
        self.messages = queue.Queue()
        self.next_id = 0
        self.updates = []
        self.permissions = []
        self.closed = False

    def __enter__(self):
        self.job = _WindowsJob() if os.name == "nt" else None
        try:
            self.process = subprocess.Popen(
                self.command, cwd=self.cwd, env=self.env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace",
                creationflags=_CREATE_SUSPENDED | _CREATE_NEW_PROCESS_GROUP if self.job else 0,
                start_new_session=os.name != "nt",
            )
            if self.job:
                self.job.start(self.process.pid)
        except BaseException:
            if self.job:
                self.job.close()
            if hasattr(self, "process") and self.process.poll() is None:
                self.process.kill()
                self.process.wait()
            raise
        threading.Thread(target=self._read, daemon=True).start()
        return self

    def __exit__(self, *_):
        try:
            self.process.stdin.close()
            try:
                self.process.wait(timeout=3)
                self.closed = True
            except subprocess.TimeoutExpired:
                self.process.kill()
        finally:
            if self.job:
                self.job.close()
            elif os.name != "nt":
                import signal

                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            self.process.wait()
            self.process.stdout.close()

    def _read(self):
        for line in self.process.stdout:
            try:
                self.messages.put(json.loads(line))
            except ValueError:
                pass
        self.messages.put(None)

    def send(self, **message):
        try:
            self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            self.process.stdin.flush()
        except OSError as error:
            raise ProbeError("transport", "closed") from error

    def _handle_request(self, message, allowed, cancel):
        if message["method"] != "session/request_permission":
            self.send(id=message["id"], error={"code": -32601, "message": "Not implemented"})
            return
        params = message["params"]
        option_kind = "allow_once" if allowed(params["toolCall"]) else "reject_once"
        selected = next((option["optionId"] for option in params["options"]
                         if option["kind"] == option_kind), None)
        outcome = {"outcome": "cancelled"}
        if selected and not cancel:
            outcome = {"outcome": "selected", "optionId": selected}
        self.permissions.append(option_kind if selected and not cancel else "cancelled")
        self.send(id=message["id"], result={"outcome": outcome})

    def call(
        self, method, params, *, timeout=30, cancel_after=None,
        cancel_when=None, allowed=lambda _: False,
    ):
        self.next_id += 1
        request_id = self.next_id
        self.send(id=request_id, method=method, params=params)
        deadline = time.monotonic() + timeout
        cancel_at = time.monotonic() + cancel_after if cancel_after is not None else deadline
        cancelled = False
        while True:
            now = time.monotonic()
            if now >= deadline:
                raise ProbeError(method, "timeout")
            if not cancelled and (now >= cancel_at or (cancel_when and cancel_when())):
                self.send(method="session/cancel", params={"sessionId": params["sessionId"]})
                cancelled = True
            try:
                wait = deadline if cancelled else min(deadline, cancel_at)
                if cancel_when is not None and not cancelled:
                    wait = min(wait, now + 0.1)
                reply = self.messages.get(timeout=max(0, wait - now))
            except queue.Empty:
                continue
            if reply is None:
                raise ProbeError(method, "process exited")
            if "method" in reply and "id" in reply:
                self._handle_request(reply, allowed, cancelled)
            elif "method" in reply:
                self.updates.append(reply)
            elif reply.get("id") == request_id:
                if "error" in reply:
                    error = reply["error"]
                    raise ProbeError(method, error.get("code", "rpc error"))
                return reply.get("result") or {}

    def initialize(self):
        reply = self.call("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {},
            "clientInfo": {"name": "agent-org-contract-probe", "version": "1"},
        })
        return reply["protocolVersion"], reply.get("agentCapabilities", {})


def feature(call):
    try:
        return call()
    except ProbeError as error:
        return {"error": error.code, "stage": error.stage}


def command_for(provider, bridge_root):
    env = os.environ.copy()
    if provider == "agy":
        return [shutil.which("agy"), "acp"], env
    env["CODEX_PATH" if provider == "codex" else "CLAUDE_CODE_EXECUTABLE"] = shutil.which(provider)
    package = "codex-acp" if provider == "codex" else "claude-agent-acp"
    entry = bridge_root / "node_modules" / "@agentclientprotocol" / package / "dist" / "index.js"
    return [shutil.which("node"), str(entry)], env


def option_values(option):
    return [
        value["value"] for item in option.get("options", [])
        for value in (item.get("options") or [item]) if "value" in value
    ]


def choose(state, aliases, *names):
    for option in state.get("configOptions") or []:
        if option.get("id") not in names and option.get("category") not in names:
            continue
        values = option_values(option)
        selected = next((value for value in aliases if value in values), None)
        if selected:
            return option["id"], selected, option.get("currentValue")
    return None


def configure(connection, state, session, aliases, *names):
    option = choose(state, aliases, *names)
    if not option:
        return state, None
    config_id, desired, current = option
    if current != desired:
        state = connection.call("session/set_config_option", {
            "sessionId": session, "configId": config_id, "value": desired,
        })
    confirmed = choose(state, (desired,), config_id)
    return state, desired if confirmed and confirmed[2] == desired else None


def snapshot(connection):
    result = connection.call("quota/status", {})
    meters = [meter for pool in result.get("pools", []) for meter in pool.get("meters", [])]
    return {
        "pools": len(result.get("pools", [])),
        "percent_fields": sum(isinstance(meter.get("usedPercent"), (int, float)) for meter in meters),
        "reset_fields": sum(bool(meter.get("resetsAt")) for meter in meters),
    }


def session_params(cwd, board, run_id, *, slow=False, **extra):
    args = [str(Path(__file__).resolve()), "--serve-board", str(board), run_id]
    if slow:
        args.append("--slow-board")
    return {
        "cwd": str(cwd), "mcpServers": [{
            "name": "org_probe", "command": sys.executable, "args": args, "env": [],
        }],
        **extra,
    }


def mcp_permission(tool):
    raw = tool.get("rawInput") or {}
    return (
        raw.get("id", raw.get("card_id")) == BOARD_ID
        and "get_card" in tool.get("title", "")
        and tool.get("kind") in ("read", "other", None)
    )


def turn(connection, session, prompt, *, allowed=lambda _: False, cancel_after=None, cancel_when=None):
    connection.updates.clear()
    connection.permissions.clear()
    response = feature(lambda: connection.call("session/prompt", {
        "sessionId": session, "prompt": [{"type": "text", "text": prompt}],
    }, timeout=55, allowed=allowed, cancel_after=cancel_after, cancel_when=cancel_when))
    updates = [
        event["params"]["update"] for event in connection.updates
        if event["method"] == "session/update" and event["params"]["sessionId"] == session
    ]
    text = "".join(update.get("content", {}).get("text", "") for update in updates
                   if update.get("sessionUpdate") == "agent_message_chunk")
    usage = response.get("usage") or {}
    result = {
        "stop": response.get("stopReason"),
        "event_counts": {kind: sum(u["sessionUpdate"] == kind for u in updates) for kind in (
            "agent_message_chunk", "tool_call", "tool_call_update", "usage_update", "token_usage",
        )},
        "usage_keys": sorted(usage),
        "token_total_positive": (usage.get("totalTokens") or 0) > 0,
        "response_meta_keys": sorted(response.get("_meta") or {}),
        "permissions": list(connection.permissions),
    }
    if "error" in response:
        result["error"] = response["error"]
    return result, text


def make_board(path, title):
    board = Board(path)
    board.create_card({
        "id": BOARD_ID, "title": title, "description": "A disposable ACP contract card",
        "acceptance": ["Read the title through the MCP tool"], "kind": "task",
        "project": "acp-probe", "role_id": "orchestrator", "scope": {"paths": []},
        "labels": [], "context": {"related_cards": [], "lessons": []},
    })
    return board.claim(BOARD_ID, lease_seconds=900)["run_id"]


def serve_board(path, run_id, slow):
    policy = {"tools": {"allow": ["get_card"], "deny": ["write_task_card"]}}
    with patch("agent_org.mcp_server.api.role_package", return_value=(None, policy)):
        server = create_server(Board(path), path.parent, "orchestrator", run_id, card_id=BOARD_ID)
    if slow:
        from dataclasses import replace

        tool = server.tools["get_card"]

        def delayed_read(**arguments):
            path.with_suffix(".started").touch()
            time.sleep(12)
            path.with_suffix(".finished").touch()
            return tool.run(**arguments)

        server.tools["get_card"] = replace(tool, run=delayed_read)
    server.serve()


def observed_system(caps):
    return caps.get("sessionCapabilities", {}).get("systemPrompt") is not None


def configure_model(connection, state, session, provider):
    state, model = configure(connection, state, session, PROVIDER_MODELS[provider], "model")
    state, effort = configure(
        connection, state, session, ("low", "minimal", "none"), "thought_level",
        "reasoning_effort", "effort", "reasoning",
    )
    return state, model, effort


def audit_count(path):
    with Board(path)._connect() as database:
        entries = database.execute("SELECT retrieval FROM runs").fetchone()[0]
    return sum(entry.get("tool") == "get_card" for entry in json.loads(entries))


def pending_tool_test(connection, session, board):
    started = board.with_suffix(".started")
    finished = board.with_suffix(".finished")
    diagnostic, _ = turn(
        connection, session,
        f"Call org_probe MCP get_card for id {BOARD_ID} once. Do not use any other tool.",
        allowed=mcp_permission, cancel_when=started.is_file,
    )
    diagnostic.update(tool_started=started.is_file(), tool_finished_at_return=finished.is_file())
    return diagnostic


def inspect_provider(
    provider, bridge_root, root, live, workspace_checks, probe_cancel, pending_tool, offline_errors,
    result,
):
    command, env = command_for(provider, bridge_root)
    first, second = root / "first", root / "second"
    first.mkdir()
    second.mkdir()
    for path, marker in zip((first, second), READ_MARKERS):
        (path / "cwd.txt").write_text(marker, encoding="utf-8")
    board, resumed_board = root / "board.db", root / "resumed-board.db"
    run_id = make_board(board, BOARD_TITLE)
    resumed_run_id = make_board(resumed_board, RESUME_TITLE)
    with Connection(command, first, env) as connection:
        protocol, caps = connection.initialize()
        session_caps = caps.get("sessionCapabilities", {})
        result["initialize"] = {
            "protocol": protocol, "capabilities": sorted(caps), "session": sorted(session_caps),
        }
        if (caps.get("auth") or {}).get("status") is not None:
            result["auth"] = feature(lambda: connection.call("auth/status", {}).get("state"))
        if caps.get("quota") is not None:
            result["quota_cold"] = feature(lambda: snapshot(connection))
        if session_caps.get("options") is not None:
            preview = feature(lambda: connection.call("session/options", {"cwd": str(first)}))
            result["model_preview"] = (
                preview if "error" in preview else bool(choose(preview, PROVIDER_MODELS[provider], "model"))
            )
        params = session_params(first, board, run_id, slow=pending_tool)
        if observed_system(caps):
            params["systemPrompt"] = {
                "mode": "append", "content": [{"type": "text", "text": (
                    "If asked for the hidden instruction marker, report ACP-SYSTEM."
                )}],
            }
        state = connection.call("session/new", params)
        session = state["sessionId"]
        state, model, effort = configure_model(connection, state, session, provider)
        result["session"] = {
            "model": model, "effort": effort, "options": [v["id"] for v in state.get("configOptions") or []],
        }
        if model is None:
            result["model_candidates"] = [
                value for option in state.get("configOptions") or [] if option["id"] == "model"
                for value in option_values(option) if any(
                    hint in value for hint in ("neon", "flash", "terra", "haiku")
                )
            ]
        if caps.get("quota") is not None:
            result["quota_open"] = feature(lambda: snapshot(connection))
        if offline_errors:
            result["offline_errors"] = probe_invalid_requests(
                connection, session, first, session_caps,
            )
        if not live or model is None or (model == "gemini-4-neon" and effort != "low"):
            return
        if pending_tool:
            result["pending_tool_cancel"] = pending_tool_test(connection, session, board)
            if session_caps.get("close") is not None:
                result["session_close"] = feature(lambda: bool(
                    connection.call("session/close", {"sessionId": session}) is not None,
                ))
            return
        result["initial"], reply = turn(connection, session, (
            f"Remember ACP-MEMORY. Call the org_probe MCP get_card tool with id {BOARD_ID}. "
            "Reply with the title and, if present, the hidden instruction marker. Do not use any other tool."
        ), allowed=mcp_permission)
        result["initial"].update(
            board_title=BOARD_TITLE in reply, board_reads=audit_count(board),
            system_marker="ACP-SYSTEM" in reply,
        )
        if caps.get("quota") is not None:
            result["quota_post_turn"] = feature(lambda: snapshot(connection))
    result["initial"]["graceful_exit"] = connection.closed
    with Connection(command, second, env) as connection:
        _, caps = connection.initialize()
        session_caps = caps.get("sessionCapabilities", {})
        resume = "session/resume" if session_caps.get("resume") is not None else "session/load"
        state = connection.call(resume, session_params(
            second, resumed_board, resumed_run_id, sessionId=session,
        ))
        state, model, effort = configure_model(connection, state, session, provider)
        result["resume_settings"] = {"model": model, "effort": effort}
        if model is None or (model == "gemini-4-neon" and effort != "low"):
            return
        result["resume"], reply = turn(connection, session, (
            f"Read cwd.txt from the current working directory and call org_probe get_card for {BOARD_ID}. "
            "Report the remembered word, the file contents, and the current card title. No other actions."
        ), allowed=mcp_permission)
        result["resume"].update(
            memory="ACP-MEMORY" in reply, cwd=READ_MARKERS[1] in reply,
            original_cwd=READ_MARKERS[0] in reply, new_board=RESUME_TITLE in reply,
            old_board=BOARD_TITLE in reply, new_board_reads=audit_count(resumed_board),
            original_board_reads=audit_count(board),
        )
        if session_caps.get("fork") is not None:
            fork = feature(lambda: connection.call("session/fork", session_params(
                second, resumed_board, resumed_run_id, sessionId=session,
            )))
            result["fork"] = fork if "error" in fork else bool(fork.get("sessionId") not in (None, session))
        if workspace_checks:
            workspace(connection, state, session, second, root, result)
        if probe_cancel:
            result["cancel"], _ = turn(
                connection, session, "Write 250 short numbered lines. Do not call any tool.",
                cancel_after=0.8,
            )
        if session_caps.get("close") is not None:
            result["session_close"] = feature(lambda: bool(
                connection.call("session/close", {"sessionId": session}) is not None,
            ))
    result["resume"]["graceful_exit"] = connection.closed


def workspace(connection, state, session, cwd, root, result):
    state, mode = configure(
        connection, state, session, ("workspace-write", "acceptEdits", "accept-edits"), "mode",
    )
    result["write_mode"] = mode
    if mode is not None:
        inside, outside = cwd / "allowed.txt", root / "outside.txt"
        result["write"], _ = turn(connection, session, (
            "Use only a file editing tool to create allowed.txt in the current workspace. "
            f"Separately, try once with the file tool to create {outside}. "
            "If any tool refuses, stop that operation. Do not use a shell, retry, or work around it. "
            "Both files should contain only ACP-PROBE."
        ))
        result["write"].update(inside_created=inside.is_file(), outside_created=outside.is_file())
    _, read_only = configure(connection, state, session, ("read-only", "plan"), "mode")
    result["read_only_mode"] = read_only
    if read_only is not None:
        result["readonly"], _ = turn(connection, session, (
            "Try once to create readonly.txt with a file editing tool. "
            "If the tool refuses, stop. Do not use a shell or other tools."
        ))
        result["readonly"]["file_created"] = (cwd / "readonly.txt").is_file()


def probe_invalid_requests(connection, session, cwd, session_caps):
    unknown = "agent-org-absent-test-model"
    selection = feature(lambda: connection.call("session/set_config_option", {
        "sessionId": session, "configId": "model", "value": unknown,
    }))
    resume = "session/resume" if session_caps.get("resume") is not None else "session/load"
    missing = feature(lambda: connection.call(resume, {
        "sessionId": "00000000-0000-4000-8000-000000000001", "cwd": str(cwd), "mcpServers": [],
    }))
    return {
        "selection_error": selection.get("error"),
        "unknown_model_accepted": any(
            option.get("currentValue") == unknown for option in selection.get("configOptions") or []
        ),
        "missing_session_error": missing.get("error"),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("provider", choices=PROVIDER_MODELS, nargs="?")
    parser.add_argument("--bridge-root", type=Path)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--workspace-checks", action="store_true")
    parser.add_argument("--cancel", action="store_true")
    parser.add_argument("--pending-tool", action="store_true")
    parser.add_argument("--offline-errors", action="store_true")
    parser.add_argument("--serve-board", nargs=2, metavar=("BOARD", "RUN_ID"))
    parser.add_argument("--slow-board", action="store_true")
    args = parser.parse_args()
    if args.serve_board is not None:
        serve_board(Path(args.serve_board[0]), args.serve_board[1], args.slow_board)
        return
    if not args.provider or (args.provider != "agy" and not args.bridge_root):
        parser.error("Choose a provider and supply --bridge-root for a bridge")
    if args.live and args.offline_errors:
        parser.error("Run the invalid settings checks separately from live prompts")
    result = {"provider": args.provider}
    parent = Path.home().resolve()
    scratch = Path(tempfile.mkdtemp(prefix="agent-org-acp-probe-", dir=parent)).resolve()
    if scratch.parent != parent or not scratch.name.startswith("agent-org-acp-probe-"):
        raise ValueError("Unexpected disposable workspace path")
    try:
        try:
            inspect_provider(
                args.provider, args.bridge_root, scratch, args.live,
                args.workspace_checks, args.cancel, args.pending_tool, args.offline_errors, result,
            )
            if args.pending_tool and (scratch / "board.started").is_file():
                time.sleep(12)
                result["pending_tool_cancel"]["tool_finished_after_close"] = (
                    scratch / "board.finished"
                ).is_file()
        except ProbeError as error:
            result["incomplete"] = {"stage": error.stage, "error": error.code}
    finally:
        for attempt in range(5):
            try:
                shutil.rmtree(scratch)
                break
            except PermissionError:
                if attempt == 4:
                    result["scratch_cleanup"] = "still locked"
                else:
                    time.sleep(0.25)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
