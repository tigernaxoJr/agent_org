"""Linux worker pool. Only the gateway opens sockets and chooses the OS identity."""

import asyncio
import json
import logging
import os
import socket
import sys
from contextlib import closing
from pathlib import Path
from time import monotonic
from typing import Any

import httpx

from agent_org.accounts import ENTERPRISE, Accounts
from agent_org.cortex import POLICIES

LOG = logging.getLogger(__name__)
IDLE_SECONDS = 900


class Unavailable(RuntimeError):
    """One account's workspace cannot start. The text is for people."""


class Workers:
    def __init__(self, base: Path, accounts: Accounts, url: str) -> None:
        self.base = base
        self.accounts = accounts
        self.url = url
        self.running: dict[int, asyncio.subprocess.Process] = {}
        self.last: dict[int, float] = {}
        self.locks: dict[int, asyncio.Lock] = {}
        self.problems: dict[str, str] = {}

    def publish(self, user: dict[str, Any]) -> None:
        if sys.platform == "win32":
            raise NotImplementedError
        uid = user["uid"]
        policy = user["capabilities"]["cortex"]
        path = POLICIES / str(uid)
        staged = path.with_suffix(".new")
        staged.write_text(
            json.dumps(
                {
                    "enabled": bool(user["active"] and policy["enabled"]),
                    "url": self.url,
                    "revision": policy["revision"],
                }
            )
        )
        os.chown(staged, 0, uid)
        staged.chmod(0o640)
        staged.replace(path)

    def _mark(self, uid: int, awake: bool) -> None:
        with closing(self.accounts.connect()) as db, db:
            db.execute("UPDATE accounts SET awake=? WHERE id=?", (awake, uid - 20000))

    async def start(self, user: dict[str, Any]) -> None:
        uid, name = user["uid"], user["name"]
        async with self.locks.setdefault(uid, asyncio.Lock()):
            if self.accounts.lookup(name) != user or not user["active"]:
                raise PermissionError("帳號設定已更新，請重試。")
            self.last[uid] = monotonic()
            try:
                if uid not in self.running or self.running[uid].returncode is not None:
                    await self._spawn(user)
            except Exception as error:
                reason = (
                    str(error)
                    if isinstance(error, Unavailable)
                    else "工作區無法啟動，請管理員查看容器的紀錄。"
                )
                if self.problems.get(name) != reason:  # Maintenance retries every minute.
                    LOG.exception("The workspace of %s cannot start", name)
                self.problems[name] = reason
                raise Unavailable(reason) from error
            self.problems.pop(name, None)

    async def _spawn(self, user: dict[str, Any]) -> None:
        if sys.platform == "win32":
            raise NotImplementedError
        uid = user["uid"]
        self.publish(user)
        if uid == ENTERPRISE:
            home, data, workspace = (
                Path("/home/org"),
                Path("/data"),
                Path("/workspace"),
            )
            login = "org"
        else:
            home = self.base / str(uid)
            if not home.exists():
                home.mkdir(mode=0o700)
                os.chown(home, uid, uid)
            data, workspace = home / "data", home / "workspace"
            login = f"tenant{uid}"
        # The gateway never opens tenant-controlled files or follows paths below HOME.
        if (
            home.is_symlink()
            or home.stat().st_uid != uid
            or home.stat().st_mode & 0o077
        ):
            raise Unavailable(
                f"工作區無法啟動：{home} 必須由 UID {uid} 擁有，權限為 0700。請管理員修正後再試。"
            )
        path = POLICIES / f"{uid}.sock"
        path.unlink(missing_ok=True)
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(path))
            listener.listen(128)
            fd = listener.fileno()
            env = {
                "HOME": str(home),
                "USER": login,
                "LOGNAME": login,
                "LANG": "C.UTF-8",
                "TZ": os.environ.get("TZ", "UTC"),
                "ORG_LISTENER_FD": str(fd),
                "ORG_DATA_DIR": str(data),
                "ORG_WORKSPACE_DIR": str(workspace),
                "PATH": f"/app/.venv/bin:/usr/local/bin:/usr/bin:/bin:{home}/.local/bin",
            }
            self.running[uid] = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I",
                "-m",
                "agent_org",
                "start",
                "--no-browser",
                "--root",
                "/app",
                "--port",
                "8766",
                user=uid,
                group=uid,
                extra_groups=(),
                start_new_session=True,
                stdin=asyncio.subprocess.DEVNULL,
                env=env,
                umask=0o077,
                pass_fds=(fd,),
            )
            self._mark(uid, True)

    def client(self, uid: int) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=str(POLICIES / f"{uid}.sock")),
            base_url="http://127.0.0.1:8766",
            trust_env=False,
            timeout=210,
        )

    async def stop(self, uid: int, *, idle: bool = False) -> None:
        async with self.locks.setdefault(uid, asyncio.Lock()):
            if idle and monotonic() - self.last[uid] < IDLE_SECONDS:
                return
            proc = self.running.pop(uid, None)
            if proc and proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 35)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()
            if idle:
                self._mark(uid, False)

    async def maintain(self) -> None:
        with closing(self.accounts.connect()) as db:
            names = [
                row[0]
                for row in db.execute(
                    "SELECT name FROM accounts WHERE active AND awake"
                )
            ]
        for name in [self.accounts.admin, *names]:
            # One broken workspace must not keep the others, or the sign-in page, from working.
            try:
                await self._maintain(self.accounts.lookup(name))
            except Unavailable:
                pass  # Logged by start() and shown on the admin page.
            except Exception:
                LOG.exception("Could not look after the workspace of %s", name)

    async def _maintain(self, user: dict[str, Any]) -> None:
        uid = user["uid"]
        if uid not in self.running or self.running[uid].returncode is not None:
            await self.start(user)
        elif uid != ENTERPRISE and monotonic() - self.last[uid] >= IDLE_SECONDS:
            async with self.client(uid) as client:
                response = await client.get("/api/idle", timeout=5)
                if response.status_code == 200 and response.json() is True:
                    await self.stop(uid, idle=True)
