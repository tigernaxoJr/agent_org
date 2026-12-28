# Session 重用與自動壓縮

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

目的：同一職位、同一模型的連續工作沿用 session，命中 prompt cache 以節省 token；session 變長時自動壓縮或輪替。前提是核心原則「Session 是快取，不是狀態」：任務必須能只靠「卡片 + artifact」重建，session 遺失只影響成本，不影響正確性。

實驗紀錄與數據：[proposal/01-roles-sessions-context](../../proposal/01-roles-sessions-context/roles-sessions-context.md)（附錄 A）。本文只寫能力；各 CLI 的具體指令、實測行為與版本見 [cli-adapters.md](cli-adapters.md)。

## 重用等級

由 `role.yaml` 的 `session.reuse` 設定（欄位見 [roles.md](roles.md#roleyaml-最小欄位規格)）。

| 等級 | 情境 | 階段 |
|---|---|---|
| `none` | 不相關任務、provider fallback | Phase 1 |
| `task` | 同一張卡被打回後重做：resume 該卡的 session，只補上打回摘要 | Phase 1 |
| `lane` | 同一工作線（卡片的 `lane_id`，由 orchestrator 指定）的連續任務 | 依量測開啟 |

`runner/config.yaml` 的 `sessions.lane_reuse` 和 `sessions.fork_on_split` 預設皆為 `false`。開啟 `lane_reuse` 後，允許重用 session 的職位有 `lane_id` 時按 lane 重用，未指定時按 `task:<card_id>`。職位設定為 `none` 時仍每次開新 session。

- 能 resume 的條件（三者皆成立）：session 表的 key 命中、距上次使用 < `max_idle_seconds`、session lease 未被佔用。否則開新 session（有交接摘要就從摘要開始）。
- 超過快取 TTL 的 resume 會全價重讀整段歷史，可能比新 session 更貴，所以 `max_idle_seconds` 不可省略。
- 不論是否重用，Runner 組 prompt 時一律採「固定前綴（soul.md → skill 目錄與常駐 skill → 架構地圖，見 [roles.md](roles.md#skill-載入)）＋ 變動後綴（任務卡 → 上下文 → 打回摘要）」，讓新 session 也能命中前綴快取。

## Session 表

位於 runtime 目錄的 `<runtime_root>/state.db`（見 [repo-structure.md](repo-structure.md)），是 Runner 私有的快取，不屬於看板。

- 任務卡**不記錄** session id；卡片只帶 `lane_id`（業務語意，可省略）。session id 綁定 provider、會失效，只有 Runner 需要知道。
- Key：`role_id`、`role_version`、`provider`、`profile`、`model`、`lane_id`，六者相同才可重用（session 存在 profile 的設定目錄裡，見 [providers.md](providers.md#profile)）。task 級重用以 `task:<card_id>` 當作 `lane_id`。
- 其他欄位：`session_id`、`last_cwd`、`last_used_at`、`usage_cumulative`、`compactions`、`lease_holder`、`lease_expires_at`。
- `role_version` 或 `model` 改變，舊 session 即失效（舊 session 帶的是舊版 soul 或舊模型的上下文）。

## Lease 與併發

- 開啟 `lane_reuse` 時，同一 runtime 內的同名 lane 同時只允許一張卡執行或審查。不同 lane 可以平行，仍受路徑鎖與並發上限約束。
- **session lease 必須由 Runner 強制執行**：有的 CLI 允許兩個 run 同時 resume 同一個 session，兩邊都回報成功，但歷史會分岔，其中一支的內容靜默遺失；有的 CLI 會拒絕第二個寫入者（各 CLI 行為見 [cli-adapters.md](cli-adapters.md) 的 `concurrent_writer_guard`）。被拒時 Runner 應視為「忙碌」，卡片回到 `queued`，不計入打回次數。

- 卡片執行期間，Runner 會定期續租。Runner 中途結束後，下次啟動會清掉沒有人在執行的卡片留下的租約（見 [runner.md](runner.md#鎖與派工)）。
- 對話持有自己 lane 的作業系統鎖，所以拿到鎖時還在的租約必定來自中途被結束的伺服器，直接清掉。Windows 上 CLI 會隨伺服器結束，可接續原 session。其他系統上 CLI 可能還在執行，改以交接摘要開新 session。

## 自動壓縮與輪替

- `auto_compact_tokens` 由 Runner 透過 adapter 的 `auto_compact_threshold` 能力轉成 CLI 參數。CLI 不支援（或尚未驗證）`resume` 或 `auto_compact_threshold` 時，不重用 session，一律新 session ＋ 交接摘要。
- 壓縮次數達到 `rotate_after_compactions` 時輪替：Runner 要求當前 session 寫一份**交接摘要 artifact** 回看板（進度、決策、相關檔案與符號），之後的工作從摘要開新 session。對話的摘要產生失敗時，改用最近幾輪的對話內容。
- 換 provider 或換 profile 時同樣以「交接摘要 ＋ 新 session」接手。session 屬於某個 provider/profile（一組登入、一個訂閱），不跨 provider、也不跨同一 provider 的不同訂閱共用或搬移。因額度用盡而換 profile 時，原 session 已無法再寫摘要，改用看板上最近一次的提交摘要（見 [providers.md](providers.md#路由等級到實際模型)）。

## 執行長記得多少

對話只有一條，由使用者與所有外部工具共用，會一直變長。執行長每次回覆時，手上有這些內容：

| 情況 | prompt 或 session 裡的內容 |
|---|---|
| 沿用原 session | CLI 保留的歷史，過長時由 CLI 壓縮 |
| 壓縮次數達上限而輪替 | 原 session 寫的交接摘要 |
| 閒置過久、換 CLI／帳號／模型、職位版本改變、開新對話 | 最近 3 輪，每則最多 1,500 字元，截斷處會標明 |
| 從某件工作繼續 | 另外附上原始需求、任務與成果摘要 |

更早的內容不摘要，改成隨時可查。每一輪開始前，Runner 把之前的完整對話寫進工作目錄的 `conversation.md`，包含輪次、時間、發言者、所屬工作、原文與開出的任務；沒有完成的輪次也會寫明原因。原文一律加上引用符號，訊息裡的文字不能冒充另一輪對話。Runner 並在 prompt 請執行長遇到不知道的事先查，再猜測或反問。訊息來自外部工具時，prompt 會寫明是哪一個。

不做摘要的理由：

- 每次開新 session 都要多一次呼叫，而且仍會漏掉細節，漏了什麼也沒有人知道。
- 檔案在需要時才讀，不佔 token，內容就是原文。
- 三種 CLI 都能讀檔，不依賴 MCP，也不必修改使用者自己的執行長職位。

寫檔失敗時只留下紀錄，照常回覆。

## Fork（拆 lane 時使用，依量測開啟）

- 兩個開關皆開啟時，子 lane 首次執行可從母 lane fork。母 lane 是最後一個 `/` 前的路徑，例如 `epic-auth/api` 的母 lane 是 `epic-auth`。母 session 須仍在快取期限內、沒有寫入者，且職位、版本、供應商、profile 與模型一致，adapter 也須支援 `fork`。條件不足時開新 session。
- 同一母 session 可供多個子 lane 同時 fork。Runner 以共享租約保護 fork 期間的母 session，並在取得租約時讀取母 session 當下的累計用量。子 lane 後續以自己的 session 累計值計量。
- fork 後第一次呼叫是否命中母 session 的快取，因 CLI 而異（見 [cli-adapters.md](cli-adapters.md)）。不命中的 CLI，母 session 很長時改用「交接摘要 ＋ 新 session」可能更划算。

## 計量與工作目錄

- resume 與 fork 一律明確指定本次的工作目錄（adapter 的 `set_cwd`）。實測有 CLI 在 resume 時沿用建立 session 時的舊目錄，會寫錯 worktree。
- 計量以單次呼叫的用量為準。CLI 只回報累計值時取前後差值；fork 出來的子 session 若從母 session 的累計值起算，基準要設成母 session 當下的值。
- 各 CLI 的具體指令與陷阱見 [cli-adapters.md](cli-adapters.md)。
