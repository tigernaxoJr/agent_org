"""Read and register local Git projects without rewriting existing YAML."""

import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import yaml

from agent_org.config import PROJECT_ID, Project, load_projects, projects_file
from agent_org.roles_admin import append_audit, atomic_write
from agent_org.runner.worktree import card_lock, git
from agent_org.validation import validate_files


def public_project(project: Project) -> dict[str, Any]:
    def command(value: str) -> str | None:
        return value.replace(str(project.repo), "<repo>").replace(project.repo.as_posix(), "<repo>") or None

    return {
        "id": project.id,
        "default_branch": project.default_branch,
        "test": command(project.test),
        "lint": command(project.lint),
        "setup": command(project.setup),
        "auto_merge": project.auto_merge,
        "repo_exists": project.repo.is_dir(),
        "repo_display": project.repo.name,
    }


def _default_branch(repo: Path) -> str:
    top = git(repo, "rev-parse", "--show-toplevel").stdout.strip()
    if not top or Path(top).resolve() != repo:
        raise ValueError("Choose the root of a Git working tree.")
    remote = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
    local = git(repo, "symbolic-ref", "--short", "HEAD", check=False)
    for branch in dict.fromkeys((
        remote.stdout.strip().removeprefix("origin/"), "main", "master", local.stdout.strip(),
    )):
        if branch and git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0:
            return branch
    raise ValueError("The Git repository needs a local default branch with a commit.")


def _append(original: str, entry: dict[str, Any]) -> str:
    document = yaml.compose(original)
    if not isinstance(document, yaml.MappingNode):
        raise TypeError("Project configuration must be a mapping.")
    node = next((value for key, value in document.value if key.value == "projects"), None)
    if not isinstance(node, yaml.SequenceNode):
        raise TypeError("Project configuration needs a projects list.")
    end = node.end_mark.index
    if node.flow_style:
        end -= 1  # insert before the closing bracket
        tail = original[node.value[-1].end_mark.index:end] if node.value else ""
        separator = ", " if node.value and not re.sub(r"#[^\r\n]*", "", tail).strip().endswith(",") else ""
        dumped = yaml.safe_dump(entry, sort_keys=False, default_flow_style=True, width=10**6).strip()
        return original[:end] + separator + dumped + original[end:]
    dumped = yaml.safe_dump([entry], sort_keys=False, allow_unicode=True)
    indent = " " * node.start_mark.column
    extra = "".join(indent + line for line in dumped.splitlines(keepends=True))
    prefix = original[:end]
    newline = "\r\n" if "\r\n" in original else "\n"
    return prefix + (newline if prefix and not prefix.endswith("\n") else "") + extra.replace("\n", newline) + original[end:]


def detect_commands(repo: Path) -> dict[str, str]:
    """Guess setup, test and lint commands from the project's own files.

    Test and lint run without a shell, so only commands that resolve to a real
    executable on every platform (uv) are guessed for them.
    """
    def read(name: str) -> str:
        try:
            return (repo / name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    pyproject = read("pyproject.toml")
    if (repo / "uv.lock").is_file() or re.search(r"^\[project\]", pyproject, re.MULTILINE):
        python = pyproject + read("uv.lock")
        detected = {"setup": "uv sync"}
        if re.search(r"\bpytest\b", python):
            detected["test"] = "uv run pytest"
        if re.search(r"\bruff\b", python) or any(
            (repo / name).is_file() for name in ("ruff.toml", ".ruff.toml")
        ):
            detected["lint"] = "uv run ruff check"
        return detected
    if (repo / "package.json").is_file():
        for lockfile, command in (
            ("pnpm-lock.yaml", "pnpm install --frozen-lockfile"),
            ("yarn.lock", "yarn install --frozen-lockfile"),
            ("package-lock.json", "npm ci"),
        ):
            if (repo / lockfile).is_file():
                return {"setup": command}
        return {"setup": "npm install"}
    return {}


def add_project(path: Path, root: Path, runtime: Path, body: dict[str, Any]) -> Project:
    project_id, repo = body.get("id"), body.get("repo")
    if not isinstance(project_id, str) or not PROJECT_ID.fullmatch(project_id):
        raise ValueError("Project id must contain lowercase letters, numbers or hyphens.")
    if not isinstance(repo, str) or "\0" in repo or not Path(repo).is_absolute():
        raise ValueError("Provide an absolute path to a local Git repository.")
    if set(body) - {"id", "repo", "test", "lint", "setup", "auto_merge"}:
        raise ValueError("Unknown project field.")
    target = Path(repo).resolve()
    if target.is_relative_to(runtime) or runtime.is_relative_to(target):
        raise ValueError("The project and runtime directories must be separate.")
    try:
        branch = _default_branch(target)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("Choose an accessible local Git working tree.") from error
    if path.is_file():
        with path.open(encoding="utf-8", newline="") as file:
            original = file.read()
        entries = load_projects(path)
    else:
        original, entries = "projects: []\n", {}
    if project_id in entries:
        raise FileExistsError("This project id already exists.")
    entry: dict[str, Any] = {
        "id": project_id, "repo": str(target), "default_branch": branch,
        "auto_merge": body.get("auto_merge", True),
    }
    # A blank field means "work it out"; the result is written to projects.yaml where
    # the user can see and change it.
    commands = {
        name: body[name] for name in ("setup", "test", "lint")
        if isinstance(body.get(name), str) and body[name].strip()
    }
    entry.update({**detect_commands(target), **commands})
    updated = _append(original, entry)
    handle, candidate = tempfile.mkstemp(prefix=f".{path.name}.check-", dir=path.parent)
    copy = Path(candidate)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="") as file:
            file.write(updated)
        if validate_files(root, [], projects_path=copy):
            raise ValueError("Project configuration did not pass validation.")
        validated = load_projects(copy)
        if {key: value for key, value in validated.items() if key != project_id} != entries:
            raise ValueError("The project configuration could not be updated safely.")
        atomic_write(path, updated)
        return validated[project_id]
    finally:
        copy.unlink(missing_ok=True)


class ProjectBusy(ValueError):
    pass


def register_project(
    root: Path, config_path: Path, runtime: Path, body: dict[str, Any], *, who: str,
) -> dict[str, Any]:
    """Register a project under the configuration lock and audit it as ``who``."""
    path = projects_file(root, config_path)
    with card_lock(runtime / "projects", "configuration") as locked:
        if not locked:
            raise ProjectBusy("Project configuration is being updated.")
        project = add_project(path, root, runtime, body)
    append_audit(runtime, who, "add_project", f"project:{project.id}")
    return public_project(project)
