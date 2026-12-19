"""Provider-neutral Headless Runner interface and capability names."""

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol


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


class RunError(StrEnum):
    AUTH = "auth"
    QUOTA = "quota"
    SESSION_BUSY = "session_busy"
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


@dataclass(frozen=True)
class Usage:
    cached_input_tokens: int | None = None
    uncached_input_tokens: int | None = None
    output_tokens: int | None = None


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


class Adapter(Protocol):
    """Capabilities describe which optional request and result fields are supported."""

    @property
    def provider(self) -> str: ...

    @property
    def capabilities(self) -> frozenset[Capability]: ...

    def run_headless(self, request: RunRequest) -> RunResult: ...
