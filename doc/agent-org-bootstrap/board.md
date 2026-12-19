# 看板任務狀態機與派工規則

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

卡片契約（`board/schema/task.schema.json`）在 org repo；卡片狀態在 runtime 目錄的 `<runtime_root>/board/tasks/`（見 [repo-structure.md](repo-structure.md)）。

- **狀態流轉**：`queued` → `claimed`（寫入 `lease_expires_at` / `run_id`）→ `in_review` → `done`
- **打回機制**：驗證或審查失敗 → `changes_requested`（附具體錯誤摘要）；同一任務打回超過上限（預設 3 次）→ `blocked`（交人類介入）。
- **觸發模式**：
  - 主力：事件觸發（卡片進入 `queued` / `changes_requested` 時喚醒 Runner）。
  - 兜底：排程輪詢（每 1～5 分鐘由無 LLM 腳本回收逾時租約、重試暫時性錯誤）。
- **卡片與 session**：卡片不記錄 session id，只可帶 `lane_id`（所屬工作線，由 orchestrator 指定，可省略）。見 [session.md](session.md)。

## 記錄與追溯

每次執行必須記錄：

- `role_id`、`role_version`、`skill_commit_sha`、`cli_provider`、exit code、產出 artifact 路徑。
- `session_id`、是否為 resume / fork。
- 本次呼叫的 input tokens（拆成 cached / uncached）與 output tokens。codex 回報的是 thread 累計值，須記錄差值（見 [session.md](session.md#cli-呼叫約束實測得出)）。
