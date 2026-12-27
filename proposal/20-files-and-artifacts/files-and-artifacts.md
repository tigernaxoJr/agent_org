# 20 檔案上傳、Artifact 下載與保留策略

狀態：已實作（第 1～3 步完成，待後續決定是否開放設定檔調整預設上限）

讓使用者能透過網頁介面把圖片、文件與資料檔交給 agent 處理，並讓 agent 產出的 artifact 能安全下載與串接到後續任務；同時把「專案程式碼」與「執行檔案資產」分開保存，避免所有 artifact 都 merge 進 git repo 造成膨脹。

## 問題與原則

目前系統的限制：

- **輸入**：UI 對話與交辦輸入框都是純文字，HTTP / Agent API 沒有檔案上傳端點，任務卡 schema 也沒有附件欄位。
- **輸出**：Runner 的 `keep_artifacts()` 已經會把 `submission.artifacts` 複製到 `<runtime_root>/runs/<run_id>/artifacts/<relative_path>`，但沒有下載端點，UI 也沒有顯示產出檔案。

設計原則：

1. **程式碼走 git，檔案走 runtime**：要進版控的程式碼與文件走原本的 review → merge；報告、圖表、CSV、PDF、暫存產出留在 `<runtime_root>`，不強迫 commit 進專案。
2. **沿用工作目錄隔離通道**：重用現有 `.org-outbox/` 的模式，注入輸入檔時改用 `.org-inputs/`。三個 CLI（`codex` / `claude` / `agy`）不需改動協定，也不突破工作目錄邊界。
3. **本機優先、零新依賴**：先用檔案系統（`<runtime_root>`）加 SQLite metadata，不上 S3 / MinIO；未來需要多機部署時再抽一層薄的讀寫介面。
4. **安全預設**：禁止路徑穿越與 symlink 逃逸、不把本機絕對路徑寫進任務卡或 prompt、下載預設使用 `Content-Disposition: attachment` 與 `X-Content-Type-Options: nosniff`，不直接 inline 執行 HTML / SVG。

## 儲存配置

```text
<runtime_root>/
  attachments/<attachment_id>/<safe_name>   # 使用者上傳或轉存的輸入檔（第 2 步新增）
  runs/<run_id>/
    artifacts/<relative_path>               # Runner 已有的 artifact 備份
    stdout.log / stderr.log                 # 執行紀錄
```

新增頂層目錄 `attachments/` 時，必須同步加入 `src/agent_org/runtime_admin.py` 的 `_ENTRIES` 白名單，避免刪除 runtime 時被拒絕。

## 分階段設計

### 第 1 步：Artifact 下載 API 與 UI 下載按鈕（本次實作）

- `requests._result()` 維持 `artifacts` 為相對路徑字串清單（相容既有格式），並補上 `run_id`。
- 新增 `GET /api/runs/<run_id>/artifacts/<relative_path>`：
  - 須通過登入驗證；從該租戶的 `store.get_run(run_id)` 查核（自然隔離跨租戶存取）。
  - 驗證 `run_id` 格式合法，且 `<relative_path>` 通過 `requests._artifact()` 檢查並**確實列在 `run.submission.artifacts` 中**（避免下載到 `stdout.log`、`stderr.log` 等非 artifact 檔案）。
  - 以 `store.path.parent / "runs" / run_id / "artifacts"` 為根目錄，解析後確認 `is_relative_to(artifacts_dir)` 且為一般檔案（阻擋 symlink 逃逸）。
  - 回傳 `Content-Disposition: attachment`（含 RFC 5987 `filename*`）、`X-Content-Type-Options: nosniff` 與 `Cache-Control: no-store`。
- UI 工作詳情頁（`work.js`）在任務成果區列出 `result.artifacts`，每個項目顯示路徑並提供下載連結。

### 第 2 步：UI 檔案上傳與 `.org-inputs/` 注入

- 新增 `POST /api/attachments`（獨立大小上限與串流寫檔，不沿用一般 JSON `_MAX_BODY = 4096`，也不走 base64），保留既有登入與 `Sec-Fetch-Site` 檢查。
- `task.schema.json` 與對話訊息新增選填 `attachments`（只存 attachment ID 清單）。
- Runner 派工前將引用的附件複製到 worktree 內的 `.org-inputs/`，確認不被 `verify_scope` 或 `git` 誤收，並在 prompt 中列出相對路徑、檔案類型與大小。
- 任務結束清理 worktree 時 `.org-inputs/` 一併移除，原始檔保留在 `<runtime_root>/attachments/`。

### 第 3 步：後續操作、預覽白名單與保留清理

- **後續操作**：UI 在 artifact 項目提供「作為附件繼續交辦」，將 `run_id + path` 轉存／引用為新任務的輸入，串接多步驟工作流。
- **預覽（選做）**：僅對純文字、PNG / JPEG / WebP、PDF 等安全白名單開放 inline 預覽；HTML / SVG 維持強制下載。
- **保留與清理**：
  - 上傳後未被任何對話或任務卡引用的孤兒附件：預設 24 小時後清理。
  - 已完成的 `runs/<run_id>/artifacts/`：支援 TTL（如 30 天）或總容量上限（LRU 淘汰），並保留 `pinned` 旗標讓使用者釘選重要產出。
  - 清理只刪實體檔案、保留 DB 紀錄，UI 對已清理的項目顯示「檔案已過期清理」。

## 尚未決定

- 單檔大小上限、每則訊息／每張卡附件數上限、與預設 TTL 天數（待實作第 2、3 步時定出合理預設值並開放設定）。
- 是否在 UI 顯示 artifact 檔案大小與「已清理／不存在」狀態（需決定是在 API 列表時 stat 檔案，或另存 metadata 表）。
- 多機／k8s 部署時的共享儲存後端（物件儲存介面）。
