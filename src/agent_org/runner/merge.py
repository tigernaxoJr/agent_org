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
    initialized_submodules,
    short_list,
    submodule_paths,
    update_submodules,
)


class MergeBlocked(ValueError):
    """The target checkout needs attention before merging."""


class MergeConflict(ValueError):
    """Rebase could not integrate the card's changes."""


class SubmoduleUpdateBlocked(MergeBlocked):
    """The target moved, but its submodules could not be updated."""

    def __init__(self, detail: str) -> None:
        super().__init__(
            "成果已套用，但專案的子模組更新尚未確認。請在專案資料夾修正問題，"
            "執行 git submodule update --checkout --recursive，再重新開始這個任務。"
            f"技術訊息：{detail}"
        )


@contextmanager
def project_merge_lock(runtime: Path, project: Project) -> Iterator[None]:
    # Key by checkout so aliases for the same target also serialize.
    key = sha256(str(project.repo.resolve()).casefold().encode("utf-8", "surrogateescape")).hexdigest()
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
            f"專案資料夾目前未使用指定的更新目標「{project.default_branch}」，成果尚未套用。"
            f"請在專案資料夾切回「{project.default_branch}」，再重新開始這個任務。"
        )


def target_head(project: Project) -> str:
    _require_default_branch(project)
    directory = Path(git(project.repo, "rev-parse", "--absolute-git-dir", preserve_paths=True).stdout.strip())
    if any((directory / operation).exists() for operation in (
        "MERGE_HEAD",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
        "rebase-merge",
        "rebase-apply",
    )):
        raise MergeBlocked(
            "專案資料夾有一項尚未完成的版本操作。請先完成或取消該操作，再重新開始這個任務。"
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
        preserve_paths=True,
    ).stdout
    if dirty:
        names = [entry[3:] for entry in dirty.split("\0") if entry]
        raise MergeBlocked(
            f"專案資料夾有尚未存入版本紀錄的變更：{short_list(names)}。"
            "請先儲存這些變更、還原或移走檔案，再重新開始這個任務。"
        )
    return git(project.repo, "rev-parse", "HEAD").stdout.strip()


def rebase(worktree: Worktree, base: str, target: str) -> None:
    """Put the card's commits on top of the default branch, or merge it if they contain merges."""
    # The user may have no git identity. A rebase keeps the authors.
    identity = ("-c", "user.name=Agent Org Runner", "-c", "user.email=runner@agent-org.invalid")
    if git(worktree.path, "rev-list", "--merges", "--max-count=1", f"{base}..HEAD").stdout:
        # Rebasing would drop the merge and bring back the conflicts that it resolved.
        result = git(
            worktree.path, *identity, "merge", "--no-gpg-sign", "--no-edit", "--no-autostash", target,
            check=False, timeout=SLOW_GIT_SECONDS,
        )
        abort = ("merge", "--abort")
    else:
        result = git(
            worktree.path, *identity, "rebase", "--no-gpg-sign", "--no-autostash", "--onto", target, base,
            check=False, timeout=SLOW_GIT_SECONDS,
        )
        abort = ("rebase", "--abort")
    if result.returncode == 0:
        return
    names = git(worktree.path, "diff", "--name-only", "--diff-filter=U", "-z", preserve_paths=True).stdout
    files = [name for name in names.split("\0") if name]
    git(worktree.path, *abort, check=False, timeout=SLOW_GIT_SECONDS)
    if not files:
        raise MergeBlocked(f"無法把成果套用到專案的最新版本。技術訊息：{git_reason(result)}")
    branch = worktree.project.default_branch
    raise MergeConflict(
        f"成果和專案最新版本「{branch}」的檔案有衝突：{short_list(files)}。"
        "下次執行會準備好兩邊的內容。請檢查這些檔案，決定要保留的內容，再執行測試。"
        "非文字檔須換成正確的版本，檔案內不會顯示衝突標記。"
        "測試通過後可將變更存入版本紀錄，或將修好的檔案留給系統儲存。"
        f"若要手動重新整合，可先執行 git merge --abort，再將任務分支 rebase 到 refs/heads/{branch}。"
    )


def fast_forward(worktree: Worktree, candidate: str, modules: set[str]) -> None:
    project = worktree.project
    # `git merge` moves whichever branch is checked out, so look right before and after it.
    _require_default_branch(project)
    result = git(
        project.repo, "-c", "submodule.recurse=false", "merge", "--ff-only", "--no-autostash",
        # Without it, git silently replaces ignored files such as .env.
        "--no-overwrite-ignore", candidate,
        check=False, timeout=SLOW_GIT_SECONDS,
    )
    if worktree.merged(candidate):
        try:
            update_submodules(project.repo, modules)
        except (OSError, subprocess.SubprocessError) as error:
            detail = git_reason(error) if isinstance(error, subprocess.CalledProcessError) else str(error)
            raise SubmoduleUpdateBlocked(detail) from error
        return
    if result.returncode:
        raise MergeBlocked(
            "目前無法更新專案，成果仍保存在這個任務的工作版本。"
            f"請先處理技術訊息指出的問題，再重新開始這個任務。技術訊息：{git_reason(result)}"
        )
    branch = _checked_out(project) or "未選定的版本"
    before = git(project.repo, "rev-parse", "--short", "ORIG_HEAD", check=False).stdout.strip()
    raise MergeBlocked(
        f"套用成果時專案剛好被切換，成果進了 {branch}。原本的更新目標是「{project.default_branch}」。"
        f"若要撤回這次套用，請在 {branch} 執行 git reset --keep {before} 還原。"
        f"請切回「{project.default_branch}」，再重新開始這個任務。"
    )


def git_reason(result: subprocess.CompletedProcess[str] | subprocess.CalledProcessError) -> str:
    lines = "\n".join(output for output in (result.stderr, result.stdout) if output).split("\n")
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
                modules = initialized_submodules(worktree.path)
                git(worktree.path, "reset", "--keep", original, timeout=SLOW_GIT_SECONDS)
                if modules:
                    update_submodules(worktree.path, modules & submodule_paths(worktree.path))
            return
    except (ValueError, subprocess.CalledProcessError):
        pass  # Rebuild it. The commits are safe in the repository.
    worktree.cleanup(sandbox_cleanup=sandbox_cleanup)
    git(worktree.project.repo, "update-ref", f"refs/heads/{worktree.branch}", original)
    worktree.recover(sandbox_cleanup=sandbox_cleanup)
