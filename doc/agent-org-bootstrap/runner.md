# Runner 呼叫無頭 CLI 的約束

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

- **憑證隔離**：不同 CLI provider（codex / claude / agy）使用獨立設定目錄或環境變數分桶，避免平行執行互蓋 token 或鎖檔。同一 provider 的多個實例**共用一個**設定目錄：session 存放在設定目錄中，若每個實例各用一個目錄，session 就只能回到原目錄 resume（實測 3 個實例平行共用無衝突）。
- **伺服器的密碼不外流**：Runner 與網頁啟動的程式（AI CLI、專案指令、git、登入與安裝指令）拿不到伺服器自己的密碼，也就是名稱以 `ORG_` 開頭並含有 `PASSWORD`、`SECRET`、`TOKEN` 或 `KEY` 的環境變數。同一個系統使用者仍讀得到 `.env` 檔，所以多人共用時請用[多租戶模式](tenants.md)。
- **純非互動模式**：啟動參數必須停用互動確認、設定明確 timeout。CLI 標準輸入只用來送提示詞，送完即關閉。Windows 上 CLI 隨 Runner 結束，也收不到終端機的 Ctrl+C，只由 Runner 中止。卡片執行保存 stdout/stderr，對話只將訊息與卡片關聯寫入看板資料庫。
- **併發守門**：`max_concurrency` 限制同時執行的卡片總數（可在網頁設定調整），超限任務留在 `queued`。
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

orchestrator 是唯一對人的職位。預設入口是網頁對話，`org chat` 保留為終端機替代。兩個入口共用 `human:<使用者>` lane 和工作目錄，同一 lane 一次執行一輪。網頁的訊息在忙碌時排隊，依序送出。

使用者完成請他處理的卡或核准職位後，若沒有卡片在等，Runner 會自動送一則訊息請 orchestrator 接著安排，不必由使用者再說一次。

每輪由 Runner 組裝職位指示，提供當下登記的專案 ID 和啟用的職位 ID，接上該職位允許的看板工具，再以無頭模式執行。相同職位版本、provider、profile 和模型且快取未過期時可接續 session。切換組合、快取過期或使用者開新 session 時，從最近對話擷取交接摘要。達到壓縮輪替門檻時沿用 Runner 的摘要流程。對話用量和配額觀察與卡片執行共用記錄方式。

一體啟動時，派工和 UI 共用一個行程。收到 Ctrl+C 先停派工，不再接受新的對話、開卡與其他寫入，等執行中的卡片與對話收尾再關閉伺服器；第二次 Ctrl+C 會中斷執行中的 CLI，卡片放回 `queued` 且不計打回次數；第三次直接結束行程。Ctrl+Break 與 `SIGTERM` 的效果相同，0.5 秒內連續收到的算同一次，因為終端機與 `uv` 可能各送一次。這只影響這次執行，下次啟動照常派工。`org stop` 與網頁的派工開關才會保存停止旗標，重新允許派工時清除。新增專案會在下一輪派工載入。

Phase 1 已實作 Runner 與 orchestrator。使用者在本 repo 開 CLI 並請它讀 `AGENTS.md` 時，該 agent 的身分是開發者。

## 提交規則

職位在自己的 worktree 分支自行 commit，不 push、不 merge。CLI 沙盒無法寫入 `.git` 時，由 Runner 代為 commit，作者固定為 `Agent Org Runner`。Runner 代存成果、整合版本或建立空白專案時不簽章，仍執行 Git hook。若 hook 拒絕代存或整合，任務會直接封鎖並顯示原因，請依訊息處理後再重新開始。

執行者回報 `outcome: blocked` 時，卡片直接轉 `blocked` 並附上原因，不檢查也不合併。沙盒擋下 commit 或測試不算 `blocked`：每次派工的提示都會說明這件事，執行者把檔案留在工作目錄並回報 `done` 即可。

卡片分支是 `org/<卡片 id>`，第一次執行前記在看板的 `cards.branch`。目標 repo 已有同名分支（例如換過 runtime）時加上短碼，不動舊分支。執行者把 commit 放到別的分支或 detached HEAD 時，若是從卡片分支接續就自動接回，否則打回並寫明 commit 在哪裡。

### 前面任務的結果

卡片有 `depends_on` 時，Runner 在執行者啟動前準備前面任務的交接：

- 提示列出每張卡的標題、結果摘要，以及尚未合併的分支名稱。被取消的卡照實註明沒有結果。
- 前面任務的產出檔案複製到 `.org-inputs/<卡片 id>/`。工作目錄已有內容相同的檔案時直接指向它，不重複複製。資料夾名稱已被附件使用時加上 `-results`。

`.org-inputs/` 只供讀取，不算卡片的變更，也不會提交。

### 取消

取消只改看板的狀態。執行這張卡的 Runner 在續租時發現卡片已不屬於這次執行，就停止執行者或審查者的 CLI，用量照常記錄。做到一半的內容存成 `WIP` commit 留在卡片分支；恢復這張卡時從那裡接續。正在跑的專案檢查指令會跑完，但結果不採用。

### 鎖與派工

Runner 依任務租約、`state.db` 的專案路徑鎖、session 租約的順序取得鎖。寫入任務的路徑鎖涵蓋執行、檢查與合併，直到這次成果完成、被退回、封鎖或須等待審查資源才釋放。只交回報的任務不取路徑鎖。只有能確定 glob 不相交的寫入任務才可平行執行。

- 三種租約都是 10 分鐘，執行期間每 30 秒續租。處理卡片時持有 `locks/` 裡的作業系統鎖，行程結束就自動釋放，所以拿得到鎖代表沒有人在執行。租約到期後，要先拿到這個鎖才會回收。
- Windows 上，指令會隨 Runner 結束。其他系統上，CLI 和檢查指令可能活得比 Runner 久，所以它們也持有卡片的鎖；結束以前，這張卡不會回收或重派。
- Runner 啟動時，沒有人在執行的 `claimed` 卡立刻回到 `queued`，不等租約到期，也不計打回。已經記錄成功結果的改進入 `in_review`，不重跑執行者。
- 暫時不能派的卡（路徑鎖、lane、session 忙碌）先跳過，等有執行結束或下次維護再看，不占並發名額。
- 維護每 60 秒一次。各步驟與各張卡的失敗互不影響，也不會結束 Runner；相同的錯誤只記錄一次。CLI 探測在背景執行緒進行，第一次探測有結果後才開始派工。
- 執行者啟動後，先記錄用量再寫 log。之後 Runner 自己出錯也算一次打回，避免無限重跑。檢查連續 3 次發生非預期錯誤時轉 `blocked`。

### 工作目錄

- 每次執行前確認 worktree 完整。建立到一半、資料夾被刪、留有 `index.lock` 或未完成的 rebase 時自動修復或重建。建立與重建時會一併取出專案已初始化的子模組；抓不到的（沒有網路或登入）留空，任務照常執行。子模組裡有還沒提交或還沒推送的成果時，取消與清理都會保留整個工作目錄。沒有 checkout 到的檔案不會被當成刪除；補不回來時（例如被同名檔案擋住）不啟動執行者，任務轉 `blocked` 並列出檔案。
- 重新執行時，乾淨且沒有自己提交的任務分支會更新到預設分支的最新版本。只交回報的任務若留有前次的檔案，先複製到 `runs/<run_id>/uncommitted/` 再更新。
- Git 與工作目錄之間保留檔名的原始位元組。畫面與紀錄會替換檔名中無法用 UTF-8 顯示的字元。
- Runner 中途結束後，驗收或合併接續時要先還原 worktree。當時未提交的檔案可能是人改的，會先複製到 `runs/<run_id>/uncommitted/<n>/`，不納入卡片。
- 卡片轉 `blocked` 前，未提交的變更會存成 `WIP` commit 留在卡片分支（略過 Git 的 pre-commit 與 commit-msg hook）。存不進去時保留 worktree。正式提交被 hook 拒絕時保留未提交的內容，等人處理後再正式提交。
- 刪除時先由程式刪檔案，再用 `git worktree remove` 移除登記。順序不能反過來，因為它會走進 junction，刪掉指向的內容。因權限問題無法刪除時，Runner 會請支援 `sandbox_cleanup` 的 adapter 清除該卡片目錄，仍失敗時留待下輪重試。
- 提交結果時列出的 `artifacts` 會複製到 `runs/<run_id>/artifacts/`，不隨 worktree 消失。重建 worktree 後，缺少的 artifact 從這裡放回去再檢查。
- 每張未取消卡片永久保留最新一次有交件的執行成果。被後續交件取代的成果和已取消卡片的成果，在該次執行記錄完成 30 天後可清理。
- 每次交件最多 50 個成果檔案，單檔最多 25 MiB，合計最多 100 MiB。超限會退回職位。回報 `blocked` 時仍轉為待人處理，並略過超限檔案。
- 給人閱讀或下載的成品可放在任務 worktree 的 `.org-artifacts/`。Runner 自動保存其中的一般檔案，排除連結，並將保存的路徑寫回交件。同一任務重做會接續原有檔案，下游任務照常收到前置任務的交件。專案內的程式與文件沿用原有版控流程。
- 只交回報的任務也有交件管道。Codex 與 Claude 在任務 worktree 寫檔，Runner 丟棄其他工作目錄變更。agy 的 plan 模式透過回覆中的 `artifact_files` 交付文字或 Base64 位元組，由 Runner 寫檔。
- 成果庫預設上限 5 GiB，可在執行環境設定調整，最低 100 MiB。若本次交件會超過上限，任務會留在 `in_review` 等待，並顯示在需要人處理的工作中。刪除檔案或提高上限後，Runner 會接續同一次執行的審查。

### 合併

寫入卡通過驗收後加入合併佇列，同一專案一次處理一張卡：

1. 卡片分支已包含預設分支最新版本時，直接 fast-forward。
2. 否則先 rebase（分支內有 merge commit 時改用 merge）到最新版本，重跑 `setup` 與自動檢查，再 fast-forward 並標記 `done`。
3. 衝突或重跑的檢查失敗時打回。下次執行開始時，Runner 先把預設分支合併進 worktree 但不提交，由執行者解決。衝突標記只檢查 Runner 留下衝突的檔案；工作目錄重建過而分支內有 merge commit 時，改查所有變更的檔案。二進位檔與只有一邊刪除的檔案沒有衝突標記，所以執行者沒有重新寫入、刪除或 `git add` 的檔案一律當成未解決而打回。

變更範圍以卡片分支與預設分支的分岔點計算，只看淨變更，所以執行者可以自行 rebase 或 merge 預設分支。

目標 repo 有未提交變更、未在預設分支、有未完成的 Git 操作，或 fast-forward 會覆蓋被忽略的檔案（例如 `.env`）時，卡片轉 `blocked` 並附上 git 的原因。合併時的其他錯誤也一樣。預設分支確實包含成果後才標記 `done`；合併當下目標 repo 被切到別的分支時轉 `blocked`，並附上還原方式。這種卡解除封鎖後回到 `in_review`，直接重新驗收與合併，不重跑執行者。快轉後會更新目標已初始化的子模組。更新失敗時，任務轉 `blocked` 並保留已套用的成果，請更新子模組後再重新開始。

`projects.yaml` 的 `auto_merge` 預設為 `true`。設為 `false` 時驗收通過即完成，保留卡片分支供人合併。自動合併成功後預設移除 worktree 和分支，可用 `keep_merged_branch: true` 保留分支，或用 `keep_merged_worktree: true` 同時保留兩者。只交回報的任務完成後會刪除沒有自己提交的分支。

### 專案指令

專案可由 `projects.yaml` 預設定義，或透過 UI／API 登記至本機 `settings.db`（兩者合併讀取）。專案設定可選填 `setup`（例如 `uv sync`）：Runner 每次建好或沿用 worktree 後、啟動執行者前，在沙盒外於 worktree 執行它，輸出寫入 run 目錄的 `setup.log`。失敗時該 run 記為失敗，不啟動執行者；worktree 內有待解決的衝突時例外。從 UI 登記專案時，`setup`、`test`、`lint` 留空會依專案檔案自動偵測（`uv.lock` 或含 `[project]` 的 `pyproject.toml` → `uv sync`，依內容再加 `uv run pytest`、`uv run ruff check`；`package.json` → 依 lockfile 選 `npm ci`、`pnpm install --frozen-lockfile` 等，只偵測安裝指令，因為 `test`／`lint` 不經 shell 執行）。

`setup` 產生或改動的檔案不算卡片的變更，除非執行者後來又改了它。檢查指令產生的檔案在檢查後移除；若檢查指令改動的是這張卡提交的檔案則打回，因為通過檢查的內容和提交的不同。

### 排程工具

排程可指定工具箱裡的工具。到期時先執行工具，再依結果決定要不要開卡：

| 結果 | 動作 |
|---|---|
| `ok` | 只記錄摘要，不開卡 |
| `needs_ai` | 照排程的任務內容開卡，附上工具的資料 |
| `needs_person` | 開人工卡 |
| 失敗、逾時、輸出格式不符、停用或等待權限 | 照排程的任務內容開卡，與沒有工具時相同 |

- 到期時先寫一筆 `pending` 的 `tool_runs`，執行完再用同一筆交易寫入結果並開卡。中途重啟時會重新執行，不會漏掉或重複開卡。
- 工具所需的任務卡與網頁由 Runner 先讀好，從 stdin 傳入，另附上一次的輸出。只讀公開網站，轉址不能離開原網站，每頁上限 1 MB、45 秒。
- 工具在 Landlock 加 seccomp 的沙盒執行：只能寫自己的暫存目錄，不能連網、開子行程、讀取其他檔案或更改其他檔案的權限。工具仍看得出某個路徑是否存在。上限為 30 秒、512 MB 記憶體、1 MB 輸出。需要 x86-64 Linux 與 Landlock ABI 6。環境不支援時不能新增工具，既有排程改由 AI 執行。
- 同一版本在排程中連續失敗 3 次就自動暫停。提交新版本後恢復。人手動暫停的不會自動恢復。
- 到期時開不出卡（例如它要等的卡已經取消）時，只暫停這個排程並顯示原因，其他排程照常。
- 沒有工具的排程，在第 3 次開卡時請執行者判斷步驟是否固定，只提示一次。執行者在這張卡提交的工具會直接用在該排程。

## 四層驗收

1. **執行者自評**。依 `verification-gate` 檢查並提交結果與 artifact。
2. **自動檢查**。Runner 檢查新 commit 與變更範圍，並執行職位的 `verify.checks`。[交回報的卡](providers.md#寫入能力)只檢查有沒有交件，不要求 commit。既有寫入類職位省略 `verify` 時，沿用專案的 `test` 和 `lint`。自動檢查失敗時打回。
3. **獨立審查**。開關開啟且有 `rubric` 或卡片 `acceptance` 時，自動檢查全數通過才執行。Runner 以 `review_tier` 選擇模型，優先避開執行者用過的 provider 與模型。全新 session 只取得條件、diff 或 artifact，以及自動檢查摘要。每條回傳 `pass`、`fail` 或 `unsure` 與理由。全數通過即通過驗收，有 `fail` 即打回，只有 `unsure` 或無法解析時轉 `blocked`。選到的帳號登入過期或額度用完時改用其他帳號；都不能用時卡片在 `in_review` 等候，連專案檢查也先不跑。審查用量計入卡片及每日預算，但單卡上限不會擋下審查。
4. **人**。處理 `blocked` 的卡片（再審查一次、寫下要改的地方或直接通過），檢視與合併分支。

獨立審查的 JSON 回應使用 `results` 陣列，每條包含從 1 起算的 `criterion`、判定 `status` 和理由 `reason`。

`runner/config.yaml` 的 `verification.review` 預設為 `off`。`org review on|off` 將覆寫值保存在 runtime，`org status` 和網頁 UI 顯示生效設定。關閉時，自動檢查通過即可進入合併流程或直接完成。卡片完成時標記 `review_skipped: true`。重新開啟只影響尚未完成的卡片。

執行前準備失敗或缺少附件時，任務直接封鎖，請排除原因或重新附加檔案後再開始。未完成任務、未結束排程及等候中的對話使用的附件不會因期限而清除。

專案檢查的時間上限由 `runner/config.yaml` 的 `limits.check_timeout_seconds` 設定，預設 600 秒；逾時會封鎖任務並丟棄檢查留下的檔案，請調整指令或上限後重新開始。
