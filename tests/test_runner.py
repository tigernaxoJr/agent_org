import asyncio
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent_org import api
from agent_org.adapters.base import RunResult, Usage
from agent_org.adapters.fake import FakeAdapter
from agent_org.adapters.registry import AdapterRegistry
from agent_org.cli import main
from agent_org.config import Limits, RunnerConfig
from agent_org.runner.dispatch import Runner
from agent_org.runner.prompt import fixed_prefix, load_skills, task_prompt
from agent_org.runner.worktree import git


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
        "test": _python_command(
            "from pathlib import Path; p=Path('source.txt'); "
            "assert 'pass' in p.read_text(), 'fixture test failure'"
        ),
        "lint": _python_command("print('fixture lint passed')"),
    }
    _write_yaml(root / "runner" / "projects.yaml", {"projects": [project]})
    return root, target


class CommitAdapter(FakeAdapter):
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
        git(request.cwd, "add", "source.txt")
        git(request.cwd, "commit", "-m", "Fixture task")
        return result


def _runner(
    org_repo, adapter, *, tokens_per_card=100, tokens_per_day=100, max_retries=3
):
    root, _ = org_repo
    config = RunnerConfig(
        root.parent / "runtime",
        Limits(
            tokens_per_card, tokens_per_day, max_concurrency=1, max_retries=max_retries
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
    runner.run_once()
    assert runner.store.get(card["id"])["state"] == "blocked"
    assert not worktree.exists()
    assert git(target, "show", f"org/{card['id']}:source.txt").stdout.count("fail") == 2


def test_no_new_commit_is_rejected(org_repo, card):
    runner = _runner(org_repo, FakeAdapter([RunResult(0)]))
    runner.store.create_card(card)
    runner.run_once()
    assert "Expected a new commit" in runner.store.get(card["id"])["rejections"][0]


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
    registry.register("codex", lambda: adapter)
    monkeypatch.setattr("agent_org.cli.default_registry", lambda: registry)
    assert main(["chat", "--provider", "codex", "--root", str(root)]) == 0
    workdir, instructions, mcp = adapter.interactive_calls[0]
    assert workdir.is_dir() and workdir.name.startswith("human-")
    assert "Role soul" in instructions and "--card" not in mcp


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
    other_task = task_prompt(second, {**card, "id": "T-9999"})
    assert first_task != other_task
    assert (
        first_task.encode()[: len(prefix.encode())]
        == other_task.encode()[: len(prefix.encode())]
    )
    assert json.dumps(card["title"]) in first_task
