"""The org command line entry point."""

import argparse
import getpass
import logging
import re
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from jsonschema import ValidationError
from yaml import YAMLError

from agent_org import api
from agent_org.adapters.registry import PROVIDERS, default_registry
from agent_org.board import Board
from agent_org.config import load_config
from agent_org.mcp_server import create_server, mcp_command
from agent_org.runner.dispatch import ISOLATION, Runner
from agent_org.runner.prompt import fixed_prefix, load_skills
from agent_org.validation import validate_files


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="org")
    commands = parser.add_subparsers(dest="command", required=True)
    validate = commands.add_parser(
        "validate", help="validate roles, registry and task cards"
    )
    validate.add_argument(
        "--root", type=Path, default=Path.cwd(), help="org repo directory"
    )
    validate.add_argument("cards", type=Path, nargs="*", help="task card JSON files")
    for command, help_text in (
        ("mcp", "serve role-scoped board tools over stdio"),
        ("runner", "dispatch and verify queued cards"),
        ("status", "show board counts and active runs"),
        ("stop", "stop dispatching new cards"),
        ("resume-dispatch", "allow new dispatches"),
        ("chat", "start an interactive orchestrator"),
    ):
        sub = commands.add_parser(command, help=help_text)
        sub.add_argument(
            "--root", type=Path, default=Path.cwd(), help="org repo directory"
        )
        sub.add_argument("--config", type=Path, help="Runner configuration file")
        if command == "mcp":
            sub.add_argument("--role", required=True)
            sub.add_argument("--card")
            sub.add_argument("--run-id", help=argparse.SUPPRESS)
        elif command == "runner":
            sub.add_argument("--once", action="store_true")
        elif command == "chat":
            sub.add_argument("--provider", required=True, choices=PROVIDERS)
    args = parser.parse_args(argv)
    if args.command == "validate":
        errors = validate_files(args.root, args.cards)
        if errors:
            print("\n".join(errors), file=sys.stderr)
            return 1
        print("Validation passed.")
        return 0

    root = args.root.resolve()
    config_path = args.config or root / "runner" / "config.yaml"
    try:
        config = load_config(config_path)
        store = Board.from_config(config)
        if args.command == "mcp":
            return _serve(store, root, args.role, args.card, args.run_id)
        if args.command == "runner":
            logging.basicConfig(level=logging.INFO)
            runner = Runner(root, config_path, config, default_registry())
            runner.run_once() if args.once else runner.run()
        elif args.command == "status":
            _status(store)
        elif args.command in ("stop", "resume-dispatch"):
            stopped = args.command == "stop"
            store.set_stopped(stopped)
            print("Dispatch stopped." if stopped else "Dispatch resumed.")
        elif args.command == "chat":
            return _chat(store, root, config_path, args.provider)
    except KeyboardInterrupt:
        return 130
    except (
        OSError,
        TypeError,
        ValueError,
        RuntimeError,
        ValidationError,
        YAMLError,
    ) as error:
        print(f"org {args.command}: {error}", file=sys.stderr)
        return 1
    return 0


def _serve(
    store: Board, root: Path, role_id: str, card_id: str | None, run_id: str | None
) -> int:
    own_run = run_id is None and card_id is None
    if own_run:
        api.role_package(root, role_id)
        run_id = store.start_interactive(role_id, "mcp")
    elif run_id is None and card_id is not None:
        card = api.get_card(store, card_id)
        if card is not None:
            run_id = card["run_id"]
    if run_id is None:
        raise ValueError("Card has no active run")
    exit_code = 1
    try:
        create_server(store, root, role_id, run_id, card_id).run(transport="stdio")
        exit_code = 0
        return exit_code
    finally:
        if own_run:
            store.finish_interactive(run_id, exit_code)


def _status(store: Board) -> None:
    summary = api.board(store)
    print("Dispatch stopped" if summary["stopped"] else "Dispatch enabled")
    for state, count in summary["counts"].items():
        print(f"{state}: {count}")
    holds = Counter(
        card["dispatch_hold"]
        for card in summary["cards"]["queued"]
        if card["dispatch_hold"]
    )
    for reason, count in sorted(holds.items()):
        print(f"{reason}: {count}")
    for run in summary["active_runs"]:
        provider = run["provider"] or "unknown"
        model = run["model"] or "unknown"
        print(
            f"{run['card_id']} {run['role_id']} {provider}/{model} {run['elapsed_seconds']:.0f}s"
        )


def _chat(store: Board, root: Path, config_path: Path, provider: str) -> int:
    registry = default_registry()
    adapter = registry.get(provider)
    if adapter is None or not ISOLATION <= adapter.capabilities:
        raise ValueError(
            f"Adapter unavailable for isolated interactive use: {provider}"
        )
    role_id = "orchestrator"
    role_dir, role = api.role_package(root, role_id)
    if provider not in role["routing"]["allowed_cli"]:
        raise ValueError(f"Provider is not allowed for {role_id}: {provider}")
    skills = load_skills(root, role)
    instructions = fixed_prefix(root, role_dir, skills)
    username = re.sub(r"[^a-zA-Z0-9_-]", "_", getpass.getuser())
    runs = store.path.parent / "runs"
    workdir = runs / f"human-{username}"
    if (
        runs.is_symlink()
        or workdir.is_symlink()
        or not workdir.resolve().is_relative_to(runs)
    ):
        raise ValueError("Interactive workdir is outside the runtime runs directory")
    workdir.mkdir(parents=True, exist_ok=True)
    run_id = store.start_interactive(role_id, provider)
    exit_code = 1
    try:
        for skill in skills.values():
            if skill.preload:
                store.record_skill(role_id, run_id, skill.log_entry(), card_id=None)
        exit_code = adapter.launch_interactive(
            workdir, instructions, mcp_command(root, config_path, role_id, run_id)
        )
        return exit_code
    finally:
        store.finish_interactive(run_id, exit_code)
