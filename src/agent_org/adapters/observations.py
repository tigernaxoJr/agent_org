"""Normalize the CLI quota observations without retaining raw account metadata."""

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from agent_org.adapters.base import Quota

# A bucket with a prefix counts only for the models of that quota group in providers.yaml.
_BUCKETS = {
    "primary": "5h",
    "secondary": "7d",
    "five_hour": "5h",
    "seven_day": "7d",
    "seven_day_overage_included": "7d",
    "seven_day_opus": "opus-7d",
    "seven_day_sonnet": "sonnet-7d",
}
_MINUTES = {300: "5h", 10080: "7d"}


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
        reported = payload.get("unifiedWindows") or payload
        if not isinstance(reported, dict):
            continue
        found = {}
        for key, name in _BUCKETS.items():
            value = reported.get(key)
            if not isinstance(value, dict):
                continue
            minutes = value.get("window_minutes")
            if quota := _window(_MINUTES.get(minutes, name) if isinstance(minutes, int) else name, value):
                found[quota.bucket] = quota
        # The fields beside the windows say how the service answered this request, and because of
        # which window. One without a bucket of its own counts for the whole account.
        quota = _window(_BUCKETS.get(str(payload.get("rateLimitType")), "all"), payload)
        if quota and (quota.exhausted or not found):
            if quota.resets_at is None and quota.bucket in found:
                quota = replace(quota, resets_at=found[quota.bucket].resets_at)
            found[quota.bucket] = quota
        windows |= found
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
