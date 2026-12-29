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
from threading import Barrier, Event, Thread
from time import time
from typing import ClassVar

import pytest
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent_org import api, artifacts, runtime_admin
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
from agent_org.api import requests
from agent_org.api.http import _response
from agent_org.board import Board, InvalidTransition, RunLog
from agent_org.cli import main
from agent_org.config import Limits, RunnerConfig
from agent_org.index import KnowledgeIndex
from agent_org.mcp_server import create_server
from agent_org.runner import providers, verification
from agent_org.runner import worktree as worktree_module
from agent_org.runner.dispatch import Runner
from agent_org.runner.outbox import ingest
from agent_org.runner.prompt import fixed_prefix, load_skills, task_prompt
from agent_org.runner.providers import Model, ProviderRouter
from agent_org.runner.verification import review_result, verify_scope
from agent_org.runner.worktree import Worktree, git
from agent_org.schedules import schedule_template
from agent_org.settings import SettingsStore
from agent_org.state import RuntimeState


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
    for role_id, tools in (
        (
            "orchestrator",
            ["write_task_card", "get_card", "list_cards", "get_capacity", "get_skill"],
        ),
        ("backend-dev", ["write_repo", "get_card", "submit_result", "get_skill", "write_task_card"]),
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
    registry.register("agy", lambda: FakeAdapter([]))
    registry.get("codex").capabilities = frozenset()
    registry.get("claude").capabilities = frozenset()
    return Runner(root, root / "runner" / "config.yaml", config, registry)


def test_runner_releases_and_executes_a_scheduled_card(org_repo, card):
    runner = _runner(org_repo, CommitAdapter(passing=True))
    task = {key: value for key, value in card.items() if key != "id"}
    schedule = runner.store.schedules.create(schedule_template({
        "card": task, "timezone": "UTC", "start_date": "2020-01-02", "time": "00:00",
    }), now=0)
    assert runner.store.list() == []
    runner.run_once()
    [opened] = runner.store.list()
    assert opened["state"] == "done"
    assert runner.store.schedules.get(card["project"], schedule["id"])["last_card_id"] == opened["id"]


def test_orchestrator_can_schedule_active_roles_through_mcp(org_repo, card):
    runner = _runner(org_repo, CommitAdapter(passing=True))
    turn, run_id = runner.store.begin_chat("human:test", "安排每週工作")
    server = create_server(runner.store, runner.root, "orchestrator", run_id, config_path=runner.config_path)
    task = {key: value for key, value in card.items() if key != "id"}
    spec = {
        "card": task, "timezone": "Asia/Taipei", "start_date": "2099-12-22", "time": "19:00", "weekdays": [1],
    }
    with pytest.raises(ValueError, match="已啟用"):
        server.call("create_schedule", {"schedule": {**spec, "card": {**task, "role_id": "missing"}}})
    result = server.call("create_schedule", {"schedule": spec})
    assert result["next_local"].endswith("19:00+08:00")
    assert server.call("create_schedule", {"schedule": spec})["id"] == result["id"]
    assert server.call("list_schedules", {"project": card["project"]})[0]["id"] == result["id"]
    assert not runner.store.chat_cards(run_id)
    runner.store.finish_chat("human:test", turn, run_id, "ok", "已安排", RunLog(), None)
    with pytest.raises(PermissionError):
        server.call("create_schedule", {"schedule": spec})


def test_chat_outbox_can_create_a_schedule(org_repo, card):
    runner = _runner(org_repo, CommitAdapter(passing=True))
    run_id = runner.store.start_interactive("orchestrator", "agy")
    work = runner.config.runtime_root / "chat-for-test"
    outbox = work / ".org-outbox"
    outbox.mkdir(parents=True)
    task = {key: value for key, value in card.items() if key != "id"}
    (outbox / "schedule.json").write_text(json.dumps({
        "kind": "schedule",
        "schedule": {"card": task, "timezone": "UTC", "start_date": "2099-12-22", "time": "19:00"},
    }), encoding="utf-8")
    _, role = api.role_package(runner.root, "orchestrator", config_path=runner.config_path)
    notes = ingest(runner.store, work, work / "result", role, run_id, root=runner.root, config_path=runner.config_path)
    assert "已儲存" in notes[0]
    assert runner.store.schedules.list(card["project"])[0]["next_local"] == "2099-12-22T19:00+00:00"
    assert not runner.store.list()


def test_setup_runs_in_worktree_before_agent(org_repo, card, monkeypatch):
    class SetupAdapter(CommitAdapter):
        def run_headless(self, request, *, tools=None):
            assert (request.cwd / "setup-marker").read_text() == "ready"
            (request.cwd / "setup-marker").unlink()
            return super().run_headless(request, tools=tools)

    monkeypatch.setenv("ORG_ADMIN_PASSWORD", "server-secret")
    runner = _runner(org_repo, SetupAdapter(passing=True))
    project = runner.projects[card["project"]]
    runner.projects[project.id] = replace(project, setup=_python_command(
        "import os; from pathlib import Path; Path('setup-marker').write_text('ready'); "
        "print('installed', os.environ.get('ORG_ADMIN_PASSWORD'))"
    ))
    runner.store.create_card(card)
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"
    run = runner.store.runs_for_card(card["id"])[0]
    assert "installed None" in (Path(run["artifact_path"]) / "setup.log").read_text()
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
    blocked = runner.store.get(card["id"])
    assert blocked["state"] == "blocked" and blocked["retry_count"] == 0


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


def test_cleanup_retries_after_deletion_stops_halfway(org_repo, card, monkeypatch, caplog):
    root, target = org_repo
    runner = _merge_runner(org_repo, CommitAdapter(passing=True))
    worktree = runner.config.runtime_root / "worktrees" / card["id"]
    branch = f"org/{card['id']}"
    attempts = []
    rmtree = worktree_module.shutil.rmtree

    def temporarily_locked(path, **kwargs):
        if path == worktree:
            attempts.append(path)
            if len(attempts) == 1:
                (worktree / "source.txt").unlink()
                raise PermissionError("File is still open")
        rmtree(path, **kwargs)

    monkeypatch.setattr(worktree_module.shutil, "rmtree", temporarily_locked)
    runner.store.create_card(card)
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"
    assert "Worktree cleanup will be retried" in caplog.text
    assert worktree.exists()
    assert git(target, "branch", "--list", branch).stdout

    runner.run_once()
    assert attempts == [worktree, worktree]
    assert not worktree.exists()
    assert worktree.as_posix() not in git(target, "worktree", "list", "--porcelain").stdout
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


def test_merge_needs_no_git_identity_of_the_user(org_repo, card, monkeypatch, tmp_path):
    _, target = org_repo
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-config"))

    def work(cwd, attempt):
        (cwd / "source.txt").write_text("done\n", encoding="utf-8")
        _commit(target, {"upstream.txt": "new"})
        git(target, "config", "--unset", "user.name")
        git(target, "config", "--unset", "user.email")
        git(target, "config", "user.useConfigOnly", "true")

    runner, _ = _work_runner(org_repo, work)
    runner.store.create_card(card)
    _run_until(runner, card["id"], "done")
    assert (target / "source.txt").read_text(encoding="utf-8") == "done\n"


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
        "衝突：source.txt" if conflict else "upstream broke test"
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
    assert ("尚未存入版本紀錄的變更：untracked.txt" if dirty else "未使用指定的更新目標「main」") in reason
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
        name = "again.txt" if after_rebase else "extra.txt"
        (target / name).write_text("new base", encoding="utf-8")
        git(target, "add", name)
        git(target, "commit", "-m", "Advance during checks")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(runner, "_automatic_checks", advancing)
        runner.run_once()
    assert runner.store.get(card["id"])["state"] == "in_review"
    assert runner.router.state.paths_busy(card["project"], card["scope"]["paths"])
    upstream = git(target, "rev-parse", "HEAD").stdout
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"
    assert not runner.router.state.paths_busy(card["project"], card["scope"]["paths"])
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


class _InlineThread:
    """Finish the provider check before the first dispatch pass."""

    def __init__(self, *, target, **_):
        self.start = target

    def is_alive(self):
        return False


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
    monkeypatch.setattr(runner.router, "refresh", lambda **_: None)
    monkeypatch.setattr("agent_org.runner.dispatch.Thread", _InlineThread)

    def poll():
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
    monkeypatch.setattr(runner, "_pause", poll)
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
                        "outcome": "done",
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
    submission = runner.store.runs_for_card(card["id"])[0]["submission"]
    assert (submission["outcome"], submission["summary"]) == ("done", "Executor assessment")


def _read_only_runner(org_repo, reply, *, tools=("list_cards", "get_card", "submit_result")):
    class ReplyProvider(SessionProvider):
        provider = "agy"
        capabilities = (
            SessionProvider.capabilities
            - {Capability.MCP_STDIO, Capability.WORKSPACE_WRITE_SANDBOX}
        ) | {Capability.READ_ONLY}
        run_headless = FakeAdapter.run_headless

    adapter = ReplyProvider(RunResult(0, message=reply))
    adapter.manifest = {"capabilities": {"web_pages": False}}
    runner = _provider_runner(org_repo, adapter)
    role_file = org_repo[0] / "roles" / "backend-dev" / "role.yaml"
    role = yaml.safe_load(role_file.read_text(encoding="utf-8"))
    role["tools"] = {"allow": list(tools), "deny": []}
    role["routing"]["allowed_cli"] = ["agy"]
    role["routing"]["fallback_cli"] = "agy"
    _write_yaml(role_file, role)
    runner.router.models["agy"]["low"] = runner.router.models["agy"]["medium"]
    return runner, adapter


def test_read_only_cli_without_mcp_reads_the_board_and_submits_in_its_reply(org_repo, card):
    message = {
        "kind": "result", "outcome": "done", "summary": "看過\n```\n進度\n```",
        "artifact_files": [{"path": "report.md", "text": "# 報告"}, {"path": "sample.bin", "base64": "AP8="}],
    }
    runner, adapter = _read_only_runner(
        org_repo, f"完成。\n\n```org-outbox\n{json.dumps(message, ensure_ascii=False)}\n```\n",
    )
    runner.store.create_card({**card, "id": "RELATED", "title": "Ask for the deed", "kind": "human_action"})
    runner.store.create_card({**card, "id": "OTHER", "title": "Secret of another project",
                              "project": "elsewhere", "kind": "human_action"})
    runner.store.create_card({
        **card, "scope": {"paths": []}, "context": {"related_cards": ["RELATED", "OTHER"], "lessons": []},
    })
    runner.run_once()
    request = next(item for item in adapter.requests if item.read_only)
    board = json.loads(request.prompt.split("## Board")[1].split("\n\n")[2])
    assert [item["id"] for item in board["card_details"]] == ["RELATED"]
    assert "RELATED" in [item["id"] for item in board["unfinished_cards"]]
    assert "Secret of another project" not in request.prompt
    run = runner.store.runs_for_card(card["id"])[0]
    assert run["submission"]["summary"] == message["summary"]
    assert run["submission"]["artifacts"] == [".org-artifacts/report.md", ".org-artifacts/sample.bin"]
    delivery = Path(run["artifact_path"]) / "artifacts/.org-artifacts"
    assert (delivery / "report.md").read_text(encoding="utf-8") == "# 報告"
    assert (delivery / "sample.bin").read_bytes() == b"\x00\xff"
    assert runner.store.get(card["id"])["outcome"] == "done"


def test_restarted_report_uses_latest_default_and_cleans_its_branch(org_repo, card):
    _, target = org_repo
    reply = '```org-outbox\n{"kind":"result","outcome":"done","summary":"已確認"}\n```'
    runner, adapter = _read_only_runner(org_repo, reply)
    adapter._recordings.appendleft(RunResult(1, stderr="Try again"))
    runner.store.create_card({**card, "scope": {"paths": []}})
    _run_until(runner, card["id"], "queued", passes=1)
    runner.store.cancel(card["id"], by="fixture")
    (adapter.requests[0].cwd / "draft.md").write_text("half a report", encoding="utf-8")
    _commit(target, {"AGENTS.md": "最新版的專案指示"})
    runner.store.unblock_by_human(card["id"])
    _run_until(runner, card["id"], "done", passes=1)
    assert "最新版的專案指示" in adapter.requests[-1].prompt
    assert not git(target, "branch", "--list", f"org/{card['id']}").stdout
    [kept] = runner.config.runtime_root.glob("runs/*/uncommitted/1/draft.md")
    assert kept.read_text(encoding="utf-8") == "half a report"


@pytest.mark.parametrize(("tier", "runs"), [("low", True), ("medium", False)])
def test_web_work_that_needs_sources_skips_a_cli_that_cannot_open_pages(org_repo, card, tier, runs):
    runner, adapter = _read_only_runner(org_repo, "x", tools=("web", "submit_result"))
    runner.store.create_card({**card, "scope": {"paths": []}, "model_tier": tier})
    runner.run_once()
    assert bool(adapter.requests) is runs
    if runs:
        assert "not open a page" in adapter.requests[0].prompt


def test_task_too_long_for_the_cli_is_blocked_without_rejection(org_repo, card):
    class TooLong(SessionProvider):
        run_headless = FakeAdapter.run_headless

    adapter = TooLong(RunResult(1, error=RunError.TOO_LONG, stderr="內容比命令列上限多。"))
    runner = _provider_runner(org_repo, adapter)
    runner.store.create_card(card)
    runner.run_once()
    blocked = runner.store.get(card["id"])
    assert (blocked["state"], blocked["retry_count"]) == ("blocked", 0)
    assert runner.store.history(card["id"])[-1]["reason"] == "內容比命令列上限多。"
    assert "Target instructions." in adapter.requests[0].shortenable[0]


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


def test_refused_login_asks_a_person_and_spends_no_retry(org_repo, card, monkeypatch):
    class Refused(SessionProvider):
        run_headless = FakeAdapter.run_headless

    adapter = Refused(*[RunResult(1, error=RunError.AUTH, failure="Your refresh token was revoked.")] * 5)
    runner = _provider_runner(org_repo, adapter)
    runner.store.create_card(card)
    runner.run_once()
    runner.run_once()  # The status command still says yes, but nobody has signed in.
    waiting = runner.store.get(card["id"])
    assert (waiting["state"], waiting["waiting_capacity"], len(adapter.requests)) == ("queued", True, 1)
    assert runner.store.get("provider-login-codex-default")["state"] == "queued"
    monkeypatch.setattr(providers, "LOGIN_RETRY_SECONDS", 0)
    for _ in range(4):
        runner.run_once()
    # Trying again by itself did not help, so the card waits for a person.
    assert (runner.store.get(card["id"])["state"], len(adapter.requests)) == ("queued", 3)
    for _ in range(2):
        runner.store.resolve_card("provider-login-codex-default", by="person")
        runner.run_once()
    blocked = runner.store.get(card["id"])
    assert (blocked["state"], blocked["retry_count"], len(adapter.requests)) == ("blocked", 0, 5)
    reason = runner.store.history(card["id"])[-1]["reason"]
    assert "重新登入" in reason and "refresh token was revoked" in reason


def test_run_that_never_got_to_the_work_gives_its_reason_but_no_lesson(org_repo, card):
    class Slow(SessionProvider):
        run_headless = FakeAdapter.run_headless

    runner = _provider_runner(org_repo, Slow(
        RunResult(124, stderr="use --effort", error=RunError.TIMEOUT, failure="超過時間上限。")
    ))
    runner.store.create_card(card)
    runner.run_once()
    rejected = runner.store.get(card["id"])
    assert rejected["rejections"] == ["執行失敗：超過時間上限。"]
    assert "lesson" not in rejected and not KnowledgeIndex(runner.config.runtime_root).search("時間", kind="lesson")[1]


def _stdio(runner, role, card=None):
    code = (
        "import sys; from pathlib import Path; from agent_org.board import Board; "
        "from agent_org.mcp_server import create_server; "
        "store=Board(Path(sys.argv[1])); card=sys.argv[4] or None; "
        "run=store.get(card)['run_id'] if card else store.start_interactive(sys.argv[3], 'test'); "
        "create_server(store, Path(sys.argv[2]), sys.argv[3], run, card).serve()"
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
                "create_schedule",
                "list_schedules",
                "propose_skill",
                "assign_skill",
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
                "propose_skill",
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
                return json.loads(result.content[0].text)

            args = {"query": "payment", "k": 10}
            cards = await call("search_history", args)
            assert len(cards) == 1 and cards[0]["id"] == "T-0124"
            assert set(cards[0]) == {"id", "summary"}
            other_args = {**args, "filters": {"project": "other"}}
            assert await call("search_history", other_args) == []
            lessons = await call("search_lessons", {**args, "paths": ["source.txt"]})
            assert len(lessons) == 1 and lessons[0]["summary"] == lesson["summary"]
            visible = await call("get_card", {"id": "T-0124"})
            assert (
                visible["id"] == "T-0124"
                and visible["history"][-1]["to_state"] == "done"
            )
            assert await call("get_card", {"id": "T-0125"}) is None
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
            assert len(json.loads(result.content[0].text)) == 1
            return json.loads(result.content[0].text)[0]["id"]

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


@pytest.mark.parametrize("hook_name", ["pre-commit", "commit-msg"])
def test_commit_hook_refusal_blocks_without_retry(org_repo, card, hook_name):
    _, target = org_repo
    hook = target / ".git" / "hooks" / hook_name
    git(target, "config", "core.hooksPath", str(hook.parent))
    hook.write_text("#!/bin/sh\necho 'Review these edits'\nexit 1\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    adapter = CommitAdapter(passing=True)
    adapter.commit = False
    runner = _runner(org_repo, adapter)
    runner.store.create_card(card)
    blocked = _run_until(runner, card["id"], "blocked", passes=1)
    assert blocked["retry_count"] == 0
    assert "Review these edits" in _last_reason(runner, card["id"])
    runner.run_once()
    checkout = adapter.requests[0].cwd
    assert "pass" in (checkout / "source.txt").read_text(encoding="utf-8")
    if hook_name == "commit-msg":  # Nobody submits it any more, so nothing has to pass the hook.
        runner.store.cancel(card["id"], by="fixture")
        runner._maintenance()
        assert not checkout.exists()
        assert "pass" in git(target, "show", f"org/{card['id']}:source.txt").stdout
        return
    hook.unlink()
    runner.store.unblock_by_human(card["id"])
    _run_until(runner, card["id"], "done", passes=1)
    assert len(adapter.requests) == 1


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
    assert "沒有找到這個任務的新版本紀錄" in runner.store.get(card["id"])["rejections"][0]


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
    assert request.mcp_cmd == () and request.token_budget == 84  # Left for today.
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
        ["「Role criterion」：Evidence for 1: fail"] if retries else []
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


def test_finished_work_is_reviewed_even_if_it_used_up_the_card_budget(org_repo, card):
    adapter = ReviewAdapter(_review_output("pass"))
    runner = _runner(org_repo, adapter, tokens_per_card=16)
    runner.store.set_review_enabled(True)
    runner.store.create_card(card)
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"
    assert len(adapter.requests) == 2


def test_review_waits_for_tokens_and_an_account_without_doing_the_work_again(org_repo, card, monkeypatch):
    adapter = ReviewAdapter(_review_output("pass"))
    runner = _runner(org_repo, adapter)
    runner.store.set_review_enabled(True)
    runner.store.create_card(card)
    select = runner.router.select
    away = True
    monkeypatch.setattr(runner.router, "select", lambda *args, **kwargs: (
        (None, None) if away and "review_avoid" in kwargs else select(*args, **kwargs)
    ))
    checks = []
    monkeypatch.setattr(runner, "_automatic_checks", lambda *args, real=runner._automatic_checks: (
        checks.append(1), real(*args))[1])
    runner.run_once()
    held = runner.store.get(card["id"])
    assert (held["state"], held["dispatch_hold"]) == ("in_review", "no_reviewer")
    runner.run_once()
    runner.limits = replace(runner.limits, tokens_per_day=16)
    runner.run_once()
    assert runner.store.get(card["id"])["dispatch_hold"] == "daily_token_budget"
    assert not checks  # The project's checks may take long, so they wait as well.
    away, runner.limits = False, replace(runner.limits, tokens_per_day=100)
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"
    assert [run["phase"] for run in runner.store.runs_for_card(card["id"])] == ["execute", "review"]


def test_a_person_decides_what_the_review_cannot(org_repo, card):
    def undecided():
        adapter = ReviewAdapter(_review_output("unsure"))
        runner = _runner(org_repo, adapter)
        runner.store.set_review_enabled(True)
        created = runner.store.create_card({key: value for key, value in card.items() if key != "id"})
        runner.run_once()
        assert runner.store.get(created["id"])["state"] == "blocked"
        assert runner.store.can_accept(created["id"])
        return runner, adapter, created["id"]

    # Restarting asks for another review of the same work, not for the work again.
    runner, adapter, card_id = undecided()
    adapter._recordings.append(RunResult(0, _review_output("pass"), usage=Usage(2, 3, 4)))
    assert runner.store.unblock_by_human(card_id)["state"] == "in_review"
    runner.run_once()
    assert runner.store.get(card_id)["state"] == "done"
    assert [run["phase"] for run in runner.store.runs_for_card(card_id)] == ["execute", "review", "review"]

    # The person passes it: checked and merged, but not reviewed again.
    runner, adapter, card_id = undecided()
    asked = len(adapter.requests)
    assert runner.store.unblock_by_human(card_id, accepted_by="human-ui")["state"] == "in_review"
    runner.run_once()
    assert runner.store.get(card_id)["state"] == "done" and len(adapter.requests) == asked
    with pytest.raises(InvalidTransition):
        runner.store.unblock_by_human(card_id, accepted_by="human-ui")

    # A note is a new instruction for the executor.
    runner, adapter, card_id = undecided()
    assert runner.store.unblock_by_human(card_id, note="改用英文")["state"] == "queued"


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
            "wrong count" if report["count"] == 0 else "JSON Schema 的 type 規則"
        ) in final["rejections"][0]


def test_change_outside_scope_fails_before_independent_review(org_repo, card):
    adapter = CommitAdapter(passing=True)
    runner = _runner(org_repo, adapter)
    runner.store.set_review_enabled(True)
    runner.store.create_card({**card, "scope": {"paths": ["src/**"]}})
    runner.run_once()
    final = runner.store.get(card["id"])
    assert final["state"] == "queued"
    assert "範圍以外的檔案：source.txt" in final["rejections"][0]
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
    RuntimeState(runner.config.runtime_root).adapter_report("agy", None, "1", {"version": "unknown", "login": "unknown"})
    assert main(["status", "--root", str(root)]) == 0
    shown = capsys.readouterr().out
    assert "queued: 1" in shown and shown.count("agy") == 1 and "agy：找不到這個 CLI" in shown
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


def test_executors_learn_that_the_runner_commits_for_a_protected_git_directory(org_repo, card):
    executor = CommitAdapter(passing=True)
    prompts, run = [], executor.run_headless
    executor.run_headless = lambda request, **kwargs: (prompts.append(request.prompt), run(request, **kwargs))[1]
    runner = _runner(org_repo, executor)
    runner.store.create_card(card)
    runner.run_once()
    assert "the Runner commits them" in prompts[0]
    assert "the Runner commits them" not in task_prompt("", card, report_only=True)


def test_missing_role_file_blocks_the_card_without_running_it(org_repo, card):
    root, _ = org_repo
    runner, executor = _work_runner(org_repo, lambda cwd, attempt: None)
    (api.role_package(root, card["role_id"])[0] / "soul.md").unlink()
    created = runner.store.create_card(card)
    runner.run_once()
    final = runner.store.get(created["id"])
    assert final["state"] == "blocked" and not executor.attempts
    assert "soul.md" in runner.store.history(created["id"])[-1]["reason"]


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
        json.loads(other_task.partition("and rejections)\n\n")[2])["context"] == context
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


class WorkAdapter(FakeAdapter):
    """An executor that runs work(cwd, attempt), which may return a RunResult."""

    def __init__(self, work):
        super().__init__([])
        self.work, self.attempts = work, 0

    def run_headless(self, request, *, tools=None):
        self.attempts += 1
        result = self.work(request.cwd, self.attempts)
        return result or RunResult(0, "OK", usage=Usage(1, 10, 5), model="fixture-model")


def _work_runner(org_repo, work, *, max_retries=3, max_concurrency=1, **project):
    """A Runner with real git and automatic merges, whose checks pass unless given."""
    adapter = WorkAdapter(work)
    runner = _runner(org_repo, adapter, max_retries=max_retries, max_concurrency=max_concurrency)
    current = runner.projects["billing-service"]
    runner.projects[current.id] = replace(
        current, **{"auto_merge": True, "test": "", "lint": "", **project}
    )
    return runner, adapter


def _commit(repo, files, message="Fixture change", *flags):
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8", newline="\n")
    git(repo, "add", *flags, *files)
    git(repo, "commit", "-m", message)


def _run_until(runner, card_id, state, *, passes=5):
    for _ in range(passes):
        runner.run_once()
        if runner.store.get(card_id)["state"] == state:
            break
    current = runner.store.get(card_id)
    assert current["state"] == state, runner.store.history(card_id)[-1]["reason"]
    return current


def _last_reason(runner, card_id):
    return runner.store.history(card_id)[-1]["reason"]


def test_runner_never_signs_its_commit_or_rebase(org_repo, card):
    _, target = org_repo
    git(target, "config", "commit.gpgsign", "true")
    git(target, "config", "gpg.program", "agent-org-no-such-signer")

    def work(cwd, _):
        (cwd / "source.txt").write_text("changed", encoding="utf-8")
        git(target, "commit", "--no-gpg-sign", "--allow-empty", "-m", "Main advanced")

    runner, _ = _work_runner(org_repo, work)
    runner.store.create_card(card)
    _run_until(runner, card["id"], "done", passes=1)
    assert git(target, "log", "-2", "--format=%s").stdout.splitlines()[-1] == "Main advanced"


@pytest.mark.parametrize("rewrite", [False, True])
def test_clean_restarted_task_advances_to_default_branch(org_repo, card, rewrite):
    _, target = org_repo
    seen = []

    def work(cwd, attempt):
        seen.append((cwd / "source.txt").read_text(encoding="utf-8").strip())
        if attempt == 1:
            return RunResult(1, stderr="Try again")
        _commit(cwd, {"source.txt": "changed"})
        return None

    runner, _ = _work_runner(org_repo, work, max_retries=0)
    runner.store.create_card(card)
    _run_until(runner, card["id"], "blocked", passes=1)
    _commit(target, {"source.txt": "upstream", "outside-scope.txt": "upstream"})
    if rewrite:
        git(target, "reset", "--soft", "HEAD^")
        git(target, "commit", "--amend", "--no-edit")
    run_base = git(target, "rev-parse", "HEAD").stdout.strip()
    runner.store.unblock_by_human(card["id"])
    _run_until(runner, card["id"], "done", passes=1)
    assert seen == ["original", "upstream"]
    assert runner.store.runs_for_card(card["id"])[-1]["base_head"] == run_base


def test_overlapping_task_waits_for_checks_and_merge(org_repo, card, tmp_path):
    started, release = tmp_path / "checking", tmp_path / "release"
    seen = []

    def work(cwd, _):
        seen.append((cwd / "source.txt").read_text(encoding="utf-8").strip())
        _commit(cwd, {"source.txt": str(len(seen))})

    check = tmp_path / "check.py"
    check.write_text(
        "from pathlib import Path; from time import monotonic, sleep\n"
        f"Path({str(started)!r}).touch()\n"
        "deadline = monotonic() + 15\n"
        f"while not Path({str(release)!r}).exists():\n"
        "    assert monotonic() < deadline\n"
        "    sleep(0.02)\n", encoding="utf-8",
    )
    command = _python_command(f"import runpy; runpy.run_path({str(check)!r})")
    runner, _ = _work_runner(org_repo, work, test=command, max_concurrency=2)
    runner.store.create_card(card)
    with ThreadPoolExecutor() as pool:
        first = pool.submit(runner._process, card["id"])
        try:
            _wait_for(started.exists)
            runner.store.create_card({**card, "id": "T-0002"})
            assert runner.store.get(card["id"])["state"] == "in_review"
            assert not runner._process("T-0002")
        finally:
            release.touch()
        assert first.result(timeout=15)
    _run_until(runner, "T-0002", "done", passes=1)
    assert seen == ["original", "1"]
    # Deleting a runtime refuses names that it does not know.
    assert {path.name for path in runner.config.runtime_root.iterdir()} <= runtime_admin._ENTRIES


@pytest.mark.skipif(os.name == "nt", reason="Windows filenames use Unicode")
def test_runner_commits_non_utf8_filename_without_changing_its_bytes(org_repo, card):
    _, target = org_repo
    name = os.fsdecode(b"notes-\xff\r.txt")

    def work(cwd, _):
        (cwd / name).write_text("original filename", encoding="utf-8")

    runner, _ = _work_runner(org_repo, work)
    runner.store.create_card({**card, "scope": {"paths": ["notes-*"]}})
    _run_until(runner, card["id"], "done", passes=1)
    assert (target / name).read_text(encoding="utf-8") == "original filename"


def test_document_can_show_conflict_marker_examples(org_repo, card):
    _, target = org_repo
    example = "<<<<<<< HEAD\nfirst\n=======\nsecond\n>>>>>>> main\n"
    runner, _ = _work_runner(org_repo, lambda cwd, _: _commit(cwd, {"docs/git.md": example}))
    runner.store.create_card({**card, "scope": {"paths": ["docs/**"]}})
    _run_until(runner, card["id"], "done", passes=1)
    assert (target / "docs" / "git.md").read_text(encoding="utf-8") == example


@pytest.fixture
def upstream(org_repo, tmp_path, monkeypatch):
    """The repository of the submodule ``lib`` that the target uses."""
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    path = tmp_path / "upstream"
    path.mkdir()
    git(path, "init", "-b", "main")
    git(path, "config", "user.name", "Submodule fixture")
    git(path, "config", "user.email", "submodule@example.test")
    git(path, "config", "commit.gpgsign", "false")
    git(path, "config", "core.hooksPath", os.devnull)
    _commit(path, {"lib.txt": "v1"})
    git(org_repo[1], "submodule", "add", str(path), "lib")
    git(org_repo[1], "commit", "-m", "Add submodule")
    return path


def test_a_conflict_is_still_known_after_the_checkout_was_replaced(org_repo, card, monkeypatch):
    _, target = org_repo

    def work(cwd, attempt):
        if attempt > 1:
            return _commit(cwd, {"source.txt": "resolved"})
        _commit(cwd, {"source.txt": "work"})
        _commit(target, {"source.txt": "main"})
        runner._worktree(runner.projects[card["project"]], runner.store.get(card["id"])).start_merge()
        git(cwd, "commit", "-am", "Commit the conflict markers by accident")

    runner, _ = _work_runner(org_repo, work, test="", lint="")
    runner.store.create_card(card)
    with monkeypatch.context() as patch:
        patch.setattr(runner, "_review", lambda *_: False)
        runner.run_once()
    runner._worktree(runner.projects[card["project"]], runner.store.get(card["id"])).cleanup()
    _run_until(runner, card["id"], "done")
    assert (target / "source.txt").read_text(encoding="utf-8") == "resolved"


@pytest.mark.parametrize("available", [True, False])
def test_fast_forward_updates_initialized_submodule(org_repo, card, tmp_path, monkeypatch, upstream, available):
    _, target = org_repo
    _commit(upstream, {"lib.txt": "v2"})
    tip = git(upstream, "rev-parse", "HEAD").stdout.strip()

    def work(cwd, attempt):
        assert (cwd / "lib" / "lib.txt").read_text(encoding="utf-8") == ("v1" if attempt == 1 else "v2")
        if attempt == 1:
            git(cwd / "lib", "checkout", "--detach", tip)
            git(cwd, "commit", "-am", "Update lib")
            if not available:
                upstream.rename(tmp_path / "unavailable")
        else:
            _commit(cwd, {"source.txt": "later task"})

    runner, adapter = _work_runner(
        org_repo, work, test=_python_command("assert open('lib/lib.txt').read() == 'v2'"),
    )
    runner.store.create_card({**card, "scope": {"paths": ["lib"]}})
    if available:
        _killed_at(runner, monkeypatch, runner.store, "complete")
        runner._worktree(runner.projects[card["project"]], runner.store.get(card["id"])).cleanup()
    _run_until(runner, card["id"], "done" if available else "blocked", passes=1)
    assert git(target, "rev-parse", "HEAD:lib").stdout.strip() == tip
    if not available:
        assert "成果已套用，但專案的子模組更新尚未確認" in _last_reason(runner, card["id"])
        (tmp_path / "unavailable").rename(upstream)
        git(target, "submodule", "update", "--checkout", "--", "lib")
        runner.store.unblock_by_human(card["id"])
        _run_until(runner, card["id"], "done", passes=1)
        assert adapter.attempts == 1
    assert not git(target, "status", "--porcelain").stdout
    runner.store.create_card({**card, "id": "T-0002"})
    _run_until(runner, "T-0002", "done", passes=1)


def test_a_task_runs_when_the_submodules_cannot_be_fetched(org_repo, card, tmp_path, upstream):
    _, target = org_repo
    upstream.rename(tmp_path / "unreachable")

    def work(cwd, _):
        assert (cwd / "lib").is_dir() and not list((cwd / "lib").iterdir())
        _commit(cwd, {"source.txt": "changed"})

    runner, _ = _work_runner(org_repo, work)
    runner.store.create_card(card)
    _run_until(runner, card["id"], "done", passes=1)
    assert git(target, "show", "--name-only", "--format=", "HEAD").stdout.split() == ["source.txt"]
    assert not git(target, "status", "--porcelain").stdout


def test_a_submodule_that_cannot_be_updated_does_not_cost_the_checkout(
    org_repo, card, tmp_path, upstream, monkeypatch,
):
    _, target = org_repo
    _commit(target, {".gitignore": "notes.txt\n"})
    runner, _ = _work_runner(org_repo, lambda *_: None)
    worktree = runner._worktree(runner.projects[card["project"]], runner.store.create_card(card))
    worktree.prepare()
    (worktree.path / "notes.txt").write_text("keep me", encoding="utf-8")
    _commit(upstream, {"lib.txt": "v2"})
    git(target, "submodule", "update", "--remote", "--", "lib")
    git(target, "commit", "-am", "Update lib")
    upstream.rename(tmp_path / "unreachable")
    assert worktree.prepare() == git(target, "rev-parse", "HEAD").stdout.strip()
    assert (worktree.path / "notes.txt").read_text(encoding="utf-8") == "keep me"
    assert not list((worktree.path / "lib").iterdir()) and not worktree.pending()

    def interrupted(path, *_, **__):
        (path / "lib" / ".git").write_text("gitdir: ../missing", encoding="utf-8")
        raise OSError("interrupted")

    monkeypatch.setattr("agent_org.runner.worktree.update_submodules", interrupted)
    _commit(target, {"more.txt": "more"})
    assert worktree.prepare() == git(target, "rev-parse", "HEAD").stdout.strip()
    assert not list((worktree.path / "lib").iterdir()) and not worktree.pending()


@pytest.mark.parametrize("committed", [False, True])
def test_work_inside_a_submodule_survives_cancelling(org_repo, card, upstream, committed):
    runner, _ = _work_runner(org_repo, lambda *_: None)
    worktree = runner._worktree(runner.projects[card["project"]], runner.store.create_card(card))
    worktree.prepare()
    lib = worktree.path / "lib"
    (lib / "lib.txt").write_text("only here", encoding="utf-8")
    if committed:
        git(lib, "-c", "user.name=T", "-c", "user.email=t@example.test", "commit", "-am", "Only here")
    runner.store.cancel(card["id"], by="human-ui")
    runner._finish(card["id"])
    assert (lib / "lib.txt").read_text(encoding="utf-8") == "only here"
    git(lib, "checkout", "--quiet", "--force", "origin/main")
    git(worktree.path, "add", "lib")
    runner._finish(card["id"])
    assert not worktree.path.exists()


def test_merge_keeps_ignored_files_and_continues_after_unblocking(org_repo, card):
    _, target = org_repo
    _commit(target, {".gitignore": ".env\n"})
    (target / ".env").write_text("mine", encoding="utf-8")
    runner, adapter = _work_runner(
        org_repo, lambda cwd, _: _commit(cwd, {".env": "theirs"}, "Add settings", "--force")
    )
    runner.store.create_card({**card, "scope": {"paths": []}})
    _run_until(runner, card["id"], "blocked", passes=1)
    assert ".env" in _last_reason(runner, card["id"])
    assert (target / ".env").read_text(encoding="utf-8") == "mine"

    (target / ".env").rename(target.parent / "env-backup")
    unblocked = runner.store.unblock_by_human(card["id"], note="Moved it away")
    assert unblocked["state"] == "in_review"
    _run_until(runner, card["id"], "done", passes=1)
    assert (target / ".env").read_text(encoding="utf-8") == "theirs"
    assert adapter.attempts == 1


@pytest.mark.parametrize("committed", [True, False])
def test_directory_with_its_own_repository_is_rejected(org_repo, card, committed):
    _, target = org_repo

    def work(cwd, attempt):
        if attempt == 1:
            nested = cwd / "api"
            nested.mkdir()
            git(nested, "init")
            git(nested, "config", "user.email", "fixture@example.test")
            git(nested, "config", "user.name", "Fixture")
            _commit(nested, {"app.py": "work"})
            if committed:
                git(cwd, "add", "api")
                git(cwd, "commit", "-m", "Add api")
        else:
            worktree_module.shutil.rmtree(cwd / "api" / ".git", onexc=worktree_module._retry_readonly)
            if committed:
                git(cwd, "rm", "--cached", "api")

    runner, _ = _work_runner(org_repo, work)
    runner.store.create_card({**card, "scope": {"paths": []}})
    runner.run_once()
    rejected = runner.store.get(card["id"])
    assert rejected["state"] == "queued" and "刪除 api/.git" in rejected["rejections"][0]
    _run_until(runner, card["id"], "done", passes=1)
    assert (target / "api" / "app.py").read_text(encoding="utf-8") == "work"


def test_half_created_worktree_is_rebuilt(org_repo, card, monkeypatch):
    _, target = org_repo
    _commit(target, {f"file{number}.txt": "keep" for number in range(3)})
    run_git, interrupted = worktree_module.git, []

    def killed_once(repo, *args, **options):
        result = run_git(repo, *args, **options)
        if args[:2] == ("worktree", "add") and not interrupted:
            path = runner.config.runtime_root / "worktrees" / card["id"]
            admin = target / ".git" / "worktrees" / card["id"]
            interrupted.append(path)
            (admin / "locked").write_text("initializing", encoding="utf-8")
            (admin / "index").rename(admin / "index.lock")
            (path / "file2.txt").unlink()
            raise subprocess.TimeoutExpired(args, 30)
        return result

    monkeypatch.setattr(worktree_module, "git", killed_once)
    runner, adapter = _work_runner(
        org_repo, lambda cwd, _: (cwd / "source.txt").write_text("changed", encoding="utf-8") and None
    )
    runner.store.create_card(card)
    runner.run_once()
    assert interrupted and adapter.attempts == 0
    _run_until(runner, card["id"], "done", passes=1)
    changed = git(target, "show", "--format=", "--name-status", "HEAD").stdout.split()
    assert changed == ["M", "source.txt"]


def test_deleted_worktree_directory_is_created_again(org_repo, card):
    runner, _ = _work_runner(
        org_repo, lambda cwd, attempt: _commit(cwd, {"source.txt": f"attempt {attempt}"}),
        test=_python_command("assert open('source.txt').read() == 'attempt 2'"),
    )
    runner.store.create_card(card)
    runner.run_once()
    path = runner.config.runtime_root / "worktrees" / card["id"]
    worktree_module.shutil.rmtree(path, onexc=worktree_module._retry_readonly)
    _run_until(runner, card["id"], "done", passes=1)


def test_unfinished_work_is_committed_before_blocking(org_repo, card):
    _, target = org_repo

    def work(cwd, _):
        (cwd / "source.txt").write_text("half done", encoding="utf-8")
        (cwd / "new 檔.txt").write_text("also", encoding="utf-8")
        return RunResult(1, stderr="Timed out")

    runner, _ = _work_runner(org_repo, work, max_retries=0)
    runner.store.create_card(card)
    _run_until(runner, card["id"], "blocked", passes=1)
    assert not (runner.config.runtime_root / "worktrees" / card["id"]).exists()
    branch = f"org/{card['id']}"
    assert git(target, "show", f"{branch}:source.txt").stdout == "half done"
    assert git(target, "show", f"{branch}:new 檔.txt").stdout == "also"
    assert git(target, "log", "-1", "--format=%s", branch).stdout.startswith("WIP T-0123")


def test_worktree_stays_if_its_work_cannot_be_saved(org_repo, card, caplog):
    def work(cwd, _):
        git(cwd, "init", "api")
        (cwd / "api" / "app.py").write_text("work", encoding="utf-8")
        return RunResult(1, stderr="Timed out")

    runner, _ = _work_runner(org_repo, work, max_retries=0)
    runner.store.create_card(card)
    _run_until(runner, card["id"], "blocked", passes=1)
    runner.run_once()
    assert (runner.config.runtime_root / "worktrees" / card["id"] / "api" / "app.py").exists()
    assert caplog.text.count("Worktree cleanup will be retried") == 1


def test_cleanup_does_not_delete_through_links(org_repo, card, tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "keep.txt").write_text("mine", encoding="utf-8")

    def work(cwd, _):
        if sys.platform == "win32":
            import _winapi

            _winapi.CreateJunction(str(shared), str(cwd / "node_modules"))
        else:
            (cwd / "node_modules").symlink_to(shared, target_is_directory=True)
        _commit(cwd, {"source.txt": "changed"})

    _, target = org_repo
    _commit(target, {".gitignore": "node_modules\n"})
    runner, _ = _work_runner(org_repo, work)
    runner.store.create_card(card)
    _run_until(runner, card["id"], "done", passes=1)
    assert not (runner.config.runtime_root / "worktrees" / card["id"]).exists()
    assert (shared / "keep.txt").read_text(encoding="utf-8") == "mine"


def test_blocked_result_goes_to_a_person_without_merging(org_repo, card):
    _, target = org_repo
    before = git(target, "rev-parse", "HEAD").stdout

    def work(cwd, _):
        _commit(cwd, {"source.txt": "half done"})
        runner.store.submit_result(card["id"], runner.store.get(card["id"])["run_id"], {
            "outcome": "blocked", "summary": "Stopped", "blocked_reason": "缺少測試帳號", "artifacts": [],
        })

    runner, adapter = _work_runner(org_repo, work)
    runner.store.create_card(card)
    blocked = _run_until(runner, card["id"], "blocked", passes=1)
    assert _last_reason(runner, card["id"]) == "缺少測試帳號" and blocked["retry_count"] == 0
    assert git(target, "rev-parse", "HEAD").stdout == before and adapter.attempts == 1
    assert runner.store.unblock(card["id"])["state"] == "queued"


def test_unexpected_merge_error_blocks_and_unblocking_only_merges(org_repo, card, monkeypatch):
    _, target = org_repo
    runner, adapter = _work_runner(org_repo, lambda cwd, _: _commit(cwd, {"source.txt": "changed"}))
    runner.store.create_card(card)
    with monkeypatch.context() as patch:
        def failing(*_):
            raise PermissionError("source.txt is in use")

        patch.setattr("agent_org.runner.dispatch.target_head", failing)
        _run_until(runner, card["id"], "blocked", passes=1)
    assert "source.txt is in use" in _last_reason(runner, card["id"])
    runner.store.unblock_by_human(card["id"])
    _run_until(runner, card["id"], "done", passes=1)
    assert (target / "source.txt").read_text(encoding="utf-8") == "changed"
    assert adapter.attempts == 1


def test_merge_recovers_if_the_worktree_disappeared(org_repo, card, monkeypatch):
    _, target = org_repo

    def work(cwd, _):
        _commit(cwd, {"source.txt": "changed"})
        _commit(target, {"upstream.txt": "new"})

    runner, adapter = _work_runner(org_repo, work)
    runner.store.create_card(card)
    with monkeypatch.context() as patch:
        def killed(worktree, *_):
            worktree.cleanup()
            raise sqlite3.OperationalError("The process ended here")

        patch.setattr("agent_org.runner.dispatch.rebase", killed)
        runner.run_once()
    assert runner.store.get(card["id"])["state"] == "in_review"
    _run_until(runner, card["id"], "done", passes=1)
    assert (target / "source.txt").read_text(encoding="utf-8") == "changed"
    assert adapter.attempts == 1


def test_review_that_keeps_failing_is_blocked(org_repo, card, monkeypatch):
    runner, _ = _work_runner(org_repo, lambda cwd, _: _commit(cwd, {"source.txt": "changed"}))

    def broken(*_, **__):
        raise RuntimeError("Unexpected state")

    monkeypatch.setattr(runner, "_automatic_checks", broken)
    runner.store.create_card(card)
    for state in ("in_review", "in_review", "blocked"):
        runner.run_once()
        assert runner.store.get(card["id"])["state"] == state
    assert "Unexpected state" in _last_reason(runner, card["id"])


def test_result_survives_unwritable_logs(org_repo, card):
    def work(cwd, _):
        _commit(cwd, {"source.txt": "changed"})
        run_id = runner.store.get(card["id"])["run_id"]
        (runner.config.runtime_root / "runs" / run_id / "stdout.log").mkdir(parents=True)

    runner, adapter = _work_runner(org_repo, work)
    runner.store.create_card(card)
    _run_until(runner, card["id"], "done", passes=1)
    assert adapter.attempts == 1
    assert runner.store.runs_for_card(card["id"])[0]["output_tokens"] == 5


def test_runner_error_after_the_executor_counts_as_a_rejection(org_repo, card, monkeypatch):
    runner, _ = _work_runner(org_repo, lambda cwd, _: _commit(cwd, {"source.txt": "changed"}))
    record, failures = runner.store.record_run, iter([ValueError("Unusable token count")])

    def broken_once(*args, **options):
        if error := next(failures, None):
            raise error
        record(*args, **options)

    monkeypatch.setattr(runner.store, "record_run", broken_once)
    runner.store.create_card(card)
    runner.run_once()
    rejected = runner.store.get(card["id"])
    assert rejected["state"] == "queued" and rejected["retry_count"] == 1
    assert "Unusable token count" in rejected["rejections"][0]


def _run_in_thread(runner, monkeypatch):
    """Run the real loop. Returns a function that stops it and waits for its end."""
    monkeypatch.setattr("agent_org.runner.dispatch.POLL_SECONDS", 0.02)
    shutdown = Event()
    thread = Thread(target=runner.run, args=(shutdown,), daemon=True)
    thread.start()

    def stop():
        shutdown.set()
        thread.join(10)
        assert not thread.is_alive()

    return stop


def _wait_for(condition, seconds=10):
    deadline = time() + seconds
    while not condition():
        assert time() < deadline
        Event().wait(0.01)


def test_loop_survives_failing_maintenance_and_reads(org_repo, card, monkeypatch, caplog):
    runner, _ = _work_runner(org_repo, lambda cwd, _: _commit(cwd, {"source.txt": "changed"}))

    def locked(*_):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(runner.store, "refresh_budget_holds", locked)
    read, failures = runner._cards, iter([1, 2])
    monkeypatch.setattr(
        runner, "_cards", lambda **options: locked() if next(failures, None) else read(**options)
    )
    runner.store.create_card(card)
    stop = _run_in_thread(runner, monkeypatch)
    try:
        _wait_for(lambda: runner.store.get(card["id"])["state"] == "done")
    finally:
        stop()
    assert caplog.text.count("Dispatch pass failed") == 1


def test_provider_check_that_hangs_holds_up_neither_dispatch_nor_closing(org_repo, card, monkeypatch):
    runner, _ = _work_runner(org_repo, lambda cwd, _: _commit(cwd, {"source.txt": "changed"}))
    runner.router.refresh()
    release = Event()
    monkeypatch.setattr(runner.router, "refresh", lambda **_: release.wait(30))
    monkeypatch.setattr("agent_org.runner.dispatch.SWEEP_SECONDS", 0.1)
    runner.store.create_card(card)
    stop = _run_in_thread(runner, monkeypatch)
    try:
        _wait_for(lambda: runner.store.get(card["id"])["state"] == "done")
    finally:
        stop()
        release.set()


def test_waiting_cards_do_not_hold_up_others(org_repo, card, monkeypatch):
    release, other = Event(), Event()

    def work(cwd, _):
        if cwd.name == "T-0009":
            other.set()
            _commit(cwd, {"src/new.txt": "work"})
            return
        assert release.wait(10)
        _commit(cwd, {f"docs/{cwd.name}.txt": "work"})

    runner, _ = _work_runner(org_repo, work, max_concurrency=2)
    process, looked_at = runner._process, []
    monkeypatch.setattr(runner, "_process", lambda id: looked_at.append(id) or process(id))
    for id in ("T-0001", "T-0002", "T-0003"):
        runner.store.create_card({**card, "id": id, "scope": {"paths": ["docs"]}})
    runner.store.create_card({**card, "id": "T-0009", "scope": {"paths": ["src"]}})
    stop = _run_in_thread(runner, monkeypatch)
    try:
        assert other.wait(10)
        _wait_for(lambda: runner.store.get("T-0009")["state"] != "claimed")
        assert looked_at.count("T-0002") <= 2 and looked_at.count("T-0003") <= 2
    finally:
        release.set()
        stop()


def test_abandoned_card_restarts_at_once_but_a_running_one_stays(org_repo, card):
    runner, adapter = _work_runner(
        org_repo, lambda cwd, _: _commit(cwd, {"source.txt": "changed"}), max_concurrency=2
    )
    other = runner.store.create_card({**card, "id": "T-0124", "scope": {"paths": ["docs"]}})
    runner.store.create_card(card)
    state = runner.router.state
    for row in (card, other):
        claim = runner.store.claim(row["id"], lease_seconds=7200)
        assert state.acquire_paths(
            card["project"], row["id"], claim["run_id"], row["scope"]["paths"], time() + 7200
        )
    with worktree_module.card_lock(runner.config.runtime_root, other["id"]) as locked:
        assert locked
        runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done" and adapter.attempts == 1
    assert runner.store.get(other["id"])["state"] == "claimed"
    assert state.paths_busy(card["project"], ["docs"])


def test_running_card_outlives_its_lease(org_repo, card):
    def work(cwd, _):
        # As if the computer had slept for hours.
        with closing(sqlite3.connect(runner.store.path)) as db, db:
            db.execute("UPDATE cards SET lease_expires_at = 1 WHERE state = 'claimed'")
        with closing(sqlite3.connect(runner.router.state.path)) as db, db:
            db.execute("UPDATE path_locks SET lease_expires_at = 1")
        with ThreadPoolExecutor() as pool:
            pool.submit(runner._maintenance).result()
        assert runner.router.state.paths_busy(card["project"], card["scope"]["paths"])
        with closing(sqlite3.connect(runner.store.path)) as db, db:
            db.execute("UPDATE cards SET lease_expires_at = 1 WHERE state = 'claimed'")
        _commit(cwd, {"source.txt": "changed"})

    runner, adapter = _work_runner(org_repo, work)
    runner.store.create_card(card)
    _run_until(runner, card["id"], "done", passes=1)
    assert adapter.attempts == 1


@pytest.mark.parametrize("how", ["edit", "rebase"])
def test_conflict_can_be_resolved_on_the_next_attempt(org_repo, card, how):
    _, target = org_repo

    def work(cwd, attempt):
        source = cwd / "source.txt"
        if attempt == 1:
            _commit(cwd, {"source.txt": "mine\n"})
            _commit(target, {"source.txt": "upstream\n"})
            return
        assert "<<<<<<< " in source.read_text(encoding="utf-8")
        if how == "edit" and attempt == 3:
            source.write_text("upstream\nmine\n", encoding="utf-8", newline="\n")
            _commit(target, {"more.txt": "later change"})
        elif how == "rebase":
            git(cwd, "reset", "--hard", "refs/heads/main")
            _commit(cwd, {"source.txt": "upstream\nmine\n"})

    runner, adapter = _work_runner(org_repo, work)
    runner.store.create_card(card)
    finished = _run_until(runner, card["id"], "done")
    assert "衝突：source.txt" in finished["rejections"][0]
    if how == "edit":
        # The second attempt left the markers.
        assert "衝突標記：source.txt" in finished["rejections"][1]
    assert adapter.attempts == (3 if how == "edit" else 2)
    assert (target / "source.txt").read_text(encoding="utf-8") == "upstream\nmine\n"


def test_setup_runs_again_on_a_new_base_and_its_output_is_not_merged(org_repo, card):
    _, target = org_repo
    _commit(target, {"deps.txt": "a"})

    def work(cwd, _):
        assert (cwd / "installed.lock").read_text(encoding="utf-8") == "a"
        _commit(cwd, {"source.txt": "changed"})
        _commit(target, {"deps.txt": "a b"})

    runner, _ = _work_runner(
        org_repo, work,
        setup=_python_command("open('installed.lock', 'w').write(open('deps.txt').read())"),
        test=_python_command(
            "assert open('installed.lock').read() == open('deps.txt').read(); "
            "open('coverage.xml', 'w').write('x')"
        ),
    )
    runner.store.create_card(card)
    _run_until(runner, card["id"], "done", passes=1)
    assert sorted(git(target, "ls-files").stdout.split()) == ["AGENTS.md", "deps.txt", "source.txt"]


def test_check_that_changes_the_cards_own_file_is_rejected(org_repo, card):
    def work(cwd, attempt):
        if attempt == 1:
            (cwd / "source.txt").write_text("changed", encoding="utf-8")

    runner, _ = _work_runner(
        org_repo, work,
        lint=_python_command("open('source.txt', 'w').write('formatted')"),
    )
    runner.store.create_card(card)
    runner.run_once()
    assert "檢查指令改動了這個任務已儲存的檔案：source.txt" in runner.store.get(card["id"])["rejections"][0]
    _run_until(runner, card["id"], "done", passes=1)


def test_file_outside_scope_can_be_removed_again(org_repo, card):
    def work(cwd, attempt):
        if attempt == 1:
            _commit(cwd, {"source.txt": "changed", "notes.tmp": "oops"})
        else:
            git(cwd, "rm", "notes.tmp")
            git(cwd, "commit", "-m", "Remove notes")

    runner, _ = _work_runner(org_repo, work)
    runner.store.create_card(card)
    runner.run_once()
    assert "notes.tmp" in runner.store.get(card["id"])["rejections"][0]
    _run_until(runner, card["id"], "done", passes=1)


def test_scope_may_contain_directories_named_like_patterns():
    page = "app/users/[id]/page.tsx"
    verify_scope([page], [page])
    verify_scope([page], ["app/users/[id]/**"])
    with pytest.raises(ValueError, match="範圍以外"):
        verify_scope(["app/users/[name]/page.tsx"], [page])


def test_commits_on_another_branch_are_taken_over(org_repo, card):
    _, target = org_repo

    def work(cwd, _):
        git(cwd, "switch", "-c", "feature/x")
        _commit(cwd, {"source.txt": "changed"})

    runner, _ = _work_runner(org_repo, work)
    runner.store.create_card(card)
    _run_until(runner, card["id"], "done", passes=1)
    assert (target / "source.txt").read_text(encoding="utf-8") == "changed"


def test_unrelated_commits_are_rejected_and_the_next_attempt_starts(org_repo, card):
    def work(cwd, attempt):
        if attempt == 1:
            _commit(cwd, {"source.txt": "first"})
        elif attempt == 2:
            git(cwd, "checkout", "--detach", "refs/heads/main")
            _commit(cwd, {"source.txt": "second"})
        else:
            assert git(cwd, "symbolic-ref", "--short", "HEAD").stdout.strip() == f"org/{card['id']}"
            _commit(cwd, {"source.txt": "last"})

    runner, adapter = _work_runner(
        org_repo, work, test=_python_command("assert open('source.txt').read() == 'last'")
    )
    runner.store.create_card(card)
    finished = _run_until(runner, card["id"], "done")
    assert "這個任務的工作版本" in finished["rejections"][1] and adapter.attempts == 3


def test_ignored_artifact_is_kept_after_the_worktree_is_gone(org_repo, card):
    _, target = org_repo
    _commit(target, {".gitignore": "artifacts/\n"})

    def work(cwd, _):
        _commit(cwd, {"source.txt": "changed"})
        (cwd / "artifacts").mkdir()
        (cwd / "artifacts" / "report.md").write_text("findings", encoding="utf-8")
        runner.store.submit_result(card["id"], runner.store.get(card["id"])["run_id"], {
            "outcome": "done", "summary": "Finished", "artifacts": ["artifacts/report.md", "../../x"],
        })

    runner, _ = _work_runner(org_repo, work)
    runner.store.create_card(card)
    _run_until(runner, card["id"], "done", passes=1)
    run = runner.store.runs_for_card(card["id"])[0]
    kept = Path(run["artifact_path"]) / "artifacts"
    assert (kept / "artifacts" / "report.md").read_text(encoding="utf-8") == "findings"
    assert len([path for path in kept.rglob("*") if path.is_file()]) == 1


def test_delivery_folder_stays_with_the_same_card_and_is_available_to_dependents(org_repo, card):
    _, target = org_repo
    first = card["id"]
    dependent = "T-0124"

    def work(cwd, attempt):
        folder = cwd / ".org-artifacts"
        assert git(cwd, "check-ignore", ".org-artifacts/report.md").returncode == 0
        if attempt == 1:
            (folder / "report.md").write_text("original", encoding="utf-8")
            assert not git(cwd, "status", "--porcelain").stdout
        elif attempt == 2:
            assert (folder / "report.md").read_text(encoding="utf-8") == "original"
            (folder / "extra.csv").write_text("extra", encoding="utf-8")
            _commit(cwd, {"source.txt": "first card"})
        else:
            assert list(folder.iterdir()) == []
            upstream = cwd / f".org-inputs/{first}/.org-artifacts"
            assert (upstream / "report.md").read_text(encoding="utf-8") == "original"
            assert (upstream / "extra.csv").read_text(encoding="utf-8") == "extra"
            _commit(cwd, {"source.txt": "second card"})
        current = first if attempt < 3 else dependent
        run_id = runner.store.get(current)["run_id"]
        submission = {"outcome": "done", "summary": "Report"}
        if attempt == 1:
            submission.update(
                outcome="blocked", blocked_reason="Need input", artifacts=[r".org-artifacts\report.md"],
            )
        runner.store.submit_result(current, run_id, submission)

    runner, adapter = _work_runner(org_repo, work)
    runner.store.create_card(card)
    _run_until(runner, first, "blocked", passes=1)
    assert not (runner.config.runtime_root / "worktrees" / first).exists()
    runner.store.unblock_by_human(first, note="Continue with the saved report")
    runner.store.create_card(card | {"id": dependent, "depends_on": [first]})
    _run_until(runner, dependent, "done")
    assert adapter.attempts == 3
    attempts = runner.store.runs_for_card(first)
    assert [run["submission"]["artifacts"] for run in attempts] == [
        [".org-artifacts/report.md"], [".org-artifacts/extra.csv", ".org-artifacts/report.md"],
    ]
    assert not git(target, "ls-files", "--", ".org-artifacts").stdout


def test_missing_and_uncopiable_artifacts_are_removed_without_retry(org_repo, card, monkeypatch):
    create_temp = verification.NamedTemporaryFile

    def fail_copy(*args, **kwargs):
        if kwargs["dir"].name == "no-space":
            raise OSError("copy failed")
        return create_temp(*args, **kwargs)

    monkeypatch.setattr(verification, "NamedTemporaryFile", fail_copy)

    def work(cwd, _):
        _commit(cwd, {"source.txt": "changed"})
        folder = cwd / ".org-artifacts"
        (folder / "saved.txt").write_text("saved", encoding="utf-8")
        (folder / "no-space").mkdir()
        (folder / "no-space/copy.txt").write_text("copy", encoding="utf-8")
        try:
            (folder / "link.txt").symlink_to(cwd / "source.txt")
        except OSError as error:
            if getattr(error, "winerror", None) != 1314:
                raise
        run_id = runner.store.get(card["id"])["run_id"]
        runner.store.submit_result(card["id"], run_id, {
            "outcome": "done", "summary": "Report", "artifacts": ["missing.txt", ".org-artifacts/link.txt"],
        })

    runner, adapter = _work_runner(org_repo, work)
    runner.store.create_card(card)
    _run_until(runner, card["id"], "done", passes=1)
    [run] = runner.store.runs_for_card(card["id"])
    assert adapter.attempts == 1 and run["submission"]["artifacts"] == [".org-artifacts/saved.txt"]
    for name in ("missing.txt", "link.txt", "copy.txt"):
        assert name in run["submission"]["summary"]


@pytest.mark.parametrize("submission", [{}, {"artifacts": ["saved.txt"], "artifacts_unsaved": True}])
def test_artifact_checks_require_a_complete_delivery(submission):
    with pytest.raises(ValueError, match="請重新提交"):
        verification._artifacts(None, {"submission": submission})


def test_artifact_quota_waits_and_resumes_the_same_run(org_repo, card, monkeypatch):
    monkeypatch.setattr(artifacts, "MIN_QUOTA_BYTES", 10)
    _, target = org_repo
    _commit(target, {"source.txt": "pass base\n"})
    first, second, no_files = card["id"], "T-0124", "T-0125"

    def work(cwd, _):
        current = cwd.name
        _commit(cwd, {"no-files.txt" if current == no_files else "source.txt": f"pass {current}"})
        if current != no_files:
            (cwd / ".org-artifacts/report.txt").write_bytes(b"123456")
        runner.store.submit_result(current, runner.store.get(current)["run_id"], {
            "outcome": "done", "summary": "Report",
        })

    runner, adapter = _work_runner(org_repo, work)
    settings = SettingsStore.for_config(runner.config_path)
    settings.set_setting(artifacts.QUOTA_SETTING, 10)
    runner.store.create_card(card)
    _run_until(runner, first, "done", passes=1)
    runner.store.create_card(card | {"id": second})
    held = _run_until(runner, second, "in_review", passes=1)
    assert held["dispatch_hold"] == artifacts.QUOTA_HOLD and adapter.attempts == 2
    assert artifacts.used_bytes(runner.store) == 6
    [item] = [row for row in requests.listing(runner.store)["requests"] if row["status"] == "needs_you"]
    assert item["status"] == "needs_you" and item["cards"][0]["blocked_reason"] == artifacts.QUOTA_REASON
    runner.store.create_card(card | {"id": no_files, "scope": {"paths": ["no-files.txt"]}})
    _run_until(runner, no_files, "done")
    assert runner.store.get(second)["dispatch_hold"] == artifacts.QUOTA_HOLD
    first_run = runner.store.runs_for_card(first)[0]["run_id"]
    artifacts.delete_files(runner.store, [(first_run, ".org-artifacts/report.txt")])
    _run_until(runner, second, "done")
    assert adapter.attempts == 3
    [run] = runner.store.runs_for_card(second)
    assert run["run_id"] == held["run_id"] and run["submission"]["artifacts"] == [".org-artifacts/report.txt"]


@pytest.mark.parametrize("outcome", ["done", "blocked"])
@pytest.mark.parametrize(("sizes", "skipped", "reason"), [
    ([25 * 1024 * 1024 + 1, 1], 0, "單檔 25 MiB"),
    ([1] * 51, 50, "最多可交付 50 個"),
    ([25 * 1024 * 1024] * 4 + [1], 4, "合計超過 100 MiB"),
])
def test_artifact_submission_limits(org_repo, card, outcome, sizes, skipped, reason):
    _, target = org_repo
    _commit(target, {".gitignore": "out/\n"})
    names = [f"out/{index}.bin" for index in range(len(sizes))]

    def work(cwd, _):
        _commit(cwd, {"source.txt": "changed"})
        (cwd / "out").mkdir()
        for name, size in zip(names, sizes, strict=True):
            with (cwd / name).open("wb") as artifact:
                artifact.truncate(size)
        runner.store.submit_result(card["id"], runner.store.get(card["id"])["run_id"], {
            "outcome": outcome, "summary": "Report", "blocked_reason": "缺少測試帳號",
            "artifacts": names,
        })

    runner, adapter = _work_runner(org_repo, work)
    runner.store.create_card(card)
    state = "queued" if outcome == "done" else "blocked"
    reviewed = _run_until(runner, card["id"], state, passes=1)

    assert adapter.attempts == 1
    if outcome == "done":
        assert reviewed["retry_count"] == 1
        assert reason in reviewed["rejections"][0]
    else:
        assert reviewed["retry_count"] == 0
        assert _last_reason(runner, card["id"]) == "缺少測試帳號"
    run = runner.store.runs_for_card(card["id"])[0]
    kept = Path(run["artifact_path"]) / "artifacts"
    assert not (kept / names[skipped]).exists()
    for name, size in zip(names, sizes, strict=True):
        if name != names[skipped]:
            assert (kept / name).stat().st_size == size


def test_branch_of_an_earlier_runtime_is_left_alone(org_repo, card):
    _, target = org_repo
    old = f"org/{card['id']}"
    git(target, "switch", "-c", old)
    _commit(target, {"old.txt": "from another runtime"})
    git(target, "switch", "main")
    tip = git(target, "rev-parse", old).stdout
    seen = []

    def work(cwd, attempt):
        seen.append(git(cwd, "symbolic-ref", "--short", "HEAD").stdout.strip())
        _commit(cwd, {"source.txt": f"attempt {attempt}"})

    runner, _ = _work_runner(
        org_repo, work, test=_python_command("assert open('source.txt').read() == 'attempt 2'")
    )
    runner.store.create_card(card)
    _run_until(runner, card["id"], "done")
    assert seen[0] == seen[1] != old and seen[0].startswith(f"{old}-")
    assert not (target / "old.txt").exists()
    assert git(target, "for-each-ref", "--format=%(refname:short)", "refs/heads/org").stdout.split() == [old]
    assert git(target, "rev-parse", old).stdout == tip


def test_maintenance_does_not_start_git_for_every_finished_card(org_repo, card, monkeypatch):
    runner, _ = _work_runner(org_repo, lambda *_: None)
    for number in range(20):
        row = runner.store.create_card({**card, "id": f"T-1{number:03}"})
        run_id = runner.store.claim(row["id"], lease_seconds=60)["run_id"]
        runner.store.complete(row["id"], run_id)
        runner.store.record_merge(row["id"], run_id)
        runner.store.finish_merge(row["id"], run_id, "0" * 40, review_skipped=True)
    calls = []

    def counted(repo, *args, **options):
        calls.append(args)
        return git(repo, *args, **options)

    monkeypatch.setattr(worktree_module, "git", counted)
    monkeypatch.setattr("agent_org.runner.dispatch.git", counted)
    runner._maintenance()
    assert len(calls) == 1


def test_review_result_may_be_in_a_code_fence():
    answer = json.dumps({"results": [{"criterion": 1, "status": "pass", "reason": "Done."}]})
    assert review_result(f"```json\n{answer}\n```\n", ["One"])["status"] == "pass"
    assert review_result(f"Here it is:\n```json\n{answer}\n```", ["One"])["status"] == "unsure"


class _Killed(BaseException):
    """Ends the Runner at once, like a power failure."""


def _killed_at(runner, monkeypatch, target, name):
    """Run once and end the Runner at the first call of target.name."""
    def killed(*_, **__):
        raise _Killed

    with monkeypatch.context() as patch:
        patch.setattr(target, name, killed)
        with pytest.raises(_Killed):
            runner.run_once()


@pytest.mark.parametrize("when", ["checks", "merge"])
def test_edits_made_after_a_crash_are_kept(org_repo, card, monkeypatch, when):
    _, target = org_repo
    runner, adapter = _work_runner(
        org_repo, lambda cwd, _: _commit(cwd, {"source.txt": "changed"}),
        test=_python_command("pass"),
    )
    runner.store.create_card(card)
    if when == "checks":
        _killed_at(runner, monkeypatch, runner, "_check")
    else:
        _killed_at(runner, monkeypatch, sys.modules["agent_org.runner.dispatch"], "fast_forward")
    path = runner.config.runtime_root / "worktrees" / card["id"]
    (path / "source.txt").write_text("changed by hand", encoding="utf-8")
    (path / "notes").mkdir()
    (path / "notes" / "new.txt").write_text("mine", encoding="utf-8")
    _run_until(runner, card["id"], "done", passes=1)
    assert (target / "source.txt").read_text(encoding="utf-8") == "changed"
    run = runner.store.runs_for_card(card["id"])[0]
    kept = runner.config.runtime_root / "runs" / run["run_id"] / "uncommitted" / "1"
    assert (kept / "source.txt").read_text(encoding="utf-8") == "changed by hand"
    assert (kept / "notes" / "new.txt").read_text(encoding="utf-8") == "mine"
    assert adapter.attempts == 1


def test_missing_files_that_cannot_be_restored_are_not_deletions(org_repo, card):
    _, target = org_repo
    _commit(target, {"docs/guide.txt": "keep"})

    def work(cwd, attempt):
        _commit(cwd, {"source.txt": f"attempt {attempt}"})
        return RunResult(1, stderr="Stopped") if attempt == 1 else None

    runner, adapter = _work_runner(org_repo, work)
    runner.store.create_card({**card, "scope": {"paths": []}})
    runner.run_once()
    path = runner.config.runtime_root / "worktrees" / card["id"]
    (target / ".git" / "worktrees" / card["id"] / "index").unlink()
    worktree_module.shutil.rmtree(path / "docs")
    (path / "docs").write_text("in the way", encoding="utf-8")
    for _ in range(2):  # The second attempt must not find a half restored index.
        _run_until(runner, card["id"], "blocked", passes=1)
        assert "docs/guide.txt" in _last_reason(runner, card["id"])
        assert (path / "docs").read_text(encoding="utf-8") == "in the way"
        runner.store.unblock_by_human(card["id"])
    assert adapter.attempts == 1

    (path / "docs").unlink()
    _run_until(runner, card["id"], "done", passes=1)
    assert (target / "docs" / "guide.txt").read_text(encoding="utf-8") == "keep"


def test_merge_into_a_branch_that_was_switched_to_meanwhile_is_not_done(org_repo, card, monkeypatch):
    _, target = org_repo
    before = git(target, "rev-parse", "HEAD").stdout
    runner, adapter = _work_runner(org_repo, lambda cwd, _: _commit(cwd, {"source.txt": "changed"}))
    runner.store.create_card(card)

    def switched(repo, *args, **options):
        if "--ff-only" in args:
            git(repo, "switch", "-c", "mine")
        return git(repo, *args, **options)

    with monkeypatch.context() as patch:
        patch.setattr("agent_org.runner.merge.git", switched)
        _run_until(runner, card["id"], "blocked", passes=1)
    assert git(target, "rev-parse", "main").stdout == before
    reason = _last_reason(runner, card["id"])
    assert "成果進了 mine" in reason
    undo = reason.partition("執行 git ")[2].partition(" 還原")[0]
    git(target, *undo.split())
    assert git(target, "rev-parse", "mine").stdout == before

    git(target, "switch", "main")
    runner.store.unblock_by_human(card["id"])
    _run_until(runner, card["id"], "done", passes=1)
    assert (target / "source.txt").read_text(encoding="utf-8") == "changed"
    assert adapter.attempts == 1


@pytest.mark.parametrize("conflict", ["binary", "deleted"])
def test_conflict_without_markers_has_to_be_decided(org_repo, card, conflict):
    _, target = org_repo
    (target / "logo.bin").write_bytes(b"\0base")
    git(target, "add", "logo.bin")
    git(target, "commit", "-m", "Add logo")

    def work(cwd, attempt):
        if attempt == 1:
            for repo, content in ((cwd, b"\0card"), (target, b"\0main")):
                (repo / "logo.bin").write_bytes(content)
                if repo == target and conflict == "deleted":
                    (repo / "logo.bin").unlink()
                git(repo, "commit", "-am", "Change logo")
        elif attempt == 4:
            # Writing the same content again also decides, without running git.
            (cwd / "logo.bin").write_bytes((cwd / "logo.bin").read_bytes())

    runner, adapter = _work_runner(org_repo, work, max_retries=1)
    runner.store.create_card({**card, "scope": {"paths": []}})
    for expected in ("queued", "blocked", "blocked"):
        # Blocking must not commit the open conflict, or the next attempt would pass.
        runner.run_once()
        current = runner.store.get(card["id"])
        assert current["state"] == expected
        if expected == "blocked":
            assert "還沒有決定要用哪份內容：logo.bin" in _last_reason(runner, card["id"])
            runner.store.unblock_by_human(card["id"])
    _run_until(runner, card["id"], "done", passes=1)
    assert (target / "logo.bin").read_bytes() == b"\0card" and adapter.attempts == 4


def test_undecided_conflict_of_a_merge_by_the_executor_is_rejected(org_repo, card):
    _, target = org_repo
    (target / "logo.bin").write_bytes(b"\0base")
    git(target, "add", "logo.bin")
    git(target, "commit", "-m", "Add logo")

    def work(cwd, attempt):
        if attempt == 1:
            for repo, content in ((cwd, b"\0card"), (target, b"\0main")):
                (repo / "logo.bin").write_bytes(content)
                git(repo, "commit", "-am", "Change logo")
            git(cwd, "merge", "main", check=False)
        else:
            git(cwd, "add", "logo.bin")

    runner, _ = _work_runner(org_repo, work)
    runner.store.create_card({**card, "scope": {"paths": []}})
    finished = _run_until(runner, card["id"], "done", passes=2)
    assert len(finished["rejections"]) == 1 and "logo.bin" in finished["rejections"][0]


def test_recorded_result_is_used_after_a_crash(org_repo, card, monkeypatch):
    _, target = org_repo
    runner, adapter = _work_runner(org_repo, lambda cwd, _: _commit(cwd, {"source.txt": "changed"}))
    runner.store.create_card(card)
    _killed_at(runner, monkeypatch, runner.store, "complete")
    assert runner.store.get(card["id"])["state"] == "claimed"
    _run_until(runner, card["id"], "done", passes=1)
    assert (target / "source.txt").read_text(encoding="utf-8") == "changed"
    assert adapter.attempts == 1


def test_ignored_artifact_is_checked_again_after_unblocking_the_merge(org_repo, card):
    root, target = org_repo
    _commit(target, {".gitignore": "out/\n", "report.schema.json": '{"required": ["count"]}'})
    _role_verification(root, {"checks": [{"schema": "report.schema.json"}]})

    def work(cwd, _):
        _commit(cwd, {"source.txt": "changed"})
        (cwd / "out").mkdir()
        (cwd / "out" / "report.json").write_text('{"count": 1}', encoding="utf-8")
        runner.store.submit_result(card["id"], runner.store.get(card["id"])["run_id"], {
            "outcome": "done", "summary": "Finished", "artifacts": ["out/report.json"],
        })
        (target / "unsaved.txt").write_text("mine", encoding="utf-8")

    runner, adapter = _work_runner(org_repo, work)
    runner.store.create_card(card)
    _run_until(runner, card["id"], "blocked", passes=1)
    assert "unsaved.txt" in _last_reason(runner, card["id"])
    (target / "unsaved.txt").unlink()
    runner.store.unblock_by_human(card["id"])
    _run_until(runner, card["id"], "done", passes=1)
    assert adapter.attempts == 1


def test_changed_setup_output_is_not_discarded(org_repo):
    runner, _ = _work_runner(org_repo, None)
    worktree = Worktree.for_card(
        runner.projects["billing-service"], runner.config.runtime_root, "T-1"
    )
    worktree.prepare()
    with worktree.generating():
        for name in ("settings.txt", "cache.txt", "source.txt"):
            (worktree.path / name).write_text("generated", encoding="utf-8")
    (worktree.path / "settings.txt").write_text("edited", encoding="utf-8")
    worktree.discard_generated()
    assert (worktree.path / "settings.txt").read_text(encoding="utf-8") == "edited"
    assert not (worktree.path / "cache.txt").exists()
    assert (worktree.path / "source.txt").read_text(encoding="utf-8") == "original\n"
    assert list(worktree.pending()) == ["settings.txt"]


def test_foreign_directory_in_the_place_of_the_worktree_blocks(org_repo, card):
    runner, adapter = _work_runner(org_repo, lambda cwd, _: None)
    path = runner.config.runtime_root / "worktrees" / card["id"]
    path.mkdir(parents=True)
    git(path, "init")
    (path / "mine.txt").write_text("mine", encoding="utf-8")
    runner.store.create_card(card)
    _run_until(runner, card["id"], "blocked", passes=1)
    assert f"worktrees/{card['id']}" in _last_reason(runner, card["id"])
    assert (path / "mine.txt").exists() and adapter.attempts == 0


@pytest.mark.skipif(os.name == "nt", reason="Windows ends the command together with the Runner")
def test_command_that_outlives_the_runner_keeps_the_card_lock(tmp_path):
    held = (
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "from agent_org.adapters import _process\n"
        "from agent_org.runner.worktree import card_lock\n"
        "with card_lock(Path(sys.argv[1]), 'T-1', for_commands=True):\n"
        "    subprocess.Popen([sys.executable, '-c', 'input()'], stdin=0, start_new_session=True,\n"
        "                     pass_fds=_process.HELD_LOCKS.get())\n"
        "    print('ready', flush=True)\n"
        "    os._exit(1)\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", held, str(tmp_path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as runner:
        assert runner.stdout.readline() == "ready\n"
        with worktree_module.card_lock(tmp_path, "T-1") as locked:
            assert not locked

        def released():
            with worktree_module.card_lock(tmp_path, "T-1") as locked:
                return locked

        runner.stdin.close()
        _wait_for(released)


def test_project_check_timeout_blocks_without_rejection(org_repo, card):
    runner = _runner(org_repo, CommitAdapter(passing=True))
    runner.limits = replace(runner.limits, check_timeout_seconds=1)
    project = runner.projects[card["project"]]
    command = _python_command("import time; open('check.tmp', 'w').close(); time.sleep(3)")
    runner.projects[project.id] = replace(project, test=command, lint="")
    runner.store.create_card(card)
    runner.run_once()
    blocked = runner.store.get(card["id"])
    assert blocked["state"] == "blocked" and blocked["retry_count"] == 0
    reason = runner.store.history(card["id"])[-1]["reason"]
    assert command in reason and "1 秒" in reason and "limits.check_timeout_seconds" in reason
    # What the check left behind is not work of the card.
    assert "check.tmp" not in git(project.repo, "ls-tree", "--name-only", f"org/{card['id']}").stdout
    assert len([*(runner.store.path.parent / "runs").rglob("uncommitted/*/check.tmp")]) == 1  # A person may have made it.


def test_a_card_that_cannot_be_dispatched_says_so_and_is_tried_again(org_repo, card, monkeypatch):
    runner = _runner(org_repo, CommitAdapter(passing=True))
    runner.store.create_card(card)
    with monkeypatch.context() as patch:
        patch.setattr(runner.router, "select", lambda *_, **__: 1 / 0)
        runner.run_once()
    waiting = runner.store.get(card["id"])
    assert (waiting["state"], waiting["dispatch_hold"]) == ("queued", "dispatch_error")
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "done"


def test_missing_project_folder_blocks_before_executor(org_repo, card):
    runner = _runner(org_repo, CommitAdapter(passing=True))
    project = runner.projects[card["project"]]
    runner.projects[project.id] = replace(project, repo=project.repo / "missing")
    runner.store.create_card(card)
    runner.run_once()
    blocked = runner.store.get(card["id"])
    assert blocked["state"] == "blocked" and blocked["retry_count"] == 0
    assert "執行前準備失敗" in runner.store.history(card["id"])[-1]["reason"]
