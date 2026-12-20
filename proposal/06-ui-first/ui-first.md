# UI 優先

狀態：已採納（2026-12-20）

採納內容寫入 `status-ui.md`、`runner.md`、`agent-org-bootstrap.md` 與 `cli-adapters.md`。

同時啟動 Runner 和本機 UI，讓使用者在網頁完成登入、新增專案，並直接與 orchestrator 對話。保留分開啟動與終端機對話的入口。

每則訊息透過 Runner 既有的無頭執行路徑處理，同一人一次一輪。對話與卡片關聯留在看板資料庫，UI 透過 JSON 與 SSE 讀取，人工寫入沿用本機來源與權杖檢查。
