import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from agent_org import dev


@pytest.fixture
def repo(tmp_path):
    for name in ("src/agent_org/a.py", "src/agent_org/ui/static/app.js", "schemas/x.json", "runner/config.yaml"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("", encoding="utf-8")
    return tmp_path


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_watcher_reports_loaded_files_once_they_are_still(repo):
    watcher = dev.Watcher(repo)
    assert watcher.poll() == []
    # The page refreshes these by itself, and the settings page writes the configuration.
    write(repo / "src/agent_org/ui/static/app.js", "x")
    write(repo / "runner/config.yaml", "x")
    assert (watcher.poll(), watcher.poll()) == ([], [])

    write(repo / "src/agent_org/a.py", "x = 1")
    assert watcher.poll() == []
    write(repo / "src/agent_org/b.py", "x = 1")
    assert watcher.poll() == []
    assert watcher.poll() == ["src/agent_org/a.py", "src/agent_org/b.py"]
    assert watcher.poll() == []
    # Until a restart, a later report still includes the earlier changes.
    (repo / "schemas/x.json").unlink()
    watcher.poll()
    assert watcher.poll() == ["schemas/x.json", "src/agent_org/a.py", "src/agent_org/b.py"]
    watcher.mark_loaded()
    assert (watcher.poll(), watcher.poll()) == ([], [])


def test_syntax_errors_name_the_file_and_line(repo):
    write(repo / "src/agent_org/a.py", "x = 1\ndef f(:\n")
    write(repo / "src/agent_org/b.py", "x = 1\n")
    errors = dev.syntax_errors(repo, ["src/agent_org/a.py", "src/agent_org/b.py", "src/agent_org/gone.py"])
    assert len(errors) == 1 and errors[0].startswith("src/agent_org/a.py:2 ")


def test_static_versions_separate_styles_from_the_rest(repo):
    static = repo / "src/agent_org/ui/static"
    write(static / "css/a.css", "a")
    first = dev.static_versions(static)
    write(static / "css/a.css", "ab")
    second = dev.static_versions(static)
    assert second["css"] != first["css"] and second["app"] == first["app"]
    (static / "app.js").unlink()
    assert dev.static_versions(static)["app"] != second["app"]


def test_supervisor_restarts_until_the_child_is_closed(repo, monkeypatch, capsys):
    launches = []
    codes = iter([dev.RELOAD, 1, 130])

    def run_child(command, watcher):
        launches.append(command)
        return next(codes)

    monkeypatch.delenv("UV", raising=False)
    monkeypatch.setattr(dev, "_run_child", run_child)
    monkeypatch.setattr(dev, "_POLL_SECONDS", 0)
    # After a crash it waits for a change instead of starting again at once.
    monkeypatch.setattr(dev.Watcher, "poll", lambda self: ["src/agent_org/a.py"])
    assert dev.supervise(["--dev", "--port", "9000"], repo) == 130
    module = [sys.executable, "-m", "agent_org", "start"]
    assert launches[0] == [*module, "--port", "9000", "--reload"]
    # Only the first start opens a browser tab.
    assert launches[1] == launches[2] == [*module, "--port", "9000", "--no-browser", "--reload"]
    assert "已停止" in capsys.readouterr().out


def test_the_supervisor_process_does_not_load_dependencies():
    code = "import sys, agent_org.dev; print(sorted({'yaml', 'jsonschema', 'mcp', 'agent_org.cli'} & set(sys.modules)))"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, env=dict(os.environ))
    assert result.stdout.strip() == "[]"


def test_start_script_is_ascii_and_has_its_messages():
    script = (dev.REPO / "start.cmd").read_bytes()
    # cmd.exe skips parts of a batch file that contains multi-byte text.
    assert script.isascii()
    messages = (dev.REPO / "scripts" / "start-messages.txt").read_text(encoding="utf-8")
    keys = set(re.findall(r"call :say (\w+)", script.decode()))
    assert keys == {line.split(":", 1)[0] for line in messages.splitlines()}


@pytest.mark.skipif(os.name != "nt", reason="needs cmd.exe")
def test_start_script_offers_to_install_uv(tmp_path):
    (tmp_path / "scripts").mkdir()
    shutil.copy(dev.REPO / "start.cmd", tmp_path)
    shutil.copy(dev.REPO / "scripts" / "start-messages.txt", tmp_path / "scripts")
    (tmp_path / "git.cmd").write_text("", encoding="ascii")
    system = Path(os.environ["SystemRoot"]) / "System32"
    result = subprocess.run(
        ["cmd.exe", "/c", str(tmp_path / "start.cmd")], input=b"n\r\n\r\n", capture_output=True, timeout=10,
        env={**os.environ, "USERPROFILE": str(tmp_path), "PATH": f"{system};{tmp_path}"}, check=False,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    output = result.stdout.decode("utf-8", "replace")
    assert "要現在自動安裝 uv 嗎" in output and "沒有安裝 uv" in output
    assert result.returncode == 1 and not result.stderr
