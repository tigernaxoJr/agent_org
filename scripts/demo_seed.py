"""Seed a throwaway org root and runtime with demo data for the status UI.

Usage:
    uv run python scripts/demo_seed.py [DEMO_DIR]
    uv run org ui --root DEMO_DIR/org

DEMO_DIR defaults to ../agent_org-ui-demo next to this repo. It must be outside
the system temporary directories (see config.load_config). Existing demo data
in DEMO_DIR is replaced.
"""

import shutil
import sys
from pathlib import Path
from random import Random
from time import time
from uuid import uuid4

import yaml

import agent_org.board as board_module
import agent_org.state as state_module
from agent_org.adapters.base import Quota
from agent_org.board import Board, RunLog
from agent_org.config import load_config
from agent_org.state import RuntimeState

REPO = Path(__file__).resolve().parents[1]
NOW = time()
MINUTE, HOUR, DAY = 60, 3600, 86400


class Clock:
    """Board and runtime state read time() from their modules; the demo moves it."""

    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now

    def at(self, ago: float) -> None:
        self.now = NOW - ago

    def advance(self, seconds: float) -> None:
        self.now += seconds


clock = Clock()
board_module.time = clock  # type: ignore[attr-defined]
state_module.time = clock  # type: ignore[attr-defined]
rng = Random(7)

ROLES = [
    {"id": "orchestrator", "version": "1", "status": "active", "model_tier": "medium", "preferred_cli": "codex"},
    {"id": "backend-dev", "version": "3", "status": "active", "model_tier": "high", "preferred_cli": "codex"},
    {"id": "frontend-dev", "version": "2", "status": "active", "model_tier": "medium", "preferred_cli": "claude"},
    {"id": "reviewer", "version": "1", "status": "active", "model_tier": "medium", "preferred_cli": "claude"},
    {"id": "docs-writer", "version": "1", "status": "draft", "model_tier": "low", "preferred_cli": "agy"},
]
MODELS = {
    ("codex", "high"): "gpt-6.2-sol",
    ("codex", "medium"): "gpt-6.2-sol",
    ("codex", "low"): "gpt-6.1-terra",
    ("claude", "high"): "opus",
    ("claude", "medium"): "sonnet",
    ("claude", "low"): "haiku",
    ("agy", "medium"): "gemini-4-neon-medium",
}


def card(card_id: str, role: str, project: str, tier: str, kind: str = "task") -> dict:
    return {
        "id": card_id,
        "title": f"Demo card {card_id}",
        "description": "Demo data for the status UI.",
        "acceptance": ["Demo acceptance."],
        "kind": kind,
        "project": project,
        "role_id": role,
        "model_tier": tier,
        "scope": {"paths": ["src/**"]},
        "labels": ["demo"],
        "context": {"related_cards": [], "lessons": []},
    }


def lesson(card_id: str) -> dict:
    return {
        "summary": "Run the full test suite before submitting.",
        "applies_to": {"paths": ["src/**"], "labels": ["demo"]},
        "source_card": card_id,
    }


def usage(tier: str) -> dict:
    scale = {"high": 2.0, "medium": 1.0, "low": 0.45}[tier]
    cached = int(rng.uniform(60_000, 380_000) * scale)
    return {
        "cached_input_tokens": cached,
        "uncached_input_tokens": int(cached * rng.uniform(0.08, 0.35)),
        "output_tokens": int(rng.uniform(4_000, 26_000) * scale),
    }


def run(
    store: Board,
    card_id: str,
    provider: str,
    tier: str,
    *,
    minutes: float,
    profile: str = "default",
    finish: str | None = "review",
    error: str | None = None,
) -> str:
    model = MODELS[(provider, tier)]
    claimed = store.claim(
        card_id,
        lease_seconds=6 * HOUR,
        provider=provider,
        profile=profile,
        model=model,
        model_tier=tier,  # type: ignore[arg-type]
        role_version="2",
    )
    assert claimed is not None, card_id
    run_id = claimed["run_id"]
    if finish is None:
        return run_id
    clock.advance(minutes * MINUTE)
    store.submit_result(card_id, run_id, {"summary": "demo"})
    store.record_run(
        run_id,
        RunLog(
            provider=provider,
            profile=profile,
            model=model,
            model_tier=tier,  # type: ignore[arg-type]
            cli_version={"codex": "0.144.0", "claude": "2.1.353", "agy": "1.9.2"}[provider],
            role_version="2",
            exit_code=1 if error else 0,
            error_kind=error,
            resumed=rng.random() < 0.5,
            **usage(tier),
        ),
    )
    if error:
        store.requeue_no_penalty(card_id, run_id, reason=error)  # type: ignore[arg-type]
        return run_id
    store.complete(card_id, run_id)
    clock.advance(rng.uniform(1, 6) * MINUTE)
    if finish == "done":
        store.review(card_id, run_id)
    elif finish == "reject":
        store.reject(card_id, run_id, reason="Tests fail on Windows paths.", lesson=lesson(card_id))
    return run_id


def seed(demo: Path) -> Path:
    org = demo / "org"
    runtime = demo / "runtime"
    for path in (org, runtime):
        if path.exists():
            shutil.rmtree(path)
    (org / "roles").mkdir(parents=True)
    (org / "runner").mkdir()
    (org / "roles" / "registry.yaml").write_text(
        yaml.safe_dump({"roles": [{**r, "title": r["id"], "path": f"roles/{r['id']}"} for r in ROLES]}, sort_keys=False),
        encoding="utf-8",
    )
    shutil.copy(REPO / "runner" / "providers.yaml", org / "runner" / "providers.yaml")
    (org / "runner" / "config.yaml").write_text(
        "runtime_root: ../../runtime\nquota_low_at: 0.2\nlimits:\n"
        "  tokens_per_card: 2000000\n  tokens_per_day: 50000000\n  max_retries: 3\n  max_concurrency: 4\n",
        encoding="utf-8",
    )
    config = load_config(org / "runner" / "config.yaml")
    store = Board.from_config(config)

    # 過去兩週完成的卡。
    history = [
        ("API-101", "backend-dev", "billing-service", "high", "codex", 13.2),
        ("API-102", "backend-dev", "billing-service", "high", "codex", 11.6),
        ("WEB-201", "frontend-dev", "dashboard", "medium", "claude", 9.4),
        ("API-103", "backend-dev", "billing-service", "medium", "codex", 8.1),
        ("REV-301", "reviewer", "billing-service", "medium", "claude", 6.8),
        ("WEB-202", "frontend-dev", "dashboard", "medium", "claude", 5.3),
        ("API-104", "backend-dev", "ledger", "high", "codex", 3.9),
        ("WEB-203", "frontend-dev", "dashboard", "low", "claude", 2.2),
        ("ORG-001", "orchestrator", "agent-org", "medium", "codex", 1.4),
        ("API-105", "backend-dev", "ledger", "medium", "codex", 0.6),
    ]
    for card_id, role, project, tier, provider, days in history:
        clock.at(days * DAY)
        store.create_card(card(card_id, role, project, tier))
        clock.advance(rng.uniform(2, 40) * MINUTE)
        if card_id in ("API-102", "WEB-202"):
            run(store, card_id, provider, tier, minutes=rng.uniform(8, 30), finish="reject")
            clock.advance(rng.uniform(10, 60) * MINUTE)
        if card_id == "API-104":
            run(store, card_id, provider, tier, minutes=2, error="quota")
            clock.advance(3 * HOUR)
            provider = "agy" if tier == "medium" else "claude"
        run(store, card_id, provider, tier, minutes=rng.uniform(6, 45), finish="done")

    # 打回超過上限而封鎖的卡。
    clock.at(4.5 * DAY)
    store.create_card(card("API-099", "backend-dev", "ledger", "high"))
    for _ in range(4):
        clock.advance(20 * MINUTE)
        run(store, "API-099", "codex", "high", minutes=rng.uniform(15, 40), finish="reject")

    # 待領取：一般、等待額度、被打回待重做、職位申請。
    clock.at(3 * HOUR)
    store.create_card(card("WEB-205", "frontend-dev", "dashboard", "medium"))
    run(store, "WEB-205", "claude", "medium", minutes=22, finish="reject")
    clock.at(50 * MINUTE)
    store.create_card(card("API-108", "backend-dev", "ledger", "high"))
    store.waiting_capacity("API-108", reset_at=NOW + 2 * HOUR + 14 * MINUTE)
    clock.at(12 * MINUTE)
    store.create_card(card("API-109", "backend-dev", "billing-service", "medium"))
    store.create_card(card("ORG-002", "orchestrator", "agent-org", "medium", kind="role_request"))

    # 進行中：驗收中一張、執行中兩張。
    clock.at(70 * MINUTE)
    store.create_card(card("API-106", "backend-dev", "billing-service", "high"))
    clock.at(41 * MINUTE)
    run(store, "API-106", "codex", "high", minutes=33, finish="review")
    clock.at(2 * HOUR)
    store.create_card(card("WEB-204", "frontend-dev", "dashboard", "medium"))
    clock.at(47 * MINUTE)
    run(store, "WEB-204", "claude", "medium", minutes=0, profile="work", finish=None)
    clock.at(30 * MINUTE)
    store.create_card(card("API-107", "backend-dev", "ledger", "high"))
    clock.at(8 * MINUTE + 12)
    run(store, "API-107", "codex", "high", minutes=0, finish=None)

    # 帳號、額度與 adapter 觀察值。
    state = RuntimeState(runtime)
    clock.at(4 * MINUTE)
    state.auth("codex", "default", None, True)
    state.quota("codex", "default", (Quota("5h", 0.62, NOW + 2 * HOUR + 40 * MINUTE), Quota("weekly", 0.81, NOW + 3 * DAY + 5 * HOUR)), source="probe", low_at=0.2)
    clock.at(9 * MINUTE)
    state.auth("claude", "default", None, True)
    state.quota("claude", "default", (Quota("5h", 0.14, NOW + 47 * MINUTE), Quota("weekly", 0.38, NOW + 5 * DAY)), source=f"run:{uuid4().hex}", low_at=0.2)
    clock.at(2 * MINUTE)
    state.auth("claude", "work", None, True)
    state.quota("claude", "work", (Quota("5h", 0.0, NOW + 1 * HOUR + 12 * MINUTE, exhausted=True), Quota("weekly", 0.57, NOW + 2 * DAY)), source="probe", low_at=0.2)
    clock.at(3 * HOUR)
    state.auth("agy", "default", None, None)
    state.quota("agy", "default", (Quota("gemini"), Quota("third_party", 0.9, NOW + 9 * HOUR)), source="probe", low_at=0.2)
    clock.at(3 * MINUTE)
    capabilities = ["run_headless", "set_cwd", "resume", "fork", "usage_per_call", "quota_snapshot", "auth_status", "login", "config_dir", "mcp_stdio"]
    state.adapter_report("codex", "0.144.0", "0.144.0", {"version": "ok", **dict.fromkeys(capabilities, "ok")})
    state.adapter_report("claude", "2.1.353", "2.1.353", {"version": "ok", **dict.fromkeys(capabilities, "ok")})
    state.adapter_report(
        "agy",
        "1.9.2",
        "1.8.0",
        {"version": "changed", **dict.fromkeys(capabilities, "ok"), "fork": "unknown", "quota_snapshot": "unknown"},
    )
    return org


def main() -> None:
    demo = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO.parent / "agent_org-ui-demo"
    org = seed(demo.resolve())
    print(f"Seeded demo data. Start the UI with:\n  uv run org ui --root {org}")


if __name__ == "__main__":
    main()
