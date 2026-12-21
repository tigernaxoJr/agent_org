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
from agent_org.adapters.outbox import OUTBOX_INSTRUCTIONS
from agent_org.config import read_yaml

_CAPABILITY_ALIASES = {
    "write_scope": Capability.WORKSPACE_WRITE_SANDBOX,
    "mcp_inline": Capability.MCP_STDIO,
}


class _CaptureOptions(TypedDict, total=False):
    cancelled: Callable[[], bool]
    on_stdout: Callable[[str], None]


def _assistant_text(record: dict[str, Any], kind: str) -> str | None:
    if kind == "agent_message" and record.get("type") == "item.completed":
        item = record.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message":
            text = item.get("text")
            return text if isinstance(text, str) else None
    if kind == "text_delta" and record.get("type") == "stream_event":
        event = record.get("event")
        if isinstance(event, dict) and event.get("type") == "content_block_delta":
            delta = event.get("delta")
            if isinstance(delta, dict) and delta.get("type") == "text_delta":
                text = delta.get("text")
                return text if isinstance(text, str) else None
    return None


def _objects(text: str, output_format: str) -> list[dict[str, Any]]:
    records = []
    if output_format in {"json", "jsonl_or_json"}:
        try:
            obj = json.loads(text)
        except ValueError:
            pass
        else:
            return [obj] if isinstance(obj, dict) else []
    if output_format != "json":
        for line in text.splitlines():
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                records.append(obj)
    return records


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


def parse_model_list(text: str, spec: Mapping[str, Any]) -> tuple[ModelOption, ...]:
    """Parse ``list_models`` output: ``tsv`` (name, label per line) or ``json``."""
    options: dict[str, ModelOption] = {}
    if spec.get("format") == "json":
        try:
            data = json.loads(text)
        except ValueError:
            return ()
        fields = spec.get("fields", {})
        hidden = spec.get("hidden", {})
        items = _pick(data, spec["items"]) if spec.get("items") else data
        for item in items if isinstance(items, list) else []:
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
                efforts = tuple(
                    value for entry in raw if isinstance(entry, dict)
                    and isinstance(value := entry.get(key), str) and _MODEL_TOKEN.fullmatch(value)
                ) if isinstance(raw, list) else ()
            default = _pick(item, fields["default_effort"]) if "default_effort" in fields else None
            options.setdefault(name, ModelOption(
                name, label if isinstance(label, str) else None, efforts,
                default if isinstance(default, str) and default in efforts else None,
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
        known = {member.value: member for member in Capability} | _CAPABILITY_ALIASES
        return frozenset(
            known[name] for name, description in self._spec.items()
            if description and name in known and (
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
        env = os.environ.copy()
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
        return subprocess.run(self._spec["login"]["cmd"], env=self._env(config_dir), check=False).returncode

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
        """Check the installed CLI's non-billing headless syntax after an upgrade."""
        command = self._spec["run_headless"]["cmd"]
        prefix = command[:2] if len(command) > 1 and not command[1].startswith("-") else command[:1]
        try:
            completed = _process.capture([*prefix, "--help"], Path.cwd(), self._env(None), 15)
        except OSError:
            return set()
        if completed.returncode != 0:
            return set()
        flags = set(re.findall(r"(?<![\w-])--?[a-zA-Z][\w-]*", completed.stdout))
        required = {part for part in command if part.startswith("-")}
        if not required <= flags:
            return set()
        passed = {Capability.RUN_HEADLESS}
        cwd = self._spec["set_cwd"]
        if cwd is True or (isinstance(cwd, dict) and cwd["args"][0] in flags):
            passed.add(Capability.SET_CWD)
        # Help confirms syntax. Session, usage and write/MCP behavior require live validation.
        if self.auth_status() is not None:
            passed.add(Capability.AUTH_STATUS)
        if self.quota_snapshot():
            passed.add(Capability.QUOTA_SNAPSHOT)
        return passed

    def _tool_args(self, tools: Mapping[str, Sequence[str]] | None, scoped: bool) -> list[str]:
        spec = self._spec["tool_allowlist"]
        if not spec:
            return []
        allow = set(tools.get("allow", ())) if tools is not None else set()
        deny = set(tools.get("deny", ())) if tools is not None else set()
        if spec["strategy"] == "shell_toggle":
            # The CLI can remove shell altogether, but has no command-level allowlist.
            # Under a write scope the sandbox bounds the shell, so denying a destructive
            # variant does not need to remove it. Without a scope, any deny removes it.
            keep = (allow - deny) & set(spec["shell_roles"]) and (scoped or not deny)
            return [] if keep else list(spec["disable_shell"])
        role_tools = spec["role_tools"]
        selected = set(spec["default"]) if tools is None else {
            native for role_tool in allow for native in role_tools.get(role_tool, ())
        }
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
        tools: Mapping[str, Sequence[str]] | None, scoped: bool,
    ) -> list[str]:
        args = self._args("set_cwd", cwd=cwd)
        args += self._args("write_scope")
        args += self._args("isolate_user_config")
        args += self._tool_args(tools, scoped)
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
    ) -> list[str]:
        cwd = request.cwd.resolve()
        root = request.writable_root
        scoped = root is not None
        if root is not None and root.resolve() != cwd:
            raise ValueError("The requested writable root must be the working directory")
        if scoped and not self._spec["write_scope"]:
            raise ValueError(f"{self.provider} cannot enforce a workspace write scope")
        if request.fork and (not request.session_id or not self._spec.get("fork")):
            raise ValueError(f"{self.provider} requires a session and fork support to fork")
        if request.session_id and request.session_id.startswith("-"):
            raise ValueError("Invalid session ID")
        headless = self._spec["run_headless"]
        argv = list(headless["cmd"]) + list(headless.get("extra", []))
        argv += self._common_args(cwd, instructions, request.mcp_cmd, tools, scoped)
        if request.model:
            argv += self._args("model", model=request.model)
        if request.effort:
            argv += self._args("effort", effort=request.effort)
        if request.read_only:
            if not self._spec.get("read_only"):
                raise ValueError(f"{self.provider} has no read-only mode")
            argv += self._args("read_only")
        if request.auto_compact_tokens:
            argv += self._args("auto_compact_threshold", tokens=request.auto_compact_tokens)
        if request.session_id:
            mode = "fork" if request.fork else "resume"
            argv += self._args(mode, session_id=request.session_id)
        prefix = []
        if instructions and self._spec["system_instructions"].get("strategy") == "first_message":
            prefix.append(instructions)
        if request.allow_outbox and not self._spec["mcp_inline"]:
            prefix.append(OUTBOX_INSTRUCTIONS.rstrip())
        prompt = "\n\n".join([*prefix, request.prompt])
        return argv + self._args("prompt", prompt=prompt)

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
        failure = False
        compactions = 0
        message = None
        errors = [completed.stderr]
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
                message = text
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
                failure = True
                if keys := rules.get("error_text_keys"):
                    errors.extend(str(record[key]) for key in keys if key in record)
                else:
                    errors.append(json.dumps(record))
        error = None
        if failure or completed.returncode:
            if not records:
                errors.append(completed.stdout)
            error = self._classify("\n".join(errors))
        cumulative = bool(rules["cumulative"])
        usage = (
            None if cumulative else total
        ) if request.persistent_accounting else self._per_call_usage(request, session, total)
        rollout = self._rollout_records(request, session)
        quota = rate_windows(records) or rate_windows(rollout)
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
            message=message,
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

    def _classify(self, text: str) -> RunError:
        for category, patterns in self._spec["error_signatures"].items():
            if any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns):
                return RunError(category)
        return RunError.OTHER

    def run_headless(
        self, request: RunRequest, *, instructions: str = "",
        tools: Mapping[str, Sequence[str]] | None = None,
    ) -> RunResult:
        try:
            argv = self._headless_command(request, instructions or request.instructions, tools)
            started_at = time()
            options: _CaptureOptions = {}
            if request.cancelled:
                options["cancelled"] = request.cancelled
            stream = self._spec.get("headless_text_stream")
            if stream and (emit := request.on_text):
                position = len(self._spec["run_headless"]["cmd"])
                argv[position:position] = stream.get("args", [])

                def on_line(line: str) -> None:
                    for record in _objects(line, "jsonl"):
                        if text := _assistant_text(record, stream["event"]):
                            emit(text)

                options["on_stdout"] = on_line
            completed = _process.capture(
                argv, request.cwd.resolve(), self._headless_env(request),
                request.timeout_seconds,
                **options,
            )
        except (OSError, ValueError) as error:
            return RunResult(
                exit_code=1, stderr=str(error), error=RunError.OTHER, model=request.model,
                cli_version=self._cli_version,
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
            return subprocess.run(argv, cwd=cwd, env=self._env(config_dir), check=False).returncode
        except OSError:
            return 127
        finally:
            if instruction_file is not None:
                try:
                    if instruction_file.read_text(encoding="utf-8") == content:
                        instruction_file.unlink()
                except (OSError, UnicodeError):
                    pass
