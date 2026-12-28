import os

import pytest

from agent_org.adapters.registry import PROVIDERS
from agent_org.board import Board


@pytest.fixture(scope="session", autouse=True)
def no_installed_cli(tmp_path_factory):
    """Hide the CLIs of this computer, because a test must never act with a person's account."""
    folder = tmp_path_factory.mktemp("clis")
    for name in PROVIDERS:
        if os.name == "nt":
            (folder / f"{name}.cmd").write_text("@exit /b 127\n", encoding="utf-8")
        else:
            (folder / name).write_text("#!/bin/sh\nexit 127\n", encoding="utf-8")
            (folder / name).chmod(0o755)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PATH", os.pathsep.join((str(folder), os.environ["PATH"])))
        yield


@pytest.fixture
def card():
    return {
        "id": "T-0123",
        "title": "Support payment retries",
        "description": "Make retries idempotent.",
        "acceptance": ["A retry cannot debit the account twice."],
        "kind": "task",
        "project": "billing-service",
        "role_id": "backend-dev",
        "scope": {"paths": ["source.txt"]},
        "labels": ["billing", "retry"],
        "context": {"related_cards": [], "lessons": []},
    }


@pytest.fixture
def lesson(card):
    return {
        "summary": "Use an idempotency key on payment retries.",
        "applies_to": {"paths": card["scope"]["paths"], "labels": card["labels"]},
        "source_card": card["id"],
    }


@pytest.fixture
def board(tmp_path, card):
    board = Board(tmp_path / "board.db")
    board.create_card(card)
    return board
