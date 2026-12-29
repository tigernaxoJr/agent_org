import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from http.client import HTTPConnection
from pathlib import Path
from threading import Event, Thread
from time import monotonic, sleep, time

import pytest
import yaml

from agent_org import api
from agent_org.adapters.base import (
    Capability,
    ModelOption,
    Quota,
    RunError,
    RunRequest,
    RunResult,
    Usage,
)
from agent_org.adapters.fake import FakeAdapter
from agent_org.adapters.observations import grouped_windows, rate_windows
from agent_org.adapters.registry import PROVIDERS, AdapterRegistry
from agent_org.api.http import _response, server
from agent_org.board import Board, RunLog
from agent_org.cli import main
from agent_org.config import Limits, RunnerConfig
from agent_org.runner.providers import LOGIN_RETRY_SECONDS, ProviderRouter, Route, login
from agent_org.runner.sessions import execute_session
from agent_org.state import RuntimeState, Session, SessionKey, provider_records


def test_session_lease_is_atomic_across_connections_and_fences_expired_holder(tmp_path):
    store = RuntimeState(tmp_path)
    key = SessionKey("dev", "1", "codex", "default", "model", "task:T-1")
    expires = time() + 60

    def acquire(holder):
        return RuntimeState(tmp_path).acquire(key, holder, expires)

    with ThreadPoolExecutor(max_workers=6) as pool:
        winners = [
            i
            for i, record in enumerate(pool.map(acquire, map(str, range(6))))
            if record is not None
        ]
    assert len(winners) == 1
    winner = str(winners[0])
    current = Session("new", str(tmp_path), time(), Usage(2, 3, 4), 0, None)
    store.finish(key, "expired", update=current)
    assert store.session(key).session_id is None
    store.finish(key, winner, update=current)
    saved = store.session(key)
    assert saved == current
    assert saved.fresh(60, tmp_path)
    assert not saved.fresh(60, tmp_path, now=current.last_used_at + 60)
    assert (
        store.session(SessionKey("dev", "2", "codex", "default", "model", "task:T-1"))
        is None
    )
    assert (
        store.session(SessionKey("dev", "1", "codex", "default", "changed", "task:T-1"))
        is None
    )
    assert store.acquire(key, "already-expired", time() - 1) == current
    assert store.acquire(key, "replacement", time() + 60) == current
    store.finish(
        key, "already-expired", update=Session("stale", None, None, None, 0, None)
    )
    assert store.session(key) == current
    assert store.acquire(key, "other", time() + 60) is None


def test_forks_share_parent_baseline_and_exclude_parent_writers(tmp_path):
    store = RuntimeState(tmp_path)
    key = SessionKey("dev", "1", "codex", "default", "model", "epic")
    expires = time() + 60
    parent = Session("parent", str(tmp_path), time(), Usage(2, 3, 4), 0, None)
    assert store.acquire(key, "parent-writer", expires) is not None
    store.finish(key, "parent-writer", update=parent)
    assert store.acquire_fork(key, "child-a", expires, max_idle=60) == parent
    assert store.acquire_fork(key, "child-b", expires, max_idle=60) == parent
    store.finish_fork(key.provider, parent.session_id, "child-a")
    assert store.acquire(key, "parent-writer", expires) is None
    store.finish_fork(key.provider, parent.session_id, "child-b")
    assert store.acquire(key, "parent-writer", expires) == parent
    assert store.acquire_fork(key, "child-c", expires, max_idle=60) is None


def test_new_runtime_waits_for_another_process_opening_it(tmp_path):
    with ThreadPoolExecutor(max_workers=1) as pool, closing(
        sqlite3.connect(tmp_path / "state.db", isolation_level=None)
    ) as other:
        # SQLite refuses a change of journal mode at once while another process writes.
        other.execute("BEGIN IMMEDIATE")
        opening = pool.submit(RuntimeState, tmp_path)
        with pytest.raises(TimeoutError):
            opening.result(timeout=0.3)
        other.execute("COMMIT")
        assert opening.result(timeout=5).accounts("codex") == []


@pytest.mark.parametrize("keep", [True, False])
def test_lane_lease_left_by_a_killed_process_is_released(tmp_path, keep):
    store = RuntimeState(tmp_path)
    key, other = (SessionKey("dev", "1", "codex", "default", "model", lane) for lane in ("human:a", "human:b"))
    assert store.acquire(key, "first", time() + 60) is not None
    store.finish(key, "first", update=Session("saved", str(tmp_path), time(), None, 0, None))
    assert store.acquire(key, "killed", time() + 60) and store.acquire(other, "running", time() + 60)
    assert store.acquire(key, "next", time() + 60) is None
    store.release_lane("dev", "human:a", keep_session=keep)
    assert store.acquire(key, "next", time() + 60).session_id == ("saved" if keep else None)
    assert store.acquire(other, "next", time() + 60) is None


class ProfileAdapter(FakeAdapter):
    provider = "codex"
    capabilities = FakeAdapter.capabilities | {
        Capability.LOGIN,
        Capability.CONFIG_DIR,
        Capability.AUTH_STATUS,
        Capability.QUOTA_SNAPSHOT,
        Capability.RESUME,
    }

    def __init__(self):
        super().__init__([])
        self.login_dir = None
        self.expired_dir = None
        self.manifest = {"verified_with": "codex-cli 1.2.3"}
        self.installed = "codex-cli 1.2.3"
        self.missing = set()

    def version(self, *, config_dir=None):
        return self.installed

    def login(self, *, config_dir=None):
        self.login_dir = config_dir
        return 0

    def auth_status(self, *, config_dir=None):
        return self.expired_dir is None or config_dir != self.expired_dir

    def offline_contract(self):
        return self.capabilities - self.missing


def test_profile_login_version_downgrade_and_capacity_routing(
    tmp_path, card, monkeypatch
):
    adapter = ProfileAdapter()
    registry = AdapterRegistry()
    registry.register("codex", lambda: adapter)
    for provider in ("claude", "agy"):
        registry.register(provider, lambda: FakeAdapter([]))
    config_path = tmp_path / "config.yaml"
    runtime = tmp_path / "runtime"
    limits = Limits(1000, 1000, 1)
    config_path.write_text(
        yaml.safe_dump(
            {
                "runtime_root": str(runtime),
                "limits": {
                    "tokens_per_card": 1000,
                    "tokens_per_day": 1000,
                    "max_concurrency": 1,
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("agent_org.cli.default_registry", lambda: registry)
    monkeypatch.setattr("agent_org.config._temp_roots", lambda: set())
    assert (
        main(["login", "codex", "--profile", "backup", "--config", str(config_path)])
        == 0
    )
    assert adapter.login_dir == runtime / "profiles" / "codex" / "backup"
    root = tmp_path / "org"
    providers = root / "runner" / "providers.yaml"
    providers.parent.mkdir(parents=True)
    providers.write_text(
        "tiers: [high, medium, low]\nproviders: {codex: {tiers: {medium: {model: fixed}}}}\n",
        encoding="utf-8",
    )
    store = Board(runtime / "board.db")
    router = ProviderRouter(root, RunnerConfig(runtime, limits), registry, store=store)
    router.refresh()
    role = {
        "id": card["role_id"],
        "version": "1",
        "routing": {
            "model_tier": "medium",
            "allowed_cli": ["codex"],
            "preferred_cli": "codex",
            "fallback_cli": "agy",
        },
        "session": {
            "reuse": "task",
            "max_idle_seconds": 60,
            "rotate_after_compactions": 3,
        },
        "tools": {"allow": [], "deny": []},
    }
    state = router.state
    state.quota("codex", "backup", (Quota("5h", 0.5),), source="probe", low_at=0.2)
    state.quota("codex", "default", (Quota("5h", 0.7),), source="probe", low_at=0.2)
    assert router.select(role, card, tmp_path)[0].profile == "default"
    key = SessionKey(
        card["role_id"], "1", "codex", "backup", "fixed", f"task:{card['id']}"
    )
    assert state.acquire(key, "owner", time() + 60) is not None
    state.finish(
        key, "owner", update=Session("history", str(tmp_path), time(), None, 0, None)
    )
    backup, _ = router.select(role, card, tmp_path)
    assert backup.profile == "backup"
    assert backup.session_key == key
    assert backup.config_dir == adapter.login_dir
    reset = time() + 3600
    router.observe(
        backup,
        "quota-run",
        RunResult(1, error=RunError.QUOTA, quota=(Quota("5h", 0, reset),)),
        retry_at=reset,
    )
    assert router.select(role, card, tmp_path)[0].profile == "default"
    assert {
        row["profile"]: row["remaining"] for row in api.providers(runtime)["buckets"]
    } == {"backup": 0, "default": 0.7}
    state.quota(
        "codex", "default", (Quota("5h", 0, reset + 20),), source="probe", low_at=0.2
    )
    assert router.select(role, card, tmp_path) == (None, reset)
    router.observe(backup, "auth-run", RunResult(1, error=RunError.AUTH), retry_at=reset)
    adapter.expired_dir = backup.config_dir
    router.refresh()
    assert {
        row["profile"]: row["auth_status"] for row in state.accounts("codex")
    } == {"backup": "expired", "default": "ok"}
    [request] = store.list(state="queued")
    assert request["kind"] == "human_action"
    assert request["title"] == "重新登入 codex/backup"

    def report():
        return {row["capability"]: row["state"] for row in api.providers(runtime)["adapters"]}

    adapter.installed = "codex-cli 1.3.0"
    router.refresh()
    assert router.enabled["codex"][1] == adapter.capabilities and not router.problems
    assert report()["version"] == "ok" and report()["resume"] == "ok"
    adapter.missing = {Capability.RUN_HEADLESS}
    router.refresh()
    assert Capability.RUN_HEADLESS not in router.enabled["codex"][1]
    assert report()["version"] == "changed"
    assert "1.3.0" in router.unavailable(["codex"]) and "少了" in router.unavailable(["codex"])
    adapter.missing = set()
    adapter.installed = "codex-cli 2.0.0"
    router.refresh()
    assert not router.enabled["codex"][1]
    assert "2.0.0" in router.unavailable(["codex"]) and "主版號" in router.unavailable(["codex"])
    assert report()["version"] == "changed" and report()["resume"] == "unknown"


def _router(tmp_path, adapters, store=None):
    registry = AdapterRegistry()
    for provider in PROVIDERS:
        adapter = adapters.get(provider)
        registry.register(provider, lambda adapter=adapter: adapter or FakeAdapter([]))
    config = RunnerConfig(tmp_path / "runtime", Limits(1000, 1000, 1))
    return ProviderRouter(tmp_path, config, registry, store=store)


class Probed(ProfileAdapter):
    """Counts its probes, which can be made to wait."""

    def __init__(self, provider="codex"):
        super().__init__()
        self.provider = provider
        self.calls = []
        self.waits = {}
        self.status = True

    def _called(self, name):
        self.calls.append(name)
        if name in self.waits:
            assert self.waits[name].wait(5)

    def version(self, *, config_dir=None):
        self._called("version")
        return self.installed

    def auth_status(self, *, config_dir=None):
        self._called("auth")
        return self.status

    def quota_snapshot(self, *, config_dir=None):
        self._called("quota")
        return ()


def test_unknown_quota_does_not_overtake_the_fallback_order(tmp_path, card):
    registry = AdapterRegistry()
    for name in ("codex", "claude", "agy"):
        def create(name=name):
            adapter = FakeAdapter([])
            adapter.provider = name
            return adapter

        registry.register(name, create)
    providers = tmp_path / "org" / "runner" / "providers.yaml"
    providers.parent.mkdir(parents=True)
    tiers = {"tiers": {"medium": {"model": "fixed"}}}
    providers.write_text(yaml.safe_dump({
        "tiers": ["high", "medium", "low"],
        "providers": dict.fromkeys(("codex", "claude", "agy"), tiers),
    }), encoding="utf-8")
    runtime = tmp_path / "runtime"
    router = ProviderRouter(
        tmp_path / "org", RunnerConfig(runtime, Limits(1000, 1000, 1)), registry,
        store=Board(runtime / "board.db"),
    )
    for name in ("codex", "claude", "agy"):
        router.enabled[name] = "1.0.0", registry.get(name).capabilities
        router.state.auth(name, "default", None, True)
    router.state.quota("codex", "default", (Quota("5h", 0, time() + 60),), source="probe", low_at=0.2)
    router.state.quota("agy", "default", (Quota("5h", 1),), source="probe", low_at=0.2)
    role = {
        "id": card["role_id"], "version": "1",
        "routing": {
            "model_tier": "medium", "allowed_cli": ["codex", "claude", "agy"],
            "preferred_cli": "codex", "fallback_cli": "claude",
        },
        "session": {"reuse": "none", "max_idle_seconds": 60, "rotate_after_compactions": 3},
        "tools": {"allow": [], "deny": []},
    }
    # Claude reports its quota only after a run, so nothing is known about it yet.
    assert router.select(role, card, tmp_path)[0].adapter.provider == "claude"


def test_probes_are_shared_reused_and_do_not_wait_for_quota(tmp_path):
    codex, claude = Probed("codex"), Probed("claude")
    codex.waits["quota"], hold = Event(), Event()
    router = _router(tmp_path, {"codex": codex, "claude": claude})
    router.refresh(["codex"], wait_for_quota=False)
    assert Capability.RUN_HEADLESS in router.enabled["codex"][1] and not claude.calls
    codex.waits["quota"].set()
    calls = list(codex.calls)
    # Another process, or the next message, uses what this one recorded.
    later = _router(tmp_path, {"codex": codex, "claude": claude})
    later.refresh(["codex"], max_age=60, wait_for_quota=False)
    assert codex.calls[:2] == calls[:2] == ["version", "auth"] and codex.calls.count("version") == 1
    assert later.enabled["codex"] == router.enabled["codex"]
    # A login that stopped working is probed again even when the result is recent.
    later.state.auth("codex", "default", None, False)
    later.refresh(["codex"], max_age=60)
    assert codex.calls.count("version") == 2
    # Both wait at the same time, and a stop ends the wait without another probe.
    codex.waits["version"] = claude.waits["version"] = hold
    started = monotonic()
    later.refresh(["codex", "claude"], cancelled=lambda: "version" in claude.calls)
    assert monotonic() - started < 2
    assert codex.calls.count("version") == 3 and "auth" not in claude.calls
    hold.set()


def test_slow_quota_probe_does_not_hide_a_quota_that_ran_out_meanwhile(tmp_path):
    class Slow(Probed):
        def quota_snapshot(self, *, config_dir=None):
            router.state.quota(
                "codex", "default", (Quota("5h", 0, None),), source="run:1", low_at=0.2,
            )
            return (Quota("5h", 0.4, None),)  # Read before that run ended.

    router = _router(tmp_path, {"codex": Slow("codex")})
    router.refresh(["codex"])
    [row] = provider_records(tmp_path / "runtime")["provider_status"]
    assert (row["state"], row["source"]) == ("exhausted", "run:1")


def test_a_probe_yields_to_a_reading_with_the_same_time(tmp_path):
    state = _router(tmp_path, {"codex": Probed("codex")}).state

    def read(remaining, source):
        state.quota("codex", "default", (Quota("5h", remaining, None),), source=source, low_at=0.2, observed_at=100)
        [row] = provider_records(tmp_path / "runtime")["provider_status"]
        return row["source"]

    assert read(0, "run:1") == "run:1"
    assert read(0.4, "probe") == "run:1"
    assert read(0.3, "run:2") == "run:2"


def test_inconclusive_login_probe_keeps_the_last_answer(tmp_path):
    adapter = Probed()
    router = _router(tmp_path, {"codex": adapter})
    router.refresh()
    adapter.status = None
    router.refresh()
    assert router.state.accounts("codex")[0]["auth_status"] == "ok"
    adapter.status = False
    router.refresh()
    adapter.status = None
    router.refresh()
    assert router.state.accounts("codex")[0]["auth_status"] == "expired"


def test_login_card_closes_and_reopens_with_the_login(tmp_path):
    adapter = Probed()
    store = Board(tmp_path / "runtime" / "board.db")
    router = _router(tmp_path, {"codex": adapter}, store)
    for status, state in ((False, "queued"), (True, "done"), (True, "done"), (False, "queued")):
        adapter.status = status
        router.refresh()
        assert [(card["id"], card["state"]) for card in store.list()] == [
            ("provider-login-codex-default", state)
        ]


def test_refused_login_stays_expired_until_somebody_signs_in(tmp_path, monkeypatch):
    """`auth status` only sees that a login is stored, so it still says yes after a refused run."""
    adapter = Probed()
    store = Board(tmp_path / "runtime" / "board.db")
    router = _router(tmp_path, {"codex": adapter}, store)
    router.refresh()
    route = Route(adapter, adapter.capabilities, "default", None, None, None, None, False, False)

    def status():
        router.refresh()
        return router.state.accounts("codex")[0]["auth_status"]

    def refuse():
        router.observe(route, "run", RunResult(1, error=RunError.AUTH), retry_at=time() + 60)
        return status()

    assert refuse() == "expired"
    assert store.get("provider-login-codex-default")["state"] == "queued"
    assert login(tmp_path / "runtime", router.registry, "codex", "default") and status() == "ok"
    # A person closes the request, for example after signing in from their own terminal.
    assert refuse() == "expired"
    store.resolve_card("provider-login-codex-default", by="person")
    assert status() == "ok"
    # Nobody told us, but the login may work again.
    assert refuse() == "expired"
    later = time() + LOGIN_RETRY_SECONDS
    monkeypatch.setattr("agent_org.runner.providers.time", lambda: later)
    assert status() == "ok"


def test_one_broken_cli_or_model_entry_does_not_stop_the_others(tmp_path, card):
    def broken():
        raise RuntimeError("no such setting")

    (tmp_path / "runner").mkdir()
    (tmp_path / "runner" / "providers.yaml").write_text(
        "tiers: [low, medium, high]\nproviders:\n  codex: {tiers: {low: {model: a}, medium: {model: a}}}\n"
        "  claude: {tiers: {medium: {}}}\n", encoding="utf-8",
    )
    router = _router(tmp_path, {"codex": Probed(), "claude": Probed("claude")})
    router.registry.register("agy", broken)
    router.refresh()
    router.refresh()  # A good probe of claude does not hide its invalid entry.
    assert "providers.yaml" in router.problems["claude"] and "agy" in router.problems["agy"]
    router.enabled["agy"] = "1.2.3", Probed.capabilities
    role = {
        "id": "worker", "version": "1", "tools": {"allow": [], "deny": []}, "session": {"reuse": "none"},
        "routing": {"allowed_cli": list(PROVIDERS), "preferred_cli": "agy", "fallback_cli": "claude",
                    "model_tier": "medium"},
    }
    route, _ = router.select(role, {**card, "scope": {"paths": []}}, tmp_path)
    assert route.adapter.provider == "codex"
    assert "no such setting" in router.problems["agy"]


def test_probe_notes_models_that_the_cli_no_longer_lists(tmp_path):
    class Listing(Probed):
        def list_models(self):
            self.calls.append("models")
            return (ModelOption("new"), ModelOption("default", resolved="claude-opus-9"))

    (tmp_path / "runner").mkdir()
    (tmp_path / "runner" / "providers.yaml").write_text(
        "tiers: [low, medium, high]\nproviders:\n  codex:\n    tiers:\n"
        "      {low: {model: new}, medium: {model: opus}, high: {model: retired}}\n", encoding="utf-8",
    )
    adapter = Listing()
    router = _router(tmp_path, {"codex": adapter})

    def models():
        rows = provider_records(tmp_path / "runtime")["adapter_status"]
        return {row["capability"]: row["state"] for row in rows if row["capability"].startswith("model:")}

    router.refresh(["codex"])
    deadline = time() + 5
    while not models() and time() < deadline:
        sleep(0.02)
    assert models() == {"model:new": "ok", "model:opus": "ok", "model:retired": "unknown"}
    router._check_models(adapter)
    assert adapter.calls.count("models") == 1  # Once in several hours is enough.
    assert Capability.RUN_HEADLESS in router.enabled["codex"][1] and "codex" not in router.problems


def test_failed_rotation_uses_the_fallback_handoff(tmp_path):
    class Agent(ProfileAdapter):
        def run_headless(self, request, *, tools=None):
            requests.append(request)
            return RunResult(1 if len(requests) == 1 else 0, session_id="new")

    requests = []
    router = _router(tmp_path, {"codex": Agent()})
    router.refresh(["codex"])
    route = Route(
        router.registry.get("codex"), router.enabled["codex"][1], "default", None, None, None, None, False, False,
    )
    execute_session(
        route, RunRequest("Next question", tmp_path, 5),
        Session("old", str(tmp_path), time(), None, 1, None),
        max_idle=60, rotate_after=1, tools={"allow": [], "deny": []}, directory=tmp_path / "run",
        private_handoff=True, fallback_handoff="user: earlier question",
    )
    assert requests[1].session_id is None
    assert "user: earlier question" in requests[1].prompt
    assert requests[1].shortenable == ("user: earlier question",)


def test_expired_profile_from_probe_creates_one_login_card(tmp_path):
    runtime = tmp_path / "runtime"
    adapter = ProfileAdapter()
    adapter.expired_dir = runtime / "profiles" / "codex" / "backup"
    store = Board(runtime / "board.db")
    router = _router(tmp_path, {"codex": adapter}, store)
    router.state.auth("codex", "backup", adapter.expired_dir, True)
    router.refresh()
    router.refresh()
    [request] = store.list(state="queued")
    assert request["title"] == "重新登入 codex/backup"


def test_login_rejects_named_profile_without_config_dir(tmp_path):
    adapter = ProfileAdapter()
    adapter.capabilities = adapter.capabilities - {Capability.CONFIG_DIR}
    registry = AdapterRegistry()
    registry.register("codex", lambda: adapter)
    with pytest.raises(ValueError, match="only the default profile"):
        login(tmp_path, registry, "codex", "backup")
    assert not (tmp_path / "profiles").exists()
    assert login(tmp_path, registry, "codex", "default")
    assert adapter.login_dir is None
    assert [row["profile"] for row in RuntimeState(tmp_path).accounts("codex")] == [
        "default"
    ]


def test_observed_quota_formats():
    cutoff = datetime(2030, 1, 1, tzinfo=UTC).timestamp()
    assert rate_windows(
        [
            {
                "type": "rate_limit_event",
                "rate_limit_info": {
                    "unifiedWindows": {
                        "five_hour": {"utilization": 0.75, "resetsAt": cutoff}
                    }
                },
            }
        ]
    ) == (Quota("5h", 0.25, cutoff),)
    assert rate_windows(
        [
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {"secondary": {"used_percent": 75}},
                },
            }
        ]
    ) == (Quota("7d", 0.25),)
    assert grouped_windows(
        [
            {
                "groups": [
                    {
                        "name": "Gemini",
                        "quotas": {
                            "weekly": {
                                "remaining_fraction": 0,
                                "reset_time": "2030-01-01T00:00:00Z",
                            }
                        },
                    }
                ]
            }
        ]
    ) == (Quota("gemini-weekly", 0, cutoff),)


def test_every_quota_window_has_its_bucket_and_the_last_reading_wins():
    reset = datetime(2030, 1, 1, tzinfo=UTC).timestamp()

    def claude(**info):
        return {"type": "rate_limit_event", "rate_limit_info": info}

    assert rate_windows([
        claude(status="allowed", resetsAt=reset, rateLimitType="five_hour"),
        claude(status="rejected", resetsAt=reset, rateLimitType="five_hour"),
        claude(status="rejected", rateLimitType="seven_day_opus", unifiedWindows={
            "seven_day": {"utilization": 1.02, "resetsAt": reset},
            "seven_day_opus": {"utilization": 0.9, "resetsAt": reset},
        }),
    ]) == (Quota("5h", None, reset, True), Quota("7d", 0, reset), Quota("opus-7d", None, reset, True))
    assert rate_windows([{"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
        "primary": {"used_percent": 101, "window_minutes": 10080},
    }}}]) == (Quota("7d", 0),)


def test_usage_groups_measured_phases_and_keeps_legacy_usage(tmp_path, card):
    board = Board(tmp_path / "board.db")
    explore = {"cached_input_tokens": 5, "uncached_input_tokens": 7, "output_tokens": 1}
    modify = {"cached_input_tokens": 10, "uncached_input_tokens": 13, "output_tokens": 2}
    zero = dict.fromkeys(explore, 0)
    cases = [
        ("A", RunLog(
            cached_input_tokens=15, uncached_input_tokens=20, output_tokens=3,
            explore_tokens=explore, modify_tokens=modify,
            first_edit_at=time(), phase_split_method="estimated",
        )),
        ("B", RunLog(
            **explore, explore_tokens=explore, modify_tokens=zero, phase_split_method="exact",
        )),
        ("C", RunLog(**explore)),
    ]
    for suffix, log in cases:
        card_id = f"{card['id']}{suffix}"
        board.create_card({**card, "id": card_id})
        claimed = board.claim(card_id, lease_seconds=60)
        board.record_run(claimed["run_id"], log)
    status, payload = _response(board, tmp_path, "/usage?group_by=phase&tz=Asia%2FTaipei")
    assert status == 200 and payload["group_by"] == "phase"
    rows = {row["group"]: row for row in payload["rows"]}
    assert {name: (row["runs"], row["output_tokens"]) for name, row in rows.items()} == {
        "explore": (2, 2), "modify": (1, 2), "unavailable": (1, 1),
    }
    assert rows["explore"]["cache_hit_rate"] == 10 / 24
    assert api.usage(board, "provider")[0]["uncached_input_tokens"] == 34
    status, history = _response(board, tmp_path, f"/card_history/{card['id']}A")
    assert status == 200 and history["runs"][0]["modify_tokens"] == modify
    assert history["runs"][0]["phase_split_method"] == "estimated"
    assert board.runs_for_card(f"{card['id']}C")[0]["phase_split_method"] is None


def test_loopback_api_and_public_payloads(tmp_path, card, monkeypatch):
    private = "person@example.test org name token ghp_secret"
    title = "標" * 140
    description = "說" * 2100
    acceptance = ["結果通過", "Contact person@example.test"]
    runner = tmp_path / "runner"
    runner.mkdir()
    (runner / "providers.yaml").write_text(
        "tiers: [high, medium, low]\nproviders: {codex: {tiers: {medium: {model: configured-model}}}}\n",
        encoding="utf-8",
    )
    folder = tmp_path / "roles" / card["role_id"]
    folder.mkdir(parents=True)
    (folder / "role.yaml").write_text(yaml.safe_dump({
        "title": "後端工程師 person@example.test ghp_secret", "version": "1", "status": "active",
        "capabilities": [], "routing": {"model_tier": "medium", "preferred_cli": "codex"},
    }), encoding="utf-8")
    store = Board(tmp_path / "board.db")
    runtime = RuntimeState(tmp_path)
    runtime.auth("codex", "default", Path(private), True)
    runtime.quota("codex", "default", (Quota("5h", 0.25),), source="probe", low_at=0.2)
    store.create_card(
        {**card, "title": title, "description": description, "acceptance": acceptance}
    )
    stamp = datetime(2026, 12, 19, 20, tzinfo=UTC).timestamp()
    monkeypatch.setattr("agent_org.board.time", lambda: stamp)
    claimed = store.claim(card["id"], provider="codex", lease_seconds=30)
    store.submit_result(card["id"], claimed["run_id"], {"summary": private})
    store.record_run(
        claimed["run_id"],
        RunLog(
            provider="codex",
            model="observed-model",
            exit_code=0,
            artifact_path=private,
            session_id=private,
            cached_input_tokens=8,
            uncached_input_tokens=2,
            output_tokens=3,
        ),
    )
    run_id = claimed["run_id"]
    store.complete(card["id"], run_id)
    reason = "R" * 510
    lesson = {
        "summary": private,
        "applies_to": {"paths": [], "labels": []},
        "source_card": card["id"],
    }
    store.reject(card["id"], run_id, reason=reason, lesson=lesson)
    retry = store.claim(card["id"], provider="codex", lease_seconds=30)
    store.record_run(retry["run_id"], RunLog(provider="codex", exit_code=0))
    store.complete(card["id"], retry["run_id"])
    store.reject(
        card["id"],
        retry["run_id"],
        reason="test failed (exit 1): unfiltered-output",
        lesson=lesson,
    )
    with server(store, tmp_path, 0) as http:
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", http.server_port, timeout=5)
            payloads = {}
            for path in (
                "/board",
                f"/card_history/{card['id']}",
                "/providers",
                "/roles",
                "/usage?group_by=role&since=2000-01-01",
                "/usage?group_by=date&tz=Asia%2FTaipei&since=2026-12-20",
                "/usage?group_by=date&tz=UTC",
                "/usage?group_by=date",
            ):
                conn.request("GET", path)
                response = conn.getresponse()
                assert response.status == 200
                body = response.read().decode()
                assert not any(
                    text in body
                    for text in (
                        "@example.test",
                        "org name",
                        "ghp_secret",
                        "config_dir",
                        "artifact_path",
                        "session_id",
                        "unfiltered-output",
                    )
                )
                payloads[path] = json.loads(body)
            assert payloads["/roles"][0]["title"] == "後端工程師 [redacted] [redacted]"
            assert payloads["/board"]["cards"]["queued"][0]["title"] == title[:120]
            history = payloads[f"/card_history/{card['id']}"]
            assert history["card"]["title"] == title[:120]
            assert history["card"]["description"] == description[:2000]
            assert history["card"]["acceptance"] == ["結果通過", "Contact [redacted]"]
            assert [entry["reason"] for entry in history["rejections"]] == [
                reason[:500],
                "測試沒有通過（錯誤代碼 1）",
            ]
            providers = payloads["/providers"]
            assert providers["profiles"][0]["tier_models"] == {
                "medium": "configured-model"
            }
            assert providers["available_models"] == {"codex": ["observed-model"]}
            data = payloads["/usage?group_by=role&since=2000-01-01"]
            assert data["rows"][0]["cache_hit_rate"] == pytest.approx(0.8)
            assert (
                payloads["/usage?group_by=date&tz=Asia%2FTaipei&since=2026-12-20"][
                    "rows"
                ][0]["group"]
                == "2026-12-20"
            )
            assert (
                payloads["/usage?group_by=date&tz=UTC"]["rows"][0]["group"]
                == "2026-12-19"
            )
            assert (
                payloads["/usage?group_by=date"]["rows"][0]["group"]
                == datetime.fromtimestamp(stamp).date().isoformat()
            )
            for path, status in (
                ("/card_history/unknown", 404),
                ("/usage?since=NaN", 400),
                ("/usage?group_by=date&tz=Invalid%2FZone", 400),
            ):
                conn.request("GET", path)
                response = conn.getresponse()
                assert response.status == status
                response.read()
            conn.request("GET", "/board", headers={"Host": "external.example"})
            assert conn.getresponse().status == 403
            conn.close()
        finally:
            http.shutdown()
            thread.join(timeout=5)
