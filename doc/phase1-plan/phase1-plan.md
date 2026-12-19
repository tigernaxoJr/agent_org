# Phase 1 實作計畫

把 [主規格](../agent-org-bootstrap/agent-org-bootstrap.md) 的 Phase 1 切成幾個里程碑，每個里程碑結束時都能實際跑起來。勾選框代表進度；決策項目勾選代表已拍板。

## 決策

| # | 決策 | 目前狀態 | 細節 |
|---|---|---|---|
| D1 | Runner 語言 | ✅ Python（`uv`） | [tech-stack.md](tech-stack.md) |
| D2 | 看板存放 | ✅ SQLite（`<runtime_root>/board.db`），重新開始，不沿用舊的 AgentBoard | [tech-stack.md](tech-stack.md#sqlite-要注意的地方) |
| D3 | 權限分層 | ✅ 看板只能透過 MCP 寫入；檔案只能寫自己的 worktree（CLI 沙盒）；CLI 工具允許清單對應 `tools.allow` | 下方 M1 |
| D4 | 職位引用共用 skill 的方式 | ✅ 不用 symlink；`skills:` 清單是允許清單，Runner 分層載入（目錄 → 常駐 → `get_skill` 取全文 → 附屬檔案） | [roles.md](../agent-org-bootstrap/roles.md#skill-載入) |
| D5 | 種子職位 | ✅ Phase 1 只有 orchestrator；職位設計由人搭配開發 agent，依 `role-design` skill 進行；之後自動化時 role-architect 載入同一份 skill | 提案 01 §2 |
| D6 | `role.schema.json` 位置 | ✅ 移到 `schemas/`（與 `task.schema.json` 同層） | 提案 01 §2 |
| D7 | 打回狀態 | ✅ 不設「被打回」狀態；沒通過就回到 `queued`、`retry_count` 加一並附原因，超過上限轉 `blocked` | [board.md](../agent-org-bootstrap/board.md) |
| D8 | M1 使用的 provider | ✅ codex、claude、agy 三家都在 M1 接上 | — |

## M0：準備

- [x] D1～D8 拍板，結果寫回主規格（提案 01 對應項目已標註）
- [x] 寫 `org-skills/role-design/SKILL.md`：職位設計原則（何時新增職位、上下文預算、權限最小化、輸入輸出契約）
- [x] 建立 Python 專案骨架（`uv`、測試、lint、型別檢查）
- [x] `schemas/task.schema.json`、`schemas/role.schema.json` 與離線校驗腳本
- [x] `projects.yaml`：登記目標專案（id、repo 路徑、預設分支、測試與 lint 指令）
- [x] 探測實驗：各 CLI 的沙盒與工具允許清單能力（D3 的前提），結果寫進 `cli-adapters.md`

## M1：走通一條路

目標：你在 `org chat` 提出需求 → orchestrator 開卡 → Runner 派給三家 CLI 之一 → 在 worktree 執行 → 自動檢查 → `done`。三家都要能跑完這條路；選哪一家先依 `role.yaml` 的 `preferred_cli` / `fallback_cli`，等級路由在 M3。

- [x] `board.db` 資料表：卡片、狀態轉換、run log（WAL、`busy_timeout`、單一交易領單）
- [x] 看板 MCP server：開卡、查卡、列卡、提交結果（職位唯一的看板寫入管道）
- [x] fake adapter：回傳預先錄好的輸出，Runner 測試不呼叫真模型
- [x] codex、claude、agy 三個 adapter：`run_headless`、`set_cwd`、`usage_per_call`、`error_signatures`（未登入）
- [x] agy 的未知項目先探測：工作目錄、沙盒、設定目錄（見 `cli-adapters.md` 標 ? 的格子）
- [x] Runner 派工迴圈：事件觸發 + 排程兜底、領單租約、逾時回收
- [x] worktree 建立與清理；寫入只限該 worktree
- [x] prompt 組裝：固定前綴（soul → skill 目錄與常駐 skill → 架構地圖）＋ 變動後綴（卡片）；`get_skill` 工具
- [x] 驗收檢查：執行 `projects.yaml` 的測試與 lint 指令，通過才 `done`，失敗打回、超限轉 `blocked`
- [x] 合併政策：Runner 只開分支，由人合併
- [x] `roles/orchestrator/`：`role.yaml`、`soul.md`
- [x] `org chat --provider codex|claude|agy`：對人入口（三家都要能用，不做 session 重用）（已實作；互動啟動未實機驗證）
- [x] `org status`：文字輸出看板與進行中的 run
- [x] 預算與緊急停止：每張卡 token 上限、每日上限、`org stop`
- [x] 驗收：用一個真實的小任務從頭跑到尾，記錄 token 用量（紀錄：[m1-acceptance.md](m1-acceptance.md)）

## M2：Session 與 adapter 契約

- [x] session 表、task 級重用、session lease
- [ ] 自動壓縮參數、壓縮次數達標時輪替（交接摘要）（僅單元測試覆蓋，未實機驗證）
- [x] adapter manifest 與契約測試（由提案 01、02 的實驗腳本整理）
- [x] 版本偵測與降級（`adapter_status`）

## M3：Provider 與路由

- [x] profile 表、`org login`（已實作；登入流程未實機驗證）
- [x] `runner/providers.yaml`、`provider_status`（附帶在執行上收集）
- [x] 等級路由、`waiting_capacity`、不計打回的退回
- [x] `get_capacity()` 工具；`org status` 顯示帳號與額度

## M4：資料與量測

- [x] 卡片與審查結果的結構化欄位（`project`、`labels`、`outcome`、`rejections`、`lesson`）
- [ ] run log 完整欄位（cached / uncached tokens、探索階段與修改階段）（cached/uncached 已記錄；探索與修改階段尚未區分）
- [x] 讀取 API 補齊（`card_history`、`usage`）

## 留到 Phase 2

網頁 UI、知識檢索、lane 級重用、fork、role-architect 自動化、路徑鎖與 merge queue、多 profile。

## 執行方式

- 依全域規則把實作委派給 codex（一般程式用 Sol medium，跨檔或架構改動用 Sol high，小修用 Terra）；Claude 負責拆任務、驗收、跑最終檢查、commit。
- 每個里程碑在獨立分支完成，驗收後合併。
