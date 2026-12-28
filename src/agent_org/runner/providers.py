"""Provider profile controls, version checks and capacity-aware task routing."""

import re
import sqlite3
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from fnmatch import fnmatchcase
from pathlib import Path
from threading import Event, Thread
from time import localtime, strftime, time
from typing import Any

from agent_org.adapters.base import Adapter, Capability, Quota, RunError, RunResult
from agent_org.adapters.registry import PROVIDERS, AdapterRegistry
from agent_org.board import Board, Card, InvalidTransition
from agent_org.config import RunnerConfig, read_yaml
from agent_org.runner.worktree import safe_component
from agent_org.state import (
    QUOTA_RECHECK_SECONDS,
    RuntimeState,
    SessionKey,
    lane_session_id,
    provider_records,
)

_TIER_NAMES = {"high", "medium", "low"}
# Effort levels differ by CLI and model (codex lists xhigh, max, ...); keep them shell-safe.
EFFORT = re.compile(r"[a-z][a-z0-9-]{0,31}")
_VERSION = re.compile(r"(?<!\d)\d+\.\d+\.\d+(?:[-+][a-zA-Z0-9.-]+)?")
_WRITE_TOOLS = {"write_repo", "edit_repo", "git_commit"}
# These need a place to write as well, but what a command leaves behind is not the work.
_SHELL_TOOLS = {"shell", "bash", "run_tests"}
_PROBE_FAILURES = (
    OSError,
    AttributeError,
    KeyError,
    TypeError,
    ValueError,
    subprocess.SubprocessError,
)


@dataclass(frozen=True)
class Model:
    name: str
    effort: str | None = None
    quota_group: str | None = None


QuotaGroups = dict[str, list[str]]


def _quota_group(name: str, groups: QuotaGroups) -> str | None:
    matched = [
        group for group, patterns in groups.items()
        if any(fnmatchcase(name, pattern) for pattern in patterns)
    ]
    if len(matched) > 1:
        raise ValueError(f"Overlapping quota groups for model: {name}")
    return next(iter(matched), None)


def load_models(path: Path) -> dict[str, dict[str, Model]]:
    models, _ = load_model_catalog(path)
    return models


def load_model_catalog(path: Path) -> tuple[dict[str, dict[str, Model]], dict[str, QuotaGroups]]:
    if not path.is_file():
        return {}, {}
    data = read_yaml(path)
    if not isinstance(data, dict) or not isinstance(data.get("providers"), dict):
        raise TypeError("providers.yaml must contain a providers mapping")
    if not isinstance(data.get("tiers"), list) or set(data["tiers"]) != _TIER_NAMES:
        raise ValueError("providers.yaml must declare high, medium and low tiers")
    models = {}
    quota_groups = {}
    for provider, spec in data["providers"].items():
        if (
            provider not in PROVIDERS
            or not isinstance(spec, dict)
            or not isinstance(spec.get("tiers"), dict)
        ):
            raise ValueError(f"Invalid provider model mapping: {provider}")
        groups = spec.get("quota_groups", {})
        if not isinstance(groups, dict) or any(
            not isinstance(patterns, list)
            or not all(isinstance(pattern, str) for pattern in patterns)
            for patterns in groups.values()
        ):
            raise ValueError(f"Invalid quota_groups for {provider}")
        quota_groups[provider] = groups
        tiers = {}
        for tier, value in spec["tiers"].items():
            if tier not in _TIER_NAMES or not isinstance(value, dict):
                raise ValueError(f"Invalid model tier: {provider}/{tier}")
            name, effort = value.get("model"), value.get("effort")
            if (
                not isinstance(name, str)
                or not name
                or (effort is not None and not (isinstance(effort, str) and EFFORT.fullmatch(effort)))
            ):
                raise ValueError(f"Invalid model or effort: {provider}/{tier}")
            tiers[tier] = Model(name, effort, _quota_group(name, groups))
        models[provider] = tiers
    return models, quota_groups


def _delivery(role: dict[str, Any], card: Card) -> tuple[bool, bool]:
    """Whether the card delivers a commit, and whether its CLI has to be able to write at all."""
    access = set(role["tools"]["allow"]) - set(role["tools"]["deny"])
    commits = bool(card["scope"]["paths"] or access & _WRITE_TOOLS)
    return commits, commits or bool(access & _SHELL_TOOLS)


def supports_effort(adapter: Adapter | None) -> bool:
    spec = getattr(adapter, "manifest", {}).get("capabilities", {}).get("effort")
    return isinstance(spec, dict) and bool(spec.get("args"))


def reads_web_pages(adapter: Adapter) -> bool:
    return getattr(adapter, "manifest", {}).get("capabilities", {}).get("web_pages") is not False


def resolve_model(
    default: Model | None, override: dict[str, str], groups: QuotaGroups, *,
    effort_supported: bool,
) -> Model | None:
    name = override.get("model", default.name if default else None)
    if name is None:
        return None
    effort = override.get("effort", default.effort if default else None)
    return Model(name, effort if effort_supported else None, _quota_group(name, groups))


@dataclass(frozen=True)
class Route:
    adapter: Adapter
    capabilities: frozenset[Capability]
    profile: str
    config_dir: Path | None
    model: Model | None
    session_key: SessionKey | None
    cli_version: str | None
    # The CLI itself is kept from writing.
    read_only: bool
    # The card delivers what it reports, so nothing in the worktree is committed or merged.
    report_only: bool
    lane_reuse: bool = False
    fork_parent: SessionKey | None = None

    def writable_root(self, cwd: Path) -> Path | None:
        scoped = Capability.WORKSPACE_WRITE_SANDBOX in self.capabilities
        return cwd if scoped and not self.read_only else None


def profile_directory(runtime: Path, provider: str, profile: str) -> Path | None:
    safe_component(profile)
    if profile == "default":
        return None
    path = runtime.resolve() / "profiles" / provider / profile
    if path.resolve() != path:
        raise ValueError(
            "Profile directory must be a real directory under runtime/profiles"
        )
    return path


def login(
    runtime: Path, registry: AdapterRegistry, provider: str, profile: str
) -> bool:
    adapter = registry.get(provider)
    if (
        adapter is None
        or not {Capability.LOGIN, Capability.AUTH_STATUS} <= adapter.capabilities
    ):
        raise ValueError(f"Login and authentication status unavailable for {provider}")
    directory = profile_directory(runtime, provider, profile)
    if directory is not None:
        if Capability.CONFIG_DIR not in adapter.capabilities:
            raise ValueError(f"{provider} supports only the default profile")
        directory.mkdir(parents=True, exist_ok=True)
    result = adapter.login(config_dir=directory)
    status = adapter.auth_status(config_dir=directory)
    RuntimeState(runtime).auth(provider, profile, directory, status)
    return result == 0 and status is True


def _version_number(raw: str | None) -> str | None:
    match = _VERSION.search(raw or "")
    return match[0] if match else None


def capacity_windows(
    rows: list[dict[str, Any]],
    provider: str,
    profile: str,
    quota_group: str | None,
    now: float,
) -> list[dict[str, Any]]:
    return [
        row
        for row in rows
        if row["provider"] == provider
        and row["profile"] == profile
        and (row["resets_at"] is None or row["resets_at"] > now)
        and not (
            row["state"] == "exhausted"
            and row["resets_at"] is None
            and row["observed_at"] + QUOTA_RECHECK_SECONDS <= now
        )
        and (
            row["bucket"] in {"all", "run-limit", "5h", "7d", "weekly"}
            or (quota_group and row["bucket"].startswith(f"{quota_group}-"))
        )
    ]


class ProviderRouter:
    def __init__(
        self,
        root: Path,
        config: RunnerConfig,
        registry: AdapterRegistry,
        *,
        store: Board | None = None,
    ) -> None:
        self.config = config
        self.registry = registry
        self.store = store
        self.state = RuntimeState(config.runtime_root)
        self.models, self.quota_groups = load_model_catalog(root / "runner" / "providers.yaml")
        self.enabled: dict[str, tuple[str | None, frozenset[Capability]]] = {}
        self.degraded: set[tuple[str, str | None, Capability]] = set()
        # Why a probed CLI cannot take work, for the person who has to fix it.
        self.problems: dict[str, str] = {}

    def refresh(
        self,
        providers: Iterable[str] = PROVIDERS,
        *,
        max_age: float = 0,
        wait_for_quota: bool = True,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> None:
        """Probe the CLIs side by side. Safe to call from a background thread.

        A usable result younger than max_age is reused, whichever process recorded it.
        Once cancelled, this returns at once and no further probe starts.
        """
        failures: list[Exception] = []
        waiting = []
        for provider in providers:
            try:
                adapter = self.registry.get(provider)
            except _PROBE_FAILURES:
                self._report_missing(provider)
                continue
            if adapter is None or adapter.provider != provider or self._recall(adapter, max_age):
                continue
            ready = Event()
            Thread(
                target=self._probe, args=(adapter, ready, wait_for_quota, cancelled, failures),
                name=f"org-probe-{provider}", daemon=True,
            ).start()
            waiting.append(ready)
        for ready in waiting:
            while not ready.wait(0.1):
                if cancelled():
                    return
        if failures:
            raise failures[0]

    def _recall(self, adapter: Adapter, max_age: float) -> bool:
        """Restore a recent probe that found this CLI usable and logged in."""
        if max_age <= 0:
            return False
        provider, since = adapter.provider, time() - max_age
        records = provider_records(self.config.runtime_root)
        rows = {
            row["capability"]: row for row in records["adapter_status"] if row["provider"] == provider
        }
        version = rows.get("version")
        verified = _version_number(getattr(adapter, "manifest", {}).get("verified_with"))
        if version is None or version["checked_at"] < since or version["verified_with"] != verified:
            return False
        capabilities = frozenset(
            item for item in adapter.capabilities
            if item.value in rows and rows[item.value]["state"] == "ok"
        )
        if Capability.RUN_HEADLESS not in capabilities or not any(
            row["provider"] == provider and row["auth_status"] == "ok" for row in records["profiles"]
        ):
            return False
        self.enabled[provider] = version["cli_version"], capabilities
        self.problems.pop(provider, None)
        return True

    def _probe(
        self, adapter: Adapter, ready: Event, wait_for_quota: bool,
        cancelled: Callable[[], bool], failures: list[Exception],
    ) -> None:
        provider = adapter.provider
        try:
            try:
                profiles = self._refresh(adapter, cancelled)
            except _PROBE_FAILURES:
                profiles = []
                self._report_missing(provider)
            if not wait_for_quota:
                ready.set()
            self._refresh_quota(adapter, profiles, cancelled)
        except Exception as error:  # noqa: BLE001 - the waiting thread raises it again
            failures.append(error)
        finally:
            ready.set()

    def _report_missing(self, provider: str) -> None:
        self.enabled[provider] = None, frozenset()
        self.problems[provider] = f"{provider} 沒有正常回應。請在終端機執行 `{provider} --version` 確認。"
        self.state.adapter_report(
            provider,
            None,
            None,
            {"version": "unknown", "run_headless": "unknown"},
        )

    def _refresh(self, adapter: Adapter, cancelled: Callable[[], bool]) -> list[str]:
        """Check the version, the flags and the logins. Return the profiles to ask for quota."""
        provider = adapter.provider
        version = _version_number(adapter.version())
        manifest = getattr(adapter, "manifest", {})
        verified = _version_number(manifest.get("verified_with"))
        capabilities = adapter.capabilities
        problem = None
        if cancelled():
            return []
        if version is None:
            capabilities = frozenset()
            problem = f"找不到 {provider}，或它沒有回報版本。請安裝後在終端機執行 `{provider} --version` 確認。"
        elif verified is not None and version != verified:
            if version.partition(".")[0] != verified.partition(".")[0]:
                capabilities = frozenset()
                problem = (
                    f"{provider} 目前是 {version}，和驗證過的 {verified} 主版號不同，所以停用。"
                    f"請改裝 {verified}，或更新 Agent Org。"
                )
            else:
                offline = getattr(adapter, "offline_contract", None)
                capabilities = capabilities & frozenset(offline() if offline else ())
                if Capability.RUN_HEADLESS not in capabilities:
                    problem = (
                        f"{provider} 目前是 {version}，少了 Agent Org 需要的參數，所以停用。"
                        f"請改裝驗證過的 {verified}，或更新 Agent Org。"
                    )
        capabilities = frozenset(
            item
            for item in capabilities
            if (provider, version, item) not in self.degraded
        )
        states = {
            item.value: "ok" if item in capabilities else "unknown"
            for item in adapter.capabilities
        }
        major_mismatch = bool(
            version is not None
            and verified is not None
            and version.partition(".")[0] != verified.partition(".")[0]
        )
        states["version"] = (
            "unknown"
            if version is None
            else (
                "changed"
                if major_mismatch or (verified and version != verified and capabilities < adapter.capabilities)
                else "ok"
            )
        )
        accounts = self.state.accounts(provider) if version is not None else []
        if version is not None and all(account["profile"] != "default" for account in accounts):
            accounts.append({"profile": "default"})
        profiles = []
        for account in accounts:
            if cancelled():
                return []
            profile = account["profile"]
            if profile != "default" and Capability.CONFIG_DIR not in capabilities:
                continue
            directory = profile_directory(self.config.runtime_root, provider, profile)
            if Capability.AUTH_STATUS in capabilities:
                try:
                    status = adapter.auth_status(config_dir=directory)
                except _PROBE_FAILURES:
                    status = None
                if status is None:
                    states["auth_status"] = "unknown"
                # A probe that could not tell does not replace what the last one found.
                if status is not None or account.get("auth_status") not in ("ok", "expired"):
                    self.state.auth(provider, profile, directory, status)
                if status is False or (status is None and account.get("auth_status") == "expired"):
                    self._request_login(provider, profile)
                elif status is True:
                    self._resolve_login(provider, profile)
            elif profile == "default" and "auth_status" not in account:
                self.state.auth(provider, profile, directory, None)
            if Capability.QUOTA_SNAPSHOT in capabilities:
                profiles.append(profile)
        self.enabled[provider] = version, capabilities
        if problem:
            self.problems[provider] = problem
        else:
            self.problems.pop(provider, None)
        # Written last, because its time says how old the whole probe is.
        self.state.adapter_report(provider, version, verified, states)
        return profiles

    def _refresh_quota(
        self, adapter: Adapter, profiles: list[str], cancelled: Callable[[], bool]
    ) -> None:
        provider = adapter.provider
        manifest = getattr(adapter, "manifest", {})
        for profile in profiles:
            if cancelled():
                return
            directory = profile_directory(self.config.runtime_root, provider, profile)
            # A run may find the quota used up while this slow probe is still reading it.
            asked = time()
            try:
                observations = adapter.quota_snapshot(config_dir=directory)
            except _PROBE_FAILURES:
                observations = ()
            probe = manifest.get("capabilities", {}).get("quota_snapshot", {})
            if isinstance(probe, dict) and "cmd" in probe and not observations:
                self.state.adapter_report(
                    provider, self.enabled[provider][0],
                    _version_number(manifest.get("verified_with")), {"quota_snapshot": "unknown"},
                )
            self.state.quota(
                provider,
                profile,
                observations,
                source="probe",
                low_at=self.config.quota_low_at,
                observed_at=asked,
            )

    def unavailable(self, providers: Iterable[str], retry_at: float | None = None) -> str:
        """Say why none of these probed CLIs can take work, and what to do about it."""
        reasons = []
        for provider in providers:
            accounts = self.state.accounts(provider)
            if problem := self.problems.get(provider):
                reasons.append(problem)
            elif provider in self.enabled and all(row["auth_status"] != "ok" for row in accounts):
                reasons.append(f"{provider} 還沒登入或登入已失效，請到帳號頁登入。")
        if retry_at is not None:
            reasons.append(f"額度用完，預計 {strftime('%m/%d %H:%M', localtime(retry_at))} 之後恢復。")
        return "目前沒有可用的服務。" + (
            "\n" + "\n".join(f"- {reason}" for reason in reasons) if reasons
            else "請到帳號頁確認登入狀態，並到職位頁確認服務與模型設定。"
        )

    def select(
        self,
        role: dict[str, Any],
        card: Card,
        cwd: Path,
        *,
        first_lane_run: bool = False,
        review_avoid: tuple[set[str], set[str]] | None = None,
        human_lane: str | None = None,
        human_profile: str | None = None,
        human_session: tuple[str, ...] | None = None,
    ) -> tuple[Route | None, float | None]:
        routing, settings = role["routing"], role["session"]
        tier = card.get("model_tier", routing["model_tier"])
        preferences = (routing["preferred_cli"], routing["fallback_cli"])
        allowed = set(routing["allowed_cli"])
        reviewing = review_avoid is not None
        reuse = settings["reuse"]
        lane = (
            card.get("lane_id")
            if self.config.lane_reuse and not reviewing and reuse != "none"
            else None
        )
        parent_lane = lane.rpartition("/")[0] if lane else ""
        if not reviewing and card.get("provider_pref"):
            allowed.intersection_update(card["provider_pref"])
        access = set(role["tools"]["allow"]) - set(role["tools"]["deny"])
        commits, write = (False, False) if reviewing else _delivery(role, card)
        used_providers, used_models = review_avoid or (set(), set())
        records = provider_records(self.config.runtime_root)
        available = []
        blocked_until = []
        now = time()
        for provider in (*PROVIDERS, "fake"):
            if provider not in allowed and (
                provider != "fake" or (human_lane is not None and card.get("provider_pref"))
            ):
                continue
            if provider != "fake" and provider not in self.enabled:
                continue
            adapter = self.registry.get(provider)
            if adapter is None or adapter.provider != provider:
                continue
            version, caps = self.enabled.get(provider, (None, adapter.capabilities))
            if not {Capability.RUN_HEADLESS, Capability.SET_CWD} <= caps:
                continue
            unscoped = Capability.WORKSPACE_WRITE_SANDBOX not in caps
            if unscoped and write and not routing.get("allow_unscoped_writes", False):
                continue
            if unscoped and not write and Capability.READ_ONLY not in caps:
                continue
            # Low tier work needs no source checked, so a CLI that can only search may take it.
            if not reviewing and "web" in access and tier != "low" and not reads_web_pages(adapter):
                continue
            model = resolve_model(
                self.models.get(provider, {}).get(tier),
                routing.get("models", {}).get(provider, {}),
                self.quota_groups.get(provider, {}),
                effort_supported=supports_effort(adapter),
            )
            if provider != "fake" and model is None:
                continue
            # A degraded MCP contract may not be silently substituted for a normally MCP-capable CLI.
            if (
                not reviewing
                and Capability.MCP_STDIO in adapter.capabilities
                and Capability.MCP_STDIO not in caps
            ):
                continue
            accounts = [
                item for item in records["profiles"] if item["provider"] == provider
            ]
            if provider == "fake" and not accounts:
                accounts = [{"profile": "default", "auth_status": "ok"}]
            for account in accounts:
                profile = account["profile"]
                if human_lane is not None and (
                    account["auth_status"] != "ok"
                    or (human_profile is not None and profile != human_profile)
                ):
                    continue
                if account["auth_status"] == "expired":
                    continue
                if profile != "default" and Capability.CONFIG_DIR not in caps:
                    continue
                directory = profile_directory(
                    self.config.runtime_root, provider, profile
                )
                quota_group = model.quota_group if model else None
                rows = capacity_windows(
                    records["provider_status"], provider, profile, quota_group, now
                )
                exhausted = [
                    row["resets_at"] or row["observed_at"] + QUOTA_RECHECK_SECONDS
                    for row in rows
                    if row["state"] == "exhausted"
                ]
                if exhausted:
                    blocked_until.append(max(exhausted))
                    continue
                remaining = [
                    row["remaining"] for row in rows if row["remaining"] is not None
                ]
                headroom = min(remaining, default=-1.0)
                key = (
                    SessionKey(
                        role["id"],
                        role["version"],
                        provider,
                        profile,
                        model.name if model else "",
                        human_lane or (lane_session_id(lane) if lane else f"task:{card['id']}"),
                    )
                    if not reviewing
                    and (
                        human_lane is not None or reuse == "task"
                        or (self.config.lane_reuse and reuse == "lane")
                    )
                    else None
                )
                saved = (
                    self.state.session(key)
                    if key and caps.intersection({Capability.RESUME, Capability.FORK})
                    else None
                )
                resume = bool(
                    saved
                    and (human_lane is None or (key is not None and key.values() == human_session))
                    and Capability.RESUME in caps
                    and saved.fresh(
                        settings["max_idle_seconds"], None if lane else cwd, now=now
                    )
                    and saved.compactions < settings["rotate_after_compactions"]
                )
                fork_parent = (
                    replace(key, lane_id=lane_session_id(parent_lane))
                    if key
                    and parent_lane
                    and first_lane_run
                    and Capability.FORK in caps
                    and (saved is None or saved.last_used_at is None)
                    else None
                )
                parent = self.state.session(fork_parent) if fork_parent else None
                fork = bool(
                    parent and parent.fresh(settings["max_idle_seconds"], None, now=now)
                )
                rank = (
                    provider in used_providers,
                    not model or model.name in used_models if reviewing else False,
                    provider == "fake",
                    not resume,
                    not fork,
                    account["auth_status"] != "ok",
                    preferences.index(provider)
                    if provider in preferences
                    else len(preferences),
                    -headroom,
                    provider,
                    profile,
                )
                available.append(
                    (
                        rank,
                        Route(
                            adapter,
                            caps,
                            profile,
                            directory,
                            model,
                            key,
                            version,
                            not write and Capability.READ_ONLY in caps,
                            not commits,
                            bool(lane or human_lane),
                            fork_parent,
                        ),
                    )
                )
        if available:
            return min(available, key=lambda pair: pair[0])[1], None
        return None, min(blocked_until, default=None)

    def hold_reason(self, role: dict[str, Any], card: Card) -> str | None:
        """Explain why select() found no route when no quota window is exhausted."""
        routing = role["routing"]
        allowed = set(routing["allowed_cli"])
        if card.get("provider_pref"):
            allowed.intersection_update(card["provider_pref"])
        if _delivery(role, card)[1] and not routing.get("allow_unscoped_writes", False):
            for provider in allowed:
                if provider not in self.enabled:
                    continue
                _, caps = self.enabled[provider]
                if (
                    {Capability.RUN_HEADLESS, Capability.SET_CWD} <= caps
                    and Capability.WORKSPACE_WRITE_SANDBOX not in caps
                ):
                    return "needs_unscoped_writes"
        return "no_eligible_cli"

    def _resolve_login(self, provider: str, profile: str) -> None:
        """Close the login request once the account works again."""
        if self.store is None:
            return
        card_id = f"provider-login-{provider}-{profile}"
        card = self.store.get(card_id)
        if card is not None and card["state"] in ("queued", "blocked"):
            try:
                self.store.resolve_card(card_id, by="provider-probe")
            except InvalidTransition:
                pass  # Another process closed it first.

    def _request_login(self, provider: str, profile: str) -> None:
        if self.store is None:
            return
        card_id = f"provider-login-{provider}-{profile}"
        existing = self.store.get(card_id)
        if existing is not None:
            if existing["state"] in ("done", "cancelled"):
                try:
                    self.store.reopen_card(card_id, reason="login_expired")
                except InvalidTransition:
                    pass  # Another process reopened it first.
            return
        card: Card = {
            "id": card_id,
            "title": f"需要人類：重新登入 {provider}/{profile}",
            "description": f"請從帳號頁重新登入，或執行 `org login {provider} --profile {profile}`。",
            "acceptance": [f"{provider}/{profile} 的登入狀態恢復為 ok。"],
            "kind": "human_action",
            "project": "agent-org",
            "role_id": "orchestrator",
            "scope": {"paths": []},
            "labels": ["needs-human", "provider-auth"],
            "context": {"related_cards": [], "lessons": []},
        }
        try:
            self.store.create_card(card)
        except sqlite3.IntegrityError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY:
                raise

    def observe(
        self, route: Route, run_id: str, result: RunResult, *, retry_at: float
    ) -> None:
        provider = route.adapter.provider
        if result.error == RunError.AUTH:
            self.state.auth(provider, route.profile, route.config_dir, False)
            self._request_login(provider, route.profile)
        observations = result.quota
        if result.error == RunError.QUOTA and not any(
            value.exhausted or value.remaining == 0 for value in observations
        ):
            group = route.model.quota_group if route.model else None
            observations += (
                Quota(f"{group}-run-limit" if group else "run-limit", 0, retry_at),
            )
        self.state.quota(
            provider,
            route.profile,
            observations,
            source=f"run:{run_id}",
            low_at=self.config.quota_low_at,
        )
        if result.unknown_capabilities:
            self.degraded.update(
                (provider, route.cli_version, cap)
                for cap in result.unknown_capabilities
            )
            self.state.adapter_report(
                provider,
                route.cli_version,
                _version_number(
                    getattr(route.adapter, "manifest", {}).get("verified_with")
                ),
                {cap.value: "unknown" for cap in result.unknown_capabilities},
            )
