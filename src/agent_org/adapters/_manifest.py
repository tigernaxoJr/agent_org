"""Manifest-based implementation shared by the real CLI adapters."""

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from threading import Lock
from time import time
from typing import Any, TypedDict, cast

from agent_org.adapters import _process
from agent_org.adapters._phases import claude_meter, codex_meter, with_phase_usage
from agent_org.adapters.base import (
    Capability,
    ModelOption,
    PhaseSplit,
    Quota,
    RunError,
    RunRequest,
    RunResult,
    Usage,
)
from agent_org.adapters.observations import grouped_windows, rate_windows
from agent_org.adapters.outbox import OUTBOX_INSTRUCTIONS, REPLY_INSTRUCTIONS
from agent_org.config import read_yaml

_CAPABILITIES = {member.value: member for member in Capability} | {
    "write_scope": Capability.WORKSPACE_WRITE_SANDBOX,
    "mcp_inline": Capability.MCP_STDIO,
}
_HELP_FLAG = re.compile(r"(?<![\w-])--?[a-zA-Z][\w-]*")
# A reminder on standard error, which is not the reason why a run ended.
_NOTICE = re.compile(r"(?!\s*error\b).*(?:\bwarning\b|\bdeprecated\b|--effort)", re.IGNORECASE)
_FAILURE_LENGTH = 500
# Broken input for a JSON parser. Deep nesting raises RecursionError.
_JSON_ERRORS = (ValueError, RecursionError)


class _CaptureOptions(TypedDict, total=False):
    cancelled: Callable[[], bool]
    on_stdout: Callable[[str], None]


def _well_formed(text: str) -> str:
    """Join surrogate pairs and replace lone halves, which UTF-8 and SQLite reject."""
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


class _TextStream:
    """Deliver assistant text as it arrives, with a blank line between messages."""

    def __init__(self, kind: str, emit: Callable[[str], None]) -> None:
        self.kind = kind
        self.emit = emit
        self.started = self.new_message = False
        self.half = ""

    def feed(self, record: dict[str, Any]) -> None:
        text: object = None
        if self.kind == "agent_message" and record.get("type") == "item.completed":
            item = record.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                self.new_message, text = True, item.get("text")
        elif self.kind == "text_delta" and record.get("type") == "stream_event":
            event = record.get("event")
            if isinstance(event, dict) and event.get("type") == "message_start":
                self.new_message = True
            elif isinstance(event, dict) and event.get("type") == "content_block_delta":
                delta = event.get("delta")
                if isinstance(delta, dict) and delta.get("type") == "text_delta":
                    text = delta.get("text")
        if not isinstance(text, str) or not text:
            return
        if self.new_message and self.started:
            text = f"\n\n{text}"
        self.started, self.new_message = True, False
        text = self.half + text
        # An emoji can be split between two updates.
        self.half = text[-1] if "\ud800" <= text[-1] <= "\udbff" else ""
        if text := text.removesuffix(self.half):
            self.emit(_well_formed(text))

    def close(self) -> None:
        if self.half:
            self.emit(_well_formed(self.half))
            self.half = ""


def _objects(text: str, output_format: str) -> list[dict[str, Any]]:
    records = []
    if output_format in {"json", "jsonl_or_json"}:
        try:
            obj = json.loads(text)
        except _JSON_ERRORS:
            pass
        else:
            return [obj] if isinstance(obj, dict) else []
    if output_format == "json":
        # The object may span lines and follow or precede a notice.
        decoder, end = json.JSONDecoder(), 0
        for start in re.finditer(r"^[ \t]*\{", text, re.MULTILINE):
            if start.end() > end:
                try:
                    obj, end = decoder.raw_decode(text, start.end() - 1)
                except _JSON_ERRORS:
                    continue
                records.append(obj)
        return records
    # splitlines() would also split at characters that JSON strings may contain, such as U+2028.
    for line in text.split("\n"):
        try:
            obj = json.loads(line)
        except _JSON_ERRORS:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _shorten(prompt: str, part: str, excess: int) -> str:
    kept = part[: max(0, len(part) - excess - 200)].rstrip()
    return prompt.replace(part, (
        f"{kept}\n[{len(part) - len(kept)} more characters were cut to fit the command line. "
        "If this came from a file in the working directory, read the rest there.]"
    ), 1)


def _token(raw: Mapping[str, object], key: str) -> int | None:
    value = raw.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _subtract(current: int | None, previous: int | None) -> int | None:
    if current is None or previous is None or current < previous:
        return None
    return current - previous


def _usage(raw: Mapping[str, object], rules: Mapping[str, Any]) -> Usage | None:
    cached = _token(raw, rules["cache_read"])
    uncached = _token(raw, rules["input"])
    if rules.get("input_includes_cache"):
        uncached = _subtract(uncached, cached)
    elif (key := rules.get("cache_write")) and key in raw:
        written = _token(raw, key)
        uncached = uncached + written if uncached is not None and written is not None else None
    output = _token(raw, rules["output"])
    return Usage(cached, uncached, output) if any(
        value is not None for value in (cached, uncached, output)
    ) else None


_MODEL_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}")


def _pick(record: object, path: str) -> object:
    for key in path.split("."):
        record = record.get(key) if isinstance(record, dict) else None
    return record


def _said(record: dict[str, Any], paths: Sequence[str]) -> list[str]:
    """What an event says about a failure, with the most telling text first."""
    values = [_pick(record, path) for path in paths]
    return [
        "; ".join(map(str, value)) if isinstance(value, list)
        else value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        for value in values if value
    ]


def _explanation(text: str) -> str:
    """The words of a CLI for a person: one short paragraph without secrets and reminders."""
    from agent_org.api.http import _public_text  # That module imports the adapters.

    # Shorten it after masking, which needs the beginning of a secret to recognize it.
    text = text[-100_000:]
    lines = "\n".join(line for line in text.splitlines() if not _NOTICE.match(line))
    words = " ".join((_public_text(lines) or "").split())
    if len(words) <= _FAILURE_LENGTH:
        return words
    half = _FAILURE_LENGTH // 2
    return f"{words[:half]} … {words[-half:]}"


def parse_model_list(text: str, spec: Mapping[str, Any]) -> tuple[ModelOption, ...]:
    """Parse ``list_models`` output: ``tsv`` (name, label per line) or ``json``."""
    options: dict[str, ModelOption] = {}
    if spec.get("format") == "json":
        fields = spec.get("fields", {})
        hidden = spec.get("hidden", {})
        found = (_pick(record, spec["items"]) for record in _objects(text, "jsonl_or_json"))
        for item in next((items for items in found if isinstance(items, list)), []):
            if not isinstance(item, dict) or any(item.get(k) == v for k, v in hidden.items()):
                continue
            name = _pick(item, fields.get("name", "name"))
            if not isinstance(name, str) or not _MODEL_TOKEN.fullmatch(name):
                continue
            label = _pick(item, fields["label"]) if "label" in fields else None
            efforts: tuple[str, ...] = ()
            if "efforts" in fields:
                listing, _, key = fields["efforts"].partition("[].")
                raw = _pick(item, listing)
                levels = [_pick(entry, key) if key else entry for entry in raw] if isinstance(raw, list) else []
                efforts = tuple(
                    value for value in levels if isinstance(value, str) and _MODEL_TOKEN.fullmatch(value)
                )
            default = _pick(item, fields["default_effort"]) if "default_effort" in fields else None
            resolved = _pick(item, fields["resolved"]) if "resolved" in fields else None
            options.setdefault(name, ModelOption(
                name, label if isinstance(label, str) else None, efforts,
                default if isinstance(default, str) and default in efforts else None,
                resolved if isinstance(resolved, str) else None,
            ))
    else:
        for line in text.splitlines():
            name, _, label = line.strip().partition("\t")
            if _MODEL_TOKEN.fullmatch(name):
                options.setdefault(name, ModelOption(name, label.strip() or None))
    return tuple(options.values())


class ManifestAdapter:
    def __init__(self, provider: str, manifest_dir: Path | None = None) -> None:
        self.provider = provider
        if manifest_dir is None:
            package = Path(__file__).resolve().parents[1]
            manifest_dir = package / "adapter_manifests"
            if not manifest_dir.is_dir():
                manifest_dir = package.parents[1] / "runner" / "adapters"
        self.manifest = cast(dict[str, Any], read_yaml(manifest_dir / f"{provider}.yaml"))
        if self.manifest["cli"] != provider:
            raise ValueError(f"Manifest does not describe {provider}")
        self._spec: dict[str, Any] = self.manifest["capabilities"]
        self._totals: dict[tuple[str | None, str], Usage] = {}
        self._usage_lock = Lock()
        self._cli_version: str | None = None

    @property
    def capabilities(self) -> frozenset[Capability]:
        return frozenset(
            _CAPABILITIES[name] for name, description in self._spec.items()
            if description and name in _CAPABILITIES and (
                not isinstance(description, dict)
                or description.get("platform", sys.platform) == sys.platform
            )
        )

    def _args(self, name: str, **values: object) -> list[str]:
        spec = self._spec.get(name)
        return self._format(spec.get("args", []), **values) if isinstance(spec, dict) else []

    @staticmethod
    def _format(parts: Sequence[str], **values: object) -> list[str]:
        return [part.format_map(values) for part in parts]

    def _env(
        self, config_dir: Path | None, git_safe_dirs: Sequence[Path] = (),
    ) -> dict[str, str]:
        env = _process.child_env()
        if git_safe_dirs:
            # A sandboxed process may run git as another Windows user, which git rejects
            # as dubious ownership. Trust only the named worktrees through the environment.
            count = int(env.get("GIT_CONFIG_COUNT") or 0)
            for index, directory in enumerate(git_safe_dirs, start=count):
                env[f"GIT_CONFIG_KEY_{index}"] = "safe.directory"
                env[f"GIT_CONFIG_VALUE_{index}"] = directory.resolve().as_posix()
            env["GIT_CONFIG_COUNT"] = str(count + len(git_safe_dirs))
        if config_dir is not None:
            env[self._spec["config_dir"]["env"]] = str(config_dir.resolve())
        return env

    def _headless_env(self, request: RunRequest) -> dict[str, str]:
        env = self._env(request.config_dir, request.git_safe_dirs)
        settings = self.manifest.get("headless_env", {})
        if settings.get("platform", sys.platform) == sys.platform:
            env.update(settings.get("set", {}))
            for name, options in settings.get("append", {}).items():
                current = env.get(name)
                env[name] = f"{current} {options}" if current else options
        return env

    @staticmethod
    def _flags(spec: object) -> set[str]:
        """The flags a capability adds to a headless run. ``cmd`` / ``web_cmd`` are commands of their own."""
        lists = [value for key, value in spec.items() if key not in ("cmd", "web_cmd")] if isinstance(spec, dict) else []
        return {
            part for value in lists if isinstance(value, list)
            for part in value if isinstance(part, str) and _HELP_FLAG.fullmatch(part)
        }

    def sandbox_cleanup(
        self, parent: Path, directory: str, *, config_dir: Path | None = None
    ) -> None:
        if Capability.SANDBOX_CLEANUP not in self.capabilities:
            raise NotImplementedError(f"{self.provider} has no sandbox cleanup on this platform")
        # cmd.exe receives a literal child name, never a path or shell metacharacters.
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", directory):
            raise ValueError(f"Invalid sandbox cleanup directory: {directory!r}")
        command = self._format(self._spec["sandbox_cleanup"]["cmd"], directory=directory)
        _process.capture(command, parent, self._env(config_dir), 30).check_returncode()

    def _probe(
        self, name: str, cwd: Path | None, config_dir: Path | None, timeout_seconds: float,
    ) -> subprocess.CompletedProcess[str] | None:
        try:
            return _process.capture(
                self._spec[name]["cmd"], cwd or Path.cwd(), self._env(config_dir), timeout_seconds,
                stdin=self._spec[name].get("stdin"),
            )
        except OSError:
            return None

    def version(
        self, *, cwd: Path | None = None, config_dir: Path | None = None,
        timeout_seconds: float = 15,
    ) -> str | None:
        completed = self._probe("version", cwd, config_dir, timeout_seconds)
        if completed and completed.returncode == 0:
            lines = completed.stdout.strip().splitlines()
            self._cli_version = lines[0] if lines else None
            return self._cli_version
        return None

    def auth_status(
        self, *, cwd: Path | None = None, config_dir: Path | None = None,
        timeout_seconds: float = 15,
    ) -> bool | None:
        completed = self._probe("auth_status", cwd, config_dir, timeout_seconds)
        if completed is None or completed.returncode not in {0, 1}:
            return None
        return completed.returncode == int(self._spec["auth_status"]["ok_exit"])

    def login(self, *, config_dir: Path | None = None) -> int:
        env = self._env(config_dir)
        return subprocess.run(_process.program(self._spec["login"]["cmd"], env), env=env, check=False).returncode

    def quota_snapshot(self, *, config_dir: Path | None = None) -> tuple[Quota, ...]:
        spec = self._spec.get("quota_snapshot")
        if not isinstance(spec, dict) or "cmd" not in spec:
            return ()
        completed = self._probe("quota_snapshot", None, config_dir, 15)
        if completed is None or completed.returncode != 0:
            return ()
        try:
            raw = json.loads(completed.stdout)
        except ValueError:
            return grouped_windows(_objects(completed.stdout, "jsonl_or_json"))
        return grouped_windows(raw if isinstance(raw, list) else [raw])

    def list_models(
        self, *, config_dir: Path | None = None, timeout_seconds: float = 30,
    ) -> tuple[ModelOption, ...]:
        """Ask the CLI which models it offers; an empty tuple means it could not say."""
        spec = self._spec.get("list_models")
        if not isinstance(spec, dict) or "cmd" not in spec:
            return ()
        completed = self._probe("list_models", None, config_dir, timeout_seconds)
        if completed is None or completed.returncode != 0:
            return ()
        return parse_model_list(completed.stdout, spec)

    def offline_contract(self) -> set[Capability]:
        """Capabilities whose flags the installed CLI still lists in its help."""
        headless = self._spec["run_headless"]
        command = headless["cmd"]
        prefix = command[:2] if len(command) > 1 and not command[1].startswith("-") else command[:1]
        completed = _process.capture([*prefix, "--help"], Path.cwd(), self._env(None), 15)
        completed.check_returncode()
        # Some CLIs print their help on standard error.
        flags = set(_HELP_FLAG.findall(completed.stdout + completed.stderr))
        required = {part for part in command if _HELP_FLAG.fullmatch(part)} | self._flags(headless)
        # The prompt, model, tool limits and isolation apply to every run.
        for name, spec in self._spec.items():
            if name not in _CAPABILITIES:
                required |= self._flags(spec)
        if not required <= flags:
            return set()
        return {
            _CAPABILITIES[name] for name, spec in self._spec.items()
            if name in _CAPABILITIES and self._flags(spec) <= flags
        } & self.capabilities

    def _tool_args(
        self, tools: Mapping[str, Sequence[str]] | None, scoped: bool, report_artifacts: bool = False,
    ) -> list[str]:
        spec = self._spec["tool_allowlist"]
        if not spec:
            return []
        allow = set(tools.get("allow", ())) if tools is not None else set()
        deny = set(tools.get("deny", ())) if tools is not None else set()
        if spec["strategy"] == "shell_toggle":
            # The CLI can remove shell altogether, but has no command-level allowlist.
            # A sandbox bounds what the shell may write, so denying a destructive variant
            # does not need to remove it. Without a sandbox, any deny removes it.
            keep = (allow - deny) & set(spec["shell_roles"]) and (scoped or not deny)
            return [] if keep else list(spec["disable_shell"])
        role_tools = spec["role_tools"]
        selected = set(spec["default"]) if tools is None else {
            native for role_tool in allow for native in role_tools.get(role_tool, ())
        }
        if report_artifacts:
            selected.update(role_tools.get("write_repo", ()))
        selected.difference_update(
            native for role_tool in deny for native in role_tools.get(role_tool, ())
        )
        extra: list[str] = []
        if scoped or deny.intersection(spec["deny_shell"]):
            selected.difference_update(spec["shell_tools"])
            # Free shell breaks the write boundary, so only named command prefixes return.
            table = self._spec.get("scoped_commands") or {}
            commands = sorted({
                pattern for role_tool in allow - deny for pattern in table.get(role_tool, ())
            })
            if commands:
                selected.update(spec["shell_tools"])
                extra = self._args("scoped_commands", commands=",".join(commands))
        if preapproved := selected.intersection(spec["preapproved"]["tools"]):
            extra += self._format(spec["preapproved"]["args"], names=",".join(sorted(preapproved)))
        return [
            *self._args("tool_allowlist", builtin_tools=",".join(sorted(selected))), *extra,
        ]

    def _mcp_args(
        self, command: tuple[str, ...], tools: Mapping[str, Sequence[str]] | None,
    ) -> list[str]:
        spec = self._spec["mcp_inline"]
        if not command or not spec:
            return []
        server = spec["server"]
        selected = set(tools.get("allow", ())) - set(tools.get("deny", ())) if tools else set()
        selected.difference_update(self._spec["tool_allowlist"].get("role_tools", ()))
        # A supplied command is trusted and is responsible for enforcing its own role policy.
        names = sorted(name for name in selected if re.fullmatch(r"[A-Za-z0-9_-]+", name))
        if spec["strategy"] == "config_overrides":
            values = {
                "server": server, "encoded_command": json.dumps(command[0], ensure_ascii=False),
                "encoded_argv": json.dumps(command[1:], ensure_ascii=False),
                "encoded_tools": json.dumps(names),
            }
            args = []
            for key in ("command", "argv", "approval"):
                args.extend(self._format(spec[key], **values))
            args.extend(self._format(spec.get("required", []), **values))
            if tools is not None:
                args.extend(self._format(spec["tools"], **values))
            return args
        config = {"mcpServers": {server: {"command": command[0], "args": list(command[1:])}}}
        args = self._args("mcp_inline", mcp_json=json.dumps(config))
        if names or tools is None:
            allowed = (
                spec["trusted_server"].format(server=server) if tools is None else
                ",".join(spec["tool_name"].format(server=server, tool=name) for name in names)
            )
            args.extend(self._format(spec["allowed"], mcp_tools=allowed))
        return args

    def _common_args(
        self, cwd: Path, instructions: str, command: tuple[str, ...],
        tools: Mapping[str, Sequence[str]] | None, scoped: bool, read_only: bool = False,
        report_artifacts: bool = False,
    ) -> list[str]:
        args = self._args("set_cwd", cwd=cwd)
        args += self._args("read_only" if read_only else "write_scope")
        args += self._args("isolate_user_config")
        args += self._tool_args(tools, scoped or read_only, report_artifacts)
        args += self._mcp_args(command, tools)
        if instructions:
            args += self._args(
                "system_instructions", instructions=instructions,
                encoded_instructions=json.dumps(instructions, ensure_ascii=False),
            )
        return args

    def _headless_command(
        self, request: RunRequest, instructions: str,
        tools: Mapping[str, Sequence[str]] | None,
    ) -> tuple[list[str], str | None]:
        """The command, and the prompt when the CLI reads it from standard input."""
        cwd = request.cwd.resolve()
        root = request.writable_root
        scoped = root is not None
        if root is not None and root.resolve() != cwd:
            raise ValueError("The requested writable root must be the working directory")
        if scoped and not self._spec["write_scope"]:
            raise ValueError(f"{self.provider} cannot enforce a workspace write scope")
        if request.read_only and (scoped or not self._spec.get("read_only")):
            raise ValueError(f"{self.provider} cannot run this request read-only")
        report_artifacts = request.read_only and request.report_artifacts and bool(self._spec["write_scope"])
        if request.fork and (not request.session_id or not self._spec.get("fork")):
            raise ValueError(f"{self.provider} requires a session and fork support to fork")
        if request.session_id and request.session_id.startswith("-"):
            raise ValueError("Invalid session ID")
        headless = self._spec["run_headless"]
        argv = list(headless["cmd"])
        if request.on_text:
            argv += self._args("headless_text_stream")
        argv += headless.get("extra", [])
        argv += self._common_args(
            cwd, instructions, request.mcp_cmd, tools, scoped or report_artifacts,
            request.read_only and not report_artifacts, report_artifacts,
        )
        for directory in request.read_dirs:
            argv += self._args("read_dirs", directory=directory)
        if request.model:
            argv += self._args("model", model=request.model)
        if request.effort:
            argv += self._args("effort", effort=request.effort)
        if request.auto_compact_tokens:
            argv += self._args("auto_compact_threshold", tokens=request.auto_compact_tokens)
        if request.session_id:
            mode = "fork" if request.fork else "resume"
            argv += self._args(mode, session_id=request.session_id)
        prefix = []
        if instructions and self._spec["system_instructions"].get("strategy") == "first_message":
            prefix.append(instructions)
        if request.allow_outbox and not self._spec["mcp_inline"]:
            prefix.append((REPLY_INSTRUCTIONS if request.read_only and not report_artifacts else OUTBOX_INSTRUCTIONS).rstrip())
        prompt = "\n\n".join([*prefix, request.prompt])
        if self._spec["prompt"].get("stdin"):
            return argv + self._args("prompt"), prompt
        return argv + self._args("prompt", prompt=prompt), None

    def _per_call_usage(
        self, request: RunRequest, session: str | None, total: Usage | None,
    ) -> Usage | None:
        if not self._spec["usage_per_call"]["cumulative"]:
            return total
        if not session:
            return None
        profile = str(request.config_dir.resolve()) if request.config_dir is not None else None
        with self._usage_lock:
            previous = self._totals.get((profile, request.session_id)) if request.session_id else None
            if total is None:
                self._totals.pop((profile, session), None)
                return None
            self._totals[(profile, session)] = total
        if request.session_id is None:
            return total
        if previous is None:
            return None
        delta = Usage(
            _subtract(total.cached_input_tokens, previous.cached_input_tokens),
            _subtract(total.uncached_input_tokens, previous.uncached_input_tokens),
            _subtract(total.output_tokens, previous.output_tokens),
        )
        return delta if delta != Usage() else None

    def _result(
        self, request: RunRequest, completed: subprocess.CompletedProcess[str], started_at: float,
    ) -> RunResult:
        rules = self._spec["usage_per_call"]
        records = _objects(completed.stdout, rules["format"])
        session = None
        total = None
        # A finished CLI that printed nothing we can read did not do the work.
        failure = not records and completed.returncode == 0
        compactions = 0
        message = None
        ended: list[str] = []  # What the event that ended the run says.
        for record in records:
            event = record.get("type")
            item = record.get("item")
            if isinstance(item, dict) and event == "item.completed" and item.get("type") == "agent_message":
                text = item.get("text")
            elif event == "result" or rules["format"] == "json":
                text = record.get("result", record.get("response"))
            else:
                text = None
            if isinstance(text, str) and text.strip():
                message = _well_formed(text)
            if event == "context.compacted" or (
                event == "system" and record.get("subtype") == "compact_boundary"
            ) or (event == "item.completed" and isinstance(record.get("item"), dict)
                  and record["item"].get("type") == "context_compaction"):
                compactions += 1
            session_value = record.get(rules["session_key"])
            if isinstance(session_value, str) and session_value and (
                not rules.get("session_event") or event == rules["session_event"]
            ):
                session = session_value
            if (not rules.get("usage_event") or event == rules["usage_event"]) and isinstance(
                record.get("usage"), dict
            ):
                total = _usage(record["usage"], rules)
            status = record.get(rules.get("failure_field", ""))
            failed = event in rules.get("failure_events", []) or (
                status is not None and status != rules.get("success_value", False)
            )
            if failed:
                failure, ended = True, _said(record, rules["error_text_keys"]) or ended
            elif status is not None or (event is not None and event == rules.get("success_event")):
                failure, ended = False, []
            elif isinstance(item, dict):
                ended = []  # The turn went on, so the error before this was only a retry.
        cumulative = bool(rules["cumulative"])
        usage = (
            None if cumulative else total
        ) if request.persistent_accounting else self._per_call_usage(request, session, total)
        rollout = self._rollout_records(request, session)
        quota = rate_windows(records) or rate_windows(rollout)
        error = explanation = None
        if failure or completed.returncode:
            error, explanation = self._failure(request, completed, ended, bool(records), quota)
        unknown = () if failure or completed.returncode or total is not None else (Capability.USAGE_PER_CALL,)
        observed_at = time()

        def parse_usage(raw: dict[str, Any]) -> Usage | None:
            return _usage(raw, rules)

        split = PhaseSplit()
        if request.read_only:
            split = PhaseSplit("exact")
        elif self.provider == "codex" and total is not None:
            split = codex_meter(records, rollout, parse_usage, started_at, observed_at)
        elif self.provider == "claude":
            split = claude_meter(records, parse_usage, observed_at)
        if error is not None and split.first_edit_at is None and not request.read_only:
            split = PhaseSplit()
        result = RunResult(
            exit_code=completed.returncode or int(failure),
            stdout=completed.stdout, stderr=completed.stderr, usage=usage, error=error,
            session_id=session,
            resumed=error is None and not request.fork and session is not None
            and session == request.session_id,
            forked=error is None and request.fork and session is not None
            and session != request.session_id,
            model=request.model, cli_version=self._cli_version,
            usage_cumulative=total if cumulative else None,
            compactions=compactions, quota=quota, unknown_capabilities=unknown,
            message=message, failure=explanation,
            phase_split=split,
        )
        measured = total if cumulative and request.session_id is None else usage
        return with_phase_usage(result, measured) if measured is not None else result

    def _rollout_records(self, request: RunRequest, session: str | None) -> list[dict[str, Any]]:
        spec = self._spec.get("quota_snapshot")
        if not isinstance(spec, dict) or spec.get("source") != "rollout_token_count":
            return []
        if not session or not re.fullmatch(r"[a-fA-F0-9-]{36}", session):
            return []
        config = request.config_dir or Path(os.environ.get(self._spec["config_dir"]["env"], Path.home() / ".codex"))
        for path in (config / "sessions").rglob(f"*{session}.jsonl"):
            if path.is_symlink() or not path.resolve().is_relative_to(config.resolve()):
                continue
            try:
                with path.open("rb") as stream:
                    size = stream.seek(0, os.SEEK_END)
                    stream.seek(max(0, size - 262144))
                    raw = stream.read().decode("utf-8", errors="replace")
            except OSError:
                continue
            return _objects(raw, "jsonl")
        return []

    def _failure(
        self, request: RunRequest, completed: subprocess.CompletedProcess[str], ended: list[str],
        readable: bool, quota: Sequence[Quota],
    ) -> tuple[RunError, str]:
        """Why a run failed. Only what ended it counts, not a problem that it got over before."""
        if completed.returncode == _process.TIMED_OUT:
            return RunError.TIMEOUT, f"超過時間上限（{request.timeout_seconds:g} 秒），所以停止了。"
        if completed.returncode == _process.STOPPED:
            return RunError.OTHER, "執行中途被停止了。"
        # An MCP server writes to standard error as well, so this is only the second choice.
        texts = ended or [completed.stderr if readable else f"{completed.stdout}\n{completed.stderr}"]
        error = self._classify("\n".join(texts))
        now = time()
        if error is RunError.OTHER and any(
            window.used_up and (window.resets_at is None or window.resets_at > now)
            and ("-" not in window.bucket or window.bucket.partition("-")[0] in (request.model or ""))
            for window in quota
        ):
            error = RunError.QUOTA
        return error, _explanation(texts[0]) or f"{self.provider} 沒有說明原因（結束代碼 {completed.returncode}）。"

    def _classify(self, text: str) -> RunError:
        for category, patterns in self._spec["error_signatures"].items():
            if any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns):
                return RunError(category)
        return RunError.OTHER

    def run_headless(
        self, request: RunRequest, *, instructions: str = "",
        tools: Mapping[str, Sequence[str]] | None = None,
    ) -> RunResult:
        instructions = instructions or request.instructions
        try:
            env = self._headless_env(request)
            argv, prompt = self._headless_command(request, instructions, tools)
            for part in filter(None, request.shortenable):
                if not (excess := _process.excess_length(_process.program(argv, env))):
                    break
                request = replace(request, prompt=_shorten(request.prompt, part, excess))
                argv, prompt = self._headless_command(request, instructions, tools)
            if excess := _process.excess_length(_process.program(argv, env)):
                return RunResult(
                    exit_code=1, error=RunError.TOO_LONG, model=request.model,
                    cli_version=self._cli_version,
                    stderr=f"要交給 {self.provider} 的內容比命令列上限多了約 {excess} 個字元，所以沒有執行。"
                    "請縮短內容，或改用 codex、claude。",
                )
            started_at = time()
            options: _CaptureOptions = {}
            if request.cancelled:
                options["cancelled"] = request.cancelled
            text = None
            if (stream := self._spec.get("headless_text_stream")) and request.on_text:
                text = _TextStream(stream["event"], request.on_text)

                def on_line(line: str, feed: Callable[[dict[str, Any]], None] = text.feed) -> None:
                    for record in _objects(line, "jsonl"):
                        feed(record)

                options["on_stdout"] = on_line
            completed = _process.capture(
                argv, request.cwd.resolve(), env, request.timeout_seconds, stdin=prompt, **options,
            )
            if text:
                text.close()
        except (OSError, ValueError) as error:
            return RunResult(
                exit_code=1, stderr=str(error), error=RunError.OTHER, model=request.model,
                cli_version=self._cli_version, failure=_explanation(str(error)),
            )
        return self._result(request, completed, started_at)

    def resume(
        self, request: RunRequest, session_id: str, *, instructions: str = "",
        tools: Mapping[str, Sequence[str]] | None = None,
    ) -> RunResult:
        if not session_id:
            raise ValueError("Resume requires a session ID")
        return self.run_headless(
            replace(request, session_id=session_id, fork=False),
            instructions=instructions, tools=tools,
        )

    def launch_interactive(
        self, workdir: Path, instructions: str, mcp_cmd: tuple[str, ...],
        *, config_dir: Path | None = None, tools: Mapping[str, Sequence[str]] | None = None,
    ) -> int:
        cwd = workdir.resolve()
        argv = list(self._spec["interactive"]["cmd"])
        argv += self._common_args(cwd, instructions, mcp_cmd, tools, scoped=True)
        instruction_file = None
        content = "\n\n".join(filter(None, (instructions, OUTBOX_INSTRUCTIONS)))
        try:
            if name := self._spec["system_instructions"].get("interactive_file"):
                candidate = cwd / name
                try:
                    with candidate.open("x", encoding="utf-8") as stream:
                        instruction_file = candidate
                        stream.write(content)
                except FileExistsError:
                    print(content, flush=True)
            env = self._env(config_dir)
            return subprocess.run(_process.program(argv, env), cwd=cwd, env=env, check=False).returncode
        except OSError:
            return 127
        finally:
            if instruction_file is not None:
                try:
                    if instruction_file.read_text(encoding="utf-8") == content:
                        instruction_file.unlink()
                except (OSError, UnicodeError):
                    pass
