"""Project-serialized integration into the checked-out target branch."""

import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from time import sleep

from agent_org.config import Project
from agent_org.runner.worktree import (
    SLOW_GIT_SECONDS,
    SandboxCleanup,
    Worktree,
    card_lock,
    git,
    short_list,
)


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


def _checked_out(project: Project) -> str:
    head = git(project.repo, "symbolic-ref", "--quiet", "HEAD", check=False).stdout
    return head.strip().removeprefix("refs/heads/")


def _require_default_branch(project: Project) -> None:
    if _checked_out(project) != project.default_branch:
        raise MergeBlocked(
            f"目標 repo 目前不在預設分支 {project.default_branch}，無法合併。"
            f"請切回 {project.default_branch}，再解除封鎖。"
        )


def target_head(project: Project) -> str:
    _require_default_branch(project)
    directory = Path(git(project.repo, "rev-parse", "--absolute-git-dir").stdout.strip())
    if any((directory / operation).exists() for operation in (
        "MERGE_HEAD",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
        "rebase-merge",
        "rebase-apply",
    )):
        raise MergeBlocked(
            "目標 repo 有還沒完成的 merge、rebase 或 cherry-pick。請先完成或放棄它，再解除封鎖。"
        )
    dirty = git(
        project.repo,
        "status",
        "--porcelain",
        "-z",
        "--no-renames",
        "--untracked-files=all",
        "--ignore-submodules=none",
        timeout=SLOW_GIT_SECONDS,
    ).stdout
    if dirty:
        names = [entry[3:] for entry in dirty.split("\0") if entry]
        raise MergeBlocked(
            f"目標 repo 有未提交的變更：{short_list(names)}。請先提交、還原或移走，再解除封鎖。"
        )
    return git(project.repo, "rev-parse", "HEAD").stdout.strip()


def rebase(worktree: Worktree, base: str, target: str) -> None:
    """Put the card's commits on top of the default branch, or merge it if they contain merges."""
    # The user may have no git identity. A rebase keeps the authors.
    identity = ("-c", "user.name=Agent Org Runner", "-c", "user.email=runner@agent-org.invalid")
    if git(worktree.path, "rev-list", "--merges", "--max-count=1", f"{base}..HEAD").stdout:
        # Rebasing would drop the merge and bring back the conflicts that it resolved.
        result = git(
            worktree.path, *identity, "merge", "--no-edit", "--no-autostash", target,
            check=False, timeout=SLOW_GIT_SECONDS,
        )
        abort = ("merge", "--abort")
    else:
        result = git(
            worktree.path, *identity, "rebase", "--no-autostash", "--onto", target, base,
            check=False, timeout=SLOW_GIT_SECONDS,
        )
        abort = ("rebase", "--abort")
    if result.returncode == 0:
        return
    names = git(worktree.path, "diff", "--name-only", "--diff-filter=U", "-z").stdout
    files = [name for name in names.split("\0") if name]
    git(worktree.path, *abort, check=False, timeout=SLOW_GIT_SECONDS)
    if not files:
        raise MergeBlocked(f"無法把成果移到最新的預設分支：{git_reason(result)}")
    branch = worktree.project.default_branch
    raise MergeConflict(
        f"與預設分支 {branch} 衝突：{short_list(files)}。下次執行開始時，"
        f"{branch} 會先合併到一半，衝突標記留在這些檔案裡。"
        "二進位檔沒有標記，要換成正確的內容。"
        "請解決衝突、確認測試通過後提交；不能執行 git commit 時，把檔案改好即可。"
        f"也可以先 git merge --abort，再自己把卡片分支 rebase 到 refs/heads/{branch}。"
    )


def fast_forward(worktree: Worktree, candidate: str) -> None:
    project = worktree.project
    # `git merge` moves whichever branch is checked out, so look right before and after it.
    _require_default_branch(project)
    result = git(
        project.repo, "merge", "--ff-only", "--no-autostash",
        # Without it, git silently replaces ignored files such as .env.
        "--no-overwrite-ignore", candidate,
        check=False, timeout=SLOW_GIT_SECONDS,
    )
    if worktree.merged(candidate):
        return
    if result.returncode:
        raise MergeBlocked(
            f"目標 repo 拒絕合併：{git_reason(result)}。"
            "請先移走或備份提到的檔案，再解除封鎖；成果仍在卡片分支。"
        )
    branch = _checked_out(project) or "沒有分支的狀態"
    before = git(project.repo, "rev-parse", "--short", "ORIG_HEAD", check=False).stdout.strip()
    raise MergeBlocked(
        f"合併時目標 repo 剛好被切換到 {branch}，成果進了 {branch}，沒有進入 {project.default_branch}。"
        f"不需要的話，在 {branch} 執行 git reset --keep {before} 還原。"
        f"請切回 {project.default_branch}，再解除封鎖。"
    )


def git_reason(result: subprocess.CompletedProcess[str]) -> str:
    lines = (result.stderr or result.stdout).split("\n")
    text = " ".join(line.strip() for line in lines if not line.startswith("hint:"))
    return text.strip()[:500] or f"git 結束代碼 {result.returncode}"


def restore_branch(
    worktree: Worktree, original: str, keep: Path, *,
    sandbox_cleanup: SandboxCleanup | None = None,
) -> None:
    """Put the card branch back on the checked commit, rebuilding a damaged checkout.

    Uncommitted files are copied to ``keep`` first. If that fails, nothing is deleted.
    """
    worktree.recover(sandbox_cleanup=sandbox_cleanup)
    worktree.keep_pending(keep)
    try:
        worktree.abort_rebase()
        if not worktree.pending():
            if worktree.head() != original:
                git(worktree.path, "reset", "--keep", original, timeout=SLOW_GIT_SECONDS)
            return
    except (ValueError, subprocess.CalledProcessError):
        pass  # Rebuild it. The commits are safe in the repository.
    worktree.cleanup(sandbox_cleanup=sandbox_cleanup)
    git(worktree.project.repo, "update-ref", f"refs/heads/{worktree.branch}", original)
    worktree.recover(sandbox_cleanup=sandbox_cleanup)
