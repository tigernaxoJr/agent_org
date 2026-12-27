# Agent Org 端對端（E2E）測試情境與驗收清單

回到主文件：[e2e-audit.md](e2e-audit.md)

本文件整理 Agent Org 的標準端對端測試情境（`S01`～`S12`），供版本發佈前、調整核心流程（派工、附件與產出、對話通道、外部 API、安全防護）後，或更新 CLI adapter 時反覆執行與回歸驗證。

---

## 1. 測試環境前置準備

1. **隔離資料目錄**：設定指向 repo 外部的獨立 `ORG_DATA_DIR`，避免汙染正式或開發中 runtime。
2. **受測專案（`demo-repo`）**：
   - 建立乾淨的本地 Git repository（含 `pyproject.toml`、`src/calc.py`、`tests/test_calc.py`），**刻意不放 `.gitignore`**，用來驗證快取隔離與 worktree 乾淨度。
   - 另備一份含 UTF-8 BOM 的 `pyproject.toml`（測試專案自動偵測的 BOM 容忍度）。
3. **職位設定**：
   - 保留 `orchestrator`（執行長）。
   - 建立寫入型職位 `python-dev`（`tools.allow` 含 `write_repo`、`run_tests`，`allow_unscoped_writes` 預設為 `false`）。
   - 建立唯讀型職位 `repo-analyst`（`tools.allow` 僅含 `read_repo`、`list_cards`、`get_card`、`submit_result`）。
4. **啟動服務**：以獨立埠啟動 `uv run org start --no-browser --port <port>`，確認首頁可取得 `X-Org-Token` 且無既有資料干擾。
5. **收尾清理**：測試結束後停止背景服務並刪除臨時資料目錄與測試 repo。

---

## 2. 標準測試情境（S01～S12）

### S01：啟動、Provider 探測、額度桶與模型群組對照
- **目的**：確認 CLI 登入狀態、低中高階模型對照、額度桶讀數與模型額度群組映射皆正常。
- **步驟**：
  1. 呼叫 `GET /api/providers`。
  2. 呼叫 `GET /api/roles/models`。
  3. 檢查 `runner/providers.yaml` 對回傳模型清單的 `quota_group` 對應。
- **預期結果**：
  - 受測 CLI 的 `auth_status == "ok"` 且低階模型 `tiers.low == "available"`。
  - 額度桶回傳數值與重置時間正常。
  - 所有實測回傳的同系列模型皆對應至正確的 `quota_group`（不為 `None`）。

### S02：專案登記、UTF-8 BOM 自動偵測與指令更新
- **目的**：確認 Windows 常見 UTF-8 BOM 設定檔不影響專案指令偵測，且登記後可透過 API／UI 修改專案指令與自動合併設定。
- **步驟**：
  1. 以含 UTF-8 BOM 的 `pyproject.toml` 呼叫 `POST /api/projects` 登記專案。
  2. 呼叫 `POST /api/projects/<id>/update` 更新 `setup`、`test`、`lint`、`auto_merge`。
- **預期結果**：
  - 登記回傳 `201`，自動偵測出 `setup: "uv sync"` 與 `test: "uv run pytest"`。
  - 更新回傳 `200`，新設定持久化並反映在後續任務驗證中。

### S03：職位路由切換與舊模型覆寫清理
- **目的**：確認縮減 `allowed_cli` 時會自動清除失效的舊 CLI 模型覆寫，同時仍攔截顯式傳入的不合法覆寫。
- **步驟**：
  1. 呼叫 `POST /api/roles/orchestrator/routing`，將 `allowed_cli` 縮減為單一 CLI 並設定低階模型。
  2. 再次呼叫該端點，顯式傳入不在 `allowed_cli` 內的 `models` 鍵。
- **預期結果**：
  - 步驟 1 回傳 `200`，回傳的 `routing.models` 僅保留新 `allowed_cli` 內的鍵。
  - 步驟 2 回傳 `400` 拒絕不合法覆寫。

### S04：檔案上傳、MIME 正規化、安全防護與列表查詢
- **目的**：驗證附件上傳、Windows 系統 MIME 異常防禦、防 XSS、防 CSRF、空檔攔截與附件清單查詢。
- **步驟**：
  1. 以 `Content-Type: application/vnd.ms-excel` 上傳 `sales.csv`（模擬 Windows Excel Registry 劫持），隨後請求 `GET /api/attachments/<id>?inline=1`。
  2. 上傳含 `<script>` 的 `evil.html`，請求 `GET /api/attachments/<id>?inline=1`。
  3. 上傳 0 bytes 空檔 `empty.txt`。
  4. 以錯誤 `X-Org-Token` 呼叫 `POST /api/attachments`。
  5. 呼叫 `GET /api/attachments` 查詢附件列表。
- **預期結果**：
  - `sales.csv` 回傳 `201` 且正規化為 `text/csv`；`?inline=1` 回傳 `Content-Type: text/csv` 與 `Content-Disposition: inline;`。
  - `evil.html` 即使帶 `?inline=1` 仍強制回傳 `Content-Disposition: attachment;`（防 XSS）。
  - 空檔回傳 `400`；錯誤權杖回傳 `403`；清單包含已上傳檔案。

### S05：對話直接讀取附件、結構化紀錄與 `file://` 連結遮罩
- **目的**：驗證執行長在對話階段即可直接閱讀附加檔案、資料庫與 UI 泡泡不外洩內部提示詞，且回覆不露出本機路徑或 `file://` 連結。
- **步驟**：
  1. 呼叫 `POST /api/chat` 送出帶 `attachment_ids: [<sales.csv id>]` 的提問（要求直接讀檔計算總營收且不開卡）。
  2. 訂閱 `GET /api/chat/stream?turn=<n>` 取得完整回覆，再查詢 `GET /api/chat`。
- **預期結果**：
  - 回覆正確讀出 `sales.csv` 內容並答對數值（`2,700`）。
  - 回覆內容與歷史紀錄皆不含 `file://` 或本機絕對路徑。
  - 使用者訊息原文不含 `[已附加檔案` 內部提示詞，改由結構化 `attachments` 陣列呈現。

### S06：排程 CRUD 與 `card.project` 自動補齊
- **目的**：確認排程建立、查詢、暫停、恢復、結束完整生命週期，以及 URL 已指定專案時不重複要求 `card.project`。
- **步驟**：
  1. 呼叫 `POST /api/projects/<id>/schedules`（刻意省略 `card.project`）。
  2. 依序呼叫 `GET /api/projects/<id>/schedules`、`.../pause`、`.../resume`、`.../end`。
- **預期結果**：
  - 建立回傳 `200` 並自動補入 `project`；列表包含新排程。
  - 狀態依序轉為 `paused` → `active` → `ended`。

### S07：無沙盒寫入保護、授權即時喚醒、帶附件派工與自動合併
- **目的**：驗證無寫入沙盒 CLI 的安全卡控、設定變更即時喚醒、帶附件寫入任務執行、自動測試與自動合併，以及 worktree 隔離與乾淨提交。
- **步驟**：
  1. 對 `allow_unscoped_writes: false` 的 `python-dev` 呼叫 `POST /api/cards` 建立帶 `sales.csv` 附件與 `paths` 範圍的任務（產出 `reports/summary.md`、新增函式與測試）。
  2. 輪詢 `GET /api/cards/<id>` 確認派工暫停狀態。
  3. 透過 `POST /api/roles/python-dev/routing` 開啟 `allow_unscoped_writes: true` 並計時。
  4. 等卡片完成後檢查 `GET /api/requests/t<id>` 與目標 repo `git ls-files`。
- **預期結果**：
  - 步驟 2 即時標示 `dispatch_hold == "needs_unscoped_writes"`（非額度不足誤判）。
  - 開啟授權後於數秒內即刻喚醒並領單（不需等待 60 秒週期）。
  - 卡片達 `done` 並自動 fast-forward 合併（具 `merged_sha`），`result.artifacts` 含 `reports/summary.md`，`result.checks` 有驗證紀錄。
  - 目標 repo 的 `git ls-files` 不包含 `.org-inputs/`、`__pycache__/`、`.pytest_cache/` 或 `.ruff_cache/`。

### S07b：範圍越界攔截、教訓續接與單卡 Token 預算保護（異常保護情境）
- **目的**：驗證當測試失敗或執行者改動到 `scope.paths` 以外的檔案時，系統的防呆、重試教訓與 Token 預算上限保護正常運作。
- **步驟**：
  1. 讓目標專案的測試因 `scope.paths` 外的設定檔（如含 BOM 的 `pyproject.toml`）失敗。
  2. 觀察 Runner 記錄失敗教訓、續接 session 重試、攔截範圍外修改，並於累積超過單卡上限（預設 `200,000` tokens）時封鎖任務。
- **預期結果**：
  - Run 1 測試失敗後自動寫入教訓並續接 session（`resumed: 1`）。
  - Run 2 改動範圍外檔案時遭 `verify_scope` 退回，並回報具體越界檔名。
  - 達單卡上限後卡片轉為 `blocked`、`dispatch_hold == "card_token_budget"`，並顯示明確用量與解鎖說明。

### S08：產出預覽、路徑穿越防護、沿用轉附件、釘選、驗收與清理
- **目的**：驗證任務產出的完整生命週期與安全邊界。
- **步驟**：
  1. 呼叫 `GET /api/runs/<run_id>/artifacts/reports/summary.md?inline=1`。
  2. 呼叫 `GET /api/runs/<run_id>/artifacts/..%2Fpyproject.toml` 測試路徑穿越。
  3. 呼叫 `POST /api/attachments/from-artifact` 將產出轉為附件，再呼叫 `POST /api/attachments/<id>/pin` 釘選。
  4. 呼叫 `POST /api/requests/accept` 接受成果，呼叫 `POST /api/artifacts/cleanup` 執行清理。
- **預期結果**：
  - 產出預覽回傳 `200`、`Content-Disposition: inline;` 且含預期內容。
  - 路徑穿越回傳 `400` 或 `404`。
  - 沿用回傳 `201`、釘選回傳 `200`（`pinned: true`）、驗收與清理均回傳 `200`。

### S09：外部 Agent API（`/api/v1/*`）權杖驗證、附件建卡與產出讀取
- **目的**：驗證外部 agent 透過 Bearer 權杖操作 Agent Org 的完整契約與撤銷安全性。
- **步驟**：
  1. 無權杖呼叫 `GET /api/v1/openapi.json`（公開）與 `GET /api/v1/status`（需驗證）。
  2. 透過 `POST /api/tokens` 建立權杖，以 `Authorization: Bearer <token>` 依序呼叫：
     - `GET /api/v1/status`、`GET /api/v1/cards/<id>`
     - `GET /api/attachments/<id>`、`GET /api/runs/<run_id>/artifacts/<path>`
     - `POST /api/v1/cards`（帶 `attachments` 欄位），並以 `GET /api/v1/cards/<new_id>` 讀回確認 `attachments`。
  3. 透過 `POST /api/tokens/<name>/revoke` 撤銷權杖，再呼叫 `GET /api/v1/status`。
- **預期結果**：
  - OpenAPI `200`；未帶權杖 `401`。
  - 持有效權杖可讀取狀態、任務、附件與產出，並可帶 `attachments` 建卡（`201`）且從 `/api/v1/cards/<id>` 讀回附件 ID。
  - 撤銷後立即回傳 `401`。

### S10：唯讀職位執行（不需放行無沙盒寫入）
- **目的**：確認不需要寫入權限的唯讀分析職位，在未開啟 `allow_unscoped_writes` 時也能直接派工完成且不更動 repo。
- **步驟**：
  1. 以 `repo-analyst`（未開 `allow_unscoped_writes`）建立分析 `src/calc.py` 函式清單的任務卡。
  2. 等待執行完成後核對摘要與目標 repo 的 `HEAD` commit。
- **預期結果**：
  - 不會觸發 `needs_unscoped_writes`，直接進入執行並於單輪完成 `done`。
  - 摘要正確列出 `add` 與 `double`，目標 repo `HEAD` 完全未變動。

### S11：用量計量準確度、稽核紀錄與 CLI 共存操作
- **目的**：確認 Token 計量、稽核紀錄覆蓋度，以及 CLI 指令在網頁服務執行期間可同時存取資料庫與索引。
- **步驟**：
  1. 查詢 `GET /api/usage` 檢查 `measured_runs`、`uncached_input_tokens`、`cached_input_tokens`、`output_tokens`。
  2. 查詢 `GET /api/audit` 檢查所有操作是否皆有非空 `action` 與對應目標。
  3. 在服務執行期間，於同一 `ORG_DATA_DIR` 下執行 `uv run org status` 與 `uv run org index search sales`。
- **預期結果**：
  - 每筆執行皆精準量得 `uncached_input_tokens`（> 0）與 `cached_input_tokens`，無遺失。
  - 稽核清單涵蓋專案、路由、排程、對話、附件、產出、權杖、驗收等操作，無 `action: null` 漏列項目。
  - `org status` 與 `org index search` 在服務運行中皆可正常結束（exit 0）。

### S12：自動化回歸、靜態檢查與跨平台邊界驗證
- **目的**：以自動化測試覆蓋無法單靠單次手動流程觸發的邊界條件（含 Windows 網路逾時中斷、路徑安全、權限隔離、設定驗證）。
- **步驟**：
  1. `uv run org validate`
  2. `uv run ruff check`
  3. `node --check` 檢查更動的前端模組
  4. `uv run pytest --basetemp .pytest_tmp_e2e -q tests/test_attachments.py tests/test_agent_api.py tests/test_library.py tests/test_requests.py tests/test_ui.py`（含 Windows 慢速回應截斷 `test_a_slow_page_is_cut_off`）
- **預期結果**：
  - 全部檢查與測試零失敗通過（不殘留臨時目錄）。

---

## 3. 最近一次實測執行紀錄（2026-12-28）

| 項目 | 實測值 |
|---|---|
| 日期與平台 | 2026-12-28，Windows 11（PowerShell 5.1） |
| 受測基準 | commit `c951f1e`（另於實測中補上 2 項小修補後重跑回歸） |
| CLI 與模型 | `agy 1.6.4`，低階模型 `gemini-4-neon-low` |
| 額度變化 | `gemini-5h`：43.2% → 37.6%（-5.6%）；`gemini-weekly`：5.3% → 4.6%（-0.7%）；`third_party` 未消耗 |
| Token 計量（5 筆 run 全量測得） | `cached_input_tokens: 330,652`、`uncached_input_tokens: 120,380`、`output_tokens: 6,719`（快取命中率 73.3%，5/5 皆量測成功） |

### 逐項情境結果

| 情境 | 結果 | 實測摘要 |
|---|---|---|
| S01 | 通過 | `agy` 狀態 `ok`、`low: gemini-4-neon-low`、4 個 `gemini-4-hydrogen-*` 模型皆映射至 `gemini` 群組。 |
| S02 | 通過 | 含 UTF-8 BOM 的 `pyproject.toml` 成功偵測 `uv sync` 與 `uv run pytest`；更新專案指令 `200`。 |
| S03 | 通過 | `orchestrator` 切換純 `agy` 低階時自動清除舊 CLI 覆寫；顯式無效覆寫仍回 `400`。 |
| S04 | 通過 | Windows `vnd.ms-excel` 上傳 `sales.csv` 正規化為 `text/csv` 並 `inline` 預覽；`evil.html` 強制 `attachment`；空檔 `400`；無效權杖 `403`。 |
| S05 | 通過 | 執行長直接讀取 `sales.csv` 回答「兩個月的總營收為 2,700（1 月 1,200 + 2 月 1,500）」；回覆與歷史皆無 `file://` 外洩，訊息原文乾淨並帶結構化 `attachments`。 |
| S06 | 通過 | 省略 `card.project` 建立排程成功，依序完成 `list`、`pause`、`resume`、`end`。 |
| S07 | 通過 | 帶附件開卡即時顯示 `needs_unscoped_writes`；API 開啟授權後 `1.0s` 喚醒，`46.3s` 完成並自動合併（`5151f35`），`git ls-files` 無 `.org-inputs/` 與快取汙染。 |
| S07b | 通過 | `T-0001` 觸發 BOM 測試失敗 → 教訓寫入與 session 續接（`resumed: 1`）→ `verify_scope` 攔截範圍外 `pyproject.toml` → 達 267,396 > 200,000 tokens 觸發 `card_token_budget` 封鎖與清楚中文提示。 |
| S08 | 通過 | `reports/summary.md?inline=1` 預覽 `200`；`..%2Fpyproject.toml` 穿越攔截；沿用轉附件 `201`、釘選 `true`、驗收與清理均 `200`。 |
| S09 | 通過（並補 1 項） | OpenAPI、401 防護、Bearer 讀附件／產出、帶 `attachments` 建卡與撤銷皆通過；實測發現 `GET /api/v1/cards/{id}` 漏回傳 `attachments` 欄位，已於 `src/agent_org/api/agent.py` 補上並納入回歸測試。 |
| S10 | 通過 | `repo-analyst` 不需 `allow_unscoped_writes`，`14.1s` 完成分析列出 `add` 與 `double`，repo `HEAD` 未變動。 |
| S11 | 通過（並補 1 項） | 5/5 run 皆精準量得 `uncached_input_tokens`、`org status` 與 `org index search` 共存成功；實測發現 `GET /api/audit` 將 `accept_request` 顯示為 `action: null`（`_ACTIONS` 漏列 `accept_request` 與 `resolve`），已於 `src/agent_org/api/actions.py` 補齊並同步 `settings.js` 排程操作標籤。 |
| S12 | 通過 | `org validate`、`ruff check`、`node --check` 全通過；核心回歸套件 `51 passed, 11 skipped, 0 failed`（14.47s，含 Windows `test_a_slow_page_is_cut_off` 與新增的 `/api/v1/cards/{id}`／`_ACTIONS` 斷言）。 |
