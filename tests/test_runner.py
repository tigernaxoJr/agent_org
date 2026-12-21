import asyncio
import io
import json
import os
import shlex
import sqlite3
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from threading import Barrier, Event
from time import time
from typing import ClassVar

import pytest
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent_org import api
from agent_org.adapters.base import (
    Capability,
    PhaseSplit,
    Quota,
    RunError,
    RunResult,
    Usage,
)
from agent_org.adapters.fake import FakeAdapter
from agent_org.adapters.registry import AdapterRegistry
from agent_org.api.http import _response
from agent_org.board import Board
from agent_org.cli import main
from agent_org.config import Limits, RunnerConfig
from agent_org.runner import worktree as worktree_module
from agent_org.runner.dispatch import Runner
from agent_org.runner.prompt import fixed_prefix, load_skills, task_prompt
from agent_org.runner.providers import Model, ProviderRouter
from agent_org.runner.worktree import Worktree, git


def _write_yaml(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


def _python_command(code):
    args = [sys.executable, "-c", code]
    return subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)


@pytest.fixture
def org_repo(tmp_path):
    root = tmp_path / "org"
    target = tmp_path / "target"
    target.mkdir()
    git(target, "init", "-b", "main")
    git(target, "config", "user.email", "fixture@example.test")
    git(target, "config", "user.name", "Runner Fixture")
    git(target, "config", "commit.gpgsign", "false")
    git(target, "config", "core.hooksPath", os.devnull)
    (target / "source.txt").write_text("original\n", encoding="utf-8")
    (target / "AGENTS.md").write_text("Target instructions.\n", encoding="utf-8")
    git(target, "add", "source.txt", "AGENTS.md")
    git(target, "commit", "-m", "Initialize test fixture")
    role = {
        "version": "1",
        "status": "active",
        "title": "Test role",
        "capabilities": [],
        "routing": {
            "model_tier": "medium",
            "allowed_cli": ["codex", "claude"],
            "preferred_cli": "codex",
            "fallback_cli": "claude",
            "timeout_seconds": 20,
        },
        "context_budget": {"max_input_files": 5},
        "session": {
            "reuse": "none",
            "max_idle_seconds": 1,
            "auto_compact_tokens": 10,
            "rotate_after_compactions": 1,
        },
        "skills": [
            {"path": "org-skills/preload", "preload": True},
            {"path": "org-skills/dynamic"},
        ],
    }
    entries = []
    for role_id, tools in (
        (
            "orchestrator",
            ["write_task_card", "get_card", "list_cards", "get_capacity", "get_skill"],
        ),
        ("backend-dev", ["get_card", "submit_result", "get_skill", "write_task_card"]),
    ):
        role_dir = root / "roles" / role_id
        deny = ["write_task_card"] if role_id == "backend-dev" else []
        _write_yaml(
            role_dir / "role.yaml",
            {
                **role,
                "id": role_id,
                "tools": {
                    "allow": tools,
                    "deny": deny,
                },
            },
        )
        (role_dir / "soul.md").write_text("Role soul\n", encoding="utf-8")
        (role_dir / "architecture.md").write_text(
            "Architecture fixture\n", encoding="utf-8"
        )
        entries.append(
            {
                "id": role_id,
                "path": f"roles/{role_id}",
                "title": role["title"],
                "capabilities": [],
                "status": "active",
                "version": "1",
                "model_tier": "medium",
                "preferred_cli": "codex",
            }
        )
    _write_yaml(root / "roles" / "registry.yaml", {"roles": entries})
    for name, content in (
        ("preload", "Preloaded content"),
        ("dynamic", "Dynamic skill content"),
    ):
        skill = root / "org-skills" / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(
            f"---\nname: {name}\ndescription: {name} description\n---\n\n{content}\n",
            encoding="utf-8",
        )
    project = {
        "id": "billing-service",
        "repo": str(target),
        "default_branch": "main",
        "auto_merge": False,
        "test": _python_command(
            "from pathlib import Path; p=Path('source.txt'); "
            "assert 'pass' in p.read_text(), 'fixture test failure'"
        ),
        "lint": _python_command("print('fixture lint passed')"),
    }
    _write_yaml(root / "runner" / "projects.yaml", {"projects": [project]})
    return root, target


class CommitAdapter(FakeAdapter):
    commit = True
    seen_safe_dirs = ()

    def __init__(self, *, passing, count=1):
        super().__init__(
            [
                RunResult(
                    0, "fixture output", usage=Usage(1, 10, 5), model="fixture-model"
                )
            ]
            * count
        )
        self.passing = passing

    def run_headless(self, request, *, tools=None):
        result = super().run_headless(request, tools=tools)
        assert request.cwd == request.writable_root
        assert "Target instructions." in request.prompt
        assert "--card" in request.mcp_cmd
        path = request.cwd / "source.txt"
        text = "pass" if self.passing else "fail"
        with path.open("a", encoding="utf-8") as file:
            file.write(f"{text}\n")
        self.seen_safe_dirs = request.git_safe_dirs
        if self.commit:
            git(request.cwd, "add", "source.txt")
            git(request.cwd, "commit", "-m", "Fixture task")
        return result


def _runner(
    org_repo,
    adapter,
    *,
    tokens_per_card=100,
    tokens_per_day=100,
    max_retries=3,
    max_concurrency=1,
):
    root, _ = org_repo
    config = RunnerConfig(
        root.parent / "runtime",
        Limits(
            tokens_per_card,
            tokens_per_day,
            max_concurrency=max_concurrency,
            max_retries=max_retries,
        ),
    )
    registry = AdapterRegistry()
    registry.register("fake", lambda: adapter)
    # Provider slots are explicitly controlled so live adapters are never launched in tests.
    registry.register("codex", lambda: FakeAdapter([]))
    registry.register("claude", lambda: FakeAdapter([]))
    registry.get("codex").capabilities = frozenset()
    registry.get("claude").capabilities = frozenset()
    return Runner(root, root / "runner" / "config.yaml", config, registry)


def test_setup_runs_in_worktree_before_agent(org_repo, card):
    class SetupAdapter(CommitAdapter):
        def run_headless(self, request, *, tools=None):
            assert (request.cwd / "setup-marker").read_text() == "ready"
            (request.cwd / "setup-marker").unlink()
            return super().run_headless(request, tools=tools)

    runner = _runner(org_repo, SetupAdapter(passing=True))
    project = runner.projects[card["project"]]
    runner.projects[project.id] = replace(project, setup=_python_command(
        "from pathlib import Path; Path('setup-marker').write_text('ready'); print('installed')"
    ))
    runner.store.create_card(card)
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"
    run = runner.store.runs_for_card(card["id"])[0]
    assert "installed" in (Path(run["artifact_path"]) / "setup.log").read_text()
    assert not (org_repo[1] / "setup-marker").exists()


def test_setup_failure_prevents_agent_launch(org_repo, card):
    class UnexpectedAdapter(FakeAdapter):
        def run_headless(self, request, *, tools=None):
            pytest.fail("Agent must not start after setup failure")

    runner = _runner(org_repo, UnexpectedAdapter([]))
    project = runner.projects[card["project"]]
    runner.projects[project.id] = replace(project, setup=_python_command(
        "import sys; print('installation failed'); sys.exit(7)"
    ))
    runner.store.create_card(card)
    runner.run_once()
    run = runner.store.runs_for_card(card["id"])[0]
    assert run["exit_code"] == 1
    assert run["error_kind"] == RunError.OTHER
    directory = Path(run["artifact_path"])
    assert "installation failed" in (directory / "setup.log").read_text()
    assert "exit 7" in (directory / "stderr.log").read_text()


def _merge_runner(org_repo, adapter, *, keep=False, keep_worktree=False):
    runner = _runner(org_repo, adapter)
    project = runner.projects["billing-service"]
    runner.projects[project.id] = replace(
        project,
        auto_merge=True,
        keep_merged_branch=keep,
        keep_merged_worktree=keep_worktree,
    )
    return runner


@pytest.mark.parametrize("scope", [["src/bill/**"], []])
def test_path_locks_gate_parallel_runner_dispatch(org_repo, card, scope):
    release, first, disjoint = Event(), Event(), Event()

    class GatedAdapter(FakeAdapter):
        def run_headless(self, request, *, tools=None):
            if request.cwd.name == card["id"]:
                first.set()
                assert release.wait(20)
            elif request.cwd.name == "T-0003":
                disjoint.set()
            return RunResult(1, "", stderr="End fixture run")

    runner = _runner(org_repo, GatedAdapter([]), max_concurrency=3)
    runner.store.create_card({**card, "scope": {"paths": scope}})
    with ThreadPoolExecutor() as pool:
        task = pool.submit(runner._process, card["id"])
        try:
            assert first.wait(10)
            for id, paths in (
                ("T-0002", ["src/bill/items/*.py"]),
                ("T-0003", ["src/accounts/**"]),
            ):
                runner.store.create_card({**card, "id": id, "scope": {"paths": paths}})
            runner.run_once()
            assert disjoint.is_set() == bool(scope)
            assert runner.store.get("T-0002")["state"] == "queued"
            assert runner.store.get("T-0002")["retry_count"] == 0
            assert runner.store.runs_for_card("T-0002") == []
        finally:
            release.set()
        task.result()
    assert not runner.router.state.paths_busy(card["project"], ["src/bill/**"])


def test_expired_card_lease_reclaims_path_lock(org_repo, card, monkeypatch):
    runner = _runner(org_repo, FakeAdapter([]))
    now = 100.0
    monkeypatch.setattr("agent_org.board.time", lambda: now)
    monkeypatch.setattr("agent_org.state.time", lambda: now)
    runner.store.create_card(card)
    claim = runner.store.claim(card["id"], lease_seconds=5)
    paths = card["scope"]["paths"]
    state = runner.router.state
    args = (card["project"], card["id"])
    assert state.acquire_paths(*args, claim["run_id"], paths, claim["lease_expires_at"])
    assert not state.acquire_paths(args[0], "T-0002", "other", paths, 200)
    now = 106.0
    runner._maintenance()
    assert runner.store.get(card["id"])["state"] == "queued"
    assert state.acquire_paths(*args, "new", paths, 200)
    state.release_paths(*args, claim["run_id"])
    assert state.paths_busy(args[0], paths)


@pytest.mark.parametrize(
    ("keep", "keep_worktree"), [(False, False), (True, False), (False, True)]
)
def test_merge_fast_forwards_latest_main_and_logs_sha(
    org_repo, card, keep, keep_worktree
):
    root, target = org_repo
    initial = git(target, "rev-parse", "HEAD").stdout.strip()

    class AdvancingAdapter(CommitAdapter):
        def run_headless(self, request, *, tools=None):
            result = super().run_headless(request, tools=tools)
            (target / "upstream.txt").write_text("upstream", encoding="utf-8")
            git(target, "add", "upstream.txt")
            git(target, "commit", "-m", "Upstream change")
            self.upstream = git(target, "rev-parse", "HEAD").stdout.strip()
            return result

    adapter = AdvancingAdapter(passing=True)
    runner = _merge_runner(org_repo, adapter, keep=keep, keep_worktree=keep_worktree)
    runner.store.create_card(card)
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"
    head = git(target, "rev-parse", "HEAD").stdout.strip()
    assert (
        head != initial
        and git(target, "rev-parse", "HEAD^").stdout.strip() == adapter.upstream
    )
    assert (target / "source.txt").read_text(encoding="utf-8").endswith("pass\n")
    runner.run_once()
    assert (
        runner.config.runtime_root / "worktrees" / card["id"]
    ).exists() == keep_worktree
    assert bool(git(target, "branch", "--list", f"org/{card['id']}").stdout) == (
        keep or keep_worktree
    )
    assert runner.store.runs_for_card(card["id"])[0]["merged_sha"] == head
    assert runner.store.history(card["id"])[-1]["merged_sha"] == head
    status, history = _response(runner.store, root, f"/card_history/{card['id']}")
    assert status == 200 and history["transitions"][-1]["merged_sha"] == head
    assert history["runs"][0]["merged_sha"] == head
    assert history["card"]["merged_sha"] == head


def test_cleanup_retries_after_git_unregisters_worktree(org_repo, card, monkeypatch, caplog):
    root, target = org_repo
    runner = _merge_runner(org_repo, CommitAdapter(passing=True))
    worktree = runner.config.runtime_root / "worktrees" / card["id"]
    branch = f"org/{card['id']}"
    attempts = []

    def partial_remove(repo, *args, check=True):
        if args[:2] == ("worktree", "remove"):
            moved = worktree.with_name("temporarily-moved")
            worktree.rename(moved)
            git(target, "worktree", "prune", "--expire", "now")
            moved.rename(worktree)
            (worktree / ".venv").mkdir()
            cache = worktree / ".venv" / "cache"
            cache.write_text("leftover", encoding="utf-8")
            cache.chmod(stat.S_IREAD)
            return subprocess.CompletedProcess(args, 1, "", "Directory not empty")
        return git(repo, *args, check=check)

    rmtree = worktree_module.shutil.rmtree

    def temporarily_locked(path, **kwargs):
        if path == worktree:
            attempts.append(path)
            if len(attempts) == 1:
                raise PermissionError("File is still open")
        rmtree(path, **kwargs)

    monkeypatch.setattr(worktree_module, "git", partial_remove)
    monkeypatch.setattr(worktree_module.shutil, "rmtree", temporarily_locked)
    runner.store.create_card(card)
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"
    assert "Worktree cleanup will be retried" in caplog.text
    assert worktree.exists()
    listing = git(target, "worktree", "list", "--porcelain")
    assert worktree.as_posix() not in listing.stdout
    assert git(target, "branch", "--list", branch).stdout

    runner.run_once()
    assert attempts == [worktree, worktree]
    assert not worktree.exists()
    assert not git(target, "branch", "--list", branch).stdout
    status, history = _response(runner.store, root, f"/card_history/{card['id']}")
    assert status == 200
    assert history["card"]["merged_sha"] == git(target, "rev-parse", "HEAD").stdout.strip()


def test_cleanup_unregistered_worktree_with_readonly_file(org_repo, card):
    _, target = org_repo
    runner = _merge_runner(org_repo, FakeAdapter([]))
    project = runner.projects[card["project"]]
    worktree = Worktree.for_card(project, runner.config.runtime_root, card["id"])
    worktree.path.mkdir(parents=True)
    cache = worktree.path / "readonly"
    cache.write_text("cache", encoding="utf-8")
    cache.chmod(stat.S_IREAD)
    worktree.cleanup()
    worktree.cleanup()
    assert not worktree.path.exists()
    assert target.is_dir()


@pytest.mark.parametrize("fallback", [False, True])
def test_sandbox_cleanup_recovers_orphan_and_deletes_merged_branch(
    org_repo, card, monkeypatch, fallback,
):
    _, target = org_repo
    rmtree = worktree_module.shutil.rmtree
    calls = []

    class CleanupAdapter(CommitAdapter):
        capabilities = CommitAdapter.capabilities | {Capability.SANDBOX_CLEANUP}

        def sandbox_cleanup(self, parent, directory, *, config_dir=None):
            calls.append((parent, directory))
            rmtree(parent / directory / ".pytest_cache")

    executor = CommitAdapter(passing=True) if fallback else CleanupAdapter(passing=True)
    runner = _merge_runner(org_repo, executor, keep_worktree=True)
    runner.store.create_card(card)
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"
    assert runner.store.runs_for_card(card["id"])[-1]["provider"] == "fake"

    if fallback:
        class EnabledAdapter(CleanupAdapter):
            provider = "codex"

            def version(self, *, config_dir=None):
                return "fixture 1.0.0"

        runner.router.registry.register("codex", lambda: EnabledAdapter(passing=True))

    card_id = card["id"]
    project = runner.projects[card["project"]]
    worktree = Worktree.for_card(project, runner.config.runtime_root, card_id)
    moved = worktree.path.with_name("temporarily-moved")
    worktree.path.rename(moved)
    git(target, "worktree", "prune", "--expire", "now")
    moved.rename(worktree.path)
    cache = worktree.path / ".pytest_cache"
    cache.mkdir()
    (cache / "test").write_text("protected", encoding="utf-8")
    sibling = worktree.path.with_name("unrelated")
    sibling.mkdir()
    runner.projects[project.id] = replace(project, keep_merged_worktree=False)
    attempts = []

    def protected_rmtree(path, **kwargs):
        if path == worktree.path:
            attempts.append(path)
            if cache.exists():
                raise PermissionError("Sandbox ACL denies access")
        rmtree(path, **kwargs)

    monkeypatch.setattr(worktree_module.shutil, "rmtree", protected_rmtree)
    runner.run_once()
    assert calls == [(worktree.path.parent, card_id)]
    assert attempts == [worktree.path, worktree.path]
    assert sibling.is_dir()
    assert not worktree.path.exists()
    assert not git(target, "branch", "--list", worktree.branch).stdout


def test_parallel_execution_serializes_project_merges(org_repo, card):
    _, target = org_repo
    ready = Barrier(2, timeout=15)

    class ParallelAdapter(FakeAdapter):
        def run_headless(self, request, *, tools=None):
            filename = f"{request.cwd.name}.txt"
            (request.cwd / filename).write_text(filename, encoding="utf-8")
            git(request.cwd, "add", filename)
            git(request.cwd, "commit", "-m", filename)
            ready.wait()
            return RunResult(0, "OK")

    runner = _runner(org_repo, ParallelAdapter([]), max_concurrency=2)
    project = runner.projects[card["project"]]
    runner.projects[project.id] = replace(
        project, auto_merge=True, test=_python_command("print('OK')")
    )
    ids = [card["id"], "T-0124"]
    for id in ids:
        runner.store.create_card({**card, "id": id, "scope": {"paths": [f"{id}.txt"]}})
    runner.run_once()
    for id in ids:
        assert runner.store.get(id)["state"] == "done"
        assert (target / f"{id}.txt").exists()
    merged = {runner.store.history(id)[-1]["merged_sha"] for id in ids}
    assert set(git(target, "log", "-2", "--format=%H").stdout.splitlines()) == merged


@pytest.mark.parametrize("conflict", [True, False])
def test_rebase_conflict_or_recheck_failure_rejects(org_repo, card, conflict):
    _, target = org_repo

    class AdvancingAdapter(CommitAdapter):
        def run_headless(self, request, *, tools=None):
            result = super().run_headless(request, tools=tools)
            filename = "source.txt" if conflict else "breaking.txt"
            (target / filename).write_text("upstream conflict\n", encoding="utf-8")
            git(target, "add", filename)
            git(target, "commit", "-m", "Upstream change")
            self.upstream = git(target, "rev-parse", "HEAD").stdout
            self.original = git(request.cwd, "rev-parse", "HEAD").stdout
            return result

    adapter = AdvancingAdapter(passing=True)
    runner = _merge_runner(org_repo, adapter)
    project = runner.projects[card["project"]]
    runner.projects[project.id] = replace(
        project,
        test=_python_command(
            "from pathlib import Path; assert not Path('breaking.txt').exists(), 'upstream broke test'"
        ),
    )
    runner.store.create_card(card)
    runner.run_once()
    rejected = runner.store.get(card["id"])
    assert rejected["state"] == "queued" and rejected["retry_count"] == 1
    assert (
        "Rebase conflict in: source.txt" if conflict else "upstream broke test"
    ) in rejected["rejections"][0]
    assert git(target, "rev-parse", "HEAD").stdout == adapter.upstream
    assert git(target, "rev-parse", f"org/{card['id']}").stdout == adapter.original
    assert runner.store.runs_for_card(card["id"])[0]["merge_error"]


@pytest.mark.parametrize("dirty", [True, False])
def test_merge_blocks_if_target_checkout_is_unavailable(org_repo, card, dirty):
    _, target = org_repo
    if dirty:
        (target / "untracked.txt").touch()
    else:
        git(target, "switch", "-c", "other")
    runner = _merge_runner(org_repo, CommitAdapter(passing=True))
    runner.store.create_card(card)
    runner.run_once()
    blocked = runner.store.get(card["id"])
    assert blocked["state"] == "blocked" and blocked["retry_count"] == 0
    reason = runner.store.history(card["id"])[-1]["reason"]
    assert ("uncommitted changes" if dirty else "default branch") in reason
    assert runner.store.runs_for_card(card["id"])[0]["merge_error"] == reason
    assert git(target, "branch", "--list", f"org/{card['id']}").stdout


def test_merge_recovers_after_git_succeeded_before_board_update(
    org_repo, card, monkeypatch
):
    _, target = org_repo
    runner = _merge_runner(org_repo, CommitAdapter(passing=True))
    runner.store.create_card(card)
    with monkeypatch.context() as patch:

        def interrupted(*args, **kwargs):
            raise RuntimeError("Interrupted after fast-forward")

        patch.setattr(runner.store, "finish_merge", interrupted)
        runner.run_once()
    assert runner.store.get(card["id"])["state"] == "in_review"
    head = git(target, "rev-parse", "HEAD").stdout.strip()
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"
    assert runner.store.history(card["id"])[-1]["merged_sha"] == head


def test_merge_retries_if_target_advances_during_checks(org_repo, card, monkeypatch):
    _, target = org_repo
    runner = _merge_runner(org_repo, CommitAdapter(passing=True))
    runner.store.create_card(card)
    checks = runner._automatic_checks

    def advancing(*args, after_rebase=False):
        result = checks(*args, after_rebase=after_rebase)
        if after_rebase:
            (target / "extra.txt").write_text("new base", encoding="utf-8")
            git(target, "add", "extra.txt")
            git(target, "commit", "-m", "Advance during merge checks")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(runner, "_automatic_checks", advancing)
        runner.run_once()
    assert runner.store.get(card["id"])["state"] == "in_review"
    upstream = git(target, "rev-parse", "HEAD").stdout
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"
    assert git(target, "rev-parse", "HEAD^").stdout == upstream


class SessionProvider(FakeAdapter):
    provider = "codex"
    capabilities = FakeAdapter.capabilities | {
        Capability.RESUME,
        Capability.AUTO_COMPACT_THRESHOLD,
        Capability.AUTH_STATUS,
        Capability.QUOTA_SNAPSHOT,
        Capability.SYSTEM_INSTRUCTIONS,
    }

    def __init__(self, *recordings, passing=False):
        super().__init__(recordings)
        self.passing = passing

    def version(self, *, config_dir=None):
        return "codex-cli 1.2.3"

    def quota_snapshot(self, *, config_dir=None):
        return (Quota("5h", 0.75), Quota("7d", 0.5))

    def run_headless(self, request, *, tools=None):
        result = super().run_headless(request, tools=tools)
        if "Write a concise handoff" in request.prompt:
            return result
        assert request.instructions.startswith("Role soul")
        assert request.auto_compact_tokens == 10
        assert request.persistent_accounting
        path = request.cwd / "source.txt"
        with path.open("a", encoding="utf-8") as file:
            file.write("pass\n" if self.passing else "fail\n")
        git(request.cwd, "add", "source.txt")
        git(request.cwd, "commit", "-m", "Session fixture task")
        return result


def _provider_runner(
    org_repo,
    adapter,
    *,
    reuse="task",
    rotate=3,
    allow_unscoped=False,
    lane_reuse=False,
    fork_on_split=False,
):
    root, _ = org_repo
    role_file = root / "roles" / "backend-dev" / "role.yaml"
    role = yaml.safe_load(role_file.read_text(encoding="utf-8"))
    role["session"].update(
        reuse=reuse, max_idle_seconds=600, rotate_after_compactions=rotate
    )
    role["routing"].update(
        allowed_cli=["codex", "claude", "agy"],
        preferred_cli=adapter.provider,
        allow_unscoped_writes=allow_unscoped,
    )
    role["tools"]["deny"] = []
    _write_yaml(role_file, role)
    _write_yaml(
        root / "runner" / "providers.yaml",
        {
            "tiers": ["high", "medium", "low"],
            "providers": {
                provider: {"tiers": {"medium": {"model": "fixture-model"}}}
                for provider in ("codex", "claude", "agy")
            },
        },
    )
    registry = AdapterRegistry()
    for provider in ("codex", "claude", "agy"):
        registry.register(provider, lambda: FakeAdapter([]))
    registry.register(adapter.provider, lambda: adapter)
    config = RunnerConfig(
        root.parent / "runtime",
        Limits(1000, 1000, max_concurrency=1),
        lane_reuse=lane_reuse,
        fork_on_split=fork_on_split,
    )
    return Runner(root, root / "runner" / "config.yaml", config, registry)


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({"model": "custom-model"}, Model("custom-model", "low", "custom")),
        ({"effort": "high"}, Model("tier-low", "high", "tier")),
    ],
)
def test_role_model_override_uses_card_tier_for_missing_fields(org_repo, card, override, expected):
    root, _ = org_repo

    class Agent(SessionProvider):
        manifest: ClassVar = {"capabilities": {"effort": {"args": ["{effort}"]}}}

    runner = _provider_runner(org_repo, Agent())
    role = yaml.safe_load((root / "roles" / "backend-dev" / "role.yaml").read_text(encoding="utf-8"))
    role["routing"]["models"] = {"codex": override}
    _write_yaml(root / "runner" / "providers.yaml", {
        "tiers": ["high", "medium", "low"],
        "providers": {"codex": {
            "quota_groups": {"tier": ["tier-*"], "custom": ["custom-*"]},
            "tiers": {
                "medium": {"model": "tier-medium", "effort": "medium"},
                "low": {"model": "tier-low", "effort": "low"},
            },
        }},
    })
    router = ProviderRouter(root, runner.config, runner.router.registry)
    router.refresh()
    route, _ = router.select(role, {**card, "model_tier": "low"}, root)
    assert route is not None
    assert route.model == expected


def test_lane_serializes_same_lane_and_runs_other_lanes_in_parallel(org_repo, card):
    started, other_started, release = Event(), Event(), Event()

    class GatedAdapter(FakeAdapter):
        def run_headless(self, request, *, tools=None):
            if request.cwd.name == card["id"]:
                started.set()
                assert release.wait(20)
            elif request.cwd.name == "T-0303":
                other_started.set()
            return RunResult(1, stderr="End fixture run")

    runner = _runner(org_repo, GatedAdapter([]), max_concurrency=3)
    runner.config = replace(runner.config, lane_reuse=True)
    runner.store.create_card({**card, "lane_id": "epic"})
    with ThreadPoolExecutor() as pool:
        task = pool.submit(runner._process, card["id"])
        try:
            assert started.wait(15)
            for id, lane in (("T-0302", "epic"), ("T-0303", "epic/api")):
                runner.store.create_card(
                    {
                        **card,
                        "id": id,
                        "lane_id": lane,
                        "scope": {"paths": [f"{id}.txt"]},
                    }
                )
            runner.run_once()
            assert other_started.is_set()
            assert runner.store.get("T-0302")["state"] == "queued"
            assert runner.store.runs_for_card("T-0302") == []
        finally:
            release.set()
        task.result()


@pytest.mark.parametrize("enabled", [False, True])
def test_lane_reuse_across_cards_only_when_enabled(org_repo, card, enabled):
    adapter = SessionProvider(
        RunResult(0, session_id="old", usage_cumulative=Usage(10, 20, 30)),
        RunResult(
            0,
            session_id="old" if enabled else "new",
            resumed=enabled,
            usage_cumulative=Usage(20, 40, 60),
        ),
        passing=True,
    )
    runner = _provider_runner(org_repo, adapter, lane_reuse=enabled)
    for id in (card["id"], "T-0400"):
        runner.store.create_card({**card, "id": id, "lane_id": "shared"})
        runner.run_once()
        assert runner.store.get(id)["state"] == "done"
    first, second = adapter.requests
    assert first.session_id is None and first.cwd != second.cwd
    assert second.session_id == ("old" if enabled else None)
    assert runner.store.runs_for_card("T-0400")[0]["uncached_input_tokens"] == (
        20 if enabled else 40
    )


@pytest.mark.parametrize("fork_enabled", [False, True])
def test_child_lane_fork_uses_parent_counters_and_then_resumes_child(
    org_repo, card, fork_enabled
):
    class ForkProvider(SessionProvider):
        capabilities = SessionProvider.capabilities | {Capability.FORK}

    adapter = ForkProvider(
        RunResult(0, session_id="parent", usage_cumulative=Usage(100, 200, 50)),
        RunResult(
            0,
            session_id="child",
            forked=fork_enabled,
            usage_cumulative=Usage(107, 213, 53),
        ),
        RunResult(
            0, session_id="child", resumed=True, usage_cumulative=Usage(110, 230, 57)
        ),
        passing=True,
    )
    runner = _provider_runner(
        org_repo, adapter, lane_reuse=True, fork_on_split=fork_enabled
    )
    for id, lane in (
        (card["id"], "epic"),
        ("T-0401", "epic/api"),
        ("T-0402", "epic/api"),
    ):
        runner.store.create_card({**card, "id": id, "lane_id": lane})
        runner.run_once()
        assert runner.store.get(id)["state"] == "done"
    assert [(request.session_id, request.fork) for request in adapter.requests] == [
        (None, False),
        ("parent" if fork_enabled else None, fork_enabled),
        ("child", False),
    ]
    fork = runner.store.runs_for_card("T-0401")[0]
    assert [
        fork[key]
        for key in ("cached_input_tokens", "uncached_input_tokens", "output_tokens")
    ] == ([7, 13, 3] if fork_enabled else [107, 213, 53])
    assert runner.store.runs_for_card("T-0402")[0]["uncached_input_tokens"] == 17


def test_child_lane_does_not_fork_again_after_a_role_version_change(org_repo, card):
    class ForkProvider(SessionProvider):
        capabilities = SessionProvider.capabilities | {Capability.FORK}

    adapter = ForkProvider(
        RunResult(0, session_id="first-child", usage_cumulative=Usage(1, 2, 3)),
        RunResult(0, session_id="parent", usage_cumulative=Usage(4, 5, 6)),
        RunResult(0, session_id="next-child", usage_cumulative=Usage(7, 8, 9)),
        passing=True,
    )
    runner = _provider_runner(org_repo, adapter, lane_reuse=True, fork_on_split=True)
    runner.store.create_card({**card, "lane_id": "epic/api"})
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"
    role_file = org_repo[0] / "roles" / "backend-dev" / "role.yaml"
    role = yaml.safe_load(role_file.read_text(encoding="utf-8"))
    _write_yaml(role_file, {**role, "version": "2"})
    for id, lane in (("T-0401", "epic"), ("T-0402", "epic/api")):
        runner.store.create_card({**card, "id": id, "lane_id": lane})
        runner.run_once()
        assert runner.store.get(id)["state"] == "done"
    assert [(request.session_id, request.fork) for request in adapter.requests] == [
        (None, False),
        (None, False),
        (None, False),
    ]


def test_runner_reloads_concurrency_in_active_loop(org_repo, card, monkeypatch, caplog):
    started, second, release = Event(), Event(), Event()
    runner = _runner(org_repo, FakeAdapter([]))
    _write_yaml(runner.config_path, {"limits": {"max_concurrency": 1}})
    for id in (card["id"], "T-0500"):
        runner.store.create_card({**card, "id": id})

    def process(id):
        (started if id == card["id"] else second).set()
        assert release.wait(10)

    rounds = iter((1, 2, 3))

    def poll(_seconds):
        match next(rounds):
            case 1:
                assert started.wait(5) and not second.is_set()
                _write_yaml(runner.config_path, {"limits": {"max_concurrency": 2}})
            case 2:
                assert second.wait(5)
                runner.config_path.write_text("limits: [", encoding="utf-8")
            case 3:
                release.set()
                raise KeyboardInterrupt

    monkeypatch.setattr(runner, "_process_safely", process)
    monkeypatch.setattr("agent_org.runner.dispatch.sleep", poll)
    try:
        with pytest.raises(KeyboardInterrupt):
            runner.run()
    finally:
        release.set()
    assert runner.limits.max_concurrency == 2
    assert "Could not reload max_concurrency; keeping 2" in caplog.text


def test_only_latest_unblock_note_goes_into_variable_prompt(org_repo, card):
    adapter = SessionProvider(RunResult(0, session_id="new"), passing=True)
    runner = _provider_runner(org_repo, adapter)
    board = runner.store
    board.create_card(card)
    claim = board.claim(card["id"], lease_seconds=60)
    board.complete(card["id"], claim["run_id"])
    board.reject(
        card["id"],
        claim["run_id"],
        reason="Prior rejection",
        lesson={
            "source_card": card["id"],
            "summary": "Use an explicit fixture",
            "applies_to": {"paths": [], "labels": []},
        },
    )
    board.block(card["id"], reason="First block")
    board.unblock_by_human(card["id"], note="舊備註")
    board.block(card["id"], reason="Second block")
    board.unblock_by_human(card["id"], note="先補付款重試測試")
    runner.run_once()
    request = adapter.requests[0]
    assert "## 人工指示\n\n先補付款重試測試" in request.prompt
    assert "舊備註" not in request.prompt and "人工指示" not in request.instructions
    assert board.get(card["id"])["retry_count"] == 1


def test_resume_and_cumulative_usage_survive_runner_restart(org_repo, card):
    initial = SessionProvider(
        RunResult(0, session_id="old", usage_cumulative=Usage(10, 40, 5))
    )
    runner = _provider_runner(org_repo, initial)
    runner.store.create_card(card)
    runner.run_once()
    assert runner.store.get(card["id"])["retry_count"] == 1
    assert initial.requests[0].session_id is None
    retry = SessionProvider(
        RunResult(
            0, session_id="old", resumed=True, usage_cumulative=Usage(20, 48, 7),
            phase_split=PhaseSplit("estimated", time(), fraction_before=0.5),
        ),
        passing=True,
    )
    runner = _provider_runner(org_repo, retry)
    runner.run_once()
    assert retry.requests[0].session_id == "old"
    history = api.card_history(runner.store, card["id"])
    assert history["card"]["outcome"] == "done"
    assert [
        (row["cached_input_tokens"], row["uncached_input_tokens"], row["output_tokens"])
        for row in history["runs"]
    ] == [(10, 40, 5), (10, 8, 2)]
    half = {"cached_input_tokens": 5, "uncached_input_tokens": 4, "output_tokens": 1}
    assert history["runs"][-1]["explore_tokens"] == half
    assert history["runs"][-1]["modify_tokens"] == half
    assert history["runs"][-1]["phase_split_method"] == "estimated"
    grouped = api.usage(runner.store, "provider")
    assert grouped[0]["cache_hit_rate"] == pytest.approx(20 / 68)


def test_compaction_rotates_with_handoff(org_repo, card):
    first = SessionProvider(
        RunResult(0, session_id="old", compactions=1, usage_cumulative=Usage(0, 10, 5))
    )
    runner = _provider_runner(org_repo, first, rotate=1)
    runner.store.create_card(card)
    runner.run_once()
    retry = SessionProvider(
        RunResult(
            0,
            stdout="Progress and pending checks",
            session_id="old",
            usage_cumulative=Usage(3, 15, 7),
        ),
        RunResult(0, session_id="new", usage_cumulative=Usage(0, 4, 2)),
        passing=True,
    )
    runner = _provider_runner(org_repo, retry, rotate=1)
    runner.run_once()
    assert [request.session_id for request in retry.requests] == ["old", None]
    assert "Progress and pending checks" in retry.requests[1].prompt
    assert runner.index.search("pending checks", kind="handoff")[1][0]["summary"] == (
        "Progress and pending checks"
    )
    last = api.card_history(runner.store, card["id"])["runs"][-1]
    assert (
        last["session_id"],
        last["uncached_input_tokens"],
        last["output_tokens"],
    ) == ("new", 9, 4)


def test_unscoped_provider_requires_opt_in_and_imports_outbox(org_repo, card):
    class OutboxProvider(SessionProvider):
        provider = "agy"
        capabilities = (
            SessionProvider.capabilities
            - {Capability.MCP_STDIO, Capability.WORKSPACE_WRITE_SANDBOX}
        ) | {Capability.READ_ONLY}

        def run_headless(self, request, *, tools=None):
            result = super(SessionProvider, self).run_headless(request, tools=tools)
            assert request.writable_root is None
            assert not request.mcp_cmd
            outbox = request.cwd / ".org-outbox"
            outbox.mkdir()
            (outbox / "result.json").write_text(
                json.dumps(
                    {
                        "kind": "result",
                        "summary": "Executor assessment",
                        "artifacts": ["source.txt"],
                    }
                ),
                encoding="utf-8",
            )
            (outbox / "child.json").write_text(
                json.dumps(
                    {
                        "kind": "card",
                        "card": {**card, "id": card["id"] + "-child"},
                    }
                ),
                encoding="utf-8",
            )
            (request.cwd / "source.txt").write_text("pass\n", encoding="utf-8")
            git(request.cwd, "add", "source.txt")
            git(request.cwd, "commit", "-m", "Outbox fixture task")
            return result

    adapter = OutboxProvider(RunResult(0))
    runner = _provider_runner(org_repo, adapter)
    runner.store.create_card({**card, "provider_pref": ["agy"]})
    runner.run_once()
    assert not adapter.requests
    assert runner.store.get(card["id"])["waiting_capacity"]
    runner = _provider_runner(org_repo, adapter, allow_unscoped=True)
    runner.run_once()
    assert runner.store.get(card["id"])["outcome"] == "done"
    assert runner.store.get(card["id"] + "-child")["state"] == "queued"
    assert (
        runner.store.runs_for_card(card["id"])[0]["submission"]["summary"]
        == "Executor assessment"
    )


def test_quota_denial_goes_to_waiting_capacity_without_rejection(org_repo, card):
    class AtLimit(SessionProvider):
        run_headless = FakeAdapter.run_headless

    reset = time() + 3600
    adapter = AtLimit(
        RunResult(1, error=RunError.QUOTA, quota=(Quota("5h", 0, reset),))
    )
    runner = _provider_runner(org_repo, adapter)
    runner.store.create_card(card)
    runner.run_once()
    queued = runner.store.get(card["id"])
    assert queued["waiting_capacity"]
    assert queued["capacity_reset_at"] == reset
    assert queued["retry_count"] == 0
    run = runner.store.runs_for_card(card["id"])[0]
    assert run["error_kind"] == "quota"
    assert any(
        row["source"] == f"run:{run['run_id']}"
        for row in api.providers(runner.store.path.parent)["buckets"]
    )


def _stdio(runner, role, card=None):
    code = (
        "import sys; from pathlib import Path; from agent_org.board import Board; "
        "from agent_org.mcp_server import create_server; "
        "store=Board(Path(sys.argv[1])); card=sys.argv[4] or None; "
        "run=store.get(card)['run_id'] if card else store.start_interactive(sys.argv[3], 'test'); "
        "create_server(store, Path(sys.argv[2]), sys.argv[3], run, card).run(transport='stdio')"
    )
    return StdioServerParameters(
        command=sys.executable,
        args=["-c", code, str(runner.store.path), str(runner.root), role, card or ""],
    )


def test_stdio_open_dispatch_accept_and_cleanup(org_repo, card):
    _, target = org_repo
    adapter = CommitAdapter(passing=True)
    runner = _runner(org_repo, adapter)

    async def open_card():
        async with (
            stdio_client(_stdio(runner, "orchestrator")) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            tools = {tool.name for tool in (await session.list_tools()).tools}
            assert tools == {
                "write_task_card",
                "get_card",
                "list_cards",
                "get_skill",
                "get_capacity",
            }
            assert not (
                await session.call_tool("write_task_card", {"card": card})
            ).isError
            assert "unknown" in str(
                (await session.call_tool("get_capacity", {})).content
            )

    asyncio.run(open_card())
    initial = git(target, "rev-parse", "HEAD").stdout
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"
    assert git(target, "rev-parse", "HEAD").stdout == initial
    assert git(target, "rev-parse", f"org/{card['id']}").stdout != initial
    assert not (runner.config.runtime_root / "worktrees" / card["id"]).exists()
    history = api.card_history(runner.store, card["id"])
    assert [item["to_state"] for item in history["transitions"]] == [
        "queued",
        "claimed",
        "in_review",
        "done",
    ]
    run = history["runs"][0]
    assert run["uncached_input_tokens"] == 10
    assert run["model"] == "fixture-model"
    assert [skill["name"] for skill in run["skills"]] == ["preload"]
    assert (Path(run["artifact_path"]) / "lint.log").is_file()


def test_submit_is_self_assessment_and_skills_are_logged(org_repo, card):
    runner = _runner(org_repo, FakeAdapter([]))
    store = runner.store
    store.create_card(card)
    claim = store.claim(card["id"], lease_seconds=60)

    async def submit():
        async with (
            stdio_client(_stdio(runner, "backend-dev", card["id"])) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            assert {tool.name for tool in (await session.list_tools()).tools} == {
                "get_card",
                "submit_result",
                "get_skill",
            }
            assert (
                await session.call_tool("get_skill", {"name": "../unlisted"})
            ).isError
            skill = await session.call_tool("get_skill", {"name": "dynamic"})
            assert "Dynamic skill content" in str(skill.content)
            result = await session.call_tool(
                "submit_result",
                {
                    "outcome": "done",
                    "summary": "worker believes it passed",
                },
            )
            assert not result.isError

    asyncio.run(submit())
    assert store.get(card["id"])["state"] == "claimed"
    run = store.get_run(claim["run_id"])
    assert run["submission"]["outcome"] == "done"
    assert run["skills"][0]["name"] == "dynamic"


def test_stdio_retrieval_enforces_project_and_preserves_run_log(org_repo, card, lesson):
    async def retrieve():
        async with (
            stdio_client(_stdio(runner, "backend-dev", card["id"])) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            tools = {tool.name for tool in (await session.list_tools()).tools}
            assert {"search_history", "search_lessons", "get_card"} <= tools

            async def call(tool, arguments):
                result = await session.call_tool(tool, arguments)
                assert not result.isError, result.content
                return result.structuredContent

            args = {"query": "payment", "k": 10}
            cards = (await call("search_history", args))["result"]
            assert len(cards) == 1 and cards[0]["id"] == "T-0124"
            assert set(cards[0]) == {"id", "summary"}
            other_args = {**args, "filters": {"project": "other"}}
            assert (await call("search_history", other_args))["result"] == []
            lessons = (await call("search_lessons", {**args, "paths": ["source.txt"]}))[
                "result"
            ]
            assert len(lessons) == 1 and lessons[0]["summary"] == lesson["summary"]
            visible = await call("get_card", {"id": "T-0124"})
            visible = visible.get("result", visible)
            assert (
                visible["id"] == "T-0124"
                and visible["history"][-1]["to_state"] == "done"
            )
            hidden = await call("get_card", {"id": "T-0125"})
            assert hidden is None or hidden == {"result": None}
            return lessons[0]["id"]

    class RetrievalAdapter(CommitAdapter):
        lesson_id = None

        def run_headless(self, request, *, tools=None):
            self.lesson_id = asyncio.run(retrieve())
            return super().run_headless(request, tools=tools)

    adapter = RetrievalAdapter(passing=True)
    runner = _runner(org_repo, adapter)
    for role_id in ("orchestrator", "backend-dev"):
        role_path = runner.root / "roles" / role_id / "role.yaml"
        role = yaml.safe_load(role_path.read_text(encoding="utf-8"))
        role["tools"]["allow"].extend(("search_history", "search_lessons"))
        _write_yaml(role_path, role)
    for id, project in (("T-0124", card["project"]), ("T-0125", "other")):
        runner.store.create_card({**card, "project": project, "id": id})
        claim = runner.store.claim(id, lease_seconds=60)
        runner.store.complete(id, claim["run_id"])
        runner.store.reject(
            id, claim["run_id"], reason="Fixture", lesson={**lesson, "source_card": id}
        )
        claim = runner.store.claim(id, lease_seconds=60)
        runner.store.complete(id, claim["run_id"])
        runner.store.review(id, claim["run_id"])
    assert runner.index.rebuild(runner.store) == 1

    async def orchestrator_retrieves():
        async with (
            stdio_client(_stdio(runner, "orchestrator")) as (reader, writer),
            ClientSession(reader, writer) as session,
        ):
            await session.initialize()
            assert (
                await session.call_tool("search_history", {"query": "payment"})
            ).isError
            result = await session.call_tool(
                "search_lessons", {"query": "payment", "project": "other"}
            )
            assert not result.isError
            assert len(result.structuredContent["result"]) == 1
            return result.structuredContent["result"][0]["id"]

    interactive_hit = asyncio.run(orchestrator_retrieves())
    with closing(sqlite3.connect(runner.store.path)) as db:
        log = json.loads(
            db.execute("SELECT retrieval FROM interactive_runs").fetchone()[0]
        )
    assert log == [
        {
            "tool": "search_lessons",
            "query": "payment",
            "ids": [interactive_hit],
            "index_version": 1,
        }
    ]

    runner.store.create_card(card)
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"
    runs = runner.store.runs_for_card(card["id"])
    entries = runs[0]["retrieval"]
    assert [entry["tool"] for entry in entries] == [
        "search_history",
        "search_history",
        "search_lessons",
        "get_card",
        "get_card",
    ]
    assert [entry["ids"] for entry in entries] == [
        ["T-0124"],
        [],
        [adapter.lesson_id],
        ["T-0124"],
        [],
    ]
    assert all(entry["index_version"] == 1 for entry in entries)
    assert [entry["query"] for entry in entries] == [
        "payment",
        "payment",
        "payment",
        "T-0124",
        "T-0125",
    ]
    assert runner.index.search(card["id"], kind="card")[1][0]["id"] == card["id"]


def test_index_failure_does_not_stop_dispatch(org_repo, card, caplog):
    runner = _runner(org_repo, CommitAdapter(passing=True))
    runner.index.path.mkdir(parents=True)
    runner.store.create_card(card)
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"
    assert not (runner.config.runtime_root / "worktrees" / card["id"]).exists()
    assert f"Knowledge index update failed for {card['id']}" in caplog.text


def test_rejection_then_block_preserves_branch(org_repo, card):
    _, target = org_repo
    runner = _runner(org_repo, CommitAdapter(passing=False, count=2), max_retries=1)
    runner.store.create_card(card)
    runner.run_once()
    rejected = runner.store.get(card["id"])
    worktree = runner.config.runtime_root / "worktrees" / card["id"]
    assert rejected["state"] == "queued"
    assert "fixture test failure" in rejected["rejections"][0]
    assert worktree.exists()
    assert runner.index.search("fixture test failure", kind="card")[1] == []
    assert runner.index.search("fixture test failure", kind="lesson")[1]
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "blocked"
    assert not worktree.exists()
    assert (
        runner.index.search("fixture test failure", kind="card")[1][0]["id"]
        == card["id"]
    )
    assert git(target, "show", f"org/{card['id']}:source.txt").stdout.count("fail") == 2


def test_runner_commits_leftover_edits_for_sandboxed_executor(org_repo, card):
    _, target = org_repo
    adapter = CommitAdapter(passing=True)
    adapter.commit = False
    runner = _runner(org_repo, adapter)
    runner.store.create_card(card)
    runner.run_once()
    branch = f"org/{card['id']}"
    assert runner.store.get(card["id"])["rejections"] == []
    assert runner.store.get(card["id"])["state"] == "done"
    assert adapter.seen_safe_dirs == (runner.config.runtime_root / "worktrees" / card["id"],)
    assert git(target, "show", f"{branch}:source.txt").stdout.count("pass") == 1
    assert git(target, "log", "-1", "--format=%s", branch).stdout.strip() == (
        f"org({card['id']}): {card['title']}"
    )


def test_projects_file_beside_config_is_used(org_repo):
    root, _ = org_repo
    external = root.parent / "external"
    external.mkdir()
    (external / "projects.yaml").write_text(
        (root / "runner" / "projects.yaml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (root / "runner" / "projects.yaml").unlink()
    config = RunnerConfig(root.parent / "runtime", Limits(100, 100, max_concurrency=1))
    runner = Runner(root, external / "config.yaml", config, AdapterRegistry())
    assert runner.projects["billing-service"].default_branch == "main"


def test_retry_counts_commits_from_an_earlier_attempt(org_repo, card):
    class Flaky(CommitAdapter):
        def run_headless(self, request, *, tools=None):
            if self.calls:
                return RunResult(0, "nothing left to do", usage=Usage(1, 1, 1))
            result = super().run_headless(request, tools=tools)
            return RunResult(1, result.stdout, stderr="submission lost", error=RunError.OTHER)

    adapter = Flaky(passing=True, count=2)
    adapter.calls = 0
    original = adapter.run_headless

    def counted(request, *, tools=None):
        try:
            return original(request, tools=tools)
        finally:
            adapter.calls += 1

    adapter.run_headless = counted
    runner = _runner(org_repo, adapter, max_retries=3)
    runner.store.create_card(card)
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "queued"
    runner.run_once()
    final = runner.store.get(card["id"])
    assert final["state"] == "done", final["rejections"]


def test_no_new_commit_is_rejected(org_repo, card):
    runner = _runner(org_repo, FakeAdapter([RunResult(0)]))
    runner.store.create_card(card)
    runner.run_once()
    assert "Expected a new commit" in runner.store.get(card["id"])["rejections"][0]


def _role_verification(root, verify):
    role_file = root / "roles" / "backend-dev" / "role.yaml"
    role = yaml.safe_load(role_file.read_text(encoding="utf-8"))
    role["verify"] = verify
    _write_yaml(role_file, role)


def _review_output(*statuses):
    return json.dumps(
        {
            "results": [
                {
                    "criterion": i,
                    "status": status,
                    "reason": f"Evidence for {i}: {status}",
                }
                for i, status in enumerate(statuses, start=1)
            ]
        }
    )


class ReviewAdapter(CommitAdapter):
    def __init__(self, output):
        FakeAdapter.__init__(
            self,
            [
                RunResult(0, usage=Usage(1, 10, 5)),
                RunResult(0, output, usage=Usage(2, 3, 4)),
            ],
        )
        self.passing = True

    def run_headless(self, request, *, tools=None):
        if request.allow_outbox:
            return super().run_headless(request, tools=tools)
        assert tools == {"allow": [], "deny": []}
        assert not any(request.cwd.iterdir())
        return FakeAdapter.run_headless(self, request, tools=tools)


@pytest.mark.parametrize(
    ("output", "state", "retries"),
    [
        (_review_output("pass", "pass"), "done", 0),
        (_review_output("fail", "unsure"), "queued", 1),
        (_review_output("pass", "unsure"), "blocked", 0),
        ("invalid JSON", "blocked", 0),
        (_review_output("pass"), "blocked", 0),
    ],
)
def test_independent_review_results(org_repo, card, output, state, retries):
    root, _ = org_repo
    _role_verification(root, {"rubric": ["Role criterion"]})
    adapter = ReviewAdapter(output)
    runner = _runner(org_repo, adapter)
    runner.store.set_review_enabled(True)
    runner.store.create_card(card)
    runner.run_once()

    request = adapter.requests[1]
    assert request.session_id is None and not request.fork
    assert request.mcp_cmd == () and request.token_budget == 84
    assert request.cwd != adapter.requests[0].cwd
    assert not request.instructions and "Role soul" not in request.prompt
    assert card["description"] not in request.prompt
    data = json.loads(request.prompt.split("\n\n", 1)[1])
    assert data["criteria"] == ["Role criterion", *card["acceptance"]]
    assert "+pass" in data["evidence"]
    assert data["automatic_checks"] == ["New commit verified within card scope"]
    final = runner.store.get(card["id"])
    assert (final["state"], final["retry_count"], final["review_skipped"]) == (
        state,
        retries,
        False,
    )
    assert final["rejections"] == (
        ["Criterion 1: Evidence for 1: fail"] if retries else []
    )
    runs = runner.store.runs_for_card(card["id"])
    assert [run["phase"] for run in runs] == ["execute", "review"]
    assert runs[1]["model_tier"] == "low" and runs[1]["session_id"] is None
    assert runs[1]["cached_input_tokens"] == 2 and runs[1]["uncached_input_tokens"] == 3
    assert api.usage(runner.store, group_by="role")[0]["output_tokens"] == 9
    if state == "blocked":
        transition = runner.store.history(card["id"])[-1]
        assert transition["lesson"] is None and transition["reason"]


def test_review_cli_override_and_skip_flag_in_http(org_repo, card, monkeypatch, capsys):
    root, _ = org_repo
    adapter = CommitAdapter(passing=True, count=2)
    runner = _runner(org_repo, adapter)
    _write_yaml(
        runner.config_path,
        {
            "runtime_root": str(runner.config.runtime_root),
            "limits": {
                "tokens_per_card": 100,
                "tokens_per_day": 100,
                "max_concurrency": 1,
            },
            "verification": {"review": "on"},
        },
    )
    monkeypatch.setattr("agent_org.config._temp_roots", set)
    from_file = Board(runner.store.path, review_default=True)
    assert from_file.review_enabled() and not runner.store.review_enabled()
    args = ["--root", str(root)]
    assert main(["status", *args]) == 0
    assert "Independent review: on" in capsys.readouterr().out
    assert main(["review", "off", *args]) == 0
    assert not from_file.review_enabled()
    runner.store.create_card(card)
    runner.run_once()
    for endpoint in ("/board", f"/card_history/{card['id']}"):
        status, body = _response(runner.store, root, endpoint)
        assert status == 200
        if endpoint == "/board":
            assert body["review_enabled"] is False
            assert body["cards"]["done"][0]["review_skipped"] is True
        else:
            assert body["card"]["review_skipped"] is True
    assert main(["review", "on", *args]) == 0
    empty = {**card, "id": "T-empty", "acceptance": []}
    runner.store.create_card(empty)
    runner.run_once()
    assert len(adapter.requests) == 2
    assert runner.store.get(empty["id"])["state"] == "done"
    assert not runner.store.get(empty["id"])["review_skipped"]
    assert runner.store.get(card["id"])["review_skipped"]
    assert api.board(runner.store)["review_enabled"] is True


def test_review_routes_to_other_provider_with_fresh_session(org_repo, card):
    class Reviewer(FakeAdapter):
        provider = "claude"
        capabilities = FakeAdapter.capabilities | {
            Capability.AUTH_STATUS,
            Capability.RESUME,
        }

        def version(self, *, config_dir=None):
            return "claude 1.2.3"

    executor = SessionProvider(
        RunResult(0, session_id="executor-session"), passing=True
    )
    reviewer = Reviewer(
        [RunResult(0, message=_review_output("pass"), session_id="reviewer-session")]
    )
    runner = _provider_runner(org_repo, executor)
    root, _ = org_repo
    _role_verification(root, {"review_tier": "medium"})
    runner.router.registry.register("claude", lambda: reviewer)
    runner.store.set_review_enabled(True)
    runner.store.create_card({**card, "provider_pref": ["codex"]})
    runner.run_once()

    assert runner.store.get(card["id"])["state"] == "done"
    assert [run["provider"] for run in runner.store.runs_for_card(card["id"])] == [
        "codex",
        "claude",
    ]
    assert len(executor.requests) == len(reviewer.requests) == 1
    assert reviewer.requests[0].session_id is None
    with runner.router.state._connect() as db:
        rows = db.execute("SELECT session_id FROM sessions").fetchall()
    assert [row[0] for row in rows] == ["executor-session"]


def test_review_without_remaining_card_budget_blocks_without_retry(org_repo, card):
    adapter = CommitAdapter(passing=True)
    runner = _runner(org_repo, adapter, tokens_per_card=16)
    runner.store.set_review_enabled(True)
    runner.store.create_card(card)
    runner.run_once()
    final = runner.store.get(card["id"])
    assert final["state"] == "blocked" and final["retry_count"] == 0
    assert len(adapter.requests) == len(runner.store.runs_for_card(card["id"])) == 1
    assert "token budget" in runner.store.history(card["id"])[-1]["reason"]


@pytest.mark.parametrize("report", [{"count": 1}, {"count": 0}, {"count": "invalid"}])
def test_custom_checks_validate_json_and_run_script(org_repo, card, report):
    root, target = org_repo
    schema = {"type": "object", "properties": {"count": {"type": "integer"}}}
    (target / "report.schema.json").write_text(json.dumps(schema), encoding="utf-8")
    (target / "check_report.py").write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "assert json.loads(Path(sys.argv[1]).read_text())['count'] == 1, 'wrong count'\n",
        encoding="utf-8",
    )
    git(target, "add", "report.schema.json", "check_report.py")
    git(target, "commit", "-m", "Add fixture checks")
    _role_verification(
        root,
        {
            "checks": [
                {"schema": "report.schema.json"},
                {"run": "check_report.py {artifact}"},
            ]
        },
    )

    class ArtifactAdapter(CommitAdapter):
        def run_headless(self, request, *, tools=None):
            result = super().run_headless(request, tools=tools)
            name = "test report.json"
            (request.cwd / name).write_text(json.dumps(report), encoding="utf-8")
            claimed = runner.store.get(card["id"])
            runner.store.submit_result(
                card["id"], claimed["run_id"], {"artifacts": [name]}
            )
            return result

    # Project tests would fail. Only the declared checks run.
    runner = _runner(org_repo, ArtifactAdapter(passing=False))
    runner.store.create_card({**card, "scope": {"paths": ["source.txt", "*.json"]}})
    runner.run_once()
    final = runner.store.get(card["id"])
    if report["count"] == 1:
        assert final["state"] == "done"
    else:
        assert final["state"] == "queued" and final["retry_count"] == 1
        assert (
            "wrong count" if report["count"] == 0 else "JSON Schema rule type"
        ) in final["rejections"][0]


def test_change_outside_scope_fails_before_independent_review(org_repo, card):
    adapter = CommitAdapter(passing=True)
    runner = _runner(org_repo, adapter)
    runner.store.set_review_enabled(True)
    runner.store.create_card({**card, "scope": {"paths": ["src/**"]}})
    runner.run_once()
    final = runner.store.get(card["id"])
    assert final["state"] == "queued"
    assert final["rejections"] == ["Change outside card scope: source.txt"]
    assert len(adapter.requests) == 1


@pytest.mark.parametrize("daily", [False, True])
def test_recorded_usage_stops_new_dispatch(org_repo, card, daily):
    adapter = CommitAdapter(passing=False)
    runner = _runner(
        org_repo,
        adapter,
        tokens_per_card=100 if daily else 16,
        tokens_per_day=16 if daily else 100,
    )
    runner.store.create_card(card)
    runner.run_once()
    another_id = "T-9999"
    if daily:
        runner.store.create_card({**card, "id": another_id})
    runner.run_once()
    assert len(adapter.requests) == 1
    held = runner.store.get(another_id if daily else card["id"])
    assert held["dispatch_hold"] == (
        "daily_token_budget" if daily else "card_token_budget"
    )


def test_stop_status_resume_and_chat(org_repo, card, monkeypatch, capsys):
    root, _ = org_repo
    adapter = CommitAdapter(passing=True)
    runner = _runner(org_repo, adapter)
    runner.store.create_card(card)
    _write_yaml(
        runner.config_path,
        {
            "runtime_root": str(runner.config.runtime_root),
            "limits": {
                "tokens_per_card": 100,
                "tokens_per_day": 100,
                "max_concurrency": 1,
            },
        },
    )
    monkeypatch.setattr("agent_org.config._temp_roots", set)
    assert main(["stop", "--root", str(root)]) == 0
    runner.run_once()
    assert not adapter.requests
    assert main(["status", "--root", str(root)]) == 0
    assert "queued: 1" in capsys.readouterr().out
    assert main(["resume-dispatch", "--root", str(root)]) == 0
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"

    registry = AdapterRegistry()
    conversational = FakeAdapter([RunResult(0, message="Reply.", session_id="fixture-chat")])
    registry.register("fake", lambda: conversational)
    monkeypatch.setattr(sys, "stdin", io.StringIO("Hello\n"))
    monkeypatch.setattr("agent_org.cli.default_registry", lambda: registry)
    assert main(["chat", "--root", str(root)]) == 0
    request = conversational.requests[0]
    assert request.cwd.is_dir() and request.cwd.name.startswith("human-")
    assert "Role soul" in request.instructions + request.prompt and "--card" not in request.mcp_cmd
    assert "Reply." in capsys.readouterr().out


def test_role_version_prefix_stable_across_cards(org_repo, card):
    root, _ = org_repo
    role_dir, role = api.role_package(root, "backend-dev")
    prefix = fixed_prefix(root, role_dir, load_skills(root, role))
    second = fixed_prefix(root, role_dir, load_skills(root, role))
    assert prefix.encode("utf-8") == second.encode("utf-8")
    assert prefix.index("Role soul") < prefix.index("dynamic description")
    assert prefix.index("Preloaded content") < prefix.index("Architecture fixture")
    assert "Dynamic skill content" not in prefix
    first_task = task_prompt(prefix, card)
    context = {
        "related_cards": ["T-0042"],
        "lessons": [{"id": "lesson:1", "summary": "Save this lesson"}],
    }
    other_task = task_prompt(second, {**card, "id": "T-9999", "context": context})
    assert first_task != other_task
    assert (
        first_task.encode()[: len(prefix.encode())]
        == other_task.encode()[: len(prefix.encode())]
    )
    assert json.dumps(card["title"]) in first_task
    assert "Save this lesson" not in second and "T-0042" not in second
    assert (
        json.loads(other_task[len(second) :].split("\n\n", 1)[1])["context"] == context
    )


def test_executor_handoff_when_provider_or_profile_changes():
    from types import SimpleNamespace

    from agent_org.runner.dispatch import executor_handoff

    def route(provider, profile):
        return SimpleNamespace(adapter=SimpleNamespace(provider=provider), profile=profile)

    runs = [
        {"provider": "claude", "profile": "default", "submission": {"summary": "old"}},
        {"provider": "claude", "profile": "default", "submission": {"summary": "latest"}},
        {"provider": "claude", "profile": "default", "submission": None},
    ]
    assert executor_handoff(runs, route("claude", "default")) is None
    assert executor_handoff(runs, route("claude", "work")) == "latest"
    assert executor_handoff(runs, route("codex", "default")) == "latest"
    assert executor_handoff([], route("claude", "work")) is None
