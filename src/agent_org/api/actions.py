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
from jsonschema import ValidationError
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

from agent_org import api
from agent_org.adapters.base import Capability
from agent_org.adapters.registry import PROVIDERS, default_registry
from agent_org.api.projects import ProjectBusy, public_project, register_project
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
from agent_org.state import provider_records
from agent_org.validation import validate_files, validate_role

WHO = "human-ui"
MAX_CONCURRENCY = 32
NOTE_LIMIT = 500
_CARD_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:-]{0,99}")
_TARGET = re.compile(r"[a-z]+:[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,99}")
_MODEL_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,99}")
_ROUTING_FIELDS = {"allowed_cli", "preferred_cli", "fallback_cli", "model_tier", "models"}
_MIRRORS = ("model_tier", "preferred_cli")
_ACTIONS = {
    "approve_role",
    "set_role_routing",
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


def _yaml_key(mapping: MappingNode, name: str) -> yaml.Node:
    for key, value in mapping.value:
        if key.value == name:
            return value
    raise ActionError(409, "無法安全改寫檔案，請手動修改。")


def _yaml_mapping(node: yaml.Node | None) -> MappingNode:
    if not isinstance(node, MappingNode) or node.flow_style:
        raise ActionError(409, "無法安全改寫檔案，請手動修改。")
    return node


def _edit_yaml_fields(
    text: str, mapping: MappingNode, changes: dict[str, Any],
) -> str:
    """Replace field values on their own lines, retaining comments in block values."""
    if not changes:
        return text
    lines = text.splitlines(keepends=True)
    tokens = [
        token for token in yaml.scan(text)
        if token.start_mark.index < token.end_mark.index
    ]
    edited = dict(changes)
    line_updates = {}
    last_line = -1
    for key, value in mapping.value:
        start = key.start_mark.line
        # Block nodes end at the next token. Only count tokens inside this value.
        value_tokens = [
            token for token in tokens
            if value.start_mark.index <= token.start_mark.index < value.end_mark.index
        ]
        end = max((token.end_mark.line for token in value_tokens), default=start)
        last_line = max(last_line, end)
        if key.value not in edited:
            continue
        if (
            not isinstance(key, ScalarNode) or start != key.end_mark.line
            or value.start_mark.index < key.end_mark.index
            or any(token.start_mark.line != token.end_mark.line for token in value_tokens)
        ):
            raise ActionError(409, "無法安全改寫檔案，請手動修改。")
        suffix_columns = {
            token.end_mark.line: token.end_mark.column for token in value_tokens
        }
        line = lines[start]
        colon = re.match(r"[ \t]*:", line[key.end_mark.column:])
        if colon is None:
            raise ActionError(409, "無法安全改寫檔案，請手動修改。")
        after_key = key.end_mark.column + colon.end()
        current_end = suffix_columns.pop(start, after_key)
        suffix = line[current_end:]
        replacement = json.dumps(edited.pop(key.value), ensure_ascii=False)
        line_updates[start] = f"{line[:after_key]} {replacement}{suffix}"
        for index, column in suffix_columns.items():
            comment = lines[index][column:]
            line_updates[index] = (
                " " * key.start_mark.column + comment.lstrip(" \t")
                if comment.lstrip(" \t").startswith("#") else ""
            )
    for index, line in line_updates.items():
        lines[index] = line
    if edited:
        indent = " " * mapping.value[0][0].start_mark.column
        newline = "\r\n" if "\r\n" in text else "\n"
        if not lines[last_line].endswith(("\r", "\n")):
            lines[last_line] += newline
        lines[last_line + 1:last_line + 1] = [
            f"{indent}{key}: {json.dumps(value, ensure_ascii=False)}{newline}"
            for key, value in edited.items()
        ]
    return "".join(lines)


def _routing_update(role: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    if body.keys() - _ROUTING_FIELDS:
        raise ActionError(400, "包含未知的路由設定欄位。")
    routing = {**role["routing"], **{key: value for key, value in body.items() if key != "models"}}
    if "models" in body:
        patch = body["models"]
        if not isinstance(patch, dict):
            raise ActionError(400, "模型覆寫必須按 CLI 設定。")
        models = dict(routing.get("models", {}))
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
    try:
        validate_role({**role, "routing": routing})
    except ValidationError as error:
        raise ActionError(400, "路由設定無效。", [f"{error.json_path}: {error.message}"]) from error
    return routing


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
                    if (entry.get("who"), entry.get("action")) in {
                        ("orchestrator", "propose_role"), ("orchestrator", "add_project"),
                    }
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
            if len(parts) == 3 and parts[0] == "roles" and parts[2] == "routing":
                return self.set_role_routing(parts[1], body)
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
        try:
            return register_project(
                self.root, self.config_path, self.store.path.parent, body, who=WHO,
            )
        except ProjectBusy as error:
            raise ActionError(409, "Project configuration is being updated.") from error
        except FileExistsError as error:
            raise ActionError(409, "This project id already exists.") from error
        except ValueError as error:
            raise ActionError(400, str(error)) from error
        except (TypeError, yaml.YAMLError) as error:
            raise ActionError(400, "Project configuration did not pass validation.") from error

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

    def set_role_routing(self, role_id: str, body: dict[str, Any]) -> dict[str, Any]:
        if not ROLE_ID.fullmatch(role_id):
            raise ActionError(400, "職位 ID 格式不正確。")
        with role_registry_lock(self.store.path.parent) as acquired:
            if not acquired:
                raise ActionError(409, "職位總表正在更新，請稍後重試。")
            return self._set_role_routing(role_id, body)

    def _set_role_routing(self, role_id: str, body: dict[str, Any]) -> dict[str, Any]:
        registry_path = self.root / "roles" / "registry.yaml"
        registry_text = registry_path.read_bytes().decode("utf-8")
        registry = yaml.safe_load(registry_text)
        entries = registry["roles"]
        index = next((i for i, entry in enumerate(entries) if entry.get("id") == role_id), None)
        if index is None:
            raise ActionError(404, "registry 裡沒有這個職位。")
        entry = entries[index]
        if entry.get("status") not in ("draft", "active"):
            raise ActionError(409, "只有草稿與啟用的職位可以調整路由。")
        try:
            role_path, role = api.role_definition(self.root, entry)
        except (OSError, KeyError, TypeError, ValueError, ValidationError, yaml.YAMLError) as error:
            raise ActionError(409, "無法讀取有效的職位定義。") from error
        routing = _routing_update(role, body)
        changes = {key: value for key, value in routing.items() if role["routing"].get(key) != value}
        mirrors = {key: routing[key] for key in _MIRRORS if entry.get(key) != routing[key]}
        role_text = role_path.read_bytes().decode("utf-8")
        registry_node = _yaml_key(_yaml_mapping(yaml.compose(registry_text)), "roles")
        if not isinstance(registry_node, SequenceNode):
            raise ActionError(409, "無法安全改寫 registry，請手動修改。")
        new_role = _edit_yaml_fields(
            role_text, _yaml_mapping(_yaml_key(_yaml_mapping(yaml.compose(role_text)), "routing")),
            changes,
        )
        new_registry = _edit_yaml_fields(
            registry_text, _yaml_mapping(registry_node.value[index]), mirrors,
        )
        try:
            _same_except(role, yaml.safe_load(new_role), lambda value: value.update(routing=routing))
            _same_except(
                registry, yaml.safe_load(new_registry),
                lambda value: value["roles"][index].update(mirrors),
            )
        except yaml.YAMLError as error:
            raise ActionError(409, "無法安全改寫檔案，請手動修改。") from error
        self._write_role_pair(
            role_path, role_text, new_role, registry_path, new_registry,
            "調整後的職位定義沒有通過 org validate，未寫入。",
        )
        self._audit("set_role_routing", f"role:{role_id}", version=entry.get("version"))
        return {"ok": True, "role": role_id, "routing": routing}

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
        relative = role_path.relative_to(self.root)
        roles_root = self.root / "roles"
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
