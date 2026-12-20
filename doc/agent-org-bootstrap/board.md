# 看板任務狀態機與派工規則

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

卡片契約（`schemas/task.schema.json`）在 org repo；卡片狀態存在 runtime 目錄的 SQLite `<runtime_root>/board.db`，職位透過看板 MCP 工具或 outbox 檔案通道寫入（見 [repo-structure.md](repo-structure.md)）。

- **狀態流轉**：`queued` → `claimed`（寫入 `lease_expires_at` / `run_id`）→ `in_review` → `done`
- **打回機制**：自動檢查失敗或獨立審查有 `fail` → 卡片回到 `queued`，`retry_count` 加一，並附上具體的失敗摘要（`rejections`）；`retry_count` 超過上限（預設 3 次）→ `blocked`（交人類介入）。
- **獨立審查不確定**：有 `unsure` 且沒有 `fail`，或無法取得可解析的審查結果時，卡片轉為 `blocked`，不打回也不增加 `retry_count`。
- **觸發模式**：
  - 主力：事件觸發（卡片進入 `queued` 時喚醒 Runner）。
  - 兜底：排程輪詢（每 1～5 分鐘由無 LLM 腳本回收逾時租約、重試暫時性錯誤）。
- **卡片與 session**：卡片不記錄 session id，只可帶 `lane_id`（所屬工作線，由 orchestrator 指定，可省略）。見 [session.md](session.md)。
- **不計打回的退回**：未登入、額度用完、session 忙碌時，卡片回到 `queued`，`retry_count` 不加一（見 [providers.md](providers.md#錯誤處理)）。沒有可用的 provider 時，卡片標上 `waiting_capacity` 與最早的重置時間。

## 卡片欄位

```yaml
id: T-0123
title: 支援付款重試
description: 讓重送同一筆付款請求時沿用原付款結果。
acceptance:
  - 同一個冪等鍵重送時只扣款一次。
kind: task                       # task | role_request
project: billing-service          # 所屬專案；檢索範圍過濾用
role_id: backend-dev
lane_id: epic-42                  # 可省略
model_tier: medium                # high | medium | low；可省略，省略時用職位預設（見 providers.md）
provider_pref: [codex]            # 可省略
scope:
  paths: [src/billing/**]
labels: [billing, retry]
context:                          # orchestrator 開卡時寫入（見 retrieval.md）
  related_cards: [T-0098]
  lessons:
    - {id: L-0042, summary: "付款重試必須帶冪等鍵"}
# 以下由 Runner 維護
retry_count: 1                    # 被打回的次數
rejections:                       # 每次打回的失敗摘要
  - "未處理冪等鍵重複的情況"
outcome: done                     # done | blocked；完成或轉 blocked 時補齊
review_skipped: true              # 關閉獨立審查時，通過自動檢查並完成的卡片
```

卡片被打回時必須附上 `lesson`（一兩句「下次要注意什麼」，見 [retrieval.md](retrieval.md)）：

```yaml
lesson:
  summary: "付款重試必須帶冪等鍵，否則重送會重複扣款"
  applies_to: {paths: [src/billing/**], labels: [billing, retry]}
  source_card: T-0123
```

## 記錄與追溯

每次執行必須記錄：

- `role_id`、`role_version`、`skill_commit_sha`、exit code、產出 artifact 路徑。
- 實際選到的 `provider`、`profile`、`model`、`model_tier`，以及當時的 CLI 版本（見 [providers.md](providers.md)）。
- `session_id`、是否為 resume / fork。
- 本次呼叫的 input tokens（拆成 cached / uncached）與 output tokens。CLI 只回報累計值時須記錄差值（見 [session.md](session.md#計量與工作目錄)）。
- 執行者自己做的檢索：`retrieval`（工具、查詢、回傳的 id、`index_version`，見 [retrieval.md](retrieval.md)）。
- 獨立審查另記一筆 `phase: review`，執行者的紀錄是 `phase: execute`。審查 token 計入原卡及每日預算。審查使用全新 session，不讀取或寫入 session 重用表。
