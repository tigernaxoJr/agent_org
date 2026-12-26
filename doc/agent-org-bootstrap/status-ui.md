# 讀取 API 與狀態 UI

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

設計來源：[提案 02](../../proposal/02-providers-capacity-ui/providers-capacity-ui.md)、[提案 05](../../proposal/05-role-verification/role-verification.md)、[提案 06](../../proposal/06-ui-first/ui-first.md)、[提案 07](../../proposal/07-runtime-settings/runtime-settings.md)。給外部 agent 的介面另見 [api.md](api.md)。

## 原則

- **只有一組讀取 API**：UI、`org status`、orchestrator 的工具都讀同一組 API，數據才不會各說各話。
- **UI 不存自己的狀態**：它只是看板與 runtime 狀態的另一個檢視。
- **UI 的寫入只限人工操作**：登入、登記專案、與 orchestrator 對話、核准職位、調整職位路由、解除封鎖、管理外部 agent 的存取權杖與調整 Runner 設定。
- **只監聽 localhost**；不顯示任何憑證、email 或組織名稱。

## 讀取 API（Runner 提供；可用 MCP 實作）

| 端點 | 內容 |
|---|---|
| `board` | 各狀態的卡片、`review_skipped` 與目前獨立審查開關 `review_enabled`；進行中的卡附上職位、run、provider/模型、已執行時間 |
| `card_history(id)` | 卡片的 `review_skipped`；時間軸包含開卡、領單、執行、獨立審查、打回原因與 token 成本，run 的 `phase` 為 `execute` 或 `review` |
| `providers` | 各 profile 的登入狀態、額度桶、可用等級；以及 adapter 狀態（CLI 版本是否已驗證、失效的能力） |
| `roles` | registry、版本、`draft` / `active` |
| `usage(group_by, since)` | 依職位、provider、日期統計 token 與快取命中率 |

orchestrator 的 `get_capacity()` 是 `providers` 的精簡版（見 [providers.md](providers.md#路由等級到實際模型)）。

## UI 頁面

設計準則：

- **顏色只代表狀態**：藍是執行中、琥珀是驗收中或要留意、綠是完成、紅是封鎖或失敗、灰是等待。按鈕、圖表與一般數字都用墨色。
- **先列需要人處理的事**：封鎖、待核准職位、登入過期與額度用盡會在導覽列顯示件數，並列在看板最上方；沒有就不出現。
- **看得到誰在工作**：側欄「當班」列出進行中的 run 與待命的職位，每一頁都看得到。

| 頁面 | 內容 |
|---|---|
| 首次使用引導 | 顯示登入、專案及第一輪對話的完成狀態。建立空白專案時，系統在工作區儲存第一個本機版本 |
| 外框 | 導覽列、「當班」與最後更新時間；`Ctrl K` 可搜尋卡片或跳到任何頁面。手機改用底部分頁列。介面檔案沒有載入完成時會說明原因，服務恢復後自動重新載入 |
| 對話 | 與 orchestrator 對話（回覆以 Markdown 顯示，只產生固定幾種元素，連結限 http 與 https）、開新 session、停止目前這輪、查看建立的卡片。每則回覆顯示 CLI、模型、effort 與 profile，服務選單旁顯示下一輪的路由設定；有職位草稿時在輸入框上方列出並可直接核准。外部 agent 送的訊息標示其名稱；沒送出的草稿留在該分頁，重新整理後還在 |
| 設定 → 專案管理 | 建立、匯入或移除專案，也可設定個別專案的遠端伺服器。建立或匯入時，可在進階設定自訂檢查指令及是否在驗收通過後自動套用成果。自動套用只會更新本機專案。 |
| 專案管理 → 排程 | 在專案內新增、修改、暫停、繼續及結束排程。顯示下次執行、最近一次是否略過與最近卡片。調度者也可在對話中建立排程。 |
| 看板 | 「需要你處理」清單，以及各狀態的卡片、職位、provider/模型、已執行時間與「未審查」標示；可依專案篩選卡片，從欄位跳到任務歷史時會帶入該專案；頁首顯示派工狀態與獨立審查開關，暫停時可直接恢復 |
| 任務歷史 | 每張卡的時間軸與「未審查」標示；索引可搜尋、依專案、狀態或未審查篩選，條件保存在網址 |
| 帳號與額度 | 各 profile 登入狀態、各額度桶的剩餘與重置時間、觀察時間；過舊或 `unknown` 的數據要標示；CLI 版本未驗證時顯示警告 |
| 職位 | registry、版本、偏好 CLI 的模型與 effort。草稿與啟用職位可調整允許的 CLI、偏好與備援 CLI、預設等級，以及各 CLI 的模型與 effort |
| 用量 | token 用量與快取命中率 |
| 設定 | 派工開關、並發上限、獨立審查開關、建立與撤銷外部 agent 的存取權杖、建立或切換 runtime、確認永久刪除及操作紀錄（標示是人、orchestrator 或哪個外部 agent） |

## 階段

| 階段 | 內容 |
|---|---|
| Phase 1 | 讀取 API、`org status` 與已提前實作的網頁 UI（`org ui`） |
| Phase 2 | UI 的人工寫入動作（見下方「人工寫入」） |
| UI 優先 | 一體啟動、首次使用引導、專案設定與網頁對話 |

## 本機 HTTP 介面

`org api` 在 localhost 提供唯讀 JSON：`/board`、`/card_history/{id}`、`/providers`、`/roles`、`/usage`；`org ui` 提供網頁介面。

看板回傳狀態分類、卡片識別、標題、職位、狀態、執行及容量摘要。未完成的卡全部回傳；`cards.done` 只有最近完成的 50 張，由舊到新，`/board?done=all` 回傳全部。`counts` 是各狀態的總數。執行中的工作有開始時間 `started_at`，網頁用它自己計時。歷史另含描述、驗收條件、狀態轉換、經過濾的打回與封鎖原因，以及執行紀錄；目前封鎖中的卡在 `card.blocked_reason` 有最近一次的原因。provider 回傳登入狀態、額度、模型與 adapter 狀態；職位回傳識別、版本、狀態與路由摘要；用量回傳分組、執行次數、token 數與快取命中率。

HTTP 回應不回傳憑證、session ID、設定目錄或 artifact 路徑，也不直接回傳原始提交內容、檢索內容或 lesson 內容；文字欄位會遮蔽可能的敏感資訊。

`/api/board`、`/api/card_history/{id}` 與 `/api/chat` 的回應帶有 `ETag`。看板沒有任何寫入時，帶相同 `If-None-Match` 的請求只回 304，不讀資料也不傳內容，網頁沿用上一次的結果。最後一輪對話還在進行時不提供 `ETag`，因為讀取對話也負責收回伺服器中斷後留下的那一輪。

網頁的下列端點使用 `/api` 前綴。對話回傳使用者與 orchestrator 的訊息本文，執行錯誤只回傳寫好的說明，不含 CLI 的原始輸出。

| 端點 | 回應 |
|---|---|
| `GET /api/onboarding` | `{steps:[{id,done}]}`，順序為 `login`、`project`、`chat`。登入須為職位允許的 provider，對話須完成至少一輪。 |
| `GET /api/roles/models?refresh=1` | 各 CLI 可選的模型：`{<cli>:{source,supports_effort,models:[{model,label,efforts,default_effort}]}}`。`source` 為 `cli` 表示清單取自 CLI 的 `list_models`（伺服器快取 10 分鐘，取不到時快取 1 分鐘，`refresh=1` 重取），否則為 `catalog`，只含 `providers.yaml` 的等級模型與執行紀錄裡看過的模型。職位頁的模型與 effort 下拉選單用這份清單，另有「自訂」可輸入其他名稱。 |
| `GET /api/projects` | 專案陣列。每筆有 `id`、`default_branch`、`test`、`lint`、`auto_merge`、`repo_exists`、`repo_display`。未設定的檢查命令為 `null`，repo 顯示名只取目錄名。 |
| `POST /api/projects` | 匯入接受 `{id,repo,test?,lint?,auto_merge?}`。`repo` 可為已有版本的資料夾或遠端網址。建立空白專案時改用 `create_empty: true`，在工作區建立空白版本。兩者都寫入本機 `settings.db` 並回傳 201。重複代號或建立時遇到同名資料夾回傳 409。 |
| `GET /api/projects/{id}/remote` | 回傳 `{configured,url}`。含憑證的既有網址以 `null` 表示。 |
| `POST /api/projects/{id}/remote` | 接受 `{url}`，設定專案的主要遠端伺服器並回傳 `{configured,url}`。此操作只儲存連線資訊。 |
| `POST /api/projects/{id}/delete` | 從本機 `settings.db` 移除已登記的專案，並保留本機專案資料夾。若有進行中的任務、未結束的排程，或專案定義在 `projects.yaml` 則回傳 409，找不到回傳 404。 |
| `GET /api/projects/{id}/schedules` | 回傳 `{schedules,roles}`，包含本專案的排程與可接任務的職位。 |
| `POST /api/projects/{id}/schedules` | 建立排程，接受 `{card,timezone,start_date,time,weekdays?,end_date?}`。日期用 `YYYY-MM-DD`，時間用指定時區的 `HH:MM`。星期一是 1，星期日是 7。空星期清單表示單次。 |
| `POST /api/projects/{id}/schedules/{schedule}/{action}` | `edit` 使用與建立相同的資料。另有 `pause`、`resume`、`end`。修改與繼續會依未來時間計算下次觸發。 |
| `GET /api/chat?after=N&limit=M` | `{busy,provider,earlier,messages}`。`limit` 只取最近 M 輪，`earlier` 表示還有更早的訊息沒有回傳。頂層 `provider` 是最新一輪的 `{provider,profile,model,effort}`，尚未選定時為 `null`。每則訊息有 `{turn,role,text,at,cards}`，orchestrator 回覆另含同樣四個路由欄位，模型以 CLI 回報為準。停止或失敗的那一輪保留已顯示的文字，回覆標 `partial:true`；失敗原因在使用者訊息的 `error`。由外部 agent 送出的訊息另含 `author`。未指定 `after` 時從頭回傳。 |
| `POST /api/chat` | 接受 `{text,provider?}`，回傳 202 與 `{turn}`；已有一輪進行時回傳 409。省略 provider 時用職位路由。 |
| `GET /api/chat/stream?turn=N` | 使用 POST 回傳的 turn。路由選定後，每條 SSE 連線送一次 `route {provider,profile,model,effort}`，其餘事件為 `delta {text}`、`card {id,title,state}`、`error {message}`，最後送 `done {status}`。閒置約 5 秒送一行 SSE 註解，用來發現已關閉的連線。status 為 `ok`、`stopped` 或 `error`，已完成的串流可重讀。前端收到 `done` 後關閉 `EventSource`，避免自動重連。 |
| `POST /api/chat/stop` | `{stopping:bool}`，旗標表示目前是否有一輪收到停止請求。 |
| `POST /api/chat/new` | 保存交接摘要並回傳 `{new:true}`，下一輪開新 session。忙碌時回傳 409。 |

新增專案和對話 POST 沿用人工寫入檢查與稽核。稽核只記動作和識別碼，對話文字由本機 `board.db` 保存。

## 人工寫入（Phase 2，`org ui`）

寫入由 `org start` 與 `org ui` 共用的網頁伺服器提供。每個 `POST /api/...` 都要通過以下檢查。Host 為 localhost，`Origin` 為同一個本機來源（`Sec-Fetch-Site` 若有必須是 `same-origin`），`Content-Type` 為 `application/json`，並傳入行程啟動時嵌在 `index.html` 的權杖（`X-Org-Token`）。

`GET /api/...` 帶有 `Sec-Fetch-Site` 且不是 `same-origin` 或 `none` 時回傳 403，因為有些讀取會啟動 CLI。`/api/v1` 不受此限。

伺服器關閉期間仍可讀取，寫入一律回傳 409，只有停止對話例外。未預期的錯誤只回傳固定文字，完整內容寫在終端機。寫入已完成但 `audit.jsonl` 寫不進去時，回應仍是成功，終端機會有警告。

| 端點 | 動作 |
|---|---|
| `POST /roles/{id}/approve` | 職位 `draft → active`：同時改 `role.yaml` 與 `registry.yaml`（保留註解），寫入前在副本上跑與 `org validate` 相同的校驗，失敗就不寫入並回傳相對路徑的錯誤 |
| `POST /roles/{id}/routing` | 更新草稿或啟用職位的路由覆寫並存入本機 `settings.db`（不改寫 `role.yaml` 與 `registry.yaml`，職位版本號不變）。可只提交要變更的欄位，覆寫欄位送空字串可清除，寫入前依 `schemas/role.schema.json` 校驗。 |
| `POST /cards/{id}/unblock` | `blocked → queued`，可附人工備註（≤ 500 字，記為該次轉換的原因，`card_history` 經過濾後顯示）；`retry_count` 不歸零 |
| `POST /cards/{id}/resolve` | 把請人處理（`human_action`）或申請職位（`role_request`）的卡標為已處理，`queued`、`blocked` → `done`。一般工作卡回傳 409，只能由檢查完成 |
| `POST /settings/concurrency` | 更新本機 `settings.db` 的 `max_concurrency`（1–32），不改寫 `runner/config.yaml`。Runner 每輪派工重新讀取，已開始的工作會繼續執行 |
| `POST /settings/review` | 獨立審查開關，同 `org review on|off` |
| `POST /dispatch` | 接受 `{enabled}`，暫停或恢復派工，同 `org stop`、`org resume-dispatch` |
| `POST /tokens` | 接受 `{name}`，建立外部 agent 的存取權杖並回傳 `{name,token}`。權杖只在這次回應出現 |
| `POST /tokens/{name}/revoke` | 撤銷權杖，立即生效 |
| `POST /settings/runtime` | 接受 `{action,path,confirm?}`。`create` 建立空白 runtime，`switch` 使用現有 runtime，`delete` 永久刪除指定 runtime，須將 `confirm` 設為相同路徑。作用中的 `runtime_root` 存入本機 `settings.db`（不改寫 `runner/config.yaml`）。回傳 202 與操作識別碼。內建 Runner 等已開始的工作完成，網頁在原網址重新連線。`create` 沿用目前的獨立審查設定。刪除目前的 runtime 會先切到空白目錄；沒有刪完時，舊路徑會留在「上個路徑」供再次刪除。路徑不能用時回傳 400 與原因，例如和已登記的專案重疊、在另一個 runtime 裡面，或要刪的目錄含有不是 Agent Org 建立的內容。目標的資料庫打不開時維持原本的 runtime。 |
| `POST /login` | 依 profile 啟動官方 CLI 登入。本機可開終端機，遠端網頁提供官方登入連結。Codex 使用一般瀏覽器登入，使用者完成授權後把回呼網址貼回 Agent Org。CLI 負責驗證、交換並保存 token |
| `POST /login/input` | 接受 `{id,text}`，將回應交給進行中的登入工作階段。Codex 只接受符合該次授權的本機回呼網址，回呼內容不寫入操作紀錄 |

另有唯讀的 `GET /settings`、`GET /audit`。設定會回傳派工狀態、存取權杖的名稱與使用時間、目前的 runtime 路徑、上一個可快速選取的路徑，以及最近一次 runtime 操作的結果。每次成功的寫入都追加到目前 runtime 的 `audit.jsonl`（`time`、`who`、`action`、`target`、`detail`）；`who` 是 `human-ui`、`human-cli`、`orchestrator` 或 `agent:<權杖名稱>`；`/audit` 不回傳備註內容。
