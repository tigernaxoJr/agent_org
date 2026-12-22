# 設定頁管理 runtime

狀態：已採納並實作，介面見 [讀取 API 與狀態 UI](../../doc/agent-org-bootstrap/status-ui.md)

使用者可以在本機設定頁建立空白 runtime、切換現有 runtime，或在確認路徑後永久刪除 runtime。各 runtime 共用目前的專案登記和職位設定。

網頁與命令列共用路徑校驗、使用中檢查及刪除邏輯。網頁透過現有的同來源寫入檢查接受操作。切換或刪除目前的 runtime 前，內建 Runner 停止派工並等已開始的任務完成，網頁先關閉舊 runtime 的讀寫，再以同一個網址開啟結果。刪除目前的 runtime 時，先切到新的空白目錄，以便刪除失敗時網頁仍可回報並重試。
