# Runner 呼叫無頭 CLI 的約束

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

- **憑證隔離**：不同 CLI provider（codex / claude / agy）使用獨立設定目錄或環境變數分桶，避免平行執行互蓋 token 或鎖檔。同一 provider 的多個實例**共用一個**設定目錄：session 存放在設定目錄中，若每個實例各用一個目錄，session 就只能回到原目錄 resume（實測 3 個實例平行共用無衝突）。
- **純非互動模式**：啟動參數必須停用互動確認、設定明確 timeout，並捕獲 stdout/stderr 寫入 run log。所有 CLI 呼叫一律 `stdin < /dev/null`。
- **併發守門**：依 provider 設定同時執行上限，超限任務留在 `queued`。
- **Workspace 隔離**：執行寫入類任務時，一律在獨立 Git worktree 或工作目錄進行，禁止多個 Agent 同時寫入同一個 working tree。
- **Session 管理**：重用、lease、自動壓縮與各 CLI 的呼叫細節見 [session.md](session.md)。
