"""Serve synthetic onboarding and conversations on this computer.

Run with uv run python scripts/demo_chat.py --state chat [--port PORT] [--dir DEMO_DIR].
Every launch creates a fresh snapshot under DEMO_DIR.
"""

import argparse
import json
import re
import shutil
from collections.abc import Mapping, Sequence
from http.client import HTTPConnection
from pathlib import Path
from tempfile import mkdtemp
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

import yaml

from agent_org.adapters.base import Capability, RunRequest, RunResult, Usage
from agent_org.adapters.fake import FakeAdapter
from agent_org.adapters.registry import PROVIDERS, AdapterRegistry
from agent_org.board import Board, Card, RunLog
from agent_org.config import _temp_roots, load_config, load_projects, projects_file
from agent_org.runner.chat import Chat
from agent_org.runner.worktree import git
from agent_org.state import RuntimeState
from agent_org.ui import server

REPO = Path(__file__).resolve().parents[1]

HISTORY = (
    (
        "請先盤點帳務服務的付款重試流程，找出最值得先處理的問題。",
        (
            "我會先處理付款重試可能重複扣款的風險。\n\n"
            "已建立任務卡，驗收時會模擬同一筆付款重送，確認帳本只留下單一筆扣款。"
        ),
        "付款重試加入冪等保護",
    ),
    (
        "退款也請一起確認，先把測試範圍寫清楚。",
        (
            "已為退款建立獨立的驗收任務，會覆蓋部分退款、重複送出及超額退款。\n\n"
            "付款重試與退款可以分開驗收，兩項結果都會保留在看板。"
        ),
        "補齊部分退款驗收案例",
    ),
)


def add_card(store: Board, run_id: str, title: str, project_id: str) -> None:
    card: Card = {
        "id": f"DEMO-{uuid4().hex[:8]}",
        "title": title,
        "kind": "task",
        "description": "檢查帳務流程並記錄可重現的驗收結果。",
        "acceptance": ["重複送出的請求不會產生重複的帳務紀錄。"],
        "project": project_id,
        "role_id": "orchestrator",
        "scope": {"paths": ["README.md"]},
        "labels": ["demo"],
        "context": {"related_cards": [], "lessons": []},
    }
    store.create_card(card, run_id=run_id)


class DemoAdapter(FakeAdapter):
    provider = "codex"
    capabilities = FakeAdapter.capabilities | {
        Capability.AUTH_STATUS, Capability.HEADLESS_TEXT_STREAM, Capability.RESUME,
    }

    def __init__(self, store: Board, root: Path, first_duration: float) -> None:
        super().__init__([])
        self.store = store
        self.root = root
        self.duration = first_duration

    def version(self, *, config_dir: Path | None = None) -> str:
        return "demo 1.0.0"

    def run_headless(
        self, request: RunRequest, *, tools: Mapping[str, Sequence[str]] | None = None,
    ) -> RunResult:
        assert request.on_text is not None
        duration, self.duration = self.duration, 8
        run_id = request.mcp_cmd[request.mcp_cmd.index("--run-id") + 1]
        parts = [
            "我先整理目前的驗收範圍。",
            "\n\n1. 重送付款時，帳本只會記錄一次。",
            "\n2. 部分退款會保留原始交易與退款明細。",
            "\n3. 每個案例都要有可重現的測試結果。",
            "\n\n我已把這些項目整理成一張任務卡。",
            " 你可以在看板查看進度。",
        ]
        if duration > 10:
            parts[1:1] = [
                "\n\n正在逐項核對驗收條件。",
                " 先比對付款與退款的狀態轉換。",
                " 接著整理重送時的預期結果。",
            ]
        reply = "".join(parts)
        config_path = self.root / "runner" / "config.yaml"
        projects = load_projects(projects_file(self.root, config_path))
        project_id = next(iter(projects), None)
        start = monotonic()
        chunk = 3 if duration > 10 else 6
        for start_at in range(0, len(reply), chunk):
            progress = start_at / ((len(reply) - 1) // chunk * chunk)
            deadline = start + 0.5 + (duration - 0.5) * progress
            while (remaining := deadline - monotonic()) > 0:
                if request.cancelled and request.cancelled():
                    return RunResult(130)
                sleep(min(remaining, 0.1))
            request.on_text(reply[start_at:start_at + chunk])
            if start_at == chunk and project_id:
                add_card(self.store, run_id, "彙整付款與退款的驗收情境", project_id)
        return RunResult(
            0, message=reply, session_id=request.session_id or uuid4().hex,
            resumed=bool(request.session_id), usage=Usage(40, 90, 80),
        )


def seed(directory: Path, state: str) -> tuple[Path, Board]:
    root = directory / "org"
    runner = root / "runner"
    runner.mkdir(parents=True)
    for name in ("roles", "org-skills"):
        shutil.copytree(REPO / name, root / name)
    shutil.copy(REPO / "runner" / "providers.yaml", runner / "providers.yaml")
    config_path = runner / "config.yaml"
    config_path.write_text(
        "runtime_root: ../../runtime\nlimits: {tokens_per_card: 200000, tokens_per_day: 1000000, max_concurrency: 2}\n",
        encoding="utf-8",
    )
    config = load_config(config_path)
    store = Board.from_config(config)
    if state != "empty":
        RuntimeState(config.runtime_root).auth("codex", "default", None, True)

    if state in ("ready", "chat", "busy"):
        target = directory / "billing-demo"
        target.mkdir()
        git(target, "init", "-q", "--initial-branch=main")
        (target / "README.md").write_text("# 帳務服務示範\n", encoding="utf-8")
        git(target, "add", "README.md")
        git(target, "-c", "user.name=Demo", "-c", "user.email=demo@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=.git/no-hooks", "commit", "-qm", "Seed demo")
        (runner / "projects.yaml").write_text(
            yaml.safe_dump({"projects": [{
                "id": "billing-demo", "repo": target.as_posix(),
                "default_branch": "main", "auto_merge": True,
            }]}), encoding="utf-8",
        )
    if state in ("chat", "busy"):
        lane = Chat(store, root, config_path, AdapterRegistry()).lane
        for prompt, reply, title in HISTORY:
            turn, run_id = store.begin_chat(lane, prompt)
            add_card(store, run_id, title, "billing-demo")
            store.finish_chat(lane, turn, run_id, "ok", reply, RunLog(exit_code=0, provider="codex"), None)
    return root, store


def start_busy_turn(port: int) -> None:
    conn = HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request("GET", "/")
        page = conn.getresponse().read().decode()
        token = re.search(r'<meta name="org-token" content="([^"]+)">', page)
        if token is None:
            raise RuntimeError("無法取得示範頁面的操作權杖。")
        conn.request("POST", "/api/chat", json.dumps({"text": "請彙整付款與退款的驗收情境。"}), {
            "Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json", "X-Org-Token": token[1],
        })
        response = conn.getresponse()
        response.read()
        if response.status != 202:
            raise RuntimeError(f"無法啟動示範對話（HTTP {response.status}）。")
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", choices=("empty", "onboarding", "ready", "chat", "busy"), default="chat")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--dir", type=Path, default=REPO.parent / "agent_org-ui-demo2")
    args = parser.parse_args()
    base = args.dir.resolve()
    if base.is_relative_to(REPO) or any(base.is_relative_to(path) for path in _temp_roots()):
        parser.error("示範目錄須位於 repo 及系統暫存目錄之外。")
    base.mkdir(parents=True, exist_ok=True)
    directory = Path(mkdtemp(prefix=f"{args.state}-", dir=base))
    root, store = seed(directory, args.state)
    registry = AdapterRegistry()
    for provider in PROVIDERS:
        registry.register(provider, lambda: FakeAdapter([]))
    adapter = DemoAdapter(store, root, 120 if args.state == "busy" else 8)
    lane = Chat(store, root, root / "runner" / "config.yaml", registry).lane
    registry.register("codex", lambda: adapter)

    with server(store, root, args.port, registry=registry, launcher=lambda argv, cwd: False) as http:
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            if args.state == "busy":
                start_busy_turn(http.server_port)
            print(f"http://127.0.0.1:{http.server_port}/#/chat   ·   {args.state}\n{directory}", flush=True)
            thread.join()
        except KeyboardInterrupt:
            store.stop_chat(lane)
        finally:
            http.shutdown()
            thread.join()


if __name__ == "__main__":
    main()
