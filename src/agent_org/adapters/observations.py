"""Normalize the CLI quota observations without retaining raw account metadata."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from agent_org.adapters.base import Quota


def _epoch(value: object) -> float | None:
    if isinstance(value, (float, int)) and not isinstance(value, bool):
        return float(value)
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            return stamp.timestamp() if stamp.tzinfo else None
        except (ValueError, OverflowError):
            pass
    return None


def _window(bucket: str, value: dict[str, Any]) -> Quota | None:
    remaining = value.get("remaining_fraction")
    if remaining is None:
        utilization = value.get("utilization")
        if isinstance(utilization, (float, int)) and not isinstance(utilization, bool):
            remaining = 1 - utilization
        elif isinstance(value.get("used_percent"), (float, int)):
            remaining = 1 - value["used_percent"] / 100
    reset = _epoch(
        value.get("resets_at", value.get("resetsAt", value.get("reset_time")))
    )
    exhausted = value.get("status") in ("rejected", "exhausted", "blocked")
    if isinstance(remaining, bool) or not isinstance(remaining, (float, int)):
        remaining = None
    return (
        Quota(bucket, remaining, reset, exhausted)
        if (remaining is not None or reset is not None or exhausted)
        else None
    )


def rate_windows(records: list[dict[str, Any]]) -> tuple[Quota, ...]:
    windows: dict[str, Quota] = {}
    for record in records:
        if record.get("type") == "rate_limit_event":
            payload = record.get("rate_limit_info", record.get("rateLimitInfo", record))
        elif record.get("type") == "event_msg":
            event = record.get("payload")
            if not isinstance(event, dict) or event.get("type") != "token_count":
                continue
            payload = event.get("rate_limits")
        else:
            continue
        if not isinstance(payload, dict):
            continue
        reported = payload.get("unifiedWindows", payload)
        if not isinstance(reported, dict):
            continue
        for key, name in (
            ("primary", "5h"),
            ("secondary", "7d"),
            ("five_hour", "5h"),
            ("seven_day", "7d"),
        ):
            value = reported.get(key)
            if isinstance(value, dict) and (quota := _window(name, value)):
                windows[name] = quota
        if not windows and (quota := _window("all", payload)):
            windows["all"] = quota
    return tuple(windows.values())


def grouped_windows(records: Sequence[object]) -> tuple[Quota, ...]:
    windows: dict[str, Quota] = {}

    def visit(node: object, trail: str = "") -> None:
        if isinstance(node, list):
            for child in node:
                visit(child, trail)
        if not isinstance(node, dict):
            return
        hint = " ".join(
            [
                trail,
                *(
                    str(node.get(key, ""))
                    for key in ("name", "group", "id", "model", "window", "period")
                ),
            ]
        ).lower()
        group = (
            "gemini"
            if "gemini" in hint
            else (
                "third_party"
                if any(word in hint for word in ("claude", "gpt", "third"))
                else ""
            )
        )
        period = (
            "weekly"
            if any(word in hint for word in ("week", "7d"))
            else (
                "5h"
                if any(word in hint for word in ("5h", "five_hour", "5 hour"))
                else ""
            )
        )
        if group and period and (quota := _window(f"{group}-{period}", node)):
            windows[quota.bucket] = quota
        for key, child in node.items():
            if isinstance(child, (list, dict)):
                visit(child, f"{hint} {key}")

    for record in records:
        visit(record)
    return tuple(windows.values())
