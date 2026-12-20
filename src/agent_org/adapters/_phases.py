"""Locate the first file edit in provider events and allocate measured usage."""

from collections.abc import Callable, Mapping
from dataclasses import fields, replace
from datetime import datetime
from math import isfinite
from typing import Any

from agent_org.adapters.base import PhaseSplit, RunResult, Usage

_EDIT_TOOLS = {
    "apply_patch",
    "edit",
    "file_change",
    "multiedit",
    "notebookedit",
    "replace",
    "replace_file_content",
    "write",
    "write_file",
}


def _timestamp(event: Mapping[str, Any]) -> float | None:
    value = event.get("timestamp")
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and isfinite(value)
    ):
        return float(value)
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            return stamp.timestamp() if stamp.tzinfo else None
        except (OSError, OverflowError, ValueError):
            pass
    return None


def _sum(usage: list[Usage]) -> Usage | None:
    if not usage:
        return None
    return Usage(
        **{
            field.name: sum(values) if None not in values else None
            for field in fields(Usage)
            if (values := [getattr(item, field.name) for item in usage])
        }
    )


def _codex_boundary(
    events: list[dict[str, Any]],
    observed_at: float,
) -> PhaseSplit:
    started = {}
    steps = []
    for event in events:
        item = event.get("item")
        if not isinstance(item, dict):
            continue
        if event.get("type") == "item.started":
            if isinstance(item.get("id"), str):
                started[item["id"]] = event
        elif event.get("type") == "item.completed":
            steps.append((event, item))
    for i, (event, item) in enumerate(steps):
        if (
            item.get("type") == "file_change"
            and item.get("changes")
            and item.get("status") in (None, "completed")
        ):
            item_id = item.get("id")
            first = started.get(item_id, {}) if isinstance(item_id, str) else {}
            return PhaseSplit(
                "estimated",
                _timestamp(first) or _timestamp(event) or observed_at,
                fraction_before=i / len(steps),
            )
    if any(
        item.get("type") == "command_execution"
        or item.get("type") == "mcp_tool_call"
        and item.get("server") != "org"
        for _, item in steps
    ):
        return PhaseSplit()
    return PhaseSplit("exact")


def codex_meter(
    events: list[dict[str, Any]],
    rollout: list[dict[str, Any]],
    parse_usage: Callable[[dict[str, Any]], Usage | None],
    started_at: float,
    observed_at: float,
) -> PhaseSplit:
    split = _codex_boundary(events, observed_at)
    if split.first_edit_at is None:
        return split
    # A rollout can include older turns. Only use samples from a turn started by this call.
    before: list[Usage] = []
    active = False
    last_total = None
    boundary = None
    for event in rollout:
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if event.get("type") == "event_msg" and kind in (
            "task_started",
            "turn_started",
        ):
            start = _timestamp(event)
            active = start is not None and start >= started_at
            before = []
            last_total = None
            boundary = None
        if not active:
            continue
        if (
            event.get("type") == "response_item"
            and kind in ("custom_tool_call", "function_call")
            and payload.get("name") == "apply_patch"
            and boundary is None
        ):
            boundary = _timestamp(event) or split.first_edit_at
        info = payload.get("info") if kind == "token_count" else None
        if boundary is None and isinstance(info, dict):
            total = info.get("total_token_usage")
            last = info.get("last_token_usage")
            if (
                isinstance(total, dict)
                and total != last_total
                and isinstance(last, dict)
            ):
                if sample := parse_usage(last):
                    before.append(sample)
                last_total = total
    if boundary is not None:
        return replace(split, before=_sum(before), first_edit_at=boundary)
    return split


def claude_meter(
    events: list[dict[str, Any]],
    parse_usage: Callable[[dict[str, Any]], Usage | None],
    observed_at: float,
) -> PhaseSplit:
    steps: dict[str, tuple[float | None, Usage | None, list[dict[str, Any]]]] = {}
    failed: set[str] = set()
    for i, event in enumerate(events):
        message = event.get("message")
        if not isinstance(message, dict):
            continue
        raw_content = message.get("content")
        content = (
            [item for item in raw_content if isinstance(item, dict)]
            if isinstance(raw_content, list)
            else []
        )
        if event.get("type") == "assistant":
            message_id = message.get("id")
            key = message_id if isinstance(message_id, str) else f"event:{i}"
            stamp, usage, tools = steps.get(key, (None, None, []))
            raw_usage = message.get("usage")
            sample = parse_usage(raw_usage) if isinstance(raw_usage, dict) else None
            tools.extend(item for item in content if item.get("type") == "tool_use")
            steps[key] = (stamp or _timestamp(event), sample or usage, tools)
        elif event.get("type") == "user":
            failed.update(
                item["tool_use_id"]
                for item in content
                if item.get("type") == "tool_result"
                and item.get("is_error") is True
                and isinstance(item.get("tool_use_id"), str)
            )
    before: list[Usage] = []
    unknown_tools = False
    for i, (stamp, usage, tools) in enumerate(steps.values()):
        if usage is not None:
            before.append(usage)
        for tool in tools:
            tool_id, name = tool.get("id"), tool.get("name")
            if (
                isinstance(tool_id, str)
                and tool_id in failed
                or not isinstance(name, str)
            ):
                continue
            if name.lower() in _EDIT_TOOLS:
                # The model generates the tool invocation before the tool writes.
                step = i + 1
                return PhaseSplit(
                    "estimated",
                    stamp or observed_at,
                    _sum(before) if len(before) == step else None,
                    step / len(steps),
                )
            if name in ("Bash", "Agent", "Task") or (
                name.startswith("mcp__") and not name.startswith("mcp__org__")
            ):
                unknown_tools = True
    # The single JSON result format has no tool trace.
    has_stream = bool(steps) or any(
        event.get("type") == "system" and event.get("subtype") == "init"
        for event in events
    )
    return PhaseSplit("exact") if has_stream and not unknown_tools else PhaseSplit()


def with_phase_usage(
    result: RunResult,
    usage: Usage | None,
    *,
    handoff: Usage | None = None,
) -> RunResult:
    split = result.phase_split
    if split.method == "unavailable":
        return result
    if usage is None or usage == Usage():
        return replace(
            result,
            exploration_usage=None,
            modification_usage=None,
            phase_split=replace(split, method="unavailable"),
        )
    explore, modify = {}, {}
    for field in fields(Usage):
        value = getattr(usage, field.name)
        sample = getattr(split.before, field.name, None)
        before = None
        if value is not None:
            before = (
                sample
                if sample is not None and sample <= value
                else round(value * split.fraction_before)
            )
        extra = getattr(handoff, field.name, 0)
        explore[field.name] = (
            before + extra if before is not None and extra is not None else None
        )
        modify[field.name] = value - before if before is not None else None
    return replace(
        result,
        exploration_usage=Usage(**explore),
        modification_usage=Usage(**modify),
    )
