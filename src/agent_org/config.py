"""Load Runner and target-project definitions."""

import os
import re
import tempfile
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from time import time_ns
from typing import cast

import yaml

from agent_org.settings import SettingsStore, data_dir

PROJECT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")


_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_yaml_cache: dict[str, tuple[tuple[int, int], object]] = {}


def read_yaml(path: Path) -> object:
    """Parse a file, or return a copy of the last result while the file is unchanged."""
    key = os.path.abspath(path)
    info = path.stat()
    stamp = (info.st_mtime_ns, info.st_size)
    cached = _yaml_cache.get(key)
    if cached is not None and cached[0] == stamp:
        return deepcopy(cached[1])
    value: object = yaml.load(path.read_text(encoding="utf-8"), Loader=_LOADER)
    # A second write within one clock tick would keep the same stamp, so wait for the file to settle.
    if time_ns() - info.st_mtime_ns > 1_000_000_000:
        if len(_yaml_cache) >= 256:
            _yaml_cache.clear()
        _yaml_cache[key] = (stamp, deepcopy(value))
    return value


def _mapping(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError(f"{label} must be a mapping with string keys")
    return cast(dict[str, object], value)


def _text(values: dict[str, object], field: str) -> str:
    value = values.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _integer(
    values: dict[str, object],
    field: str,
    *,
    minimum: int = 1,
    default: int | None = None,
) -> int:
    value = values.get(field, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{field} must be an integer >= {minimum}")
    return value


def _resolve(path: Path, value: str) -> Path:
    return (path.resolve().parent / Path(value).expanduser()).resolve()


@dataclass(frozen=True)
class Project:
    id: str
    repo: Path
    default_branch: str
    test: str
    lint: str
    auto_merge: bool = True
    keep_merged_branch: bool = False
    keep_merged_worktree: bool = False
    setup: str = ""


def projects_file(root: Path, config_path: Path) -> Path:
    beside_config = config_path.resolve().with_name("projects.yaml")
    return beside_config if beside_config.is_file() else root / "runner" / "projects.yaml"


def _project_command(values: dict[str, object], key: str) -> str:
    value = values.get(key, "")
    if not isinstance(value, str) or "\0" in value:
        raise ValueError(f"{key} must be a command string")
    return value.strip()


def _parse_project(entry: object, base: Path) -> Project:
    fields = _mapping(entry, "project")
    auto_merge = fields.get("auto_merge", True)
    keep_branch = fields.get("keep_merged_branch", False)
    keep_worktree = fields.get("keep_merged_worktree", False)
    if (
        not isinstance(auto_merge, bool)
        or not isinstance(keep_branch, bool)
        or not isinstance(keep_worktree, bool)
    ):
        raise TypeError("Merge configuration flags must be booleans")
    project = Project(
        id=_text(fields, "id"),
        repo=_resolve(base, _text(fields, "repo")),
        default_branch=_text(fields, "default_branch"),
        test=_project_command(fields, "test"),
        lint=_project_command(fields, "lint"),
        setup=_project_command(fields, "setup"),
        auto_merge=auto_merge,
        keep_merged_branch=keep_branch,
        keep_merged_worktree=keep_worktree,
    )
    if not PROJECT_ID.fullmatch(project.id):
        raise ValueError("Invalid project id")
    return project


def load_projects(path: Path = Path("runner/projects.yaml")) -> dict[str, Project]:
    value = read_yaml(path)
    if value is None:  # An empty file registers nothing.
        return {}
    data = _mapping(value, str(path))
    entries = data.get("projects")
    if not isinstance(entries, list):
        raise TypeError("projects must be a list")
    projects: dict[str, Project] = {}
    for entry in entries:
        project = _parse_project(entry, path)
        if project.id in projects:
            raise ValueError(f"Duplicate project id: {project.id}")
        projects[project.id] = project
    return projects


def load_effective_projects(
    root: Path,
    config_path: Path,
    *,
    projects_path: Path | None = None,
) -> dict[str, Project]:
    """Load projects from projects.yaml (if present) merged with settings.db."""
    path = projects_path or projects_file(root, config_path)
    projects = load_projects(path) if path.is_file() else {}
    store = SettingsStore.for_config(config_path)
    for row in store.project_rows():
        project = _parse_project(row, store.path)
        projects[project.id] = project
    return projects


@dataclass(frozen=True)
class Limits:
    tokens_per_card: int
    tokens_per_day: int
    max_concurrency: int
    max_retries: int = 3
    check_timeout_seconds: int = 600


@dataclass(frozen=True)
class RunnerConfig:
    runtime_root: Path
    limits: Limits
    quota_low_at: float = 0.2
    review_enabled: bool = False
    lane_reuse: bool = False
    fork_on_split: bool = False

    @property
    def board_path(self) -> Path:
        return self.runtime_root / "board.db"


def _temp_roots() -> set[Path]:
    roots = {Path(tempfile.gettempdir()).resolve()}
    for name in ("TMPDIR", "TEMP", "TMP"):
        if value := os.environ.get(name):
            roots.add(Path(value).resolve())
    if os.name == "nt":
        for name in ("SystemRoot", "LOCALAPPDATA"):
            if value := os.environ.get(name):
                roots.add((Path(value) / "Temp").resolve())
    else:
        roots.update(
            Path(value).resolve() for value in ("/tmp", "/var/tmp", "/usr/tmp")
        )
    return roots


_DEFAULT_CONFIG: dict[str, object] = {
    "quota_low_at": 0.2,
    "verification": {"review": "off"},
    "sessions": {"lane_reuse": False, "fork_on_split": False},
    "limits": {
        "tokens_per_card": 200_000,
        "tokens_per_day": 1_000_000,
        "max_retries": 3,
        "max_concurrency": 2,
        "check_timeout_seconds": 600,
    },
}


def load_max_concurrency(path: Path) -> int:
    override = SettingsStore.for_config(path).get_setting("max_concurrency")
    if override is not None:
        return _integer({"max_concurrency": override}, "max_concurrency")
    if not path.is_file() and data_dir() is not None:
        return 2
    data = _mapping(read_yaml(path), str(path))
    return _integer(_mapping(data.get("limits"), "limits"), "max_concurrency")


def load_config(path: Path = Path("runner/config.yaml")) -> RunnerConfig:
    base_dir = data_dir()
    if path.is_file():
        data = _mapping(read_yaml(path), str(path))
    elif base_dir is not None:
        data = dict(_DEFAULT_CONFIG)
    else:
        data = _mapping(read_yaml(path), str(path))
    store = SettingsStore.for_config(path)
    saved_runtime = store.get_setting("runtime_root")
    if saved_runtime is not None:
        if not isinstance(saved_runtime, str) or not saved_runtime.strip():
            raise ValueError("runtime_root must be a non-empty string")
        runtime_root = _resolve(path, saved_runtime)
    elif base_dir is not None:
        runtime_root = (base_dir / "runtime").resolve()
    else:
        runtime_root = _resolve(path, _text(data, "runtime_root"))
    if any(runtime_root.is_relative_to(temp) for temp in _temp_roots()):
        raise ValueError(
            "runtime_root must be outside the system temporary directories"
        )
    config_dir = path.resolve().parent
    if config_dir.name == "runner" and runtime_root.is_relative_to(config_dir.parent):
        raise ValueError("runtime_root must be outside the org repo")
    fields = dict(_mapping(data.get("limits"), "limits"))
    saved_concurrency = store.get_setting("max_concurrency")
    if saved_concurrency is not None:
        fields["max_concurrency"] = saved_concurrency
    low = data.get("quota_low_at", 0.2)
    if isinstance(low, bool) or not isinstance(low, (float, int)) or not 0 <= low <= 1:
        raise ValueError("quota_low_at must be a fraction between 0 and 1")
    verification = _mapping(data.get("verification", {}), "verification")
    review = verification.get("review", "off")
    # YAML 1.1 loaders also accept unquoted on/off as booleans.
    if review not in ("on", "off") and not isinstance(review, bool):
        raise ValueError("verification.review must be on or off")
    sessions = _mapping(data.get("sessions", {}), "sessions")
    lane_reuse = sessions.get("lane_reuse", False)
    fork_on_split = sessions.get("fork_on_split", False)
    if not isinstance(lane_reuse, bool) or not isinstance(fork_on_split, bool):
        raise TypeError(
            "sessions.lane_reuse and sessions.fork_on_split must be booleans"
        )
    return RunnerConfig(
        runtime_root=runtime_root,
        limits=Limits(
            tokens_per_card=_integer(fields, "tokens_per_card"),
            tokens_per_day=_integer(fields, "tokens_per_day"),
            max_concurrency=_integer(fields, "max_concurrency"),
            max_retries=_integer(fields, "max_retries", minimum=0, default=3),
            check_timeout_seconds=_integer(fields, "check_timeout_seconds", default=600),
        ),
        quota_low_at=float(low),
        review_enabled=review is True or review == "on",
        lane_reuse=lane_reuse,
        fork_on_split=fork_on_split,
    )
