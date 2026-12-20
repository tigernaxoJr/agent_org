import asyncio
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from time import time

import pytest
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent_org import api
from agent_org.adapters.base import Capability, Quota, RunError, RunResult, Usage
from agent_org.adapters.fake import FakeAdapter
from agent_org.adapters.registry import AdapterRegistry
from agent_org.api.http import _response
from agent_org.board import Board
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
    org_repo, adapter, *, reuse="task", rotate=3, allow_unscoped=False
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
        root.parent / "runtime", Limits(1000, 1000, max_concurrency=1)
    )
    return Runner(root, root / "runner" / "config.yaml", config, registry)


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
        RunResult(0, session_id="old", resumed=True, usage_cumulative=Usage(20, 48, 7)),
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
