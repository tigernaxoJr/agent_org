# 修訂提案 05：職位自訂驗收與審查開關

- 狀態：待審
- 日期：2026-12-20
- 修訂對象：`doc/agent-org-bootstrap/`（`roles.md`、`board.md`、`runner.md`、`status-ui.md`）、`schemas/role.schema.json`、`schemas/task.schema.json`、`runner/config.yaml`
- 相關：`org-skills/verification-gate/SKILL.md`、`org-skills/role-design/SKILL.md`

---

## 1. 問題

目前的自動檢查只有「分支有新 commit、沒有越界、`projects.yaml` 的 test / lint 通過」。這只適用於產出是程式的卡片，而且無法檢查卡片上用文字寫的驗收標準。

職位的產出不一定是程式（報告、設計、資料、文件），而每個職位最清楚自己的產出要怎麼驗收。但如果每個職位都配一個驗收職位，職位數量會加倍，token 也會加倍。

## 2. 原則

1. **驗收標準由職位包定義，執行交給共用機制。** 不為每個職位新增驗收職位。
2. **能用程式判斷的就不用模型。** 不花 token 的檢查一律優先。
3. **判斷式審查的獨立性來自新的上下文**（可能的話再換 provider 或模型），不是來自另一個職位。
4. **花 token 的審查可以關閉。** 關閉時要在看板上標示清楚，不能讓人誤以為已經審過。

## 3. 四層驗收

| 層 | 誰做 | 做什麼 | 花 token |
|---|---|---|---|
| 1. 自評 | 執行職位本身 | 提交前照 `verification-gate` skill 自我檢查 | 是（算在執行本身） |
| 2. 自動檢查 | Runner（程式） | 執行職位定義的 `checks` | 否 |
| 3. 獨立審查 | Runner 開一個新的審查 session | 逐條判斷 `rubric` 與卡片的 `acceptance` | 是 |
| 4. 人 | 使用者 | 處理 `blocked`、合併分支 | 否 |

第 3 層只在第 2 層全部通過後才執行。

## 4. 職位包的 `verify` 區塊

```yaml
verify:
  checks:                     # 第 2 層：Runner 執行，看 exit code
    - project: [test, lint]   # 沿用 projects.yaml 的指令（產出是程式時）
    - schema: schemas/report.schema.json
    - run: scripts/check_links.py {artifact}
  rubric:                     # 第 3 層：逐條是非題
    - 每個結論都附資料來源
    - 沒有超出卡片 scope.paths 的變更
  review_tier: low            # 審查用的模型等級
  review: inherit             # on | off | inherit（見 §6）
```

- 沒有寫 `verify` 的職位，行為和現在一樣：只做「有 commit、沒越界」與 `projects.yaml` 的 test / lint。
- `checks` 裡的指令都在該卡的 worktree 執行；`{artifact}` 由 Runner 代入卡片產出的路徑。
- 卡片的 `acceptance`（orchestrator 開卡時寫的）會併入 rubric。orchestrator 開卡時應盡量把驗收標準寫成可以自動檢查的形式（例如「新增測試 X 並通過」），這樣就不需要第 3 層。

## 5. 獨立審查步驟

- Runner 開一個**全新的 session**，不接續執行者的 session。輸入只有三樣：rubric（含卡片 acceptance）、產出（diff 或 artifact）、自動檢查的結果摘要。不給執行過程。
- 選 provider 時，優先避開執行者用過的 provider 和模型；沒有其他可用的就用同一家，但 session 一定是新的。
- 輸出格式固定：每一條 `pass | fail | unsure`，附一句理由。
  - 全部 `pass` → `done`。
  - 有 `fail` → 打回（`retry_count` + 1，理由寫進 `rejections`）。
  - 有 `unsure` 且沒有 `fail` → 轉 `blocked` 交給人，不打回。
- 審查的 token 計入該卡預算，run log 記為 `phase: review`。
- 只有在審查本身需要長期累積的專業判斷時（例如資安），才依 `role-design` 的四題設計成正式職位。

## 6. 審查開關

開關**只控制第 3 層**。第 2 層不花 token，預設一律執行；如果要關，另外設定 `checks: off`。

### 6.1 三層設定，優先序：卡片 > 職位 > 全域

| 層級 | 位置 | 值 |
|---|---|---|
| 全域 | `runner/config.yaml` 的 `verification.review` | `on` \| `off`（預設 `off`） |
| 職位 | `role.yaml` 的 `verify.review` | `on` \| `off` \| `inherit`（預設 `inherit`） |
| 卡片 | 卡片的 `review` 欄位 | `on` \| `off` \| 不填 |

另有一個全域的**強制關閉**：`verification.review_force_off: true` 時，不管職位和卡片怎麼設都不審查。用途是額度吃緊時一鍵省 token。

### 6.2 指令與介面

- `org review on|off`：切換全域預設。
- `org review force-off|release`：開啟或解除強制關閉。
- `org status` 和網頁 UI 顯示目前的審查狀態。

### 6.3 依預算自動關閉（選用）

`verification.auto_off_at_daily_usage: 0.8`：當天 token 用量達到每日上限的 80% 時，自動進入強制關閉，隔天恢復。預設不啟用。

### 6.4 關閉時的行為

- 第 2 層通過就轉 `done`，卡片標記 `review_skipped: true`，並記錄原因（`global` / `role` / `card` / `force_off` / `budget`）。
- 網頁 UI 在卡片上顯示「未審查」，任務歷史可以篩選。
- 之後重新開啟審查時，**不會**回頭補審已經 `done` 的卡片；要補審的話由人對單張卡執行 `org review card <id>`。

## 7. 對現有實作的影響

| 位置 | 變更 |
|---|---|
| `schemas/role.schema.json` | 新增 `verify` 區塊 |
| `schemas/task.schema.json`、cards 表 | 新增 `review`、`review_skipped`、`review_skip_reason` |
| `runner/config.yaml` | 新增 `verification` 區塊 |
| `runner/dispatch.py` 的 `_review` | 拆成「自動檢查」與「獨立審查」兩段；`projects.yaml` 的 test / lint 變成 `checks` 的一種 |
| run log | 新增 `phase: review` |
| CLI | 新增 `org review` 子命令 |
| 讀取 API、UI | 顯示審查狀態與「未審查」標記 |
| `org-skills/role-design/SKILL.md` | 新職位檢查清單加上「寫 `verify` 區塊」 |
| 文件用詞 | 「驗收檢查」改為「自動檢查」與「獨立審查」兩個詞 |

## 8. 待決定

1. 全域預設是 `off`（省 token，靠測試與人）還是 `on`（品質優先）？本提案建議 `off`：先讓 orchestrator 練習把驗收標準寫成可以自動檢查的形式，等量測到打回率或人工退件率偏高再開。
2. 審查結果 `unsure` 時轉 `blocked`，還是直接 `done` 並標記「待人確認」？本提案建議 `blocked`，因為比較保守。
