"""Write actions for the local web UI and, for a subset, the agent API.

``handle`` serves the UI, where a person acts. ``agent_org.api.agent`` chooses which of
these an outside agent may also call. Every successful write is appended to
``<runtime>/audit.jsonl`` under the name of whoever made it.
"""

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import yaml
from jsonschema import ValidationError

from agent_org import api, attachments
from agent_org.adapters.base import Capability
from agent_org.adapters.registry import PROVIDERS, AdapterRegistry, default_registry
from agent_org.api import requests
from agent_org.api.library import detail as library_detail
from agent_org.api.library import listing as library_listing
from agent_org.api.projects import (
    ProjectBusy,
    get_project_remote,
    pasted_path,
    public_project,
    register_project,
    remove_project,
    set_project_remote,
    update_project,
)
from agent_org.api.requests import REQUEST_ID
from agent_org.api.schedules import check_target, prepare_schedule
from agent_org.api.tokens import issue_token
from agent_org.board import Board, InvalidTransition
from agent_org.config import load_config, load_effective_projects, read_yaml
from agent_org.library import Library
from agent_org.roles_admin import (
    ROLE_ID,
    append_audit,
    atomic_write,
    next_version,
    publish,
    registry_text,
    role_registry_lock,
)
from agent_org.runner.chat import Chat, ChatBusy, ChatRefused
from agent_org.runner.providers import ProviderRouter, profile_directory
from agent_org.runner.web_login import WebLoginManager, install_cli
from agent_org.runtime_admin import (
    RuntimeAction,
    RuntimeOperation,
    RuntimeRefused,
    failure_text,
)
from agent_org.settings import SettingsStore, roles_dir
from agent_org.state import provider_records
from agent_org.validation import (
    card_error,
    validate_card,
    validate_files,
    validate_role,
)

LOG = logging.getLogger(__name__)
WHO = "human-ui"
MAX_CONCURRENCY = 32
NOTE_LIMIT = 500
SOUL_LIMIT = 20_000
ROLE_TITLE_LIMIT = 30
# Fields of a new card that go into it unchanged. The rest are derived in create_card.
_CARD_FIELDS = (
    "id", "title", "description", "acceptance", "project", "role_id",
    "model_tier", "provider_pref", "lane_id", "attachments", "depends_on",
)
_AGENT = re.compile(r"agent:[a-z0-9][a-z0-9-]{0,31}")
_CARD_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,99}")
_TARGET = re.compile(r"[a-z]+:[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,99}")
_MODEL_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,99}")
_ROUTING_FIELDS = {
    "allowed_cli", "preferred_cli", "fallback_cli", "model_tier", "models", "allow_unscoped_writes",
}
_ACTIONS = {
    "approve_role",
    "set_role_routing",
    "edit_role",
    "propose_role",
    "unblock_card",
    "accept_card",
    "set_max_concurrency",
    "set_review",
    "login",
    "install_cli",
    "add_project",
    "update_project",
    "remove_project",
    "set_project_remote",
    "create_schedule",
    "edit_schedule",
    "pause_schedule",
    "resume_schedule",
    "end_schedule",
    "propose_skill",
    "assign_skill",
    "pause_skill",
    "resume_skill",
    "withdraw_skill",
    "allow_skill",
    "deny_skill",
    "chat_send",
    "chat_stop",
    "chat_unqueue",
    "chat_new",
    "create_card",
    "cancel_card",
    "cancel_request",
    "accept_request",
    "resolve",
    "set_dispatch",
    "token_create",
    "token_revoke",
    "runtime_create",
    "runtime_switch",
    "runtime_delete",
    "upload_attachment",
    "promote_artifact",
    "pin_attachment",
    "cleanup_artifacts",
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
    # list2cmdline quotes only spaces, but cmd.exe also acts on & and ( in a path.
    line = " ".join('"' + re.sub(r"(\\+)$", r"\1\1", argument) + '"' for argument in command)
    # Passing any standard stream would keep the keyboard of the new window from the CLI.
    subprocess.Popen(
        f'cmd.exe /s /c "{line} & echo. & pause"',
        cwd=cwd,
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
    )
    return True


def _replace_line(text: str, pattern: str, replacement: str | Callable[[re.Match[str]], str]) -> str:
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


def _routing_update(role: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    if body.keys() - _ROUTING_FIELDS:
        raise ActionError(400, "包含未知的路由設定欄位。")
    if "allow_unscoped_writes" in body and not isinstance(body["allow_unscoped_writes"], bool):
        raise ActionError(400, "allow_unscoped_writes 必須是布林值。")
    routing = {**role["routing"], **{key: value for key, value in body.items() if key != "models"}}
    existing_models = dict(routing.get("models", {}))
    allowed = routing.get("allowed_cli")
    # The schema below refuses anything else that the list holds.
    allowed_set = {cli for cli in allowed if isinstance(cli, str)} if isinstance(allowed, list) else set()
    if "models" in body:
        patch = body["models"]
        if not isinstance(patch, dict):
            raise ActionError(400, "模型覆寫必須按 CLI 設定。")
        # Prune pre-existing overrides for CLIs removed from allowed_cli unless explicitly passed in patch.
        models = {
            cli: cfg for cli, cfg in existing_models.items()
            if cli in allowed_set or cli in patch
        }
        for cli, override in patch.items():
            if cli not in PROVIDERS or not isinstance(override, dict) or override.keys() - {"model", "effort"}:
                raise ActionError(400, "CLI 模型覆寫格式不正確。")
            if "model" in override and (
                not isinstance(override["model"], str)
                or (override["model"] and not _MODEL_NAME.fullmatch(override["model"]))
            ):
                raise ActionError(400, "模型名稱須為 1 至 100 個英數字或 . _ : / - 字元，並以英數字開頭。")
            settings = {**models.get(cli, {}), **override} if override else {}
            settings = {key: value for key, value in settings.items() if value != ""}
            if settings:
                models[cli] = settings
            else:
                models.pop(cli, None)
        if models or "models" in routing:
            routing["models"] = models
    elif "allowed_cli" in body and existing_models:
        pruned = {cli: cfg for cli, cfg in existing_models.items() if cli in allowed_set}
        if pruned != existing_models:
            routing["models"] = pruned
    try:
        validate_role({**role, "routing": routing})
    except ValidationError as error:
        raise ActionError(400, "路由設定無效。", [f"{error.json_path}: {error.message}"]) from error
    return routing


@dataclass
class RuntimeControl:
    pending: tuple[str, RuntimeOperation] | None = None
    result: dict[str, str | bool] | None = None
    previous: Path | None = None


class Actions:
    def __init__(
        self,
        store: Board,
        root: Path,
        config_path: Path | None = None,
        launcher: Launcher | None = None,
        chat: Chat | None = None,
        runtime: RuntimeControl | None = None,
        registry: AdapterRegistry | None = None,
        web_login: WebLoginManager | None = None,
    ) -> None:
        self.store = store
        self.root = root.resolve()
        self.config_path = (
            config_path or self.root / "runner" / "config.yaml"
        ).resolve()
        self.launcher = launcher or _console_launcher
        self.chat = chat
        self.runtime = runtime
        self.registry = registry
        self.web_login = web_login or WebLoginManager()
        self.lock = threading.Lock()
        self.long_done = threading.Condition(self.lock)
        self.long_jobs: set[str] = set()
        self._caller = threading.local()
        self.closing = False

    def close(self) -> None:
        """Refuse new writes; returns once a write that already started is done."""
        with self.long_done:
            self.closing = True
            if self.chat is not None:
                self.chat.close()
            self.long_done.wait_for(lambda: not self.long_jobs)
        self.web_login.close()

    @property
    def who(self) -> str:
        """Whoever asked for the write that this thread is doing."""
        return cast(str, getattr(self._caller, "who", WHO))

    @property
    def audit_path(self) -> Path:
        return self.store.path.parent / "audit.jsonl"

    def _audit(self, action: str, target: str, **detail: object) -> None:
        append_audit(self.store.path.parent, self.who, action, target, **detail)

    def _config_matches(self) -> bool:
        try:
            config = load_config(self.config_path)
        except (OSError, TypeError, ValueError, yaml.YAMLError):
            return False
        return config.board_path.resolve() == self.store.path

    # ---------- reads ----------

    def projects(self) -> list[dict[str, Any]]:
        return [
            public_project(project)
            for project in load_effective_projects(self.root, self.config_path).values()
        ]

    def project_remote(self, project_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            if body is None:
                return get_project_remote(self.root, self.config_path, project_id)
            if not self._config_matches():
                raise ActionError(409, "無法寫入專案設定。")
            result = set_project_remote(self.root, self.config_path, project_id, body.get("url"))
        except KeyError as error:
            raise ActionError(404, str(error.args[0])) from error
        except (TypeError, ValueError, OSError, sqlite3.Error, subprocess.SubprocessError, yaml.YAMLError) as error:
            message = str(error) if isinstance(error, ValueError) else "目前無法讀取或儲存遠端設定。"
            raise ActionError(400, message) from error
        self._audit("set_project_remote", f"project:{project_id}")
        return result

    def project_schedules(self, project: str) -> dict[str, Any]:
        if project not in load_effective_projects(self.root, self.config_path):
            raise ActionError(404, "找不到這個專案。")
        return {
            "schedules": self.store.schedules.list(project),
            "roles": [
                {"id": role["id"], "title": role["title"]} for role in api.roles(self.root)
                if role["status"] == "active" and role["id"] != "orchestrator"
            ],
            "tools": [
                {"id": item["id"], "title": item["title"]} for item in self.library() if item["kind"] == "tool"
            ],
        }

    def library(self, id: str | None = None) -> Any:
        if id is None:
            return library_listing(self.store, self.root, self.config_path)
        if (found := library_detail(self.store, self.root, self.config_path, id)) is None:
            raise ActionError(404, "找不到這個技能或工具。")
        return found

    def _library_action(self, id: str, action: str, body: dict[str, Any]) -> dict[str, Any]:
        library = Library(self.root, self.config_path)
        detail: dict[str, object] = {}
        try:
            if action == "assign":
                path = body.get("path")
                library.decline_move(id) if path is None else library.move(id, path)
                detail["path"] = path
            elif action in ("pause", "resume"):
                library.pause(id, "person" if action == "pause" else None)
            elif action == "withdraw" and type(body.get("version")) is int:
                library.withdraw(id, body["version"])
                detail["version"] = body["version"]
            elif action in ("allow", "deny") and isinstance(names := body.get("permissions"), list):
                if not all(isinstance(name, str) for name in names):
                    raise ActionError(400, "權限格式不正確。")
                library.answer(id, names, action == "allow")
                detail["permissions"] = names
            else:
                raise ActionError(404, "沒有這個操作。")
        except KeyError as error:
            raise ActionError(404, str(error.args[0])) from error
        except ValueError as error:
            raise ActionError(400, str(error)) from error
        self._audit(f"{action}_skill", f"skill:{id}", **detail)
        return {"ok": True, "id": id}

    def _schedule_action(self, parts: list[str], body: dict[str, Any]) -> dict[str, Any]:
        project = parts[1]
        if not self._config_matches():
            raise ActionError(409, "目前無法儲存排程。")
        try:
            if len(parts) == 3:
                template = prepare_schedule(self.root, self.config_path, body, project=project)
                result = self.store.schedules.create(template)
                action = "create"
            elif (
                len(parts) == 5 and re.fullmatch(r"[1-9][0-9]{0,17}", parts[3])
                and parts[4] in {"edit", "pause", "resume", "end"}
            ):
                id, action = int(parts[3]), parts[4]
                template = None
                if action == "edit":
                    template = prepare_schedule(self.root, self.config_path, body, project=project)
                elif action == "resume":
                    current = self.store.schedules.get(project, id)
                    prepare_schedule(self.root, self.config_path, {
                        key: current[key] for key in (
                            "card", "timezone", "start_date", "time", "weekdays", "end_date", "tool",
                        ) if key in current
                    }, project=project)
                result = self.store.schedules.change(project, id, action, template=template)
            else:
                raise ActionError(404, "沒有這個排程操作。")
        except KeyError as error:
            raise ActionError(404, str(error.args[0])) from error
        except ValidationError as error:
            raise ActionError(400, card_error(error)) from error
        except (TypeError, ValueError) as error:
            raise ActionError(400, str(error)) from error
        self._audit(f"{action}_schedule", f"schedule:{result['id']}", project=project)
        return result

    def onboarding(self) -> dict[str, Any]:
        _, role = api.role_package(self.root, "orchestrator", config_path=self.config_path)
        allowed = role["routing"]["allowed_cli"]
        profiles = provider_records(self.store.path.parent)["profiles"]
        completed = (
            any(item["provider"] in allowed and item["auth_status"] == "ok" for item in profiles),
            bool(self.projects()),
            bool(self.chat and self.store.chat_finished(self.chat.lane)),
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
            "tokens": self.store.api_tokens(),
            "runtime": {
                "current": str(self.store.path.parent) if self.runtime else None,
                "previous": str(self.runtime.previous) if self.runtime and self.runtime.previous else None,
                "available": writable and self.runtime is not None,
                "pending": bool(self.runtime and self.runtime.pending),
                "result": self.runtime.result if self.runtime else None,
            },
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
                    if (entry.get("who"), entry.get("action")) in {
                        ("orchestrator", "propose_role"), ("orchestrator", "add_project"),
                        ("orchestrator", "cancel_card"),
                    }
                    or (
                        entry.get("action") in ("propose_skill", "assign_skill")
                        and isinstance(entry.get("who"), str) and ROLE_ID.fullmatch(entry["who"])
                    )
                    or entry.get("who") == WHO
                    or (isinstance(entry.get("who"), str) and _AGENT.fullmatch(entry["who"]))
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

    def handle(self, path: str, body: dict[str, Any], *, who: str = WHO) -> dict[str, Any]:
        parts = path.strip("/").split("/")
        self._caller.who = who
        # Each is one update of the board. A person who wants to stop must not wait for another write.
        if parts == ["dispatch"]:
            self._check_open(parts)
            return self.set_dispatch(body.get("enabled"))
        if parts == ["chat", "stop"] and self.chat is not None:
            self._check_open(parts)
            return self._chat_action(parts, body)
        if parts in (["projects"], ["cli", "install"]):
            return self._long_job(parts, body)
        with self.lock:
            self._check_open(parts)
            if parts == ["settings", "runtime"]:
                return self._queue_runtime(body)
            if len(parts) == 3 and parts[0] == "roles" and parts[2] == "approve":
                return self.approve_role(parts[1])
            if len(parts) == 3 and parts[0] == "roles" and parts[2] == "routing":
                return self.set_role_routing(parts[1], body)
            if len(parts) == 3 and parts[0] == "roles" and parts[2] == "definition":
                return self.edit_role(parts[1], body)
            if len(parts) == 3 and parts[0] == "cards" and parts[2] == "unblock":
                return self.unblock(parts[1], body.get("note"))
            if len(parts) == 3 and parts[0] == "cards" and parts[2] == "accept":
                return self.accept_card(parts[1])
            if len(parts) == 3 and parts[0] == "cards" and parts[2] == "resolve":
                return self.resolve(parts[1], body.get("note"))
            if len(parts) == 3 and parts[0] == "cards" and parts[2] == "cancel":
                return self.cancel(parts[1])
            if parts == ["settings", "concurrency"]:
                return self.set_concurrency(body.get("max_concurrency"))
            if parts == ["settings", "review"]:
                return self.set_review(body.get("enabled"))
            if parts == ["requests", "accept"]:
                return self.accept_requests(body.get("ids"))
            if parts == ["requests", "cancel"]:
                return self.cancel_request(body.get("id"))
            if parts == ["cards"]:
                return self.create_card(body)
            if parts == ["tokens"]:
                return self.create_token(body.get("name"))
            if len(parts) == 3 and parts[0] == "tokens" and parts[2] == "revoke":
                return self.revoke_token(parts[1])
            if parts == ["login"]:
                return self.login(
                    body.get("provider"),
                    body.get("profile", "default"),
                    mode=body.get("mode"),
                )
            if parts == ["login", "input"]:
                return self.login_input(body.get("id"), body.get("text"))
            if parts == ["login", "cancel"]:
                return self.login_cancel(body.get("id"))
            if len(parts) >= 3 and parts[0] == "projects" and parts[2] == "schedules":
                return self._schedule_action(parts, body)
            if len(parts) == 3 and parts[0] == "projects" and parts[2] == "delete":
                return self._remove_project(parts[1], body)
            if len(parts) == 3 and parts[0] == "projects" and parts[2] == "update":
                return self._update_project(parts[1], body)
            if len(parts) == 3 and parts[0] == "projects" and parts[2] == "remote":
                return self.project_remote(parts[1], body)
            if len(parts) == 3 and parts[0] == "library":
                return self._library_action(parts[1], parts[2], body)
            if parts[0] == "chat" and self.chat is not None:
                return self._chat_action(parts, body)
        raise ActionError(404, "沒有這個操作。")

    def _check_open(self, parts: list[str]) -> None:
        if self.runtime and self.runtime.pending:
            raise ActionError(409, "正在處理 runtime，請等候重新連線。")
        if self.closing and parts != ["chat", "stop"]:  # Stopping a turn lets it close sooner.
            raise ActionError(409, "Agent Org 正在關閉，不再接受新的操作。請等它重新啟動後再試。")

    def _long_job(self, parts: list[str], body: dict[str, Any]) -> dict[str, Any]:
        """Import a project or install a CLI. Either can take minutes, so only close() waits for it."""
        installs = parts == ["cli", "install"]
        job = f"{parts[0]}:{body.get('provider' if installs else 'id')}"
        with self.lock:
            self._check_open(parts)
            if job in self.long_jobs:  # Two clones into one folder would delete each other's files.
                raise ActionError(409, "同一項操作還在進行，最多要三分鐘。請等它有結果後再試。")
            self.long_jobs.add(job)
        try:
            return self.install_provider_cli(body.get("provider")) if installs else self._add_project(body)
        finally:
            with self.long_done:
                self.long_jobs.remove(job)
                self.long_done.notify_all()

    def _queue_runtime(self, body: dict[str, Any]) -> dict[str, str]:
        if self.runtime is None or not self._config_matches():
            raise ActionError(409, "目前無法從網頁管理執行資料。")
        action, value = body.get("action"), body.get("path")
        if (
            action not in ("create", "switch", "delete")
            or not isinstance(value, str)
            or not value.strip()
            or "\0" in value
        ):
            raise ActionError(400, "請填寫執行資料夾的路徑並選擇操作。")
        if action == "delete" and body.get("confirm") != value:
            raise ActionError(400, "請先確認要永久刪除的執行資料夾路徑。")
        if self.chat and self.chat.history(limit=1)["busy"]:
            raise ActionError(409, "請先等待目前的對話完成，或在對話頁停止它。")
        operation = RuntimeOperation(
            self.root, self.config_path, self.store.path.parent,
            cast(RuntimeAction, action), Path(pasted_path(value)),
        )
        try:
            operation.target()
        except RuntimeRefused as error:
            raise ActionError(400, str(error)) from error
        except (TypeError, ValueError, OSError, yaml.YAMLError) as error:
            LOG.exception("Could not check the runtime path")
            raise ActionError(400, failure_text(error)) from error
        identifier = uuid4().hex
        self.runtime.pending = (identifier, operation)
        return {"operation": identifier}

    def _add_project(self, body: dict[str, Any]) -> dict[str, Any]:
        if not self._config_matches():
            raise ActionError(409, "無法寫入專案設定。")
        try:
            return register_project(
                self.root, self.config_path, self.store.path.parent, body, who=self.who,
            )
        except ProjectBusy as error:
            raise ActionError(409, "專案設定正在更新，請稍後再試。") from error
        except FileExistsError as error:
            raise ActionError(409, str(error)) from error
        except OSError as error:
            raise ActionError(400, "無法寫入工作區。請確認資料夾的存取權限。") from error
        except (TypeError, ValueError) as error:
            raise ActionError(400, str(error)) from error

    def _update_project(self, project_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if not self._config_matches():
            raise ActionError(409, "無法寫入專案設定。")
        try:
            return update_project(
                self.root,
                self.config_path,
                self.store.path.parent,
                project_id,
                body,
                who=self.who,
            )
        except KeyError as error:
            raise ActionError(404, str(error.args[0])) from error
        except ProjectBusy as error:
            raise ActionError(409, str(error)) from error
        except (TypeError, ValueError) as error:
            raise ActionError(400, str(error)) from error

    def _remove_project(self, project_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if not self._config_matches():
            raise ActionError(409, "無法寫入專案設定。")
        delete_workspace = body.get("delete_workspace", False)
        if not isinstance(delete_workspace, bool):
            raise ActionError(400, "delete_workspace 必須是布林值。")
        try:
            return remove_project(
                self.root,
                self.config_path,
                self.store.path.parent,
                project_id,
                store=self.store,
                who=self.who,
                delete_workspace=delete_workspace,
            )
        except KeyError as error:
            raise ActionError(404, str(error.args[0])) from error
        except ProjectBusy as error:
            raise ActionError(409, str(error)) from error
        except (TypeError, ValueError) as error:
            raise ActionError(400, str(error)) from error

    def _known_request(self, request_id: object) -> dict[str, Any]:
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            raise ActionError(400, "工作 ID 格式不正確。")
        request = requests.find(self.store, request_id)
        if request is None:
            raise ActionError(404, "找不到這件工作。")
        return request

    def cancel_request(self, request_id: object) -> dict[str, Any]:
        """Take back everything of a request that is not finished yet."""
        request = self._known_request(request_id)
        # A turn that still plans the request would open new cards for it.
        stopped = False
        if self.chat is not None:
            for row in self.store.queued_chats(self.chat.lane):
                if row["request_id"] == request["id"]:
                    stopped = self.store.unqueue_chat(self.chat.lane, row["id"]) or stopped
            if any(turn["status"] == "running" for turn in request["turns"]):
                stopped = self.store.stop_chat(self.chat.lane) or stopped
        cancelled: list[str] = []
        for card in request["cards"]:
            if card["state"] not in ("done", "cancelled") and card["id"] not in cancelled:
                try:
                    cancelled += self.store.cancel(card["id"], by=self.who)
                except InvalidTransition:
                    continue  # It has just finished, or it is being merged.
        if not cancelled and not stopped:
            raise ActionError(409, "這件工作沒有可以取消的任務。已完成或正在合併的任務不能取消。")
        self._audit("cancel_request", f"request:{request['id']}", cards=cancelled)
        return {"ok": True, "cancelled": cancelled}

    def accept_requests(self, ids: object) -> dict[str, Any]:
        """Note that the person has seen these results. Only finished work can be accepted."""
        if (
            not isinstance(ids, list) or not 1 <= len(ids) <= 500
            or not all(isinstance(value, str) and REQUEST_ID.fullmatch(value) for value in ids)
        ):
            raise ActionError(400, "請指定 1 到 500 件工作。")
        ready = {
            row["id"] for row in requests.listing(self.store)["requests"]
            if row["status"] == "to_review" or row["reply"]  # Noting a reply ends the wait for an answer.
        }
        accepted = [value for value in dict.fromkeys(ids) if value in ready]
        for value in accepted:
            self.store.accept_request(value)
            self._audit("accept_request", f"request:{value}")
        return {"accepted": accepted, "skipped": [value for value in ids if value not in ready]}

    def _chat_action(self, parts: list[str], body: dict[str, Any]) -> dict[str, Any]:
        assert self.chat is not None
        try:
            if parts == ["chat"]:
                request = body.get("request")
                if request is not None:
                    self._known_request(request)
                text = body.get("text")
                attachment_ids = body.get("attachment_ids")
                validated_ids: list[str] | None = None
                if attachment_ids is not None:
                    if not isinstance(attachment_ids, list) or not isinstance(text, str):
                        raise ActionError(400, "附件清單格式不正確。")
                    try:
                        metas = attachments.mark_referenced(self.store, attachment_ids)
                    except ValueError as error:
                        raise ActionError(400, str(error)) from error
                    validated_ids = [meta["id"] for meta in metas]
                if self.who != WHO:  # An outside agent waits for its turn number, so it tries again.
                    turn = self.chat.submit(
                        text, body.get("provider"), request=request,
                        author=self.who.removeprefix("agent:"), attachments=validated_ids,
                    )
                    self._audit("chat_send", f"chat:{turn}")
                    return {"turn": turn}
                sent = self.chat.send(text, body.get("provider"), request=request, attachments=validated_ids)
                self._audit("chat_send", f"chat:{sent.get('turn', 'queued')}")
                return dict(sent)
            if parts == ["chat", "retry"]:
                return self._retry_chat(body.get("turn"))
            if parts == ["chat", "unqueue"]:
                queued = body.get("id")
                if not isinstance(queued, int) or not self.store.unqueue_chat(self.chat.lane, queued):
                    raise ActionError(409, "這則訊息已經送出了。")
                self._audit("chat_unqueue", "chat:queued")
                return {"ok": True}
            if parts == ["chat", "stop"]:
                stopped = self.store.stop_chat(self.chat.lane)
                self._audit("chat_stop", "chat:stop")
                return {"stopping": stopped}
            if parts == ["chat", "new"]:
                self.chat.new()
                self._audit("chat_new", "chat:new")
                return {"new": True}
        except ChatRefused as error:
            raise ActionError(409 if isinstance(error, ChatBusy) else 400, str(error)) from error
        except (ValueError, ValidationError, yaml.YAMLError) as error:
            LOG.exception("Could not start the conversation")
            raise ActionError(409, "執行長的職位設定不正確，請先用 org validate 檢查 roles 資料夾。") from error
        raise ActionError(404, "沒有這個操作。")

    def _retry_chat(self, turn: object) -> dict[str, Any]:
        """Send a message again whose turn failed or was stopped, as part of the same request."""
        assert self.chat is not None
        row = self.store.chat_turn(self.chat.lane, turn) if isinstance(turn, int) else None
        if row is None:
            raise ActionError(404, "找不到這則訊息。")
        if row["status"] not in ("error", "stopped"):
            raise ActionError(409, "這則訊息已經有回覆，不用再送一次。")
        assert isinstance(turn, int)
        sent = self.chat.send(
            row["text"], request=self.store.chat_request(turn) or f"c{turn}", attachments=row["attachments"],
        )
        self._audit("chat_send", f"chat:{sent.get('turn', 'queued')}")
        return dict(sent)

    def _go_on(self, text: str, request: str | None = None) -> bool:
        """Let the orchestrator go on with work that has waited for the person."""
        if self.chat is None:
            return False
        try:
            self.chat.send(text, request=request)
        except Exception:  # What the person did is saved; only the next step is missing.
            LOG.exception("Could not tell the orchestrator")
            return False
        return True

    def approve_role(self, role_id: str) -> dict[str, Any]:
        if not ROLE_ID.fullmatch(role_id):
            raise ActionError(400, "職位 ID 格式不正確。")
        with role_registry_lock(self.store.path.parent) as acquired:
            if not acquired:
                raise ActionError(409, "職位總表正在更新，請稍後重試。")
            result = self._approve_role(role_id)
        # Outside the lock, because the orchestrator may propose the next role at once.
        title = next((entry.get("title") for entry in api.roles(self.root) if entry.get("id") == role_id), role_id)
        request = None
        # Nobody waits for a draft that came with the program, so approving it is not worth a turn.
        asked = any(
            (row["action"], row["target"]) == ("propose_role", f"role:{role_id}") for row in self.audit(sys.maxsize)
        )
        for card in self.store.open_role_requests(role_id):
            asked = True
            request = requests.of_card(self.store, card)
            self.store.resolve_card(card, by=self.who, note=f"職位「{title}」已核准。")
        result["continued"] = asked and self._go_on(
            f"職位「{title}」（{role_id}）已經核准啟用。請接著安排原本在等這個職位的工作；沒有的話，簡短告訴我就好。",
            request if request and request.startswith("c") else None,
        )
        return result

    def set_role_routing(self, role_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if not ROLE_ID.fullmatch(role_id):
            raise ActionError(400, "職位 ID 格式不正確。")
        return self._set_role_routing(role_id, body)

    def _set_role_routing(self, role_id: str, body: dict[str, Any]) -> dict[str, Any]:
        entries = api.roles(self.root)
        entry = next((item for item in entries if item.get("id") == role_id), None)
        if entry is None:
            raise ActionError(404, "registry 裡沒有這個職位。")
        if entry.get("status") not in ("draft", "active"):
            raise ActionError(409, "只有草稿與啟用的職位可以調整路由。")
        try:
            _, role = api.role_definition(self.root, entry, config_path=self.config_path)
        except (OSError, KeyError, TypeError, ValueError, ValidationError, yaml.YAMLError) as error:
            raise ActionError(409, "無法讀取有效的職位定義。") from error
        routing = _routing_update(role, body)
        SettingsStore.for_config(self.config_path).set_role_routing(role_id, routing)
        self._audit("set_role_routing", f"role:{role_id}", version=entry.get("version"))
        return {"ok": True, "role": role_id, "routing": routing}

    def edit_role(self, role_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """Save the instructions and the title of a role as a new version."""
        if not ROLE_ID.fullmatch(role_id):
            raise ActionError(400, "職位 ID 格式不正確。")
        if body.keys() - {"title", "soul", "revision"}:
            raise ActionError(400, "包含未知的職位欄位。")
        soul, title = body.get("soul"), body.get("title")
        if not isinstance(soul, str) or not soul.strip():
            raise ActionError(400, "請填寫工作說明。")
        soul = soul.replace("\r\n", "\n").rstrip() + "\n"
        if len(soul) > SOUL_LIMIT:
            raise ActionError(400, f"工作說明最多 {SOUL_LIMIT} 字。")
        if title is not None:
            title = title.strip() if isinstance(title, str) else ""
            if not title or len(title) > ROLE_TITLE_LIMIT or not title.isprintable():
                raise ActionError(400, f"職稱須為 1 至 {ROLE_TITLE_LIMIT} 個字，不能換行。")
            if role_id == "orchestrator":
                raise ActionError(400, "執行長的職稱是固定的。")
        with role_registry_lock(self.store.path.parent) as acquired:
            if not acquired:
                raise ActionError(409, "職位總表正在更新，請稍後重試。")
            try:
                return self._edit_role(role_id, title, soul, body.get("revision"))
            except (OSError, KeyError, TypeError, ValueError, ValidationError, yaml.YAMLError) as error:
                LOG.exception("Could not edit role %s", role_id)
                raise ActionError(409, "無法安全改寫這個職位的檔案，沒有寫入任何變更。") from error

    def _edit_role(self, role_id: str, title: str | None, soul: str, revision: object) -> dict[str, Any]:
        current = api.role_document(self.root, role_id)
        if current is None:
            raise ActionError(404, "registry 裡沒有這個職位。")
        if current["status"] not in ("draft", "active"):
            raise ActionError(409, "只有草稿與啟用的職位可以修改。")
        if revision != current["revision"]:
            raise ActionError(409, "這個職位在你編輯時已經更新過。請先複製你的內容，重新打開後再改。")
        title = title or current["title"]
        if (title, soul) == (current["title"], current["soul"]):
            return {"ok": True, "role": role_id, "version": current["version"], "revision": current["revision"]}
        roles_root = roles_dir(self.root)
        registry_path = roles_root / "registry.yaml"
        original = registry_path.read_text(encoding="utf-8")
        registry = yaml.safe_load(original)
        index = next(i for i, entry in enumerate(registry["roles"]) if entry["id"] == role_id)
        entry = registry["roles"][index]
        folder = (roles_root.parent / entry["path"]).resolve()
        definition = (folder / "role.yaml").read_text(encoding="utf-8")
        version = next_version(current["version"])
        updated = _replace_line(definition, r"^version:.*$", lambda _: f'version: "{version}"')
        if title != current["title"]:
            updated = _replace_line(
                updated, r"^title:.*$", lambda _: f"title: {json.dumps(title, ensure_ascii=False)}",
            )
        _same_except(
            yaml.safe_load(definition), yaml.safe_load(updated),
            lambda value: value.update(title=title, version=version),
        )
        entry["version"] = version
        if title != current["title"]:
            entry["title"] = title
        listing = registry_text(original, registry, index)
        # The text goes first: a run that starts in between must not pair the new version with the old text.
        changes = {folder / "soul.md": soul, folder / "role.yaml": updated, registry_path: listing}
        with tempfile.TemporaryDirectory(prefix="org-role-") as scratch:
            copy = Path(scratch)
            shutil.copytree(roles_root, copy / "roles")
            for path, text in changes.items():
                (copy / path.relative_to(roles_root.parent)).write_text(text, encoding="utf-8")
            details = [self._clean(error, copy) for error in validate_files(copy, [])]
        if details:
            raise ActionError(422, "修改後的職位沒有通過檢查，沒有寫入任何變更。", details)
        publish(changes, self.store.path.parent, role_id, version, who=self.who, action="edit_role")
        return {"ok": True, "role": role_id, "version": version, "revision": api.role_revision(updated, soul)}

    def _approve_role(self, role_id: str) -> dict[str, Any]:
        roles_root = roles_dir(self.root)
        registry_path = roles_root / "registry.yaml"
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
        role_path = (roles_root.parent / str(entry.get("path", "")) / "role.yaml").resolve()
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

        self._write_role_pair(
            role_path, role_text, new_role, registry_path, new_registry,
            "核准後的職位定義沒有通過 org validate，未寫入。",
        )
        self._audit("approve_role", f"role:{role_id}", version=entry.get("version"))
        return {"ok": True, "role": role_id, "status": "active"}

    def _write_role_pair(
        self, role_path: Path, role_text: str, new_role: str, registry_path: Path,
        new_registry: str, invalid: str,
    ) -> None:
        roles_root = roles_dir(self.root)
        relative = role_path.relative_to(roles_root.parent)
        with tempfile.TemporaryDirectory(prefix="org-role-") as scratch:
            copy = Path(scratch)
            shutil.copytree(roles_root, copy / "roles")
            (copy / relative).write_text(new_role, encoding="utf-8")
            (copy / "roles" / "registry.yaml").write_text(
                new_registry, encoding="utf-8"
            )
            errors = validate_files(copy, [])
            details = [self._clean(error, copy) for error in errors]
        if details:
            raise ActionError(422, invalid, details)
        atomic_write(role_path, new_role)
        try:
            atomic_write(registry_path, new_registry)
        except BaseException:
            atomic_write(role_path, role_text)
            raise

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
            raise ActionError(400, "任務 ID 格式不正確。")
        text = self._note(note)
        try:
            card = self.store.unblock_by_human(card_id, note=text)
        except KeyError as error:
            raise ActionError(404, "找不到這個任務。") from error
        except InvalidTransition as error:
            raise ActionError(409, "只有需要協助或已取消的任務可以重新開始。") from error
        self._audit(
            "unblock_card",
            f"card:{card_id}",
            note=text,
            retry_count=card.get("retry_count"),
        )
        return {"ok": True, "card": card_id, "state": card["state"]}

    def accept_card(self, card_id: str) -> dict[str, Any]:
        """Pass finished work that the independent review could not judge."""
        if not _CARD_ID.fullmatch(card_id):
            raise ActionError(400, "任務 ID 格式不正確。")
        try:
            card = self.store.unblock_by_human(card_id, accepted_by=self.who)
        except KeyError as error:
            raise ActionError(404, "找不到這個任務。") from error
        except InvalidTransition as error:
            raise ActionError(409, "只有成果已完成、但審查無法判斷的任務可以直接通過。") from error
        self._audit("accept_card", f"card:{card_id}")
        return {"ok": True, "card": card_id, "state": card["state"]}

    @staticmethod
    def _note(value: object) -> str | None:
        if value is not None and not isinstance(value, str):
            raise ActionError(400, "備註必須是文字。")
        text = (value or "").strip()
        if len(text) > NOTE_LIMIT:
            raise ActionError(400, f"備註最多 {NOTE_LIMIT} 字。")
        return text or None

    def resolve(self, card_id: str, note: object = None) -> dict[str, Any]:
        """Finish a card that asked a person for something. Cards that wait for it read the note."""
        if not _CARD_ID.fullmatch(card_id):
            raise ActionError(400, "任務 ID 格式不正確。")
        text = self._note(note)
        try:
            card = self.store.resolve_card(card_id, by=self.who, note=text)
        except KeyError as error:
            raise ActionError(404, "找不到這個任務。") from error
        except InvalidTransition as error:
            raise ActionError(409, "只有等待處理的「請人處理」與「職位申請」任務可以標為已處理。") from error
        self._audit("resolve", f"card:{card_id}", note=text)
        # Cards that wait for this one start by themselves. Otherwise someone has to plan what follows.
        waiting = self.store.dependents(card_id)
        request = None if waiting else requests.of_card(self.store, card_id)
        continued = bool(request and request.startswith("c")) and self._go_on(
            f"「{card['title']}」我處理好了。" + (f"\n\n{text}" if text else "")
            + "\n\n請接著安排剩下的工作；如果都完成了，簡短告訴我結果就好。",
            request,
        )
        return {
            "ok": True, "card": card_id, "state": card["state"],
            "waiting": len(waiting), "continued": continued,
        }

    def cancel(self, card_id: str) -> dict[str, Any]:
        if not _CARD_ID.fullmatch(card_id):
            raise ActionError(400, "任務 ID 格式不正確。")
        try:
            cancelled = self.store.cancel(card_id, by=self.who)
        except KeyError as error:
            raise ActionError(404, "找不到這個任務。") from error
        except InvalidTransition as error:
            raise ActionError(409, "這個任務已經結束，或正在合併，不能取消。") from error
        self._audit("cancel_card", f"card:{card_id}", cards=cancelled)
        return {"ok": True, "cancelled": cancelled}

    def set_concurrency(self, value: object) -> dict[str, Any]:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 1 <= value <= MAX_CONCURRENCY
        ):
            raise ActionError(400, f"並發上限必須是 1 到 {MAX_CONCURRENCY} 的整數。")
        if not self._config_matches():
            raise ActionError(409, "UI 不是用預設的 Runner 設定啟動，無法從這裡調整。")
        current = load_config(self.config_path).limits.max_concurrency
        if current == value:
            return {"ok": True, "max_concurrency": value, "changed": False}
        SettingsStore.for_config(self.config_path).set_setting("max_concurrency", value)
        self._audit("set_max_concurrency", "runner:config", before=current, after=value)
        return {"ok": True, "max_concurrency": value, "changed": True}

    def set_review(self, enabled: object) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise ActionError(400, "enabled 必須是 true 或 false。")
        before = self.store.review_enabled()
        self.store.set_review_enabled(enabled)
        self._audit("set_review", "board:review", before=before, after=enabled)
        return {"ok": True, "review_enabled": enabled}

    def set_dispatch(self, enabled: object) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise ActionError(400, "enabled 必須是 true 或 false。")
        before = not self.store.is_stopped()
        self.store.set_stopped(not enabled)
        self._audit("set_dispatch", "board:dispatch", before=before, after=enabled)
        return {"ok": True, "dispatch_enabled": enabled}

    def create_card(self, body: dict[str, Any]) -> dict[str, Any]:
        """Create a task from the fields a caller has to decide; the rest get defaults."""
        card: dict[str, Any] = {
            "kind": "task",
            "labels": body.get("labels", []),
            "scope": {"paths": body.get("paths", [])},
            "context": {"related_cards": body.get("related_cards", []), "lessons": []},
            **{name: body[name] for name in _CARD_FIELDS if name in body},
        }
        try:
            validate_card(card)
        except ValidationError as error:
            detail = card_error(error).replace("scope.paths", "paths")
            raise ActionError(400, f"任務內容不正確：{detail}") from error
        try:
            check_target(self.root, self.config_path, card)
            if card.get("attachments"):
                attachments.mark_referenced(self.store, card["attachments"])
        except ValueError as error:
            raise ActionError(400, str(error)) from error
        try:
            created = self.store.create_card(card)
        except sqlite3.IntegrityError as error:
            raise ActionError(409, f"任務 {card['id']} 已經存在。") from error
        except ValueError as error:  # depends_on names a card that cannot come first.
            raise ActionError(400, str(error)) from error
        self._audit("create_card", f"card:{created['id']}")
        return {"id": created["id"], "state": created["state"]}

    def create_token(self, name: object) -> dict[str, Any]:
        try:
            token = issue_token(self.store, name)
        except FileExistsError as error:
            raise ActionError(409, str(error)) from error
        except (TypeError, ValueError) as error:
            raise ActionError(400, str(error)) from error
        self._audit("token_create", f"token:{name}")
        return {"name": name, "token": token}

    def revoke_token(self, name: str) -> dict[str, Any]:
        if not self.store.revoke_api_token(name):
            raise ActionError(404, "找不到這個權杖，可能已經撤銷。")
        self._audit("token_revoke", f"token:{name}")
        return {"ok": True}

    def login_status(self, session_id: str) -> dict[str, Any] | None:
        return self.web_login.status(session_id)

    def login_input(self, session_id: object, text: object) -> dict[str, Any]:
        if not isinstance(session_id, str) or not session_id:
            raise ActionError(400, "缺少登入工作階段 ID。")
        if not isinstance(text, str) or not text.strip() or len(text) > 2000 or "\0" in text:
            raise ActionError(400, "請輸入有效的授權碼或回應內容。")
        try:
            return self.web_login.send_input(session_id, text.strip())
        except KeyError as error:
            raise ActionError(404, "找不到這個登入流程。") from error
        except (OSError, ValueError) as error:
            raise ActionError(409, str(error)) from error

    def login_cancel(self, session_id: object) -> dict[str, Any]:
        if not isinstance(session_id, str) or not session_id:
            raise ActionError(400, "缺少登入工作階段 ID。")
        try:
            return self.web_login.cancel(session_id)
        except KeyError as error:
            raise ActionError(404, "找不到這個登入流程。") from error

    def install_provider_cli(self, provider: object) -> dict[str, Any]:
        if not isinstance(provider, str) or provider not in PROVIDERS:
            raise ActionError(400, "不支援這個 provider。")
        if not self._config_matches():
            raise ActionError(409, "目前無法從網頁安裝這個環境的 CLI。")
        try:
            install_cli(provider)
        except ValueError as error:
            raise ActionError(400, str(error)) from error
        registry = self.registry or default_registry()
        cli_version: str | None = None
        try:
            config = load_config(self.config_path)
            router = ProviderRouter(self.root, config, registry, store=self.store)
            router.refresh([provider])
            cli_version = router.enabled.get(provider, (None, frozenset()))[0]
        except Exception as error:  # noqa: BLE001 - install succeeded; probe can retry later
            LOG.warning("Could not refresh %s after CLI install: %s", provider, error)
        self._audit("install_cli", f"provider:{provider}")
        return {"ok": True, "provider": provider, "version": cli_version}

    def login(
        self, provider: object, profile: object, *, mode: object = None,
    ) -> dict[str, Any]:
        if not isinstance(provider, str) or provider not in PROVIDERS:
            raise ActionError(400, "不支援這個 provider。")
        if not isinstance(profile, str):
            raise ActionError(400, "profile 名稱不正確。")
        if mode is not None and mode not in ("console", "web"):
            raise ActionError(400, "不支援這個登入模式。")
        try:
            directory = profile_directory(self.store.path.parent, provider, profile)
        except ValueError as error:
            raise ActionError(400, "profile 名稱不正確。") from error
        adapter = (self.registry or default_registry()).get(provider)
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
        use_web = mode == "web" or (mode is None and self.launcher is _console_launcher and os.name != "nt")
        if use_web and self._config_matches():
            try:
                session = self.web_login.start(self.store.path.parent, adapter, profile)
            except ValueError as error:
                raise ActionError(409, str(error)) from error
            self._audit("login", f"profile:{provider}/{profile}", launched=True)
            return {
                "ok": True,
                "mode": "web",
                "provider": provider,
                "profile": profile,
                "launched": False,
                "command": command,
                "session": session,
            }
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
