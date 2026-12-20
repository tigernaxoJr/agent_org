"""Deterministic adapter for replaying recorded headless results."""

import json
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from threading import Lock
from typing import Self

from agent_org.adapters.base import (
    Capability,
    Quota,
    RunError,
    RunRequest,
    RunResult,
    Usage,
)


class FakeAdapter:
    provider = "fake"
    capabilities = frozenset(
        {
            Capability.RUN_HEADLESS,
            Capability.SET_CWD,
            Capability.USAGE_PER_CALL,
            Capability.ERROR_SIGNATURES,
            Capability.MCP_STDIO,
            Capability.WORKSPACE_WRITE_SANDBOX,
        }
    )

    def __init__(self, recordings: Iterable[RunResult]) -> None:
        self._recordings = deque(recordings)
        self._requests: list[RunRequest] = []
        self.interactive_calls: list[tuple[Path, str, tuple[str, ...]]] = []
        self._lock = Lock()

    @classmethod
    def from_json(cls, path: Path) -> Self:
        """Load a JSON array of normalized RunResult recordings in call order."""
        entries = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(entries, list):
            raise TypeError("Fake adapter recordings must be a JSON array")
        recordings = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise TypeError("Each recording must be a JSON object")
            for field in (
                "usage",
                "usage_cumulative",
                "exploration_usage",
                "modification_usage",
            ):
                if entry.get(field) is not None:
                    entry[field] = Usage(**entry[field])
            if "quota" in entry:
                entry["quota"] = tuple(Quota(**value) for value in entry["quota"])
            if "retrieval" in entry:
                entry["retrieval"] = tuple(entry["retrieval"])
            if "unknown_capabilities" in entry:
                entry["unknown_capabilities"] = tuple(
                    Capability(value) for value in entry["unknown_capabilities"]
                )
            if entry.get("error") is not None:
                entry["error"] = RunError(entry["error"])
            recordings.append(RunResult(**entry))
        return cls(recordings)

    def version(self, *, config_dir: Path | None = None) -> str | None:
        return "fake 1"

    def auth_status(self, *, config_dir: Path | None = None) -> bool | None:
        return True

    def quota_snapshot(self, *, config_dir: Path | None = None) -> tuple[Quota, ...]:
        return ()

    def login(self, *, config_dir: Path | None = None) -> int:
        return 0

    def sandbox_cleanup(
        self, parent: Path, directory: str, *, config_dir: Path | None = None
    ) -> None:
        raise NotImplementedError("Fake adapter has no sandbox")

    @property
    def requests(self) -> tuple[RunRequest, ...]:
        with self._lock:
            return tuple(self._requests)

    def run_headless(
        self, request: RunRequest, *, tools: Mapping[str, Sequence[str]] | None = None
    ) -> RunResult:
        with self._lock:
            if not self._recordings:
                raise RuntimeError("Fake adapter has no recordings left")
            self._requests.append(request)
            return self._recordings.popleft()

    def launch_interactive(
        self,
        workdir: Path,
        instructions: str,
        mcp_cmd: tuple[str, ...],
        *,
        config_dir: Path | None = None,
        tools: Mapping[str, Sequence[str]] | None = None,
    ) -> int:
        with self._lock:
            self.interactive_calls.append((workdir, instructions, mcp_cmd))
            return self._recordings.popleft().exit_code if self._recordings else 0
