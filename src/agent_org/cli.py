"""The org command line entry point."""

import argparse
import errno
import json
import logging
import os
import signal
import sqlite3
import sys
import webbrowser
from collections import Counter
from collections.abc import Callable, Sequence
from contextlib import ExitStack, closing
from datetime import datetime
from functools import partial
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from threading import Event, Thread, current_thread, main_thread
from time import monotonic, sleep

from jsonschema import ValidationError
from yaml import YAMLError

from agent_org import api, cortex
from agent_org.adapters.registry import PROVIDERS, AdapterRegistry, default_registry
from agent_org.api.actions import RuntimeControl
from agent_org.api.http import server
from agent_org.api.tokens import issue_token
from agent_org.board import Board
from agent_org.config import RunnerConfig, load_config
from agent_org.dev import RELOAD, supervise
from agent_org.index import Filters, KnowledgeIndex
from agent_org.mcp_server import create_server
from agent_org.roles_admin import append_audit
from agent_org.runner.chat import Chat, ChatRefused
from agent_org.runner.dispatch import Runner
from agent_org.runner.providers import login
from agent_org.runtime_admin import (
    RuntimeBusy,
    RuntimeRefused,
    failure_text,
    prepare_runtime,
    runtime_lock,
)
from agent_org.ui import UiServer
from agent_org.ui import server as ui_server
from agent_org.ui.auth import load_dotenv
from agent_org.validation import validate_files

LOG = logging.getLogger(__name__)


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
        ("cortex", "connect a role to Cortex MCP"),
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
        ("token", "manage access tokens for outside agents"),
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
            sub.add_argument("--data-dir", type=Path, help=argparse.SUPPRESS)
            sub.add_argument("--workspace-dir", type=Path, help=argparse.SUPPRESS)
        elif command == "cortex":
            sub.add_argument("action", choices=("connect", "list", "disconnect"))
            sub.add_argument("--role", required=True)
            sub.add_argument("--url")
            sub.add_argument("--tool", action="append", default=[])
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
            sub.add_argument("--host", default="127.0.0.1")
            sub.add_argument("--port", type=int, default=8765)
        elif command in ("ui", "start"):
            sub.add_argument("--host", default="127.0.0.1")
            sub.add_argument("--port", type=int, default=8766)
            if command == "start":
                sub.add_argument("--no-browser", action="store_true")
                sub.add_argument(
                    "--dev", action="store_true",
                    help="restart when the source changes and refresh open pages",
                )
                sub.add_argument("--reload", action="store_true", help=argparse.SUPPRESS)
        elif command == "token":
            sub.add_argument("action", choices=("create", "list", "revoke"))
            sub.add_argument("name", nargs="?", help="for example claude-code")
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
    if args.command == "start" and args.dev:
        return supervise((sys.argv[1:] if argv is None else argv)[1:])
    if args.command == "validate":
        errors = validate_files(args.root, args.cards)
        if errors:
            print("\n".join(errors), file=sys.stderr)
            return 1
        print("Validation passed.")
        return 0

    root = args.root.resolve()
    if args.command == "mcp":
        for name, directory in (("ORG_DATA_DIR", args.data_dir), ("ORG_WORKSPACE_DIR", args.workspace_dir)):
            if directory is not None:
                os.environ[name] = str(directory)
    load_dotenv(root / ".env")
    config_path = args.config or root / "runner" / "config.yaml"
    guards = ExitStack()
    try:
        config = load_config(config_path)
        if args.command in ("start", "ui"):
            if not 0 <= args.port <= 65535:
                raise ValueError("port must be between 0 and 65535")
            dispatch = args.command == "start"
            return _serve_ui(
                root, config_path, config, args.port,
                host=args.host, dispatch=dispatch, open_browser=dispatch and not args.no_browser,
                reload=dispatch and args.reload,
            )
        guards.enter_context(runtime_lock(config.runtime_root))
        if config.runtime_root != load_config(config_path).runtime_root:
            raise RuntimeBusy("設定檔裡的 runtime 剛剛換了，請再執行一次。")
        if args.command == "login":
            ok = login(
                config.runtime_root, default_registry(), args.provider, args.profile
            )
            print(
                f"{args.provider}/{args.profile} auth={'ok' if ok else 'unconfirmed'}"
            )
            return 0 if ok else 1
        store = Board.from_config(config)
        if args.command == "cortex":
            if args.action == "connect":
                api.role_package(root, args.role, config_path=config_path)
            cortex.configure(store, args.role, args.action, args.url, args.tool)
            return 0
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
        elif args.command == "token":
            return _token(store, args.action, args.name)
        elif args.command == "chat":
            return _chat(store, root, config_path, args.provider, args.profile)
        elif args.command == "api":
            if not 0 <= args.port <= 65535:
                raise ValueError("port must be between 0 and 65535")
            with server(store, root, args.port, host=args.host, config_path=config_path) as http:
                print(f"http://{args.host}:{http.server_port}", flush=True)
                http.serve_forever()
    except KeyboardInterrupt:
        return 130
    except _AlreadyRunning as error:
        print(error, file=sys.stderr)
        if args.command != "start" or args.no_browser or args.reload:
            return 1
        webbrowser.open(f"http://127.0.0.1:{args.port}")
        return 0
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
    finally:
        guards.close()
    return 0


def _serve(
    store: Board, root: Path, role_id: str, card_id: str | None, run_id: str | None,
    config_path: Path | None = None,
) -> int:
    own_run = run_id is None and card_id is None
    if own_run:
        api.role_package(root, role_id, config_path=config_path)
        run_id = store.start_interactive(role_id, "mcp")
    elif run_id is None and card_id is not None:
        card = api.get_card(store, card_id)
        if card is not None:
            run_id = card["run_id"]
    if run_id is None:
        raise ValueError("Card has no active run")
    exit_code = 1
    try:
        create_server(store, root, role_id, run_id, card_id, config_path).serve()
        exit_code = 0
        return exit_code
    finally:
        if own_run:
            store.finish_interactive(run_id, exit_code)


def _token(store: Board, action: str, name: str | None) -> int:
    if action == "list":
        for row in store.api_tokens():
            used = row["last_used_at"]
            when = datetime.fromtimestamp(used).isoformat(" ", "minutes") if used else "never"
            print(f"{row['name']}  last used: {when}")
        return 0
    if name is None:
        raise ValueError("a token name is required")
    if action == "create":
        token = issue_token(store, name)
        append_audit(store.path.parent, "human-cli", "token_create", f"token:{name}")
        # Only the token goes to stdout, so a script can capture it.
        print("Shown once. Send it as: Authorization: Bearer <token>", file=sys.stderr)
        print(token)
        return 0
    if not store.revoke_api_token(name):
        raise ValueError(f"no token named {name}")
    append_audit(store.path.parent, "human-cli", "token_revoke", f"token:{name}")
    print(f"Revoked {name}.")
    return 0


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


def _run_dispatch(runner: Runner, shutdown: Event, errors: list[Exception]) -> None:
    try:
        runner.run(shutdown)
    except Exception as error:  # noqa: BLE001 - re-raise in the main thread
        errors.append(error)


class _AlreadyRunning(RuntimeError):
    """Another Agent Org answers on the requested port."""


def _agent_org_answers(port: int) -> bool:
    try:
        with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as connection:
            connection.request("GET", "/")
            return connection.getresponse().getheader("X-Org-Generation") is not None
    except (OSError, HTTPException):
        return False


def _bind_ui(open_server: Callable[[], UiServer], port: int, *, retry: bool) -> UiServer:
    in_use = {errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", None), getattr(errno, "WSAEACCES", None)}
    deadline = monotonic() + 5
    while True:
        try:
            return open_server()
        except OSError as error:
            if error.errno not in in_use and getattr(error, "winerror", None) not in in_use:
                raise
            # A restart can find its own previous connections still closing.
            if retry and monotonic() < deadline:
                sleep(0.2)
                continue
            if _agent_org_answers(port):
                raise _AlreadyRunning(
                    f"Agent Org 已經在執行：http://127.0.0.1:{port} 。要同時開另一份，請用 --port 換一個埠。"
                ) from error
            raise RuntimeError(
                f"埠 {port} 已被其他程式占用。請關掉它，或用 --port 換一個埠。"
            ) from error


def _drain(
    store: Board, runner: Runner | None, runner_thread: Thread | None, http: UiServer, *, pressed: bool,
) -> bool:
    """Let running cards and the chat turn finish. Ctrl+C a second time interrupts them.

    Polls instead of joining, because Windows delivers Ctrl+C only between waits.
    Returns whether the user pressed Ctrl+C.
    """
    presses = int(pressed)
    notice_at: float | None = monotonic() + 1
    while True:
        try:
            # No chat turn can start after this, so an empty list below stays empty.
            http.actions.close()
            if not http.chat.live and (runner_thread is None or not runner_thread.is_alive()):
                return presses > 0
            # Without running work this only waits for a status check to end.
            if notice_at is not None and monotonic() >= notice_at and (http.chat.live or store.active_runs()):
                notice_at = None
                print("正在等進行中的工作收尾，完成後就會關閉。再按一次 Ctrl+C 會立即中斷它們。", flush=True)
            sleep(0.1)
        except KeyboardInterrupt:
            presses += 1
            if presses == 2:
                print("正在中斷進行中的工作，下次啟動會重新執行。", flush=True)
                if runner is not None:
                    runner.interrupt()
                http.chat.interrupt()


def _ui_session(
    root: Path, config_path: Path, config: RunnerConfig, store: Board,
    registry: AdapterRegistry, runtime: RuntimeControl, port: int,
    *, host: str = "127.0.0.1", dispatch: bool, first: bool, open_browser: bool,
    reload: Event | None,
) -> int:
    shutdown = Event()
    closed = Event()
    errors: list[Exception] = []
    runner = runner_thread = None
    if dispatch:
        runner = Runner(root, config_path, config, registry)
        runner_thread = Thread(target=_run_dispatch, args=(runner, shutdown, errors), name="org-runner")
    with _bind_ui(
        lambda: ui_server(
            store, root, port, host=host, config_path=config_path, registry=registry,
            runtime=runtime, closing=closed, dev=reload is not None,
        ),
        port, retry=not first or reload is not None,
    ) as http:
        port = http.server_port
        ui_thread = Thread(target=http.serve_forever, name="org-ui")
        ui_thread.start()
        if runner_thread is not None:
            runner_thread.start()
        pressed = False
        try:
            if first:
                address = f"http://127.0.0.1:{port}"
                print(address, flush=True)
                if open_browser:
                    webbrowser.open(address)
            while (
                runtime.pending is None
                and not (reload is not None and reload.is_set())
                and ui_thread.is_alive()
                and (runner_thread is None or runner_thread.is_alive())
            ):
                ui_thread.join(0.25)
        except KeyboardInterrupt:
            pressed = True
        finally:
            # The page stays up while running work finishes; only new cards stop.
            shutdown.set()
            pressed = _drain(store, runner, runner_thread, http, pressed=pressed)
            closed.set()
            http.shutdown()
            ui_thread.join()
    if errors:
        raise errors[0]
    if pressed:
        raise KeyboardInterrupt
    return port


def _wait_for_supervisor(reload: Event) -> None:
    # Not sys.stdin: a thread blocked in its buffered read makes Python abort at exit.
    try:
        os.read(0, 1)
    except OSError:
        pass
    reload.set()


def _serve_ui(
    root: Path, config_path: Path, config: RunnerConfig, port: int,
    *, host: str = "127.0.0.1", dispatch: bool, open_browser: bool, reload: bool = False,
) -> int:
    logging.basicConfig(level=logging.INFO)
    registry = default_registry()
    runtime = RuntimeControl()
    restart = Event() if reload else None
    if restart is not None:
        Thread(target=_wait_for_supervisor, args=(restart,), daemon=True).start()
    previous_term = None
    if current_thread() is main_thread():
        def _on_sigterm(_signum: int, _frame: object) -> None:
            raise KeyboardInterrupt

        previous_term = signal.signal(signal.SIGTERM, _on_sigterm)
    first = True
    try:
        while True:
            with runtime_lock(config.runtime_root):
                if config.runtime_root != load_config(config_path).runtime_root:
                    raise RuntimeBusy("設定檔裡的 runtime 剛剛換了，請重新啟動 Agent Org。")
                store = Board.from_config(config)
                if runtime.result and runtime.result["ok"]:
                    append_audit(store.path.parent, "human-ui", f"runtime_{runtime.result['action']}", "runner:runtime")
                port = _ui_session(
                    root, config_path, config, store, registry, runtime, port,
                    host=host, dispatch=dispatch, first=first, open_browser=open_browser, reload=restart,
                )
                review = store.review_enabled()
                store.close()
                first = False
            if runtime.pending is None:
                return RELOAD if restart is not None and restart.is_set() else 0

            identifier, operation = runtime.pending
            runtime.pending = None
            # A runtime that already exists keeps its own review setting.
            carried = None if operation.action == "switch" else review
            failure = None
            try:
                destination = operation.target()
                operation.apply(prepare=partial(prepare_runtime, review=carried))
                if operation.action == "delete" and destination == runtime.previous:
                    runtime.previous = None
            except RuntimeRefused as error:
                LOG.warning("Runtime operation refused: %s", error, exc_info=error.__cause__)
                failure = failure_text(error)
            except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error, YAMLError) as error:
                LOG.exception("Runtime operation failed")
                failure = failure_text(error)
            config = load_config(config_path)
            if config.runtime_root != operation.current and (failure or operation.action != "delete"):
                runtime.previous = operation.current
            runtime.result = {"id": identifier, "ok": failure is None, "action": operation.action}
            if failure:
                runtime.result["error"] = failure
    finally:
        if previous_term is not None:
            signal.signal(signal.SIGTERM, previous_term)


def _chat(
    store: Board, root: Path, config_path: Path, provider: str | None, profile: str | None,
) -> int:
    chat = Chat(store, root, config_path, default_registry())
    failed = False
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            turn = chat.submit(line.rstrip("\r\n"), provider, profile=profile)
        except ChatRefused as error:
            print(error, file=sys.stderr)
            failed = True
            continue
        try:
            for event, data in chat.events(turn):
                if event == "delta":
                    print(data["text"], end="", flush=True)
                elif event == "error":
                    print(data["message"], file=sys.stderr)
                    failed = True
            print()
        except KeyboardInterrupt:
            store.stop_chat(chat.lane)
            for _ in chat.events(turn):
                pass
            raise
    return int(failed)
