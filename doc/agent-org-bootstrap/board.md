# 看板任務狀態機與派工規則

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

卡片契約（`schemas/task.schema.json`）在 org repo；卡片狀態存在 runtime 目錄的 SQLite `<runtime_root>/board.db`，職位透過看板 MCP 工具或 outbox 檔案通道寫入（見 [repo-structure.md](repo-structure.md)）。

- **編號**：由看板配號。開卡不用給 `id`，看板在同一個交易內取現有 `T-<數字>` 的最大值加一（至少四位），並回傳實際編號。自己給的 `id` 會成為分支與目錄名稱，只能用英文、數字、`-` 與 `_`；重複或格式錯都會被拒絕。outbox 一次送出多張時，`id` 只當同批互相引用的代號，省略、格式錯或撞號就配新號，並同步改寫同批的 `context.related_cards`。
- **開卡權限**：職位只能在自己的 run 還有效時開卡，執行中的卡片只能在自己的專案開卡。
- **狀態流轉**：`queued` → `claimed`（寫入 `lease_expires_at` / `run_id`）→ `in_review` → `done`。需要人決定時是 `blocked`，不做了是 `cancelled`。
- **前後任務**：`depends_on` 列出要先完成的卡，全部是 `done` 或 `cancelled` 才開工，等待時卡片維持 `queued`。只能指向已存在或同一批較早的卡，所以不會互相等待；執行中的卡片只能指向自己專案的卡。開工時，前面任務的結果與檔案會交給執行者（見 [runner.md](runner.md#前面任務的結果)）。
- **取消**：人或執行長可以取消還沒完成的卡，正在等它的 `queued`、`blocked` 卡一併取消。執行中的 CLI 會停止，做到一半的內容留在卡片分支。已經開始合併，或成果已經在專案裡、只差更新子模組的卡不能取消。取消的卡可以由人恢復。
- **打回機制**：自動檢查失敗、獨立審查有 `fail`、與預設分支衝突或整合後檢查失敗時，卡片回到 `queued`，`retry_count` 加一並附上失敗摘要（`rejections`）。超過上限（預設 3 次）時轉為 `blocked`。
- **獨立審查不確定**：有 `unsure` 且沒有 `fail`，或無法取得可解析的審查結果時，卡片轉為 `blocked`，不打回也不增加 `retry_count`。人可以再審查一次、寫下要改的地方，或直接通過。
- **審查等候**：今天的 token 用完，或沒有可以審查的帳號時，卡片留在 `in_review` 並標上 `dispatch_hold`（`daily_token_budget`、`no_reviewer`），恢復後自動接著審查，不重做工作。
- **派工前出錯**：開始執行前發生未預期的錯誤時，卡片留在 `queued` 並標上 `dispatch_hold: dispatch_error`，之後每輪自動重試。詳細原因寫在終端機。
- **單卡 token 上限**：卡片用量達到 `limits.tokens_per_card` 時轉為 `blocked`，原因寫明用量與上限。人工解除封鎖後從當時的用量重新起算，等於再給一份相同的額度。已完成的工作即使達到上限，仍會審查一次。
- **每日 token 上限**：`limits.tokens_per_day` 是派工門檻，以本機時區的午夜換日。達到後 `queued` 的卡片標上 `dispatch_hold: daily_token_budget`，換日後自動繼續。已開始的執行不會中斷，也不預扣，多張卡同時執行時當日總用量可能超過上限。
- **需要人處理的卡**：`kind` 不是 `task` 的卡片不派工。處理完由 `queued` 或 `blocked` 直接轉為 `done`，轉換紀錄寫明是誰完成的。同一件事再次發生時重新開啟原卡，不另開新卡。
- **人工解除封鎖**：保留 `retry_count`。只差合併的卡（該次執行有 `merge_error`，而且不是被打回）回到 `in_review`。已完成但審查沒有結論的卡，沒有附備註時也回到 `in_review`，只重新審查。其他回到 `queued`。最近一次解除封鎖若有人工備註，Runner 會以「人工指示」放入執行者 prompt 的變動部分。
- **人工通過**：審查沒有結論的卡可由人直接通過，記在該次執行的 `accepted_by`。之後仍會做自動檢查與合併，不再獨立審查。
- **觸發模式**：
  - 主力：事件觸發（卡片進入 `queued` 時喚醒 Runner）。
  - 兜底：排程輪詢（每 1～5 分鐘由無 LLM 腳本回收逾時租約、重試暫時性錯誤）。
- **專案任務排程**：看板資料庫保存單次及每週排程。Runner 到點時用同一筆交易寫入本期紀錄、建立卡片及更新下次時間。每一期由排程 ID 與預定 UTC 時間識別。上一張排程卡或上次排程工具尚未完成時，本期略過。服務恢復後至多補一張到期卡，已過結束日期的每週排程會直接結束。排程可先執行工具，需要判斷時才開卡，執行紀錄存在 `tool_runs`（見 [runner.md](runner.md#排程工具)）。[專案任務排程](../../proposal/12-task-schedules/task-schedules.md)
- **卡片與 session**：卡片不記錄 session id，只可帶 `lane_id`（所屬工作線，由 orchestrator 指定，可省略）。見 [session.md](session.md)。
- **不計打回的退回**：未登入、額度用完、session 忙碌時，卡片回到 `queued`，`retry_count` 不加一（見 [providers.md](providers.md#錯誤處理)）。沒有可用的 provider 時，卡片標上 `waiting_capacity` 與最早的重置時間。
- **路徑鎖**：同一專案下 `scope.paths` 可能相交的卡片不會同時執行。鎖保留到檢查與合併結束，等候的卡維持 `queued`，不增加 `retry_count`。未宣告路徑的寫入卡鎖整個 repo。
- **合併前置條件**：目標 repo 有未提交變更或未切在預設分支時，待合併卡直接轉為 `blocked`，記錄原因且不增加 `retry_count`。

## 卡片欄位

```yaml
id: T-0123                        # 由看板配號；開卡時省略
title: 支援付款重試
description: 讓重送同一筆付款請求時沿用原付款結果。
acceptance:
  - 同一個冪等鍵重送時只扣款一次。
kind: task                       # task | role_request | human_action
project: billing-service          # 所屬專案；檢索範圍過濾用
role_id: backend-dev
lane_id: epic-42                  # 可省略
model_tier: medium                # high | medium | low；可省略，省略時用職位預設（見 providers.md）
provider_pref: [codex]            # 可省略
scope:
  paths: [src/billing/**]         # 逐項填專案內的相對路徑；開頭的 /、!、..、大括號與逗號會被拒絕
labels: [billing, retry]
depends_on: [T-0119]             # 可省略；要先完成的卡
context:                          # orchestrator 開卡時寫入（見 retrieval.md）
  related_cards: [T-0098]
  lessons:
    - {id: L-0042, summary: "付款重試必須帶冪等鍵"}
# 以下由 Runner 維護
retry_count: 1                    # 被打回的次數
rejections:                       # 每次打回的失敗摘要
  - "未處理冪等鍵重複的情況"
outcome: done                     # done | blocked；完成或轉 blocked 時補齊
review_skipped: true              # 關閉獨立審查時，通過自動檢查並完成的卡片
```

卡片被打回時必須附上 `lesson`（一兩句「下次要注意什麼」，見 [retrieval.md](retrieval.md)）。執行本身失敗（例如逾時）時沒有：

```yaml
lesson:
  summary: "付款重試必須帶冪等鍵，否則重送會重複扣款"
  applies_to: {paths: [src/billing/**], labels: [billing, retry]}
  source_card: T-0123
```

## 記錄與追溯

每次執行必須記錄：

- `role_id`、`role_version`、`skill_commit_sha`、exit code、產出 artifact 路徑。
- 實際選到的 `provider`、`profile`、`model`、`model_tier`，以及當時的 CLI 版本（見 [providers.md](providers.md)）。
- `session_id`、是否為 resume / fork。
- 本次呼叫的 input tokens（拆成 cached / uncached）與 output tokens。CLI 只回報累計值時須記錄差值（見 [session.md](session.md#計量與工作目錄)）。
- `explore_tokens`、`modify_tokens` 以第一次修改檔案為界，各含快取輸入、未快取輸入及輸出 token。可確認沒有修改的執行全計入探索。`first_edit_at` 是 UTC Unix 秒數，優先採用事件時間，事件沒附時間則用 adapter 觀察時間。`phase_split_method` 為 `exact`、`estimated` 或 `unavailable`，舊資料欄位留空。能力與估算方法見 [cli-adapters.md](cli-adapters.md#實測對照表)。
- `/usage?group_by=phase` 回傳 `explore`、`modify` 與 `unavailable` 的用量群組。同一筆執行可同時納入探索與修改。用量頁的比例以可區分階段的 token 為分母。
- 執行者自己做的檢索：`retrieval`（工具、查詢、回傳的 id、`index_version`，見 [retrieval.md](retrieval.md)）。
- 獨立審查另記一筆 `phase: review`，執行者的紀錄是 `phase: execute`。審查 token 計入原卡及每日預算。審查使用全新 session，不讀取或寫入 session 重用表。
- 自動合併的 `merged_sha` 記入執行 run 與完成轉換，卡片歷史 API 可讀取。合併失敗時，執行 run 和轉換會記錄失敗原因。
