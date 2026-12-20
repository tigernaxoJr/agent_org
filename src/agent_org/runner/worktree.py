"""Provision and check a card's linked worktree."""

import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from agent_org.config import Project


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


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ("git", "-C", str(repo), *args),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=check,
        timeout=30,
    )


@contextmanager
def card_lock(runtime: Path, card_id: str) -> Iterator[bool]:
    """Keep worktree operations exclusive across Runner processes."""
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
        yield True
        # Closing the descriptor releases the OS lock, including on exceptions.


@dataclass(frozen=True)
class Worktree:
    project: Project
    path: Path
    branch: str
    runtime: Path

    @classmethod
    def for_card(cls, project: Project, runtime: Path, card_id: str) -> "Worktree":
        card_id = safe_component(card_id)
        runtime = runtime.resolve()
        root = runtime / "worktrees"
        path = root / card_id
        if root.is_symlink() or path.resolve() != path:
            raise ValueError(
                f"Worktree path redirected outside its expected location: {path}"
            )
        if path.is_relative_to(project.repo) or project.repo.is_relative_to(path):
            raise ValueError("Worktree and target repo must be separate")
        return cls(project, path, f"org/{card_id}", runtime)

    def _verify_link(self) -> None:
        if not (self.path / ".git").is_file() or self.path.is_symlink():
            raise ValueError(f"Expected a linked worktree at {self.path}")
        target = git(
            self.project.repo, "rev-parse", "--path-format=absolute", "--git-common-dir"
        )
        linked = git(
            self.path, "rev-parse", "--path-format=absolute", "--git-common-dir"
        )
        if (
            Path(target.stdout.strip()).resolve()
            != Path(linked.stdout.strip()).resolve()
        ):
            raise ValueError(f"Worktree belongs to another repository: {self.path}")

    def prepare(self) -> str:
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            branch_ref = f"refs/heads/{self.branch}"
            exists = git(
                self.project.repo,
                "show-ref",
                "--verify",
                "--quiet",
                branch_ref,
                check=False,
            )
            args = (
                (str(self.path), self.branch)
                if exists.returncode == 0
                else (
                    "-b",
                    self.branch,
                    str(self.path),
                    f"refs/heads/{self.project.default_branch}",
                )
            )
            git(self.project.repo, "worktree", "add", *args)
        self._verify_link()
        return self.head()

    def head(self) -> str:
        if (
            git(
                self.path, "symbolic-ref", "--short", "HEAD", check=False
            ).stdout.strip()
            != self.branch
        ):
            raise ValueError(f"Expected checked-out branch {self.branch}")
        return git(self.path, "rev-parse", "HEAD").stdout.strip()

    def original_base(self, head: str, earlier: Iterable[str | None]) -> str:
        """Return the first earlier base that is an ancestor of ``head``, else ``head``."""
        for base in earlier:
            if base:
                ancestor = git(
                    self.path, "merge-base", "--is-ancestor", base, head, check=False
                )
                return base if ancestor.returncode == 0 else head
        return head

    def commit_pending(self, message: str) -> bool:
        """Commit leftover changes on behalf of an executor that cannot write ``.git``.

        Some sandboxes make the git directory read-only, so the executor can edit files
        but not commit. The Runner records those edits on the card branch instead.
        """
        self._verify_link()
        self.head()
        status = git(self.path, "status", "--porcelain", "--untracked-files=all").stdout
        if not any(line[3:].split("/")[0] != ".org-outbox" for line in status.splitlines()):
            return False
        git(self.path, "add", "-A", "--", ".", ":(exclude).org-outbox")
        if git(self.path, "diff", "--cached", "--quiet", check=False).returncode == 0:
            return False
        git(
            self.path, "-c", "user.name=Agent Org Runner",
            "-c", "user.email=runner@agent-org.invalid", "commit", "--quiet", "-m", message,
        )
        return True

    def verify_commit(self, base_head: str) -> str:
        self._verify_link()
        head = self.head()
        if (
            head == base_head
            or git(
                self.path, "merge-base", "--is-ancestor", base_head, head, check=False
            ).returncode
        ):
            raise ValueError(f"Expected a new commit descended from {base_head}")
        if git(self.path, "status", "--porcelain", "--untracked-files=all").stdout:
            raise ValueError("Worktree contains uncommitted changes")
        return head

    def target_instructions(self, baseline: str) -> str:
        result = git(self.path, "show", f"{baseline}:AGENTS.md", check=False)
        return result.stdout if result.returncode == 0 else ""

    def verify_read_only(self, baseline: str) -> None:
        self._verify_link()
        if (
            self.head() != baseline
            or git(self.path, "status", "--porcelain", "--untracked-files=all").stdout
        ):
            raise ValueError("A read-only run changed the branch or worktree")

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

    def cleanup(
        self, *, sandbox_cleanup: Callable[[Path, str], bool] | None = None
    ) -> None:
        self._check_cleanup_path()
        if not self.path.exists():
            return
        if self._registered():
            self._verify_link()
            result = git(
                self.project.repo, "worktree", "remove", "--force", os.fspath(self.path),
                check=False,
            )
            if result.returncode == 0:
                return
            if self._registered():
                result.check_returncode()
        if self.path.exists():
            self._verify_orphan()
            # Git for Windows can unregister the worktree before deletion fails.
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
        git(self.project.repo, "worktree", "prune")

    def _registered(self) -> bool:
        listing = git(self.project.repo, "worktree", "list", "--porcelain", "-z")
        return any(
            Path(field.removeprefix("worktree ")) == self.path
            for field in listing.stdout.split("\0")
            if field.startswith("worktree ")
        )

    def _verify_orphan(self) -> None:
        marker = self.path / ".git"
        if not marker.exists() and not marker.is_symlink():
            return
        if marker.is_file() and not marker.is_symlink():
            pointer = marker.read_text(encoding="utf-8", errors="replace").strip()
            if pointer.startswith("gitdir: "):
                admin = (self.path / pointer.removeprefix("gitdir: ")).resolve()
                common = git(
                    self.project.repo, "rev-parse", "--path-format=absolute",
                    "--git-common-dir",
                )
                worktrees = Path(common.stdout.strip()).resolve() / "worktrees"
                if admin.parent == worktrees and not admin.exists():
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
