"""People start these scripts by hand, so only this shows that a change of the program broke them."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from agent_org import board, state
from agent_org.board import Board
from agent_org.config import load_config
from agent_org.validation import validate_files

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def script(name):
    spec = spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_demo_scripts_fill_a_board(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_org.config._temp_roots", set)
    for module in (board, state):  # demo_seed replaces the clock of both; this puts it back.
        monkeypatch.setattr(module, "time", module.time)
    root = script("demo_seed").seed(tmp_path / "seed")
    assert validate_files(root, []) == []
    store = Board.from_config(load_config(root / "runner" / "config.yaml"))
    assert store.card_counts()["done"] and store.active_runs()

    chat = script("demo_chat")
    root, store = chat.seed(tmp_path / "chat", "chat")
    assert store.card_counts()["queued"] == len(chat.HISTORY)
