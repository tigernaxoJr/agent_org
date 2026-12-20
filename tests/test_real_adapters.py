import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from threading import Event

import pytest

from agent_org.adapters import _process
from agent_org.adapters.agy import create_adapter as agy
from agent_org.adapters.base import Capability, RunError, RunRequest, Usage
from agent_org.adapters.claude import create_adapter as claude
from agent_org.adapters.codex import create_adapter as codex
from agent_org.adapters.outbox import read_outbox
from agent_org.adapters.registry import default_registry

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


@pytest.fixture
def process(monkeypatch):
    calls = []
    outputs = []

    def capture(argv, cwd, env, timeout, *, on_stdout=None, cancelled=None):
        calls.append((argv, cwd, env, timeout))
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


def test_codex_command(process, tmp_path):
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
    assert argv[-4:] == ["resume", "thread", "--", "-prompt"]
    assert "shell_tool" in argv
    assert "model_auto_compact_token_limit=170000" in argv
    assert 'mcp_servers.org.default_tools_approval_mode="approve"' in argv
    assert 'mcp_servers.org.enabled_tools=["get_card"]' in argv
    assert json.loads(next(x.split("=", 1)[1] for x in argv if x.startswith("developer_instructions="))) == (
        'Use "care".\nBegin.'
    )
    assert "--ignore-user-config" not in argv
    assert not any("dangerously" in part for part in argv)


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
    env = calls[0][2]
    assert env["PYTEST_ADDOPTS"] == " ".join(filter(None, (existing, "-p no:cacheprovider")))
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert env["RUFF_NO_CACHE"] == "true"
    assert os.environ.get("PYTEST_ADDOPTS") == calls[1][2].get("PYTEST_ADDOPTS") == existing
    assert "PYTHONDONTWRITEBYTECODE" not in calls[1][2]
    assert "RUFF_NO_CACHE" not in calls[1][2]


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


def test_claude_command_and_usage(process, tmp_path):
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
    assert argv[-2:] == ["--", "-hello"]
    assert env["CLAUDE_CONFIG_DIR"] == str(request.config_dir)
    assert calls[1][0][-4:] == ["--resume", "fixture-session", "--", "-hello"]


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
    assert Capability.MCP_STDIO not in adapter.capabilities
    assert Capability.WORKSPACE_WRITE_SANDBOX not in adapter.capabilities
    assert adapter.run_headless(RunRequest("x", tmp_path, 1, writable_root=tmp_path)).error == (
        RunError.OTHER
    )
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("factory", "code", "stdout", "stderr", "expected"),
    [
        (codex, 1, "", recorded("codex", "busy.stderr"), RunError.SESSION_BUSY),
        (codex, 1, "", "Error: Not logged in", RunError.AUTH),
        (claude, 1, '{"type":"result","is_error":true,"result":"Not logged in"}', "", RunError.AUTH),
        (claude, 0, '{"type":"result","is_error":true,"errors":["Quota exceeded"]}', "", RunError.QUOTA),
        (agy, 1, '{"status":"ERROR","error":"Conversation is locked"}', "", RunError.SESSION_BUSY),
        (agy, 1, '{"status":"ERROR","error":"Quota exhausted"}', "", RunError.QUOTA),
        (agy, 1, "unexpected format", "", RunError.OTHER),
        (codex, 0, "unknown future format", "", None),
    ],
)
def test_error_classification(process, tmp_path, factory, code, stdout, stderr, expected):
    _, outputs = process
    outputs.append((code, stdout, stderr))
    result = factory().run_headless(RunRequest("check", tmp_path, 5))
    assert result.error == expected
    assert result.usage is None
    assert bool(result.exit_code) == bool(expected)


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


def test_read_outbox_validates_results_and_cards(tmp_path, card):
    assert read_outbox(tmp_path) == []
    directory = tmp_path / ".org-outbox"
    directory.mkdir()
    card_file = directory / "02.json"
    result_file = directory / "01.json"
    result_file.write_text(json.dumps({"kind": "result", "summary": "Ready", "artifacts": ["a/b"]}))
    card_file.write_text(json.dumps({"kind": "card", "card": card}))
    (directory / "partial.tmp").write_text("{")
    assert [path for path, _ in read_outbox(tmp_path)] == [result_file, card_file]
    card_file.write_text(json.dumps({"kind": "card", "card": {}}))
    with pytest.raises(ValueError, match="02.json"):
        read_outbox(tmp_path)
    result_file.write_text(json.dumps({"kind": "result", "summary": "Ready", "outcome": "done"}))
    with pytest.raises(ValueError, match=r"01.json.*'outcome' was unexpected"):
        read_outbox(tmp_path)
    result_file.write_text(json.dumps({"kind": "result", "summary": "Ready", "artifacts": ["../a"]}))
    with pytest.raises(ValueError, match="01.json"):
        read_outbox(tmp_path)
