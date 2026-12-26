import json
import os

import pytest

from agent_org.runner import sandbox

pytestmark = pytest.mark.skipif(not sandbox.supported(), reason="needs Landlock ABI 6 on x86-64")

ATTEMPT = """
import json, os, socket, subprocess, sys, threading, ctypes, resource
given = json.load(sys.stdin)
def attempt():
    {body}
try:
    value = attempt()
    print(json.dumps({{"allowed": True, "value": value}}))
except (OSError, MemoryError, RuntimeError) as error:
    print(json.dumps({{"allowed": False, "error": type(error).__name__}}))
"""


def attempt(body, payload=None):
    return sandbox.run(ATTEMPT.format(body=body), payload)


def test_a_tool_reads_its_input_and_uses_its_directory_and_threads():
    result = attempt(
        "open('x', 'w').write('1'); t = threading.Thread(target=lambda: None); t.start(); t.join(); "
        "return given['text'] + open('x').read()", {"text": "看板"},
    )
    assert result == {"allowed": True, "value": "看板1"}


@pytest.mark.parametrize("body", [
    "return open(given).read()",
    "return os.listdir(os.path.dirname(given))",
    "return open(given, 'a').write('x')",
    "return open('/tmp/org-tool-escape', 'w').write('x')",
    "return os.listdir('/home')",
    "return os.listdir('/etc')",
    "return open('/proc/%d/environ' % os.getppid(), 'rb').read(1).hex()",
    "return os.kill(os.getppid(), 0)",
    "return resource.prlimit(os.getppid(), resource.RLIMIT_NOFILE)",
    "return socket.create_connection(('127.0.0.1', 9), 1)",
    "return socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b'x', ('127.0.0.1', 9))",
    "return socket.socket(socket.AF_NETLINK, socket.SOCK_RAW).fileno()",
    "return socket.socketpair()[0].fileno()",
    "return socket.socket(socket.AF_UNIX).connect(given)",
    "return os.chmod(given, 0o666)",
    "return os.chmod(os.path.dirname(given), 0o777)",
    "return os.chown(given, os.getuid(), os.getgid())",
    "return os.utime(given, (1, 1))",
    "return os.setxattr(given, 'user.x', b'x')",
    "return os.fork()",
    "return subprocess.run(['/bin/true']).returncode",
    "return os.execv('/bin/true', ['true'])",
    "return len(bytearray(1 << 30))",
])
def test_a_tool_cannot_leave_its_directory(tmp_path, body):
    secret = tmp_path / "secret"
    secret.write_text("secret", encoding="utf-8")
    assert attempt(body, str(secret))["allowed"] is False
    assert secret.read_text(encoding="utf-8") == "secret"


def test_a_tool_gets_no_environment(monkeypatch):
    monkeypatch.setenv("ORG_ADMIN_PASSWORD", "secret")
    assert "secret" not in json.dumps(attempt("return dict(os.environ)"))


def test_bad_tools_are_reported():
    with pytest.raises(ValueError, match="結束代碼"):
        sandbox.run("raise SystemExit(3)", None)
    with pytest.raises(ValueError, match="有效的 JSON"):
        sandbox.run("print('no')", None)
    with pytest.raises(ValueError, match="超過"):
        sandbox.run("while True: pass", None, timeout=0.5)
    with pytest.raises(ValueError, match="有效的 JSON"):
        sandbox.run(r"""print('"\\ud800"')""", None)
    with pytest.raises(ValueError):
        sandbox.run("print('x' * (3 << 20))", None)
    assert os.path.exists(sandbox.__file__)
