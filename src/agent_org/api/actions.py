"""Human write actions for the local web UI.

Only things a person should do anyway: approve a draft role, requeue a blocked card,
change the concurrency limit, switch independent review, and start a provider login.
Every successful write is appended to ``<runtime>/audit.jsonl``.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import yaml

from agent_org import api
from agent_org.adapters.base import Capability
from agent_org.adapters.registry import PROVIDERS, default_registry
from agent_org.api.projects import add_project, public_project
from agent_org.board import Board, InvalidTransition
from agent_org.config import load_config, load_projects, projects_file, read_yaml
from agent_org.roles_admin import (
    ROLE_ID,
    append_audit,
    atomic_write,
    role_registry_lock,
)
from agent_org.runner.chat import Chat, ChatBusy
from agent_org.runner.providers import profile_directory
from agent_org.runner.worktree import card_lock
from agent_org.state import provider_records
from agent_org.validation import validate_files

WHO = "human-ui"
MAX_CONCURRENCY = 32
NOTE_LIMIT = 500
_CARD_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,99}")
_TARGET = re.compile(r"[a-z]+:[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,99}")
_ACTIONS = {
    "approve_role",
    "propose_role",
    "unblock_card",
    "set_max_concurrency",
    "set_review",
    "login",
    "add_project",
    "chat_send",
    "chat_stop",
    "chat_new",
}
_ABSOLUTE = re.compile(r"(?:\b[A-Z]:[/\\]|(?<![\w/])/)[^\s\"'<>]*", re.IGNORECASE)

# Starts `org login` in a new console window and returns True, or returns False when the
# platform has no such window; the UI then shows the command for the person to run.
Launcher = Callable[[list[str], Path], bool]


class ActionError(Exception):
    def __init__(
        self, status: int, message: str, details: list[str] | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.details = details or []


def _console_launcher(command: list[str], cwd: Path) -> bool:
    if os.name != "nt":
        return False
    line = subprocess.list2cmdline(command)
    subprocess.Popen(
        f'cmd.exe /s /c "{line} & echo. & pause"',
        cwd=cwd,
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
        stdin=subprocess.DEVNULL,
        stdout=None,
        stderr=None,
    )
    return True


def _replace_line(text: str, pattern: str, replacement: str) -> str:
    updated, count = re.subn(pattern, replacement, text, count=2, flags=re.MULTILINE)
    if count != 1:
        raise ActionError(409, "無法安全改寫檔案，請手動修改。")
    return updated


def _registry_status(text: str, role_id: str, status: str) -> str:
    lines = text.splitlines(keepends=True)
    start = next(
        (
            i
            for i, line in enumerate(lines)
            if re.fullmatch(
                rf"(\s*)-\s+id:\s*[\"']?{re.escape(role_id)}[\"']?\s*(#.*)?",
                line.rstrip("\r\n"),
            )
        ),
        None,
    )
    if start is None:
        raise ActionError(409, "無法安全改寫 registry，請手動修改。")
    indent = len(lines[start]) - len(lines[start].lstrip())
    for i in range(start + 1, len(lines)):
        line = lines[i].rstrip("\r\n")
        stripped = line.strip()
        if (
            stripped
            and not stripped.startswith("#")
            and len(line) - len(line.lstrip()) <= indent
        ):
            break
        if re.fullmatch(r"\s+status:\s*[\"']?draft[\"']?\s*(#.*)?", line):
            lines[i] = re.sub(
                r"(status:\s*)[\"']?draft[\"']?", rf"\g<1>{status}", lines[i]
            )
            return "".join(lines)
    raise ActionError(409, "無法安全改寫 registry，請手動修改。")


def _same_except(before: object, after: object, change: Callable[[Any], None]) -> None:
    expected = json.loads(json.dumps(before))
    change(expected)
    if json.loads(json.dumps(after)) != expected:
        raise ActionError(409, "無法安全改寫檔案，請手動修改。")


class Actions:
    def __init__(
        self,
        store: Board,
        root: Path,
        config_path: Path | None = None,
        launcher: Launcher | None = None,
        chat: Chat | None = None,
    ) -> None:
        self.store = store
        self.root = root.resolve()
        self.config_path = (
            config_path or self.root / "runner" / "config.yaml"
        ).resolve()
        self.launcher = launcher or _console_launcher
        self.chat = chat
        self.lock = threading.Lock()

    @property
    def audit_path(self) -> Path:
        return self.store.path.parent / "audit.jsonl"

    def _audit(self, action: str, target: str, **detail: object) -> None:
        append_audit(self.store.path.parent, WHO, action, target, **detail)

    def _config_matches(self) -> bool:
        try:
            config = load_config(self.config_path)
        except (OSError, TypeError, ValueError, yaml.YAMLError):
            return False
        return config.board_path.resolve() == self.store.path

    # ---------- reads ----------

    def projects(self) -> list[dict[str, Any]]:
        path = projects_file(self.root, self.config_path)
        return [public_project(project) for project in load_projects(path).values()] if path.is_file() else []

    def onboarding(self) -> dict[str, Any]:
        _, role = api.role_package(self.root, "orchestrator")
        allowed = role["routing"]["allowed_cli"]
        profiles = provider_records(self.store.path.parent)["profiles"]
        completed = (
            any(item["provider"] in allowed and item["auth_status"] == "ok" for item in profiles),
            bool(self.projects()),
            bool(self.chat and any(
                row["status"] == "ok" for row in self.store.chat_rows(self.chat.lane)
            )),
        )
        return {"steps": [
            {"id": step, "done": done}
            for step, done in zip(("login", "project", "chat"), completed, strict=True)
        ]}

    def settings(self) -> dict[str, Any]:
        concurrency = None
        writable = self._config_matches()
        if writable:
            concurrency = load_config(self.config_path).limits.max_concurrency
        return {
            "max_concurrency": concurrency,
            "max_concurrency_limit": MAX_CONCURRENCY,
            "config_writable": writable,
            "review_enabled": self.store.review_enabled(),
            "stopped": self.store.is_stopped(),
        }

    def audit(self, limit: int = 30) -> list[dict[str, Any]]:
        """Recent writes for the UI: action, target and time, without notes."""
        try:
            lines = self.audit_path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        rows = []
        for line in reversed(lines):
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            target = entry.get("target")
            raw = entry.get("detail")
            detail: dict[str, Any] = raw if isinstance(raw, dict) else {}
            rows.append(
                {
                    "time": entry.get("time")
                    if isinstance(entry.get("time"), (int, float))
                    else None,
                    "who": entry.get("who")
                    if (entry.get("who"), entry.get("action")) == ("orchestrator", "propose_role")
                    or entry.get("who") == WHO
                    else None,
                    "action": entry.get("action")
                    if entry.get("action") in _ACTIONS
                    else None,
                    "target": target
                    if isinstance(target, str) and _TARGET.fullmatch(target)
                    else None,
                    "detail": {
                        key: value
                        for key, value in detail.items()
                        if key in ("before", "after", "launched", "retry_count")
                        and (isinstance(value, (bool, int)) or value is None)
                    },
                    "has_note": bool(detail.get("note")),
                }
            )
            if len(rows) >= limit:
                break
        return rows

    # ---------- writes ----------

    def handle(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        parts = path.strip("/").split("/")
        with self.lock:
            if len(parts) == 3 and parts[0] == "roles" and parts[2] == "approve":
                return self.approve_role(parts[1])
            if len(parts) == 3 and parts[0] == "cards" and parts[2] == "unblock":
                return self.unblock(parts[1], body.get("note"))
            if parts == ["settings", "concurrency"]:
                return self.set_concurrency(body.get("max_concurrency"))
            if parts == ["settings", "review"]:
                return self.set_review(body.get("enabled"))
            if parts == ["login"]:
                return self.login(body.get("provider"), body.get("profile", "default"))
            if parts == ["projects"]:
                return self._add_project(body)
            if parts[0] == "chat" and self.chat is not None:
                return self._chat_action(parts, body)
        raise ActionError(404, "沒有這個操作。")

    def _add_project(self, body: dict[str, Any]) -> dict[str, Any]:
        if not self._config_matches():
            raise ActionError(409, "Project configuration is unavailable.")
        runtime = self.store.path.parent
        path = projects_file(self.root, self.config_path)
        with card_lock(runtime / "projects", "configuration") as locked:
            if not locked:
                raise ActionError(409, "Project configuration is being updated.")
            try:
                project = add_project(path, self.root, runtime, body)
            except FileExistsError as error:
                raise ActionError(409, "This project id already exists.") from error
            except ValueError as error:
                raise ActionError(400, str(error)) from error
            except (TypeError, yaml.YAMLError) as error:
                raise ActionError(400, "Project configuration did not pass validation.") from error
        self._audit("add_project", f"project:{project.id}")
        return public_project(project)

    def _chat_action(self, parts: list[str], body: dict[str, Any]) -> dict[str, Any]:
        assert self.chat is not None
        try:
            if parts == ["chat"]:
                turn = self.chat.submit(body.get("text"), body.get("provider"))
                self._audit("chat_send", f"chat:{turn}")
                return {"turn": turn}
            if parts == ["chat", "stop"]:
                stopped = self.store.stop_chat(self.chat.lane)
                self._audit("chat_stop", "chat:stop")
                return {"stopping": stopped}
            if parts == ["chat", "new"]:
                self.chat.new()
                self._audit("chat_new", "chat:new")
                return {"new": True}
        except ChatBusy as error:
            raise ActionError(409, str(error)) from error
        except ValueError as error:
            raise ActionError(400, "Invalid conversation request.") from error
        raise ActionError(404, "Unknown conversation action.")

    def approve_role(self, role_id: str) -> dict[str, Any]:
        if not ROLE_ID.fullmatch(role_id):
            raise ActionError(400, "職位 ID 格式不正確。")
        with role_registry_lock(self.store.path.parent) as acquired:
            if not acquired:
                raise ActionError(409, "職位總表正在更新，請稍後重試。")
            return self._approve_role(role_id)

    def _approve_role(self, role_id: str) -> dict[str, Any]:
        registry_path = self.root / "roles" / "registry.yaml"
        registry = read_yaml(registry_path)
        entries = registry.get("roles") if isinstance(registry, dict) else None
        entry = next(
            (
                e
                for e in entries or []
                if isinstance(e, dict) and e.get("id") == role_id
            ),
            None,
        )
        if entry is None:
            raise ActionError(404, "registry 裡沒有這個職位。")
        if entry.get("status") != "draft":
            raise ActionError(409, "只有草稿職位可以核准。")
        roles_root = (self.root / "roles").resolve()
        role_path = (self.root / str(entry.get("path", "")) / "role.yaml").resolve()
        if not role_path.is_relative_to(roles_root) or not role_path.is_file():
            raise ActionError(409, "找不到這個職位的 role.yaml。")
        role_text = role_path.read_text(encoding="utf-8")
        registry_text = registry_path.read_text(encoding="utf-8")
        new_role = _replace_line(
            role_text,
            r"^(status:\s*)[\"']?draft[\"']?(?=\s*(?:#.*)?$)",
            r"\g<1>active",
        )
        new_registry = _registry_status(registry_text, role_id, "active")
        _same_except(
            read_yaml(role_path),
            yaml.safe_load(new_role),
            lambda value: value.update(status="active"),
        )

        def activate(value: Any) -> None:
            for item in value["roles"]:
                if item.get("id") == role_id:
                    item["status"] = "active"

        _same_except(registry, yaml.safe_load(new_registry), activate)

        relative = role_path.relative_to(self.root)
        with tempfile.TemporaryDirectory(prefix="org-approve-") as scratch:
            copy = Path(scratch)
            shutil.copytree(roles_root, copy / "roles")
            (copy / relative).write_text(new_role, encoding="utf-8")
            (copy / "roles" / "registry.yaml").write_text(
                new_registry, encoding="utf-8"
            )
            errors = validate_files(copy, [])
            details = [self._clean(error, copy) for error in errors]
        if details:
            raise ActionError(
                422, "核准後的職位定義沒有通過 org validate，未寫入。", details
            )
        atomic_write(role_path, new_role)
        try:
            atomic_write(registry_path, new_registry)
        except BaseException:
            atomic_write(role_path, role_text)
            raise
        self._audit("approve_role", f"role:{role_id}", version=entry.get("version"))
        return {"ok": True, "role": role_id, "status": "active"}

    def _clean(self, error: str, base: Path) -> str:
        for prefix in (
            str(base),
            base.as_posix(),
            str(self.root),
            self.root.as_posix(),
        ):
            error = error.replace(prefix + os.sep, "").replace(prefix + "/", "")
        return _ABSOLUTE.sub("[path]", error.replace("\\", "/"))[:300]

    def unblock(self, card_id: str, note: object) -> dict[str, Any]:
        if not _CARD_ID.fullmatch(card_id):
            raise ActionError(400, "卡片 ID 格式不正確。")
        if note is not None and not isinstance(note, str):
            raise ActionError(400, "備註必須是文字。")
        text = (note or "").strip()
        if len(text) > NOTE_LIMIT:
            raise ActionError(400, f"備註最多 {NOTE_LIMIT} 字。")
        try:
            card = self.store.unblock_by_human(card_id, note=text or None)
        except KeyError as error:
            raise ActionError(404, "找不到這張卡。") from error
        except InvalidTransition as error:
            raise ActionError(409, "這張卡已經不是封鎖狀態。") from error
        self._audit(
            "unblock_card",
            f"card:{card_id}",
            note=text or None,
            retry_count=card.get("retry_count"),
        )
        return {"ok": True, "card": card_id, "state": card["state"]}

    def set_concurrency(self, value: object) -> dict[str, Any]:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 1 <= value <= MAX_CONCURRENCY
        ):
            raise ActionError(400, f"並發上限必須是 1 到 {MAX_CONCURRENCY} 的整數。")
        if not self._config_matches():
            raise ActionError(409, "UI 不是用預設的 Runner 設定啟動，無法從這裡調整。")
        path = self.config_path
        text = path.read_text(encoding="utf-8")
        before = read_yaml(path)
        current = cast(dict[str, Any], before)["limits"]["max_concurrency"]
        if current == value:
            return {"ok": True, "max_concurrency": value, "changed": False}
        updated = _replace_line(
            text,
            r"^(\s+max_concurrency:\s*)\d+(?=\s*(?:#.*)?$)",
            rf"\g<1>{value}",
        )
        _same_except(
            before,
            yaml.safe_load(updated),
            lambda data: data["limits"].update(max_concurrency=value),
        )
        atomic_write(path, updated)
        try:
            load_config(path)
        except BaseException:
            atomic_write(path, text)
            raise
        self._audit("set_max_concurrency", "runner:config", before=current, after=value)
        return {"ok": True, "max_concurrency": value, "changed": True}

    def set_review(self, enabled: object) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise ActionError(400, "enabled 必須是 true 或 false。")
        before = self.store.review_enabled()
        self.store.set_review_enabled(enabled)
        self._audit("set_review", "board:review", before=before, after=enabled)
        return {"ok": True, "review_enabled": enabled}

    def login(self, provider: object, profile: object) -> dict[str, Any]:
        if not isinstance(provider, str) or provider not in PROVIDERS:
            raise ActionError(400, "不支援這個 provider。")
        if not isinstance(profile, str):
            raise ActionError(400, "profile 名稱不正確。")
        try:
            directory = profile_directory(self.store.path.parent, provider, profile)
        except ValueError as error:
            raise ActionError(400, "profile 名稱不正確。") from error
        adapter = default_registry().get(provider)
        if (
            adapter is None
            or not {
                Capability.LOGIN,
                Capability.AUTH_STATUS,
            }
            <= adapter.capabilities
        ):
            raise ActionError(409, f"{provider} 目前不支援由系統啟動登入。")
        if directory is not None and Capability.CONFIG_DIR not in adapter.capabilities:
            raise ActionError(409, f"{provider} 只能使用 default profile。")
        command = f"org login {provider} --profile {profile}"
        launched = False
        if self._config_matches():
            argv = [
                sys.executable,
                "-m",
                "agent_org",
                "login",
                provider,
                "--profile",
                profile,
                "--root",
                str(self.root),
                "--config",
                str(self.config_path),
            ]
            try:
                launched = self.launcher(argv, self.root)
            except OSError:
                launched = False
        self._audit("login", f"profile:{provider}/{profile}", launched=launched)
        return {
            "ok": True,
            "provider": provider,
            "profile": profile,
            "launched": launched,
            "command": command,
        }
