import json
import os
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from threading import Event

import pytest

from agent_org.adapters import _process
from agent_org.adapters._manifest import ManifestAdapter, _explanation
from agent_org.adapters.agy import create_adapter as agy
from agent_org.adapters.base import Capability, RunError, RunRequest, Usage
from agent_org.adapters.claude import create_adapter as claude
from agent_org.adapters.codex import create_adapter as codex
from agent_org.adapters.outbox import read_outbox, save_reply_messages
from agent_org.adapters.registry import default_registry
from agent_org.runner.web_login import _profile_env
from agent_org.runner.worktree import git

FIXTURES = Path(__file__).parent / "fixtures"


def recorded(provider, name):
    return (FIXTURES / provider / name).read_text(encoding="utf-8")


def test_capture_streams_before_the_process_exits_and_can_cancel(tmp_path):
    received = Event()
    lines = []

    def on_stdout(line):
        lines.append(line.strip())
        received.set()

    result = _process.capture(
        [sys.executable, "-u", "-c", "import time; print('ready'); time.sleep(30)"],
        tmp_path, dict(os.environ), 8, on_stdout=on_stdout, cancelled=received.is_set,
    )
    assert result.returncode == 130
    assert lines == ["ready"] and result.stdout.strip() == "ready"


def test_helper_that_keeps_the_output_open_does_not_hold_the_caller(tmp_path, monkeypatch):
    monkeypatch.setattr(_process, "_DRAIN_SECONDS", 0.5)
    helper = "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'], start_new_session=True)"
    began = time.monotonic()
    result = _process.capture(
        [sys.executable, "-c", f"import subprocess, sys; print('answer', flush=True); {helper}"],
        tmp_path, dict(os.environ), 30, on_stdout=lambda line: None,
    )
    assert (result.returncode, result.stdout.strip()) == (0, "answer")
    assert time.monotonic() - began < 7


def test_no_started_program_gets_the_secrets_of_the_server(tmp_path, monkeypatch):
    monkeypatch.setenv("ORG_ADMIN_PASSWORD", "server-secret")
    monkeypatch.setenv("ORG_OIDC_CLIENT_SECRET", "server-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "for-the-cli")
    # Git runs a shell alias the way it runs the hooks of a project.
    environments = [
        git(tmp_path, "-c", "alias.environment=!env", "environment").stdout,
        str(claude()._env(None)), str(_profile_env(codex(), None)),
    ]
    assert all("for-the-cli" in text and "server-secret" not in text for text in environments)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows job object")
def test_command_ends_when_its_parent_is_killed(tmp_path):
    child = "import socket, sys, time; s = socket.create_connection(('127.0.0.1', int(sys.argv[1]))); time.sleep(30)"
    parent = (
        "import os, sys; from pathlib import Path; from agent_org.adapters import _process; "
        "_process.capture([sys.executable, '-c', *sys.argv[1:]], Path.cwd(), dict(os.environ), 30)"
    )
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(8)
        port = str(listener.getsockname()[1])
        process = subprocess.Popen([sys._base_executable, "-c", parent, child, port], cwd=tmp_path,
                                   env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
        try:
            connection, _ = listener.accept()
        finally:
            process.kill()
            process.wait()
        with connection:
            connection.settimeout(5)
            try:
                assert connection.recv(1) == b""
            except ConnectionResetError:
                pass


@pytest.mark.skipif(sys.platform != "win32", reason="Windows consoles")
def test_console_interrupts_do_not_reach_the_command(tmp_path, monkeypatch):
    flags = []
    popen = subprocess.Popen

    def record(*args, **kwargs):
        flags.append(kwargs["creationflags"])
        return popen(*args, **kwargs)

    monkeypatch.setattr(_process.subprocess, "Popen", record)
    _process.capture([sys.executable, "-c", ""], tmp_path, dict(os.environ), 8)
    assert flags[0] & subprocess.CREATE_NEW_PROCESS_GROUP


def test_capture_sends_a_long_prompt_on_standard_input(tmp_path):
    prompt = "提示詞\n" * 20000
    result = _process.capture(
        [sys.executable, "-c", "import sys; print(len(sys.stdin.buffer.read().decode('utf-8')))"],
        tmp_path, dict(os.environ), 8, stdin=prompt,
    )
    assert result.stdout.strip() == str(len(prompt))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows command lookup")
def test_npm_shim_runs_its_program_directly(tmp_path):
    env = {"PATH": str(tmp_path)}
    assert _process.program(["tool", "x"], env) == ["tool", "x"]
    (tmp_path / "tool.cmd").write_text(
        'IF EXIST "%dp0%\\node.exe" (\n  SET "_prog=%dp0%\\node.exe"\n)\n'
        '"%_prog%"  "%dp0%\\node_modules\\tool\\cli.js" %*\n', encoding="utf-8",
    )
    with pytest.raises(FileNotFoundError, match="(?i)tool.cmd"):
        _process.program(["tool", "x"], env)
    script = tmp_path / "node_modules" / "tool" / "cli.js"
    script.parent.mkdir(parents=True)
    script.touch()
    with pytest.raises(FileNotFoundError, match="node"):
        _process.program(["tool", "x"], env)
    (tmp_path / "node.exe").touch()
    prompt = 'a "b" & c'
    assert _process.program(["tool", prompt], env) == [str(tmp_path / "node.exe"), str(script), prompt]


@pytest.fixture
def prompts():
    """What each command received on standard input."""
    return []


@pytest.fixture
def process(monkeypatch, prompts):
    calls = []
    outputs = []

    def capture(argv, cwd, env, timeout, *, stdin=None, on_stdout=None, cancelled=None):
        calls.append((argv, cwd, env, timeout))
        prompts.append(stdin)
        code, stdout, stderr = outputs.pop(0) if outputs else (0, "", "")
        if on_stdout:
            for line in stdout.splitlines():
                on_stdout(line)
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    monkeypatch.setattr(_process, "capture", capture)
    return calls, outputs


@pytest.mark.parametrize(
    ("provider", "factory", "seed", "resume", "session_id", "env_name", "first", "delta"),
    [
        ("codex", codex, "seed.jsonl", "resume.jsonl", "fixture-thread", "CODEX_HOME",
         Usage(9728, 2024, 5), Usage(35452, 248, 117)),
        ("agy", agy, "seed.json", "resume.json", "fixture-conversation", "USERPROFILE",
         Usage(0, 13499, 580), Usage(0, 14475, 46)),
    ],
)
def test_cumulative_usage(
    process, tmp_path, provider, factory, seed, resume, session_id, env_name, first, delta,
):
    calls, outputs = process
    outputs.extend((0, recorded(provider, name), "") for name in (seed, resume, resume))
    profile = tmp_path / "profile"
    req = RunRequest("first", tmp_path, 17, config_dir=profile)
    adapter = factory()
    initial = adapter.run_headless(req)
    assert initial.session_id == session_id
    assert initial.usage == first
    continued = adapter.resume(req, session_id)
    assert continued.resumed and continued.usage == delta
    assert factory().resume(req, session_id).usage is None
    assert calls[0][1] == tmp_path
    assert calls[0][2][env_name] == str(profile)
    assert calls[0][3] == 17


def test_codex_command(process, prompts, tmp_path):
    calls, _ = process
    request = RunRequest(
        "-prompt", tmp_path, 8, model="economy", session_id="thread",
        mcp_cmd=("python", 'file "quoted".py'), writable_root=tmp_path,
        auto_compact_tokens=170000,
    )
    codex().run_headless(
        request, instructions='Use "care".\nBegin.',
        tools={"allow": ["get_card"], "deny": ["destructive_shell"]},
    )
    argv, *_ = calls[0]
    assert argv[:5] == ["codex", "exec", "--json", "-c", "approval_policy=never"]
    assert argv[argv.index("-C") + 1] == str(tmp_path)
    assert argv[argv.index("-s") + 1] == "workspace-write"
    assert argv[-3:] == ["resume", "thread", "-"] and prompts == ["-prompt"]
    assert "shell_tool" in argv
    assert "model_auto_compact_token_limit=170000" in argv
    assert 'mcp_servers.org.default_tools_approval_mode="approve"' in argv
    assert "mcp_servers.org.required=true" in argv
    assert "mcp_servers.org.tool_timeout_sec=120" in argv
    assert 'mcp_servers.org.enabled_tools=["get_card"]' in argv
    assert {"apps", "plugins", "in_app_local_automation"} <= {
        feature for flag, feature in pairwise(argv) if flag == "--disable"
    }
    assert json.loads(next(x.split("=", 1)[1] for x in argv if x.startswith("developer_instructions="))) == (
        'Use "care".\nBegin.'
    )
    assert "--ignore-user-config" not in argv
    assert not any("dangerously" in part for part in argv)


def test_required_board_startup_failure(process, tmp_path):
    _, outputs = process
    outputs.append((1, "", "required MCP servers failed to initialize: org: connection closed"))
    result = codex().run_headless(RunRequest("work", tmp_path, 5, mcp_cmd=("python", "board.py")))
    assert result.error is RunError.BOARD_UNAVAILABLE


def test_headless_assistant_stream_contracts(process, tmp_path):
    calls, outputs = process
    updates = []
    request = RunRequest("task", tmp_path, 5, on_text=updates.append)
    outputs.append((0, recorded("codex", "edit.jsonl"), ""))
    assert codex().run_headless(request).message == "Done"
    assert updates == ["Done"]
    updates.clear()
    outputs.append((0, "\n".join(map(json.dumps, [
        {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {
            "type": "input_json_delta", "partial_json": "private tool data",
        }}},
        {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {
            "type": "text_delta", "text": "Hello",
        }}},
        {"type": "result", "result": "Hello"},
    ])), ""))
    assert claude().run_headless(request).message == "Hello"
    assert updates == ["Hello"]
    assert "--include-partial-messages" in calls[-1][0]
    assert Capability.HEADLESS_TEXT_STREAM not in agy().capabilities


def codex_message(text):
    return {"type": "item.completed", "item": {"type": "agent_message", "text": text}}


def claude_delta(text):
    return {"type": "stream_event", "event": {
        "type": "content_block_delta", "delta": {"type": "text_delta", "text": text},
    }}


def test_streamed_messages_are_separated(process, tmp_path):
    _, outputs = process
    updates = []
    request = RunRequest("task", tmp_path, 5, on_text=updates.append)
    outputs.append((0, "\n".join(map(json.dumps, [
        codex_message("I will look."), codex_message("Done."), {"type": "turn.completed"},
    ])), ""))
    assert codex().run_headless(request).message == "Done."
    assert "".join(updates) == "I will look.\n\nDone."
    updates.clear()
    start = {"type": "stream_event", "event": {"type": "message_start"}}
    outputs.append((0, "\n".join(map(json.dumps, [
        start, claude_delta("I will"), claude_delta(" look."), start, claude_delta("Done."),
        {"type": "result", "result": "Done."},
    ])), ""))
    claude().run_headless(request)
    assert "".join(updates) == "I will look.\n\nDone."


def test_text_with_split_emoji_and_line_separators(process, tmp_path):
    _, outputs = process
    updates = []
    request = RunRequest("task", tmp_path, 5, on_text=updates.append)
    outputs.append((0, "\n".join(map(json.dumps, [
        claude_delta("Hi \ud83d"), claude_delta("\ude00!"), claude_delta("\ud83d"),
        {"type": "result", "result": "Hi \ud83d\ude00!\ud83d"},
    ])), ""))
    result = claude().run_headless(request)
    assert "".join(updates) == result.message == "Hi 😀!\ufffd"
    # JSON allows these characters unescaped inside strings.
    text = "one\u2028two\u0085three"
    outputs.append((0, json.dumps(codex_message(text), ensure_ascii=False) + "\n", ""))
    assert codex().run_headless(RunRequest("task", tmp_path, 5)).message == text


def test_unreadable_output_is_not_a_success(process, tmp_path):
    _, outputs = process
    request = RunRequest("task", tmp_path, 5)
    answer = {"status": "SUCCESS", "response": "Hello", "conversation_id": "c"}
    outputs.append((0, "A new version is available.\n" + json.dumps(answer, indent=2) + "\nBye\n", ""))
    result = agy().run_headless(request)
    assert (result.exit_code, result.message, result.session_id) == (0, "Hello", "c")
    for factory in (codex, claude, agy):
        outputs.append((0, "Something else happened", ""))
        result = factory().run_headless(request)
        assert result.exit_code == 1 and result.error == RunError.OTHER


def test_codex_turn_outcome_decides_after_a_retry(process, tmp_path):
    _, outputs = process
    retry = {"type": "error", "message": "Reconnecting... 1/5"}
    request = RunRequest("task", tmp_path, 5)
    outputs.append((0, "\n".join(map(json.dumps, [
        retry, codex_message("Done."), {"type": "turn.completed"},
    ])), ""))
    result = codex().run_headless(request)
    assert (result.exit_code, result.error, result.message) == (0, None, "Done.")
    outputs.append((0, "\n".join(map(json.dumps, [retry, {"type": "turn.failed"}])), ""))
    assert codex().run_headless(request).exit_code == 1


def test_only_a_prompt_argument_is_cut_to_fit_the_command_line(process, prompts, tmp_path):
    calls, _ = process
    instructions, handoff = 'Rule "x".\n' * 20000, "progress " * 100
    request = RunRequest(
        f"Do the task.\n{instructions}\n{handoff}", tmp_path, 5,
        shortenable=(instructions, handoff),
    )
    codex().run_headless(request)
    assert prompts == [request.prompt] and request.prompt not in calls[0][0]
    agy().run_headless(request)
    argv = calls[1][0]
    assert _process.excess_length(argv) == 0
    assert argv[-1].count("more characters were cut") == 1 and handoff in argv[-1]
    result = agy().run_headless(RunRequest("x" * 200000, tmp_path, 5))
    assert len(calls) == 2
    assert result.error == RunError.TOO_LONG and "命令列上限" in result.stderr


def test_changed_version_keeps_capabilities_whose_flags_remain(process):
    _, outputs = process
    adapter = claude()
    capabilities = adapter.manifest["capabilities"]
    flags = {part for part in capabilities["run_headless"]["cmd"] if part.startswith("-")}
    flags.update(*map(ManifestAdapter._flags, capabilities.values()))
    # agy prints its help on standard error.
    outputs.append((0, "", " ".join(sorted(flags))))
    assert adapter.offline_contract() == adapter.capabilities
    outputs.append((0, " ".join(sorted(flags - {"--autocompact"})), ""))
    assert adapter.capabilities - adapter.offline_contract() == {Capability.AUTO_COMPACT_THRESHOLD}
    outputs.append((0, " ".join(sorted(flags - {"--tools"})), ""))
    assert adapter.offline_contract() == set()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sandbox workaround")
@pytest.mark.parametrize("existing", [None, "-q --strict-markers"])
def test_codex_headless_cache_environment(process, tmp_path, monkeypatch, existing):
    calls, _ = process
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    monkeypatch.delenv("RUFF_NO_CACHE", raising=False)
    if existing is None:
        monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    else:
        monkeypatch.setenv("PYTEST_ADDOPTS", existing)
    request = RunRequest("task", tmp_path, 5, writable_root=tmp_path)
    codex().run_headless(request)
    claude().run_headless(request)
    for call in calls[:2]:
        env = call[2]
        assert env["PYTEST_ADDOPTS"] == " ".join(filter(None, (existing, "-p no:cacheprovider")))
        assert env["PYTHONDONTWRITEBYTECODE"] == "1"
        assert env["RUFF_NO_CACHE"] == "true"
    assert os.environ.get("PYTEST_ADDOPTS") == existing
    assert "PYTHONDONTWRITEBYTECODE" not in os.environ
    assert "RUFF_NO_CACHE" not in os.environ


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sandbox cleanup")
def test_codex_sandbox_cleanup_command(process, tmp_path):
    calls, _ = process
    adapter = codex()
    assert Capability.SANDBOX_CLEANUP in adapter.capabilities
    assert Capability.SANDBOX_CLEANUP not in claude().capabilities
    profile = tmp_path / "profile"
    adapter.sandbox_cleanup(tmp_path, "test-card", config_dir=profile)
    argv, cwd, env, _ = calls[0]
    assert argv == [
        "codex", "sandbox", "-c", 'sandbox_mode="workspace-write"', "--",
        "cmd.exe", "/d", "/c", "rmdir", "/s", "/q", "test-card",
    ]
    assert cwd == tmp_path
    assert env["CODEX_HOME"] == str(profile)
    with pytest.raises(ValueError, match="Invalid sandbox cleanup"):
        adapter.sandbox_cleanup(tmp_path, "../other")
    assert len(calls) == 1


@pytest.mark.parametrize("use_rollout", [False, True])
def test_codex_first_edit_and_phase_usage(process, tmp_path, monkeypatch, use_rollout):
    _, outputs = process
    outputs.append((0, recorded("codex", "edit.jsonl"), ""))
    start = datetime(2026, 12, 20, 10, tzinfo=UTC).timestamp()
    monkeypatch.setattr("agent_org.adapters._manifest.time", lambda: start)
    if use_rollout:
        sessions = tmp_path / "sessions"
        sessions.mkdir()
        (sessions / "rollout-00000000-0000-4000-8000-000000000001.jsonl").write_text(
            recorded("codex", "edit-rollout.jsonl"), encoding="utf-8"
        )
    result = codex().run_headless(RunRequest("task", tmp_path, 5, config_dir=tmp_path))
    assert result.phase_split.method == "estimated"
    assert result.phase_split.first_edit_at == start + 2
    assert result.exploration_usage == (Usage(9, 21, 5) if use_rollout else Usage(10, 30, 8))
    assert result.modification_usage == (Usage(21, 69, 19) if use_rollout else Usage(20, 60, 16))


def test_claude_first_edit_uses_unique_assistant_messages(process, tmp_path):
    _, outputs = process
    outputs.append((0, recorded("claude", "edit.jsonl"), ""))
    result = claude().run_headless(RunRequest("task", tmp_path, 5))
    assert result.phase_split.method == "estimated"
    assert result.phase_split.first_edit_at == datetime(2026, 12, 20, 10, 0, 2, tzinfo=UTC).timestamp()
    assert result.exploration_usage == Usage(14, 20, 12)
    assert result.modification_usage == Usage(6, 3, 5)


@pytest.mark.parametrize(
    ("factory", "provider", "fixture", "read_only", "method"),
    [
        (codex, "codex", "seed.jsonl", False, "exact"),
        (claude, "claude", "seed.jsonl", False, "exact"),
        (agy, "agy", "seed.json", True, "exact"),
        (agy, "agy", "seed.json", False, "unavailable"),
    ],
)
def test_no_edit_or_unobservable_edits(process, tmp_path, factory, provider, fixture, read_only, method):
    _, outputs = process
    outputs.append((0, recorded(provider, fixture), ""))
    result = factory().run_headless(RunRequest("task", tmp_path, 5, read_only=read_only))
    assert result.phase_split.method == method
    assert result.phase_split.first_edit_at is None
    assert result.exploration_usage == (result.usage if method == "exact" else None)
    assert result.modification_usage == (Usage(0, 0, 0) if method == "exact" else None)


def test_codex_keeps_shell_under_scope_with_destructive_deny(process, tmp_path):
    calls, _ = process
    request = RunRequest("task", tmp_path, 8, writable_root=tmp_path, git_safe_dirs=(tmp_path,))
    codex().run_headless(
        request, tools={"allow": ["shell", "run_tests"], "deny": ["destructive_shell"]},
    )
    codex().run_headless(
        RunRequest("task", tmp_path, 8),
        tools={"allow": ["shell"], "deny": ["destructive_shell"]},
    )
    scoped, unscoped = calls[0][0], calls[1][0]
    assert "shell_tool" not in scoped
    assert "shell_tool" in unscoped
    env = calls[0][2]
    assert env["GIT_CONFIG_KEY_0"] == "safe.directory"
    assert env["GIT_CONFIG_VALUE_0"] == tmp_path.resolve().as_posix()


def test_read_only_runs_cannot_write_but_can_read(process, tmp_path):
    calls, _ = process
    tools = {"allow": ["read_repo", "get_card"], "deny": ["destructive_shell"]}
    request = RunRequest("task", tmp_path, 8, read_only=True)
    codex().run_headless(request, tools=tools)
    claude().run_headless(request, tools=tools)
    # Codex reads files through its shell, which this sandbox keeps from writing.
    assert [value for flag, value in pairwise(calls[0][0]) if flag == "-s"] == ["read-only"]
    assert "shell_tool" not in calls[0][0]
    assert [value for flag, value in pairwise(calls[1][0]) if flag == "--permission-mode"] == ["dontAsk"]
    assert calls[1][0][calls[1][0].index("--tools") + 1] == "Glob,Grep,Read"
    # A role that may not even read keeps no shell.
    codex().run_headless(request, tools={"allow": ["web"], "deny": []})
    assert "shell_tool" in calls[2][0]
    both = codex().run_headless(RunRequest("task", tmp_path, 8, read_only=True, writable_root=tmp_path))
    assert both.error == RunError.OTHER and len(calls) == 3


@pytest.mark.parametrize("deny_writes", [False, True])
def test_report_artifacts_respect_role_permissions(process, tmp_path, deny_writes):
    calls, _ = process
    request = RunRequest("Deliver a report", tmp_path, 8, read_only=True, report_artifacts=True)
    tools = {"allow": [], "deny": ["destructive_shell", "write_repo"] if deny_writes else ["destructive_shell"]}
    codex().run_headless(request, tools=tools)
    claude().run_headless(request, tools=tools)
    agy().run_headless(request, tools=tools)
    arguments = [call[0] for call in calls]
    assert [value for flag, value in pairwise(arguments[0]) if flag == "-s"] == ["workspace-write"]
    assert "shell_tool" in arguments[0]
    assert [value for flag, value in pairwise(arguments[1]) if flag == "--permission-mode"] == ["acceptEdits"]
    assert arguments[1][arguments[1].index("--tools") + 1] == ("" if deny_writes else "Edit,Write")
    assert [value for flag, value in pairwise(arguments[2]) if flag == "--mode"] == ["plan"]
    assert "```org-outbox" in arguments[2][-1]


def test_claude_scoped_shell_is_limited_to_command_prefixes(process, tmp_path):
    calls, _ = process
    request = RunRequest("task", tmp_path, 8, writable_root=tmp_path)
    claude().run_headless(
        request,
        tools={"allow": ["edit_repo", "git_commit", "run_tests", "shell"],
               "deny": ["destructive_shell"]},
    )
    argv = calls[0][0]
    assert argv[argv.index("--tools") + 1] == "Bash,Edit,Write"
    allowed = argv[argv.index("--allowedTools") + 1].split(",")
    assert "Bash(git commit:*)" in allowed and "Bash(uv run pytest:*)" in allowed
    assert not any(pattern in ("Bash", "Bash(*)") for pattern in allowed)
    claude().run_headless(request, tools={"allow": ["edit_repo"]})
    assert "Bash" not in calls[1][0][calls[1][0].index("--tools") + 1]


def test_claude_web_role_can_use_the_web_tools_without_a_prompt(process, tmp_path):
    calls, _ = process
    request = RunRequest(
        "task", tmp_path, 8, mcp_cmd=("python", "-m", "server"), writable_root=tmp_path,
    )
    for tools in (
        {"allow": ["web", "get_card"], "deny": ["destructive_shell"]},
        {"allow": ["web", "git_commit"], "deny": ["destructive_shell"]},
        {"allow": ["web", "get_card"], "deny": ["web"]},
        {"allow": ["get_card"]},
    ):
        claude().run_headless(request, tools=tools)
    allowed = [
        {name for flag, value in pairwise(argv) if flag == "--allowedTools"
         for name in value.split(",")}
        for argv, *_ in calls
    ]
    assert set(calls[0][0][calls[0][0].index("--tools") + 1].split(",")) == {"WebFetch", "WebSearch"}
    assert {"WebFetch", "WebSearch", "Bash(git commit:*)"} <= allowed.pop(1)
    assert allowed == [
        {"WebFetch", "WebSearch", "mcp__org__get_card"}, {"mcp__org__get_card"}, {"mcp__org__get_card"},
    ]


def test_claude_command_and_usage(process, prompts, tmp_path):
    calls, outputs = process
    outputs.extend((0, recorded("claude", name), "") for name in ("seed.jsonl", "resume.json"))
    request = RunRequest(
        "-hello", tmp_path, 15, config_dir=tmp_path / "config", model="haiku",
        mcp_cmd=("python", "-m", "server"), writable_root=tmp_path,
    )
    adapter = claude()
    first = adapter.run_headless(
        request, instructions="Follow role instructions.",
        tools={"allow": ["read_repo", "shell", "get_card", "write_task_card"],
               "deny": ["write_task_card"]},
    )
    assert first.usage == Usage(15351, 13669, 4)
    resumed = adapter.resume(request, first.session_id)
    raw = json.loads(recorded("claude", "resume.json"))["usage"]
    assert resumed.resumed and resumed.usage == Usage(
        raw["cache_read_input_tokens"], raw["input_tokens"] + raw["cache_creation_input_tokens"],
        raw["output_tokens"],
    )
    argv, _, env, _ = calls[0]
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    assert argv[argv.index("--append-system-prompt") + 1] == "Follow role instructions."
    assert argv[argv.index("--setting-sources") + 1] == ""
    assert "--strict-mcp-config" in argv
    assert argv[argv.index("--tools") + 1] == "Glob,Grep,Read"
    assert argv[argv.index("--allowedTools") + 1] == "mcp__org__get_card"
    assert json.loads(argv[argv.index("--mcp-config") + 1]) == {
        "mcpServers": {"org": {"command": "python", "args": ["-m", "server"]}},
    }
    assert "-hello" not in argv and prompts == ["-hello", "-hello"]
    assert env["CLAUDE_CONFIG_DIR"] == str(request.config_dir)
    assert calls[1][0][-2:] == ["--resume", "fixture-session"]


def test_agy_outbox_and_unsupported_write_scope(process, tmp_path):
    calls, _ = process
    adapter = agy()
    request = RunRequest("do it", tmp_path, 15, mcp_cmd=("unused-server",))
    adapter.run_headless(request, instructions="ROLE")
    argv = calls[0][0]
    assert argv[-2] == "-p"
    assert argv[-1].startswith("ROLE\n")
    assert ".org-outbox" in argv[-1] and argv[-1].endswith("do it")
    assert "unused-server" not in argv
    adapter.run_headless(RunRequest("do it", tmp_path, 15, read_only=True))
    assert "```org-outbox" in calls.pop()[0][-1]
    assert Capability.MCP_STDIO not in adapter.capabilities
    assert Capability.WORKSPACE_WRITE_SANDBOX not in adapter.capabilities
    assert adapter.run_headless(RunRequest("x", tmp_path, 1, writable_root=tmp_path)).error == (
        RunError.OTHER
    )
    assert len(calls) == 1


def ended(provider, text):
    """The last event of a run that this CLI gave up with these words."""
    return json.dumps(
        {"type": "turn.failed", "error": {"message": text}} if provider is codex
        else {"type": "result", "is_error": True, "result": text}
    )


@pytest.mark.parametrize(
    ("factory", "code", "stdout", "stderr", "expected"),
    [
        (codex, 1, ended(codex, (
            "Your access token could not be refreshed because your refresh token was revoked. "
            "Please log out and sign in again."
        )), "", RunError.AUTH),
        (codex, 1, ended(codex, "unexpected status 401 Unauthorized: Unknown error"), "", RunError.AUTH),
        (claude, 1, ended(claude, "Failed to authenticate: OAuth session expired and could not be refreshed"),
         "", RunError.AUTH),
        (claude, 1, ended(claude, 'API Error: 401 {"error":{"type":"authentication_error"}} · Please run /login'),
         "", RunError.AUTH),
        (codex, 1, ended(codex, "You\u2019ve hit your usage limit. Upgrade to Pro or try again at 3:05 PM."),
         "", RunError.QUOTA),
        (claude, 1, ended(claude, "You've hit your limit · resets 3pm (Asia/Taipei)"), "", RunError.QUOTA),
        # The service may report the limit as data only.
        (claude, 1, json.dumps({"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "rateLimitType": "five_hour", "resetsAt": time.time() + 900,
        }}) + "\n" + ended(claude, "API Error"), "", RunError.QUOTA),
        # Another program on standard error, or an error the CLI got over, did not end the run.
        (codex, 1, ended(codex, "stream disconnected before completion"),
         "The github MCP server is not logged in", RunError.OTHER),
        (codex, 1, ('{"type":"error","message":"Reconnecting... 1/5 (Rate limit reached)"}\n'
         '{"type":"item.completed","item":{"type":"agent_message","text":"Working."}}'), "panicked", RunError.OTHER),
        (codex, 124, '{"type":"error","message":"Reconnecting... 1/5 (Rate limit reached)"}', "", RunError.TIMEOUT),
        (codex, 1, "", recorded("codex", "busy.stderr"), RunError.SESSION_BUSY),
        (codex, 1, "", "Error: Not logged in", RunError.AUTH),
        (claude, 1, '{"type":"result","is_error":true,"result":"Not logged in"}', "", RunError.AUTH),
        (claude, 0, '{"type":"result","is_error":true,"errors":["Quota exceeded"]}', "", RunError.QUOTA),
        (codex, 1, ('{"type":"turn.failed","error":{"message":"Your workspace is out of credits. '
         'Ask your workspace owner to refill in order to continue."}}'), "", RunError.QUOTA),
        (agy, 1, '{"status":"ERROR","error":"Conversation is locked"}', "", RunError.SESSION_BUSY),
        (agy, 1, '{"status":"ERROR","error":"Quota exhausted"}', "", RunError.QUOTA),
        (agy, 1, "unexpected format", "", RunError.OTHER),
        (codex, 0, "unknown future format", "", RunError.OTHER),
        (codex, 0, '{"type":"future.event"}', "", None),
    ],
)
def test_error_classification(process, tmp_path, factory, code, stdout, stderr, expected):
    _, outputs = process
    outputs.append((code, stdout, stderr))
    result = factory().run_headless(RunRequest("check", tmp_path, 5))
    assert result.error == expected
    assert result.usage is None
    assert bool(result.exit_code) == bool(expected)


def test_failure_says_what_the_cli_said_without_secrets_and_reminders(process, tmp_path):
    _, outputs = process
    request = RunRequest("task", tmp_path, 60)
    reminder = "warning: model_reasoning_effort is deprecated, use --effort\n"
    outputs.append((1, ended(codex, "Incorrect API key provided: sk-abc123def456"), reminder))
    assert codex().run_headless(request).failure == "Incorrect API key provided: [redacted]"
    outputs.append((1, "", f"{reminder}Error: no such model\n"))
    assert codex().run_headless(request).failure == "Error: no such model"
    outputs.append((1, "", reminder))
    assert "結束代碼 1" in codex().run_headless(request).failure
    outputs.append((124, ended(claude, "x"), ""))
    assert "超過時間上限（60 秒）" in claude().run_headless(request).failure


def test_interactive_inherits_terminal(monkeypatch, tmp_path):
    calls = []

    def run(argv, **kwargs):
        if argv[0] == "agy":
            content = (tmp_path / "AGENTS.md").read_text(encoding="utf-8")
            assert "role details" in content
            assert ".org-outbox" in content
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", run)
    for factory in (codex, claude, agy):
        assert factory().launch_interactive(tmp_path, "role details", ("server",)) == 0
    assert "developer_instructions=" in " ".join(calls[0][0])
    assert "--append-system-prompt" in calls[1][0]
    assert not (tmp_path / "AGENTS.md").exists()
    assert all("stdin" not in opts and opts["cwd"] == tmp_path for _, opts in calls)


def test_version_and_auth_discovery(process, tmp_path):
    calls, outputs = process
    outputs.extend([(0, "codex-cli 0.179.0\n", ""), (0, "", ""), (1, "", ""), (124, "", "")])
    adapter = codex()
    assert adapter.version(cwd=tmp_path) == "codex-cli 0.179.0"
    assert adapter.auth_status(cwd=tmp_path) is True
    assert adapter.auth_status(cwd=tmp_path) is False
    assert adapter.auth_status(cwd=tmp_path) is None
    assert calls[0][0] == ["codex", "--version"]
    assert calls[1][0] == ["codex", "login", "status"]
    registry = default_registry()
    assert [registry.get(x).provider for x in ("codex", "claude", "agy")] == ["codex", "claude", "agy"]


def test_process_stdin_is_closed(tmp_path):
    completed = _process.capture(
        [sys.executable, "-c", "import sys; print(len(sys.stdin.read()))"],
        tmp_path, os.environ.copy(), 5,
    )
    assert completed.returncode == 0
    assert completed.stdout.strip() == "0"


def test_timeout_kills_process_tree(tmp_path):
    marker = tmp_path / "marker"
    worker = (
        "import sys, time; from pathlib import Path; "
        "print('worker started', flush=True); time.sleep(3); Path(sys.argv[1]).touch()"
    )
    parent = (
        "import subprocess, sys; "
        "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]]).wait()"
    )
    result = _process.capture(
        [sys.executable, "-c", parent, worker, str(marker)], tmp_path, os.environ.copy(), 1,
    )
    assert result.returncode == 124
    assert "timed out" in result.stderr
    assert "worker started" in result.stdout
    time.sleep(2.5)
    assert not marker.exists()


def test_reply_messages_become_outbox_files(tmp_path):
    assert save_reply_messages(tmp_path, "只有文字") == "只有文字"
    assert not (tmp_path / ".org-outbox").exists()
    result = {"kind": "result", "summary": "ok"}
    project = {"kind": "project", "project": {"id": "a"}}
    reply = "開頭\n" + "".join(f"```org-outbox\n{json.dumps(item)}\n```\n" for item in (result, project)) + "結尾"
    assert save_reply_messages(tmp_path, reply) == "開頭\n結尾"
    assert [message for _, message in read_outbox(tmp_path)] == [result, project]
    windows = tmp_path / "windows"
    windows.mkdir()
    assert save_reply_messages(windows, reply.replace("\n", "\r\n")) == "開頭\n結尾"
    assert [message for _, message in read_outbox(windows)] == [result, project]
    cut = tmp_path / "cut"
    cut.mkdir()
    assert save_reply_messages(cut, '開頭\n```org-outbox\n{"kind":') == "開頭"
    with pytest.raises(ValueError, match="Invalid outbox file"):
        read_outbox(cut)


def test_read_outbox_validates_results_and_cards(tmp_path, card):
    assert read_outbox(tmp_path) == []
    directory = tmp_path / ".org-outbox"
    directory.mkdir()
    card_file = directory / "02.json"
    result_file = directory / "01.json"
    result_file.write_text(json.dumps({"kind": "result", "summary": "Ready", "artifacts": [r"a\b"]}))
    card_file.write_text(json.dumps({"kind": "card", "card": card}))
    (directory / "partial.tmp").write_text("{")
    assert [path for path, _ in read_outbox(tmp_path)] == [result_file, card_file]
    # PowerShell 5.1 writes a byte order mark. The board, not this channel, checks cards.
    card_file.write_text(json.dumps({"kind": "card", "card": {"title": "看板"}}), encoding="utf-8-sig")
    assert read_outbox(tmp_path)[1][1]["card"] == {"title": "看板"}
    result_file.write_text(json.dumps({"kind": "result", "summary": "Ready", "outcome": "done"}))
    assert read_outbox(tmp_path)[0][1]["outcome"] == "done"
    result_file.write_text(json.dumps({"kind": "result", "summary": "Ready", "outcome": "maybe"}))
    with pytest.raises(ValueError, match=r"01.json.*'maybe' is not one of"):
        read_outbox(tmp_path)
    rejected = []
    assert [path for path, _ in read_outbox(tmp_path, rejected)] == [card_file]
    assert len(rejected) == 1 and "01.json" in rejected[0]
    result_file.write_text(json.dumps({"kind": "result", "summary": "Ready", "artifacts": [r"..\a"]}))
    with pytest.raises(ValueError, match="01.json"):
        read_outbox(tmp_path)


def test_a_long_failure_is_masked_before_it_is_shortened():
    key = "-----BEGIN PRIVATE KEY-----\n\nKEY-CONTENT\n-----END PRIVATE KEY-----\n"
    shown = _explanation("Error: request failed\n" + key + "details " * 480)
    assert "KEY-CONTENT" not in shown and "request failed" in shown and len(shown) < 700
