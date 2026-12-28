"""Read and register local Git projects into settings.db."""

import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit

import yaml

from agent_org.adapters._process import child_env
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
            raise ValueError(f"工作區資料夾 {destination.name} 已存在，請換一個專案代號或選擇本機資料夾。")
    destination.parent.mkdir(parents=True, exist_ok=True)
    existed = destination.exists()
    env = child_env(GIT_TERMINAL_PROMPT="0")
    try:
        result = subprocess.run(
            ["git", "clone", "--quiet", "--", url, str(destination)],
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
        raise ValueError("從遠端下載專案逾時，請確認網路連線或專案大小。") from error
    except OSError as error:
        if not existed and destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        raise ValueError("無法從遠端匯入專案。請聯絡管理員檢查版本控制工具。") from error
    if result.returncode != 0:
        if not existed and destination.exists():
            shutil.rmtree(destination, ignore_errors=True)
        raw_error = (result.stderr or result.stdout or "").strip()
        safe = _URL_CREDS.sub(r"\1[redacted]@", raw_error)
        first_line = next((line.strip() for line in safe.splitlines() if line.strip()), f"exit {result.returncode}")
        raise ValueError(f"無法從遠端匯入專案。請確認網址、網路連線和存取權限。\n{first_line[:300]}")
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
        raise ValueError("請選擇專案的根資料夾。")
    remote = git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", check=False)
    local = git(repo, "symbolic-ref", "--short", "HEAD", check=False)
    for branch in dict.fromkeys((
        remote.stdout.strip().removeprefix("origin/"), "main", "master", local.stdout.strip(),
    )):
        if branch and git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False).returncode == 0:
            return branch
    raise ValueError("專案須至少有一個已儲存的版本，才能匯入。")


def detect_commands(repo: Path) -> dict[str, str]:
    """Guess setup, test and lint commands from the project's own files.

    Test and lint run without a shell, so only commands that resolve to a real
    executable on every platform (uv) are guessed for them.
    """
    def read(name: str) -> str:
        try:
            return (repo / name).read_text(encoding="utf-8-sig", errors="replace")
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


@contextmanager
def _empty_project_folder(target: Path) -> Iterator[None]:
    collision = "工作區已有同名資料夾。請換一個專案代號，或從專案管理匯入。"
    if target.exists() or target.is_symlink():
        raise FileExistsError(collision)
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".agent-org-project-", dir=target.parent) as staging:
        stage = Path(staging)
        try:
            git(stage, "init", "--initial-branch=main")
            git(
                stage, "-c", "user.name=Agent Org", "-c", "user.email=runner@agent-org.invalid",
                "commit", "--no-gpg-sign", "--allow-empty", "-m", "Initialize project",
            )
        except subprocess.CalledProcessError as error:
            detail = "\n".join(output.strip() for output in (error.stdout, error.stderr) if output)
            raise ValueError(f"無法建立專案的第一筆版本紀錄。請處理 Git 回報的問題後再試。\n{detail}") from error
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError("無法啟用本機版本控制，請確認 Agent Org 能寫入工作區。") from error
        try:
            target.mkdir()
        except FileExistsError as error:
            raise FileExistsError(collision) from error
        metadata = stage / ".git"
        try:
            metadata.rename(target / ".git")
            yield
        except BaseException:
            if not metadata.exists():
                with suppress(OSError):
                    (target / ".git").rename(metadata)
            with suppress(OSError):
                target.rmdir()
            raise


def add_project(config_path: Path, root: Path, runtime: Path, body: dict[str, Any]) -> Project:
    project_id, repo = body.get("id"), body.get("repo")
    if not isinstance(project_id, str) or not PROJECT_ID.fullmatch(project_id):
        raise ValueError("專案代號須使用小寫英文字母、數字或連字號。")
    create_empty = body.get("create_empty", False)
    if not isinstance(create_empty, bool) or (create_empty and repo is not None):
        raise ValueError("請選擇建立空白專案或匯入現有專案。")
    repo = pasted_path(repo) if isinstance(repo, str) else ""
    remote = is_git_url(repo)
    if not create_empty and not remote and ("\0" in repo or not Path(repo).is_absolute()):
        raise ValueError("請輸入專案資料夾的絕對路徑，或有效的遠端網址。")
    if set(body) - {"id", "repo", "test", "lint", "setup", "auto_merge", "create_empty"}:
        raise ValueError("專案表單含有未知欄位。")
    auto_merge = body.get("auto_merge", True)
    if not isinstance(auto_merge, bool):
        raise TypeError("auto_merge 必須是布林值。")
    try:
        entries = load_effective_projects(root, config_path)
    except (TypeError, ValueError, yaml.YAMLError) as error:
        raise ValueError("現有的 projects.yaml 內容不正確，請先修正它再登記專案。") from error
    if project_id in entries:
        raise FileExistsError("這個專案代號已被使用。")
    supplied = {name: _command_field(body, name) for name in ("setup", "test", "lint")}
    target = workspace_dir(runtime) / project_id if create_empty or remote else Path(repo)
    resolved = target.resolve()
    if resolved.is_relative_to(runtime) or runtime.is_relative_to(resolved):
        raise ValueError("專案與執行資料須放在不同的目錄，且彼此不能包含。")
    if remote:
        target = _clone_repo(repo, resolved)
    elif not create_empty:
        target = resolved
    with _empty_project_folder(target) if create_empty else nullcontext():
        try:
            branch = _default_branch(target)
        except (OSError, subprocess.SubprocessError) as error:
            raise ValueError("請選擇可存取且已啟用版本控制的資料夾。") from error
        detected = detect_commands(target)
        commands = {
            name: value if value is not None else detected.get(name, "")
            for name, value in supplied.items()
        }
        SettingsStore.for_config(config_path).add_project({
            "id": project_id,
            "repo": str(target),
            "default_branch": branch,
            "auto_merge": auto_merge,
            **commands,
        })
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


def _project_repo(root: Path, config_path: Path, project_id: str) -> Path:
    project = load_effective_projects(root, config_path).get(project_id)
    if project is None:
        raise KeyError("找不到這個專案。")
    try:
        resolved = git(project.repo, "rev-parse", "--show-toplevel").stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("無法開啟這個專案的本機資料夾。") from error
    if Path(resolved).resolve() != project.repo.resolve():
        raise ValueError("這個專案沒有可設定連線的本機版本紀錄。")
    return project.repo


def _remote_address(value: object) -> str:
    invalid = "請填寫完整的遠端專案網址。"
    if not isinstance(value, str) or not is_git_url(value.strip()):
        raise ValueError(invalid)
    address = value.strip()
    if len(address) > 2000 or "?" in address or "#" in address:
        raise ValueError("請使用原始專案網址，存取憑證由執行環境提供。")
    if "://" in address:
        try:
            url = urlsplit(address)
            port = url.port
        except ValueError:
            raise ValueError(invalid) from None
        if not url.hostname or not url.path.strip("/") or port == 0:
            raise ValueError(invalid)
        if url.password is not None or (url.scheme != "ssh" and url.username is not None):
            raise ValueError("請使用原始專案網址，存取憑證由執行環境提供。")
    return address


def _origin_address(repo: Path) -> str:
    result = git(repo, "config", "--local", "--get-all", "remote.origin.url", check=False)
    if result.returncode not in (0, 1):
        raise ValueError("目前無法讀取遠端設定。")
    return result.stdout.partition("\n")[0].strip()


def get_project_remote(root: Path, config_path: Path, project_id: str) -> dict[str, Any]:
    repo = _project_repo(root, config_path, project_id)
    address = _origin_address(repo)
    try:
        public_address = _remote_address(address)
    except ValueError:
        public_address = None
    return {"configured": bool(address), "url": public_address}


def set_project_remote(
    root: Path, config_path: Path, project_id: str, address: object,
) -> dict[str, Any]:
    url = _remote_address(address)
    repo = _project_repo(root, config_path, project_id)
    operation = "set-url" if _origin_address(repo) else "add"
    try:
        git(repo, "remote", operation, "origin", url)
    except (OSError, subprocess.SubprocessError) as error:
        raise ValueError("無法儲存遠端伺服器設定。請確認專案資料夾可寫入。") from error
    return {"configured": True, "url": url}


def register_project(
    root: Path, config_path: Path, runtime: Path, body: dict[str, Any], *, who: str,
) -> dict[str, Any]:
    """Register a project in settings.db and audit it as ``who``."""
    project = add_project(config_path, root, runtime, body)
    append_audit(runtime, who, "add_project", f"project:{project.id}")
    return public_project(project)


def update_project(
    root: Path, config_path: Path, runtime: Path, project_id: str, body: dict[str, Any], *, who: str,
) -> dict[str, Any]:
    """Update editable fields (setup, test, lint, auto_merge) of a settings.db project."""
    if not isinstance(project_id, str) or not PROJECT_ID.fullmatch(project_id):
        raise ValueError("專案 ID 格式不正確。")
    allowed = {"setup", "test", "lint", "auto_merge"}
    if body.keys() - allowed:
        raise ValueError("專案表單含有未知欄位。")
    if not body:
        raise ValueError("請提供至少一個要更新的欄位。")
    entries = load_effective_projects(root, config_path)
    if project_id not in entries:
        raise KeyError("找不到這個專案。")
    updates: dict[str, Any] = {}
    for name in ("setup", "test", "lint"):
        if name in body:
            value = _command_field(body, name)
            updates[name] = value or ""
    if "auto_merge" in body:
        if not isinstance(body["auto_merge"], bool):
            raise TypeError("auto_merge 必須是布林值。")
        updates["auto_merge"] = body["auto_merge"]
    if not SettingsStore.for_config(config_path).update_project(project_id, updates):
        raise ProjectBusy("這個專案定義在 projects.yaml，請直接編輯該檔案修改。")
    append_audit(runtime, who, "update_project", f"project:{project_id}")
    updated = load_effective_projects(root, config_path)[project_id]
    return public_project(updated)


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
    if any(schedule["status"] != "ended" for schedule in store.schedules.list(project_id)):
        raise ProjectBusy("這個專案仍有排程，請先到專案的排程頁結束它們。")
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
