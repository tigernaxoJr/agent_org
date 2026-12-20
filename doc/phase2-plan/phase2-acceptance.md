# Phase 2 真實卡片測試紀錄

回到計畫：[phase2-plan.md](phase2-plan.md)

日期：2026-12-20（Windows 11）。CLI：codex-cli 0.179.0、agy 1.6.1。

## 環境

- 全部在 repo 外：`agent_org-e2e/p2/`（org 設定副本、`config.yaml`、`projects.yaml`、`runtime/`），目標專案沿用 M1 的 `mathkit`。repo 本身不新增職位。
- 職位 `mathkit-owner`（依職責命名；寫程式是基本能力），先登記為 `draft`，以 UI 寫入 API 核准轉 `active`。
- 設定：獨立審查 `on`、`auto_merge: true`、`max_retries: 2`；卡片不指定 provider，`model_tier: low`，`scope.paths` 限兩個檔案。

## 結果

| 卡片 | 執行 | 審查 | 結果 | token（cached／uncached／output） | 探索／修改 |
|---|---|---|---|---|---|
| `p2-mean` | codex gpt-6.1-terra，61 秒 | agy gemini-4-neon-low，9 秒，通過 | done，合併 `65759bf` | 執行 169,330／8,945／1,443；審查 0／15,099／745 | 25,674／154,044（estimated） |
| `p2-median` | codex gpt-6.1-terra，35 秒 | agy gemini-4-neon-low，9 秒，通過 | done，rebase 到 `p2-mean` 之後合併 `cc4c79e` | 執行 114,544／8,281／1,196；審查 0／15,259／574 | 28,187／95,834（estimated） |

確認項目：

- 核准 API（token、Origin 檢查）把 `draft` 轉 `active`，`role.yaml` 與 `registry.yaml` 同步。
- 依等級路由選到 codex；獨立審查避開執行者的 provider，改用 agy。
- 兩張卡改同一批檔案，依序 rebase、重跑檢查、fast-forward 合併到 `main`；合併後 `mathkit` 測試 6 項通過。
- 合併後 worktree 與分支自動清除（修正後）。
- 知識索引：`org index search mean` 找得到 `p2-mean` 與其結果摘要。
- 兩張卡都沒有被打回（`retry_count` 0）。

## 發現與修正

| # | 問題 | 修正 |
|---|---|---|
| 1 | 合併後 worktree 刪不掉，之後每輪重試都失敗，已合併分支一直不刪 | 清除改為可重入；`git worktree prune` 後以 `git branch -d` 刪已合併分支（`6c97abe`） |
| 2 | 根因：codex Windows 沙盒以另一使用者執行，pytest 以 0o700 建 `.pytest_cache`，Python 3.13+ 轉成只給該使用者的 ACL，一般使用者無法刪除 | 預防：沙盒環境停用 pytest／ruff 快取與 bytecode；復原：adapter 能力 `sandbox_cleanup`（以 `codex sandbox` 刪除）。CLI 事實見 `cli-adapters.md` |
| 3 | 讀取 API 卡片層級 `merged_sha` 為空 | 帶出最後一次成功合併的 SHA |

## 未驗證

- `sandbox_cleanup` 的實際觸發：第二張卡因預防措施沒有產生受限目錄，復原路徑只有單元測試與手動指令驗證。
- UI 的登入按鈕開新終端機視窗、`org chat` 互動模式。
