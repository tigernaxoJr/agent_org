"""Execute sessions with persistent usage accounting."""

from collections.abc import Mapping, Sequence
from dataclasses import fields, replace
from pathlib import Path
from time import time

from agent_org.adapters._phases import with_phase_usage
from agent_org.adapters.base import Capability, RunError, RunRequest, RunResult, Usage
from agent_org.runner.providers import Route
from agent_org.state import Session


def _delta(
    result: RunResult, request: RunRequest, previous: Usage | None
) -> Usage | None:
    total = result.usage_cumulative
    if total is None:
        return result.usage
    if request.session_id is None:
        return total
    expected_session = (
        result.forked
        and result.session_id is not None
        and result.session_id != request.session_id
        if request.fork
        else result.session_id == request.session_id
    )
    if previous is None or not expected_session:
        return None
    counters = {}
    for field in fields(Usage):
        old, new = getattr(previous, field.name), getattr(total, field.name)
        counters[field.name] = (
            new - old if old is not None and new is not None and new >= old else None
        )
    return Usage(**counters)


def _sum(first: Usage | None, second: Usage | None) -> Usage:
    values = {}
    for field in fields(Usage):
        a, b = getattr(first, field.name, None), getattr(second, field.name, None)
        values[field.name] = a + b if a is not None and b is not None else None
    return Usage(**values)


def execute_session(
    route: Route,
    request: RunRequest,
    saved: Session | None,
    *,
    max_idle: int,
    rotate_after: int,
    tools: Mapping[str, Sequence[str]],
    directory: Path,
    parent: Session | None = None,
    private_handoff: bool = False,
    fallback_handoff: str = "",
) -> tuple[RunResult, Session | None]:
    previous = (
        saved
        if saved
        and saved.fresh(max_idle, None if route.lane_reuse else request.cwd)
        and Capability.RESUME in route.capabilities
        else None
    )
    handoff = saved.handoff if saved else None
    handoff_usage = None
    extra_call = False
    if previous and previous.compactions >= rotate_after:
        followup = replace(
            request,
            session_id=previous.session_id,
            mcp_cmd=(),
            on_text=None,
            allow_outbox=False,
            prompt="Write a concise handoff for a new session. Include progress, TODOs, decisions and artifact paths. Do not modify files or use tools.",
        )
        summary = route.adapter.run_headless(
            followup, tools={"allow": [], "deny": list(tools["allow"])}
        )
        extra_call = True
        handoff_usage = _delta(summary, followup, previous.usage_cumulative)
        if summary.error in {RunError.AUTH, RunError.QUOTA, RunError.SESSION_BUSY}:
            return with_phase_usage(summary, handoff_usage), None
        content = summary.message or ("" if private_handoff else summary.stdout)
        if summary.exit_code == 0 and content.strip():
            handoff = content.strip()[-12000:]
            if not private_handoff:
                directory.mkdir(parents=True, exist_ok=True)
                (directory / "handoff.txt").write_text(
                    handoff, encoding="utf-8", errors="replace"
                )
        else:
            handoff = handoff or fallback_handoff
        if request.token_budget is not None and handoff_usage:
            budget = request.token_budget - sum(
                getattr(handoff_usage, field.name) or 0 for field in fields(Usage)
            )
            if budget <= 0:
                result = RunResult(
                    1,
                    stderr="Token budget spent obtaining the session handoff",
                    usage=handoff_usage,
                    phase_split=summary.phase_split,
                )
                return with_phase_usage(result, handoff_usage), Session(
                    None, None, None, None, 0, handoff
                )
            request = replace(request, token_budget=budget)
        previous = None
    if previous:
        request = replace(request, session_id=previous.session_id)
    elif parent:
        request = replace(request, session_id=parent.session_id, fork=True)
    elif handoff:
        request = replace(
            request,
            prompt=f"{request.prompt}\n## Previous session handoff\n\n{handoff}\n",
            shortenable=(*request.shortenable, handoff),
        )
    result = route.adapter.run_headless(request, tools=tools)
    if request.fork and (
        not result.forked
        or result.session_id is None
        or result.session_id == request.session_id
    ):
        if result.exit_code == 0 and result.error is None:
            result = replace(
                result,
                exit_code=1,
                stderr="Adapter did not return a distinct forked session",
                error=RunError.OTHER,
            )
        result = replace(result, forked=False, session_id=None)
    baseline = parent if request.fork else previous
    usage = _delta(result, request, baseline.usage_cumulative if baseline else None)
    result = with_phase_usage(
        result, usage, handoff=(handoff_usage or Usage()) if extra_call else None
    )
    if extra_call:
        usage = _sum(handoff_usage, usage)
    update = None
    if result.error not in {RunError.AUTH, RunError.QUOTA, RunError.SESSION_BUSY}:
        same = bool(previous and result.session_id == previous.session_id)
        update = Session(
            result.session_id if not request.fork or result.forked else None,
            str(request.cwd),
            time(),
            result.usage_cumulative,
            (previous.compactions if same and previous else 0) + result.compactions,
            handoff if not result.session_id and not private_handoff else None,
        )
    elif previous and result.error != RunError.SESSION_BUSY:
        # A failed call can omit tokens. Its successor cannot measure a valid difference.
        update = replace(previous, usage_cumulative=result.usage_cumulative)
    return replace(result, usage=usage), update
