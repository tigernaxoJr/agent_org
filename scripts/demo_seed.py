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
from agent_org.adapters.registry import AdapterRegistry
from agent_org.artifacts import ARTIFACTS_DIRECTORY, run_directory
from agent_org.board import Board, RunLog
from agent_org.config import load_config, read_yaml
from agent_org.runner.chat import Chat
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
    {"id": "orchestrator", "title": "執行長", "version": "1", "status": "active", "model_tier": "medium", "preferred_cli": "codex"},
    {"id": "backend-dev", "title": "後端工程師", "version": "3", "status": "active", "model_tier": "high", "preferred_cli": "codex"},
    {"id": "frontend-dev", "title": "前端工程師", "version": "2", "status": "active", "model_tier": "medium", "preferred_cli": "claude"},
    {"id": "reviewer", "title": "審查員", "version": "1", "status": "active", "model_tier": "medium", "preferred_cli": "claude"},
    {"id": "docs-writer", "title": "文件撰寫", "version": "1", "status": "draft", "model_tier": "low", "preferred_cli": "agy"},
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


TITLES = {
    "API-099": ("帳本對帳批次改為增量處理", "每晚全量對帳超過 40 分鐘。改為只處理前次對帳後的新分錄，並保留全量模式作為備援。", ["增量模式結果與全量模式一致", "對帳時間降到 5 分鐘以內"]),
    "API-101": ("付款重試加上冪等鍵", "同一筆付款重試時不可重複扣款。以請求的冪等鍵去重，並記錄重試次數。", ["重試不會重複扣款", "冪等鍵 24 小時後過期", "補上重試的整合測試"]),
    "API-102": ("退款 API 支援部分退款", "目前只能整筆退款。新增 amount 參數，允許多次部分退款，總額不得超過原付款。", ["部分退款總額不可超過原付款", "退款紀錄可依付款查詢"]),
    "API-103": ("發票 PDF 改用非同步產生", "產生 PDF 會卡住請求。改為排入背景工作，完成後以 webhook 通知。", ["API 立即回應 202", "失敗時重試三次並記錄"]),
    "API-104": ("分錄寫入加上樂觀鎖", "併發寫入同一帳戶時偶發餘額不一致。以版本號做樂觀鎖，衝突時重試。", ["併發測試 1000 次無不一致"]),
    "API-105": ("匯出 CSV 加上時區欄位", "財務需要知道每筆分錄的時區，匯出時加上 ISO 8601 時間與時區欄位。", ["欄位格式符合 ISO 8601"]),
    "API-106": ("訂閱方案升降級按比例計費", "方案中途變更時，依剩餘天數按比例計算差額，並在下一期帳單呈現。", ["升級立即生效並補收差額", "降級於下一期生效", "帳單明細顯示按比例計算"]),
    "API-107": ("帳戶凍結時拒絕新分錄", "被凍結的帳戶仍可寫入分錄。寫入前檢查帳戶狀態，凍結時回傳 423。", ["凍結帳戶寫入回傳 423", "解凍後可正常寫入"]),
    "API-108": ("多幣別餘額報表", "提供依幣別分列的餘額報表，匯率取當日收盤價。", ["支援 TWD、USD、JPY", "匯率來源可設定"]),
    "API-109": ("付款失敗通知改用佇列", "付款失敗的 email 通知改經訊息佇列送出，避免郵件服務異常拖垮付款流程。", ["郵件服務中斷時付款流程不受影響"]),
    "WEB-201": ("儀表板加入深色模式", "依系統設定切換深色模式，並允許使用者手動覆寫。", ["所有頁面對比度符合 WCAG AA"]),
    "WEB-202": ("交易列表改用虛擬捲動", "交易超過一萬筆時列表明顯卡頓。改用虛擬捲動，只渲染可見列。", ["一萬筆資料捲動維持 60fps", "鍵盤導覽仍可用"]),
    "WEB-203": ("修正日期選擇器的時區錯位", "在 UTC+8 選擇日期時，送出的日期會少一天。", ["各時區送出的日期與畫面一致"]),
    "WEB-204": ("帳單頁加上下載收據按鈕", "使用者需要自行下載每期收據 PDF。", ["按鈕在 PDF 產生中時顯示進度", "下載檔名包含帳單期間"]),
    "WEB-205": ("設定頁表單驗證訊息在地化", "驗證錯誤目前只有英文。改用 i18n 字串並支援繁體中文。", ["所有驗證訊息有繁中翻譯", "切換語系不需重新整理"]),
    "REV-301": ("審查付款模組的錯誤處理", "檢查付款模組所有外部呼叫的逾時與錯誤處理是否一致。", ["列出所有未處理逾時的呼叫"]),
    "ORG-001": ("拆分 backend-dev 的帳本相關工作", "帳本工作量增加，評估是否需要獨立職位。", ["提出職位範圍與驗收方式"]),
    "WEB-206": ("設計忘記密碼的流程", "寫出畫面步驟、信件內容與連結的有效時間，交給後面的任務實作。", ["列出每個畫面與錯誤情況", "說明連結多久失效"]),
    "WEB-207": ("實作忘記密碼的畫面", "照前面設計的流程做出兩個畫面，並接上寄信 API。", ["可以從登入頁走完整個流程", "連結過期時有清楚說明"]),
    "WEB-208": ("申請寄信服務的測試網域", "請在寄信服務後台新增測試網域 test.example.com，完成後告訴我可以用的寄件人地址。", ["測試網域已通過驗證"]),
    "WEB-209": ("忘記密碼的端對端測試", "用測試網域寄一封真的信，確認從收信到改密碼都走得通。", ["測試在 CI 通過"]),
    "WEB-210": ("加上簡訊驗證", "除了信件，也可以用簡訊收到驗證碼。", ["簡訊 60 秒內送達"]),
    "ORG-002": ("新增 docs-writer 職位", "API 文件長期落後。申請新增負責文件的職位，先以草稿登記。", ["職位定義通過 org validate", "列出第一批文件任務"]),
}
REASONS = [
    "test failed (exit 1)\n3 個測試在 Windows 路徑下失敗：tests/test_export.py 使用了寫死的 '/' 分隔符。",
    "lint failed (exit 1)\nruff 回報 2 個未使用的 import。",
    "驗收標準「併發測試無不一致」未附測試，請補上可重現的併發測試。",
    "變更超出卡片範圍：修改了 src/auth/，這張卡只允許 src/billing/**。",
]
DELIVERIES = {
    ("API-102", "reject"): {"退款驗證.md": "# 第一版\n僅驗證全額退款。\n"},
    ("API-102", "done"): {
        "退款驗證.md": "# 退款驗證\n部分退款與全額退款皆通過。\n",
        "data/案例.csv": "case,amount,result\npartial,25,pass\nfull,100,pass\n",
    },
    ("REV-301", "done"): {"逾時檢查.md": "# 外部呼叫的逾時處理\n付款與退款都有重試上限。\n"},
    ("WEB-206", "done"): {"忘記密碼流程.md": "# 忘記密碼\n寄出連結，有效時間 20 分鐘。\n"},
    ("API-106", "review"): {"比例計費.csv": "plan,days,charge\nannual,140,380\nmonthly,18,35\n"},
}


def card(card_id: str, role: str, project: str, tier: str, kind: str = "task") -> dict:
    title, description, acceptance = TITLES[card_id]
    return {
        "id": card_id,
        "title": title,
        "description": description,
        "acceptance": acceptance,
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
    files = []
    directory = run_directory(store.path.parent, run_id)
    for name, text in DELIVERIES.get((card_id, finish), {}).items():
        relative = f"{ARTIFACTS_DIRECTORY}/{name}"
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        files.append(relative)
    store.submit_result(card_id, run_id, {"summary": "demo", "artifacts": files})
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
            artifact_path=str(directory.parent) if files else None,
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
        store.reject(card_id, run_id, reason=rng.choice(REASONS), lesson=lesson(card_id))
    return run_id


def steps(store: Board, org: Path) -> None:
    """A request whose cards build on each other, with an answer and a change of mind."""
    chat = Chat(store, org, org / "runner" / "config.yaml", AdapterRegistry())
    clock.at(100 * MINUTE)
    turn, run_id = store.begin_chat(chat.lane, "幫會員加上忘記密碼。\n要能收到信，照信裡的連結重設，也想支援簡訊。")
    for card_id, kind, needs in (
        ("WEB-206", "task", []), ("WEB-207", "task", ["WEB-206"]), ("WEB-208", "human_action", []),
        ("WEB-209", "task", ["WEB-207", "WEB-208"]), ("WEB-210", "task", ["WEB-207"]),
    ):
        store.create_card(card(card_id, "frontend-dev", "dashboard", "medium", kind) | {"depends_on": needs}, run_id=run_id)
    clock.advance(40)
    store.finish_chat(
        chat.lane, turn, run_id, "ok", "拆成五個任務：先設計流程，再做畫面，最後測試。寄信的測試網域要請你申請。",
        RunLog(provider="codex", model="gpt-6.2-sol", exit_code=0, **usage("low")), None,
    )
    clock.advance(4 * MINUTE)
    run(store, "WEB-206", "claude", "medium", minutes=14, finish="done")
    store.cancel("WEB-210", by="human-ui")
    clock.at(6 * MINUTE)
    run(store, "WEB-207", "claude", "medium", minutes=0, finish=None)


def seed(demo: Path) -> Path:
    org = demo / "org"
    runtime = demo / "runtime"
    for path in (org, runtime):
        if path.exists():
            shutil.rmtree(path)
    shutil.copytree(REPO / "org-skills", org / "org-skills")
    (org / "runner").mkdir()
    base = read_yaml(REPO / "roles" / "orchestrator" / "role.yaml")
    for role in ROLES:
        folder = org / "roles" / role["id"]
        folder.mkdir(parents=True)
        same = {key: role[key] for key in ("id", "title", "version", "status")}
        routing = base["routing"] | {key: role[key] for key in ("model_tier", "preferred_cli")} | {"models": {}}
        (folder / "role.yaml").write_text(
            yaml.safe_dump(base | same | {"routing": routing}, sort_keys=False, allow_unicode=True), encoding="utf-8",
        )
        (folder / "soul.md").write_text(f"# {role['title']}\n\n照任務說明完成工作，做完用 submit_result 回報。\n", encoding="utf-8")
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

    steps(store, org)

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
