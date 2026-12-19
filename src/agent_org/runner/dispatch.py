"""Claim, execute, and independently verify queued work."""

import logging
import subprocess
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from time import monotonic, sleep, time
from typing import Any

from jsonschema import ValidationError
from yaml import YAMLError

from agent_org import api
from agent_org.adapters.base import (
    Adapter,
    Capability,
    RunError,
    RunRequest,
    RunResult,
    Usage,
)
from agent_org.adapters.registry import AdapterRegistry
from agent_org.board import Board, Card, InvalidTransition, RunLog, TemporaryFailure
from agent_org.config import RunnerConfig, load_projects
from agent_org.mcp_server import mcp_command
from agent_org.runner.prompt import fixed_prefix, load_skills, task_prompt
from agent_org.runner.worktree import Worktree, card_lock, git, safe_component

LOG = logging.getLogger(__name__)
POLL_SECONDS = 1
SWEEP_SECONDS = 60
CHECK_TIMEOUT = 600
ISOLATION = frozenset({Capability.WORKSPACE_WRITE_SANDBOX, Capability.MCP_STDIO})
HEADLESS = ISOLATION | {Capability.RUN_HEADLESS, Capability.SET_CWD}


def _summary(text: str) -> str:
    return " ".join(text[-4000:].split())[-1000:]


def _run_error(error: Exception) -> str:
    if isinstance(error, subprocess.CalledProcessError):
        return _summary(error.stderr or error.stdout or str(error))
    return _summary(str(error)) or type(error).__name__


def _write_log(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", errors="replace")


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
        self.store = Board.from_config(config)
        self.registry = registry
        self.projects = load_projects(
            projects_path or self.root / "runner" / "projects.yaml"
        )
        revision = git(
            self.root,
            "-c",
            f"safe.directory={self.root.as_posix()}",
            "rev-parse",
            "HEAD",
            check=False,
        )
        self.revision = revision.stdout.strip() if revision.returncode == 0 else None

    def _adapter(self, role: dict[str, Any], card: Card) -> Adapter | None:
        routing = role["routing"]
        providers = [routing["preferred_cli"], routing["fallback_cli"]]
        history = self.store.history(card["id"])
        if history and history[-1]["reason"] in ("auth", "quota", "session_busy"):
            previous = self.store.get_run(history[-1]["run_id"])
            if previous:
                providers.sort(key=lambda provider: provider == previous["provider"])
        for provider in (*providers, "fake"):
            adapter = self.registry.get(provider)
            if adapter is not None and HEADLESS <= adapter.capabilities:
                return adapter
        return None

    def _cards(self) -> Iterable[Card]:
        for card in self.store.list(state="in_review"):
            yield card
        if not self.store.is_stopped():
            now = time()
            for card in self.store.list(state="queued"):
                if (
                    card.get("kind", "task") == "task"
                    and not card["dispatch_hold"]
                    and (
                        not card["waiting_capacity"]
                        or (
                            card["capacity_reset_at"] is not None
                            and card["capacity_reset_at"] <= now
                        )
                    )
                ):
                    yield card

    def _cleanup(self, worktree: Worktree) -> None:
        try:
            worktree.cleanup()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            LOG.warning(
                "Worktree cleanup will be retried for %s: %s",
                worktree.path,
                _run_error(error),
            )

    def _maintenance(self) -> None:
        self.store.reclaim_expired_leases()
        self.store.refresh_budget_holds(self.config.limits)
        for state in ("done", "blocked"):
            for card in self.store.list(state=state):
                project = self.projects.get(card["project"])
                if project is None:
                    continue
                try:
                    worktree = Worktree.for_card(
                        project, self.config.runtime_root, card["id"]
                    )
                    if worktree.path.exists():
                        with card_lock(self.config.runtime_root, card["id"]) as locked:
                            current = self.store.get(card["id"])
                            if (
                                locked
                                and current
                                and current["state"] in ("done", "blocked")
                            ):
                                self._cleanup(worktree)
                except ValueError as error:
                    LOG.warning("Cannot locate worktree for %s: %s", card["id"], error)

    def run_once(self) -> None:
        self._maintenance()
        with ThreadPoolExecutor(max_workers=self.config.limits.max_concurrency) as pool:
            for _ in pool.map(
                self._process_safely, [card["id"] for card in self._cards()]
            ):
                pass

    def run(self) -> None:
        """Observe commits with data_version, with a periodic lease/retry sweep."""
        active: dict[str, Future[None]] = {}
        with (
            self.store.watch() as watch,
            ThreadPoolExecutor(max_workers=self.config.limits.max_concurrency) as pool,
        ):
            version = -1
            sweep_at = 0.0
            while True:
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
                if revision != version or finished or sweep_due:
                    version = revision
                    for card in self._cards():
                        if len(active) >= self.config.limits.max_concurrency:
                            break
                        card_id = card["id"]
                        if card_id not in active:
                            active[card_id] = pool.submit(self._process_safely, card_id)
                sleep(POLL_SECONDS)

    def _process_safely(self, card_id: str) -> None:
        try:
            self._process(card_id)
        except InvalidTransition as error:
            LOG.info("Card %s changed while processing: %s", card_id, error)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            LOG.exception("Could not dispatch card %s", card_id)

    def _process(self, card_id: str) -> None:
        try:
            safe_component(card_id)
        except ValueError as error:
            self.store.block(card_id, reason=str(error))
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
                return
            worktree = Worktree.for_card(project, self.config.runtime_root, card_id)
            if card["state"] == "in_review":
                self._review(card, worktree)
                return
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
                self._cleanup(worktree)
                return
            adapter = self._adapter(role, card)
            if adapter is None:
                self.store.waiting_capacity(card_id, reset_at=time() + SWEEP_SECONDS)
                return
            timeout = role["routing"]["timeout_seconds"]
            claimed = self.store.claim(
                card_id,
                lease_seconds=timeout + 120,
                limits=self.config.limits,
                provider=adapter.provider,
                role_version=role["version"],
                model_tier=card.get("model_tier", role["routing"]["model_tier"]),
            )
            if claimed is not None:
                self._execute(claimed, worktree, role_dir, role, adapter)

    def _execute(
        self,
        card: Card,
        worktree: Worktree,
        role_dir: Path,
        role: dict[str, Any],
        adapter: Adapter,
    ) -> None:
        card_id, run_id = card["id"], card["run_id"]
        directory = self.config.runtime_root / "runs" / run_id
        try:
            baseline = worktree.prepare()
            self.store.prepare_run(card_id, run_id, baseline)
            skills = load_skills(self.root, role)
            for skill in skills.values():
                if skill.preload:
                    self.store.record_skill(
                        role["id"], run_id, skill.log_entry(), card_id=card_id
                    )
            prefix = fixed_prefix(self.root, role_dir, skills)
            request = RunRequest(
                prompt=task_prompt(
                    prefix, card, worktree.target_instructions(baseline)
                ),
                cwd=worktree.path,
                timeout_seconds=role["routing"]["timeout_seconds"],
                mcp_cmd=mcp_command(
                    self.root, self.config_path, role["id"], run_id, card_id
                ),
                writable_root=worktree.path,
                token_budget=card["token_budget"],
            )
            result = adapter.run_headless(request, tools=role["tools"])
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
        _write_log(directory / "stdout.log", result.stdout)
        _write_log(directory / "stderr.log", result.stderr)
        usage = result.usage or Usage()
        self.store.record_run(
            run_id,
            RunLog(
                role_version=role["version"],
                skill_commit_sha=self.revision,
                exit_code=result.exit_code,
                artifact_path=str(directory),
                provider=adapter.provider,
                profile=result.profile,
                model=result.model,
                model_tier=card.get("model_tier", role["routing"]["model_tier"]),
                cli_version=result.cli_version,
                session_id=result.session_id,
                resumed=result.resumed,
                forked=result.forked,
                cached_input_tokens=usage.cached_input_tokens,
                uncached_input_tokens=usage.uncached_input_tokens,
                output_tokens=usage.output_tokens,
                error_kind=result.error,
            ),
        )
        temporary_errors: dict[RunError, TemporaryFailure] = {
            RunError.AUTH: "auth",
            RunError.QUOTA: "quota",
            RunError.SESSION_BUSY: "session_busy",
        }
        if result.error is not None and result.error in temporary_errors:
            self.store.requeue_no_penalty(
                card_id,
                run_id,
                reason=temporary_errors[result.error],
                retry_at=time() + SWEEP_SECONDS,
            )
            return
        reviewed = self.store.complete(card_id, run_id)
        self._review(reviewed, worktree)

    def _check(
        self, worktree: Worktree, directory: Path, name: str, command: str
    ) -> str | None:
        try:
            result = subprocess.run(
                command,
                shell=True,
                cwd=worktree.path,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=CHECK_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            return f"{name}: {_run_error(error)}"
        output = f"{result.stdout}\n{result.stderr}"
        _write_log(directory / f"{name}.log", output)
        if result.returncode:
            return f"{name} failed (exit {result.returncode}): {_summary(output)}"
        return None

    def _review(self, card: Card, worktree: Worktree) -> None:
        card_id, run_id = card["id"], card["run_id"]
        directory = self.config.runtime_root / "runs" / run_id
        run = self.store.get_run(run_id)
        failures: list[str] = []
        try:
            if (
                run is None
                or run["exit_code"] != 0
                or run["error_kind"]
                or not run["base_head"]
            ):
                stderr = directory / "stderr.log"
                raise ValueError(
                    _summary(stderr.read_text(encoding="utf-8"))
                    if stderr.is_file()
                    else "The executor did not finish successfully"
                )
            baseline = run["base_head"]
            head = worktree.verify_commit(baseline)
            for name, command in (
                ("test", worktree.project.test),
                ("lint", worktree.project.lint),
            ):
                if failure := self._check(worktree, directory, name, command):
                    failures.append(failure)
            if worktree.verify_commit(baseline) != head:
                failures.append(
                    "The branch changed while acceptance checks were running"
                )
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failures.append(_run_error(error))
        if failures:
            reason = "\n".join(failures)
            final = self.store.reject(
                card_id,
                run_id,
                reason=reason,
                lesson={
                    "summary": f"Resolve the acceptance failure before resubmitting: {failures[0]}",
                    "applies_to": {
                        "paths": card["scope"]["paths"],
                        "labels": card["labels"],
                    },
                    "source_card": card_id,
                },
            )
        else:
            final = self.store.review(card_id, run_id)
        if final["state"] in ("done", "blocked"):
            self._cleanup(worktree)
