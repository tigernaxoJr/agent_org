# Runner 呼叫無頭 CLI 的約束

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

- **憑證隔離**：不同 CLI provider（codex / claude / agy）使用獨立設定目錄或環境變數分桶，避免平行執行互蓋 token 或鎖檔。同一 provider 的多個實例**共用一個**設定目錄：session 存放在設定目錄中，若每個實例各用一個目錄，session 就只能回到原目錄 resume（實測 3 個實例平行共用無衝突）。
- **純非互動模式**：啟動參數必須停用互動確認、設定明確 timeout，並捕獲 stdout/stderr 寫入 run log。所有 CLI 呼叫一律 `stdin < /dev/null`。唯一例外是下方的[對人入口](#對人入口)。
- **併發守門**：依 provider 設定同時執行上限，超限任務留在 `queued`。
- **Workspace 隔離**：執行寫入類任務時，一律在獨立 Git worktree 或工作目錄進行，禁止多個 Agent 同時寫入同一個 working tree。
- **職位的 cwd 一律在 runtime 目錄**：每次執行使用 `<runtime_root>/runs/<run_id>/`；寫入類任務使用 `<runtime_root>/worktrees/` 下目標 repo 的 worktree。**不在 org repo 內**，原因：
  - `roles/<職位>/` 是職位定義，不是工作目錄；職位不得讀寫自己的定義。
  - 有些 CLI 會從 git 根目錄往下自動收集說明檔（例如 codex 讀 `AGENTS.md`）。cwd 在 org repo 內，就會把開發用的說明混進職位上下文。
- **上下文一律由 Runner 組裝**：Runner 依職位包（soul、role.yaml、`skills:` 清單分層載入的 skill）與卡片組出 prompt，不依賴 CLI 自動載入任何說明檔，讓不同供應商看到的上下文一致。
  - 軟體職位需要的目標 repo 說明（例如目標 repo 的 `AGENTS.md`）也由 Runner 明確放進固定前綴。
  - 若 CLI 仍會自動載入同一份檔案，adapter 要關閉自動載入，以免重複（關閉方式待驗證）。
- **CLI 會變**：具體指令只寫在 adapter；Runner 偵測 CLI 版本變更並跑契約測試，能力失效時降級而不中斷（見 [cli-adapters.md](cli-adapters.md)）。
- **Provider 與路由**：登入、額度、等級路由與錯誤處理見 [providers.md](providers.md)。
- **Session 管理**：重用、lease、自動壓縮見 [session.md](session.md)。

## 對人入口

orchestrator 是唯一對人的職位，也是唯一以**互動模式**執行的職位。使用者不直接開 CLI，而是執行 Runner 提供的入口指令（例如 `org chat [--provider codex|claude|agy]`）：

1. **讀取職位包**：`roles/orchestrator/` 的 soul、skills、role.yaml 與版本號。
2. **準備工作目錄**：在 `<runtime_root>/runs/` 建立工作目錄，接好看板存取方式（工具或 MCP）。
3. **查 session 表**：lane 為 `human:<使用者>`；快取未過期就 resume，否則從交接摘要開新 session。
4. **交付指示並啟動**：由 provider adapter 把組好的指示轉成該 CLI 接受的形式，以互動模式啟動。
5. **結束時更新**：寫回 session 表與 run log。

第 4 步的交付方式（供應商差異只存在 adapter）：

| 方式 | 可攜性 | 說明 |
|---|---|---|
| **在工作目錄產生該 CLI 會自動讀的說明檔**（預設） | adapter 依 CLI 決定檔名 | 執行期產物，不進 repo；compact 後 CLI 可能會重讀，指示不因壓縮遺失（待驗證） |
| 當作第一則訊息（備援） | 全部 CLI 都能用 | 最中立；效果比系統提示弱，但仍是固定前綴，可命中快取 |
| CLI 的系統提示參數 | 各家不同 | 依 CLI 支援程度選用（待驗證） |

兩條規則：

- **對人 session 很長**：自動壓縮與輪替對 orchestrator 最重要，`auto_compact_tokens` 要針對它單獨調整。
- **對話不算狀態**：與使用者談定的結論，一律寫成卡片才算數；session 遺失或換供應商時，工作不會中斷。

Phase 1 已實作 Runner 與 orchestrator。使用者在本 repo 開 CLI 並請它讀 `AGENTS.md` 時，該 agent 的身分是開發者。

## 提交規則

職位在自己的 worktree 分支自行 commit，不 push、不 merge。CLI 沙盒無法寫入 `.git` 時，由 Runner 代為 commit，作者固定為 `Agent Org Runner`。

Runner 依卡片 lease、`state.db` 的專案路徑鎖、session lease 的順序取得鎖，離開時反向釋放。路徑鎖在卡片 lease 到期時回收。只有能確定 glob 不相交的卡片才可平行執行。

寫入卡通過驗收後加入合併佇列。同一專案一次處理一張卡，先在卡片 worktree rebase 到預設分支最新版本，再重跑自動檢查，最後 fast-forward 並標記 `done`。衝突會中止 rebase 並附衝突檔案打回。目標 repo 有未提交變更、未在預設分支或有未完成的 Git 操作時，卡片轉 `blocked`。

`projects.yaml` 的 `auto_merge` 預設為 `true`。設為 `false` 時驗收通過即完成，保留卡片分支供人合併。自動合併成功後預設移除 worktree 和分支，可用 `keep_merged_branch: true` 保留分支，或用 `keep_merged_worktree: true` 同時保留兩者。

已取消登記的 worktree 若因權限問題無法刪除，Runner 會請支援 `sandbox_cleanup` 的 adapter 清除該卡片目錄，仍失敗時留待下輪重試。

## 四層驗收

1. **執行者自評**。依 `verification-gate` 檢查並提交結果與 artifact。
2. **自動檢查**。Runner 檢查新 commit 與變更範圍，並執行職位的 `verify.checks`。既有寫入類職位省略 `verify` 時，沿用專案的 `test` 和 `lint`。自動檢查失敗時打回。
3. **獨立審查**。開關開啟且有 `rubric` 或卡片 `acceptance` 時，自動檢查全數通過才執行。Runner 以 `review_tier` 選擇模型，優先避開執行者用過的 provider 與模型。全新 session 只取得條件、diff 或 artifact，以及自動檢查摘要。每條回傳 `pass`、`fail` 或 `unsure` 與理由。全數通過即通過驗收，有 `fail` 即打回，只有 `unsure` 或無法解析時轉 `blocked`。審查用量計入卡片及每日預算。
4. **人**。處理 `blocked` 的卡片，檢視與合併分支。

獨立審查的 JSON 回應使用 `results` 陣列，每條包含從 1 起算的 `criterion`、判定 `status` 和理由 `reason`。

`runner/config.yaml` 的 `verification.review` 預設為 `off`。`org review on|off` 將覆寫值保存在 runtime，`org status` 和網頁 UI 顯示生效設定。關閉時，自動檢查通過即可進入合併流程或直接完成。卡片完成時標記 `review_skipped: true`。重新開啟只影響尚未完成的卡片。
