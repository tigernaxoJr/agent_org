# Provider：帳號、額度與模型路由

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

本文只寫能力；各 CLI 的具體指令、輸出格式與實測版本見 [cli-adapters.md](cli-adapters.md)。設計來源：[提案 02](../../proposal/02-providers-capacity-ui/providers-capacity-ui.md)。

## 原則

1. **系統不經手憑證**：登入一律交給各 CLI 的官方流程，憑證留在 CLI 自己的設定目錄。系統只記錄「用哪個設定目錄」與登入狀態。
2. **登入只能由人做**：任何職位（包括 orchestrator）都不能登入；發現登入失效時，開卡請人處理。
3. **額度是觀察值，不是保證**：各家通常只提供使用比例與重置時間，而且多半要在模型呼叫時才看得到。顯示與決策都要帶上來源與觀察時間。
4. **orchestrator 選等級，Runner 選實際模型**：orchestrator 在卡片上寫需要的等級；Runner 在派工當下依額度與規則決定 provider、profile 與模型。
5. **CLI 會變**：能力讀不到時降級為 `unknown`，不中斷（見 [cli-adapters.md](cli-adapters.md)）。

## Profile

一個 **profile** 是「某個 provider 的一組登入」，對應一個 CLI 設定目錄。同一 provider 可以有多個 profile。存在 runtime 的 `state.db`。

| 欄位 | 說明 |
|---|---|
| `provider`、`profile` | 例如 `codex` / `default` |
| `config_dir` | `default` 表示使用 CLI 的預設目錄（沿用使用者既有的登入）；其他值為 `<runtime_root>/profiles/<provider>/<profile>/` |
| `auth_status` | `ok` / `expired` / `unknown` |
| `auth_method`、`plan` | 例如訂閱登入 / 方案名稱；**不記錄 email、組織名稱** |
| `login_expires_at`、`checked_at` | 執行中被服務拒絕登入的時間（沒有就空白）、上次檢查的時間 |

- 設定目錄不可放在系統暫存目錄下（實測有 CLI 會因此警告）。
- CLI 不支援 `config_dir` 能力時，該 provider 只能有 `default` 一個 profile。
- session 存在設定目錄裡，所以 session 表的 key 包含 `profile`（見 [session.md](session.md#session-表)）。

## 登入

`org login <provider> [--profile 名稱]`（Phase 2 由 UI 觸發同一流程）：

1. Runner 依 profile 設定好設定目錄的環境變數（`config_dir` 能力）。
2. 啟動該 CLI 的互動式登入（`login` 能力），由使用者完成瀏覽器或裝置碼驗證。
3. 以 `auth_status` 能力確認登入成功，寫入 profile 表。

執行中依 adapter 的 `error_signatures` 辨識出「未登入」時：

1. profile 標為 `expired`。
2. 卡片放回 `queued`，**不算打回**。
3. 開一張「重新登入 <provider>/<profile>」的卡，並在 UI 與 `org status` 提醒。

登入狀態指令只看本機有沒有存登入，不知道服務已經不接受。所以執行中被拒絕後，指令就算回報已登入，profile 仍是 `expired`，直到有人從帳號頁或用 `org login` 登入成功，或把那張卡標為已處理。都沒有的話，10 分鐘後再試一次，因為使用者也可能在別處登入了。同一個 profile 連續 3 次執行都被拒絕，就不再自己試，卡片留在 `queued` 等人登入。

主動探測確認登入失效時也會開卡。同一 provider/profile 共用一張 `human_action` 卡：探測到登入恢復就自動完成，再次失效時重新開啟同一張。探測沒有明確結果時沿用上次的登入狀態。

## 模型目錄：`runner/providers.yaml`

org repo 內、人工維護的**政策**：哪些模型允許使用、各等級對應哪個模型。CLI 的呼叫方式不寫在這裡（在 adapter manifest）。

```yaml
tiers: [high, medium, low]          # 卡片與 role.yaml 只用等級

providers:
  codex:
    tiers:
      high:   {model: gpt-6.2-sol,   effort: high}
      medium: {model: gpt-6.2-sol,   effort: medium}
      low:    {model: gpt-6.1-terra, effort: low}
  claude:
    quota_groups:                    # 有些額度只限制某一種模型
      opus: ['*opus*']
      sonnet: ['*sonnet*']
    tiers:
      high:   {model: opus}
      medium: {model: sonnet}
      low:    {model: haiku}
  agy:
    quota_groups:                    # 同一組內的模型共用額度
      gemini: [gemini-4-neon-*, gemini-4-carbon-*, gemini-helium-*, gemini-4-hydrogen-*]
      third_party: [claude-opus-5-5-*, claude-sonnet-5-5-*]
    tiers:
      high:   {model: gemini-4-neon-high}
      medium: {model: gemini-4-neon-medium}
      low:    {model: gemini-4-neon-low}
```

- 模型對應只是範例，實際以使用者的政策為準。
- 有 `list_models` 能力而且已登入的 CLI，檢查服務時順便比對目錄裡的模型是否還在它的清單上，最多每 6 小時一次。不在清單上就在帳號頁提醒人改選，但不會因此停止派工。CLI 列不出清單時不下結論。職位自己指定的模型不在比對範圍。
- `providers.yaml` 的某個項目有錯，或某個 CLI 的 adapter 出錯時，只停用那一個服務，其他照常。原因寫在伺服器紀錄，沒有其他服務可用時也會寫在對話裡。

## 額度：`provider_status` 表（runtime `state.db`）

由 adapter 的 `quota_snapshot` 能力取得，盡量**附帶在正常執行上**；資料過舊又需要決策時，才用最便宜的方式主動探測。adapter 負責把各 CLI 的格式正規化成「額度桶」：

| 欄位 | 說明 |
|---|---|
| `provider`、`profile`、`bucket` | 例如 `codex/default/5h`、`agy/default/gemini-weekly` |
| `remaining` | 0～1 的剩餘比例 |
| `resets_at` | 重置時間（UTC） |
| `state` | `ok` / `low` / `exhausted` / `unknown`；門檻寫在 `runner/config.yaml` |
| `source`、`observed_at` | `run:<run_id>` 或 `probe`，以及觀察時間 |

一個模型可用，必須它所屬的**每一個**桶（例如 5 小時與每週）都不是 `exhausted`。名稱帶前綴的桶（例如 `gemini-weekly`、`opus-7d`）只限制 `quota_groups` 裡同名的那組模型，其他桶限制整個帳號。同一個桶以最後一次的讀數為準。

## 路由：等級到實際模型

**欄位**：

- 卡片：`model_tier`（`high` / `medium` / `low`，可省略，省略時用職位預設）、`provider_pref`（可省略）。由 orchestrator 填。
- `role.yaml`：`routing.model_tier`、`routing.allowed_cli`、`preferred_cli`、`fallback_cli`（見 [roles.md](roles.md#roleyaml-最小欄位規格)）。

**Runner 的選擇規則（確定性）**：

1. **候選**：`allowed_cli` ∩ `provider_pref`（有填才取交集）∩ 可解析模型且 `run_headless` 能力可用的 provider。職位的 `routing.models` 逐欄覆寫卡片等級（省略時為職位等級）的模型與 effort。
2. **過濾**：profile 已登入、相關額度桶都不是 `exhausted`、並發未滿。
3. **排序**：
   1. 能 resume 既有 session 的優先（session 隸屬於原 provider/profile）。
   2. `preferred_cli`，再來 `fallback_cli`。
   3. 額度餘裕較多者；`unknown` 排在有數據的之後。
4. **沒有可用候選**：
   - 額度問題：卡片留在 `queued`，標上 `waiting_capacity` 與最早的重置時間。
   - 登入問題：照上方「登入」開卡請人處理。

同一 provider 下，若原 profile 的相關額度桶用盡，Runner 可改用其他仍有額度的 profile，並啟用該 profile 自己的 session。不同 profile 是不同訂閱，session 不共用：換 profile 視同換執行者，以交接摘要接手（見 [session.md](session.md#session-表)）。實際選到的 provider、profile、模型與等級會寫進 run log。帳號頁每個 profile 一列，個別顯示登入狀態及額度，並標示目前有 Runner 執行的 profile。

**orchestrator 看到什麼**：透過工具 `get_capacity()` 取得每個 provider/profile 的精簡摘要（狀態、可用等級、各桶剩餘與重置時間、觀察時間）。用途是規劃與回答使用者，不是指定模型；看不到原始數據與帳號資訊。

不能打開網頁的 provider（adapter 設 `web_pages: false`）只接 `low` 等級的 `web` 職位卡片，因為 `medium` 以上的工作可能需要查證原始網頁。

## 錯誤處理

| 狀況（由 adapter 的 `error_signatures` 辨識） | Runner 的處理 | 打回次數 |
|---|---|---|
| 未登入、登入過期或被撤銷 | profile 標 `expired`，開卡請人登入 | 不計 |
| 額度用完 | 桶標 `exhausted` 到 `resets_at`（不知道時間就一分鐘後再試），卡片回 `queued` 改派 | 不計 |
| session 忙碌（另一個寫入者） | 卡片回 `queued`（見 [session.md](session.md#lease-與併發)） | 不計 |
| 提示詞超過命令列上限，截短後仍放不下 | 不啟動 CLI，卡片轉 `blocked` 並說明原因 | 不計 |
| 超過職位的時間上限 | 一般失敗，原因寫明是逾時 | 計入 |
| 正常結束但輸出讀不出任何紀錄 | 一般失敗 | 計入 |
| 無法辨識的失敗 | 一般失敗 | 計入 |

- 只看結束這次執行的那個事件。CLI 自己重試成功的錯誤，以及其他程式（例如使用者掛的 MCP server）印在 stderr 的訊息都不算。沒有這種事件時才看 stderr。
- 文字看不出原因，但 CLI 回報的額度已經用盡時，算額度用完。
- 同一張卡連續 5 次因為同一個原因（未登入，或額度用完）沒做成，就轉 `blocked` 並寫明原因，等人處理後再重新開始。
- CLI 說的失敗原因會遮蔽敏感資訊並縮短，寫進 `runs/<run_id>/failure.txt`、打回原因、對話的錯誤說明與伺服器紀錄。執行本身失敗的卡沒有做出可以檢討的東西，所以不寫 `lesson`。

## 寫入能力

職位的工具與卡片的 `scope.paths` 決定一張卡交付什麼，每個 provider 都一樣：

| 職位或卡片 | 交付 | CLI 的寫入權限 |
|---|---|---|
| 有 `write_repo`、`edit_repo`、`git_commit` 之一，或卡片有 `scope.paths` | 新的 commit，跑專案檢查後合併 | 工作目錄可寫 |
| 只有 `run_tests`、`shell`、`bash` | 回報。執行中改動的檔案丟棄，列在 `artifacts` 的檔案保留 | 工作目錄可寫 |
| 以上都沒有 | 回報 | 唯讀 |

回報類的卡不要求 commit、不跑專案檢查、不合併，也不佔路徑鎖。

沒有 MCP 的 provider 使用 outbox 檔案通道，涵蓋 `submit_result`、`write_task_card`、`cancel_card`、`propose_role`、`register_project`、`propose_skill`、`assign_skill`（依職位的工具權限）。檔案裡的卡片 `id` 只是同批互相引用的代號，由看板配號；一張不合格不影響其他張。卡片執行把沒開成的卡寫進提交摘要，對話則保留 AI 的回覆並在後面列出處理結果。

沒有 MCP 的 provider 以唯讀模式執行時不能寫檔，改在最後的回覆裡放 `org-outbox` 區塊，每塊一則 JSON 訊息。Runner 取出後走同一套驗證與權限檢查，並從回覆移除區塊。讀看板的工具（`list_cards`、`get_card`、`get_capacity`）則由 Runner 在提示中附上執行當下的看板內容；卡片執行只附同專案的卡，並附上 `context.related_cards` 的全文與歷程；對話附最多 10 張未完成卡片的全文。`get_skill` 與檢索工具沒有替代。

沒有寫入隔離的 provider，只有職位的 `role.yaml` 設定 `routing.allow_unscoped_writes: true` 時才可接工作目錄需要可寫的卡片。
