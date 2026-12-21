"""Human turns share the Runner's headless session and accounting path."""

import getpass
import json
import re
from collections.abc import Iterator
from contextlib import AbstractContextManager, ExitStack
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from threading import Condition, Thread
from time import time
from typing import Any

from agent_org import api
from agent_org.adapters.base import Capability, RunRequest, RunResult
from agent_org.adapters.registry import PROVIDERS, AdapterRegistry
from agent_org.board import Board, RunLog
from agent_org.config import load_config, load_projects, projects_file
from agent_org.mcp_server import mcp_command
from agent_org.runner.dispatch import headless_log
from agent_org.runner.outbox import archive, ingest
from agent_org.runner.prompt import fixed_prefix, load_skills
from agent_org.runner.providers import ProviderRouter
from agent_org.runner.sessions import execute_session
from agent_org.runner.worktree import card_lock
from agent_org.state import Session

_ROLE = "orchestrator"
_ERROR = "The conversation turn could not be completed."
_ROUTE_FIELDS = ("provider", "profile", "model", "effort")


def _route_details(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row[key] for key in _ROUTE_FIELDS}


class ChatBusy(ValueError):
    pass


class _Stream:
    def __init__(self) -> None:
        self.ready = Condition()
        self.parts: list[str] = []

    def add(self, text: str) -> None:
        with self.ready:
            self.parts.append(text)
            self.ready.notify_all()


class Chat:
    def __init__(
        self, store: Board, root: Path, config_path: Path, registry: AdapterRegistry,
    ) -> None:
        self.store = store
        self.root = root
        self.config_path = config_path
        self.registry = registry
        self.lane = f"human:{getpass.getuser()}"
        self.lock_id = sha256(self.lane.encode()).hexdigest()
        username = re.sub(r"[^a-zA-Z0-9_-]", "_", getpass.getuser())[:64]
        self.workdir = store.path.parent / "runs" / f"human-{username}"
        self.live: dict[int, _Stream] = {}

    def _lock(self) -> AbstractContextManager[bool]:
        return card_lock(self.store.path.parent / "chat", self.lock_id)

    def history(self, after: int = 0) -> dict[str, Any]:
        rows = self.store.chat_rows(self.lane)
        busy = bool(rows and rows[-1]["status"] == "running")
        if busy:
            with self._lock() as locked:
                if locked:
                    self.store.recover_chat(self.lane)
                    rows = self.store.chat_rows(self.lane)
                    busy = False
        return {
            "busy": busy,
            "provider": _route_details(rows[-1]) if rows and rows[-1]["provider"] != "unknown" else None,
            "messages": [
                {**{key: row[key] for key in ("turn", "role", "text", "at")},
                 **(_route_details(row) if row["role"] == "orchestrator" else {}),
                 "cards": self.store.chat_cards(row["run_id"])
                 if row["role"] == "orchestrator" or row["status"] != "ok" else []}
                for row in rows if row["turn"] > after
            ],
        }

    @staticmethod
    def _handoff(rows: list[dict[str, Any]]) -> str:
        # Bounded extractive handoff, available even when the previous account lost access.
        return "\n".join(
            f"{row['role']}: {row['text'][:1500]}" for row in rows[-6:]
            if row["role"] == "orchestrator" or row["status"] == "ok"
        )[-7500:]

    def new(self) -> None:
        with self._lock() as locked:
            if not locked:
                raise ChatBusy("A conversation turn is already running.")
            self.store.recover_chat(self.lane)
            self.store.chat_handoff(self.lane, self._handoff(self.store.chat_rows(self.lane)))

    def submit(self, text: object, provider: object = None, *, profile: str | None = None) -> int:
        if not isinstance(text, str) or not text.strip() or len(text) > 12000 or "\0" in text:
            raise ValueError("Message must contain 1 to 12000 characters.")
        _, role = api.role_package(self.root, _ROLE)
        if provider is not None and (
            provider not in PROVIDERS or provider not in role["routing"]["allowed_cli"]
        ):
            raise ValueError("Provider is unavailable for the orchestrator.")
        with ExitStack() as stack:
            if not stack.enter_context(self._lock()):
                raise ChatBusy("A conversation turn is already running.")
            turn, run_id = self.store.begin_chat(self.lane, text)
            stream = _Stream()
            self.live[turn] = stream
            owner = stack.pop_all()
            thread = Thread(
                target=self._worker,
                args=(owner, turn, run_id, text, provider, profile, stream),
                name=f"org-chat-{turn}",
            )
            try:
                thread.start()
            except BaseException:
                self.live.pop(turn, None)
                with owner:
                    self.store.recover_chat(self.lane)
                raise
        return turn

    def _worker(
        self, owner: ExitStack, turn: int, run_id: str, text: str,
        provider: str | None, profile: str | None, stream: _Stream,
    ) -> None:
        try:
            with owner:
                status, reply = "error", ""
                log = RunLog(exit_code=1, error_kind="other")
                session_key = None
                try:
                    status, reply, log, session_key = self._execute(
                        turn, run_id, text, provider, profile, stream
                    )
                except Exception:  # noqa: BLE001 - only the fixed public error crosses HTTP
                    if self._cancelled(turn):
                        status = "stopped"
                finally:
                    self.store.finish_chat(self.lane, turn, run_id, status, reply, log, session_key)
        finally:
            with stream.ready:
                self.live.pop(turn, None)
                stream.ready.notify_all()

    def _cancelled(self, turn: int) -> bool:
        return self.store.chat_cancelled(self.lane, turn)

    def _context(self) -> str:
        projects = projects_file(self.root, self.config_path)
        return json.dumps({
            "registered_project_ids": sorted(load_projects(projects)) if projects.is_file() else [],
            "active_role_ids": sorted(
                entry["id"] for entry in api.roles(self.root) if entry["status"] == "active"
            ),
        }, ensure_ascii=False)

    def _execute(
        self, turn: int, run_id: str, text: str, provider: str | None,
        profile: str | None, stream: _Stream,
    ) -> tuple[str, str, RunLog, tuple[str, ...] | None]:
        config = load_config(self.config_path)
        router = ProviderRouter(self.root, config, self.registry, store=self.store)
        router.refresh()
        role_dir, role = api.role_package(self.root, _ROLE)
        workdir = self.workdir
        if workdir.resolve() != workdir:
            raise ValueError("Conversation workdir was redirected.")
        workdir.mkdir(parents=True, exist_ok=True)
        rows = self.store.chat_rows(self.lane)
        previous = next((row for row in reversed(rows) if row["status"] == "ok"), None)
        handoff = self.store.chat_handoff(self.lane)
        previous_key = json.loads(previous["session_key"] or "null") if previous else None
        route, _ = router.select(
            role, {"scope": {"paths": []}, "provider_pref": [provider] if provider else []},
            workdir, human_lane=self.lane, human_profile=profile,
            human_session=tuple(previous_key) if previous_key and handoff is None else None,
        )
        if route is None or route.session_key is None:
            raise ValueError("No provider is ready for the orchestrator.")
        self.store.chat_provider(
            run_id, route.adapter.provider, profile=route.profile,
            model=route.model.name if route.model else None,
            effort=route.model.effort if route.model else None,
        )
        with stream.ready:
            stream.ready.notify_all()
        caps = route.capabilities
        key = route.session_key
        settings = role["session"]
        timeout = role["routing"]["timeout_seconds"]
        saved = router.state.acquire(key, run_id, time() + 3 * timeout + 30)
        if saved is None:
            raise ChatBusy("Conversation session is in use.")
        result, update = RunResult(1), None
        try:
            if self._cancelled(turn):
                return "stopped", "", headless_log(route, role, result), None
            matching = previous_key == list(key.values())
            if (
                handoff is not None or not matching or Capability.RESUME not in caps
                or not saved.fresh(settings["max_idle_seconds"], workdir)
            ):
                if handoff is None:
                    handoff = self._handoff(rows)
                saved = Session(None, None, None, None, 0, handoff)

            use_mcp = Capability.MCP_STDIO in caps
            directory = self.store.path.parent / "runs" / run_id
            if not use_mcp:
                archive(workdir, directory / "previous-outbox")
            skills = load_skills(self.root, role)
            for skill in skills.values():
                if skill.preload:
                    self.store.record_skill(_ROLE, run_id, skill.log_entry(), card_id=None)
            prefix = fixed_prefix(self.root, role_dir, skills)
            system = prefix if Capability.SYSTEM_INSTRUCTIONS in caps else ""
            context = f"## Current org context\n\n{self._context()}\n\n## User message\n\n{text}"
            request = RunRequest(
                prompt=context if system else f"{prefix}\n{context}",
                instructions=system,
                cwd=workdir,
                timeout_seconds=timeout,
                mcp_cmd=mcp_command(self.root, self.config_path, _ROLE, run_id) if use_mcp else (),
                writable_root=workdir if Capability.WORKSPACE_WRITE_SANDBOX in caps else None,
                read_only=route.read_only,
                model=route.model.name if route.model else None,
                effort=route.model.effort if route.model else None,
                config_dir=route.config_dir,
                auto_compact_tokens=settings["auto_compact_tokens"]
                if Capability.AUTO_COMPACT_THRESHOLD in caps else None,
                persistent_accounting=True,
                on_text=stream.add if Capability.HEADLESS_TEXT_STREAM in caps else None,
                cancelled=lambda: self._cancelled(turn),
            )
            result, update = execute_session(
                route, request, saved, max_idle=settings["max_idle_seconds"],
                rotate_after=settings["rotate_after_compactions"], tools=role["tools"],
                directory=directory, private_handoff=True,
            )
            stopped = self._cancelled(turn)
            if stopped:
                # The CLI may have advanced its session without emitting final usage.
                update = replace(saved, usage_cumulative=None)
            if not stopped:
                router.observe(route, run_id, result, retry_at=time() + 60)
            log = headless_log(route, role, result)
            if stopped or result.exit_code or result.error:
                return ("stopped" if stopped else "error"), "", log, None
            notes: list[str] = []
            if not use_mcp:
                try:
                    notes = ingest(
                        self.store, workdir, directory, role, run_id,
                        root=self.root, config_path=self.config_path,
                    )
                except (OSError, ValueError):
                    return "error", "", replace(log, exit_code=1, error_kind="other"), None
            streamed = "".join(stream.parts)
            if streamed and result.message and result.message.startswith(streamed):
                if tail := result.message[len(streamed):]:
                    stream.add(tail)
                streamed = result.message
            reply = streamed or result.message or ""
            if notes:
                # The file channel is one-way, so the runner reports what it applied.
                summary = "\n\n系統處理結果：\n" + "\n".join(f"- {note}" for note in notes)
                stream.add(summary)
                reply += summary
            return "ok", reply, log, key.values()
        finally:
            router.state.finish(key, run_id, update=update)

    def turn(self, turn: int) -> dict[str, Any] | None:
        return self.store.chat_turn(self.lane, turn)

    def events(self, turn: int) -> Iterator[tuple[str, dict[str, Any]]]:
        stream = self.live.get(turn) or _Stream()
        offset = 0
        sent_route = False
        sent_cards: set[str] = set()
        while row := self.turn(turn):
            if row["status"] == "running" and turn not in self.live:
                with self._lock() as locked:
                    if locked:
                        self.store.recover_chat(self.lane)
                        row = self.turn(turn) or row
            with stream.ready:
                if row["status"] != "running" and turn in self.live:
                    stream.ready.wait(timeout=0.25)
                    continue
                parts = stream.parts[offset:]
                offset += len(parts)
                if parts and row["provider"] == "unknown":
                    row = self.turn(turn) or row
            if not sent_route and row["provider"] != "unknown":
                sent_route = True
                yield "route", _route_details(row)
            for text in parts:
                yield "delta", {"text": text}
            status = row["status"]
            if status == "ok" and not offset and row["reply"]:
                yield "delta", {"text": row["reply"]}
            for card in self.store.chat_cards(row["run_id"]):
                if card["id"] not in sent_cards:
                    sent_cards.add(card["id"])
                    yield "card", card
            if status != "running":
                if status == "error":
                    yield "error", {"message": _ERROR}
                yield "done", {"status": status}
                return
            with stream.ready:
                stream.ready.wait(timeout=0.25)
