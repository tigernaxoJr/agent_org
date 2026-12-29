# 外部 agent 的 API

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

設計來源：[提案 08](../../proposal/08-agent-api/agent-api.md)。

`org start` 與 `org ui` 在同一個埠的 `/api/v1` 提供 JSON API，讓 Agent Org 以外的 agent 與腳本交辦工作、追蹤進度。網頁自己用的 `/api/...` 不是公開介面，隨時會變（見 [status-ui.md](status-ui.md)）。

端點與欄位只定義在 `src/agent_org/api/agent.py` 的 `ROUTES`，`GET /api/v1/openapi.json` 由它產生。這裡只寫規則。

## 存取權杖

- 由人建立並命名（網頁「設定 → 外部工具」或 `org token create <名稱>`），一個 agent 一個，可隨時撤銷，撤銷後立即失效。
- 只在建立時顯示一次。看板只存 SHA-256 雜湊，因為職位的執行程序讀得到 runtime 目錄。
- 請求用 `Authorization: Bearer <權杖>`。只有 `/api/v1` 與 `/api/v1/openapi.json` 不用權杖。
- 權杖不分權限等級。持有者可以登記專案並指定安裝與檢查指令，Runner 會在沙盒外執行，所以等同能在這台電腦執行指令，只能交給信任的 agent。
- 權杖屬於 runtime，切換 runtime 後要重新建立。

## 能做與不能做

| 能做 | 只有人能做 |
|---|---|
| 讀現況、卡片與結果 | 核准職位、調整職位路由與模型 |
| 開卡、取消卡片、把封鎖的卡片放回排隊 | 登入 CLI |
| 上傳與下載檔案、下載任務的產出 | 清理或釘選檔案 |
| 與 orchestrator 對話、停止目前這輪 | 建立與撤銷權杖 |
| 登記專案 | 建立、切換或刪除 runtime |
| 暫停與恢復派工 | 並發上限、獨立審查開關 |

## 約定

- 除了上傳檔案，寫入都用 JSON，不認得或缺少的欄位回 400。錯誤一律是 `{"error": "原因"}`。
- 上傳檔案時，請求內容就是檔案本身，檔名以百分號編碼放在 `X-Filename`，例如 `curl --data-binary @report.csv -H 'X-Filename: report.csv'`。表單（multipart）回 415。回傳的 `id` 填進開卡或訊息的 `attachments`。
- 任務的現存交件列在 `result.artifacts`，用 `/runs/{result.run_id}/artifacts/{路徑}` 下載。已清理或刪除的路徑列在 `result.artifacts_gone`。
- 用 `GET /artifacts` 讀成果庫，傳 `?card=<id>` 可篩選任務。最多回傳 2,000 筆，總用量仍包含整個成果庫。用 `GET /cards/{id}/artifacts.zip` 下載最新一次交件的現存檔案。
- 卡片只能交給 `/status` 列出的職位。執行長只安排工作，要交辦給執行長請用 `/messages`。
- 對話只有一條，由使用者與所有外部工具共用。`author` 是送出訊息的權杖名稱，使用者與執行長為 `null`；`reply_to` 是這則回覆所回答的輪次。
- `/messages` 不做摘要，只遮蔽機密與本機路徑。預設是最近 50 輪；還有更早的內容時，`earlier` 是讀取前一段的路徑（與本 API 的其他路徑一樣，接在 `/api/v1` 後面），沒有則為 `null`。也可以用 `after`、`before`、`limit` 指定範圍。
- 每則訊息的 `request` 是所屬工作的 ID。`POST /messages` 附上它就是接續那件工作，執行長會拿到原始需求、任務與成果。沒有附上時，執行長仍能查到先前完整的對話（見 [session.md](session.md#執行長記得多少)）。
- `/attachments` 以 `truncated` 表示還有沒列出的檔案。一輪對話失敗時，原因在 `error`。
- 讀取單張卡片或單輪對話時，`wait`（最多 60 秒）會等到有結果或時間到才回應，不必密集輪詢。
- 開卡可以自帶 `id`，重送同一個 `id` 會回 409 而不會重複開卡。
- 與網頁共用同一套檢查與寫入邏輯，操作紀錄的 `who` 是 `agent:<權杖名稱>`。
- 伺服器預設只監聽 127.0.0.1，`Host` 的規則與網頁相同（見 [status-ui.md](status-ui.md#人工寫入phase-2org-ui)）。帶有瀏覽器 `Origin` 的請求必須來自同一個來源，其他網站無法借用權杖。
- 文字的遮蔽規則與網頁相同，憑證、email 與本機路徑顯示為 `[redacted]`。不回傳 session ID、設定目錄或執行紀錄的位置。
