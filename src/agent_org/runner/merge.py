"""Project-serialized integration into the checked-out target branch."""

from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from time import sleep

from agent_org.config import Project
from agent_org.runner.worktree import Worktree, card_lock, git


class MergeBlocked(ValueError):
    """The target checkout needs attention before merging."""


class MergeConflict(ValueError):
    """Rebase could not integrate the card's changes."""


@contextmanager
def project_merge_lock(runtime: Path, project: Project) -> Iterator[None]:
    # Key by checkout so aliases for the same target also serialize.
    key = sha256(str(project.repo.resolve()).casefold().encode()).hexdigest()
    while True:
        with card_lock(runtime / "merge", key) as acquired:
            if acquired:
                yield
                return
        sleep(0.1)


def target_head(project: Project) -> str:
    branch = git(project.repo, "symbolic-ref", "-q", "HEAD", check=False)
    if branch.stdout.strip() != f"refs/heads/{project.default_branch}":
        raise MergeBlocked(
            f"Target repo must be on default branch {project.default_branch}"
        )
    if git(
        project.repo,
        "status",
        "--porcelain",
        "--untracked-files=all",
        "--ignore-submodules=none",
    ).stdout:
        raise MergeBlocked("Target repo has uncommitted changes")
    for operation in (
        "MERGE_HEAD",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
        "rebase-merge",
        "rebase-apply",
    ):
        path = git(
            project.repo, "rev-parse", "--path-format=absolute", "--git-path", operation
        )
        if Path(path.stdout.strip()).exists():
            raise MergeBlocked("Target repo has an unfinished Git operation")
    return git(project.repo, "rev-parse", "HEAD").stdout.strip()


def abort_rebase(worktree: Worktree) -> None:
    for name in ("rebase-merge", "rebase-apply"):
        path = git(
            worktree.path, "rev-parse", "--path-format=absolute", "--git-path", name
        )
        if Path(path.stdout.strip()).exists():
            git(worktree.path, "rebase", "--abort")
            return


def rebase(worktree: Worktree, base: str, target: str) -> None:
    result = git(
        worktree.path, "rebase", "--no-autostash", "--onto", target, base, check=False
    )
    if result.returncode == 0:
        return
    names = git(worktree.path, "diff", "--name-only", "--diff-filter=U", "-z").stdout
    files = ", ".join(name for name in names.split("\0") if name)
    abort_rebase(worktree)
    if files:
        raise MergeConflict(f"Rebase conflict in: {files[:500]}")
    raise MergeConflict("Rebase failed before integration")


def restore_branch(worktree: Worktree, original: str) -> None:
    abort_rebase(worktree)
    head = worktree.head()
    dirty = git(worktree.path, "status", "--porcelain", "--untracked-files=all").stdout
    if dirty:
        # Initial checks left a clean branch. Dispose of files produced by the rerun.
        worktree.cleanup()
        git(
            worktree.project.repo,
            "update-ref",
            f"refs/heads/{worktree.branch}",
            original,
            head,
        )
        worktree.prepare()
    elif head != original:
        git(worktree.path, "reset", "--keep", original)
