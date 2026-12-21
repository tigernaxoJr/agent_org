# Runner 呼叫無頭 CLI 的約束

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

- **憑證隔離**：不同 CLI provider（codex / claude / agy）使用獨立設定目錄或環境變數分桶，避免平行執行互蓋 token 或鎖檔。同一 provider 的多個實例**共用一個**設定目錄：session 存放在設定目錄中，若每個實例各用一個目錄，session 就只能回到原目錄 resume（實測 3 個實例平行共用無衝突）。
- **純非互動模式**：啟動參數必須停用互動確認、設定明確 timeout，並關閉 CLI 標準輸入。卡片執行保存 stdout/stderr，對話只將訊息與卡片關聯寫入看板資料庫。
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

orchestrator 是唯一對人的職位。預設入口是網頁對話，`org chat` 保留為終端機替代。兩個入口共用 `human:<使用者>` lane 和工作目錄，同一 lane 一次執行一輪。

每輪由 Runner 組裝職位指示，提供當下登記的專案 ID 和啟用的職位 ID，接上該職位允許的看板工具，再以無頭模式執行。相同職位版本、provider、profile 和模型且快取未過期時可接續 session。切換組合、快取過期或使用者開新 session 時，從最近對話擷取交接摘要。達到壓縮輪替門檻時沿用 Runner 的摘要流程。對話用量和配額觀察與卡片執行共用記錄方式。

一體啟動時，派工和 UI 共用一個行程。收到 Ctrl+C 先停派工，等執行中的卡片收尾再關閉伺服器。停止旗標會保存，重新允許派工時清除。新增專案會在下一輪派工載入。

Phase 1 已實作 Runner 與 orchestrator。使用者在本 repo 開 CLI 並請它讀 `AGENTS.md` 時，該 agent 的身分是開發者。

## 提交規則

職位在自己的 worktree 分支自行 commit，不 push、不 merge。CLI 沙盒無法寫入 `.git` 時，由 Runner 代為 commit，作者固定為 `Agent Org Runner`。

Runner 依卡片 lease、`state.db` 的專案路徑鎖、session lease 的順序取得鎖，離開時反向釋放。路徑鎖在卡片 lease 到期時回收。只有能確定 glob 不相交的卡片才可平行執行。

寫入卡通過驗收後加入合併佇列。同一專案一次處理一張卡，先在卡片 worktree rebase 到預設分支最新版本，再重跑自動檢查，最後 fast-forward 並標記 `done`。衝突會中止 rebase 並附衝突檔案打回。目標 repo 有未提交變更、未在預設分支或有未完成的 Git 操作時，卡片轉 `blocked`。

`projects.yaml` 的 `auto_merge` 預設為 `true`。設為 `false` 時驗收通過即完成，保留卡片分支供人合併。自動合併成功後預設移除 worktree 和分支，可用 `keep_merged_branch: true` 保留分支，或用 `keep_merged_worktree: true` 同時保留兩者。

`projects.yaml` 可選填 `setup`（例如 `uv sync`）：Runner 每次建好或沿用 worktree 後、啟動執行者前，在沙盒外於 worktree 執行它，輸出寫入 run 目錄的 `setup.log`。失敗時該 run 記為失敗，不啟動執行者。從 UI 登記專案時，`setup`、`test`、`lint` 留空會依專案檔案自動偵測（`uv.lock` 或含 `[project]` 的 `pyproject.toml` → `uv sync`，依內容再加 `uv run pytest`、`uv run ruff check`；`package.json` → 依 lockfile 選 `npm ci`、`pnpm install --frozen-lockfile` 等，只偵測安裝指令，因為 `test`／`lint` 不經 shell 執行）。

已取消登記的 worktree 若因權限問題無法刪除，Runner 會請支援 `sandbox_cleanup` 的 adapter 清除該卡片目錄，仍失敗時留待下輪重試。

## 四層驗收

1. **執行者自評**。依 `verification-gate` 檢查並提交結果與 artifact。
2. **自動檢查**。Runner 檢查新 commit 與變更範圍，並執行職位的 `verify.checks`。既有寫入類職位省略 `verify` 時，沿用專案的 `test` 和 `lint`。自動檢查失敗時打回。
3. **獨立審查**。開關開啟且有 `rubric` 或卡片 `acceptance` 時，自動檢查全數通過才執行。Runner 以 `review_tier` 選擇模型，優先避開執行者用過的 provider 與模型。全新 session 只取得條件、diff 或 artifact，以及自動檢查摘要。每條回傳 `pass`、`fail` 或 `unsure` 與理由。全數通過即通過驗收，有 `fail` 即打回，只有 `unsure` 或無法解析時轉 `blocked`。審查用量計入卡片及每日預算。
4. **人**。處理 `blocked` 的卡片，檢視與合併分支。

獨立審查的 JSON 回應使用 `results` 陣列，每條包含從 1 起算的 `criterion`、判定 `status` 和理由 `reason`。

`runner/config.yaml` 的 `verification.review` 預設為 `off`。`org review on|off` 將覆寫值保存在 runtime，`org status` 和網頁 UI 顯示生效設定。關閉時，自動檢查通過即可進入合併流程或直接完成。卡片完成時標記 `review_skipped: true`。重新開啟只影響尚未完成的卡片。
