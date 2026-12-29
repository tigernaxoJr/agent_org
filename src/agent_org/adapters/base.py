"""Provider-neutral Headless Runner interface and capability names."""

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol


class Capability(StrEnum):
    RUN_HEADLESS = "run_headless"
    SET_CWD = "set_cwd"
    RESUME = "resume"
    FORK = "fork"
    CONCURRENT_WRITER_GUARD = "concurrent_writer_guard"
    AUTO_COMPACT_THRESHOLD = "auto_compact_threshold"
    USAGE_PER_CALL = "usage_per_call"
    QUOTA_SNAPSHOT = "quota_snapshot"
    AUTH_STATUS = "auth_status"
    LOGIN = "login"
    CONFIG_DIR = "config_dir"
    LIST_MODELS = "list_models"
    SYSTEM_INSTRUCTIONS = "system_instructions"
    ERROR_SIGNATURES = "error_signatures"
    MCP_STDIO = "mcp_stdio"
    WORKSPACE_WRITE_SANDBOX = "workspace_write_sandbox"
    SANDBOX_CLEANUP = "sandbox_cleanup"
    HEADLESS_TEXT_STREAM = "headless_text_stream"
    READ_ONLY = "read_only"


class RunError(StrEnum):
    AUTH = "auth"
    QUOTA = "quota"
    SESSION_BUSY = "session_busy"
    BOARD_UNAVAILABLE = "board_unavailable"
    TOO_LONG = "too_long"
    TIMEOUT = "timeout"
    OTHER = "other"


@dataclass(frozen=True)
class RunRequest:
    prompt: str
    cwd: Path
    timeout_seconds: float
    model: str | None = None
    config_dir: Path | None = None
    session_id: str | None = None
    fork: bool = False
    auto_compact_tokens: int | None = None
    mcp_cmd: tuple[str, ...] = ()
    writable_root: Path | None = None
    token_budget: int | None = None
    effort: str | None = None
    instructions: str = ""
    persistent_accounting: bool = False
    read_only: bool = False
    # A task that only reports can use a scoped checkout to write delivery files.
    report_artifacts: bool = False
    git_safe_dirs: tuple[Path, ...] = ()
    # More directories to read, for a CLI that is otherwise limited to its working directory.
    read_dirs: tuple[Path, ...] = ()
    allow_outbox: bool = True
    on_text: Callable[[str], None] | None = None
    cancelled: Callable[[], bool] | None = None
    # Parts of the prompt to cut, in this order, for a CLI that only takes it as an argument.
    shortenable: tuple[str, ...] = ()


@dataclass(frozen=True)
class Usage:
    cached_input_tokens: int | None = None
    uncached_input_tokens: int | None = None
    output_tokens: int | None = None


type PhaseSplitMethod = Literal["exact", "estimated", "unavailable"]


@dataclass(frozen=True)
class PhaseSplit:
    """Edit boundary and evidence available before session accounting."""

    method: PhaseSplitMethod = "unavailable"
    first_edit_at: float | None = None
    before: Usage | None = None
    fraction_before: float = 1.0


@dataclass(frozen=True)
class Quota:
    bucket: str
    remaining: float | None = None  # fraction in [0, 1]
    resets_at: float | None = None  # UTC Unix seconds
    exhausted: bool = False

    def __post_init__(self) -> None:
        # A CLI may report more than all of a window as used, and a damaged number says nothing.
        if self.remaining is not None:
            value = min(1.0, max(0.0, self.remaining)) if math.isfinite(self.remaining) else None
            object.__setattr__(self, "remaining", value)

    @property
    def used_up(self) -> bool:
        return self.exhausted or self.remaining == 0


@dataclass(frozen=True)
class ModelOption:
    """A model the CLI reports as selectable, with the efforts it accepts when known.

    resolved is the full name that the CLI reports after a run when name is an alias.
    """

    name: str
    label: str | None = None
    efforts: tuple[str, ...] = ()
    default_effort: str | None = None
    resolved: str | None = None


@dataclass(frozen=True)
class RunResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    usage: Usage | None = None
    error: RunError | None = None
    session_id: str | None = None
    resumed: bool = False
    forked: bool = False
    model: str | None = None
    profile: str | None = None
    cli_version: str | None = None
    usage_cumulative: Usage | None = None
    exploration_usage: Usage | None = None
    modification_usage: Usage | None = None
    compactions: int = 0
    quota: tuple[Quota, ...] = ()
    unknown_capabilities: tuple[Capability, ...] = ()
    retrieval: tuple[dict[str, Any], ...] = ()
    message: str | None = None
    # Why a failed run ended, for a person: what the CLI said, shortened and without secrets.
    failure: str | None = None
    phase_split: PhaseSplit = PhaseSplit()


class Adapter(Protocol):
    """Run with the requested write scope and connect the trusted MCP command.

    A headless implementation must close stdin and enforce timeout for the CLI
    and its children. The MCP argv is a trusted server launch, separate from
    model tools. Workspace sandbox support covers files and scoped Git commits.
    """

    @property
    def provider(self) -> str: ...

    @property
    def capabilities(self) -> frozenset[Capability]: ...

    def version(self, *, config_dir: Path | None = None) -> str | None: ...
    def auth_status(self, *, config_dir: Path | None = None) -> bool | None: ...
    def quota_snapshot(
        self, *, config_dir: Path | None = None
    ) -> tuple[Quota, ...]: ...
    def login(self, *, config_dir: Path | None = None) -> int: ...

    def sandbox_cleanup(
        self, parent: Path, directory: str, *, config_dir: Path | None = None
    ) -> None: ...

    def run_headless(
        self, request: RunRequest, *, tools: Mapping[str, Sequence[str]] | None = None
    ) -> RunResult: ...

    def launch_interactive(
        self,
        workdir: Path,
        instructions: str,
        mcp_cmd: tuple[str, ...],
        *,
        config_dir: Path | None = None,
        tools: Mapping[str, Sequence[str]] | None = None,
    ) -> int: ...
