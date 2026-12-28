"""Roles that may not change the project deliver a report instead, on every CLI."""

import pytest
import yaml
from test_runner import SessionProvider, _provider_runner, _write_yaml, org_repo  # noqa: F401 - a fixture

from agent_org import api
from agent_org.adapters.base import Capability, RunResult
from agent_org.mcp_server import create_server
from agent_org.runner.prompt import task_prompt
from agent_org.runner.worktree import git


class Reporter(SessionProvider):
    """Leaves files behind if it can, as a test run does, and hands in its report."""

    capabilities = SessionProvider.capabilities | {Capability.READ_ONLY}

    def __init__(self, summary="3 項測試沒過", **submission):
        super().__init__()
        self.submission = {"outcome": "done", "summary": summary, **submission} if summary else None
        self.seen = []

    def run_headless(self, request, *, tools=None):
        self.seen.append(request)
        if request.writable_root:
            (request.cwd / "source.txt").write_text("a snapshot\n", encoding="utf-8")
            (request.cwd / "coverage.xml").write_text("<coverage/>\n", encoding="utf-8")
        if self.submission:
            card = self.store.get(request.cwd.name)
            self.store.submit_result(card["id"], card["run_id"], self.submission)
        return RunResult(0)


def _reporting(org_repo, adapter, tools):  # noqa: F811
    runner = _provider_runner(org_repo, adapter)
    adapter.store = runner.store
    role_file = org_repo[0] / "roles" / "backend-dev" / "role.yaml"
    role = yaml.safe_load(role_file.read_text(encoding="utf-8"))
    # What an executor needs to hand in its work is not listed, because every card needs it.
    role["tools"] = {"allow": tools, "deny": ["destructive_shell"]}
    _write_yaml(role_file, role)
    return runner


@pytest.mark.parametrize("tools", [["read_repo"], ["read_repo", "run_tests"]])
def test_a_role_without_write_tools_delivers_a_report(org_repo, card, tools):  # noqa: F811
    _, target = org_repo
    before = git(target, "rev-parse", "HEAD").stdout
    adapter = Reporter(artifacts=["coverage.xml"] if "run_tests" in tools else [])
    runner = _reporting(org_repo, adapter, tools)
    runner.store.create_card({**card, "scope": {"paths": []}})
    runner.run_once()

    final = runner.store.get(card["id"])
    assert (final["outcome"], final["retry_count"]) == ("done", 0), runner.store.history(card["id"])[-1]
    request = adapter.seen[0]
    # Only a role that runs commands gets a place to write.
    assert request.read_only is ("run_tests" not in tools)
    assert (request.writable_root is None) is request.read_only
    assert "delivers a report" in request.prompt and "the Runner commits them" not in request.prompt
    # What the commands left behind reaches neither the project nor a branch.
    assert git(target, "rev-parse", "HEAD").stdout == before
    assert "a snapshot" not in git(target, "log", "--all", "-p").stdout
    run = runner.store.runs_for_card(card["id"])[0]
    assert run["submission"]["summary"] == "3 項測試沒過"
    if "run_tests" in tools:
        kept = runner.config.runtime_root / "runs" / run["run_id"] / "artifacts" / "coverage.xml"
        assert kept.is_file()


def test_a_report_has_to_be_handed_in(org_repo, card):  # noqa: F811
    runner = _reporting(org_repo, Reporter(summary=None), ["read_repo"])
    runner.store.create_card({**card, "scope": {"paths": []}})
    runner.run_once()
    assert runner.store.get(card["id"])["retry_count"] > 0
    assert "submit_result" in runner.store.history(card["id"])[-1]["reason"]


def test_paths_in_the_card_ask_for_a_commit(org_repo, card):  # noqa: F811
    adapter = Reporter()
    runner = _reporting(org_repo, adapter, ["read_repo", "run_tests"])
    runner.store.create_card({**card, "scope": {"paths": ["source.txt"]}})
    runner.run_once()
    assert "the Runner commits them" in adapter.seen[0].prompt
    assert runner.store.runs_for_card(card["id"])[0]["base_head"]
    assert not runner.store.runs_for_card(card["id"])[0]["read_only"]


def test_every_card_can_be_handed_in_and_shows_the_checks(org_repo, card):  # noqa: F811
    root, _ = org_repo
    runner = _reporting(org_repo, Reporter(), ["read_repo"])
    runner.store.create_card(card)
    run = runner.store.claim(card["id"], lease_seconds=60)
    server = create_server(runner.store, root, "backend-dev", run["run_id"], card["id"])
    assert "submit_result" in server.tools
    assert "submit_result" not in api.role_package(root, "backend-dev")[1]["tools"]["allow"]
    prompt = task_prompt("", card, commands={"test": ["uv", "run", "pytest"], "lint": None})
    assert "- test: `uv run pytest`" in prompt and "lint" not in prompt.split("## Task card")[0]
