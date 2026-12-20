"""Claim, execute, and independently verify queued work."""

import logging
import subprocess
from collections.abc import Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from time import monotonic, sleep, time
from typing import Any, cast

from jsonschema import ValidationError
from yaml import YAMLError

from agent_org import api
from agent_org.adapters.base import (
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
from agent_org.runner.outbox import archive, ingest
from agent_org.runner.prompt import fixed_prefix, load_skills, task_prompt
from agent_org.runner.providers import ProviderRouter, Route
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
        self.router = ProviderRouter(self.root, config, registry)
        # A projects.yaml beside an alternate --config lets deployments keep
        # their own (private) project paths outside the org repo.
        beside_config = self.config_path.parent / "projects.yaml"
        self.projects = load_projects(
            projects_path
            or (
                beside_config
                if beside_config.is_file()
                else self.root / "runner" / "projects.yaml"
            )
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
        self.router.refresh()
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
                self._process_safely,
                [card["id"] for card in self._cards(reconsider_capacity=True)],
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
                    for card in self._cards(reconsider_capacity=sweep_due):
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
            if card["state"] == "in_review":
                self._review(card, worktree, role)
                return
            retry_at = card["capacity_reset_at"]
            if card["waiting_capacity"] and retry_at and retry_at > time():
                history = self.store.history(card_id)
                if history and history[-1]["reason"] == "session_busy":
                    return
            route, reset_at = self.router.select(role, card, worktree.path)
            if route is None:
                if not card["waiting_capacity"] or retry_at != reset_at:
                    self.store.waiting_capacity(card_id, reset_at=reset_at)
                return
            if card["waiting_capacity"]:
                self.store.clear_waiting_capacity(card_id)
            timeout = role["routing"]["timeout_seconds"]
            claimed = self.store.claim(
                card_id,
                lease_seconds=timeout * 2 + 120,
                limits=self.config.limits,
                provider=route.adapter.provider,
                profile=route.profile,
                model=route.model.name if route.model else None,
                role_version=role["version"],
                model_tier=card.get("model_tier", role["routing"]["model_tier"]),
            )
            if claimed is not None:
                self._execute(claimed, worktree, role_dir, role, route)

    def _execute(
        self,
        card: Card,
        worktree: Worktree,
        role_dir: Path,
        role: dict[str, Any],
        route: Route,
    ) -> None:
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
            self.store.requeue_no_penalty(
                card_id, run_id, reason="session_busy", retry_at=time() + POLL_SECONDS
            )
            return
        update: Session | None = None
        try:
            baseline = worktree.prepare()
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
            previous = next(
                (row for row in reversed(past_runs[:-1]) if row["submission"]), None
            )
            if previous and previous["provider"] != route.adapter.provider:
                target_context += (
                    "\n\n## Previous executor handoff\n\n"
                    + previous["submission"]["summary"]
                )
            request = RunRequest(
                prompt=task_prompt(
                    "" if system_prefix else prefix, card, target_context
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
            result, update = execute_session(
                route,
                request,
                saved,
                max_idle=settings["max_idle_seconds"],
                rotate_after=settings["rotate_after_compactions"],
                tools=role["tools"],
                directory=directory,
            )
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
        usage = result.usage or Usage()
        self.store.record_run(
            run_id,
            RunLog(
                role_version=role["version"],
                skill_commit_sha=self.revision,
                exit_code=result.exit_code,
                artifact_path=str(directory),
                provider=route.adapter.provider,
                profile=route.profile,
                model=result.model or (route.model.name if route.model else None),
                model_tier=card.get("model_tier", role["routing"]["model_tier"]),
                cli_version=route.cli_version,
                session_id=result.session_id,
                resumed=result.resumed,
                forked=result.forked,
                cached_input_tokens=usage.cached_input_tokens,
                uncached_input_tokens=usage.uncached_input_tokens,
                output_tokens=usage.output_tokens,
                exploration_usage=asdict(result.exploration_usage)
                if result.exploration_usage
                else None,
                modification_usage=asdict(result.modification_usage)
                if result.modification_usage
                else None,
                retrieval=result.retrieval,
                read_only=route.read_only,
                error_kind=result.error,
            ),
        )
        temporary_errors: dict[RunError, TemporaryFailure] = {
            RunError.AUTH: "auth",
            RunError.QUOTA: "quota",
            RunError.SESSION_BUSY: "session_busy",
        }
        if result.error is not None and result.error in temporary_errors:
            queued = self.store.requeue_no_penalty(
                card_id,
                run_id,
                reason=temporary_errors[result.error],
                retry_at=time() + POLL_SECONDS
                if result.error == RunError.SESSION_BUSY
                else None,
            )
            if result.error in (RunError.AUTH, RunError.QUOTA):
                alternative, reset_at = self.router.select(role, queued, worktree.path)
                if alternative is None:
                    self.store.waiting_capacity(card_id, reset_at=reset_at)
            return
        reviewed = self.store.complete(card_id, run_id)
        self._review(reviewed, worktree, role)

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
            return f"{name}: {_run_error(error)}"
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
            model_tier=tier,
            cli_version=route.cli_version,
            read_only=route.read_only,
        )
        started = self.store.start_review_run(
            card["id"],
            run["run_id"],
            limits=self.config.limits,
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
                    effort=route.model.effort if route.model else None,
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
        failures, passed = self._automatic_checks(card, worktree, role, run, directory)
        enabled = self.store.review_enabled()
        criteria = role.get("verify", {}).get("rubric", []) + card["acceptance"]
        if not failures and enabled and criteria:
            verdict = self._independent_review(
                card, worktree, role, run, criteria, passed
            )
            if verdict["status"] == "unsure":
                self.store.block_review(card_id, run_id, reason=verdict["reason"])
                self._cleanup(worktree)
                return
            if verdict["status"] == "fail":
                failures.append(verdict["reason"])
        if failures:
            final = self.store.reject(
                card_id,
                run_id,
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
        else:
            final = self.store.review(card_id, run_id, review_skipped=not enabled)
        if final["state"] in ("done", "blocked"):
            self._cleanup(worktree)
