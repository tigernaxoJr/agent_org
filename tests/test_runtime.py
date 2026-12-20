import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread
from time import time

import pytest
import yaml

from agent_org import api
from agent_org.adapters.base import Capability, Quota, RunError, RunResult, Usage
from agent_org.adapters.fake import FakeAdapter
from agent_org.adapters.observations import grouped_windows, rate_windows
from agent_org.adapters.registry import AdapterRegistry
from agent_org.api.http import _response, server
from agent_org.board import Board, RunLog
from agent_org.cli import main
from agent_org.config import Limits, RunnerConfig
from agent_org.runner.providers import ProviderRouter, login
from agent_org.state import RuntimeState, Session, SessionKey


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

    def version(self, *, config_dir=None):
        return self.installed

    def login(self, *, config_dir=None):
        self.login_dir = config_dir
        return 0

    def auth_status(self, *, config_dir=None):
        return self.expired_dir is None or config_dir != self.expired_dir

    def offline_contract(self):
        return {Capability.RUN_HEADLESS, Capability.SET_CWD}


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
    assert request["title"] == "需要人類：重新登入 codex/backup"
    adapter.installed = "codex-cli 2.0.0"
    router.refresh()
    assert Capability.RUN_HEADLESS in router.enabled["codex"][1]
    assert Capability.RESUME not in router.enabled["codex"][1]
    report = {
        row["capability"]: row["state"] for row in api.providers(runtime)["adapters"]
    }
    assert report["version"] == "changed"
    assert report["resume"] == "unknown"


def test_expired_profile_from_probe_creates_one_login_card(tmp_path):
    runtime = tmp_path / "runtime"
    adapter = ProfileAdapter()
    adapter.expired_dir = runtime / "profiles" / "codex" / "backup"
    registry = AdapterRegistry()
    registry.register("codex", lambda: adapter)
    store = Board(runtime / "board.db")
    router = ProviderRouter(
        tmp_path, RunnerConfig(runtime, Limits(1000, 1000, 1)), registry, store=store
    )
    router.state.auth("codex", "backup", adapter.expired_dir, True)
    router.refresh()
    router.refresh()
    [request] = store.list(state="queued")
    assert request["title"] == "需要人類：重新登入 codex/backup"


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
    roles = tmp_path / "roles"
    roles.mkdir()
    (roles / "registry.yaml").write_text(
        yaml.safe_dump(
            {
                "roles": [
                    {
                        "id": card["role_id"],
                        "version": "1",
                        "status": "active",
                        "title": private,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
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
            assert payloads["/board"]["cards"]["queued"][0]["title"] == title[:120]
            history = payloads[f"/card_history/{card['id']}"]
            assert history["card"]["title"] == title[:120]
            assert history["card"]["description"] == description[:2000]
            assert history["card"]["acceptance"] == ["結果通過", "Contact [redacted]"]
            assert [entry["reason"] for entry in history["rejections"]] == [
                reason[:500],
                "test failed (exit 1)",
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
