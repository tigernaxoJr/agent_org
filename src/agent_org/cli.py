"""The org command line entry point."""

import argparse
import errno
import json
import logging
import sqlite3
import sys
import webbrowser
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from threading import Event, Thread

from jsonschema import ValidationError
from yaml import YAMLError

from agent_org import api
from agent_org.adapters.registry import PROVIDERS, default_registry
from agent_org.api.http import server
from agent_org.board import Board
from agent_org.config import RunnerConfig, load_config
from agent_org.index import Filters, KnowledgeIndex
from agent_org.mcp_server import create_server
from agent_org.runner.chat import Chat
from agent_org.runner.dispatch import Runner
from agent_org.runner.providers import login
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
        ("start", "start the Runner and open the local web UI"),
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
            sub.add_argument("--provider", choices=PROVIDERS)
            sub.add_argument("--profile")
        elif command == "login":
            sub.add_argument("provider", choices=PROVIDERS)
            sub.add_argument("--profile", default="default")
        elif command == "api":
            sub.add_argument("--port", type=int, default=8765)
        elif command in ("ui", "start"):
            sub.add_argument("--port", type=int, default=8766)
            if command == "start":
                sub.add_argument("--no-browser", action="store_true")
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
            return _serve(store, root, args.role, args.card, args.run_id, config_path)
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
        elif args.command == "start":
            if not 0 <= args.port <= 65535:
                raise ValueError("port must be between 0 and 65535")
            _start(root, config_path, config, store, args.port, args.no_browser)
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
    store: Board, root: Path, role_id: str, card_id: str | None, run_id: str | None,
    config_path: Path | None = None,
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
        create_server(store, root, role_id, run_id, card_id, config_path).run(transport="stdio")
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


def _start(
    root: Path, config_path: Path, config: RunnerConfig, store: Board,
    port: int, no_browser: bool,
) -> None:
    logging.basicConfig(level=logging.INFO)
    registry = default_registry()
    runner = Runner(root, config_path, config, registry)
    shutdown = Event()
    errors: list[Exception] = []

    def dispatch() -> None:
        try:
            runner.run(shutdown)
        except Exception as error:  # noqa: BLE001 - re-raise in the main thread
            errors.append(error)

    try:
        http_server = ui_server(store, root, port, config_path=config_path, registry=registry)
    except OSError as error:
        in_use = {errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", None), getattr(errno, "WSAEACCES", None)}
        if error.errno in in_use or getattr(error, "winerror", None) in in_use:
            raise RuntimeError(
                f"埠 {port} 已被占用。Agent Org 可能已經在執行，請直接開啟 "
                f"http://127.0.0.1:{port} ；或關掉另一個視窗，或用 --port 換一個埠。"
            ) from error
        raise
    with http_server as http:
        dispatch_thread = Thread(target=dispatch, name="org-runner")
        ui_thread = Thread(target=http.serve_forever, name="org-ui")
        ui_thread.start()
        dispatch_thread.start()
        try:
            address = f"http://127.0.0.1:{http.server_port}"
            print(address, flush=True)
            if not no_browser:
                webbrowser.open(address)
            while dispatch_thread.is_alive() and ui_thread.is_alive():
                dispatch_thread.join(0.25)
        except KeyboardInterrupt:
            shutdown.set()
            store.set_stopped()
            raise
        finally:
            shutdown.set()
            dispatch_thread.join()
            http.shutdown()
            ui_thread.join()
    if errors:
        raise errors[0]


def _chat(
    store: Board, root: Path, config_path: Path, provider: str | None, profile: str | None,
) -> int:
    chat = Chat(store, root, config_path, default_registry())
    for line in sys.stdin:
        if not line.strip():
            continue
        turn = chat.submit(line.rstrip("\r\n"), provider, profile=profile)
        try:
            for event, data in chat.events(turn):
                if event == "delta":
                    print(data["text"], end="", flush=True)
                elif event == "error":
                    print(data["message"], file=sys.stderr)
                    return 1
            print()
        except KeyboardInterrupt:
            store.stop_chat(chat.lane)
            raise
    return 0
