import json

import pytest

from agent_org.adapters.base import Adapter, Capability, RunError, RunRequest, Usage
from agent_org.adapters.fake import FakeAdapter


def test_fake_replays_recorded_output_in_order(tmp_path):
    path = tmp_path / "recording.json"
    path.write_text(
        json.dumps(
            [
                {
                    "exit_code": 0,
                    "stdout": "completed\n",
                    "usage": {
                        "cached_input_tokens": 0,
                        "uncached_input_tokens": 14,
                        "output_tokens": 3,
                    },
                },
                {"exit_code": 1, "stderr": "quota exceeded\n", "error": "quota"},
            ]
        ),
        encoding="utf-8",
    )
    fake = FakeAdapter.from_json(path)
    adapter: Adapter = fake
    request = RunRequest(prompt="Do the task", cwd=tmp_path, timeout_seconds=60)
    assert Capability.RUN_HEADLESS in adapter.capabilities
    assert Capability.ERROR_SIGNATURES in adapter.capabilities
    result = adapter.run_headless(request)
    assert result.exit_code == 0
    assert result.stdout == "completed\n"
    assert result.usage == Usage(
        cached_input_tokens=0, uncached_input_tokens=14, output_tokens=3
    )
    assert result.error is None
    error = adapter.run_headless(request)
    assert error.exit_code == 1
    assert error.stderr == "quota exceeded\n"
    assert error.error == RunError.QUOTA
    assert error.usage is None
    with pytest.raises(RuntimeError, match="no recordings"):
        adapter.run_headless(request)
    assert fake.requests == (request, request)
