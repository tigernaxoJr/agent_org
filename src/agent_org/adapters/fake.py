"""Deterministic adapter for replaying recorded headless results."""

import json
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from threading import Lock
from typing import Self

from agent_org.adapters.base import Capability, RunError, RunRequest, RunResult, Usage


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
            if entry.get("usage") is not None:
                entry["usage"] = Usage(**entry["usage"])
            if entry.get("error") is not None:
                entry["error"] = RunError(entry["error"])
            recordings.append(RunResult(**entry))
        return cls(recordings)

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
        self, workdir: Path, instructions: str, mcp_cmd: tuple[str, ...]
    ) -> int:
        with self._lock:
            self.interactive_calls.append((workdir, instructions, mcp_cmd))
            return self._recordings.popleft().exit_code if self._recordings else 0
