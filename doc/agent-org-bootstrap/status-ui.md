# 讀取 API 與狀態 UI

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

設計來源：[提案 02](../../proposal/02-providers-capacity-ui/providers-capacity-ui.md)、[提案 05](../../proposal/05-role-verification/role-verification.md)、[提案 06](../../proposal/06-ui-first/ui-first.md)、[提案 07](../../proposal/07-runtime-settings/runtime-settings.md)。給外部 agent 的介面另見 [api.md](api.md)。

## 原則

- **只有一組讀取 API**：UI、`org status`、orchestrator 的工具都讀同一組 API，數據才不會各說各話。
- **UI 不存自己的狀態**：它只是看板與 runtime 狀態的另一個檢視。
- **UI 的寫入只限人工操作**：登入、登記專案、與 orchestrator 對話、核准職位、調整職位路由、回覆並重新開始任務、接受成果、管理外部 agent 的存取權杖與調整 Runner 設定。
- **預設只監聽 127.0.0.1**，`--host` 可以改，例如在容器內；不顯示任何憑證、email 或組織名稱。

## 讀取 API（Runner 提供；可用 MCP 實作）

| 端點 | 內容 |
|---|---|
| `board` | 各狀態的卡片、`review_skipped` 與目前獨立審查開關 `review_enabled`；進行中的卡附上職位、run、provider/模型、已執行時間 |
| `card_history(id)` | 卡片的 `review_skipped`；時間軸包含開卡、領單、執行、獨立審查、打回原因與 token 成本，run 的 `phase` 為 `execute` 或 `review` |
| `providers` | 各 profile 的登入狀態、額度桶、可用等級；以及 adapter 狀態（CLI 版本是否已驗證、失效的能力） |
| `roles` | 職位名冊、版本、`draft` / `active`（檔案讀不出來時為 `invalid`） |
| `usage(group_by, since)` | 依職位、provider、日期統計 token 與快取命中率 |

orchestrator 的 `get_capacity()` 是 `providers` 的精簡版（見 [providers.md](providers.md#路由等級到實際模型)）。

## UI 頁面

設計準則：

- **第一次用就看得懂**：每頁標題下用一句話說明用途。介面用白話，卡片一律稱「任務」，狀態顯示為等待中（`queued`）、進行中（`claimed`）、檢查中（`in_review`）、需要協助（`blocked`）、完成（`done`）、已取消（`cancelled`）。
- **淺色為主**：預設淺色主題，使用者可改成深色或跟隨系統。內容放在白色面板上。
- **顏色分工**：松綠只用在主要按鈕、目前所在的頁面與使用者訊息。其餘彩色只代表狀態：藍是進行中、琥珀是檢查中或要留意、綠是完成、紅是需要協助或失敗、灰是等待。
- **照使用者的工作安排，不照資料種類**：操作單位是「一件工作」，也就是使用者交代的一件事與它拆成的所有任務。流程固定為交辦、執行、驗收、完成。主導覽只有工作台、所有工作與對話，其餘收在設定。
- **先列該使用者做的事**：工作台依序列出等你回覆、帳號與職位的問題、等你驗收、進行中、最近完成；沒有的區塊不出現。導覽列與分頁標題顯示等待使用者的件數。使用者允許後，分頁在背景時以瀏覽器通知提醒。職位設定讓任務不能開始時，和帳號問題列在一起。
- **就地處理**：回覆卡住的任務、結案、接受成果與要求修改都在看到問題的地方完成，不必換頁找按鈕。
- **圖示固定對應意義**：同一種狀態在每一頁用同一個圖示與顏色，並一律搭配文字。
- **職位顯示名稱**：各頁顯示職位的 `title`，`orchestrator` 固定顯示「執行長」。代號只列在職位頁，或在職位沒有名稱時代替。
- **不誇大成果**：執行者自己附的依據只標示「附了依據」，只有獨立審查通過才顯示為通過；沒有回報的標準照實標示。
- **打到一半的內容不會不見**：交辦、對話與回覆欄的草稿和附件留在該分頁，換頁或重新整理後還在。服務重新啟動時，其他表單有還沒存的內容就先不重新載入，只提示使用者。
- **看得到誰在工作**：側欄「AI 員工」列出進行中的 run 與待命的職位，每一頁都看得到。點員工會打開該職位的設定，點任務名稱會打開該任務。

| 頁面 | 內容 |
|---|---|
| 首次使用引導 | 顯示登入、專案及第一輪對話的完成狀態。電腦上還沒有 AI 工具時先提供安裝。建立空白專案時，系統在工作區儲存第一個本機版本 |
| 外框 | 「交辦新工作」按鈕、導覽列、「AI 員工」與最後更新時間；`Ctrl K` 可搜尋卡片或跳到任何頁面。手機改用底部分頁列。介面檔案沒有載入完成時會說明原因，服務恢復後自動重新載入 |
| 工作台（首頁） | 交辦輸入框，以及依「該使用者做什麼」排列的工作。卡住的任務直接顯示原因與回覆框，執行長的提問與沒有完成的安排也在這裡回答或重試。派工暫停時可直接恢復 |
| 所有工作 | 每件工作一列，可依狀態、專案與文字篩選，文字包含交辦的全文。看完一件返回時停在原本的位置。同一區的分頁可切換到看板與任務清單 |
| 單件工作 | 原始需求、所在階段、各任務的成果（摘要、驗收標準、檢查、變更的檔案、是否已套用到專案）、使用者對各任務回覆過的內容，與這件工作的對話。驗收時可接受成果，或寫下要改的地方交給執行長；修改開出的任務仍屬於同一件工作 |
| 對話 | 與 orchestrator 對話（回覆以 Markdown 顯示，只產生固定幾種元素，連結限 http 與 https）、開新 session、停止目前這輪、查看建立的卡片。每則回覆顯示 CLI、模型、effort 與 profile，服務選單旁顯示下一輪的路由設定；有職位草稿時在輸入框上方列出並可直接核准。外部 agent 送的訊息標示其名稱。執行長回覆時仍可送出下一則，排隊中的可以收回；停止或失敗的那一輪可以再試一次，或把文字與附件放回輸入框修改 |
| 設定 → 專案管理 | 建立、匯入或移除專案，也可設定個別專案的遠端伺服器。建立或匯入時，可在進階設定自訂檢查指令及是否在通過檢查後自動套用成果。自動套用只會更新本機專案。 |
| 專案管理 → 排程 | 在專案內新增、修改、暫停、繼續及結束排程。可指定先執行的工具。顯示下次執行、最近一次是否略過、工具結果與最近卡片。執行長也可在對話中建立排程。 |
| 看板 | 一句話的進度摘要、「需要你處理」清單，以及五個等寬的狀態欄；卡片同一版型、同一高度，列出編號、專案、標題、職位、一行現況（執行中為 provider/模型）與已執行時間，完整資訊在提示與任務頁；可依專案篩選卡片，從欄位跳到任務清單時會帶入該專案；頁首顯示派工狀態與獨立審查開關，暫停時可直接恢復 |
| 任務清單 | 每張卡的時間軸與「未審查」標示；索引可搜尋、依專案、狀態或未審查篩選，條件保存在網址 |
| 帳號與額度 | 各 profile 登入狀態、各額度桶的剩餘與重置時間、觀察時間；過舊或 `unknown` 的數據要標示；CLI 版本未驗證時顯示警告 |
| 職位 | 職位名冊、版本、偏好 CLI 的模型與 effort。草稿與啟用職位可調整允許的 CLI、偏好與備援 CLI、預設等級，以及各 CLI 的模型與 effort，並可閱讀與修改工作說明（`soul.md`）和職稱。工具權限與技能只列出，不能修改 |
| 工具箱 | 依路徑列出員工自製的技能與工具，以及唯讀的內建技能。顯示用途、排程執行與任務中使用的次數、失敗次數與估計省下的 token。單項頁有說明、程式、權限、版本與最近執行，可以暫停、還原上一版、改路徑。要求額外權限的工具列在最上方，可允許或拒絕 |
| 用量 | token 用量與快取命中率 |
| 設定 → 任務執行 | 派工開關、並發上限與獨立審查開關。設定的每個分頁只處理一件事，職位、帳號與額度、用量與專案也是其中的分頁 |
| 設定 → 外部工具 | 建立與撤銷外部 agent 的存取權杖 |
| 設定 → 資料 | 建立或切換 runtime、確認永久刪除 |
| 設定 → 操作紀錄 | 標示是人、orchestrator 或哪個外部 agent，以及操作的任務、工作或附件的名稱 |

### 成果

依專案、職位或檔名篩選，可按新舊或檔案大小排序。顯示成果庫的用量與上限，支援下載單檔、將一張任務的最新交件打包成 ZIP，以及批次刪除。預設隱藏舊版與已取消任務的成果。工作詳情會標出已清理或刪除的檔案。

成果庫容量不足時，任務維持 `in_review`，`dispatch_hold` 為 `artifact_quota`。工作列表把該工作列為 `needs_you`，工作頁與提醒可顯示任務的 `blocked_reason`。釋出空間或提高上限後，Runner 自動接續原本的交件。

## 階段

| 階段 | 內容 |
|---|---|
| Phase 1 | 讀取 API、`org status` 與已提前實作的網頁 UI（`org ui`） |
| Phase 2 | UI 的人工寫入動作（見下方「人工寫入」） |
| UI 優先 | 一體啟動、首次使用引導、專案設定與網頁對話 |

## 本機 HTTP 介面

`org api` 在 localhost 提供唯讀 JSON：`/board`、`/card_history/{id}`、`/providers`、`/roles`、`/usage`；`org ui` 提供網頁介面。

看板回傳狀態分類、卡片識別、標題、職位、狀態、執行及容量摘要，以及執行長這輪回覆的開始時間 `chat_since`。未完成的卡全部回傳；`cards.done` 只有最近完成的 50 張，由舊到新，`/board?done=all` 回傳全部。`counts` 是各狀態的總數。執行中的工作有開始時間 `started_at`，網頁用它自己計時。歷史另含描述、驗收條件、狀態轉換、經過濾的打回與封鎖原因，以及執行紀錄；目前封鎖中的卡在 `card.blocked_reason` 有最近一次的原因。provider 回傳登入狀態、額度、模型與 adapter 狀態；職位回傳識別、名稱、版本、狀態與路由摘要；用量回傳分組、執行次數、token 數與快取命中率。

HTTP 回應不回傳憑證、session ID、設定目錄或 artifact 路徑，也不回傳原始提交內容、檢索內容或 lesson 內容；文字欄位會遮蔽可能的敏感資訊。單件工作另回傳提交內容中的固定欄位：摘要、檢查、逐條依據與 repo 內的產出路徑，全部經遮蔽並限制長度。

一件工作的 ID 是 `c<turn>`（使用者交辦的那一輪對話，含之後的回答與修改輪）或 `t<card>`（不是從對話開的任務）。訊息一送出就是一件工作，任務還沒開出來時也看得到。執行長答完、沒有開出任務也沒有提問的對話不列出，用 ID 仍可開啟；執行長在這輪提出的職位還沒核准時照樣列出，狀態是 `running` 並帶 `awaits_role`。狀態依序判斷：

1. `needs_you`：有任務是 `blocked`，有請人處理、職位申請的任務還沒結案，或執行長的回覆在等使用者（`reply`）。
2. `running`：還有未完成的任務，或執行長仍在回覆。
3. `cancelled`：所有任務都取消了。
4. `to_review`：其餘任務全部完成，且完成時間晚於上次接受。
5. `accepted`：其餘。

最後一輪沒有完成，或沒有開任務而以問句結束時，`reply` 為 `{turn,failed,text}`，其餘為 `null`。使用者可以回答、重試，或用 `/requests/accept` 表示不用處理。

執行中的任務自己開出的任務，歸到同一件工作。升級到有驗收功能的版本前就完成的工作視為已接受。

接受只記錄使用者看過了，不影響合併；套用成果仍依專案的 `auto_merge`。登入過期的卡另有提示，不列為工作。

`/api/board`、`/api/card_history/{id}`、`/api/requests` 與 `/api/chat` 的回應帶有 `ETag`。看板沒有任何寫入時，帶相同 `If-None-Match` 的請求只回 304，不讀資料也不傳內容，網頁沿用上一次的結果。最後一輪對話還在進行時不提供 `ETag`，因為讀取對話也負責收回伺服器中斷後留下的那一輪。

網頁的下列端點使用 `/api` 前綴。對話回傳使用者與 orchestrator 的訊息本文，執行錯誤回傳寫好的說明，後面附 CLI 說的原因（已遮蔽並限制長度），不含其他原始輸出。

| 端點 | 回應 |
|---|---|
| `GET /api/onboarding` | `{steps:[{id,done}]}`，順序為 `login`、`project`、`chat`。登入須為職位允許的 provider，對話須完成至少一輪。 |
| `GET /api/roles/models?refresh=1` | 各 CLI 可選的模型：`{<cli>:{source,supports_effort,models:[{model,label,efforts,default_effort}]}}`。`source` 為 `cli` 表示清單取自 CLI 的 `list_models`（伺服器快取 10 分鐘，取不到時快取 1 分鐘，`refresh=1` 重取），否則為 `catalog`，只含 `providers.yaml` 的等級模型與執行紀錄裡看過的模型。職位頁的模型與 effort 下拉選單用這份清單，另有「自訂」可輸入其他名稱。 |
| `GET /api/roles/defaults` | 各 CLI 每個等級預設的模型與 effort：`{<cli>:{supports_effort,tiers:{<等級>:{model,effort}}}}`。 |
| `GET /api/cards/{id}` | 一個任務的摘要，另有 `description`、`acceptance` 與 `attachments`。 |
| `GET /api/requests` | `{requests,counts}`，最近更新的在前。已接受的只回最近 50 件，`?all=1` 回傳全部。每筆有 `{id,title,text,at,status,reply,origin,projects,updated_at,finished_at,accepted_at,cards,done,total}`。 |
| `GET /api/requests/{id}` | 同上，`text` 是全文，另有 `messages`，以及每個任務的 `description`、`acceptance`、`answers`（使用者回覆過的內容 `[{at,text}]`）、`branch`、`merged_sha`、`result`。`result.criteria` 是執行者自己的說明，`result.review` 是獨立審查的整體結論。`result.files` 只含這個任務自己的變更，最多 200 個；無法確定時為 `null`。 |
| `POST /api/requests/accept` | 接受 `{ids}`（1 到 500 個），回傳 `{accepted,skipped}`；不是 `to_review`、也沒有 `reply` 的會略過。 |
| `POST /api/requests/cancel` | 接受 `{id}`，取消這件工作尚未完成的任務，並停止正在安排它的那一輪對話。回傳 `{ok,cancelled}`，沒有可取消的內容時回傳 409。 |
| `GET /api/runs/{run}/artifacts/{路徑}` | 下載任務交付的檔案，只限該次執行列出的產出。`?inline=1` 讓瀏覽器直接顯示文字、JSON、PNG、JPEG、WebP 與 PDF，其他類型（包含 HTML 與 SVG）一律下載。 |
| `GET /api/attachments` | `{attachments,truncated}`，釘選的在前，其他由新到舊，最多 100 個。`truncated` 表示還有沒列出的檔案。 |
| `POST /api/attachments` | 上傳一個檔案，最大 25 MB。請求內容就是檔案本身，不是 JSON 或表單，檔名以百分號編碼放在 `X-Filename`。回傳 201 與檔案資料，其中的 `id` 供對話與開卡引用。過長的檔名會縮短並保留副檔名。 |
| `GET /api/attachments/{id}` | 下載附件，`?inline=1` 的規則同上。 |
| `POST /api/attachments/{id}/pin` | 接受 `{pinned}`，釘選的檔案不會被清理。 |
| `POST /api/attachments/from-artifact` | 接受 `{run_id,path}`，把一個產出存成可以再引用的附件。 |
| `POST /api/artifacts/cleanup` | 立即清理過期的附件與產出，回傳清理的數量。 |
| `GET /api/projects` | 專案陣列。每筆有 `id`、`default_branch`、`test`、`lint`、`auto_merge`、`repo_exists`、`repo_display`、`editable`。定義在 `projects.yaml` 的專案 `editable` 為 `false`。未設定的檢查命令為 `null`，repo 顯示名只取目錄名。 |
| `POST /api/projects` | 匯入接受 `{id,repo,test?,lint?,auto_merge?}`。`repo` 可為已有版本的資料夾或遠端網址。建立空白專案時改用 `create_empty: true`，在工作區建立空白版本。兩者都寫入本機 `settings.db` 並回傳 201。重複代號或建立時遇到同名資料夾回傳 409。 |
| `GET /api/projects/{id}/remote` | 回傳 `{configured,url}`。含憑證的既有網址以 `null` 表示。 |
| `POST /api/projects/{id}/remote` | 接受 `{url}`，設定專案的主要遠端伺服器並回傳 `{configured,url}`。此操作只儲存連線資訊。 |
| `POST /api/projects/{id}/update` | 修改 `setup`、`test`、`lint` 或 `auto_merge`。定義在 `projects.yaml` 的專案回傳 409。 |
| `POST /api/projects/{id}/delete` | 從本機 `settings.db` 移除已登記的專案，並保留本機專案資料夾。`delete_workspace: true` 會一併刪除，但只限工作區內以專案代號命名的資料夾。若有進行中的任務、未結束的排程，或專案定義在 `projects.yaml` 則回傳 409，找不到回傳 404。 |
| `GET /api/projects/{id}/schedules` | 回傳 `{schedules,roles,tools}`，包含本專案的排程、可接任務的職位與可用的工具。 |
| `POST /api/projects/{id}/schedules` | 建立排程，接受 `{card,timezone,start_date,time,weekdays?,end_date?,tool?}`。`tool` 為 `{id,input?}`。日期用 `YYYY-MM-DD`，時間用指定時區的 `HH:MM`。星期一是 1，星期日是 7。空星期清單表示單次。 |
| `POST /api/projects/{id}/schedules/{schedule}/{action}` | `edit` 使用與建立相同的資料。另有 `pause`、`resume`、`end`。修改與繼續會依未來時間計算下次觸發。 |
| `GET /api/library` | 工具箱的所有項目。每筆有 `id`、`title`、`description`、`kind`、`path`、`requested_path`、`role_id`、`version`、`newest`、`paused`、`permissions`、`asked`、`denied`、`usage`、`schedules`。`asked` 是等人決定的權限。內建技能標 `built_in:true`。 |
| `GET /api/library/{id}` | 同上，另有 `text`、`code`、`cases`、`versions`、`runs`。找不到回傳 404。 |
| `POST /api/library/{id}/{action}` | `assign` 接受 `{path}`，`path` 為 `null` 表示不同意擴大範圍。`allow` 與 `deny` 接受 `{permissions}`。`withdraw` 接受 `{version}`，停用該版並回到前一版。另有 `pause`、`resume`。 |
| `GET /api/chat?after=N&limit=M` | `{busy,provider,earlier,messages,queued}`。`queued` 是還在排隊的訊息 `[{id,text,at,provider,request,attachments}]`。`limit` 只取最近 M 輪，`earlier` 表示還有更早的訊息沒有回傳。頂層 `provider` 是最新一輪的 `{provider,profile,model,effort}`，尚未選定時為 `null`。每則訊息有 `{turn,role,text,at,cards}`，屬於某件工作時另有 `request`，orchestrator 回覆另含同樣四個路由欄位，模型以 CLI 回報為準。停止或失敗的那一輪保留已顯示的文字，回覆標 `partial:true`；失敗原因在使用者訊息的 `error`。由外部 agent 送出的訊息另含 `author`。未指定 `after` 時從頭回傳。 |
| `POST /api/chat` | 接受 `{text,provider?,request?,attachment_ids?}`，`request` 是這則訊息要修改的工作 ID，執行長會收到該工作的摘要。`attachment_ids` 是先上傳的檔案，一次最多 10 個。回傳 202 與 `{turn}`；已有一輪進行時排在下一個，回傳 `{queued:<id>}`。排隊的訊息存在看板，服務重新啟動後接著送。省略 provider 時用職位路由。 |
| `POST /api/chat/retry` | 接受 `{turn}`，把停止或失敗的那一則連同附件再送一次。回應同 `POST /api/chat`。 |
| `POST /api/chat/unqueue` | 接受 `{id}`，收回排隊中的訊息；已經送出時回傳 409。 |
| `GET /api/chat/stream?turn=N` | 使用 POST 回傳的 turn。路由選定後，每條 SSE 連線送一次 `route {provider,profile,model,effort}`，其餘事件為 `delta {text}`、`card {id,title,state}`、`error {message}`，最後送 `done {status}`。閒置約 5 秒送一行 SSE 註解，用來發現已關閉的連線。status 為 `ok`、`stopped` 或 `error`，已完成的串流可重讀。前端收到 `done` 後關閉 `EventSource`，避免自動重連。 |
| `POST /api/chat/stop` | `{stopping:bool}`，旗標表示目前是否有一輪收到停止請求。 |
| `POST /api/chat/new` | 保存交接摘要並回傳 `{new:true}`，下一輪開新 session。忙碌時回傳 409。 |

新增專案和對話 POST 沿用人工寫入檢查與稽核。稽核只記動作和識別碼，對話文字由本機 `board.db` 保存。

## 人工寫入（Phase 2，`org ui`）

寫入由 `org start` 與 `org ui` 共用的網頁伺服器提供。每個 `POST /api/...` 都要通過以下檢查。`Host` 為 `localhost`、`127.0.0.1` 或 `ORG_PUBLIC_ORIGIN` 的主機，`Origin` 與該請求的 `Host` 或 `ORG_PUBLIC_ORIGIN` 相同（`Sec-Fetch-Site` 若有必須是 `same-origin`），`Content-Type` 為 `application/json`（上傳檔案除外），並傳入行程啟動時嵌在 `index.html` 的權杖（`X-Org-Token`）。本機名稱不限埠號，因為容器可以發布成別的埠。其他名稱一律拒絕，否則外部網站可以把自己的網域指到這台電腦。

匯入專案與安裝 CLI 可能要幾分鐘，進行時不影響其他寫入，同一個專案代號或 CLI 重複送出時回傳 409。停止對話與暫停派工不等待任何其他寫入。

`GET /api/...` 帶有 `Sec-Fetch-Site` 且不是 `same-origin` 或 `none` 時回傳 403，因為有些讀取會啟動 CLI。`/api/v1` 不受此限。

伺服器關閉期間仍可讀取，寫入一律回傳 409，只有停止對話例外。未預期的錯誤只回傳固定文字，完整內容寫在終端機。寫入已完成但 `audit.jsonl` 寫不進去時，回應仍是成功，終端機會有警告。

| 端點 | 動作 |
|---|---|
| `POST /roles/{id}/approve` | 職位 `draft → active`：只改 `role.yaml` 的這一行，寫入前跑與 `org validate` 相同的校驗，失敗就不寫入並回傳錯誤。成功後結案標題寫明這個職位的 `role_request` 卡，並請執行長在原本的工作接著安排（`continued`）。寫入的位置見 [roles.md](roles.md#職位檔案放在哪裡) |
| `GET /api/roles/{id}` | `{id,title,version,status,soul,tools:{allow,deny},skills:[{name,description,preload}],revision,shipped_version}`。`soul` 是供人編輯的原文，不遮蔽。`shipped_version` 是程式後來附的新版本，沒有時為 `null`。技能讀不到時 `skills` 為 `null` |
| `POST /roles/{id}/definition` | 接受 `{soul,revision,title?}`，修改草稿或啟用職位的工作說明與職稱。`revision` 取自上一個端點，內容已被更新時回傳 409。版本號加一，所以下一次執行會開新的 session。寫入前跑與 `org validate` 相同的校驗，失敗時檔案都不變。`orchestrator` 的職稱不能修改 |
| `POST /roles/{id}/restore` | 停用自己改過的版本，改用程式附的新版。沒有新版時回傳 409 |
| `POST /roles/{id}/routing` | 更新草稿或啟用職位的路由覆寫並存入本機 `settings.db`（不改寫 `role.yaml`，職位版本號不變）。可只提交要變更的欄位，覆寫欄位送空字串可清除，寫入前依 `schemas/role.schema.json` 校驗。 |
| `POST /cards` | 開一個任務，欄位與檢查同外部 API 的 `POST /cards`（見 [api.md](api.md)）。不能指派給 `orchestrator` |
| `POST /cards/{id}/unblock` | `blocked`、`cancelled` → `queued` 或 `in_review`（見 [board.md](board.md) 的人工解除封鎖），可附人工備註（≤ 500 字，記為該次轉換的原因，`card_history` 經過濾後顯示）；`retry_count` 不歸零 |
| `POST /cards/{id}/accept` | 通過審查沒有結論的成果，`blocked → in_review`，之後只做自動檢查與合併。卡片的 `can_accept` 為 `false` 時回傳 409 |
| `POST /cards/{id}/cancel` | 取消尚未完成的任務，以及等它完成的任務，回傳 `{ok,cancelled}`。已結束或正在合併時回傳 409 |
| `POST /cards/{id}/resolve` | 把請人處理（`human_action`）或申請職位（`role_request`）的卡標為已處理，`queued`、`blocked` → `done`，可附備註。回傳接著開始的卡數 `waiting`；沒有卡在等、而且卡片來自對話時，請執行長接著安排並回傳 `continued:true`。一般工作卡回傳 409，只能由檢查完成 |
| `POST /settings/concurrency` | 更新本機 `settings.db` 的 `max_concurrency`（1–32），不改寫 `runner/config.yaml`。Runner 每輪派工重新讀取，已開始的工作會繼續執行 |
| `POST /settings/review` | 獨立審查開關，同 `org review on|off` |
| `POST /dispatch` | 接受 `{enabled}`，暫停或恢復派工，同 `org stop`、`org resume-dispatch` |
| `POST /tokens` | 接受 `{name}`，建立外部 agent 的存取權杖並回傳 `{name,token}`。權杖只在這次回應出現 |
| `POST /tokens/{name}/revoke` | 撤銷權杖，立即生效 |
| `POST /settings/runtime` | 接受 `{action,path,confirm?}`。`create` 建立空白 runtime，`switch` 使用現有 runtime，`delete` 永久刪除指定 runtime，須將 `confirm` 設為相同路徑。作用中的 `runtime_root` 存入本機 `settings.db`（不改寫 `runner/config.yaml`）。回傳 202 與操作識別碼。內建 Runner 等已開始的工作完成，網頁在原網址重新連線。`create` 沿用目前的獨立審查設定。刪除目前的 runtime 會先切到空白目錄；沒有刪完時，舊路徑會留在「上個路徑」供再次刪除。路徑不能用時回傳 400 與原因，例如和已登記的專案重疊、在另一個 runtime 裡面，或要刪的目錄含有不是 Agent Org 建立的內容。目標的資料庫打不開時維持原本的 runtime。 |
| `POST /login` | 依 profile 啟動官方 CLI 登入。本機可開終端機，遠端網頁提供官方登入連結。Codex 使用一般瀏覽器登入，使用者完成授權後把回呼網址貼回 Agent Org。CLI 負責驗證、交換並保存 token |
| `POST /login/input` | 接受 `{id,text}`，將回應交給進行中的登入工作階段。Codex 只接受符合該次授權的本機回呼網址，回呼內容不寫入操作紀錄 |
| `GET /login/status?id=<id>` | 進行中登入的狀態、官方連結、裝置碼與 CLI 的輸出 |
| `POST /login/cancel` | 接受 `{id}`，結束進行中的登入 |
| `POST /cli/install` | 接受 `{provider}`，用官方指令安裝或更新該 CLI，回傳 `{ok,provider,version}` |

另有唯讀的 `GET /settings`、`GET /audit`。設定會回傳派工狀態、存取權杖的名稱與使用時間、目前的 runtime 路徑、上一個可快速選取的路徑，以及最近一次 runtime 操作的結果。每次成功的寫入都追加到目前 runtime 的 `audit.jsonl`（`time`、`who`、`action`、`target`、`detail`）；`who` 是 `human-ui`、`human-cli`、`orchestrator` 或 `agent:<權杖名稱>`；`/audit` 不回傳備註內容，另附操作對象的名稱 `name`。

## 登入與反向代理

設定 `ORG_ADMIN_PASSWORD` 後要先登入才能使用。`ORG_PUBLIC_ORIGIN` 是反向代理對外的網址，設定它時必須同時設定密碼，仍使用範例檔的密碼會拒絕啟動。`ORG_BASE_PATH` 是網址前綴，代理去掉或保留前綴都可以。去掉前綴的代理要自己把沒有結尾斜線的網址（例如 `/ai`）轉到 `/ai/`。

| 端點 | 動作 |
|---|---|
| `POST /auth/login` | 接受 `{username,password}`，成功時設定 session cookie。每人最多 64 個 session，超過時結束自己最舊的一個 |
| `POST /auth/logout` | 結束目前的 session |
| `GET /healthz` | 不用登入，給容器與負載平衡器檢查，不在 `/api` 之下 |

登入失敗以一分鐘為單位計算，達到上限時回傳 429：

- 同一來源對同一帳號 5 次，同一來源對所有帳號 20 次，同一帳號來自所有來源 20 次。登入成功不會清除先前的失敗。
- 曾在這次啟動後成功登入該帳號的瀏覽器單獨計算，別人猜密碼不會把本人擋在外面。
- 來源是連線的位址。設定 `ORG_PUBLIC_ORIGIN` 時改用 `X-Forwarded-For` 的最後一筆，也就是代理自己加上的位址，前面的內容可以偽造，不採用。所以對外開放時必須經過會附加這個標頭的代理，Traefik、Caddy 預設如此，nginx 要設定 `$proxy_add_x_forwarded_for`。
