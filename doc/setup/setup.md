# Agent Org 搭建指南

本指南供 coding agent 協助使用者搭建；使用者只要在本資料夾說「幫我啟動 Agent Org」。最簡單的路徑是第 7 步的啟動檔，它會自己檢查 Git 與 uv、安裝依賴並啟動；以下步驟用於排查或手動搭建。Windows 已實測；其他作業系統是否能完整運作待確認。不得讀取或回報憑證，也不得貼出 CLI 設定目錄內容；登入與密碼輸入一律由使用者自行操作。

1. **確認工具**：檢查 `uv --version` 與 `git --version`。缺少時依各工具的官方安裝方式安裝，並重新開啟或更新終端機環境。
   **確認成功**：兩個指令都能顯示版本。
2. **取得專案**：clone 使用者指定的 repo，或確認既有目錄是正確的 Agent Org repo，進入該目錄。
   **確認成功**：可看到 `pyproject.toml`、`runner/config.yaml` 與本指南。
3. **安裝依賴**：執行 `uv sync`。
   **確認成功**：指令成功結束，且 `uv run org --help` 顯示指令說明。
4. **設定 runtime**：預設值 `../../agent_org-runtime`（repo 旁的 `agent_org-runtime` 目錄）通常可直接使用；若在容器或自訂資料目錄執行，可設定環境變數 `ORG_DATA_DIR`（`settings.db` 與預設 `runtime/` 都會落在該目錄下）。啟動後也可直接從網頁設定頁建立或切換 runtime（寫入本機 `settings.db`，不改寫 `runner/config.yaml`）。runtime 必須在 repo 外與系統暫存目錄外；程式會檢查系統暫存目錄、`TMPDIR`、`TEMP`、`TMP` 與平台對應暫存路徑，並拒絕其中的目錄。
   **確認成功**：執行 `uv run python -c "from agent_org.config import load_config; load_config()"`，沒有路徑錯誤。
5. **確認 CLI**：確認 codex、claude、agy 至少一家已安裝且可執行，並請使用者確認有對應帳號。若需安裝，依該供應商官方說明辦理。
   **確認成功**：所選 CLI 的版本指令可執行；不讀取登入資料。
6. **校驗設定**：執行 `uv run org validate`。
   **確認成功**：指令成功結束；若有錯誤，依訊息修正並重試。
7. **啟動**：Windows 執行 `start.cmd`，其他系統執行 `sh start.sh`（等同 `uv run org start`），保持程序運行。
   **確認成功**：本機網頁開啟；若瀏覽器未自動開啟，檢查終端機顯示的網址。接著交給使用者在 UI 引導中自行登入 CLI 並登記專案；也可由使用者自行執行 `org login`。登記專案時安裝依賴、測試、靜態檢查三個指令可留空，系統會依專案檔案自動偵測（Python／uv 專案偵測三項，Node 專案只偵測安裝指令），結果寫入本機 `settings.db` 並顯示在專案頁（不改寫 `projects.yaml`）。

## 常見問題

- 再次啟動時顯示 Agent Org 已在執行：網頁會直接開啟，不會啟動第二份。
- 顯示「埠 … 已被占用」：這個埠被其他程式使用。關閉該程式，或用 `uv run org start --port <其他埠>`。
- 顯示「這個 runtime 上次沒有刪除完成」：執行 `uv run python .agents/skills/run-agent-org/reset-runtime.py --delete <runtime 路徑>` 再刪除一次，或把 `runner/config.yaml` 的 `runtime_root` 改成其他目錄。
- 顯示「無法在…建立鎖定檔」：`runtime_root` 的上層目錄不能寫入。調整權限，或改用其他目錄。
- `uv run org` 顯示 program not found：執行 `uv sync --reinstall-package agent-org`，再以 `uv run org --help` 確認。
- Windows 上 codex 沙盒留下無法刪除的快取目錄：參考 [CLI adapter 的實測與清理說明](../agent-org-bootstrap/cli-adapters.md)。
