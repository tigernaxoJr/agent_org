"""Read and register local Git projects into settings.db."""

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import yaml

from agent_org.board import Board
from agent_org.config import PROJECT_ID, Project, load_effective_projects
from agent_org.roles_admin import append_audit
from agent_org.runner.worktree import git
from agent_org.settings import SettingsStore

_GIT_URL = re.compile(r"^(?:https?://\S+|ssh://\S+|git@[a-zA-Z0-9._-]+:\S+)$")
_URL_CREDS = re.compile(r"(https?://|ssh://)[^/\s@]+@")
_CLONE_TIMEOUT_SECONDS = 180


def is_git_url(value: str) -> bool:
    return bool(
        value
        and not value.startswith("-")
        and "\0" not in value
        and "\n" not in value
        and "\r" not in value
        and _GIT_URL.fullmatch(value)
    )


def workspace_dir(runtime: Path) -> Path:
    raw = os.environ.get("ORG_WORKSPACE_DIR", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (runtime.resolve().parent / "workspace").resolve()


def _clone_repo(url: str, destination: Path) -> Path:
    if destination.exists():
        if (destination / ".git").is_dir():
            origin = git(destination, "remote", "get-url", "origin", check=False)
            if origin.returncode == 0 and origin.stdout.strip() == url:
                return destination.resolve()
        if not destination.is_dir() or any(destination.iterdir()):
            raise ValueError(f"工作區資料夾 {destination.name} 已存在，請換一個專案 ID 或改填本機路徑。")
    destination.parent.mkdir(parents=True, exist_ok=True)
    existed = destination.exists()
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        result = subprocess.run(
            ["git", "clone", "--", url, str(destination)],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_CLONE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        if not existed and destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        raise ValueError("git clone 逾時，請確認網路連線或儲存庫大小。") from error
    except OSError as error:
        if not existed and destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        raise ValueError("無法執行 git clone，請確認環境已安裝 Git。") from error
    if result.returncode != 0:
        if not existed and destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        raw_error = (result.stderr or result.stdout or "").strip()
        safe = _URL_CREDS.sub(r"\1[redacted]@", raw_error)
        first_line = next((line.strip() for line in safe.splitlines() if line.strip()), f"exit {result.returncode}")
        raise ValueError(f"git clone 失敗：{first_line[:300]}")
    return destination.resolve()


def pasted_path(value: str) -> str:
    """Drop the quotation marks that "Copy as path" puts around a Windows path."""
    return value.strip().strip('"')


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
        raise ValueError("請選擇 Git 工作目錄的根資料夾。")
    remote = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
    local = git(repo, "symbolic-ref", "--short", "HEAD", check=False)
    for branch in dict.fromkeys((
        remote.stdout.strip().removeprefix("origin/"), "main", "master", local.stdout.strip(),
    )):
        if branch and git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0:
            return branch
    raise ValueError("Git 儲存庫的本機預設分支須至少有一筆提交。")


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


def _command_field(body: dict[str, Any], name: str) -> str | None:
    if name not in body or body[name] is None:
        return None
    value = body[name]
    if not isinstance(value, str) or "\0" in value:
        raise ValueError(f"{name} 必須是指令字串。")
    return value.strip() or None


def add_project(config_path: Path, root: Path, runtime: Path, body: dict[str, Any]) -> Project:
    project_id, repo = body.get("id"), body.get("repo")
    if not isinstance(project_id, str) or not PROJECT_ID.fullmatch(project_id):
        raise ValueError("專案 ID 須使用小寫英文字母、數字或連字號。")
    repo = pasted_path(repo) if isinstance(repo, str) else ""
    remote = is_git_url(repo)
    if not remote and ("\0" in repo or not Path(repo).is_absolute()):
        raise ValueError("請輸入本機 Git 儲存庫的絕對路徑，或有效的 Git 儲存庫網址（https:// 或 ssh://）。")
    if set(body) - {"id", "repo", "test", "lint", "setup", "auto_merge"}:
        raise ValueError("專案表單含有未知欄位。")
    auto_merge = body.get("auto_merge", True)
    if not isinstance(auto_merge, bool):
        raise TypeError("auto_merge 必須是布林值。")
    try:
        entries = load_effective_projects(root, config_path)
    except (TypeError, ValueError, yaml.YAMLError) as error:
        raise ValueError("現有的 projects.yaml 內容不正確，請先修正它再登記專案。") from error
    if project_id in entries:
        raise FileExistsError("這個專案 ID 已被使用。")
    if remote:
        destination = (workspace_dir(runtime) / project_id).resolve()
        if destination.is_relative_to(runtime) or runtime.is_relative_to(destination):
            raise ValueError("專案與執行資料須放在不同的目錄，且彼此不能包含。")
        target = _clone_repo(repo, destination)
    else:
        target = Path(repo).resolve()
        if target.is_relative_to(runtime) or runtime.is_relative_to(target):
            raise ValueError("專案與執行資料須放在不同的目錄，且彼此不能包含。")
    try:
        branch = _default_branch(target)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("請選擇可存取的本機 Git 工作目錄。") from error
    detected = detect_commands(target)
    commands = {
        name: value if (value := _command_field(body, name)) is not None else detected.get(name, "")
        for name in ("setup", "test", "lint")
    }
    entry: dict[str, Any] = {
        "id": project_id,
        "repo": str(target),
        "default_branch": branch,
        "auto_merge": auto_merge,
        **commands,
    }
    SettingsStore.for_config(config_path).add_project(entry)
    return Project(
        id=project_id,
        repo=target,
        default_branch=branch,
        test=commands["test"],
        lint=commands["lint"],
        setup=commands["setup"],
        auto_merge=auto_merge,
    )


class ProjectBusy(ValueError):
    pass


def register_project(
    root: Path, config_path: Path, runtime: Path, body: dict[str, Any], *, who: str,
) -> dict[str, Any]:
    """Register a project in settings.db and audit it as ``who``."""
    project = add_project(config_path, root, runtime, body)
    append_audit(runtime, who, "add_project", f"project:{project.id}")
    return public_project(project)


def remove_project(
    root: Path,
    config_path: Path,
    runtime: Path,
    project_id: str,
    *,
    store: Board,
    who: str,
    delete_workspace: bool = False,
) -> dict[str, Any]:
    """Remove a project registered in settings.db and audit it as ``who``."""
    if not isinstance(project_id, str) or not PROJECT_ID.fullmatch(project_id):
        raise ValueError("專案 ID 格式不正確。")
    entries = load_effective_projects(root, config_path)
    project = entries.get(project_id)
    if project is None:
        raise KeyError("找不到這個專案。")
    for run in store.active_runs():
        card = store.get(run["card_id"])
        if card is not None and card.get("project") == project_id:
            raise ProjectBusy("這個專案目前有進行中的任務，請等任務完成後再刪除。")
    if not SettingsStore.for_config(config_path).remove_project(project_id):
        raise ProjectBusy("這個專案定義在 projects.yaml，請直接編輯該檔案移除。")
    if delete_workspace:
        managed = (workspace_dir(runtime) / project_id).resolve()
        if project.repo.resolve() == managed and managed.is_dir():
            shutil.rmtree(managed, ignore_errors=True)
    append_audit(runtime, who, "remove_project", f"project:{project_id}")
    return {"ok": True, "id": project_id}
