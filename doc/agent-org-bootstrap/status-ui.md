# 讀取 API 與狀態 UI

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

設計來源：[提案 02](../../proposal/02-providers-capacity-ui/providers-capacity-ui.md)、[提案 05](../../proposal/05-role-verification/role-verification.md)、[提案 06](../../proposal/06-ui-first/ui-first.md)。

## 原則

- **只有一組讀取 API**：UI、`org status`、orchestrator 的工具都讀同一組 API，數據才不會各說各話。
- **UI 不存自己的狀態**：它只是看板與 runtime 狀態的另一個檢視。
- **UI 的寫入只限人工操作**：登入、登記專案、與 orchestrator 對話、核准職位、解除封鎖與調整 Runner 設定。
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

| 頁面 | 內容 |
|---|---|
| 首次使用引導 | 顯示登入、專案及第一輪對話的完成狀態 |
| 對話 | 與 orchestrator 對話、開新 session、停止目前這輪，以及查看對話所建立的卡片 |
| 專案 | 檢視或新增本機 Git 專案，顯示預設分支、自動檢查與合併設定 |
| 看板 | 各狀態的卡片、職位、provider/模型、已執行時間與「未審查」標籤；頂部狀態列顯示獨立審查開關 |
| 任務歷史 | 每張卡的時間軸與「未審查」標籤，索引可篩選未審查的卡片 |
| 帳號與額度 | 各 profile 登入狀態、各額度桶的剩餘與重置時間、觀察時間；過舊或 `unknown` 的數據要標示；CLI 版本未驗證時顯示警告 |
| 職位 | registry 與版本 |
| 用量 | token 用量與快取命中率 |
| 設定 | 並發上限、獨立審查開關、派工狀態（唯讀）與 UI 寫入的操作紀錄 |

## 階段

| 階段 | 內容 |
|---|---|
| Phase 1 | 讀取 API、`org status` 與已提前實作的網頁 UI（`org ui`） |
| Phase 2 | UI 的人工寫入動作（見下方「人工寫入」） |
| UI 優先 | 一體啟動、首次使用引導、專案設定與網頁對話 |

## 本機 HTTP 介面

`org api` 在 localhost 提供唯讀 JSON：`/board`、`/card_history/{id}`、`/providers`、`/roles`、`/usage`；`org ui` 提供網頁介面。

看板回傳狀態分類、卡片識別、標題、職位、狀態、執行及容量摘要；歷史另含描述、驗收條件、狀態轉換、經過濾的打回原因與執行紀錄。provider 回傳登入狀態、額度、模型與 adapter 狀態；職位回傳識別、版本、狀態與路由摘要；用量回傳分組、執行次數、token 數與快取命中率。

HTTP 回應不回傳憑證、session ID、設定目錄或 artifact 路徑，也不直接回傳原始提交內容、檢索內容或 lesson 內容；文字欄位會遮蔽可能的敏感資訊。

網頁的下列端點使用 `/api` 前綴。對話回傳使用者與 orchestrator 的訊息本文，執行錯誤只回傳固定訊息。

| 端點 | 回應 |
|---|---|
| `GET /api/onboarding` | `{steps:[{id,done}]}`，順序為 `login`、`project`、`chat`。登入須為職位允許的 provider，對話須完成至少一輪。 |
| `GET /api/projects` | 專案陣列。每筆有 `id`、`default_branch`、`test`、`lint`、`auto_merge`、`repo_exists`、`repo_display`。未設定的檢查命令為 `null`，repo 顯示名只取目錄名。 |
| `POST /api/projects` | 接受 `{id,repo,test?,lint?,auto_merge?}`。repo 要是本機 Git 工作目錄的絕對路徑，預設分支自動偵測。回傳 201 與新增的公開專案物件，重複 id 回傳 409，校驗失敗不寫入。 |
| `GET /api/chat?after=N` | `{busy,provider,messages}`。provider 尚未選定時為 `null`。每則為 `{turn,role,text,at,cards}`，`turn` 是訊息序號，`role` 為 `user` 或 `orchestrator`，`at` 為 Unix 秒。卡片為 `{id,title,state}`。未指定 `after` 時從頭回傳。 |
| `POST /api/chat` | 接受 `{text,provider?}`，回傳 202 與 `{turn}`；已有一輪進行時回傳 409。省略 provider 時用職位路由。 |
| `GET /api/chat/stream?turn=N` | 使用 POST 回傳的 turn。SSE 事件有 `delta {text}`、`card {id,title,state}`、`error {message}`，最後送 `done {status}`。status 為 `ok`、`stopped` 或 `error`，已完成的串流可重讀。前端收到 `done` 後關閉 `EventSource`，避免自動重連。 |
| `POST /api/chat/stop` | `{stopping:bool}`，旗標表示目前是否有一輪收到停止請求。 |
| `POST /api/chat/new` | 保存交接摘要並回傳 `{new:true}`，下一輪開新 session。忙碌時回傳 409。 |

新增專案和對話 POST 沿用人工寫入檢查與稽核。稽核只記動作和識別碼，對話文字由本機 `board.db` 保存。

## 人工寫入（Phase 2，`org ui`）

寫入由 `org start` 與 `org ui` 共用的網頁伺服器提供。每個 `POST /api/...` 都要通過以下檢查。Host 為 localhost，`Origin` 為同一個本機來源（`Sec-Fetch-Site` 若有必須是 `same-origin`），`Content-Type` 為 `application/json`，並傳入行程啟動時嵌在 `index.html` 的權杖（`X-Org-Token`）。

| 端點 | 動作 |
|---|---|
| `POST /roles/{id}/approve` | 職位 `draft → active`：同時改 `role.yaml` 與 `registry.yaml`（保留註解），寫入前在副本上跑與 `org validate` 相同的校驗，失敗就不寫入並回傳相對路徑的錯誤 |
| `POST /cards/{id}/unblock` | `blocked → queued`，可附人工備註（≤ 500 字，記為該次轉換的原因，`card_history` 經過濾後顯示）；`retry_count` 不歸零 |
| `POST /settings/concurrency` | 改 `runner/config.yaml` 的 `limits.max_concurrency`（1–32）。Runner 每輪派工重新讀取，已開始的工作會繼續執行 |
| `POST /settings/review` | 獨立審查開關，同 `org review on|off` |
| `POST /login` | 依 profile 啟動與 `org login` 相同的流程：Windows 開新的終端機視窗；其他平台或 UI 不是用預設設定啟動時，只回傳要執行的指令。系統不經手憑證 |

另有唯讀的 `GET /settings`、`GET /audit`。每次成功的寫入都追加到 runtime 的 `audit.jsonl`（`time`、`who: human-ui`、`action`、`target`、`detail`）；`/audit` 不回傳備註內容。
