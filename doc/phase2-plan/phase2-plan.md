# Phase 2 計畫

回到主文件：[agent-org-bootstrap.md](../agent-org-bootstrap/agent-org-bootstrap.md)　前一階段：[phase1-plan.md](../phase1-plan/phase1-plan.md)

## 決策（2026-12-20）

| # | 項目 | 結論 |
|---|---|---|
| E1 | 路徑鎖與合併 | 採納提案 01 §4.5：`scope.paths` 有交集的卡不同時執行；通過檢查的分支由 Runner 依序 rebase 後**自動合併到目標 repo 的預設分支**，衝突就打回該卡。專案可在 `projects.yaml` 關閉自動合併 |
| E2 | 職位自動化 | 不設 role-architect 職位。orchestrator 可依 `role-design` skill 提出 `draft` 職位，人在 UI 或 CLI 核准後才轉 `active` |
| E3 | Codebase 上下文（提案 01 §5） | 只做量測：run log 分開記錄探索與修改階段的 token，從第一張真實卡片開始累積數據。程式碼索引、上下文包快取、便宜模型探索暫緩，等有實際執行數據再評估 |

## P1：知識檢索

- [x] `<runtime_root>/index/knowledge.db`：FTS5（trigram）＋中繼資料過濾，可刪除重建
- [x] Runner 在卡片轉 `done` / `blocked`、產出 `lesson` 時增量更新；`org index rebuild` 全量重建並遞增 `index_version`
- [x] MCP 工具 `search_history`、`search_lessons`、`get_card`，依卡片專案強制過濾，受 `tools.allow` 控制
- [x] Runner 把卡片 `context.lessons` 放進 prompt 變動部分；檢索紀錄寫入 run log
- [x] orchestrator 開卡流程與 soul 更新

## P2：路徑鎖與合併佇列

- [x] 派工時檢查 `scope.paths` 交集；未宣告範圍的寫入卡鎖整個 repo；加鎖順序：卡片 lease → 路徑鎖 → session lease
- [x] merge queue：依序 rebase、重跑自動檢查、合併；衝突打回（`retry_count += 1`，附衝突摘要）
- [x] `projects.yaml` 的 `auto_merge` 開關

## P3：Lane 級重用與 fork

- [x] 卡片 `lane_id`；lane 內序列、lane 間平行；session key 使用 `lane_id`
- [x] 子 lane 從母 lane fork session；計量基準取母 session 當下累計值
- [x] `runner/config.yaml` 開關（預設關閉，依量測開啟）

## P4：人的寫入動作與職位提案

- [x] API 寫入端點（僅本機）：核准職位 `draft → active`、解除 `blocked`、調整並發上限、觸發登入
- [x] UI 對應操作
- [x] orchestrator 的 `propose_role` 工具：寫出 `draft` 職位包並通過 `org validate`

## P5：多 profile

- [x] 同一 provider 多個 profile 的路由與 UI 顯示（確認 Phase 1 實作缺口後補齊）

## P6：探索／修改階段量測

- [x] run log 依「第一次修改之前／之後」分開記錄 token（探索階段、修改階段），讀取 API 與用量頁可依階段統計

## 執行方式

- 同 Phase 1：實作委派給 codex，UI 由 Opus 負責；Claude 驗收、跑最終檢查、commit。
- 每項完成後 commit 到 `phase2` 分支，全部驗收後合併。
