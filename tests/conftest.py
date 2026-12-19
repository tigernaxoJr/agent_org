import pytest

from agent_org.board import Board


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
        "scope": {"paths": ["src/billing/**"]},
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
