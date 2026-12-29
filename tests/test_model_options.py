"""Model pickers list what each CLI offers, falling back to the tier catalog."""

import json
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from time import sleep
from typing import ClassVar

from agent_org import api
from agent_org.adapters import claude
from agent_org.adapters._manifest import parse_model_list
from agent_org.adapters.base import ModelOption
from agent_org.adapters.fake import FakeAdapter
from agent_org.adapters.registry import PROVIDERS, AdapterRegistry
from agent_org.runner.providers import load_models

ROOT = Path(__file__).resolve().parents[1]
CODEX_SPEC = {
    "format": "json", "items": "models", "hidden": {"visibility": "hide"},
    "fields": {
        "name": "slug", "label": "display_name",
        "efforts": "supported_reasoning_levels[].effort", "default_effort": "default_reasoning_level",
    },
}


def test_parse_codex_json_skips_hidden_and_unsafe_names():
    text = json.dumps({"models": [
        {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2-Sol", "visibility": "list",
         "default_reasoning_level": "medium",
         "supported_reasoning_levels": [{"effort": "low"}, {"effort": "xhigh"}, {"effort": "medium"}]},
        {"slug": "gpt-reserve", "visibility": "hide"},
        {"slug": "bad name; rm", "visibility": "list"},
        {"slug": "gpt-6.1-terra", "visibility": "list", "supported_reasoning_levels": "n/a"},
    ]})
    assert parse_model_list(text, CODEX_SPEC) == (
        ModelOption("gpt-6.2-sol", "GPT-6.2-Sol", ("low", "xhigh", "medium"), "medium"),
        ModelOption("gpt-6.1-terra", None, (), None),
    )
    assert parse_model_list("not json", CODEX_SPEC) == ()


def test_claude_list_reads_only_the_model_fields(monkeypatch):
    models = [
        {"value": "default", "resolvedModel": "claude-opus-5-6", "displayName": "Default"},
        {"value": "opus", "resolvedModel": "claude-opus-5-6", "displayName": "Opus 5.6",
         "supportsEffort": True, "supportedEffortLevels": ["low", "xhigh"]},
        {"value": "claude-haiku-4-5", "resolvedModel": "claude-haiku-4-5", "displayName": "Haiku 4.5"},
    ]
    answer = {"type": "control_response", "response": {"subtype": "success", "response": {
        "account": {"email": "someone@example.test"}, "models": models,
    }}}
    calls = []

    def capture(argv, cwd, env, timeout, *, stdin=None, **_):
        calls.append((argv, json.loads(stdin)))
        return subprocess.CompletedProcess(argv, 0, f'{{"type":"system"}}\n{json.dumps(answer)}\n', "")

    monkeypatch.setattr("agent_org.adapters._process.capture", capture)
    adapter = claude.create_adapter()
    options = adapter.list_models()
    assert options == (
        ModelOption("opus", "Opus 5.6", ("low", "xhigh"), resolved="claude-opus-5-6"),
        ModelOption("claude-haiku-4-5", "Haiku 4.5", resolved="claude-haiku-4-5"),
    )
    [(argv, sent)] = calls
    assert sent["request"] == {"subtype": "initialize"}  # No user message, so no model call.
    assert "--strict-mcp-config" in argv and argv[argv.index("--setting-sources") + 1] == ""

    registry = AdapterRegistry()
    for provider in PROVIDERS:
        registry.register(provider, lambda: FakeAdapter([]))
    registry.register("claude", lambda: adapter)
    listed = api.model_options(ROOT, {"claude": ["claude-opus-5-6", "claude-old"]}, refresh=True, registry=registry)["claude"]
    assert (listed["source"], listed["supports_effort"]) == ("cli", True)
    # The aliases of the tiers follow the list; a run's full name of a listed alias does not repeat it.
    assert [row["model"] for row in listed["models"]] == ["opus", "claude-haiku-4-5", "sonnet", "haiku", "claude-old"]
    assert [row["efforts"] for row in listed["models"][:2]] == [["low", "xhigh"], []]


def test_parse_tab_separated_listing():
    text = "gemini-4-neon-high\tGemini Neon (High)\nclaude-opus-5-5-low\tClaude Opus 5.5 (Low)\n\nnoise line here\n"
    assert parse_model_list(text, {"format": "tsv"}) == (
        ModelOption("gemini-4-neon-high", "Gemini Neon (High)"),
        ModelOption("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
    )


def test_model_options_merge_cli_list_catalog_and_observed(tmp_path):
    root = tmp_path / "org"
    (root / "runner").mkdir(parents=True)
    shutil.copy(ROOT / "runner" / "providers.yaml", root / "runner" / "providers.yaml")
    calls = []

    class Listing(FakeAdapter):
        provider = "codex"
        manifest: ClassVar = {"capabilities": {"effort": {"args": ["{effort}"]}}}

        def list_models(self):
            calls.append(1)
            return (ModelOption("gpt-6.3-astra", "GPT-6.3-Astra", ("low", "max"), "low"),)

    registry = AdapterRegistry()
    for provider in PROVIDERS:
        registry.register(provider, lambda: FakeAdapter([]))
    registry.register("codex", lambda: Listing([]))
    options = api.model_options(
        root, {"claude": ["claude-opus-5-5"]}, refresh=True, registry=registry,
    )
    codex = options["codex"]
    assert (codex["source"], codex["supports_effort"]) == ("cli", True)
    assert codex["models"][0] == {
        "model": "gpt-6.3-astra", "label": "GPT-6.3-Astra", "efforts": ["low", "max"], "default_effort": "low",
    }
    catalog = load_models(root / "runner" / "providers.yaml")
    assert {row["model"] for row in codex["models"][1:]} == {m.name for m in catalog["codex"].values()}
    assert all(row["efforts"] == ["low", "medium", "high"] for row in codex["models"][1:])
    claude = options["claude"]
    assert (claude["source"], claude["supports_effort"]) == ("catalog", False)
    assert [row["model"] for row in claude["models"]] == ["opus", "sonnet", "haiku", "claude-opus-5-5"]
    assert all(row["efforts"] == [] for row in claude["models"])
    api.model_options(root, {}, registry=registry)
    assert len(calls) == 1  # the listing is cached between dialog openings


def test_a_cli_without_a_model_list_is_not_asked_every_time(monkeypatch):
    monkeypatch.setattr(api, "_model_cache", {})
    calls = []

    class Failing(FakeAdapter):
        def list_models(self):
            calls.append(1)
            sleep(0.05)
            return ()

    registry = AdapterRegistry()
    registry.register("codex", lambda: Failing([]))
    with ThreadPoolExecutor(max_workers=4) as pool:
        for refresh in (False, True):
            calls.clear()
            list(pool.map(partial(api._listed_models, registry, "codex"), [refresh] * 4))
            assert len(calls) == 1


def test_a_refresh_asks_again_even_when_the_clock_has_not_moved(monkeypatch):
    monkeypatch.setattr(api, "_model_cache", {})
    monkeypatch.setattr(api, "time", lambda: 1000.0)
    calls = []

    class Failing(FakeAdapter):
        def list_models(self):
            calls.append(1)
            return ()

    registry = AdapterRegistry()
    registry.register("codex", lambda: Failing([]))
    api._listed_models(registry, "codex", False)
    api._listed_models(registry, "codex", True)
    assert len(calls) == 2
