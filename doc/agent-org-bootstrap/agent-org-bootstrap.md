# AI 員工協作系統（Agent Org）架構與啟動規格

以 **Context Engineering** 為核心的多 Agent 分工系統：由種子職位「調度 AI」啟動（職位設計在 Phase 1 由人依共用原則進行），以**看板狀態機**為唯一真實來源（SSOT），由 Runner 驅動無頭 CLI（`codex` / `claude` / `agy`）執行任務。

## 核心原則

1. **Context Engineering，不是角色扮演**：每個職位只拿到完成任務所需的最小上下文；交接一律透過結構化 Artifact + Contract，不繼承上游對話。
2. **先複用，後新建**：派工前先查 `roles/registry.yaml`，現有職位確實無法覆蓋時才新建職位。
3. **無狀態啟動 + 工作區隔離**：Runner 原子領單，每次執行使用獨立 worktree；產出與狀態一律回寫看板與檔案。**Session 是快取，不是狀態**：任務必須能只靠「卡片 + artifact」重建。
4. **Hard Gate 驗收**：執行者不得自行標記 `done`；必須通過自動化檢查或獨立審查，超限打回轉 `blocked` 交人類處理。

## 組成與細節文件

| 組成 | 一句話 | 細節 |
|---|---|---|
| 目錄結構 | org repo 放預設定義（`schemas/`、`org-skills/`、`roles/`、`runner/`）；本機 `settings.db` 放機台設定與覆寫；runtime 目錄放執行期狀態（卡片、session 表、run、worktree），在 repo 外 | [repo-structure.md](repo-structure.md) |
| 職位 | 種子職位 orchestrator（唯一對人窗口）；職位設計原則；skill 分層載入；`role.yaml` 規格 | [roles.md](roles.md) |
| 看板 | `queued → claimed → in_review → done`，打回超限轉 `blocked`；每次執行留下追溯紀錄 | [board.md](board.md) |
| Cortex | 個人與企業職位從工作區連接 Cortex MCP，支援 OAuth 與手動授權 | [cortex.md](cortex.md) |
| 多租戶 | 共用 Linux 容器、OIDC 登入與管理員核准、帳號隔離、預設與可選能力 | [tenants.md](tenants.md) |
| Runner | 無頭、非互動、併發守門、憑證與工作區隔離；職位 cwd 在 runtime 目錄、上下文由 Runner 組裝；對人入口 | [runner.md](runner.md) |
| Session | task 級重用、session lease、自動壓縮與輪替、fork | [session.md](session.md) |
| CLI adapter | 規格只寫能力，具體指令只在 adapter；版本變更時跑契約測試，失效就降級 | [cli-adapters.md](cli-adapters.md) |
| Provider | 登入交給 CLI、系統只記 profile；額度是觀察值；orchestrator 選等級，Runner 選實際模型 | [providers.md](providers.md) |
| 狀態與 UI | 本機網頁提供首次使用引導、專案設定與 orchestrator 對話，並與其他入口共用看板資料 | [status-ui.md](status-ui.md) |
| 外部 agent 的 API | 人建立的存取權杖；開卡、對話、追蹤進度；核准與登入仍由人操作 | [api.md](api.md) |
| 知識檢索 | 任務歷史與教訓的檢索；開卡時查一次並寫進卡片；先全文、後向量 | [retrieval.md](retrieval.md) |

## Phase 1（MVP）

只建立骨架與契約；網頁 UI 與知識檢索留到 Phase 2，不自動上線新職位：

1. 建立目錄結構與 Git 版控規範。
2. 建立 `org-skills/` 的 `role-design`、`git-workflow`、`verification-gate`。
3. 建立 `roles/registry.yaml` 與種子職位 orchestrator 的 `role.yaml`、`soul.md`。
4. 建立 `schemas/role.schema.json`、`schemas/task.schema.json` 與一支離線校驗腳本。
5. 產出 `runner/config.yaml` 範本（含 runtime 目錄路徑）與 `README.md`。
6. 建立 Runner 的 session 表，實作 task 級重用、session lease、自動壓縮參數與 token 計量；lane 級重用與 fork 依量測再開啟。
7. 建立各 CLI 的 adapter manifest 與契約測試（由提案中的實驗腳本整理），實作版本偵測與降級。
8. 建立 profile 表、`org login`、`runner/providers.yaml`、`provider_status`（附帶在執行上收集）、等級路由、讀取 API 與 `org status`。
9. 卡片與審查結果帶上結構化欄位（`project`、`labels`、`outcome`、`rejections`、`lesson`），讓 Phase 2 的檢索有資料可用。
