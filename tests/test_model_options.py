"""Model pickers list what each CLI offers, falling back to the tier catalog."""

import json
import shutil
from pathlib import Path
from typing import ClassVar

from agent_org import api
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
