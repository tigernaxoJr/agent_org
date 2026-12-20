"""The org command line entry point."""

import argparse
import getpass
import json
import logging
import re
import sqlite3
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from jsonschema import ValidationError
from yaml import YAMLError

from agent_org import api
from agent_org.adapters.base import Capability
from agent_org.adapters.registry import PROVIDERS, default_registry
from agent_org.api.http import server
from agent_org.board import Board
from agent_org.config import load_config
from agent_org.index import Filters, KnowledgeIndex
from agent_org.mcp_server import create_server, mcp_command
from agent_org.runner.dispatch import Runner
from agent_org.runner.outbox import archive, ingest
from agent_org.runner.prompt import fixed_prefix, load_skills
from agent_org.runner.providers import ProviderRouter, login, profile_directory
from agent_org.ui import server as ui_server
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
        ("review", "enable or disable independent review"),
        ("stop", "stop dispatching new cards"),
        ("resume-dispatch", "allow new dispatches"),
        ("chat", "start an interactive orchestrator"),
        ("login", "authenticate a provider profile using its CLI"),
        ("api", "serve read-only JSON on localhost"),
        ("ui", "serve the web status UI on localhost"),
        ("index", "rebuild or search the knowledge index"),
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
        elif command == "review":
            sub.add_argument("setting", choices=("on", "off"))
        elif command == "chat":
            sub.add_argument("--provider", required=True, choices=PROVIDERS)
            sub.add_argument("--profile", default="default")
        elif command == "login":
            sub.add_argument("provider", choices=PROVIDERS)
            sub.add_argument("--profile", default="default")
        elif command == "api":
            sub.add_argument("--port", type=int, default=8765)
        elif command == "ui":
            sub.add_argument("--port", type=int, default=8766)
        elif command == "index":
            index_commands = sub.add_subparsers(dest="index_command", required=True)
            rebuild = index_commands.add_parser(
                "rebuild", help="rebuild from the board"
            )
            search = index_commands.add_parser(
                "search", help="search indexed documents"
            )
            for index_command in (rebuild, search):
                index_command.add_argument(
                    "--root", type=Path, default=argparse.SUPPRESS
                )
                index_command.add_argument(
                    "--config", type=Path, default=argparse.SUPPRESS
                )
            search.add_argument("query")
            search.add_argument("--project")
            search.add_argument("--kind", choices=("card", "lesson"))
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
        if args.command == "login":
            ok = login(
                config.runtime_root, default_registry(), args.provider, args.profile
            )
            print(
                f"{args.provider}/{args.profile} auth={'ok' if ok else 'unconfirmed'}"
            )
            return 0 if ok else 1
        store = Board.from_config(config)
        if args.command == "mcp":
            return _serve(store, root, args.role, args.card, args.run_id)
        if args.command == "index":
            index = KnowledgeIndex(config.runtime_root)
            if args.index_command == "rebuild":
                print(f"Rebuilt knowledge index (index_version={index.rebuild(store)})")
            else:
                version, hits = index.search(
                    args.query, Filters(project=args.project), kind=args.kind
                )
                print(
                    json.dumps(
                        {"index_version": version, "results": hits}, ensure_ascii=False
                    )
                )
            return 0
        if args.command == "runner":
            logging.basicConfig(level=logging.INFO)
            runner = Runner(root, config_path, config, default_registry())
            runner.run_once() if args.once else runner.run()
        elif args.command == "status":
            _status(store, root)
        elif args.command == "review":
            store.set_review_enabled(args.setting == "on")
            print(f"Independent review: {args.setting}")
        elif args.command in ("stop", "resume-dispatch"):
            stopped = args.command == "stop"
            store.set_stopped(stopped)
            print("Dispatch stopped." if stopped else "Dispatch resumed.")
        elif args.command == "chat":
            return _chat(store, root, config_path, args.provider, args.profile)
        elif args.command in ("api", "ui"):
            if not 0 <= args.port <= 65535:
                raise ValueError("port must be between 0 and 65535")
            http_server = (
                ui_server(store, root, args.port, config_path=config_path)
                if args.command == "ui"
                else server(store, root, args.port)
            )
            with http_server as http:
                print(f"http://127.0.0.1:{http.server_port}", flush=True)
                http.serve_forever()
    except KeyboardInterrupt:
        return 130
    except (
        OSError,
        TypeError,
        ValueError,
        RuntimeError,
        sqlite3.Error,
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


def _status(store: Board, root: Path) -> None:
    summary = api.board(store)
    print("Dispatch stopped" if summary["stopped"] else "Dispatch enabled")
    print(
        "Independent review: on"
        if summary["review_enabled"]
        else "Independent review: off"
    )
    for state, count in summary["counts"].items():
        print(f"{state}: {count}")
    waiting = sum(card["waiting_capacity"] for card in summary["cards"]["queued"])
    if waiting:
        print(f"waiting_capacity: {waiting}")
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
    print(f"Capacity: {api.capacity_summary(store.path.parent, root=root)}")
    for adapter in api.providers(store.path.parent)["adapters"]:
        if adapter["state"] != "ok":
            print(
                f"{adapter['provider']} {adapter['capability']}={adapter['state']}"
                f" (CLI {adapter['cli_version'] or 'unknown'}, manifest {adapter['verified_with'] or 'unknown'})"
            )


def _chat(
    store: Board, root: Path, config_path: Path, provider: str, profile: str
) -> int:
    registry = default_registry()
    adapter = registry.get(provider)
    if adapter is None:
        raise ValueError(f"Adapter unavailable for interactive use: {provider}")
    caps = adapter.capabilities
    if adapter.provider == provider:
        router = ProviderRouter(root, load_config(config_path), registry, store=store)
        router.refresh()
        version, caps = router.enabled.get(provider, (None, frozenset()))
        if version is None or (
            Capability.MCP_STDIO in adapter.capabilities
            and Capability.MCP_STDIO not in caps
        ):
            raise ValueError(f"Adapter version or MCP unavailable: {provider}")
    directory = profile_directory(store.path.parent, provider, profile)
    if directory is not None and (
        Capability.CONFIG_DIR not in caps or not directory.is_dir()
    ):
        raise ValueError(f"Run org login for {provider}/{profile} first")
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
        use_mcp = Capability.MCP_STDIO in caps
        command = mcp_command(root, config_path, role_id, run_id) if use_mcp else ()
        run_directory = runs / run_id
        if not use_mcp:
            archive(workdir, run_directory / "previous-outbox")
        result = adapter.launch_interactive(
            workdir, instructions, command, config_dir=directory, tools=role["tools"]
        )
        if not use_mcp and result == 0:
            ingest(store, workdir, run_directory, role, run_id)
        exit_code = result
        return exit_code
    finally:
        store.finish_interactive(run_id, exit_code)
