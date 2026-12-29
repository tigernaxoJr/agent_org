"""Claim, execute, and independently verify queued work."""

import json
import logging
import os
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from dataclasses import asdict, replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep, time
from typing import Any, Literal, TypedDict, cast

from jsonschema import ValidationError
from yaml import YAMLError

from agent_org import api, artifacts, cortex
from agent_org.adapters import _process
from agent_org.adapters.base import (
    Capability,
    PhaseSplitMethod,
    RunError,
    RunRequest,
    RunResult,
    Usage,
)
from agent_org.adapters.outbox import save_reply_messages
from agent_org.adapters.registry import AdapterRegistry
from agent_org.attachments import (
    INPUTS_DIRECTORY,
    cleanup_expired,
    format_inputs_prompt,
    stage_inputs,
)
from agent_org.board import (
    MAX_FREE_REQUEUES,
    Board,
    Card,
    InvalidTransition,
    RunLog,
    TemporaryFailure,
)
from agent_org.config import (
    Project,
    RunnerConfig,
    load_effective_projects,
    load_max_concurrency,
    projects_file,
)
from agent_org.index import KnowledgeIndex
from agent_org.library import GUIDE, Library, tool_names
from agent_org.mcp_server import mcp_command
from agent_org.runner import handoff as earlier_results
from agent_org.runner.merge import (
    MergeBlocked,
    MergeConflict,
    SubmoduleUpdateBlocked,
    fast_forward,
    project_merge_lock,
    rebase,
    restore_branch,
    target_head,
)
from agent_org.runner.outbox import archive, board_snapshot, ingest, snapshot_section
from agent_org.runner.prompt import fixed_prefix, load_skills, task_prompt
from agent_org.runner.providers import (
    ProviderRouter,
    Route,
    profile_directory,
    reads_web_pages,
)
from agent_org.runner.sessions import execute_session
from agent_org.runner.tools import run_pending
from agent_org.runner.verification import (
    REVIEW_INSTRUCTIONS,
    check_commands,
    keep_artifacts,
    prepare_artifacts,
    restore_artifacts,
    restore_delivery_folder,
    review_evidence,
    review_input,
    review_result,
    validate_artifacts,
    verify_scope,
)
from agent_org.runner.worktree import (
    CommitBlocked,
    Worktree,
    card_lock,
    git,
    initialized_submodules,
    safe_component,
    short_list,
    submodule_paths,
    update_submodules,
)
from agent_org.settings import SettingsStore, role_folders
from agent_org.state import Session

LOG = logging.getLogger(__name__)
POLL_SECONDS = 1
SWEEP_SECONDS = 60
CLEANUP_SECONDS = 6 * 3600
_BUDGET_HOLDS = frozenset({"card_token_budget", "daily_token_budget"})
# A running card renews its leases, so they only need to outlast a stalled Runner.
LEASE_SECONDS = 600
RENEW_SECONDS = 30
REVIEW_ATTEMPTS = 3
_REVIEW_FAILED = "獨立審查沒有正常完成。你可以看過成果後直接通過，或重新開始，讓 AI 再審查一次。"
_ENDED = frozenset({"done", "blocked", "cancelled"})
_SEARCH_ONLY = (
    "You can search the web in this session but not open a page. Do not present a search "
    "summary as a page you have read. If the card cannot be finished without reading a page, "
    "submit it as blocked and name the page.\n"
)
ISOLATION = frozenset({Capability.WORKSPACE_WRITE_SANDBOX, Capability.MCP_STDIO})


_EXPECTED = (OSError, ValueError, TypeError, YAMLError, sqlite3.Error, subprocess.SubprocessError)


class CheckTimeout(RuntimeError):
    """A check did not end in time, which says nothing about the work."""


class _Interrupted(Exception):
    """The user chose to close without waiting for running work."""


class _PhaseLog(TypedDict):
    explore_tokens: dict[str, int | None] | None
    modify_tokens: dict[str, int | None] | None
    first_edit_at: float | None
    phase_split_method: PhaseSplitMethod
    exploration_usage: dict[str, int | None] | None
    modification_usage: dict[str, int | None] | None


def _phase_log(result: RunResult) -> _PhaseLog:
    split = result.phase_split
    measured = split.method != "unavailable" and result.exploration_usage is not None
    explore = asdict(result.exploration_usage) if result.exploration_usage else None
    modify = asdict(result.modification_usage) if result.modification_usage else None
    return {
        "explore_tokens": explore if measured else None,
        "modify_tokens": modify if measured else None,
        "first_edit_at": split.first_edit_at,
        "phase_split_method": split.method if measured else "unavailable",
        "exploration_usage": None if measured else explore,
        "modification_usage": None if measured else modify,
    }


def headless_log(
    route: Route, role: dict[str, Any], result: RunResult, *,
    model_tier: Any = None, revision: str | None = None, directory: Path | None = None,
    retrieval: Iterable[dict[str, Any]] = (),
) -> RunLog:
    usage = result.usage or Usage()
    return RunLog(
        role_version=role["version"],
        skill_commit_sha=revision,
        exit_code=result.exit_code,
        artifact_path=str(directory) if directory else None,
        provider=route.adapter.provider,
        profile=route.profile,
        model=result.model or (route.model.name if route.model else None),
        effort=route.model.effort if route.model else None,
        model_tier=model_tier or role["routing"]["model_tier"],
        cli_version=route.cli_version,
        session_id=result.session_id,
        resumed=result.resumed,
        forked=result.forked,
        cached_input_tokens=usage.cached_input_tokens,
        uncached_input_tokens=usage.uncached_input_tokens,
        output_tokens=usage.output_tokens,
        **_phase_log(result),
        retrieval=(*retrieval, *result.retrieval),
        read_only=route.report_only,
        error_kind=result.error,
    )


def _summary(text: str) -> str:
    return " ".join(text[-4000:].split())[-1000:]


def _unsure(reason: str) -> dict[str, str]:
    return {"status": "unsure", "reason": reason}


def _ended(directory: Path) -> str:
    """Why the CLI of a run ended, or an empty text if it left no word."""
    for name in ("failure.txt", "stderr.log"):
        with suppress(OSError):
            return _summary((directory / name).read_text(encoding="utf-8"))
    return ""


def _give_up(reason: Literal["auth", "quota"], route: Route, directory: Path) -> str:
    """What a person has to do when a CLI turns the same card down again and again."""
    account = f"{route.adapter.provider}/{route.profile}"
    advice = (
        f"{account} 的登入已失效。請到帳號頁重新登入" if reason == "auth"
        else f"{account} 的額度用完了。請等額度恢復，或到職位頁改用其他服務"
    )
    return f"{advice}，再重新開始這個任務（已經連續 {MAX_FREE_REQUEUES + 1} 次不能執行）。\n{_ended(directory)}"


def _wip(card: Card) -> str:
    return f"WIP {card['id']}: {card['title']}"


def _run_error(error: Exception) -> str:
    if isinstance(error, FileNotFoundError) and error.filename:
        return f"找不到檔案 {short_list([os.fsdecode(error.filename)])}"
    if isinstance(error, subprocess.CalledProcessError):
        return _summary(error.stderr or error.stdout or str(error))
    return _summary(str(error).encode("utf-8", "replace").decode("utf-8")) or type(error).__name__


def _write_log(path: Path, text: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", errors="replace")
    except OSError as error:
        # The result matters more than its log.
        LOG.warning("Could not write %s: %s", path, error)


def _persist[T](write: Callable[[], T]) -> T:
    """Save a finished run even if another process holds the database for a while."""
    for delay in (1, 2, 5, 10, 20):
        try:
            return write()
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode & 0xFF not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
            LOG.warning("The database is busy; trying again in %s seconds", delay)
        sleep(delay)
    return write()


def executor_handoff(past_runs: list[dict[str, Any]], route: Route) -> str | None:
    """Summary of the last submitted run if it ran under another login.

    Sessions belong to one provider/profile (one subscription) and are never
    shared; a change of provider or profile hands off through the summary.
    """
    previous = next((row for row in reversed(past_runs) if row["submission"]), None)
    if previous is None:
        return None
    if (previous["provider"], previous["profile"]) == (
        route.adapter.provider,
        route.profile,
    ):
        return None
    return cast(str, previous["submission"]["summary"])


class Runner:
    def __init__(
        self,
        root: Path,
        config_path: Path,
        config: RunnerConfig,
        registry: AdapterRegistry,
        *,
        projects_path: Path | None = None,
    ) -> None:
        self.root = root.resolve()
        self.config_path = config_path.resolve()
        self.config = config
        self.limits = config.limits
        self._interrupted = Event()
        self._wake = Event()
        self._errors: dict[str, str] = {}
        self._running: dict[str, Card] = {}
        # Runs whose executor has started, so that running them again is not free.
        self._started: set[str] = set()
        self._review_errors: dict[str, int] = {}
        self.store = Board.from_config(config)
        self.index = KnowledgeIndex(config.runtime_root)
        self.router = ProviderRouter(self.root, config, registry, store=self.store)
        # A projects.yaml beside an alternate --config lets deployments keep
        # their own (private) project paths outside the org repo.
        self.projects_path = projects_path or projects_file(self.root, self.config_path)
        self._settings = SettingsStore.for_config(self.config_path)
        self.library = Library(self.root, self.config_path)
        self._tools: Thread | None = None
        self.projects: dict[str, Project] = load_effective_projects(
            self.root, self.config_path, projects_path=self.projects_path,
        )
        self._projects_stamp: tuple[int | None, tuple[int, int, int, int] | None] = (
            self.projects_path.stat().st_mtime_ns if self.projects_path.is_file() else None,
            self._settings.stamp(),
        )
        self._roles_stamp = self._read_roles_stamp()
        self._cleanup_at = 0.0
        revision = git(
            self.root,
            "-c",
            f"safe.directory={self.root.as_posix()}",
            "rev-parse",
            "HEAD",
            check=False,
        )
        self.revision = revision.stdout.strip() if revision.returncode == 0 else None

    def interrupt(self) -> None:
        """Stop running commands now. Their cards go back in the queue without a penalty."""
        self._interrupted.set()
        self._wake.set()

    def _log_once(self, topic: str, error: Exception, note: str = "") -> None:
        """Log a repeating problem only when it is new or changes."""
        detail = _run_error(error)
        if self._errors.get(topic) != detail:
            self._errors[topic] = detail
            LOG.warning(
                "%s%s: %s", topic, note, detail, exc_info=not isinstance(error, _EXPECTED)
            )

    def _attempt(self, topic: str, action: Callable[[], object]) -> bool:
        """Keep one failure from ending the Runner or stopping unrelated work."""
        try:
            action()
        except Exception as error:  # noqa: BLE001 - the next pass tries again
            self._log_once(topic, error)
            return False
        self._errors.pop(topic, None)
        return True

    def _cards(self, *, reconsider_capacity: bool = False) -> Iterable[Card]:
        for card in self.store.list(state="in_review"):
            yield card
        if not self.store.is_stopped():
            now = time()
            for card in self.store.startable():
                if (
                    card.get("kind", "task") == "task"
                    and card["dispatch_hold"] not in _BUDGET_HOLDS
                    and (
                        reconsider_capacity
                        or (
                            not card["waiting_capacity"]
                            and not card["dispatch_hold"]
                        )
                        or (
                            card["capacity_reset_at"] is not None
                            and card["capacity_reset_at"] <= now
                        )
                    )
                ):
                    yield card

    def _sandbox_cleanup(self, parent: Path, card_id: str) -> bool:
        latest: dict[str, Any] = next(
            (
                row for row in reversed(self.store.runs_for_card(card_id))
                if row.get("provider")
            ),
            {},
        )
        preferred = latest.get("provider")
        providers = dict.fromkeys(
            provider for provider in (preferred, *self.router.enabled, "fake") if provider
        )
        for provider in providers:
            adapter = self.router.registry.get(provider)
            if adapter is None:
                continue
            _, capabilities = self.router.enabled.get(
                provider,
                (None, adapter.capabilities if provider == "fake" else frozenset()),
            )
            if Capability.SANDBOX_CLEANUP in capabilities:
                profile = latest.get("profile") if provider == preferred else None
                adapter.sandbox_cleanup(
                    parent, card_id,
                    config_dir=profile_directory(
                        self.config.runtime_root, provider, profile or "default"
                    ),
                )
                return True
        return False

    def _worktree(self, project: Project, card: Card) -> Worktree:
        return Worktree.for_card(
            project, self.config.runtime_root, card["id"], card.get("branch")
        )

    def _choose_branch(self, card: Card, worktree: Worktree) -> Worktree:
        """Use org/<id>, unless the repository has that branch from an earlier runtime."""
        card_id = card["id"]
        if card.get("branch"):
            return worktree
        branch = worktree.branch
        if not any(row["base_head"] for row in self.store.runs_for_card(card_id)):
            if worktree.path.exists():
                self._cleanup(worktree, save=f"WIP {card_id}: left by an earlier runtime")
                if worktree.path.exists():
                    raise ValueError(
                        f"請將執行資料下的 worktrees/{card_id} 移到別處保留先前的成果，再重新開始這個任務。"
                    )
            if worktree.branch_exists():
                created = self.store.history(card_id)[0]["occurred_at"]
                code = sha256(f"{self.config.runtime_root}\n{created}".encode()).hexdigest()
                branch = f"{branch}-{code[:6]}"
        self.store.set_branch(card_id, card["run_id"], branch)
        return replace(worktree, branch=branch)

    def _cleanup(
        self, worktree: Worktree, merged_sha: str | None = None, *,
        report_base: str | None = None, save: str | None = None, abandoned: bool = False,
    ) -> None:
        """Remove a finished card's worktree, after committing unfinished work as ``save``."""
        if merged_sha and worktree.project.keep_merged_worktree:
            return

        def remove() -> None:
            if save:
                worktree.save_work(save, abandoned=abandoned)
            worktree.cleanup(sandbox_cleanup=self._sandbox_cleanup)
            tip = report_base or (merged_sha if not worktree.project.keep_merged_branch else None)
            if tip:
                worktree.delete_merged_branch(tip)

        self._attempt(f"Worktree cleanup will be retried for {worktree.path}", remove)

    def _block(self, card: Card, worktree: Worktree, reason: str, *, keep_worktree: bool = False) -> None:
        """Hand a card in review to a person. The branch keeps all of its work."""
        self.store.block_review(card["id"], card["run_id"], reason=reason)
        self._index_card(card["id"])
        if not keep_worktree:
            self._cleanup(worktree, save=_wip(card))

    def _role_name(self, role_id: str) -> str:
        try:
            entries = api.roles(self.root, self.config_path)
            return next(
                (str(row["title"]) for row in entries if isinstance(row, dict) and row.get("id") == role_id and row.get("title")),
                role_id,
            )
        except (OSError, TypeError, ValueError, YAMLError):
            return role_id

    def _index_card(self, card_id: str) -> None:
        try:
            self.index.update_card(self.store, card_id)
        except Exception:
            LOG.warning("Knowledge index update failed for %s", card_id, exc_info=True)

    def _renew(self, card: Card) -> None:
        until = time() + LEASE_SECONDS
        self.store.renew_lease(card["id"], card["run_id"], until)
        self.router.state.renew(card["run_id"], until)

    @contextmanager
    def _leases(self, card: Card) -> Iterator[None]:
        """Renew the leases of a running card, whatever else the Runner is doing."""
        run_id = card["run_id"]
        done = Event()

        def renew() -> None:
            while not done.wait(RENEW_SECONDS):
                self._attempt(
                    f"Could not renew the lease of {card['id']}", partial(self._renew, card)
                )

        self._running[run_id] = card
        Thread(target=renew, name=f"org-lease-{card['id']}", daemon=True).start()
        try:
            yield
        finally:
            done.set()
            self._running.pop(run_id, None)
            self._started.discard(run_id)

    @contextmanager
    def _path_lease(self, card: Card, project: Project, *, write: bool) -> Iterator[bool]:
        """Keep cards for the same files waiting until the work of this one is merged.

        In between, a card that only waits for its next check keeps the claim.
        """
        if not write:
            yield True
            return
        state = self.router.state
        card_id, run_id = card["id"], card["run_id"]
        acquired = state.acquire_paths(
            project.id, card_id, run_id, card["scope"]["paths"], time() + LEASE_SECONDS,
        )
        keep = False
        try:
            yield acquired
            if acquired and not self._interrupted.is_set():
                current = self.store.get(card_id)
                keep = bool(current and current["state"] == "in_review" and not current["dispatch_hold"])
        finally:
            if acquired and not keep:
                state.release_paths(project.id, card_id, run_id)

    def _reclaim(self, *, starting: bool = False) -> None:
        """Move on claimed cards that nobody runs. A running card holds its card lock."""
        def reclaim(card: Card) -> None:
            with card_lock(self.config.runtime_root, card["id"]) as locked:
                if locked:
                    self.router.state.release_run(card["run_id"])
                    self.store.reclaim(
                        card["id"], card["run_id"],
                        reason="dispatch_interrupted" if starting else "lease_expired",
                    )

        for card in self.store.list(state="claimed"):
            if starting or card["lease_expires_at"] <= time():
                self._attempt(f"Could not requeue {card['id']}", partial(reclaim, card))

    def _maintenance(self) -> None:
        # After the computer slept, these leases look expired although the runs continue.
        for card in list(self._running.values()):
            self._attempt(
                f"Could not renew the lease of {card['id']}", partial(self._renew, card)
            )
        self._attempt("Could not requeue abandoned cards", self._reclaim)
        self._attempt("Could not release path locks", self.router.state.reclaim_expired_paths)
        self._attempt(
            "Could not check token budgets", lambda: self.store.refresh_budget_holds(self.limits)
        )
        self._attempt("Could not look for finished worktrees", self._sweep)
        self._attempt("Could not index finished cards", lambda: self.index.update_finished(self.store))
        now = monotonic()
        if now >= self._cleanup_at:
            self._cleanup_at = now + CLEANUP_SECONDS
            self._attempt(
                "Could not clean expired attachments and artifacts",
                lambda: cleanup_expired(self.store),
            )

    def _sweep(self) -> None:
        """Clean up after finished cards.

        Starts from what is still on disk and in the repositories, so that the cost does
        not grow with the number of finished cards.
        """
        directory = self.config.runtime_root / "worktrees"
        if directory.is_dir():
            for name in os.listdir(directory):
                self._attempt(f"Could not check worktree {name}", partial(self._finish, name))
        for project in self.projects.values():
            self._attempt(
                f"Could not list the card branches of {project.id}",
                partial(self._sweep_branches, project),
            )

    def _sweep_branches(self, project: Project) -> None:
        listing = git(
            project.repo, "for-each-ref", "--format=%(objectname) %(refname:lstrip=2)",
            "refs/heads/org/",
        ).stdout
        for line in listing.splitlines():
            tip, _, branch = line.partition(" ")
            name = branch.removeprefix("org/")
            for card_id in dict.fromkeys((name, name.rpartition("-")[0])):
                card = self.store.get(card_id) if card_id else None
                if card and card["project"] == project.id and (card.get("branch") or f"org/{card_id}") == branch:
                    if card["state"] == "done":
                        run = self._last_execution(card_id)
                        report_base = run.get("base_head") if run.get("read_only") else None
                        if report_base == tip or (
                            run.get("merged_sha") == tip
                            and not (project.keep_merged_branch or project.keep_merged_worktree)
                        ):
                            self._finish(card_id)
                    break

    def _last_execution(self, card_id: str) -> dict[str, Any]:
        return next(
            (
                row for row in reversed(self.store.runs_for_card(card_id)) if row["phase"] == "execute"
            ),
            {},
        )

    def _finish(self, card_id: str) -> None:
        """Remove what a finished card left, unless something still uses it."""
        card = self.store.get(card_id)
        project = self.projects.get(card["project"]) if card else None
        if card is None or project is None or card["state"] not in _ENDED:
            return
        with card_lock(self.config.runtime_root, card_id) as locked:
            card = self.store.get(card_id)
            if locked and card and card["state"] in _ENDED:
                done = card["state"] == "done"
                run = self._last_execution(card_id)
                if not done and json.loads(run.get("merge_progress") or "{}").get("submodules_pending"):
                    return
                self._cleanup(
                    self._worktree(project, card),
                    run.get("merged_sha") if done else None,
                    report_base=run.get("base_head") if done and run.get("read_only") else None,
                    save=None if done else _wip(card),
                    abandoned=card["state"] == "cancelled",
                )

    def _reload_concurrency(self) -> bool:
        try:
            maximum = load_max_concurrency(self.config_path)
        except (OSError, ValueError, TypeError, YAMLError) as error:
            self._log_once(
                "Could not reload max_concurrency", error,
                f"; keeping {self.limits.max_concurrency}",
            )
            return False
        self._errors.pop("Could not reload max_concurrency", None)
        if maximum == self.limits.max_concurrency:
            return False
        self.limits = replace(self.limits, max_concurrency=maximum)
        return True

    def run_once(self) -> None:
        self._reload_concurrency()
        self._reload_projects()
        self._attempt("Could not check the providers", self.router.refresh)
        self._reclaim(starting=True)
        self._maintenance()
        self._attempt("Could not release scheduled tasks", self._release_schedules)
        self._attempt("Could not run scheduled tools", self._run_tools)
        with ThreadPoolExecutor(max_workers=self.limits.max_concurrency) as pool:
            for _ in pool.map(
                self._process_safely,
                [card["id"] for card in self._cards(reconsider_capacity=True)],
            ):
                pass

    def _reload_projects(self) -> bool:
        try:
            yaml_stamp = (
                self.projects_path.stat().st_mtime_ns if self.projects_path.is_file() else None
            )
            stamp = (yaml_stamp, self._settings.stamp())
            if stamp == self._projects_stamp:
                return False
            projects = load_effective_projects(
                self.root, self.config_path, projects_path=self.projects_path,
            )
        except (OSError, ValueError, TypeError, YAMLError, sqlite3.Error) as error:
            self._log_once("Could not reload projects", error)
            return False
        self.projects = projects
        self._projects_stamp = stamp
        self._errors.pop("Could not reload projects", None)
        return True

    def _read_roles_stamp(self) -> tuple[tuple[str, int], ...]:
        stamps: list[tuple[str, int]] = []
        for folder in role_folders(self.root, self.config_path).values():
            try:
                stamps.append((str(folder), (folder / "role.yaml").stat().st_mtime_ns))
            except OSError:
                continue
        return tuple(stamps)

    def _roles_changed(self) -> bool:
        stamp = self._read_roles_stamp()
        if stamp == self._roles_stamp:
            return False
        self._roles_stamp = stamp
        return True

    def _release_schedules(self) -> None:
        now = time()
        if self.store.schedules.needs_release(now):
            roles = {
                role["id"] for role in api.roles(self.root, self.config_path) if role["status"] == "active"
            }
            self.store.schedules.release_due(now, self.projects, roles)

    def _run_tools(self) -> None:
        run_pending(self.store, self.root, self.config_path)

    def _start_tools(self) -> None:
        """Tools may wait for a website, so they must not hold up dispatch."""
        if (self._tools is None or not self._tools.is_alive()) and self.store.schedules.pending_tools():
            self._tools = Thread(
                target=lambda: self._attempt("Could not finish scheduled tools", self._run_tools),
                name="org-tools", daemon=True,
            )
            self._tools.start()

    def run(self, shutdown: Event | None = None) -> None:
        """Observe commits with data_version, with a periodic lease/retry sweep."""
        active: dict[str, Future[bool]] = {}
        # Cards that could not start, with the state they were in. Looking again makes
        # sense once a run ends, at the next sweep, or when the card itself changes.
        deferred: dict[str, tuple[str, str | None]] = {}
        pool = ThreadPoolExecutor(max_workers=self.limits.max_concurrency)
        stopping, probed = Event(), Event()

        def probe() -> None:
            # A CLI that hangs must not hold up dispatch or closing.
            self._attempt("Could not check the providers", lambda: self.router.refresh(
                cancelled=lambda: stopping.is_set() or self._interrupted.is_set()
            ))
            probed.set()
            self._wake.set()

        probing: Thread | None = None
        ready = False
        version = -1
        started_at = monotonic()
        sweep_at = 0.0
        self._attempt("Could not requeue abandoned cards", lambda: self._reclaim(starting=True))
        try:
            with self.store.watch() as watch:
                while shutdown is None or not shutdown.is_set():
                    self._wake.clear()
                    try:
                        reloaded = self._reload_concurrency()
                        projects_changed = self._reload_projects()
                        roles_changed = self._roles_changed()
                        self._attempt("Could not release scheduled tasks", self._release_schedules)
                        self._attempt("Could not run scheduled tools", self._start_tools)
                        if reloaded:
                            pool.shutdown(wait=False)
                            pool = ThreadPoolExecutor(max_workers=self.limits.max_concurrency)
                        now = monotonic()
                        sweep_due = now >= sweep_at
                        if sweep_due:
                            sweep_at = now + SWEEP_SECONDS
                            if probing is None or not probing.is_alive():
                                probing = Thread(target=probe, name="org-probe", daemon=True)
                                probing.start()
                            self._maintenance()
                        reconsider = sweep_due or probed.is_set() or projects_changed or roles_changed
                        # Without any probe result, every card would seem to lack capacity.
                        ready = ready or probed.is_set() or now >= started_at + SWEEP_SECONDS
                        probed.clear()
                        finished = [id for id, future in active.items() if future.done()]
                        moved = [active.pop(card_id).result() for card_id in finished]
                        if any(moved) or reconsider or reloaded or projects_changed:
                            deferred.clear()
                        revision = watch.execute("PRAGMA data_version").fetchone()[0]
                        if ready and (
                            revision != version or finished or reconsider
                            or reloaded or projects_changed
                        ):
                            for card in self._cards(reconsider_capacity=reconsider):
                                if len(active) >= self.limits.max_concurrency or (
                                    shutdown is not None and shutdown.is_set()
                                ):
                                    break
                                card_id, state = card["id"], (card["state"], card["run_id"])
                                if card_id not in active and deferred.get(card_id) != state:
                                    deferred[card_id] = state
                                    active[card_id] = pool.submit(self._process_safely, card_id)
                                    active[card_id].add_done_callback(lambda _: self._wake.set())
                            version = revision
                        self._errors.pop("Dispatch pass failed; trying again", None)
                    except Exception as error:  # noqa: BLE001 - dispatch must go on
                        version = -1
                        self._log_once("Dispatch pass failed; trying again", error)
                    self._pause()
        finally:
            stopping.set()
            pool.shutdown()
            wait(active.values())
            if self._tools:
                self._tools.join(5)  # A run that is cut short starts again next time.

    def _pause(self) -> None:
        """Wait for a run to end, or look for changes from other processes again."""
        self._wake.wait(POLL_SECONDS)

    def _process_safely(self, card_id: str) -> bool:
        """Process a card. Return whether it moved on, rather than having to wait."""
        if self._interrupted.is_set():
            return False
        try:
            moved = self._process(card_id)
            self._review_errors.pop(card_id, None)
            return moved
        except _Interrupted:
            LOG.info("Card %s was interrupted and will run again", card_id)
        except InvalidTransition as error:
            LOG.info("Card %s changed while processing: %s", card_id, error)
            self._attempt(f"Could not clean up {card_id}", partial(self._finish, card_id))
        except CheckTimeout as error:
            card = self.store.get(card_id)
            if card and card["state"] == "in_review":
                self.store.block_review(card_id, card["run_id"], reason=str(error))
                self._index_card(card_id)
                return True
        except Exception as error:
            LOG.exception("Could not dispatch card %s", card_id)
            self._attempt(
                f"Could not record the error of {card_id}",
                partial(self._after_error, card_id, _run_error(error)),
            )
        return False

    def _after_error(self, card_id: str, detail: str) -> None:
        """Say why a card does not move. One whose review keeps failing would hold its slot forever."""
        card = self.store.get(card_id)
        if card and card["state"] == "queued" and card["dispatch_hold"] != "dispatch_error":
            self.store.waiting_capacity(card_id, reset_at=None, hold="dispatch_error")
        if card is None or card["state"] != "in_review":
            return
        count = self._review_errors[card_id] = self._review_errors.get(card_id, 0) + 1
        if count >= REVIEW_ATTEMPTS:
            del self._review_errors[card_id]
            self.store.block_review(
                card_id, card["run_id"],
                reason=f"檢查連續 {count} 次發生錯誤：{detail}。請排除原因後重新開始。",
            )
            self._index_card(card_id)

    def _process(self, card_id: str) -> bool:
        """Move a card on. Return False if it has to wait for something else."""
        try:
            safe_component(card_id)
        except ValueError:
            self.store.block(card_id, reason="任務編號不能當作目錄名稱。請用新的編號重新建立任務。")
            self._index_card(card_id)
            return True
        with card_lock(self.config.runtime_root, card_id, for_commands=True) as locked:
            card = self.store.get(card_id)
            if (
                not locked
                or card is None
                or card["state"] not in ("queued", "in_review")
            ):
                return False
            project = self.projects.get(card["project"])
            if project is None:
                self.store.block(
                    card_id,
                    reason=f"找不到專案 {card['project']}。請在「專案」頁登記它，再重新開始這個任務。",
                )
                self._index_card(card_id)
                return True
            try:
                worktree = self._worktree(project, card)
            except ValueError as error:
                self.store.block(card_id, reason=str(error))
                self._index_card(card_id)
                return True
            try:
                role_dir, role = api.role_package(
                    self.root, card["role_id"], config_path=self.config_path,
                )
                # A missing file would fail every attempt in the same way.
                fixed_prefix(self.root, role_dir, load_skills(self.root, role, self.config_path))
            except (
                OSError,
                TypeError,
                ValueError,
                ValidationError,
                YAMLError,
            ) as error:
                self.store.block(
                    card_id,
                    reason=f"職位「{self._role_name(card['role_id'])}」無法使用：{_run_error(error)}。"
                    "請修正職位設定，再重新開始這個任務。",
                )
                self._index_card(card_id)
                self._cleanup(worktree, save=_wip(card))
                return True
            if card["state"] == "in_review":
                run = self.store.get_run(card["run_id"])
                use_paths = bool(run and not run["read_only"])
                with self._leases(card), self._path_lease(card, project, write=use_paths) as locked:
                    return self._review(card, worktree, role) if locked else False
            retry_at = card["capacity_reset_at"]
            if card["waiting_capacity"] and retry_at and retry_at > time():
                history = self.store.history(card_id)
                if history and history[-1]["reason"] == "session_busy":
                    return False
            lane = card.get("lane_id", "")
            first_lane_run = bool(
                self.config.lane_reuse
                and self.config.fork_on_split
                and lane.rpartition("/")[0]
                and not self.store.lane_has_run(lane)
            )
            route, reset_at = self.router.select(
                role, card, worktree.path, first_lane_run=first_lane_run
            )
            if route is None:
                hold = self.router.hold_reason(role, card) if reset_at is None else None
                if (
                    not card["waiting_capacity"]
                    or retry_at != reset_at
                    or card["dispatch_hold"] != hold
                ):
                    self.store.waiting_capacity(card_id, reset_at=reset_at, hold=hold)
                return False
            paths = card["scope"]["paths"]
            use_paths = not route.report_only
            if use_paths and self.router.state.paths_busy(project.id, paths):
                return False
            if card["waiting_capacity"] or (
                card["dispatch_hold"] and card["dispatch_hold"] not in _BUDGET_HOLDS
            ):
                self.store.clear_waiting_capacity(card_id)
            claimed = self.store.claim(
                card_id,
                lease_seconds=LEASE_SECONDS,
                limits=self.limits,
                serialize_lane=self.config.lane_reuse,
                provider=route.adapter.provider,
                profile=route.profile,
                model=route.model.name if route.model else None,
                role_version=role["version"],
                model_tier=card.get("model_tier", role["routing"]["model_tier"]),
            )
            if claimed is None:
                return False
            with self._leases(claimed), self._path_lease(claimed, project, write=use_paths) as locked:
                if not locked:
                    self.store.release_dispatch(card_id, claimed["run_id"], reason="path_busy")
                    return False
                return self._run_claimed(claimed, worktree, role_dir, role, route)

    def _run_claimed(
        self,
        card: Card,
        worktree: Worktree,
        role_dir: Path,
        role: dict[str, Any],
        route: Route,
    ) -> bool:
        card_id, run_id = card["id"], card["run_id"]
        try:
            try:
                worktree = self._choose_branch(card, worktree)
            except InvalidTransition:
                raise
            except ValueError as error:
                self.store.block(card_id, reason=str(error))
                self._index_card(card_id)
                return True
            temporary = self._execute(card, worktree, role_dir, role, route)
        except Exception as error:
            if run_id in self._started and not isinstance(error, (_Interrupted, InvalidTransition)):
                LOG.exception("Could not finish run %s of card %s", run_id, card_id)
                self._fail_run(card, worktree, role, route, error)
                return True
            if isinstance(error, subprocess.TimeoutExpired):
                self.store.release_dispatch(card_id, run_id, reason="dispatch_interrupted")
                return False
            if not isinstance(error, (_Interrupted, InvalidTransition)):
                LOG.exception("Could not prepare run %s of card %s", run_id, card_id)
                self.store.block(card_id, reason=f"執行前準備失敗：{_run_error(error)}。請排除原因後重新開始任務。")
                self._index_card(card_id)
                return True
            try:
                self.store.release_dispatch(
                    card_id, run_id, reason="dispatch_interrupted"
                )
            except InvalidTransition:
                pass
            raise
        if temporary == "blocked":
            self._cleanup(worktree, save=_wip(card))
            return True
        if temporary is not None:
            queued = self.store.requeue_no_penalty(
                card_id,
                run_id,
                reason=temporary,
                retry_at=time() + POLL_SECONDS if temporary == "session_busy" else None,
                give_up=None if temporary == "session_busy" else _give_up(
                    temporary, route, self.config.runtime_root / "runs" / run_id
                ),
            )
            if queued["state"] == "blocked":
                self._index_card(card_id)
                self._cleanup(worktree, save=_wip(card))
                return True
            if temporary in ("auth", "quota"):
                alternative, reset_at = self.router.select(role, queued, worktree.path)
                if alternative is None:
                    self.store.waiting_capacity(card_id, reset_at=reset_at)
            return temporary != "session_busy"
        reviewed = _persist(lambda: self.store.complete(card_id, run_id))
        self._review(reviewed, worktree, role)
        return True

    def _fail_run(
        self, card: Card, worktree: Worktree, role: dict[str, Any], route: Route, error: Exception,
    ) -> None:
        """Count a run as rejected if the Runner itself failed after the executor started."""
        card_id, run_id = card["id"], card["run_id"]
        if (self.store.get_run(run_id) or {}).get("recorded_at") is None:
            result = RunResult(exit_code=1, stderr=_run_error(error), error=RunError.OTHER)
            _persist(lambda: self.store.record_run(run_id, headless_log(route, role, result)))
        reviewed = _persist(lambda: self.store.complete(card_id, run_id))
        self._reject(reviewed, worktree, [f"執行結束後，Runner 處理結果時發生錯誤：{_run_error(error)}"])

    def _execute(
        self,
        card: Card,
        worktree: Worktree,
        role_dir: Path,
        role: dict[str, Any],
        route: Route,
    ) -> TemporaryFailure | Literal["blocked"] | None:
        card_id, run_id = card["id"], card["run_id"]
        directory = self.config.runtime_root / "runs" / run_id
        key = route.session_key
        saved = (
            self.router.state.acquire(key, run_id, card["lease_expires_at"])
            if key
            else None
        )
        if key and saved is None:
            self.store.record_run(
                run_id,
                RunLog(
                    role_version=role["version"],
                    provider=route.adapter.provider,
                    profile=route.profile,
                    model=route.model.name if route.model else None,
                    model_tier=card.get("model_tier", role["routing"]["model_tier"]),
                    cli_version=route.cli_version,
                    error_kind=RunError.SESSION_BUSY,
                ),
            )
            return "session_busy"
        update: Session | None = None
        interrupted = withdrawn = False
        obstacle = None
        staged_inputs: list[dict[str, Any]] = []
        earlier_work = ""
        try:
            earlier = [
                row for row in self.store.runs_for_card(card_id)
                if row["phase"] == "execute" and row["run_id"] != run_id
            ]
            first_base = next((row["base_head"] for row in earlier if row["base_head"]), None)
            baseline = worktree.prepare(
                first_base, leftovers=directory / "uncommitted" if route.report_only else None,
                sandbox_cleanup=self._sandbox_cleanup,
            )
            worktree.ignore_delivery_folder()
            delivery = worktree.path / artifacts.ARTIFACTS_DIRECTORY
            if delivery.is_symlink() or delivery.is_junction():
                raise ValueError(f"{artifacts.ARTIFACTS_DIRECTORY} 必須是一般資料夾。")
            if previous := next((row for row in reversed(earlier) if row["submission"]), None):
                restore_delivery_folder(worktree, previous, self.config.runtime_root)
            delivery.mkdir(exist_ok=True)
            if not route.report_only and not worktree.merged(baseline):
                # Work committed by an earlier attempt still counts on a retry, for example
                # when only the result submission was rejected.
                baseline = worktree.own_base(first_base)
                if earlier and earlier[-1]["merge_error"]:
                    # It failed only together with the newest default branch.
                    worktree.start_merge()
            failure = self._setup(worktree, directory)
            # A conflict in a manifest can break setup, and the executor has to resolve it.
            if failure and not worktree.conflicts():
                obstacle = f"專案準備失敗：{failure}。請修正專案設定後重新開始任務。"
                raise RuntimeError(obstacle)
            self.store.prepare_run(card_id, run_id, baseline)
            use_mcp = Capability.MCP_STDIO in route.capabilities
            reply_artifacts = route.read_only and not (
                use_mcp or Capability.WORKSPACE_WRITE_SANDBOX in route.capabilities
            )
            if not use_mcp:
                if git(worktree.path, "ls-files", "--", ".org-outbox").stdout:
                    raise ValueError(
                        "這個 repo 追蹤了 Agent Org 保留的 .org-outbox 目錄。請把它移出版本控制。"
                    )
                archive(worktree.path, directory / "previous-outbox")
            snapshot = "" if use_mcp else board_snapshot(self.store, self.root, role, card)
            staged_inputs = []
            if card.get("attachments") or card.get("depends_on"):
                if git(worktree.path, "ls-files", "--", INPUTS_DIRECTORY).stdout:
                    raise ValueError(
                        f"這個 repo 追蹤了 Agent Org 保留的 {INPUTS_DIRECTORY} 目錄。請把它移出版本控制。"
                    )
                staged_inputs = stage_inputs(self.store, card.get("attachments") or [], worktree.path)
                earlier_work = earlier_results.stage(self.store, card, worktree.path)
            skills = load_skills(self.root, role, self.config_path)
            for skill in skills.values():
                if skill.preload:
                    self.store.record_skill(
                        role["id"], run_id, skill.log_entry(), card_id=card_id
                    )
            prefix = fixed_prefix(self.root, role_dir, skills)
            system_prefix = (
                prefix if Capability.SYSTEM_INSTRUCTIONS in route.capabilities else ""
            )
            settings = role["session"]
            instructions = target_context = worktree.target_instructions(baseline)
            past_runs = self.store.runs_for_card(card_id)
            handoff = executor_handoff(past_runs[:-1], route)
            if staged_inputs:
                target_context = format_inputs_prompt(staged_inputs) + target_context
            if handoff:
                target_context += "\n\n## Previous executor handoff\n\n" + handoff
            human_note = next(
                (
                    event["reason"]
                    for event in reversed(self.store.history(card_id))
                    if event["from_state"] in ("blocked", "cancelled")
                    and event["to_state"] in ("queued", "in_review")
                ),
                None,
            )
            request = RunRequest(
                prompt=task_prompt(
                    "" if system_prefix else prefix,
                    card,
                    target_context,
                    human_note=human_note,
                    report_only=route.report_only,
                    reply_artifacts=reply_artifacts,
                    commands={"test": worktree.project.test, "lint": worktree.project.lint},
                    board=earlier_work + snapshot_section(snapshot)
                    + self.library.catalog(
                        role["id"], card["project"], f"{card['title']} {card['description']}", inline=not use_mcp,
                        can_run="run_tool" not in role["tools"]["deny"],
                    )
                    + (
                        f"## The spec of propose_skill\n\n{GUIDE}\n\n"
                        if not use_mcp and "propose_skill" in card["description"] else ""
                    ) + (
                        _SEARCH_ONLY if "web" in role["tools"]["allow"]
                        and "web" not in role["tools"]["deny"]
                        and not reads_web_pages(route.adapter) else ""
                    ),
                ),
                cwd=worktree.path,
                timeout_seconds=role["routing"]["timeout_seconds"],
                mcp_cmd=mcp_command(
                    self.root, self.config_path, role["id"], run_id, card_id
                )
                if use_mcp
                else (),
                writable_root=route.writable_root(worktree.path),
                token_budget=card["token_budget"],
                model=route.model.name if route.model else None,
                effort=route.model.effort if route.model else None,
                config_dir=route.config_dir,
                auto_compact_tokens=settings["auto_compact_tokens"]
                if Capability.AUTO_COMPACT_THRESHOLD in route.capabilities
                else None,
                instructions=system_prefix,
                persistent_accounting=True,
                read_only=route.read_only,
                report_artifacts=route.report_only,
                git_safe_dirs=(worktree.path,),
                cancelled=self._stops(card_id, run_id),
                shortenable=(instructions.rstrip(), (handoff or "").rstrip(), snapshot, earlier_work.rstrip()),
            )
            parent_key = route.fork_parent
            state = self.router.state
            parent = (
                state.acquire_fork(
                    parent_key,
                    run_id,
                    card["lease_expires_at"],
                    max_idle=settings["max_idle_seconds"],
                )
                if parent_key
                and saved
                and saved.last_used_at is None
                and not self.store.lane_has_run(card["lane_id"])
                else None
            )
            self._started.add(run_id)
            try:
                result, update = execute_session(
                    route,
                    request,
                    saved,
                    max_idle=settings["max_idle_seconds"],
                    rotate_after=settings["rotate_after_compactions"],
                    tools={
                        **role["tools"],
                        "allow": [
                            *role["tools"]["allow"], *tool_names(role["id"], role["tools"]),
                            *(cortex.names(self.store, role["id"]) if use_mcp else []),
                        ],
                    },
                    directory=directory,
                    parent=parent,
                )
            finally:
                if parent_key and parent:
                    state.finish_fork(parent_key.provider, parent.session_id, run_id)
            # The computer may have slept past the leases, and the result needs them.
            _persist(lambda: self._renew(card))
            withdrawn = not _persist(lambda: self.store.holds(card_id, run_id))
            interrupted = withdrawn or (self._interrupted.is_set() and result.exit_code != 0)
            if interrupted and saved:
                # The CLI may have advanced its session without reporting usage.
                update = replace(saved, usage_cumulative=None)
            if not interrupted and not use_mcp and result.error not in {
                RunError.AUTH,
                RunError.QUOTA,
                RunError.SESSION_BUSY,
            }:
                try:
                    if git(worktree.path, "ls-files", "--", ".org-outbox").stdout:
                        raise ValueError(".org-outbox 是結果回報資料夾。請從這次儲存的專案變更中移除它。")
                    if git(worktree.path, "ls-files", "--", INPUTS_DIRECTORY).stdout:
                        raise ValueError(f"{INPUTS_DIRECTORY} 是輸入附件資料夾。請從這次儲存的專案變更中移除它。")
                    if reply_artifacts and result.exit_code == 0 and result.message:
                        result = replace(
                            result, message=save_reply_messages(worktree.path, result.message),
                        )
                    ingest(
                        self.store, worktree.path, directory, role, run_id, card_id,
                        library=self.library, reply_artifacts=reply_artifacts,
                    )
                except (OSError, ValueError, ValidationError) as error:
                    result = replace(
                        result,
                        exit_code=1,
                        error=RunError.OTHER,
                        stderr=_run_error(error),
                    )
        except (
            OSError,
            TypeError,
            ValueError,
            YAMLError,
            RuntimeError,
            subprocess.SubprocessError,
        ) as error:
            if isinstance(error, subprocess.TimeoutExpired) and run_id not in self._started:
                raise
            if run_id not in self._started:
                obstacle = obstacle or f"執行前準備失敗：{_run_error(error)}。請排除原因後重新開始任務。"
            result = RunResult(
                exit_code=1, stderr=_run_error(error), error=RunError.OTHER
            )
        finally:
            if (staged_inputs or earlier_work) and not git(
                worktree.path, "ls-files", "--", INPUTS_DIRECTORY, check=False
            ).stdout:
                shutil.rmtree(worktree.path / INPUTS_DIRECTORY, ignore_errors=True)
            if key:
                self.router.state.finish(key, run_id, update=update)
        # First of all, so that the tokens count whatever happens next.
        retrieval = _persist(lambda: self.store.get_run(run_id) or {}).get("retrieval", [])
        log = headless_log(
            route, role, result, model_tier=card.get("model_tier"),
            revision=self.revision, directory=directory, retrieval=retrieval,
        )
        _persist(lambda: self.store.record_run(run_id, log))
        _write_log(directory / "stdout.log", result.stdout)
        _write_log(directory / "stderr.log", result.stderr)
        if result.failure:
            LOG.warning("Run %s of card %s failed (%s): %s", run_id, card_id, result.error, result.failure)
            _write_log(directory / "failure.txt", f"執行失敗：{result.failure}")
        if not interrupted:
            self._observe(route, run_id, result)
        if withdrawn:
            raise InvalidTransition(f"{card_id} was taken back while it ran")
        if interrupted:
            raise _Interrupted
        if (directory / "handoff.txt").is_file():
            self._index_card(card_id)
        if result.error is RunError.TOO_LONG:
            # The same prompt would not fit next time either.
            obstacle = result.stderr
        if obstacle:
            self.store.block(card_id, reason=obstacle)
            self._index_card(card_id)
            return "blocked"
        temporary_errors: dict[RunError, TemporaryFailure] = {
            RunError.AUTH: "auth",
            RunError.QUOTA: "quota",
            RunError.SESSION_BUSY: "session_busy",
        }
        return temporary_errors.get(result.error) if result.error is not None else None

    def _observe(self, route: Route, run_id: str, result: RunResult) -> None:
        self._attempt(
            "Could not record the provider's quota",
            lambda: self.router.observe(route, run_id, result, retry_at=time() + SWEEP_SECONDS),
        )

    def _stops(self, card_id: str, run_id: str) -> Callable[[], bool]:
        """What ends the CLI of a run early: the Runner stops, or a person takes the card back."""
        return lambda: self._interrupted.is_set() or not self.store.holds(card_id, run_id)

    def _setup(self, worktree: Worktree, directory: Path) -> str | None:
        """Install the project's dependencies. What this writes is not the card's work."""
        command = worktree.project.setup
        if not command:
            return None
        with worktree.generating():
            return self._check(worktree, directory, "setup", command)

    def _check(
        self, worktree: Worktree, directory: Path, name: str, command: str | list[str]
    ) -> str | None:
        try:
            # Ends the whole process tree, so a server that a test left behind cannot
            # keep the output open or the worktree in use.
            result = _process.capture(
                command, worktree.path, _process.child_env(), self.limits.check_timeout_seconds,
                cancelled=self._interrupted.is_set,
            )
        except OSError as error:
            message = f"{name} failed (exit unavailable): {_run_error(error)}"
            _write_log(directory / f"{name}.log", message)
            return message
        if self._interrupted.is_set() and result.returncode:
            raise _Interrupted
        output = f"{result.stdout}\n{result.stderr}"
        _write_log(directory / f"{name}.log", output)
        timeout = self.limits.check_timeout_seconds
        if result.returncode == _process.TIMED_OUT and result.stderr.endswith(
            f"\nCommand timed out after {timeout:g} seconds.\n"
        ):
            raise CheckTimeout(
                f"檢查指令 {command} 超過 {timeout} 秒。請調整指令或 runner/config.yaml 的 "
                "limits.check_timeout_seconds，然後重新開始任務。"
            )
        if result.returncode:
            return f"{name} failed (exit {result.returncode}): {_summary(output)}"
        return None

    def _automatic_checks(
        self,
        card: Card,
        worktree: Worktree,
        role: dict[str, Any],
        run: dict[str, Any],
        directory: Path,
        *,
        after_rebase: bool = False,
        artifact_limit_error: str | None = None,
    ) -> tuple[list[str], list[str]]:
        failures = [artifact_limit_error] if artifact_limit_error else []
        passed: list[str] = []
        head = None
        own: dict[str, tuple[str, str]] = {}
        try:
            if (
                not run
                or run["exit_code"] != 0
                or run["error_kind"]
                or not run["base_head"]
            ):
                raise ValueError(_ended(directory) or "執行者沒有正常結束，也沒有留下錯誤訊息。")
            baseline = run["base_head"]
            worktree.verify_delivery_untracked(baseline)
            if run["read_only"]:
                if not run["submission"]:
                    raise ValueError("沒有收到工作成果。這個任務不改專案，請用 submit_result 回報結果。")
                worktree.drop_changes(baseline)
                head = baseline
                passed.append("Report submitted; the project is unchanged")
            else:
                if not after_rebase:
                    worktree.rejoin()
                    worktree.commit_pending(
                        f"org({card['id']}): {card['title']}", run["run_id"],
                        directory / "uncommitted",
                    )
                baseline = worktree.own_base(baseline)
                head = worktree.verify_commit(baseline)
                own = worktree.changes(baseline, head)
                worktree.verify_content(own)
                verify_scope(own, card["scope"]["paths"])
                passed.append("New commit verified within card scope")
            if failures:
                return failures, passed
            restore_artifacts(worktree, run, self.config.runtime_root)
            verify = role.get("verify")
            checks: list[dict[str, Any]] = (
                [] if run["read_only"] else [{"project": ["test", "lint"]}]
            )
            if verify is not None:
                checks = verify.get("checks", [])
            for index, check in enumerate(checks, start=1):
                if "project" in check:
                    for name in check["project"]:
                        command = getattr(worktree.project, name)
                        if not command:
                            continue
                        if failure := self._check(worktree, directory, name, command):
                            failures.append(failure)
                        else:
                            passed.append(f"Project {name} passed")
                elif "schema" in check:
                    validate_artifacts(worktree, run, check["schema"])
                    passed.append(f"JSON Schema check {index} passed")
                else:
                    for artifact, command in enumerate(
                        check_commands(worktree, run, check["run"]), start=1
                    ):
                        if failure := self._check(
                            worktree, directory, f"check-{index}-{artifact}", command
                        ):
                            failures.append(failure)
                        else:
                            passed.append(
                                f"Command check {index}, invocation {artifact} passed"
                            )
        except CommitBlocked:
            raise
        except CheckTimeout:
            # The work was committed before, so this is from the checks, or from a person meanwhile.
            def tidy() -> None:
                worktree.keep_pending(directory / "uncommitted")
                worktree.discard(list(worktree.pending()))

            self._attempt(f"Could not tidy up after the checks of {card['id']}", tidy)
            raise
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failures.append(_run_error(error))
        if head is None:
            return failures, passed
        try:
            # Files that the checks wrote are not the card's work. But if they changed a file
            # of this card, what passed is not what was committed.
            written = worktree.pending()
            if altered := [name for name in written if name in own]:
                failures.append(
                    f"檢查指令改動了這個任務已儲存的檔案：{short_list(altered)}。"
                    "請將改動存入版本紀錄，或調整檢查指令，避免修改檔案。"
                )
            worktree.discard([name for name in written if name not in own])
            if worktree.head() != head:
                failures.append("自動檢查期間，任務的版本紀錄被改動了。請調整檢查指令，避免寫入版本紀錄。")
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failures.append(_run_error(error))
        return failures, passed

    def _reviewer(self, card: Card, worktree: Worktree, role: dict[str, Any]) -> Route | None:
        """Choose an AI that did not do the work. Without one, or tokens for it, the card waits."""
        executed = [row for row in self.store.runs_for_card(card["id"]) if row["phase"] == "execute"]
        route, _ = self.router.select(
            role,
            {**card, "model_tier": role.get("verify", {}).get("review_tier", "low")},
            worktree.path,
            review_avoid=(
                {row["provider"] for row in executed if row["provider"]},
                {row["model"] for row in executed if row["model"]},
            ),
        )
        held = self.store.hold_review(
            card["id"], card["run_id"], limits=self.limits, reviewer=route is not None,
        )
        return None if held else route

    def _independent_review(
        self,
        card: Card,
        worktree: Worktree,
        role: dict[str, Any],
        run: dict[str, Any],
        criteria: list[str],
        passed: list[str],
    ) -> dict[str, str] | None:
        """Return the verdict, or None if the card has to wait for a reviewer."""
        try:
            evidence = review_evidence(worktree, run)
        except (OSError, ValueError, subprocess.SubprocessError):
            return _unsure("獨立審查讀不到這個任務的成果。請看過這個任務的工作版本，再決定是否通過。")
        data = review_input(criteria, evidence, passed)
        prompt = f"{REVIEW_INSTRUCTIONS}\n\n{data}"
        input_id = sha256(prompt.encode("utf-8")).hexdigest()
        for row in reversed(self.store.runs_for_card(card["id"])):
            if (
                row["review_of"] == run["run_id"]
                and row["review_input"] == input_id
                and (row["review_result"] or {}).get("status") in ("pass", "fail")
            ):
                return cast(dict[str, str], row["review_result"])
        for _ in range(REVIEW_ATTEMPTS):
            route = self._reviewer(card, worktree, role)
            if route is None:
                return None
            verdict = self._ask_reviewer(card, role, run, route, prompt, data, input_id, criteria)
            if verdict is not None:
                return verdict
        return _unsure(_REVIEW_FAILED)

    def _ask_reviewer(
        self, card: Card, role: dict[str, Any], run: dict[str, Any], route: Route,
        prompt: str, data: str, input_id: str, criteria: list[str],
    ) -> dict[str, str] | None:
        """Run one review. None means that this account cannot do it, but another one may."""
        log = RunLog(
            role_version=role["version"],
            skill_commit_sha=self.revision,
            provider=route.adapter.provider,
            profile=route.profile,
            model=route.model.name if route.model else None,
            effort=route.model.effort if route.model else None,
            model_tier=role.get("verify", {}).get("review_tier", "low"),
            cli_version=route.cli_version,
            read_only=True,
        )
        started = self.store.start_review_run(
            card["id"],
            run["run_id"],
            limits=self.limits,
            review_input=input_id,
            log=log,
        )
        if started is None:
            return None  # Today's tokens ran out just now.
        review_id, budget = started
        directory = self.config.runtime_root / "runs" / review_id
        cwd = directory / "review"
        supports_instructions = Capability.SYSTEM_INSTRUCTIONS in route.capabilities
        try:
            cwd.mkdir(parents=True)
            result = route.adapter.run_headless(
                RunRequest(
                    prompt=data if supports_instructions else prompt,
                    instructions=REVIEW_INSTRUCTIONS if supports_instructions else "",
                    cwd=cwd,
                    timeout_seconds=role["routing"]["timeout_seconds"],
                    model=log.model,
                    effort=log.effort,
                    config_dir=route.config_dir,
                    writable_root=route.writable_root(cwd),
                    token_budget=budget,
                    persistent_accounting=True,
                    read_only=route.read_only,
                    allow_outbox=False,
                    cancelled=self._stops(card["id"], run["run_id"]),
                ),
                tools={"allow": [], "deny": []},
            )
        except (
            OSError,
            TypeError,
            ValueError,
            RuntimeError,
            subprocess.SubprocessError,
        ) as error:
            result = RunResult(
                exit_code=1, error=RunError.OTHER, stderr=_run_error(error)
            )
        if self._interrupted.is_set() and result.exit_code:
            raise _Interrupted  # The next start reviews the same submission again.
        # The verdict on a card that was taken back still counts its tokens.
        usage = result.usage_cumulative or result.usage or Usage()
        unavailable = result.error in (RunError.AUTH, RunError.QUOTA)
        verdict = (
            review_result(result.message or result.stdout, criteria)
            if result.exit_code == 0
            and result.error is None
            and not (result.resumed or result.forked)
            else None if unavailable else _unsure(
                _REVIEW_FAILED + (f"\n執行失敗：{result.failure}" if result.failure else "")
            )
        )
        self.store.record_run(
            review_id,
            replace(
                log,
                model=result.model or log.model,
                exit_code=result.exit_code,
                error_kind=result.error,
                artifact_path=str(directory),
                session_id=result.session_id,
                resumed=result.resumed,
                forked=result.forked,
                cached_input_tokens=usage.cached_input_tokens,
                uncached_input_tokens=usage.uncached_input_tokens,
                output_tokens=usage.output_tokens,
                **_phase_log(result),
            ),
            review_result=verdict,
        )
        self._observe(route, review_id, result)
        _write_log(directory / "stdout.log", result.stdout)
        _write_log(directory / "stderr.log", result.stderr)
        return verdict

    def _save_artifacts(self, card: Card, worktree: Worktree, run: dict[str, Any]) -> bool:
        submission = run.get("submission") or {}
        if "artifact_limit_error" in submission or (not submission and run.get("read_only")):
            return True
        prepared, missing, limit_error = prepare_artifacts(worktree, run)
        if not (prepared or missing or limit_error):
            return True
        runtime = self.config.runtime_root
        # A shared lock keeps two concurrent reviews from spending the same free space.
        with card_lock(runtime, artifacts.STORAGE_LOCK) as locked:
            if not locked:
                return False
            if prepared and (
                artifacts.used_bytes(self.store, exclude_run=run["run_id"]) + sum(len(data) for _, _, data in prepared)
                > artifacts.quota_bytes(self._settings)
            ):
                self.store.save_review_artifacts(card["id"], run["run_id"], hold=artifacts.QUOTA_HOLD, submission=None)
                return False
            saved = keep_artifacts(artifacts.run_directory(runtime, run["run_id"]), prepared, missing)
            if missing:
                note = f"未保存的成果檔案：{short_list(missing)}。"
                submission["summary"] = f"{submission.get('summary', '')}\n\n{note}"
                submission["artifacts_unsaved"] = True
            submission.update(artifacts=saved, artifact_limit_error=limit_error)
            self.store.save_review_artifacts(
                card["id"], run["run_id"], hold=artifacts.QUOTA_HOLD, submission=submission,
            )
            run["submission"] = submission
        return True

    def _review(self, card: Card, worktree: Worktree, role: dict[str, Any]) -> bool:
        """Check and merge the work of a finished run. Return False if that has to wait."""
        if self._interrupted.is_set():
            return False
        card_id, run_id = card["id"], card["run_id"]
        directory = self.config.runtime_root / "runs" / run_id
        run = self.store.get_run(run_id) or {}
        submission = run.get("submission") or {}
        if run.get("merge_progress"):
            progress = json.loads(run["merge_progress"])
            self._merge(card, worktree, role, run, directory, progress)
            return True
        if (
            run.get("exit_code") == 0 and not run["error_kind"] and run["base_head"]
            and not worktree.path.exists() and not self._recover_for_review(card, worktree, directory)
        ):
            return True
        if not self._save_artifacts(card, worktree, run):
            return False
        artifact_limit_error = (run.get("submission") or {}).get("artifact_limit_error")
        if submission.get("outcome") == "blocked":
            self._block(
                card, worktree, submission.get("blocked_reason") or submission["summary"]
            )
            return True
        enabled = self.store.review_enabled()
        criteria = role.get("verify", {}).get("rubric", []) + card["acceptance"]
        judged = bool(enabled and criteria and not run.get("accepted_by"))
        if not artifact_limit_error and judged and not self._reviewer(card, worktree, role):
            return False  # Known before the checks, which can take long.
        if run.get("exit_code") == 0 and not run["error_kind"] and run["base_head"] and not self._recover_for_review(
            card, worktree, directory,
        ):
            return True
        try:
            if artifact_limit_error:
                failures, passed = self._automatic_checks(
                    card, worktree, role, run, directory, artifact_limit_error=artifact_limit_error,
                )
            else:
                failures, passed = self._automatic_checks(card, worktree, role, run, directory)
        except CommitBlocked as error:
            self._block(card, worktree, str(error), keep_worktree=True)
            return True
        if not failures and not run["read_only"]:
            run["base_head"] = worktree.own_base(run["base_head"])
        if not failures and judged:
            verdict = self._independent_review(
                card, worktree, role, run, criteria, passed
            )
            if verdict is None:
                return False
            if verdict["status"] == "unsure":
                self._block(card, worktree, verdict["reason"])
                return True
            if verdict["status"] == "fail":
                failures.append(verdict["reason"])
        if failures:
            self._reject(card, worktree, failures)
        elif worktree.project.auto_merge and not run["read_only"]:
            self._merge(
                card,
                worktree,
                role,
                run,
                directory,
                {
                    "original": worktree.head(),
                    "review_skipped": not enabled,
                },
            )
        else:
            self.store.review(card_id, run_id, review_skipped=not enabled)
            self._index_card(card_id)
            self._cleanup(worktree, report_base=run["base_head"] if run["read_only"] else None)
        return True

    def _recover_for_review(self, card: Card, worktree: Worktree, directory: Path) -> bool:
        try:
            if worktree.recover(sandbox_cleanup=self._sandbox_cleanup) and (failure := self._setup(worktree, directory)):
                raise ValueError(failure)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            self._block_merge(card, worktree, f"無法重建工作目錄來檢查：{_run_error(error)}")
            return False
        return True

    def _reject(self, card: Card, worktree: Worktree, failures: list[str]) -> None:
        card_id = card["id"]
        failed = (self.store.get_run(card["run_id"]) or {}).get("error_kind")
        final = self.store.reject(
            card_id,
            card["run_id"],
            reason="\n".join(failures),
            # A login or a time limit says nothing about the work.
            lesson=None if failed else {
                "summary": f"Resolve the verification failure before resubmitting: {failures[0]}",
                "applies_to": {
                    "paths": card["scope"]["paths"],
                    "labels": card["labels"],
                },
                "source_card": card_id,
            },
        )
        self._index_card(card_id)
        if final["state"] == "blocked":
            self._cleanup(worktree, save=_wip(card))

    def _block_merge(self, card: Card, worktree: Worktree, reason: str) -> None:
        """Ask a person to remove an obstacle. Unblocking returns to checks and merge only."""
        self.store.record_merge(card["id"], card["run_id"], error=reason)
        self._block(card, worktree, reason)

    def _merge(
        self,
        card: Card,
        worktree: Worktree,
        role: dict[str, Any],
        run: dict[str, Any],
        directory: Path,
        progress: dict[str, Any],
    ) -> None:
        card_id, run_id = card["id"], run["run_id"]
        original, keep = progress["original"], directory / "uncommitted"
        with project_merge_lock(self.config.runtime_root, worktree.project):
            # The Runner may have ended right after the merge, or a person merged the branch.
            merged = next(
                (
                    commit for commit in (progress.get("candidate"), original)
                    if commit and worktree.merged(commit)
                ),
                None,
            )
            if merged and progress.get("submodules_pending"):
                try:
                    target_head(worktree.project)
                except MergeBlocked as error:
                    reason = str(SubmoduleUpdateBlocked(str(error)))
                    self.store.record_merge(card_id, run_id, progress=progress, error=reason)
                    self._block(card, worktree, reason, keep_worktree=True)
                    return
            if merged is None:
                try:
                    merged = self._integrate(card, worktree, role, run, directory, progress)
                except (InvalidTransition, _Interrupted):
                    raise
                except MergeConflict as error:
                    self.store.record_merge(card_id, run_id, error=str(error))
                    self._reject(card, worktree, [str(error)])
                    return
                except SubmoduleUpdateBlocked as error:
                    self.store.record_merge(card_id, run_id, progress=progress, error=str(error))
                    self._block(card, worktree, str(error), keep_worktree=True)
                    return
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    reason = str(error) if isinstance(error, MergeBlocked) else (
                        f"無法套用成果。成果仍保存在這個任務的工作版本「{worktree.branch}」。"
                        f"請處理問題後重新開始，系統會重新檢查。技術訊息：{_run_error(error)}"
                    )
                    self._attempt(f"Could not restore {worktree.branch}", lambda: restore_branch(
                        worktree, original, keep, sandbox_cleanup=self._sandbox_cleanup
                    ))
                    self._block_merge(card, worktree, reason)
                    return
            if merged is None:
                return
            self.store.finish_merge(
                card_id, run_id, merged, review_skipped=progress["review_skipped"]
            )
            self._index_card(card_id)
            self._cleanup(worktree, merged)

    def _integrate(
        self,
        card: Card,
        worktree: Worktree,
        role: dict[str, Any],
        run: dict[str, Any],
        directory: Path,
        progress: dict[str, Any],
    ) -> str | None:
        """Merge the checked commit into the default branch and return what was merged.

        Returns None if the card was rejected or has to try again on the next pass.
        """
        card_id, run_id = card["id"], run["run_id"]
        project, original = worktree.project, progress["original"]
        keep = directory / "uncommitted"
        if run.get("merge_progress"):
            restore_branch(worktree, original, keep, sandbox_cleanup=self._sandbox_cleanup)
        base = target_head(project)
        progress.pop("candidate", None)
        progress.pop("base", None)
        progress.pop("submodules_pending", None)
        self.store.record_merge(card_id, run_id, progress=progress)
        if not worktree.contains(base):
            worktree.discard_generated()
            modules = initialized_submodules(worktree.path)
            rebase(worktree, worktree.own_base(run["base_head"]), base)
            if modules:
                update_submodules(worktree.path, modules & submodule_paths(worktree.path))
            # The new base may need other dependencies.
            failure = self._setup(worktree, directory / "merge")
            failures = [failure] if failure else self._automatic_checks(
                card,
                worktree,
                role,
                {**run, "base_head": base},
                directory / "merge",
                after_rebase=True,
            )[0]
            if failures:
                restore_branch(worktree, original, keep, sandbox_cleanup=self._sandbox_cleanup)
                reason = (
                    f"將成果套用到專案最新版本「{project.default_branch}」時，自動檢查沒有通過。"
                    "下次執行會先準備好最新內容，請根據該內容修正。"
                )
                self.store.record_merge(card_id, run_id, error="\n".join([reason, *failures]))
                self._reject(card, worktree, [reason, *failures])
                return None
        candidate = worktree.head()
        if target_head(project) != base:
            LOG.info(
                "Target branch advanced while checking %s; retrying merge on the next pass",
                card_id,
            )
            return None
        modules = initialized_submodules(project.repo)
        if modules:
            modules.intersection_update(
                name for name, modes in worktree.changes(base, candidate).items() if modes == ("160000", "160000")
            )
        progress.update(base=base, candidate=candidate, submodules_pending=bool(modules))
        self.store.record_merge(card_id, run_id, progress=progress)
        fast_forward(worktree, candidate, modules)
        return candidate
