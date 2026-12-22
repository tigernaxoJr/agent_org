"""Manage the runtime directories used by Agent Org."""

import json
import os
import shutil
import sqlite3
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from subprocess import SubprocessError
from typing import Literal
from uuid import uuid4

import yaml
from yaml.nodes import MappingNode, ScalarNode

import agent_org.config as settings
from agent_org.board import Board
from agent_org.config import RunnerConfig, load_config, load_projects, projects_file
from agent_org.index import KnowledgeIndex
from agent_org.runner.worktree import _retry_readonly, git
from agent_org.state import RuntimeState

DELETE_MARKER = ".agent-org-deleting-runtime"
RuntimeAction = Literal["create", "switch", "delete"]
# Everything Agent Org writes in a runtime. Deletion refuses a directory with anything else.
_ENTRIES = {
    "artifacts", "audit.jsonl", "chat", "index", "locks", "merge", "profiles", "projects",
    "role-admin", "runs", "worktrees", DELETE_MARKER,
    *(f"{name}.db{suffix}" for name in ("board", "state") for suffix in ("", "-wal", "-shm", "-journal")),
}


class RuntimeRefused(ValueError):
    """The text tells the user the reason and the next step."""


class RuntimeBusy(RuntimeRefused):
    """The runtime is in use by another process or is being changed."""


def failure_text(error: Exception) -> str:
    """Explain to the user why a runtime operation failed."""
    if isinstance(error, RuntimeRefused):
        return str(error)
    if isinstance(error, (sqlite3.Error, RuntimeError)):  # The board raises both.
        return "這個 runtime 的資料庫打不開，可能已經損壞，或是由不相容的版本建立。請改用其他 runtime。"
    if isinstance(error, PermissionError):
        return "沒有權限，或有檔案正被其他程式使用。請關閉開著這個資料夾的視窗、編輯器與終端機後再試。"
    if isinstance(error, OSError):
        return "讀寫這個資料夾時失敗。請確認磁碟可以使用而且還有空間，再試一次。"
    return "Runner 設定或專案登記的內容不正確。請先修正 runner 資料夾裡的 config.yaml 與 projects.yaml。"


@contextmanager
def runtime_lock(runtime: Path, *, exclusive: bool = False) -> Iterator[None]:
    """Use a runtime, or hold it exclusively to change or delete it.

    The lock file sits beside the runtime, where every process finds the same one
    and deleting the runtime does not remove it.
    """
    runtime = runtime.resolve()
    with ExitStack() as opened:
        try:
            runtime.parent.mkdir(parents=True, exist_ok=True)
            db = opened.enter_context(
                closing(sqlite3.connect(runtime.parent / f".{runtime.name}.lock", timeout=0.2))
            )
            if exclusive:
                db.execute("BEGIN EXCLUSIVE")
            else:
                db.execute("BEGIN")
                # A read transaction holds a shared SQLite lock until the connection closes.
                db.execute("SELECT name FROM sqlite_master").fetchall()
        except (OSError, sqlite3.OperationalError) as error:
            if getattr(error, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise RuntimeBusy(
                    "這個 runtime 仍被其他 Agent Org 程序使用。請關閉該程序後重試。"
                ) from error
            raise RuntimeRefused(
                f"無法在「{runtime.parent}」建立鎖定檔。請確認這個資料夾可以寫入，或改用其他位置的 runtime。"
            ) from error
        if not exclusive and os.path.lexists(runtime / DELETE_MARKER):
            raise RuntimeRefused(
                "這個 runtime 上次沒有刪除完成，不能再使用。請再刪除一次，"
                "或把 runner/config.yaml 的 runtime_root 改成其他資料夾。"
            )
        yield


def _runtime_yaml(source: str, value: str) -> str:
    node = yaml.compose(source, Loader=yaml.SafeLoader)
    if not isinstance(node, MappingNode):
        raise TypeError("Runner configuration must be a YAML mapping")
    entries = [
        entry
        for key, entry in node.value
        if isinstance(key, ScalarNode) and key.value == "runtime_root"
    ]
    if len(entries) != 1 or not isinstance(entries[0], ScalarNode):
        raise ValueError("Define runtime_root once as a top-level YAML scalar")
    entry = entries[0]
    start, end = entry.start_mark.index, entry.end_mark.index
    replacement = json.dumps(value, ensure_ascii=False)
    if entry.style in ("|", ">") and source[start:end].endswith("\n"):
        replacement += "\r\n" if source[start:end].endswith("\r\n") else "\n"
    updated = source[:start] + replacement + source[end:]
    expected = yaml.safe_load(source)
    expected["runtime_root"] = value
    if yaml.safe_load(updated) != expected:
        raise ValueError("Editing runtime_root would also change other Runner settings")
    return updated


def _change_runtime(
    config: Path,
    value: Path,
    destination: Path,
    *,
    create: bool,
    prepare: Callable[[RunnerConfig], object] | None,
) -> None:
    source = config.read_bytes()
    updated = _runtime_yaml(source.decode("utf-8"), value.as_posix())
    with tempfile.NamedTemporaryFile(dir=config.parent, delete=False) as file:
        staged = Path(file.name)
    created = False
    try:
        staged.write_bytes(updated.encode("utf-8"))
        staged_config = load_config(staged)
        if staged_config.runtime_root != destination:
            raise ValueError(
                "The updated configuration does not resolve to the requested directory"
            )
        if os.name != "nt":
            staged.chmod(stat.S_IMODE(config.stat().st_mode))
        if create:
            destination.mkdir()
            created = True
        if prepare is not None:
            prepare(staged_config)
        if config.read_bytes() != source:
            raise ValueError("Runner configuration changed during the operation")
        staged.replace(config)
        created = False
    finally:
        staged.unlink(missing_ok=True)
        if created:
            shutil.rmtree(destination, ignore_errors=True)


def _runtime_target(repo: Path, config: Path, current: Path, value: Path) -> Path:
    path = Path(os.path.abspath(config.parent / value.expanduser()))
    destination = path.resolve()
    if path != destination or path.is_symlink() or path.is_junction():
        raise RuntimeRefused("請填資料夾的實際路徑，不要經過符號連結或 junction。")
    if (
        destination.is_relative_to(repo)
        or repo.is_relative_to(destination)
        or config.is_relative_to(destination)
    ):
        raise RuntimeRefused("runtime 必須和 Agent Org 的程式與設定檔分開。請換一個路徑。")
    if destination != current and (
        destination.is_relative_to(current) or current.is_relative_to(destination)
    ):
        raise RuntimeRefused("這個路徑和目前的 runtime 重疊。請換一個路徑。")
    return destination


def _projects(repo: Path, config: Path) -> dict[str, Path]:
    path = projects_file(repo, config)
    return {name: project.repo for name, project in load_projects(path).items()} if path.is_file() else {}


def _check_usable(repo: Path, config: Path, runtime: Path) -> None:
    """Refuse a directory in which the Runner could not work."""
    if any(runtime.is_relative_to(temp) for temp in settings._temp_roots()):
        raise RuntimeRefused("系統會清除暫存資料夾的內容，不能放 runtime。請換一個路徑。")
    for name, project in _projects(repo, config).items():
        if runtime.is_relative_to(project) or project.is_relative_to(runtime):
            raise RuntimeRefused(f"這個路徑和專案「{name}」的資料夾重疊，卡片會無法執行。請換一個路徑。")


@dataclass(frozen=True)
class RuntimeOperation:
    repo: Path
    config: Path
    current: Path
    action: RuntimeAction
    value: Path

    def target(self) -> Path:
        destination = _runtime_target(self.repo, self.config, self.current, self.value)
        if self.action == "create":
            if destination == self.current or destination.exists():
                raise RuntimeRefused("這個資料夾已經存在。建立空白 runtime 要用還不存在的路徑，現有的 runtime 請用「切換」。")
            if not destination.parent.is_dir():
                raise RuntimeRefused("上一層資料夾不存在。請先建立它，或換一個路徑。")
            if any(_has_board(parent) for parent in destination.parents):
                raise RuntimeRefused("這個路徑在另一個 runtime 裡面。請換到它的外面。")
            _check_usable(self.repo, self.config, destination)
        elif self.action == "switch":
            if destination == self.current:
                raise RuntimeRefused("已經在使用這個 runtime。")
            if os.path.lexists(destination / DELETE_MARKER):
                raise RuntimeRefused("這個 runtime 上次沒有刪除完成，不能再使用。請再刪除一次。")
            if not is_runtime(destination):
                raise RuntimeRefused("這裡沒有 Agent Org 的 runtime。請確認路徑，或改用「建立空白 runtime」。")
            _check_usable(self.repo, self.config, destination)
        else:
            _validate_delete(self.repo, self.config, destination)
        return destination

    def apply(self, *, prepare: Callable[[RunnerConfig], object] | None = None) -> Path:
        target = self.target()
        with ExitStack() as guards:
            for path in sorted({self.current, target}):
                guards.enter_context(runtime_lock(path, exclusive=True))
            if load_config(self.config).runtime_root != self.current:
                raise RuntimeRefused("設定檔裡的 runtime 已經換了。請重新整理頁面，確認後再試。")
            if self.target() != target:
                raise RuntimeRefused("這個路徑在操作期間被換掉了。請確認後再試。")
            if self.action == "delete":
                linked_worktrees(target)  # Refuse before the configuration moves away.
                if target == self.current and prepare is not None:
                    fresh = target.with_name(f"agent-org-runtime-{uuid4().hex[:12]}")
                    _change_runtime(
                        self.config, fresh, fresh, create=True, prepare=prepare
                    )
                else:
                    fresh = self.current
                try:
                    delete_runtime(self.repo, self.config, target)
                except (OSError, ValueError) as error:
                    if fresh == self.current:
                        raise
                    raise RuntimeRefused(
                        f"已改用新的空白 runtime，但原本的資料沒有刪完。{failure_text(error)}"
                        "處理後可以對上個路徑再刪除一次。"
                    ) from error
                return fresh
            if target != self.current:
                _change_runtime(
                    self.config,
                    self.value,
                    target,
                    create=self.action == "create",
                    prepare=prepare,
                )
            return target


def has_tables(database: Path, expected: set[str]) -> bool:
    if not database.is_file() or database.is_symlink():
        return False
    try:
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            tables = {
                name
                for (name,) in db.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
    except sqlite3.DatabaseError:
        return False
    return expected <= tables


def _has_board(runtime: Path) -> bool:
    return has_tables(
        runtime / "board.db", {"cards", "runs", "transitions", "board_settings"}
    )


def prepare_runtime(config: RunnerConfig, review: bool | None) -> None:
    """Open every database of a runtime, so a broken one is refused before it is configured."""
    store = Board.from_config(config)
    RuntimeState(config.runtime_root)
    KnowledgeIndex(config.runtime_root).version()
    if review is not None and store.review_enabled() != review:
        store.set_review_enabled(review)


def review_setting(config: RunnerConfig) -> bool | None:
    """The independent review switch of a runtime, or None when it has no readable board."""
    return Board.from_config(config).review_enabled() if _has_board(config.runtime_root) else None


def is_runtime(runtime: Path) -> bool:
    return runtime.is_dir() and (
        not any(runtime.iterdir())
        or _has_board(runtime)
        or has_tables(
            runtime / "state.db",
            {"profiles", "sessions", "provider_status", "adapter_status"},
        )
    )


def registered_worktrees(common: Path) -> set[Path]:
    listing = git(
        common, f"--git-dir={common}", "worktree", "list", "--porcelain", "-z"
    )
    return {
        Path(field.removeprefix("worktree ")).resolve()
        for field in listing.stdout.split("\0")
        if field.startswith("worktree ")
    }


def linked_worktrees(runtime: Path) -> list[tuple[Path, Path]]:
    root = runtime / "worktrees"
    if (
        not root.is_dir()
        or root.resolve() != root
        or root.is_symlink()
        or root.is_junction()
    ):
        return []
    links = []
    for path in root.iterdir():
        if (
            not path.is_dir()
            or path.resolve() != path
            or path.is_symlink()
            or path.is_junction()
        ):
            continue
        marker = path / ".git"
        if not os.path.lexists(marker):
            continue
        name = f"worktrees/{path.name}"
        if not marker.is_file() or marker.is_symlink():
            raise RuntimeRefused(f"{name} 是獨立的 Git 儲存庫，不能一起刪除。請先移走它。")
        mismatch = RuntimeRefused(f"{name} 的 Git 資料和它的專案對不起來，不能刪除。請先手動檢查它。")
        pointer = marker.read_text(encoding="utf-8").strip()
        if not pointer.startswith("gitdir: "):
            raise mismatch
        admin = (path / pointer.removeprefix("gitdir: ")).resolve()
        common = admin.parent.parent
        if admin.parent.name != "worktrees" or common.is_relative_to(runtime):
            raise mismatch
        if not common.is_dir():
            continue  # The project was moved or deleted, so nothing is registered there.
        try:
            if path in registered_worktrees(common):
                found = git(path, "rev-parse", "--absolute-git-dir").stdout.strip()
                if Path(found).resolve() != admin:
                    raise mismatch
                links.append((path, common))
            elif admin.exists():
                raise mismatch
        except SubprocessError as error:
            raise RuntimeRefused(f"Git 讀不到 {name} 所屬的專案。請確認那個專案的 Git 儲存庫正常後再試。") from error
    return links


def _validate_delete(repo: Path, config: Path, runtime: Path) -> None:
    for name, project in _projects(repo, config).items():
        if project.is_relative_to(runtime):
            raise RuntimeRefused(f"裡面有已登記的專案「{name}」，不能刪除。請先把專案移到別的位置並重新登記。")
    if runtime.is_mount() or os.path.lexists(runtime / ".git"):
        raise RuntimeRefused("這是磁碟的根目錄或 Git 儲存庫，不能當成 runtime 刪除。")
    marker = runtime / DELETE_MARKER
    if os.path.lexists(marker):
        if not marker.is_file() or marker.is_symlink():
            raise RuntimeRefused(f"{DELETE_MARKER} 不是 Agent Org 建立的檔案，不能刪除。請先手動檢查這個資料夾。")
    elif not is_runtime(runtime):
        raise RuntimeRefused("這裡沒有 Agent Org 的 runtime。請確認路徑。")
    unknown = sorted(
        child.name for child in runtime.iterdir()
        if child.name not in _ENTRIES
    )
    if unknown:
        more = f" 等 {len(unknown)} 個項目" if len(unknown) > 5 else ""
        raise RuntimeRefused(
            f"裡面有不是 Agent Org 建立的內容：{'、'.join(unknown[:5])}{more}。請先移走再刪除。"
        )


def _empty(directory: Path, *, keep: Path) -> None:
    """Delete what is in a directory except one file, never following links out of it.

    Git for Windows deletes through junctions, such as a linked node_modules.
    """
    for child in directory.iterdir():
        if child == keep:
            continue
        if child.is_junction():
            child.rmdir()
        elif child.is_symlink() or not child.is_dir():
            try:
                child.unlink()
            except PermissionError as error:
                _retry_readonly(os.unlink, str(child), error)
        else:
            if child.resolve() != child or not child.is_relative_to(directory):
                raise RuntimeRefused(f"{child.name} 指向 runtime 以外的位置，不能刪除。請先手動檢查它。")
            shutil.rmtree(child, onexc=_retry_readonly)


def delete_runtime(repo: Path, config: Path, runtime: Path) -> None:
    _validate_delete(repo, config, runtime)
    marker = runtime / DELETE_MARKER
    links = linked_worktrees(runtime)
    if not marker.exists():
        marker.touch(exist_ok=False)
    for path, common in links:
        # Keep .git until last: without it, a retry after a partial deletion cannot find the project.
        _empty(path, keep=path / ".git")
        (path / ".git").unlink()
        path.rmdir()
        try:
            # Only this worktree. `git worktree prune` would also forget the user's others whose
            # directory is away for now, for example on a removable drive.
            git(common, f"--git-dir={common}", "worktree", "remove", "--force", "--force", str(path))
        except SubprocessError as error:
            raise RuntimeRefused(
                f"worktrees/{path.name} 已刪除，但 Git 還留著它的登記。"
                "請在那個專案執行 git worktree prune，再刪除一次。"
            ) from error
    # Keep the marker until the directory is empty so partial deletion can be retried.
    _empty(runtime, keep=marker)
    marker.unlink()
    runtime.rmdir()
