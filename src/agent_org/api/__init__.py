"""Shared read-only views for the CLI, MCP and future UI."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from threading import Lock
from time import time
from typing import Any, Literal, cast

import yaml
from jsonschema import ValidationError
from yaml import YAMLError

from agent_org.adapters.base import Capability, ModelOption
from agent_org.adapters.registry import PROVIDERS, AdapterRegistry, default_registry
from agent_org.board import Board, Card, State
from agent_org.config import read_yaml
from agent_org.runner.prompt import load_skills
from agent_org.runner.providers import (
    capacity_windows,
    load_model_catalog,
    load_models,
    resolve_model,
    supports_effort,
)
from agent_org.settings import SettingsStore, role_folders, role_revision, roles_dirs
from agent_org.state import QUOTA_RECHECK_SECONDS, provider_records
from agent_org.validation import validate_role

STATES: tuple[State, ...] = ("queued", "claimed", "in_review", "done", "blocked", "cancelled")


def get_card(store: Board, card_id: str) -> Card | None:
    card = store.get(card_id)
    return card and {**card, "waiting_for": store.waiting_for(card_id)}


def active_runs(store: Board, *, now: float | None = None) -> list[dict[str, Any]]:
    now = time() if now is None else now
    return [
        {
            **{
                key: row[key]
                for key in (
                    "card_id",
                    "run_id",
                    "state",
                    "role_id",
                    "provider",
                    "profile",
                    "model",
                    "phase",
                )
            },
            "started_at": row["claimed_at"],
            "elapsed_seconds": max(0.0, now - row["claimed_at"]),
        }
        for row in store.active_runs()
    ]


def board(store: Board, *, done_limit: int | None = 50) -> dict[str, Any]:
    """Every unfinished card and the last finished ones. counts covers all cards."""
    groups: dict[State, list[Card]] = {state: [] for state in STATES}
    for card in store.board_cards(done_limit=done_limit):
        groups[card["state"]].append(card)
    return {
        "cards": groups,
        "counts": store.card_counts(),
        "active_runs": active_runs(store),
        "chat_since": store.chat_running_since(),
        "stopped": store.is_stopped(),
        "review_enabled": store.review_enabled(),
    }


def card_history(store: Board, card_id: str) -> dict[str, Any]:
    card = get_card(store, card_id)
    transitions = store.history(card_id)
    if card is not None:
        card["merged_sha"] = next(
            (
                event["merged_sha"]
                for event in reversed(transitions)
                if event["to_state"] == "done" and event.get("merged_sha")
            ),
            None,
        )
        card["can_accept"] = store.can_accept(card_id)
    return {
        "card": card,
        "transitions": transitions,
        "runs": store.runs_for_card(card_id),
    }


def roles(root: Path, config_path: Path | None = None) -> list[dict[str, Any]]:
    """Every role of the org, as its role.yaml describes it, with the orchestrator first."""
    rows = []
    for role_id, folder in role_folders(root, config_path).items():
        try:
            role = cast(dict[str, Any], read_yaml(folder / "role.yaml"))
            row = {key: role[key] for key in ("title", "capabilities", "version", "status")}
            row |= {key: role["routing"][key] for key in ("model_tier", "preferred_cli")}
        except (OSError, KeyError, TypeError, ValueError, YAMLError):
            # One broken file must not hide the other roles. role_routing says what is wrong with it.
            row = {"title": role_id, "capabilities": [], "version": None, "status": "invalid",
                   "model_tier": None, "preferred_cli": None}
        rows.append({"id": role_id, **row, "path": folder})
    return sorted(rows, key=lambda row: row["id"] != "orchestrator")


def shipped_version(root: Path, entry: dict[str, Any], config_path: Path | None = None) -> str | None:
    """The version that came with the program after the person changed this role, if there is one."""
    _, shipped = roles_dirs(root, config_path)
    path = shipped / entry["id"] / "role.yaml"
    if entry["path"].parent == shipped or not path.is_file():
        return None
    version = str(cast(dict[str, Any], read_yaml(path))["version"])
    # The first change of version 7 is saved as 7.1; see roles_admin.changed_version.
    return None if str(entry["version"]).rpartition(".")[0] == version else version


def _settings_store(root: Path, config_path: Path | None) -> SettingsStore:
    return SettingsStore.for_config(config_path or root / "runner" / "config.yaml")


def _apply_routing(role: dict[str, Any], override: dict[str, Any] | None) -> dict[str, Any]:
    if not override:
        return role
    merged = {**role, "routing": {**role["routing"], **override}}
    validate_role(merged)
    return merged


def role_definition(
    root: Path, entry: dict[str, Any], *, config_path: Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    path = (entry["path"] / "role.yaml").resolve()
    if path.parent != entry["path"]:
        raise ValueError("Role package is outside roles/")
    definition = read_yaml(path)
    validate_role(definition)
    role = cast(dict[str, Any], definition)
    if role["id"] != entry["id"]:
        raise ValueError(f"The role in the folder {entry['id']} has the id {role['id']}")
    override = _settings_store(root, config_path).role_routing(role["id"])
    return path, _apply_routing(role, override)


_MODEL_CACHE_SECONDS = 600
_EMPTY_CACHE_SECONDS = 60  # A missing or failing CLI is asked again sooner.
_model_cache: dict[str, tuple[float, tuple[ModelOption, ...]]] = {}
_model_locks = {provider: Lock() for provider in PROVIDERS}
_DEFAULT_EFFORTS = ("low", "medium", "high")


def _listed_models(
    registry: AdapterRegistry, provider: str, refresh: bool,
) -> tuple[ModelOption, ...]:
    before = _model_cache.get(provider)
    with _model_locks[provider]:
        entry = _model_cache.get(provider)
        listed, known = entry or (0.0, ())
        fresh = time() - listed < (_MODEL_CACHE_SECONDS if known else _EMPTY_CACHE_SECONDS)
        # A refresh also accepts what another request fetched while this one waited.
        if fresh and (not refresh or entry is not before):
            return known
        listing = getattr(registry.get(provider), "list_models", None)
        try:
            options = tuple(listing()) if listing else ()
        except (OSError, ValueError, TypeError):
            options = ()
        if options or not (fresh and known):
            _model_cache[provider] = (time(), options)
        return options


def model_options(
    root: Path, observed: dict[str, list[str]], *, refresh: bool = False,
    registry: AdapterRegistry | None = None,
) -> dict[str, Any]:
    """Selectable models per CLI: what the CLI lists, then the tier catalog and observed runs."""
    registry = registry or default_registry()
    catalog = load_models(root / "runner" / "providers.yaml")
    with ThreadPoolExecutor(max_workers=len(PROVIDERS)) as pool:
        listed = dict(zip(
            PROVIDERS, pool.map(lambda cli: _listed_models(registry, cli, refresh), PROVIDERS), strict=True,
        ))
    result = {}
    for cli in PROVIDERS:
        effort = supports_effort(registry.get(cli))
        rows: dict[str, dict[str, Any]] = {}
        # Once a CLI lists efforts for some models, a model without any does not take one.
        unknown = () if any(option.efforts for option in listed[cli]) else _DEFAULT_EFFORTS
        for option in listed[cli]:
            rows[option.name] = {
                "model": option.name, "label": option.label,
                "efforts": list(option.efforts or (unknown if effort else ())),
                "default_effort": option.default_effort,
            }
        # Runs report the full name of an alias that is already listed.
        aliased = {option.resolved for option in listed[cli]}
        extra = [model.name for model in catalog.get(cli, {}).values()]
        extra += [name for name in observed.get(cli, []) if name not in aliased]
        for name in extra:
            rows.setdefault(name, {
                "model": name, "label": None,
                "efforts": list(_DEFAULT_EFFORTS if effort else ()), "default_effort": None,
            })
        result[cli] = {
            "source": "cli" if listed[cli] else "catalog",
            "supports_effort": effort,
            "models": list(rows.values()),
        }
    return result


def role_defaults(root: Path, registry: AdapterRegistry | None = None) -> dict[str, Any]:
    registry = registry or default_registry()
    models = load_models(root / "runner" / "providers.yaml")
    return {
        cli: {
            "supports_effort": (effort_supported := supports_effort(registry.get(cli))),
            "tiers": {
                tier: {"model": model.name, "effort": model.effort if effort_supported else None}
                for tier, model in models.get(cli, {}).items()
            },
        }
        for cli in PROVIDERS
    }


def role_routing(
    root: Path, registry: AdapterRegistry | None = None, *, config_path: Path | None = None,
) -> list[dict[str, Any]]:
    registry = registry or default_registry()
    effort = {cli: supports_effort(registry.get(cli)) for cli in PROVIDERS}
    sandbox = {
        cli: bool(
            (adapter := registry.get(cli)) is not None
            and Capability.WORKSPACE_WRITE_SANDBOX in adapter.capabilities
        )
        for cli in PROVIDERS
    }
    models, groups = load_model_catalog(root / "runner" / "providers.yaml")
    saved = _settings_store(root, config_path).all_role_routing()
    result = []
    for entry in roles(root, config_path):
        row = dict(entry)
        result.append(row)
        try:
            _, definition = role_definition(root, entry, config_path=config_path)
            routing = definition["routing"]
            overrides = routing.get("models", {})
            resolved = {}
            for cli in routing["allowed_cli"]:
                override = overrides.get(cli, {})
                model = resolve_model(
                    models.get(cli, {}).get(routing["model_tier"]), override,
                    groups.get(cli, {}), effort_supported=effort[cli],
                )
                resolved[cli] = {
                    "model": model.name if model else None,
                    "effort": model.effort if model else None,
                    "source": "override" if override.get("model") or (
                        effort[cli] and override.get("effort")
                    ) else "tier",
                }
        except (OSError, KeyError, TypeError, ValueError, ValidationError, YAMLError) as error:
            place = f"{error.json_path}: {error.message}" if isinstance(error, ValidationError) else str(error)
            row["problem"] = f"role.yaml {place}"
            continue
        if entry["id"] in saved:
            row["model_tier"] = routing["model_tier"]
            row["preferred_cli"] = routing["preferred_cli"]
        row.update(
            routing={key: routing[key] for key in (
                "allowed_cli", "preferred_cli", "fallback_cli", "model_tier"
            )} | {
                "models": overrides,
                "allow_unscoped_writes": bool(routing.get("allow_unscoped_writes", False)),
            },
            resolved=resolved,
            supports_effort=effort,
            supports_write_sandbox=sandbox,
        )
    return result


def role_document(root: Path, role_id: str, *, config_path: Path | None = None) -> dict[str, Any] | None:
    """What a role is told and may do, for the person who edits or approves it."""
    entry = next((entry for entry in roles(root, config_path) if entry["id"] == role_id), None)
    if entry is None:
        return None
    path, _ = role_definition(root, entry, config_path=config_path)
    definition = path.read_text(encoding="utf-8")
    role = yaml.safe_load(definition)
    soul_path = path.with_name("soul.md")
    soul = soul_path.read_text(encoding="utf-8") if soul_path.is_file() else ""
    try:
        skills = [
            {"name": skill.name, "description": skill.description, "preload": skill.preload}
            for skill in load_skills(root, role, config_path).values()
        ]
    except (OSError, TypeError, ValueError, YAMLError):
        skills = None
    if skills is not None:
        from agent_org.library import Library  # It reads the roles through this module.

        skills += [
            {"name": item["id"], "description": item["current"]["spec"]["description"], "preload": False, "library": True}
            for item in Library(root, config_path).visible(role_id, None)
        ]
    return {
        "id": role_id, "title": role["title"], "version": role["version"], "status": role["status"],
        "soul": soul, "tools": role["tools"], "skills": skills,
        "revision": role_revision(definition, soul), "shipped_version": shipped_version(root, entry, config_path),
    }


def role_package(
    root: Path, role_id: str, *, config_path: Path | None = None,
) -> tuple[Path, dict[str, Any]]:
    entry = next((entry for entry in roles(root, config_path) if entry["id"] == role_id), None)
    if entry is None:
        raise ValueError(f"Unknown role: {role_id}")
    path, role = role_definition(root, entry, config_path=config_path)
    if role["status"] != "active":
        raise ValueError(f"Role is not active: {role_id}")
    return path.parent, role


def providers(
    runtime_root: Path, *, root: Path | None = None, now: float | None = None
) -> dict[str, Any]:
    now = time() if now is None else now
    data = provider_records(runtime_root)
    for bucket in data["provider_status"]:
        reset = bucket["resets_at"]
        if (reset is not None and reset <= now) or (
            reset is None
            and bucket["state"] == "exhausted"
            and bucket["observed_at"] + QUOTA_RECHECK_SECONDS <= now
        ):
            bucket["remaining"] = None
            bucket["state"] = "unknown"
    models = load_models(root / "runner" / "providers.yaml") if root else {}
    adapters = {
        item["provider"]: item["state"]
        for item in data["adapter_status"]
        if item["capability"] == "run_headless"
    }
    for account in data["profiles"]:
        provider, profile = account["provider"], account["profile"]
        tiers = {}
        for tier, model in models.get(provider, {}).items():
            windows = capacity_windows(
                data["provider_status"], provider, profile, model.quota_group, now
            )
            if (
                account["auth_status"] == "expired"
                or adapters.get(provider) == "unknown"
                or any(row["state"] == "exhausted" for row in windows)
            ):
                state = "unavailable"
            elif (
                account["auth_status"] == "ok"
                and windows
                and all(row["remaining"] is not None for row in windows)
            ):
                state = "available"
            else:
                state = "unknown"
            tiers[tier] = state
        account["tiers"] = tiers
        account["tier_models"] = {
            tier: model.name for tier, model in models.get(provider, {}).items()
        }
    return {
        "profiles": data["profiles"],
        "buckets": data["provider_status"],
        "adapters": data["adapter_status"],
    }


def capacity_summary(runtime_root: Path, *, root: Path | None = None) -> str:
    data = providers(runtime_root, root=root)
    parts = []
    for account in data["profiles"]:
        provider, profile = account["provider"], account["profile"]
        windows = []
        for bucket in data["buckets"]:
            if (bucket["provider"], bucket["profile"]) != (provider, profile):
                continue
            value = (
                f" {bucket['remaining']:.0%}" if bucket["remaining"] is not None else ""
            )
            reset = (
                f" reset={datetime.fromtimestamp(bucket['resets_at'], UTC).isoformat()}"
                if bucket["resets_at"] is not None
                else ""
            )
            windows.append(
                f"{bucket['bucket']}={bucket['state']}{value}{reset}"
                f" ({bucket['source']} at {datetime.fromtimestamp(bucket['observed_at'], UTC).isoformat()})"
            )
        tiers = " ".join(f"{tier}={state}" for tier, state in account["tiers"].items())
        parts.append(
            f"{provider}/{profile} auth={account['auth_status']} {tiers} [{', '.join(windows) or 'unknown'}]"
        )
    return " | ".join(parts) or "unknown"


type UsageGroup = Literal["role", "provider", "date", "phase"]
USAGE_GROUPS = ("role", "provider", "date", "phase")
TOKEN_FIELDS = ("cached_input_tokens", "uncached_input_tokens", "output_tokens")


def usage(
    store: Board,
    group_by: UsageGroup = "date",
    since: float = 0.0,
    *,
    tz: tzinfo | None = None,
) -> list[dict[str, Any]]:
    if group_by not in USAGE_GROUPS:
        raise ValueError("group_by must be role, provider, date or phase")
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for run in store.measured_runs(since):
        if group_by == "phase":
            if run["explore_tokens"] is None and run["modify_tokens"] is None:
                grouped["unavailable"].append(run)
            if run["explore_tokens"] is not None:
                grouped["explore"].append(run["explore_tokens"])
            if run["modify_tokens"] is not None and run["first_edit_at"] is not None:
                grouped["modify"].append(run["modify_tokens"])
            continue
        if group_by == "date":
            key = datetime.fromtimestamp(run["claimed_at"], tz).date().isoformat()
        else:
            key = (
                run["role_id"] if group_by == "role" else run["provider"]
            ) or "unknown"
        grouped[key].append(run)
    output = []
    for key, rows in sorted(grouped.items()):
        totals = {}
        measured = {}
        for name in TOKEN_FIELDS:
            recorded = [row[name] for row in rows if row[name] is not None]
            totals[name] = sum(recorded) if recorded else None
            measured[name] = len(recorded)
        paired = [
            row
            for row in rows
            if all(row[name] is not None for name in TOKEN_FIELDS[:2])
        ]
        hits = sum(row["cached_input_tokens"] for row in paired)
        inputs = hits + sum(row["uncached_input_tokens"] for row in paired)
        output.append(
            {
                "group": key,
                "runs": len(rows),
                **totals,
                "measured_runs": measured,
                "cache_hit_rate": hits / inputs if inputs else None,
            }
        )
    return output
