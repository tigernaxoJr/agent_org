"""Claim, execute, and independently verify queued work."""

import json
import logging
import sqlite3
import subprocess
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from threading import Event
from time import monotonic, sleep, time
from typing import Any, TypedDict, cast

from jsonschema import ValidationError
from yaml import YAMLError

from agent_org import api
from agent_org.adapters.base import (
    Capability,
    PhaseSplitMethod,
    RunError,
    RunRequest,
    RunResult,
    Usage,
)
from agent_org.adapters.registry import AdapterRegistry
from agent_org.board import Board, Card, InvalidTransition, RunLog, TemporaryFailure
from agent_org.config import (
    Project,
    RunnerConfig,
    load_max_concurrency,
    load_projects,
    projects_file,
)
from agent_org.index import KnowledgeIndex
from agent_org.mcp_server import mcp_command
from agent_org.runner.merge import (
    MergeBlocked,
    MergeConflict,
    project_merge_lock,
    rebase,
    restore_branch,
    target_head,
)
from agent_org.runner.outbox import archive, ingest
from agent_org.runner.prompt import fixed_prefix, load_skills, task_prompt
from agent_org.runner.providers import ProviderRouter, Route, profile_directory
from agent_org.runner.sessions import execute_session
from agent_org.runner.verification import (
    REVIEW_INSTRUCTIONS,
    check_commands,
    review_evidence,
    review_input,
    review_result,
    validate_artifacts,
    verify_scope,
)
from agent_org.runner.worktree import Worktree, card_lock, git, safe_component
from agent_org.state import Session

LOG = logging.getLogger(__name__)
POLL_SECONDS = 1
SWEEP_SECONDS = 60
CHECK_TIMEOUT = 600
ISOLATION = frozenset({Capability.WORKSPACE_WRITE_SANDBOX, Capability.MCP_STDIO})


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
        read_only=route.read_only,
        error_kind=result.error,
    )


def _summary(text: str) -> str:
    return " ".join(text[-4000:].split())[-1000:]


def _run_error(error: Exception) -> str:
    if isinstance(error, subprocess.CalledProcessError):
        return _summary(error.stderr or error.stdout or str(error))
    return _summary(str(error)) or type(error).__name__


def _write_log(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", errors="replace")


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
    return previous["submission"]["summary"]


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
        self._concurrency_error: str | None = None
        self.store = Board.from_config(config)
        self.index = KnowledgeIndex(config.runtime_root)
        self.router = ProviderRouter(self.root, config, registry, store=self.store)
        # A projects.yaml beside an alternate --config lets deployments keep
        # their own (private) project paths outside the org repo.
        self.projects_path = projects_path or projects_file(self.root, self.config_path)
        self.projects: dict[str, Project] = {}
        self._projects_stamp: int | None = None
        self._projects_error: str | None = None
        if self.projects_path.is_file():
            self.projects = load_projects(self.projects_path)
            self._projects_stamp = self.projects_path.stat().st_mtime_ns
        revision = git(
            self.root,
            "-c",
            f"safe.directory={self.root.as_posix()}",
            "rev-parse",
            "HEAD",
            check=False,
        )
        self.revision = revision.stdout.strip() if revision.returncode == 0 else None

    def _cards(self, *, reconsider_capacity: bool = False) -> Iterable[Card]:
        for card in self.store.list(state="in_review"):
            yield card
        if not self.store.is_stopped():
            now = time()
            for card in self.store.list(state="queued"):
                if (
                    card.get("kind", "task") == "task"
                    and not card["dispatch_hold"]
                    and (
                        reconsider_capacity
                        or not card["waiting_capacity"]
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

    def _cleanup(self, worktree: Worktree, merged_sha: str | None = None) -> None:
        if merged_sha and worktree.project.keep_merged_worktree:
            return
        try:
            worktree.cleanup(sandbox_cleanup=self._sandbox_cleanup)
            if merged_sha and not worktree.project.keep_merged_branch:
                worktree.delete_merged_branch(merged_sha)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            LOG.warning(
                "Worktree cleanup will be retried for %s: %s",
                worktree.path,
                _run_error(error),
            )

    def _index_card(self, card_id: str) -> None:
        try:
            self.index.update_card(self.store, card_id)
        except Exception:
            LOG.warning("Knowledge index update failed for %s", card_id, exc_info=True)

    def _maintenance(self) -> None:
        self.router.refresh()
        self.store.reclaim_expired_leases()
        self.router.state.reclaim_expired_paths()
        self.store.refresh_budget_holds(self.limits)
        for state in ("done", "blocked"):
            for card in self.store.list(state=state):
                project = self.projects.get(card["project"])
                if project is None:
                    continue
                try:
                    worktree = Worktree.for_card(
                        project, self.config.runtime_root, card["id"]
                    )
                    if worktree.path.exists() or (
                        state == "done"
                        and project.auto_merge
                        and not project.keep_merged_branch
                    ):
                        with card_lock(self.config.runtime_root, card["id"]) as locked:
                            current = self.store.get(card["id"])
                            if (
                                locked
                                and current
                                and current["state"] in ("done", "blocked")
                            ):
                                merged = next(
                                    (
                                        row.get("merged_sha")
                                        for row in reversed(
                                            self.store.runs_for_card(card["id"])
                                        )
                                        if row.get("merged_sha")
                                    ),
                                    None,
                                )
                                self._cleanup(worktree, merged)
                except ValueError as error:
                    LOG.warning("Cannot locate worktree for %s: %s", card["id"], error)

    def _reload_concurrency(self) -> bool:
        try:
            maximum = load_max_concurrency(self.config_path)
        except (OSError, ValueError, TypeError, YAMLError) as error:
            detail = _run_error(error)
            if detail != self._concurrency_error:
                LOG.warning(
                    "Could not reload max_concurrency; keeping %s: %s",
                    self.limits.max_concurrency,
                    detail,
                )
                self._concurrency_error = detail
            return False
        self._concurrency_error = None
        if maximum == self.limits.max_concurrency:
            return False
        self.limits = replace(self.limits, max_concurrency=maximum)
        return True

    def run_once(self) -> None:
        self._reload_concurrency()
        self._reload_projects()
        self._maintenance()
        with ThreadPoolExecutor(max_workers=self.limits.max_concurrency) as pool:
            for _ in pool.map(
                self._process_safely,
                [card["id"] for card in self._cards(reconsider_capacity=True)],
            ):
                pass

    def _reload_projects(self) -> bool:
        try:
            if self._projects_stamp is None and not self.projects_path.is_file():
                return False
            stamp = self.projects_path.stat().st_mtime_ns
            if stamp == self._projects_stamp:
                return False
            projects = load_projects(self.projects_path)
        except (OSError, ValueError, TypeError, YAMLError) as error:
            detail = _run_error(error)
            if detail != self._projects_error:
                LOG.warning("Could not reload projects: %s", detail)
            self._projects_error = detail
            return False
        self.projects = projects
        self._projects_stamp = stamp
        self._projects_error = None
        return True

    def run(self, shutdown: Event | None = None) -> None:
        """Observe commits with data_version, with a periodic lease/retry sweep."""
        active: dict[str, Future[None]] = {}
        pool = ThreadPoolExecutor(max_workers=self.limits.max_concurrency)
        try:
            with self.store.watch() as watch:
                version = -1
                sweep_at = 0.0
                while shutdown is None or not shutdown.is_set():
                    reloaded = self._reload_concurrency()
                    projects_changed = self._reload_projects()
                    if reloaded:
                        pool.shutdown(wait=False)
                        pool = ThreadPoolExecutor(
                            max_workers=self.limits.max_concurrency
                        )
                    finished = [
                        card_id for card_id, future in active.items() if future.done()
                    ]
                    for card_id in finished:
                        active.pop(card_id).result()
                    revision = watch.execute("PRAGMA data_version").fetchone()[0]
                    now = monotonic()
                    sweep_due = now >= sweep_at
                    if sweep_due:
                        self._maintenance()
                        sweep_at = now + SWEEP_SECONDS
                    if revision != version or finished or sweep_due or reloaded or projects_changed:
                        version = revision
                        for card in self._cards(reconsider_capacity=sweep_due):
                            if len(active) >= self.limits.max_concurrency or (
                                shutdown is not None and shutdown.is_set()
                            ):
                                break
                            card_id = card["id"]
                            if card_id not in active:
                                active[card_id] = pool.submit(
                                    self._process_safely, card_id
                                )
                    if shutdown is not None:
                        shutdown.wait(POLL_SECONDS)
                    else:
                        sleep(POLL_SECONDS)
        finally:
            pool.shutdown()
            wait(active.values())

    def _process_safely(self, card_id: str) -> None:
        try:
            self._process(card_id)
        except InvalidTransition as error:
            LOG.info("Card %s changed while processing: %s", card_id, error)
        except (
            OSError,
            ValueError,
            RuntimeError,
            sqlite3.Error,
            subprocess.SubprocessError,
        ):
            LOG.exception("Could not dispatch card %s", card_id)

    def _process(self, card_id: str) -> None:
        try:
            safe_component(card_id)
        except ValueError as error:
            self.store.block(card_id, reason=str(error))
            self._index_card(card_id)
            return
        with card_lock(self.config.runtime_root, card_id) as locked:
            card = self.store.get(card_id)
            if (
                not locked
                or card is None
                or card["state"] not in ("queued", "in_review")
            ):
                return
            project = self.projects.get(card["project"])
            if project is None:
                self.store.block(card_id, reason=f"Unknown project: {card['project']}")
                self._index_card(card_id)
                return
            worktree = Worktree.for_card(project, self.config.runtime_root, card_id)
            try:
                role_dir, role = api.role_package(self.root, card["role_id"])
            except (
                OSError,
                TypeError,
                ValueError,
                ValidationError,
                YAMLError,
            ) as error:
                self.store.block(card_id, reason=_run_error(error))
                self._index_card(card_id)
                self._cleanup(worktree)
                return
            if card["state"] == "in_review":
                self._review(card, worktree, role)
                return
            retry_at = card["capacity_reset_at"]
            if card["waiting_capacity"] and retry_at and retry_at > time():
                history = self.store.history(card_id)
                if history and history[-1]["reason"] == "session_busy":
                    return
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
                if not card["waiting_capacity"] or retry_at != reset_at:
                    self.store.waiting_capacity(card_id, reset_at=reset_at)
                return
            paths = card["scope"]["paths"]
            use_paths = bool(paths) or not route.read_only
            if use_paths and self.router.state.paths_busy(project.id, paths):
                return
            if card["waiting_capacity"]:
                self.store.clear_waiting_capacity(card_id)
            timeout = role["routing"]["timeout_seconds"]
            claimed = self.store.claim(
                card_id,
                lease_seconds=timeout * 2 + 120,
                limits=self.limits,
                serialize_lane=self.config.lane_reuse,
                provider=route.adapter.provider,
                profile=route.profile,
                model=route.model.name if route.model else None,
                role_version=role["version"],
                model_tier=card.get("model_tier", role["routing"]["model_tier"]),
            )
            if claimed is not None:
                self._run_claimed(claimed, worktree, role_dir, role, route, use_paths)

    def _run_claimed(
        self,
        card: Card,
        worktree: Worktree,
        role_dir: Path,
        role: dict[str, Any],
        route: Route,
        use_paths: bool,
    ) -> None:
        card_id, run_id = card["id"], card["run_id"]
        project = worktree.project.id
        state = self.router.state
        try:
            if use_paths and not state.acquire_paths(
                project,
                card_id,
                run_id,
                card["scope"]["paths"],
                card["lease_expires_at"],
            ):
                self.store.release_dispatch(card_id, run_id, reason="path_busy")
                return
            try:
                temporary = self._execute(card, worktree, role_dir, role, route)
            finally:
                if use_paths:
                    state.release_paths(project, card_id, run_id)
        except Exception:
            try:
                self.store.release_dispatch(
                    card_id, run_id, reason="dispatch_interrupted"
                )
            except InvalidTransition:
                pass
            raise
        if temporary is not None:
            queued = self.store.requeue_no_penalty(
                card_id,
                run_id,
                reason=temporary,
                retry_at=time() + POLL_SECONDS if temporary == "session_busy" else None,
            )
            if temporary in ("auth", "quota"):
                alternative, reset_at = self.router.select(role, queued, worktree.path)
                if alternative is None:
                    self.store.waiting_capacity(card_id, reset_at=reset_at)
            return
        reviewed = self.store.complete(card_id, run_id)
        self._review(reviewed, worktree, role)

    def _execute(
        self,
        card: Card,
        worktree: Worktree,
        role_dir: Path,
        role: dict[str, Any],
        route: Route,
    ) -> TemporaryFailure | None:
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
        try:
            baseline = worktree.prepare()
            setup = worktree.project.setup
            if setup and (failure := self._check(worktree, directory, "setup", setup)):
                raise RuntimeError(failure)
            if not route.read_only:
                # Work committed by an earlier attempt still counts on a retry, for example
                # when only the result submission was rejected.
                baseline = worktree.original_base(
                    baseline,
                    (row["base_head"] for row in self.store.runs_for_card(card_id)),
                )
            self.store.prepare_run(card_id, run_id, baseline)
            use_mcp = Capability.MCP_STDIO in route.capabilities
            if not use_mcp:
                if git(worktree.path, "ls-files", "--", ".org-outbox").stdout:
                    raise ValueError(
                        "The repository tracks the reserved .org-outbox directory"
                    )
                archive(worktree.path, directory / "previous-outbox")
            skills = load_skills(self.root, role)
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
            target_context = worktree.target_instructions(baseline)
            past_runs = self.store.runs_for_card(card_id)
            handoff = executor_handoff(past_runs[:-1], route)
            if handoff:
                target_context += "\n\n## Previous executor handoff\n\n" + handoff
            human_note = next(
                (
                    event["reason"]
                    for event in reversed(self.store.history(card_id))
                    if event["from_state"] == "blocked"
                    and event["to_state"] == "queued"
                ),
                None,
            )
            request = RunRequest(
                prompt=task_prompt(
                    "" if system_prefix else prefix,
                    card,
                    target_context,
                    human_note=human_note,
                ),
                cwd=worktree.path,
                timeout_seconds=role["routing"]["timeout_seconds"],
                mcp_cmd=mcp_command(
                    self.root, self.config_path, role["id"], run_id, card_id
                )
                if use_mcp
                else (),
                writable_root=worktree.path
                if Capability.WORKSPACE_WRITE_SANDBOX in route.capabilities
                else None,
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
                git_safe_dirs=(worktree.path,),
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
            try:
                result, update = execute_session(
                    route,
                    request,
                    saved,
                    max_idle=settings["max_idle_seconds"],
                    rotate_after=settings["rotate_after_compactions"],
                    tools=role["tools"],
                    directory=directory,
                    parent=parent,
                )
            finally:
                if parent_key and parent:
                    state.finish_fork(parent_key.provider, parent.session_id, run_id)
            if not use_mcp and result.error not in {
                RunError.AUTH,
                RunError.QUOTA,
                RunError.SESSION_BUSY,
            }:
                try:
                    if git(worktree.path, "ls-files", "--", ".org-outbox").stdout:
                        raise ValueError("The executor must not commit outbox files")
                    ingest(self.store, worktree.path, directory, role, run_id, card_id)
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
            result = RunResult(
                exit_code=1, stderr=_run_error(error), error=RunError.OTHER
            )
        finally:
            if key:
                self.router.state.finish(key, run_id, update=update)
        retry_at = time() + SWEEP_SECONDS
        self.router.observe(route, run_id, result, retry_at=retry_at)
        _write_log(directory / "stdout.log", result.stdout)
        _write_log(directory / "stderr.log", result.stderr)
        retrieval = (self.store.get_run(run_id) or {}).get("retrieval", [])
        self.store.record_run(
            run_id,
            headless_log(
                route, role, result, model_tier=card.get("model_tier"),
                revision=self.revision, directory=directory, retrieval=retrieval,
            ),
        )
        if (directory / "handoff.txt").is_file():
            self._index_card(card_id)
        temporary_errors: dict[RunError, TemporaryFailure] = {
            RunError.AUTH: "auth",
            RunError.QUOTA: "quota",
            RunError.SESSION_BUSY: "session_busy",
        }
        return temporary_errors.get(result.error) if result.error is not None else None

    def _check(
        self, worktree: Worktree, directory: Path, name: str, command: str | list[str]
    ) -> str | None:
        try:
            result = subprocess.run(
                command,
                shell=isinstance(command, str),
                cwd=worktree.path,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=CHECK_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            output = ""
            if isinstance(error, subprocess.TimeoutExpired):
                for part in (error.stdout, error.stderr):
                    if part:
                        output += part.decode("utf-8", errors="replace") if isinstance(part, bytes) else part
            message = f"{name} failed (exit unavailable): {_run_error(error)}"
            _write_log(directory / f"{name}.log", f"{output}\n{message}")
            return f"{message}: {_summary(output)}"
        output = f"{result.stdout}\n{result.stderr}"
        _write_log(directory / f"{name}.log", output)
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
    ) -> tuple[list[str], list[str]]:
        failures: list[str] = []
        passed: list[str] = []
        try:
            if (
                not run
                or run["exit_code"] != 0
                or run["error_kind"]
                or not run["base_head"]
            ):
                stderr = directory / "stderr.log"
                summary = (
                    _summary(stderr.read_text(encoding="utf-8"))
                    if stderr.is_file()
                    else ""
                )
                raise ValueError(summary or "The executor did not finish successfully")
            baseline = run["base_head"]
            if run["read_only"]:
                worktree.verify_read_only(baseline)
                if not run["submission"]:
                    raise ValueError("A read-only run must submit its result")
                head = baseline
                passed.append("Read-only worktree unchanged")
            else:
                if not after_rebase:
                    worktree.commit_pending(f"org({card['id']}): {card['title']}")
                head = worktree.verify_commit(baseline)
                verify_scope(worktree, baseline, head, card["scope"]["paths"])
                passed.append("New commit verified within card scope")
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
            if run["read_only"]:
                worktree.verify_read_only(baseline)
            elif worktree.verify_commit(baseline) != head:
                failures.append(
                    "The branch changed while automatic checks were running"
                )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failures.append(_run_error(error))
        return failures, passed

    def _independent_review(
        self,
        card: Card,
        worktree: Worktree,
        role: dict[str, Any],
        run: dict[str, Any],
        criteria: list[str],
        passed: list[str],
    ) -> dict[str, str]:
        def unsure(reason: str) -> dict[str, str]:
            return {"status": "unsure", "reason": reason}

        try:
            evidence = review_evidence(worktree, run)
        except (OSError, ValueError, subprocess.SubprocessError):
            return unsure("Independent review could not read the submitted evidence")
        data = review_input(criteria, evidence, passed)
        prompt = f"{REVIEW_INSTRUCTIONS}\n\n{data}"
        input_id = sha256(prompt.encode("utf-8")).hexdigest()
        runs = self.store.runs_for_card(card["id"])
        for row in reversed(runs):
            if (
                row["review_of"] == run["run_id"]
                and row["review_input"] == input_id
                and row["review_result"] is not None
            ):
                return cast(dict[str, str], row["review_result"])
        used_providers = {
            row["provider"]
            for row in runs
            if row["phase"] == "execute" and row["provider"]
        }
        used_models = {
            row["model"] for row in runs if row["phase"] == "execute" and row["model"]
        }
        tier = role.get("verify", {}).get("review_tier", "low")
        route, _ = self.router.select(
            role,
            {**card, "model_tier": tier},
            worktree.path,
            review_avoid=(used_providers, used_models),
        )
        if route is None:
            return unsure("Independent review has no available provider")
        log = RunLog(
            role_version=role["version"],
            skill_commit_sha=self.revision,
            provider=route.adapter.provider,
            profile=route.profile,
            model=route.model.name if route.model else None,
            effort=route.model.effort if route.model else None,
            model_tier=tier,
            cli_version=route.cli_version,
            read_only=route.read_only,
        )
        started = self.store.start_review_run(
            card["id"],
            run["run_id"],
            limits=self.limits,
            review_input=input_id,
            log=log,
        )
        if started is None:
            return unsure("Independent review has no token budget remaining")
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
                    writable_root=None if route.read_only else cwd,
                    token_budget=budget,
                    persistent_accounting=True,
                    read_only=route.read_only,
                    allow_outbox=False,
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
        usage = result.usage_cumulative or result.usage or Usage()
        verdict = (
            review_result(result.message or result.stdout, len(criteria))
            if result.exit_code == 0
            and result.error is None
            and not (result.resumed or result.forked)
            else unsure(
                "Independent review did not finish successfully in a fresh session"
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
        self.router.observe(route, review_id, result, retry_at=time() + SWEEP_SECONDS)
        _write_log(directory / "stdout.log", result.stdout)
        _write_log(directory / "stderr.log", result.stderr)
        return verdict

    def _review(self, card: Card, worktree: Worktree, role: dict[str, Any]) -> None:
        card_id, run_id = card["id"], card["run_id"]
        directory = self.config.runtime_root / "runs" / run_id
        run = self.store.get_run(run_id) or {}
        if run.get("merge_progress"):
            progress = json.loads(run["merge_progress"])
            self._merge(card, worktree, role, run, directory, progress)
            return
        failures, passed = self._automatic_checks(card, worktree, role, run, directory)
        enabled = self.store.review_enabled()
        criteria = role.get("verify", {}).get("rubric", []) + card["acceptance"]
        if not failures and enabled and criteria:
            verdict = self._independent_review(
                card, worktree, role, run, criteria, passed
            )
            if verdict["status"] == "unsure":
                self.store.block_review(card_id, run_id, reason=verdict["reason"])
                self._index_card(card_id)
                self._cleanup(worktree)
                return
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
            self._cleanup(worktree)

    def _reject(self, card: Card, worktree: Worktree, failures: list[str]) -> None:
        card_id = card["id"]
        final = self.store.reject(
            card_id,
            card["run_id"],
            reason="\n".join(failures),
            lesson={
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
            self._cleanup(worktree)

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
        project = worktree.project
        with project_merge_lock(self.config.runtime_root, project):
            candidate = progress.get("candidate")
            default_ref = f"refs/heads/{project.default_branch}"
            if (
                not candidate
                or git(
                    project.repo,
                    "merge-base",
                    "--is-ancestor",
                    candidate,
                    default_ref,
                    check=False,
                ).returncode
                != 0
            ):
                original = progress["original"]
                try:
                    if run.get("merge_progress"):
                        restore_branch(worktree, original)
                    base = target_head(project)
                    progress.pop("candidate", None)
                    self.store.record_merge(card_id, run_id, progress=progress)
                    rebase(worktree, run["base_head"], base)
                    failures, _ = self._automatic_checks(
                        card,
                        worktree,
                        role,
                        {**run, "base_head": base},
                        directory / "merge",
                        after_rebase=True,
                    )
                    if failures:
                        restore_branch(worktree, original)
                        reason = "Post-rebase automatic checks failed"
                        self.store.record_merge(
                            card_id, run_id, error="\n".join([reason, *failures])
                        )
                        self._reject(card, worktree, [reason, *failures])
                        return
                    candidate = worktree.head()
                    if target_head(project) != base:
                        LOG.info(
                            "Target branch advanced while checking %s; retrying merge on the next pass",
                            card_id,
                        )
                        return
                    self.store.record_merge(
                        card_id, run_id, progress={**progress, "candidate": candidate}
                    )
                    result = git(
                        project.repo,
                        "merge",
                        "--ff-only",
                        "--no-autostash",
                        candidate,
                        check=False,
                    )
                    if (
                        result.returncode
                        and git(
                            project.repo,
                            "merge-base",
                            "--is-ancestor",
                            candidate,
                            default_ref,
                            check=False,
                        ).returncode
                        != 0
                    ):
                        raise MergeBlocked("Target repo refused the fast-forward merge")
                except MergeBlocked as error:
                    restore_branch(worktree, original)
                    reason = str(error)
                    self.store.record_merge(card_id, run_id, error=reason)
                    self.store.block_review(card_id, run_id, reason=reason)
                    self._index_card(card_id)
                    self._cleanup(worktree)
                    return
                except MergeConflict as error:
                    reason = str(error)
                    self.store.record_merge(card_id, run_id, error=reason)
                    self._reject(card, worktree, [reason])
                    return
            self.store.finish_merge(
                card_id, run_id, candidate, review_skipped=progress["review_skipped"]
            )
            self._index_card(card_id)
            self._cleanup(worktree, candidate)
