# 修訂提案 02：Provider 帳號、額度與模型路由、狀態 UI

- 狀態：已採納（2026-12-20）。結論寫入 `doc/agent-org-bootstrap/providers.md`、`status-ui.md`、`cli-adapters.md`，以及 `board.md`、`roles.md`、`session.md`、`repo-structure.md`、主檔 Phase 1。採納時依「CLI 會變」原則調整：CLI 的具體指令與格式（本提案 2.2、3.1 的 `config_dir_env` / `quota_source`、3.2）移到 adapter manifest 與 `cli-adapters.md` 對照表，規格只寫能力。
- 日期：2026-12-20
- 修訂對象：`doc/agent-org-bootstrap/`（`runner.md`、`roles.md`、`board.md`、`session.md`、`repo-structure.md`、主檔 Phase 1）
- 路徑慣例：本提案提到的實驗路徑皆相對於本提案資料夾（例如 `experiments/cli-probe/`）

---

## 0. 背景

看板系統要能做到三件事：

1. 引導使用者登入各家 CLI、保存登入狀態，之後由 Runner 調用。
2. 掌握各 CLI 目前的額度與可用模型；orchestrator 也要知道，才能規劃派工。
3. 提供 UI 顯示使用者想看的資訊：任務歷史、誰正在做、登入了哪些 provider、額度剩餘等。

各 CLI 實際提供哪些資訊，已用探測實驗確認（見[附錄 A](#附錄-a探測實驗)）。本提案的設計以實測結果為準。

## 1. 原則

1. **系統不經手憑證**：登入一律交給各 CLI 的官方流程，憑證留在 CLI 自己的設定目錄。系統只記錄「用哪個設定目錄」與登入狀態。
2. **登入只能由人做**：任何職位（包括 orchestrator）都不能登入；發現登入失效時，開卡請人處理。
3. **額度是觀察值，不是保證**：各家只提供使用百分比與重置時間，而且多半要在模型呼叫時才看得到。顯示與決策都要帶上「來源」與「觀察時間」。
4. **orchestrator 選等級，Runner 選實際模型**：orchestrator 在卡片上寫需要的等級；Runner 在派工當下依額度與規則，決定 provider、profile 與模型。這是確定性的規則，用腳本做。
5. **只有一組讀取 API**：UI、`org status`、orchestrator 的工具都讀同一組 API，數據才不會各說各話。
6. **CLI 會變**：本提案中的指令與輸出格式都是 2026-12-20 對特定版本的觀察（見附錄 A），不是規格。規格只寫能力，指令放在 adapter；版本變更時重新驗證，讀不到就降級為 `unknown`。

## 2. Provider 帳號與登入

### 2.1 Profile

一個 **profile** 是「某個 provider 的一組登入」，對應一個 CLI 設定目錄。同一 provider 可以有多個 profile（例如兩個帳號）。

| 欄位 | 說明 |
|---|---|
| `provider`、`profile` | 例如 `codex` / `default` |
| `config_dir` | `default` 表示使用 CLI 的預設目錄（沿用使用者既有的登入）；其他值是 `<runtime_root>/profiles/<provider>/<profile>/` |
| `auth_status` | `ok` / `expired` / `unknown` |
| `auth_method`、`plan` | 例如 `claude.ai` / `pro`；**不記錄 email、組織名稱** |
| `login_expires_at`、`checked_at` | 有提供才記錄 |

存在 runtime 的 `state.db`，不進看板、不進 repo。

設定目錄不可放在系統暫存目錄下：codex 實測會警告 `CODEX_HOME` 位於系統暫存目錄時無法建立輔助程式。

### 2.2 登入流程

`org login <provider> [--profile 名稱]`（Phase 2 由 UI 觸發同一流程）：

1. Runner 依 profile 設定好設定目錄的環境變數。
2. 啟動該 CLI 的登入指令（互動式，由使用者完成瀏覽器或裝置碼驗證）。
3. 執行該 CLI 的狀態指令確認登入成功，寫入 profile 表。

各 CLI 的實測對應（codex-cli 0.179.0、Claude Code 2.1.353、agy 1.6.1，2026-12-20；詳見附錄 A。版本變更後可能不同）：

| | codex | claude | agy |
|---|---|---|---|
| 登入 | `codex login`（`--device-auth` 裝置碼） | `claude auth login` | `agy login`（`--no-browser` 貼授權碼） |
| 查狀態 | `codex login status`：已登入 exit 0；未登入 exit 1 | `claude auth status --json`：未登入時 exit 1 | `agy login --status`：已登入 exit 0；未登入 exit 1（help 說明） |
| 設定目錄變數 | `CODEX_HOME` ✅ | `CLAUDE_CONFIG_DIR` ✅ | **未找到**（待驗證） |

agy 在找到設定目錄的隔離方式之前，只支援 `default` 一個 profile。

### 2.3 執行中發現登入失效

Runner 依附錄 A 的錯誤特徵辨識「未登入」：

1. 把該 profile 標為 `expired`。
2. 卡片放回 `queued`，**不算打回**（`retry_count` 不加一）。
3. 開一張「需要人類：重新登入 <provider>/<profile>」的卡，並在 UI 提醒。

### 2.4 對 session 表的影響

session 存在設定目錄裡，所以 **session 表的 key 要加上 `profile`**。提案 01 §4.5 的 `home_slot` 由 profile 取代。

## 3. 模型目錄與額度

### 3.1 靜態目錄：`runner/providers.yaml`（org repo，人工維護）

把「等級」對應到各 provider 的實際模型，並記錄額度怎麼取得：

```yaml
tiers: [high, medium, low]          # 卡片與 role.yaml 只用等級

providers:
  codex:
    config_dir_env: CODEX_HOME
    quota_source: rollout_token_count     # 見 3.2
    tiers:
      high:   {model: gpt-6.2-sol,   effort: high}
      medium: {model: gpt-6.2-sol,   effort: medium}
      low:    {model: gpt-6.1-terra, effort: low}
  claude:
    config_dir_env: CLAUDE_CONFIG_DIR
    quota_source: stream_json_rate_limit_event
    tiers:
      high:   {model: opus}
      medium: {model: sonnet}
      low:    {model: haiku}
  agy:
    config_dir_env: null                  # 待驗證
    quota_source: agy_usage_json
    quota_groups:                          # agy 同一組內的模型共用額度
      gemini: [gemini-4-neon-*, gemini-4-carbon-*, gemini-helium-*, gemini-4-hydrogen-*]
      third_party: [claude-opus-5-5-*, claude-sonnet-5-5-*]
    tiers:
      high:   {model: gemini-4-neon-high}
      medium: {model: gemini-4-neon-medium}
      low:    {model: gemini-4-neon-low}
```

- 上面的模型對應只是範例，實際以使用者的政策為準。目錄只列**允許使用**的模型，政策就落實在這裡。
- Runner 定期用列模型的指令（codex `codex debug models`、agy `agy models`）檢查目錄裡的模型是否仍然存在；不存在就標記該等級不可用，並提醒人更新目錄。claude 沒有列模型的指令，只能靠別名。

### 3.2 額度從哪裡來（codex-cli 0.179.0、Claude Code 2.1.353、agy 1.6.1 實測，2026-12-20）

下表是 adapter `quota_snapshot` 能力在這些版本上的實作方式；CLI 更新後要重新驗證，解析失敗時額度桶標為 `unknown`，不中斷執行。


| | 取得方式 | 是否需要模型呼叫 | 內容 |
|---|---|---|---|
| codex | 每次執行後讀 session rollout 檔（`<CODEX_HOME>/sessions/**/*<thread_id>.jsonl`）最後一個 `token_count` 事件的 `rate_limits` | 是（附帶在正常執行上） | 5 小時與 7 天兩個視窗的 `used_percent`、`resets_at`、`plan_type`、credits、`rate_limit_reached_type` |
| claude | `--output-format stream-json --verbose` 的 `rate_limit_event` | 是（附帶在正常執行上） | `five_hour`、`seven_day` 的 `utilization`、`resetsAt`、`status` |
| agy | `agy usage --json` | **否**（0 token） | 每個額度組的 5 小時與每週 `remaining_fraction`、`reset_time` |

- `codex exec --json` 的標準輸出**沒有**額度資訊，只能從 rollout 檔讀。
- claude 的 `--output-format json` 結果**沒有**額度事件，Runner 必須改用 `stream-json`。
- codex 與 claude 沒有找到「不呼叫模型就能查額度」的指令（待驗證），所以以**附帶在正常執行上**為主；資料過舊又需要決策時，才用最便宜的模型主動探測一次。

### 3.3 `provider_status` 表（runtime `state.db`）

把三家的格式正規化成同一種「額度桶」：

| 欄位 | 說明 |
|---|---|
| `provider`、`profile`、`bucket` | 例如 `codex/default/5h`、`agy/default/gemini-weekly` |
| `remaining` | 0～1。codex 用 `1 - used_percent/100`，claude 用 `1 - utilization`，agy 直接用 `remaining_fraction` |
| `resets_at` | 重置時間（UTC） |
| `state` | `ok` / `low` / `exhausted`，門檻寫在 `runner/config.yaml`（例如低於 0.15 為 `low`，CLI 回報被拒或低於 0.02 為 `exhausted`） |
| `source`、`observed_at` | `run:<run_id>` 或 `probe`，以及觀察時間 |

一個模型可用，必須它所屬的**每一個**桶都不是 `exhausted`（例如 5 小時與每週都要有餘裕）。

## 4. 路由：等級到實際模型

### 4.1 欄位

- **卡片**：`model_tier`（`high` / `medium` / `low`，可省略）、`provider_pref`（可省略）。由 orchestrator 填。
- **role.yaml**：`routing` 增加 `model_tier`（預設等級）與 `allowed_cli`（允許的 provider 清單）；保留 `preferred_cli`、`fallback_cli`。

### 4.2 Runner 的選擇規則（確定性）

1. **候選**：`allowed_cli` ∩ `provider_pref`（有填才取交集）∩ 目錄裡有該等級的 provider。
2. **過濾**：profile 已登入、相關額度桶都不是 `exhausted`、並發未滿。
3. **排序**：
   1. 能 resume 既有 session 的優先（session 不能跨 provider 搬移，換 provider 就失去快取）。
   2. `preferred_cli`，再來 `fallback_cli`。
   3. 額度餘裕較多者。
4. **沒有可用候選**：
   - 是額度問題：卡片留在 `queued`，標上 `waiting_capacity` 與最早的重置時間。
   - 是登入問題：照 2.3 開卡請人處理。

實際選到的 provider、profile、模型、等級寫進 run log。

### 4.3 orchestrator 看到什麼

orchestrator 透過工具 `get_capacity()` 取得一份精簡摘要，每個 provider 一行，例如：

```text
codex  ok    tiers=high,medium,low  5h=31% (resets 05:44)  7d=74%
claude low   tiers=high,medium,low  5h=63%                  7d=29% (resets 12/22)
agy    ok*   tiers=...              gemini: 5h=86% 7d=2% (exhausted soon)  third_party: 100%
```

用途是**規劃與回答使用者**（例如「claude 本週額度剩不多，高等級任務會改由 codex 執行」），不是讓它指定模型。它看不到原始數據、email 或帳號資訊。

### 4.4 錯誤處理

| 狀況 | Runner 的處理 | 打回次數 |
|---|---|---|
| 未登入（附錄 A 的特徵） | profile 標 `expired`，開卡請人登入 | 不計 |
| 額度用完（CLI 回報被拒） | 桶標 `exhausted` 到 `resets_at`，卡片回 `queued` 改派 | 不計 |
| codex `already has an active writer` | 視為 session 忙碌（提案 01） | 不計 |

額度用完時各 CLI 的實際錯誤特徵尚未觀察到（實驗時沒有真的用完），待驗證。

## 5. 讀取 API 與 UI

### 5.1 讀取 API（Runner 提供；可用 MCP 實作）

| 端點 | 內容 |
|---|---|
| `board` | 各狀態的卡片；進行中的卡附上職位、run、provider/模型、已執行時間 |
| `card_history(id)` | 時間軸：開卡、領單、每次執行、審查結果、打回原因、token 成本 |
| `providers` | 各 profile 的登入狀態、額度桶、可用等級 |
| `roles` | registry、版本、`draft` / `active` |
| `usage(group_by, since)` | 依職位、provider、日期統計 token 與快取命中率 |

### 5.2 UI 頁面

| 頁面 | 內容 |
|---|---|
| 看板 | 各狀態的卡片；**誰正在做**：職位、provider/模型、已執行多久 |
| 任務歷史 | 每張卡的時間軸 |
| 帳號與額度 | 各 profile 登入狀態、各額度桶的剩餘與重置時間、觀察時間；過舊的數據要標示 |
| 職位 | registry 與版本 |
| 用量 | token 用量與快取命中率（提案 01 §7 的量測） |

- UI **不存自己的狀態**，只讀 API。
- UI 能做的寫入只有本來就該由人做的事：登入、核准職位 `draft → active`、解除 `blocked`、調整並發上限。
- 只監聽 localhost；不顯示任何憑證、email 或組織名稱。

## 6. 階段調整

主規格目前寫「Phase 1 不做 UI」。建議改為：

| 階段 | 內容 |
|---|---|
| Phase 1 | profile 表、`org login`、`providers.yaml`、`provider_status`（附帶在執行上收集）、等級路由、讀取 API、`org status`（文字輸出） |
| Phase 2 | 網頁 UI（同一組 API）、主動探測、多 profile |

## 7. 採納後要修改的文件

- `runner.md`：Provider 帳號與登入（第 2 節）、路由規則（第 4 節）、錯誤處理；claude 改用 `stream-json`。
- `roles.md`：`routing` 增加 `model_tier`、`allowed_cli`。
- `board.md`：卡片增加 `model_tier`、`provider_pref`；`waiting_capacity`；run log 記錄實際選到的 provider/profile/模型/等級。
- `session.md`：session 表 key 加 `profile`。
- `repo-structure.md`：`runner/providers.yaml`；runtime 增加 `profiles/`。
- 主檔：Phase 1 清單；組成表增加「Provider 與 UI」一列與新的細節檔。

---

## 附錄 A：探測實驗

- 日期：2026-12-20；Windows 11；codex-cli 0.179.0、Claude Code 2.1.353、agy 1.6.1。
- 腳本：`experiments/cli-probe/probe.py <工作目錄>`。原始輸出放在工作目錄（可能含帳號資訊，不 commit）；`summary.json` 已遮蔽 email。
- 未登入測試使用空的設定目錄，不動到真實憑證。每次執行會發出三次很便宜的模型呼叫。

### A.1 登入狀態

| | 已登入 | 未登入（空設定目錄） |
|---|---|---|
| codex | `codex login status` → `Logged in using ChatGPT`，exit 0 | `login status` → `Not logged in`，exit 1；`exec` → stderr `Error: Not logged in. Run \`codex login\` or set CODEX_API_KEY.`，exit 1 |
| claude | `claude auth status --json` → `loggedIn: true`、`authMethod`、`subscriptionType`、`loginExpiresAt` 等，exit 0 | `auth status` → `loggedIn: false`，exit 1；`-p` → `is_error: true`、`terminal_reason: api_error`、`result: "Not logged in · Please run /login"`，exit 1 |
| agy | `agy login --status` → `Signed in as <email> (Google OAuth).`，exit 0 | 未測（找不到設定目錄的環境變數，無法安全地模擬未登入） |

`claude auth status` 的輸出含 email 與組織名稱，Runner 只能取必要欄位。

### A.2 模型清單

- codex：`codex debug models` 輸出完整 JSON 目錄（slug、`visibility`、`context_window`、可用 reasoning 等級等），共 13 個，其中 4 個 `visibility: hide`。
- agy：`agy models` 每行一個（id 與顯示名稱），共 23 個：Gemini 系列與 Claude 系列，各含 low/medium/high 等變體。
- claude：沒有列模型的指令；`--model` 接受別名（`opus`、`sonnet`、`haiku` 等）或完整名稱。

### A.3 額度

- codex：`exec --json` 標準輸出只有 `thread.started`、`turn.started`、`item.completed`、`turn.completed`，**沒有額度**。rollout 檔的 `token_count` 事件有 `rate_limits`：`primary`（300 分鐘）與 `secondary`（10080 分鐘）各自的 `used_percent` 與 `resets_at`，另有 `plan_type`、`credits`、`rate_limit_reached_type`。
- claude：`stream-json --verbose` 有一個 `rate_limit_event`，`unifiedWindows` 內有 `five_hour` 與 `seven_day` 的 `utilization`、`resetsAt`、`status`。
- agy：`agy usage --json` 不呼叫模型（usage 全為 0），回傳額度組（實測：Gemini 組、Claude/GPT 組），每組有 `5h` 與 `weekly` 兩個桶的 `remaining_fraction` 與 `reset_time`。`-p --output-format json` 的結果只有 `conversation_id`、`usage` 等，**沒有額度**。

### A.4 順帶發現

1. **codex rollout 的 `last_token_usage` 就是單次呼叫的用量**，不必再用累計值相減（提案 01 的計量規則可簡化，待確認 resume 情境也成立）。
2. **claude 有 `--autocompact <auto|tokens>`**（至少 100k），可調整自動壓縮門檻（依 help 文字，未實測）。這回答了提案 01 附錄 A.3 的一項待驗證。
3. **claude 的 `--system-prompt`、`--append-system-prompt` 搭配 `--system-prompt-snapshot`（預設 on）**：系統提示在對話第一次請求時記錄，之後的請求與 resume 都沿用記錄，**即使之後傳入不同文字也一樣**，直到壓縮為止（依 help 文字）。這代表職位改版後 resume 舊 session 仍會用舊指示，再次證明 session key 必須包含 `role_version`。
4. **claude 無頭執行會跑使用者層級的 hooks**（實測 stream 中有 `hook_started`）。職位執行時可能需要用 `--setting-sources` 排除使用者設定，避免個人設定混進職位（待驗證）。`--bare` 會略過說明檔與 hooks，但只接受 API key，不能用訂閱登入。
5. **agy 有 session 續用**：`--conversation <id>`（`-r`）、`--continue`，`-p --output-format json` 會回傳 `conversation_id`。與「agy 沒有 session 重用」的既有認知不同，需另外驗證行為。agy 執行檔內也有 `AGY_CLI_AUTO_COMPACT_OVERRIDE` 字串（用途未驗證）。
6. **agy `-p` 會把下一個參數當成 prompt**：`agy -p --model X "prompt"` 會失敗；要寫成 `agy --model X --output-format json -p "prompt"`。
7. **codex 在未關閉 stdin 時仍會印出等待訊息**；Runner 一律 `< /dev/null`（與提案 01 一致）。

### A.5 尚未驗證

- agy 的設定目錄隔離方式（多 profile 的前提）與未登入時的錯誤特徵。
- codex、claude 是否有「不呼叫模型就能查額度」的方式（例如 codex `app-server` 的帳號介面）。
- 額度用完時，各 CLI 的錯誤特徵與 exit code。
- 各 CLI 登入流程能否由 UI 代為顯示裝置碼或授權網址（codex `--device-auth`、agy `--no-browser`；claude 待查）。
- claude `--setting-sources` 能否在保留訂閱登入的前提下排除使用者 hooks。
- 上面 A.4 依 help 文字得出的項目（claude `--autocompact`、`--system-prompt-snapshot`）的實際行為。
