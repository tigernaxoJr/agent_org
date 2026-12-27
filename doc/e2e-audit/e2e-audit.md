# Agent Org 全面端對端（E2E）測試與系統盤點

本目錄記錄以真實低階模型執行 Agent Org 全流程端對端測試後，整理出的功能缺陷、架構落差與改善優先序。

## 測試範圍與原則

- **真實執行**：不以假 adapter 代替，使用獨立的 `ORG_DATA_DIR` 與目標 Git 專案，從啟動、探測、登記專案、對話、提案與核准職位、上傳檔案、開卡派工、自動驗證與合併、產出下載／預覽／沿用、排程、外部 API、知識索引到稽核紀錄完整走過一次。
- **能力導向**：CLI 具體旗標與輸出格式以 [cli-adapters.md](../agent-org-bootstrap/cli-adapters.md) 與 `runner/adapters/*.yaml` 為準；本報告只記錄實測版本、日期、行為表現與系統面不足。

## 索引

- [標準端對端測試情境與驗收清單（S01～S12）](scenarios.md)：可重複執行的 12 項完整測試情境、前置步驟、預期斷言與 2026-12-28 最新實測結果。
- [2026-12-27 實測報告（agy 低階模型 `gemini-4-neon-low`）](findings-2026-12-27.md)：初次全面測試矩陣、實測數據、17 項問題清單（P0～P3）與修復驗證紀錄。

## 摘要結論（2026-12-27）

以 `agy 1.6.4`（低階模型 `gemini-4-neon-low`）在 Windows 11 針對 commit `0a17919` 執行完整 E2E 測試：

- **可順暢運作的核心路徑**：服務啟動與版本／額度探測、專案建立與測試驗證自動合併（無附件且有 `.gitignore` 時）、唯讀分析任務、產出下載／預覽（Markdown）／沿用至對話／釘選／路徑穿越防護、防 CSRF 與 XSS 標頭、排程 CRUD、外部 Agent API 權杖驗證與 OpenAPI、知識索引搜尋。
- **最嚴重的兩項阻斷問題（P0）**：
  1. **附件目錄 `.org-inputs/` 會被 Runner 自動 commit 進分支**，導致所有帶附件的任務卡 100% 在驗收失敗並陷入重試死循環。
  2. **無寫入沙盒的 CLI（如 `agy`）在寫入型職位上靜默卡死**，且 UI 誤導為「等 AI 帳號的額度恢復」，同時未提供開啟 `allow_unscoped_writes` 的 UI／API 控制項。
- **主要功能與數據缺口（P1）**：`agy` Token 計量遺失 `uncached_input_tokens`、`providers.yaml` 漏配 `gemini-4-hydrogen-*` 額度群組、非 MCP 通道無法當輪自癒／讀不到非預載 skill／不回報檢查項目、附件無法在工作台／對話內直接閱讀／透過外部 API 傳遞且缺定期自動清理、Windows CSV 預覽遭 MIME 劫持、未設快取隔離導致 `__pycache__` 汙染 worktree。

## 修復追蹤（2026-12-27）

以上盤點出的 #1～#17 項目已於同日全數完成修補，並以單元測試與真實 `agy 1.6.4`（`gemini-4-neon-low`）E2E 重測驗證通過（詳見 [findings-2026-12-27.md](findings-2026-12-27.md#5-修復與重測結果2026-12-27)）。
