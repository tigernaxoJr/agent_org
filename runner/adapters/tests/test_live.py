"""Opt-in live provider contracts. Each provider makes at most two model calls."""

import os
import re
from importlib import import_module

import pytest

from agent_org.adapters.base import RunRequest

pytestmark = pytest.mark.skipif(
    os.environ.get("ORG_LIVE_CONTRACT") != "1",
    reason="set ORG_LIVE_CONTRACT=1 to run the live provider contracts",
)


@pytest.mark.parametrize("provider", ["codex", "claude", "agy"])
def test_provider_contract(provider, tmp_path):
    adapter = import_module(f"agent_org.adapters.{provider}").create_adapter()
    # A changed version is exactly when Runner needs to exercise this contract.
    version = adapter.version(cwd=tmp_path)
    assert version is not None and re.search(r"\b\d+\.\d+\.\d+\b", version)
    assert adapter.auth_status(cwd=tmp_path) is True

    model = adapter.manifest["contract_model"]
    request = RunRequest("Remember the word LANTERN. Reply only OK.", tmp_path, 120, model=model)
    initial = adapter.run_headless(request)
    assert initial.exit_code == 0, initial.error
    assert initial.session_id and initial.usage and initial.usage.output_tokens

    other_dir = tmp_path / "resume"
    other_dir.mkdir()
    request = RunRequest("Reply with only the word I asked you to remember.", other_dir, 120, model=model)
    resumed = adapter.resume(request, initial.session_id)
    assert resumed.exit_code == 0, resumed.error
    assert resumed.resumed and resumed.session_id == initial.session_id
    assert resumed.usage and resumed.usage.output_tokens
    assert "LANTERN" in resumed.stdout
