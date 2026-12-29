"""Provision and check a card's linked worktree."""

import json
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Collection, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import cached_property
from hashlib import file_digest
from itertools import count
from pathlib import Path
from typing import Any

from agent_org import artifacts
from agent_org.adapters import _process
from agent_org.config import Project

LOG = logging.getLogger(__name__)
# Commands that write a whole checkout or run hooks need longer than a plain query.
SLOW_GIT_SECONDS = 600
_OUTBOX = ".org-outbox"
_INPUTS = ".org-inputs"

type SandboxCleanup = Callable[[Path, str], bool]


class IncompleteCheckout(ValueError):
    """Files are missing from a worktree, and only a person can make room for them."""


class CommitBlocked(ValueError):
    """Git refused to record the work."""


def _retry_readonly(
    remove: Callable[[str], object], path: str, error: BaseException
) -> None:
    if (
        not isinstance(error, PermissionError)
        or remove not in (os.unlink, os.rmdir)
        or os.path.islink(path)
        or os.path.isjunction(path)
    ):
        raise error
    mode = os.lstat(path).st_mode
    if mode & stat.S_IWRITE:
        raise error
    os.chmod(path, mode | stat.S_IWRITE)
    remove(path)


def safe_component(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value) or re.fullmatch(
        r"(?i:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", value
    ):
        raise ValueError(f"Invalid worktree identifier: {value!r}")
    return value


def git(
    repo: Path, *args: str, check: bool = True, timeout: float = 30, paths: Collection[str] = (),
    index: Path | None = None, preserve_paths: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run git. ``paths`` go through stdin, so their number and characters do not matter."""
    if paths:
        args = ("--literal-pathspecs", *args, "--pathspec-from-file=-", "--pathspec-file-nul")
    env = _process.child_env()  # A hook is a program of the project.
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    raw = subprocess.run(
        ("git", "-C", str(repo), *args),
        input="\0".join(paths).encode("utf-8", "surrogateescape"),
        capture_output=True,
        check=False,
        timeout=timeout,
        env=env,
    )
    stdout = raw.stdout.decode("utf-8", "surrogateescape" if preserve_paths else "replace")
    if not preserve_paths:
        stdout = stdout.replace("\r\n", "\n").replace("\r", "\n")
    stderr = raw.stderr.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
    result = subprocess.CompletedProcess(raw.args, raw.returncode, stdout, stderr)
    if check:
        result.check_returncode()
    return result


def submodule_paths(repo: Path) -> set[str]:
    output = git(repo, "ls-files", "--stage", "-z", timeout=SLOW_GIT_SECONDS, preserve_paths=True).stdout
    return {
        name for meta, _, name in (entry.partition("\t") for entry in output.split("\0"))
        if meta.startswith("160000 ") and meta.endswith(" 0")
    }


def initialized_submodules(repo: Path) -> set[str]:
    return {name for name in submodule_paths(repo) if (repo / name / ".git").exists()}


def update_submodules(repo: Path, names: Collection[str], *, init: bool = False) -> None:
    if names:
        # Honor the selected gitlinks rather than a configured merge or rebase strategy.
        flags = ("--init",) if init else ()
        git(
            repo, "--literal-pathspecs", "submodule", "update", "--checkout", "--recursive",
            *flags, "--", *sorted(names), timeout=SLOW_GIT_SECONDS,
        )


@contextmanager
def card_lock(runtime: Path, card_id: str, *, for_commands: bool = False) -> Iterator[bool]:
    """Keep worktree operations exclusive across Runner processes.

    ``for_commands`` lets the commands that start meanwhile hold the lock as well. On POSIX
    they may outlive a killed Runner, and nobody else may use their worktree until they end.
    """
    directory = runtime / "locks"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / (safe_component(card_id).casefold() + ".lock")).open(
        "a+b"
    ) as lock:
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (BlockingIOError, PermissionError):
            yield False
            return
        except OSError as error:
            # Windows lock contention is also reported as EACCES (errno 13).
            if sys.platform != "win32" or error.errno != 13:
                raise
            yield False
            return
        if sys.platform != "win32" and for_commands:
            token = _process.HELD_LOCKS.set((*_process.HELD_LOCKS.get(), lock.fileno()))
            try:
                yield True
            finally:
                _process.HELD_LOCKS.reset(token)
                # A daemon that a command left behind has the descriptor too, so closing
                # ours would not be enough.
                fcntl.flock(lock, fcntl.LOCK_UN)
            return
        yield True
        # Closing the descriptor releases the OS lock, including on exceptions.


@dataclass(frozen=True)
class Worktree:
    project: Project
    path: Path
    branch: str
    runtime: Path

    @classmethod
    def for_card(
        cls, project: Project, runtime: Path, card_id: str, branch: str | None = None
    ) -> "Worktree":
        card_id = safe_component(card_id)
        runtime = runtime.resolve()
        root = runtime / "worktrees"
        path = root / card_id
        if root.is_symlink() or path.resolve() != path:
            raise ValueError(
                f"Worktree path redirected outside its expected location: {path}"
            )
        if path.is_relative_to(project.repo) or project.repo.is_relative_to(path):
            raise ValueError(
                "專案資料夾和工作資料夾有重疊。請在設定中選擇與專案分開的執行資料位置。"
            )
        return cls(project, path, branch or f"org/{card_id}", runtime)

    @cached_property
    def _common(self) -> Path:
        result = git(
            self.project.repo, "rev-parse", "--path-format=absolute", "--git-common-dir", preserve_paths=True,
        )
        return Path(result.stdout.strip()).resolve()

    def _linked_admin(self) -> Path | None:
        marker = self.path / ".git"
        if not marker.is_file() or marker.is_symlink():
            return None
        pointer = marker.read_text(encoding="utf-8", errors="surrogateescape").strip()
        if not pointer.startswith("gitdir: "):
            return None
        admin = (self.path / pointer.removeprefix("gitdir: ")).resolve()
        return admin if admin.parent == self._common / "worktrees" and admin.is_dir() else None

    def _admin(self) -> Path | None:
        """The repository's own directory for this worktree, which holds its index."""
        admin = self._linked_admin()
        if admin is None and not (self.path / ".git").is_dir():
            git(self.project.repo, "worktree", "repair", check=False)
            admin = self._linked_admin()
        return admin

    def _verify_link(self) -> Path:
        if not (self.path / ".git").is_file() or self.path.is_symlink():
            raise ValueError(f"找不到與專案相連的工作資料夾：{self.path}")
        admin = self._linked_admin()
        if admin is None:
            raise ValueError(f"這個工作資料夾屬於另一個專案：{self.path}")
        if not (admin / "index").is_file():
            # Without an index, every file that was not checked out looks deleted.
            raise ValueError(f"這個工作資料夾的版本資料不完整：{self.path}")
        return admin

    def _intact(self) -> bool:
        """Whether the checkout is complete, after clearing what a killed command left."""
        admin = self._admin()
        if admin is None:
            return False
        index = admin / "index"
        if (admin / "locked").exists() and not index.is_file():
            return False  # Creating or removing this worktree stopped halfway.
        for lock in (
            admin / "index.lock",
            admin / "index.partial.lock",
            admin / "HEAD.lock",
            self._common / "refs" / "heads" / f"{self.branch}.lock",
        ):
            # The caller holds the card lock, so no command that owns these still runs.
            lock.unlink(missing_ok=True)
        # After a power failure, the file may exist without its content.
        if not index.is_file() or not _is_index(index):
            self._rebuild_index(admin)
        return True

    def _rebuild_index(self, admin: Path) -> None:
        """Recreate a lost index and the files that are missing, without changing others.

        The index appears only once every file exists. Otherwise the next command would take
        the missing files for deletions.
        """
        partial = admin / "index.partial"
        partial.unlink(missing_ok=True)

        def missing() -> list[str]:
            output = git(
                self.path, "ls-files", "--deleted", "-z", index=partial, timeout=SLOW_GIT_SECONDS, preserve_paths=True,
            ).stdout
            return [name for name in output.split("\0") if name]

        git(self.path, "read-tree", "HEAD", index=partial, timeout=SLOW_GIT_SECONDS)
        absent = missing()
        # It also fails for files that exist, but says nothing about those.
        result = git(
            self.path, "checkout-index", "--all", "--quiet",
            check=False, index=partial, timeout=SLOW_GIT_SECONDS,
        )
        left = missing()
        if left or result.stderr.strip():
            for name in absent:  # One of them may be incomplete.
                with suppress(OSError):
                    (self.path / name).unlink()
            raise IncompleteCheckout(
                f"工作目錄缺少檔案，而且無法補回：{short_list(left or absent)}。"
                f"請到執行資料下的 worktrees/{self.path.name}，移走擋住它們的同名檔案或資料夾，"
                "並確認磁碟還有空間，再重新開始這個任務。"
            )
        os.replace(partial, admin / "index")

    def branch_exists(self) -> bool:
        return git(
            self.project.repo, "show-ref", "--verify", "--quiet",
            f"refs/heads/{self.branch}", check=False,
        ).returncode == 0

    def recover(self, *, sandbox_cleanup: SandboxCleanup | None = None) -> bool:
        """Make sure that a complete checkout exists. Return whether it was created now."""
        if self.path.exists():
            if self._intact():
                return False
            self.cleanup(sandbox_cleanup=sandbox_cleanup)
        self._unregister()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        existed = self.branch_exists()
        args = (
            (str(self.path), self.branch)
            if existed
            else (
                "-b",
                self.branch,
                str(self.path),
                f"refs/heads/{self.project.default_branch}",
            )
        )
        git(self.project.repo, "worktree", "add", *args, timeout=SLOW_GIT_SECONDS)
        if existed:  # The notes about its commits went away with the earlier checkout.
            self._note(rebuilt=True)
        self._fill_submodules()
        return True

    def _fill_submodules(self) -> None:
        """Check out the submodules that the project uses, or leave an empty folder.

        Fetching them can need a login or a network that the Runner does not have, and most
        tasks do not use them. An empty folder is no change, but half of one, or the version
        from before, would look like work. Nobody has worked on this checkout yet.
        """
        names = initialized_submodules(self.project.repo) | initialized_submodules(self.path)
        names &= submodule_paths(self.path)
        try:
            update_submodules(self.path, names, init=True)
        except (OSError, subprocess.SubprocessError) as error:
            LOG.warning("Could not check out the submodules of %s: %s", self.path.name, error)
            for name in names:
                if not self._has_recorded_version(name):
                    shutil.rmtree(self.path / name, onexc=_retry_readonly)
                    (self.path / name).mkdir()

    def _has_recorded_version(self, name: str) -> bool:
        """Whether a submodule is empty or complete. Its Git data may be damaged, so nothing else is asked."""
        folder = self.path / name
        if not (folder / ".git").exists():  # Git would answer for the project instead.
            return folder.is_dir() and not any(folder.iterdir())
        try:
            return (
                git(folder, "rev-parse", "HEAD").stdout == git(self.path, "rev-parse", f"HEAD:{name}").stdout
                and not git(folder, "status", "--porcelain").stdout
            )
        except (OSError, subprocess.SubprocessError):
            return False

    def prepare(
        self, first_base: str | None = None, *,
        leftovers: Path | None = None, sandbox_cleanup: SandboxCleanup | None = None,
    ) -> str:
        """Return the head of a usable checkout of the card branch.

        Without commits of its own, the branch moves to the newest version of the project.
        A card that only reports passes ``leftovers``, where files of an earlier attempt go.
        """
        self.recover(sandbox_cleanup=sandbox_cleanup)
        try:
            self.abort_rebase()
        except subprocess.CalledProcessError:
            # The branch still has every commit from before the rebase.
            self.cleanup(sandbox_cleanup=sandbox_cleanup)
            self.recover()
        try:
            self.rejoin()
        except (ValueError, subprocess.CalledProcessError):
            # The rejection already told the executor where these commits are.
            self._commit(
                "WIP: uncommitted changes before returning to the card branch",
                [name for name in self.pending() if not name.endswith("/")],
                "--no-verify",
            )
            git(self.path, "switch", "--quiet", self.branch, timeout=SLOW_GIT_SECONDS)
        head = self.head()
        target = git(self.project.repo, "rev-parse", f"refs/heads/{self.project.default_branch}").stdout.strip()
        if (
            head == target
            or not (head == first_base or self._is_ancestor(head, target))
            or (self._verify_link() / "MERGE_HEAD").exists()
        ):
            return head
        if leftovers and self.pending():
            self.keep_pending(leftovers)
            self.discard(list(self.pending()))
        if self.pending():
            return head
        self.discard_generated()
        git(
            self.path, "-c", "submodule.recurse=false", "checkout", "--quiet",
            "--no-overwrite-ignore", "-B", self.branch, target, timeout=SLOW_GIT_SECONDS,
        )
        self._fill_submodules()
        return target

    def _current_branch(self) -> str:
        return git(
            self.path, "symbolic-ref", "--short", "--quiet", "HEAD", check=False
        ).stdout.strip()

    def head(self) -> str:
        if self._current_branch() != self.branch:
            raise ValueError(f"工作資料夾目前未使用這個任務的工作版本「{self.branch}」。請切回該版本後再儲存成果。")
        return git(self.path, "rev-parse", "HEAD").stdout.strip()

    def _rebasing(self) -> bool:
        admin = self._verify_link()
        return any((admin / name).exists() for name in ("rebase-merge", "rebase-apply"))

    def abort_rebase(self) -> None:
        if self._rebasing():
            git(self.path, "rebase", "--abort", timeout=SLOW_GIT_SECONDS)

    def rejoin(self) -> None:
        """Move the card branch to commits that the executor made after leaving it."""
        current = self._current_branch()
        if current == self.branch:
            return
        if self._rebasing():
            raise ValueError("工作資料夾有尚未完成的版本操作。請先完成或取消，再切回這個任務的工作版本。")
        if self.branch_exists() and not self.contains(f"refs/heads/{self.branch}"):
            head = git(self.path, "rev-parse", "--short", "HEAD").stdout.strip()
            raise ValueError(
                f"成果儲存在「{current or '未選定的版本'}」（{head}），與這個任務的工作版本「{self.branch}」無關。"
                f"請切回「{self.branch}」並帶回所需的變更。手動處理時可使用 git cherry-pick。"
            )
        git(self.path, "checkout", "--quiet", "-B", self.branch, timeout=SLOW_GIT_SECONDS)

    def _is_ancestor(self, older: str, newer: str) -> bool:
        return older == newer or git(
            self.project.repo, "merge-base", "--is-ancestor", older, newer, check=False
        ).returncode == 0

    def contains(self, commit: str) -> bool:
        return self._is_ancestor(commit, git(self.path, "rev-parse", "HEAD").stdout.strip())

    def merged(self, commit: str) -> bool:
        return self._is_ancestor(commit, f"refs/heads/{self.project.default_branch}")

    def own_base(self, recorded: str | None) -> str:
        """Return where the card's own commits start.

        This is the first recorded base, or a later commit of the default branch once the
        executor has rebased onto it or merged it.
        """
        head = self.head()
        fork = git(
            self.path, "merge-base", f"refs/heads/{self.project.default_branch}", head,
            check=False,
        ).stdout.strip()
        if recorded and self._is_ancestor(recorded, head) and (
            fork in ("", head) or self._is_ancestor(fork, recorded)
        ):
            return recorded
        return fork or head

    def _status(self) -> dict[str, str]:
        output = git(
            self.path, "status", "--porcelain", "-z", "--no-renames",
            "--untracked-files=all", "--ignore-submodules=none", timeout=SLOW_GIT_SECONDS, preserve_paths=True,
        ).stdout
        return {
            entry[3:]: entry[:2] for entry in output.split("\0")
            if entry and not (entry.startswith("?? ") and _in_artifacts(entry[3:]))
        }

    def verify_delivery_untracked(self, baseline: str | None = None) -> None:
        paths = ("--", f":(icase){artifacts.ARTIFACTS_DIRECTORY}")
        if git(self.path, "ls-files", *paths).stdout or (
            baseline and git(self.path, "log", "-1", "--format=%H", f"{baseline}..HEAD", *paths).stdout
        ):
            raise ValueError(f"{artifacts.ARTIFACTS_DIRECTORY} 是成果交件資料夾。請將它移出版本控制。")

    def ignore_delivery_folder(self) -> None:
        """Tell Git to ignore deliveries without changing any tracked project file."""
        self.verify_delivery_untracked()
        exclude = self._common / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        pattern = f"/{artifacts.ARTIFACTS_DIRECTORY}".encode()
        with exclude.open("a+b") as file:
            file.seek(0)
            if pattern not in file.read().splitlines():
                file.write(b"\n" + pattern + b"\n")

    def _digest(self, name: str) -> str | None:
        path = self.path / name
        if path.is_symlink():
            return f"link {os.readlink(path)}"
        if not path.is_file():
            return None
        with path.open("rb") as file:
            return file_digest(file, "sha256").hexdigest()

    def _notes(self) -> dict[str, Any]:
        """Facts about this checkout. They live and die with the worktree."""
        try:
            notes = json.loads((self._verify_link() / "agent-org.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}
        return notes if isinstance(notes, dict) else {}

    def _note(self, **values: object) -> None:
        notes = {**self._notes(), **values}
        # Keep escaped filename bytes in the checkout metadata.
        (self._verify_link() / "agent-org.json").write_text(json.dumps(notes, ensure_ascii=True), encoding="utf-8")

    def pending(self) -> dict[str, str]:
        """Uncommitted paths with their status, without what the setup command generated."""
        generated = self._notes().get("generated", {})
        return {
            name: code
            for name, code in self._status().items()
            if name not in generated or self._digest(name) != generated[name]
        }

    @contextmanager
    def generating(self) -> Iterator[None]:
        """Treat every path that becomes uncommitted meanwhile as generated by setup."""
        before = self._notes().get("before_setup")
        if before is None:  # Otherwise the Runner ended during the last setup.
            before = list(self.pending())
            self._note(before_setup=before)
        try:
            yield
        finally:
            self._note(before_setup=None, generated={
                name: self._digest(name) for name in self._status() if name not in before
            })

    def discard_generated(self) -> None:
        """Remove the output of setup, which would stop a rebase or a merge.

        What somebody changed since then is work, and stays.
        """
        generated = self._notes().get("generated", {})
        same = [
            name for name, digest in generated.items()
            if not name.endswith("/") and self._digest(name) == digest
        ]
        self.discard(same)
        self._note(generated={
            name: digest for name, digest in generated.items() if name not in same
        })

    def keep_pending(self, destination: Path) -> None:
        """Copy uncommitted files out of a checkout that is about to be reset.

        After a crash, nobody can tell what a check wrote from what a person changed.
        """
        folder = next(
            folder for number in count(1) if not (folder := destination / str(number)).exists()
        )
        for name in self.pending():
            source, target = self.path / name, folder / name
            if _is_internal(name) or source.is_symlink() or not source.exists():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            if source.is_dir():
                shutil.copytree(source, target, symlinks=True)
            else:
                shutil.copyfile(source, target)
        if folder.exists():
            LOG.warning("Kept uncommitted files of worktree %s in %s", self.path.name, folder)

    def discard(self, names: Collection[str]) -> None:
        """Undo uncommitted changes to these paths."""
        if not names:
            return
        git(self.path, "reset", "--quiet", timeout=SLOW_GIT_SECONDS)
        status = self._status()
        tracked = [name for name in names if status.get(name, "??") != "??"]
        if tracked:
            git(
                self.path, "checkout", "--quiet", "HEAD",
                paths=tracked, timeout=SLOW_GIT_SECONDS,
            )
        for name in names:
            if status.get(name) != "??":
                continue
            if name.endswith("/"):
                shutil.rmtree(self.path / name, onexc=_retry_readonly)
            else:
                (self.path / name).unlink(missing_ok=True)

    def commit_pending(self, message: str, run_id: str, keep: Path) -> bool:
        """Commit leftover changes on behalf of an executor that cannot write ``.git``.

        Some sandboxes make the git directory read-only, so the executor can edit files
        but not commit. The Runner records those edits on the card branch instead.
        """
        self.head()
        pending = {name: code for name, code in self.pending().items() if not _is_internal(name)}
        if self._notes().get("committed") == run_id:
            # The checks of this run started before, so this is not the executor's work.
            self.keep_pending(keep)
            self.discard(pending)
            return False
        self._verify_resolved(pending)
        try:
            committed = self._commit(message, pending)
        except CommitBlocked as error:
            self._note(commit_error=str(error))
            raise
        self._note(committed=run_id, commit_error=None)
        return committed

    def _commit(self, message: str, names: Collection[str], *flags: str) -> bool:
        self.verify_delivery_untracked()
        if embedded := [name for name in names if name.endswith("/")]:
            raise ValueError(_embedded_message(embedded))
        if names:
            git(self.path, "add", "--all", paths=names, timeout=SLOW_GIT_SECONDS)
        if not (self._verify_link() / "MERGE_HEAD").exists() and (
            not names
            or git(self.path, "diff", "--cached", "--quiet", check=False).returncode == 0
        ):
            return False
        result = git(
            self.path, "-c", "user.name=Agent Org Runner",
            "-c", "user.email=runner@agent-org.invalid", "commit", "--no-gpg-sign", "--quiet", *flags,
            "-m", message, check=False, timeout=SLOW_GIT_SECONDS,
        )
        if result.returncode:
            detail = "\n".join(output.strip() for output in (result.stdout, result.stderr) if output.strip())
            raise CommitBlocked(
                "Git 拒絕儲存成果。請處理下面的訊息，再重新開始這個任務。\n"
                + (detail or f"git 結束代碼 {result.returncode}")
            )
        return True

    def save_work(self, message: str, *, abandoned: bool = False) -> None:
        """Commit unfinished work to the card branch before the worktree goes away.

        Raises if anything would be lost, so that the caller keeps the worktree.
        """
        if not self.path.exists() or not self._intact():
            return
        self.abort_rebase()
        self.rejoin()
        pending = {name: code for name, code in self.pending().items() if not _is_internal(name)}
        if pending and not abandoned and (reason := self._notes().get("commit_error")):
            # The snapshot skips the hooks, which still have to accept this work.
            raise CommitBlocked(reason)
        # A commit would end the merge and make these conflicts look resolved.
        self._verify_resolved(pending)
        # A snapshot of unfinished work is not expected to pass the project's hooks.
        self._commit(message, pending, "--no-verify")
        # Commits inside such a directory exist nowhere else.
        links = initialized_submodules(self.path)
        if links and (embedded := sorted(links - self._submodules())):
            raise ValueError(_embedded_message(embedded))
        # Nor do changes inside a submodule: a commit of the project only names its version.
        if links and (only_here := sorted(links & (self.pending().keys() | self._unpublished(links)))):
            raise ValueError(f"子模組裡還有只存在工作目錄的成果：{short_list(only_here)}。請先另外保存，再刪除這個目錄。")

    def _unpublished(self, links: Collection[str]) -> set[str]:
        """Submodules in which this card made commits that no remote has."""
        moved = self.changes(self.own_base(None), self.head()).keys() & links
        return {
            name for name in moved
            if git(self.path / name, "rev-list", "-1", "HEAD", "--not", "--remotes").stdout.strip()
        }

    def _submodules(self) -> set[str]:
        """Paths that ``.gitmodules`` declares in the current commit."""
        output = git(
            self.path, "config", "--blob", "HEAD:.gitmodules", "--null",
            "--get-regexp", r"^submodule\..*\.path$", check=False, preserve_paths=True,
        ).stdout
        return {entry.partition("\n")[2] for entry in output.split("\0") if entry}

    def changes(self, base: str, head: str) -> dict[str, tuple[str, str]]:
        """The net change between two commits: each path with its old and new file mode."""
        fields = git(
            self.path, "diff", "--raw", "--no-renames", "-z", base, head, "--",
            timeout=SLOW_GIT_SECONDS, preserve_paths=True,
        ).stdout.split("\0")
        return {
            name: (meta[1:7], meta[8:14])
            for meta, name in zip(fields[::2], fields[1::2], strict=False)
        }

    def verify_content(self, changes: dict[str, tuple[str, str]]) -> None:
        """Reject commits that do not hold what they seem to hold.

        A directory with its own ``.git`` is only a link, and a conflict may be unresolved.
        """
        notes = self._notes()
        suspects = notes.get("conflicts", {}).keys()
        if notes.get("rebuilt") and git(
            self.path, "rev-list", "--merges", "-1", "HEAD", "--not", f"refs/heads/{self.project.default_branch}",
        ).stdout.strip():
            suspects = changes.keys()  # Nobody knows any more which files had a conflict.
        self._verify_markers(changes.keys() & suspects)
        links = {
            name for name, (old, new) in changes.items()
            if new == "160000" and old != "160000"
        }
        if links and (embedded := sorted(links - self._submodules())):
            raise ValueError(_embedded_message(embedded))

    def verify_commit(self, base_head: str) -> str:
        self._verify_link()
        head = self.head()
        if head == base_head or not self._is_ancestor(base_head, head):
            raise ValueError(
                f"沒有找到這個任務的新版本紀錄。請從版本 {base_head[:12]} 接續工作並儲存需要的變更。"
            )
        if pending := self.pending():
            raise ValueError(f"這些變更尚未存入版本紀錄：{short_list(pending)}。請儲存或移除它們。")
        return head

    def start_merge(self) -> None:
        """Start merging the default branch and leave conflicts in the files.

        The executor resolves them. This also works when it cannot run git itself, because
        the Runner commits the result.
        """
        if not (self._verify_link() / "MERGE_HEAD").exists():
            self.discard_generated()
            git(
                self.path, "merge", "--no-commit", "--no-ff", "--no-autostash",
                f"refs/heads/{self.project.default_branch}",
                check=False, timeout=SLOW_GIT_SECONDS,
            )
            self._note(
                merge=self._written(self._verify_link() / "MERGE_HEAD"),
                conflicts={
                    name: self._written(self.path / name)
                    for name, code in self._status().items() if _unmerged(code)
                },
            )

    @staticmethod
    def _written(path: Path) -> int | None:
        try:
            return path.lstat().st_mtime_ns
        except OSError:
            return None

    def _verify_resolved(self, pending: dict[str, str]) -> None:
        """Refuse to commit conflicts that nobody decided.

        Of a binary file, or a file that one side deleted, git leaves one version without
        any marker, so it looks finished.
        """
        notes = self._notes()
        same_merge = notes.get("merge") == self._written(self._verify_link() / "MERGE_HEAD")
        opened = notes.get("conflicts", {}) if same_merge else {}
        self._verify_markers(opened)

        def undecided(name: str, code: str) -> bool:
            path = self.path / name
            if not _unmerged(code) or not path.exists():
                return False
            if name in opened:
                return bool(self._written(path) == opened[name])
            # The executor started this merge itself, so it can also run git add.
            return code not in ("UU", "AA") or (
                git(self.path, "hash-object", "--", name, check=False).stdout
                == git(self.path, "rev-parse", f"HEAD:{name}", check=False).stdout
            )

        if names := [name for name, code in pending.items() if undecided(name, code)]:
            branch = self.project.default_branch
            raise ValueError(
                f"這些檔案和專案最新版本「{branch}」有衝突，還沒有決定要用哪份內容：{short_list(names)}。"
                "二進位檔，或只有一邊刪除的檔案，不會有衝突標記。請寫入正確的內容，或刪除檔案；"
                f"{branch} 的版本可用 git show refs/heads/{branch}:<檔案> 取得。"
                "要保留目前的版本就執行 git add <檔案>，不能執行時把同樣的內容重新寫入一次。"
                "無法判斷時回報 blocked。"
            )

    def _verify_markers(self, names: Collection[str]) -> None:
        if unresolved := [name for name in names if _has_conflict(self.path / name)]:
            raise ValueError(
                f"這些檔案還有衝突標記：{short_list(unresolved)}。請決定要保留的內容後再儲存成果。"
            )

    def conflicts(self) -> bool:
        return any(_unmerged(code) for code in self._status().values())

    def target_instructions(self, baseline: str) -> str:
        result = git(self.path, "show", f"{baseline}:AGENTS.md", check=False)
        return result.stdout if result.returncode == 0 else ""

    def drop_changes(self, baseline: str) -> None:
        """Undo what a card that only reports left behind, such as the output of tests."""
        self._verify_link()
        if self.head() != baseline:
            raise ValueError(
                "這個任務只交回報，不能新增版本紀錄。請用 git reset --hard "
                f"{baseline} 還原，再回報成果。"
            )
        self.discard(list(self.pending()))

    def _check_cleanup_path(self) -> None:
        root = self.runtime / "worktrees"
        safe_component(self.path.name)
        if (
            self.path.parent != root
            or root.resolve() != root
            or self.path.resolve() != self.path
            or self.path.is_symlink()
            or self.path.is_junction()
        ):
            raise ValueError(f"Unsafe worktree cleanup path: {self.path}")

    def cleanup(self, *, sandbox_cleanup: SandboxCleanup | None = None) -> None:
        """Delete the checkout and Git's record of it. Callers save unfinished work first."""
        self._check_cleanup_path()
        if self.path.exists():
            admin = self._admin()
            if admin is None:
                self._verify_orphan()
            else:
                # Mark the checkout as incomplete first. If deletion stops halfway, the
                # missing files must never look like changes that somebody made.
                (admin / "locked").write_text("Agent Org is removing it", encoding="utf-8")
                (admin / "index").unlink(missing_ok=True)
            # `git worktree remove` follows directory junctions and deletes their targets.
            # Directories made with mode 0700 by another sandbox user on Python
            # 3.13+ have creator-only ACLs, which chmod cannot repair here.
            try:
                shutil.rmtree(self.path, onexc=_retry_readonly)
            except PermissionError:
                self._check_cleanup_path()
                if sandbox_cleanup is None or not sandbox_cleanup(
                    self.path.parent, self.path.name
                ):
                    raise
                self._check_cleanup_path()
                if self.path.exists():
                    shutil.rmtree(self.path, onexc=_retry_readonly)
        self._unregister()

    def _unregister(self) -> None:
        """Drop Git's record of a worktree whose directory is gone.

        Unlike `git worktree prune`, this leaves the user's other worktrees alone.
        """
        listing = git(self.project.repo, "worktree", "list", "--porcelain", "-z", preserve_paths=True)
        if any(
            Path(field.removeprefix("worktree ")) == self.path
            for field in listing.stdout.split("\0")
            if field.startswith("worktree ")
        ):
            git(
                self.project.repo, "worktree", "remove", "--force", "--force",
                os.fspath(self.path),
            )

    def _verify_orphan(self) -> None:
        marker = self.path / ".git"
        if not marker.exists() and not marker.is_symlink():
            return
        if marker.is_file() and not marker.is_symlink():
            pointer = marker.read_text(encoding="utf-8", errors="surrogateescape").strip()
            if pointer.startswith("gitdir: "):
                admin = (self.path / pointer.removeprefix("gitdir: ")).resolve()
                if admin.parent == self._common / "worktrees" and not admin.exists():
                    return
        raise ValueError(f"Refusing to delete unrelated Git metadata at {self.path}")

    def delete_merged_branch(self, merged_sha: str) -> None:
        ref = f"refs/heads/{self.branch}"
        tip = git(self.project.repo, "rev-parse", "--verify", ref, check=False)
        if tip.returncode == 0 and tip.stdout.strip() == merged_sha:
            git(
                self.project.repo, "merge-base", "--is-ancestor", merged_sha,
                f"refs/heads/{self.project.default_branch}",
            )
            git(self.project.repo, "branch", "-d", "--", self.branch)


def _is_index(path: Path) -> bool:
    with path.open("rb") as file:
        return file.read(4) == b"DIRC"


def _unmerged(code: str) -> bool:
    return "U" in code or code in ("AA", "DD")


def _in_outbox(name: str) -> bool:
    return name.split("/")[0] == _OUTBOX


def _is_internal(name: str) -> bool:
    return name.split("/")[0] in (_OUTBOX, _INPUTS) or _in_artifacts(name)


def _in_artifacts(name: str) -> bool:
    return name.split("/")[0].casefold() == artifacts.ARTIFACTS_DIRECTORY


def short_list(names: Collection[str]) -> str:
    shown = "、".join(list(names)[:5]).encode("utf-8", "replace").decode("utf-8")
    return f"{shown} 等 {len(names)} 個" if len(names) > 5 else shown


def _has_conflict(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as file:
        starts = {line[:8] for line in file}
    return {b"<<<<<<< ", b">>>>>>> "} <= starts


def _embedded_message(names: Collection[str]) -> str:
    folders = [name.rstrip("/") for name in names]
    first = short_list(folders[:1])
    return (
        f"子目錄自帶 .git，裡面的檔案不會進入提交：{short_list(folders)}。"
        f"請刪除 {first}/.git（已經提交過的先執行 git rm --cached {first}），"
        "再重新加入檔案並提交。"
    )
