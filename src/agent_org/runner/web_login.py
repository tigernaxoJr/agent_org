"""Interactive CLI login sessions relayed to the web UI for headless/container deployments.

The server runs the provider's official login command, relays browser input to that
command, and checks ``auth_status`` when it exits. The CLI handles credential storage.
"""

import logging
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from threading import Lock, Thread, Timer
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit
from uuid import uuid4

from agent_org.adapters import _process
from agent_org.adapters.base import Adapter, Capability
from agent_org.runner.providers import profile_directory
from agent_org.state import RuntimeState

LOG = logging.getLogger(__name__)
LOGIN_TIMEOUT_SECONDS = 600.0
INSTALL_TIMEOUT_SECONDS = 180.0
_INSTALL_COMMANDS: dict[str, list[str]] = {
    "codex": ["npm", "install", "-g", "@openai/codex"],
    "claude": ["npm", "install", "-g", "@anthropic-ai/claude-code"],
    "agy": ["/bin/sh", "-c", "curl -fsSL https://antigravity.google/cli/install.sh | bash"],
}


def install_cli(provider: str) -> str:
    """Install or update a supported provider CLI using its official command."""
    argv = _INSTALL_COMMANDS.get(provider)
    if argv is None:
        raise ValueError(f"不支援安裝 {provider} CLI。")
    if os.name == "nt" and provider == "agy":
        raise ValueError("Windows 請直接依照官方安裝說明安裝 agy CLI。")
    env = _process.child_env()
    if os.name != "nt":
        home = env.get("HOME", "")
        if home:
            local_bins = f"{home}/.local/bin:{home}/.local/npm/bin:{home}/.local/node/bin"
            env["PATH"] = f"{local_bins}:{env.get('PATH', '')}"
            env.setdefault("npm_config_prefix", f"{home}/.local/npm")
    try:
        result = subprocess.run(
            # Windows starts only .exe files by their bare name, and npm is npm.cmd.
            [shutil.which(argv[0], path=env.get("PATH")) or argv[0], *argv[1:]],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=INSTALL_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"安裝 {provider} CLI 逾時，請稍後再試。") from error
    except OSError as error:
        raise ValueError(f"無法執行安裝工具（{argv[0]}），請確認執行環境已安裝對應工具。") from error
    output = clean_terminal_text((result.stdout or "") + "\n" + (result.stderr or ""))
    if result.returncode != 0:
        tail = output.splitlines()[-1] if output.splitlines() else f"exit {result.returncode}"
        raise ValueError(f"安裝 {provider} CLI 失敗：{tail[:300]}")
    return output
_OUTPUT_LIMIT = 4000
_ANSI = re.compile(
    r"\x1b\[[0-9;?]*[ -/]*[@-~]"
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"
    r"|\x1b[@-Z\\-_]"
)
_URL = re.compile(r"https://[^\s\"'<>)\]]+")
_DEVICE_CODE = re.compile(
    r"(?:code|enter|代碼|驗證碼)[^\r\n:：]{0,24}[:：\s]+([A-Z0-9]{3,5}-[A-Z0-9]{3,5})\b"
    r"|\b([A-Z0-9]{4}-[A-Z0-9]{4,5})\b",
    re.IGNORECASE,
)
_PATH_REDACT = re.compile(
    r"(?:(?<![\w/])/(?:home|Users|root|tmp|var|app|data)/[^\s\"'<>]+|[A-Z]:\\[^\s\"'<>]+)"
)
_CODEX_CALLBACK_PORTS = {1455, 1457}
_CODEX_CALLBACK_PATH = "/auth/callback"
_CODEX_STATE_SUFFIX = ".onboarding_entrypoint=life_sciences"


def clean_terminal_text(raw: str) -> str:
    """Strip ANSI escape codes and collapse carriage-return spinner overwrites."""
    text = _ANSI.sub("", raw).replace("\r\n", "\n")
    lines = []
    for line in text.split("\n"):
        if "\r" in line:
            parts = [part for part in line.split("\r") if part.strip()]
            line = parts[-1] if parts else ""
        lines.append(line)
    cleaned = "\n".join(lines).strip()
    return _PATH_REDACT.sub("[path]", cleaned)[- _OUTPUT_LIMIT :]


def extract_urls(text: str) -> list[str]:
    found: list[str] = []
    for match in _URL.findall(text):
        url = match.rstrip(".,;:!?")
        if url and url not in found:
            found.append(url)
    return found


def extract_device_code(text: str) -> str | None:
    for match in _DEVICE_CODE.finditer(text):
        candidate = (match.group(1) or match.group(2) or "").upper()
        if any(char.isdigit() for char in candidate) or match.group(1):
            return candidate
    return None


def _login_spec(adapter: Adapter) -> dict[str, Any]:
    manifest = getattr(adapter, "manifest", {})
    capabilities = manifest.get("capabilities", {}) if isinstance(manifest, dict) else {}
    spec = capabilities.get("login") if isinstance(capabilities, dict) else None
    return spec if isinstance(spec, dict) else {}


def login_command(adapter: Adapter) -> list[str]:
    spec = _login_spec(adapter)
    cmd = spec.get("web_cmd") or spec.get("cmd")
    if isinstance(cmd, list) and all(isinstance(part, str) for part in cmd) and cmd:
        return list(cmd)
    raise ValueError(f"{adapter.provider} 沒有可用的登入指令。")


@dataclass(frozen=True)
class _BrowserAuthorization:
    url: str
    redirect: str
    port: int
    state: str


def _browser_authorization(text: str) -> _BrowserAuthorization | None:
    for url in extract_urls(text):
        try:
            parts = urlsplit(url)
            if (parts.scheme, parts.netloc, parts.path) != (
                "https", "auth.openai.com", "/oauth/authorize",
            ):
                continue
            query = parse_qs(parts.query, keep_blank_values=True)
            (redirect,) = query["redirect_uri"]
            (state,) = query["state"]
            callback = urlsplit(redirect)
            port = callback.port
        except (KeyError, ValueError):
            continue
        if port in _CODEX_CALLBACK_PORTS and state and redirect in (
            f"http://127.0.0.1:{port}{_CODEX_CALLBACK_PATH}",
            f"http://localhost:{port}{_CODEX_CALLBACK_PATH}",
        ):
            assert port is not None
            return _BrowserAuthorization(url, redirect, port, state)
    return None


def _callback_query(text: str, authorization: _BrowserAuthorization) -> str:
    invalid = "請貼上官方登入完成後，瀏覽器網址列的完整回呼網址。"
    if not text.isascii() or any(char.isspace() or not char.isprintable() for char in text):
        raise ValueError(invalid)
    try:
        parts = urlsplit(text)
    except ValueError:
        raise ValueError(invalid) from None
    if parts.fragment or parts._replace(query="").geturl() != authorization.redirect:
        raise ValueError(invalid)
    query = parse_qs(parts.query, keep_blank_values=True)
    if query.get("state") not in ([authorization.state], [authorization.state + _CODEX_STATE_SUFFIX]):
        raise ValueError("回呼網址與這次登入不符。請用這個登入頁面開啟的驗證連結。")
    codes = query.get("code", [])
    if len(codes) != 1 or not codes[0] or "error" in query:
        raise ValueError("官方登入尚未完成。請在官方頁面完成授權，再貼上網址。")
    return parts.query


def _loopback_get(port: int, path: str) -> tuple[int, str]:
    connection = HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        connection.request("GET", path, headers={"Connection": "close"})
        with connection.getresponse() as response:
            return response.status, response.getheader("Location", "")
    finally:
        connection.close()


def _forward_browser_callback(authorization: _BrowserAuthorization, query: str) -> bool:
    status, location = _loopback_get(authorization.port, f"{_CODEX_CALLBACK_PATH}?{query}")
    if status not in (302, 303) or not location:
        return 200 <= status < 300
    redirect = urlsplit(urljoin(authorization.redirect, location))
    # Some CLI versions exit only after the local success page is requested.
    if redirect.scheme == "http" and redirect.path == "/success" and redirect.netloc in (
        f"localhost:{authorization.port}", f"127.0.0.1:{authorization.port}",
    ):
        status, _ = _loopback_get(authorization.port, "/success")
        return 200 <= status < 300
    # A hosted success page is for the browser. It does not need to be requested here.
    return redirect.scheme == "https"


def _profile_env(adapter: Adapter, config_dir: Path | None) -> dict[str, str]:
    env = _process.child_env(NO_BROWSER="1", BROWSER="true", TERM="dumb", FORCE_COLOR="0")
    if config_dir is not None:
        manifest = getattr(adapter, "manifest", {})
        spec = manifest.get("capabilities", {}).get("config_dir") if isinstance(manifest, dict) else None
        if isinstance(spec, dict) and isinstance(spec.get("env"), str):
            env[spec["env"]] = str(config_dir)
    return env


@dataclass
class _LoginSession:
    id: str
    provider: str
    profile: str
    runtime: Path
    config_dir: Path | None
    adapter: Adapter
    started_at: float
    browser_callback: bool = False
    authorization: _BrowserAuthorization | None = None
    callback_pending: bool = False
    status: str = "running"
    chunks: list[str] = field(default_factory=list)
    error: str | None = None
    process: subprocess.Popen[bytes] | None = None
    master_fd: int | None = None
    lock: Lock = field(default_factory=Lock)

    def append(self, text: str) -> None:
        with self.lock:
            if self.authorization is not None:
                return
            self.chunks.append(text)
            if sum(len(part) for part in self.chunks) > _OUTPUT_LIMIT * 4:
                joined = "".join(self.chunks)[-_OUTPUT_LIMIT * 2 :]
                self.chunks = [joined]
            if self.browser_callback and "\n" in text:
                complete = "".join(self.chunks).rpartition("\n")[0]
                self.authorization = _browser_authorization(clean_terminal_text(complete))
                if self.authorization is not None:
                    self.chunks.clear()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            raw = "".join(self.chunks)
            status = self.status
            error = self.error
            authorization = self.authorization
            callback_pending = self.callback_pending
        cleaned = "" if self.browser_callback else clean_terminal_text(raw)
        urls = extract_urls(cleaned)
        if authorization is not None and status == "running" and not callback_pending:
            urls = [authorization.url]
        return {
            "id": self.id,
            "provider": self.provider,
            "profile": self.profile,
            "status": status,
            "urls": urls,
            "code": extract_device_code(cleaned),
            "output": cleaned,
            "error": error,
            "browser_callback": self.browser_callback,
            "callback_pending": callback_pending and status == "running",
        }

    def send_input(self, text: str) -> None:
        if self.browser_callback:
            self._start_browser_callback(text)
            return
        payload = (text.rstrip("\r\n") + "\n").encode("utf-8")
        with self.lock:
            if self.status != "running":
                raise ValueError("這個登入流程已經結束。")
            if self.master_fd is not None:
                os.write(self.master_fd, payload)
                return
            if self.process is not None and self.process.stdin is not None:
                self.process.stdin.write(payload)
                self.process.stdin.flush()
                return
        raise ValueError("目前無法傳送輸入給這個登入流程。")

    def _start_browser_callback(self, text: str) -> None:
        with self.lock:
            if self.status != "running" or self.process is None or self.process.poll() is not None:
                raise ValueError("這個登入流程已經結束。")
            if self.callback_pending:
                return
            authorization = self.authorization
            if authorization is None:
                raise ValueError("正在啟動官方登入流程，請稍候再試。")
            query = _callback_query(text, authorization)
            self.error = None
            self.callback_pending = True
        Thread(target=self._relay_browser_callback, args=(authorization, query), daemon=True).start()

    def _relay_browser_callback(self, authorization: _BrowserAuthorization, query: str) -> None:
        try:
            accepted = _forward_browser_callback(authorization, query)
        except (HTTPException, OSError, ValueError):
            accepted = False
        if not accepted:
            with self.lock:
                if self.status == "running":
                    self.callback_pending = False
                    self.error = "Codex 未完成登入。請確認回呼網址，或重新開啟登入流程。"

    def terminate(self, *, reason: str | None = None) -> None:
        with self.lock:
            proc = self.process
            if reason and self.status == "running":
                self.status = "error"
                self.error = reason
        if proc is None or proc.poll() is not None:
            return
        try:
            if sys.platform != "win32":
                os.killpg(proc.pid, signal.SIGTERM)
            else:
                # An npm package runs the real CLI as a child, which would keep the login port.
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False,
                )
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                if sys.platform != "win32":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
            except OSError:
                pass


class WebLoginManager:
    """Manage background CLI login sessions for the web UI."""

    def __init__(self, *, timeout_seconds: float = LOGIN_TIMEOUT_SECONDS) -> None:
        self.timeout_seconds = timeout_seconds
        self._lock = Lock()
        self._sessions: dict[str, _LoginSession] = {}

    def start(
        self,
        runtime: Path,
        adapter: Adapter,
        profile: str,
        *,
        command: list[str] | None = None,
    ) -> dict[str, Any]:
        directory = profile_directory(runtime, adapter.provider, profile)
        if directory is not None and Capability.CONFIG_DIR not in adapter.capabilities:
            raise ValueError(f"{adapter.provider} 只能使用 default profile。")
        argv = command or login_command(adapter)
        env = _profile_env(adapter, directory)
        session = _LoginSession(
            id=uuid4().hex,
            provider=adapter.provider,
            profile=profile,
            runtime=runtime,
            config_dir=directory,
            adapter=adapter,
            started_at=monotonic(),
            browser_callback=_login_spec(adapter).get("web_callback") is True,
        )
        # Cancel any previous running login for the same provider/profile.
        with self._lock:
            if session.browser_callback and any(
                item.browser_callback and item.status == "running" and item.profile != profile
                for item in self._sessions.values()
            ):
                raise ValueError("另一個 Codex profile 正在登入，請先完成或取消該流程。")
            if directory is not None:
                directory.mkdir(parents=True, exist_ok=True)
            previous = [
                item
                for item in self._sessions.values()
                if (item.provider, item.profile) == (adapter.provider, profile)
                and item.status == "running"
            ]
            self._sessions[session.id] = session
            if len(self._sessions) > 32:
                oldest = sorted(self._sessions.values(), key=lambda item: item.started_at)[:8]
                for item in oldest:
                    if item.id != session.id and item.status != "running":
                        self._sessions.pop(item.id, None)
        for item in previous:
            item.terminate(reason="已開啟新的登入流程。")

        try:
            self._spawn(session, argv, env)
        except OSError as error:
            with session.lock:
                session.status = "error"
                session.error = f"找不到或無法啟動 {argv[0]}，請確認容器內已安裝該 CLI。"
            LOG.warning("Could not start web login for %s: %s", adapter.provider, error)
            return session.snapshot()

        Thread(target=self._watch, args=(session,), name=f"org-login-{adapter.provider}", daemon=True).start()
        return session.snapshot()

    def status(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            session = self._sessions.get(session_id)
        return session.snapshot() if session is not None else None

    def send_input(self, session_id: str, text: str) -> dict[str, Any]:
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            raise KeyError(session_id)
        session.send_input(text)
        return session.snapshot()

    def cancel(self, session_id: str) -> dict[str, Any]:
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None:
            raise KeyError(session_id)
        session.terminate(reason="已取消登入。")
        return session.snapshot()

    def close(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            session.terminate(reason="伺服器關閉。")

    @staticmethod
    def _spawn(session: _LoginSession, argv: list[str], env: dict[str, str]) -> None:
        if sys.platform != "win32":
            import pty

            master_fd, slave_fd = pty.openpty()
            try:
                proc = subprocess.Popen(
                    argv,
                    stdin=slave_fd,
                    stdout=slave_fd,
                    stderr=slave_fd,
                    env=env,
                    close_fds=True,
                    start_new_session=True,
                )
            except BaseException:
                os.close(master_fd)
                os.close(slave_fd)
                raise
            os.close(slave_fd)
            with session.lock:
                session.process = proc
                session.master_fd = master_fd
            return

        proc = subprocess.Popen(
            _process.program(argv, env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            env=env,
        )
        with session.lock:
            session.process = proc

    def _watch(self, session: _LoginSession) -> None:
        proc = session.process
        assert proc is not None
        deadline = session.started_at + self.timeout_seconds
        try:
            if session.master_fd is not None:
                import select

                fd = session.master_fd
                while True:
                    if monotonic() > deadline:
                        session.terminate(reason="登入逾時，請重新再試。")
                        break
                    ready, _, _ = select.select([fd], [], [], 0.25)
                    if ready:
                        try:
                            chunk = os.read(fd, 4096)
                        except OSError:
                            break
                        if not chunk:
                            break
                        session.append(chunk.decode("utf-8", errors="replace"))
                    elif proc.poll() is not None:
                        # Drain any remaining buffered bytes after exit.
                        while select.select([fd], [], [], 0.05)[0]:
                            try:
                                chunk = os.read(fd, 4096)
                            except OSError:
                                break
                            if not chunk:
                                break
                            session.append(chunk.decode("utf-8", errors="replace"))
                        break
            elif proc.stdout is not None:
                # Reading a pipe blocks while the CLI is silent, so the limit runs beside it.
                limit = Timer(deadline - monotonic(), session.terminate, kwargs={"reason": "登入逾時，請重新再試。"})
                limit.daemon = True
                limit.start()
                for chunk in iter(lambda: proc.stdout.read(1024) if proc.stdout else b"", b""):
                    session.append(chunk.decode("utf-8", errors="replace"))
                limit.cancel()
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            session.terminate(reason="登入逾時，請重新再試。")
        finally:
            with session.lock:
                fd_to_close = session.master_fd
                session.master_fd = None
            if fd_to_close is not None:
                try:
                    os.close(fd_to_close)
                except OSError:
                    pass

        with session.lock:
            if session.status != "running":
                return
        code = proc.returncode
        auth_ok: bool | None = None
        try:
            auth_ok = session.adapter.auth_status(config_dir=session.config_dir)
            # After a failed login the command may still see the old one, which a run may have found refused.
            if code == 0 or auth_ok is False:
                RuntimeState(session.runtime).auth(
                    session.provider, session.profile, session.config_dir, auth_ok
                )
        except (OSError, ValueError, TypeError, sqlite3.Error, subprocess.SubprocessError) as error:
            LOG.warning("Could not check auth_status after web login: %s", error)
        with session.lock:
            if session.status != "running":
                return
            if code == 0 and auth_ok is not False:
                session.status = "ok"
                session.error = None
            else:
                session.status = "error"
                session.error = (
                    "登入沒有完成，請確認已在瀏覽器完成授權後再試一次。"
                    if code == 0
                    else f"登入指令結束（退出碼 {code}）。"
                )
