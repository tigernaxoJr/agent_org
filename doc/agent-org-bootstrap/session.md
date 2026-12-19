# Session 重用與自動壓縮

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

目的：同一職位、同一模型的連續工作沿用 session，命中 prompt cache 以節省 token；session 變長時自動壓縮或輪替。前提是核心原則「Session 是快取，不是狀態」：任務必須能只靠「卡片 + artifact」重建，session 遺失只影響成本，不影響正確性。

實驗紀錄與數據：[proposal/01-roles-sessions-context](../../proposal/01-roles-sessions-context/roles-sessions-context.md)（附錄 A）。

## 重用等級

由 `role.yaml` 的 `session.reuse` 設定（欄位見 [roles.md](roles.md#roleyaml-最小欄位規格)）。

| 等級 | 情境 | 階段 |
|---|---|---|
| `none` | 不相關任務、provider fallback | Phase 1 |
| `task` | 同一張卡被打回後重做：resume 該卡的 session，只補上打回摘要 | Phase 1 |
| `lane` | 同一工作線（卡片的 `lane_id`，由 orchestrator 指定）的連續任務 | 依量測開啟 |

- 能 resume 的條件（三者皆成立）：session 表的 key 命中、距上次使用 < `max_idle_seconds`、session lease 未被佔用。否則開新 session（有交接摘要就從摘要開始）。
- 超過快取 TTL 的 resume 會全價重讀整段歷史，可能比新 session 更貴，所以 `max_idle_seconds` 不可省略。
- 不論是否重用，Runner 組 prompt 時一律採「固定前綴（soul.md → skills → 架構地圖）＋ 變動後綴（任務卡 → 上下文 → 打回摘要）」，讓新 session 也能命中前綴快取。

## Session 表

位於 runtime 目錄的 `<runtime_root>/state.db`（見 [repo-structure.md](repo-structure.md)），是 Runner 私有的快取，不屬於看板。

- 任務卡**不記錄** session id；卡片只帶 `lane_id`（業務語意，可省略）。session id 綁定 provider、會失效，只有 Runner 需要知道。
- Key：`role_id`、`role_version`、`provider`、`model`、`lane_id`，五者相同才可重用。task 級重用以 `task:<card_id>` 當作 `lane_id`。
- 其他欄位：`session_id`、`last_cwd`、`last_used_at`、`usage_cumulative`、`compactions`、`lease_holder`、`lease_expires_at`。
- `role_version` 或 `model` 改變，舊 session 即失效（舊 session 帶的是舊版 soul 或舊模型的上下文）。

## Lease 與併發

- 同一個 lane 同時只允許一個 run；同職位的多個實例平行處理不同的 lane，各自持有自己的 session。
- **session lease 必須由 Runner 強制執行**：claude 允許兩個 run 同時 resume 同一個 session，兩邊都回報成功，但歷史會分岔，其中一支的內容靜默遺失。codex 會拒絕第二個寫入者（`already has an active writer`，exit 1）；Runner 應視為「忙碌」，卡片回到 `queued`，不計入打回次數。

## 自動壓縮與輪替

- `auto_compact_tokens` 由 Runner 轉成 CLI 參數：
  - codex：`-c model_auto_compact_token_limit=<N>`（`codex exec` 中下 `/compact` 無效）。
  - claude：使用 Claude Code 內建的自動壓縮；門檻能否調整待驗證。
  - agy：不重用 session，一律新 session ＋ 交接摘要。
- 壓縮次數達到 `rotate_after_compactions` 時輪替：Runner 要求當前 session 寫一份**交接摘要 artifact** 回看板（進度、決策、相關檔案與符號），之後的工作從摘要開新 session。
- provider fallback 時同樣以「交接摘要 ＋ 新 session」接手；session 無法跨 provider 搬移。

## Fork（拆 lane 時使用，依量測開啟）

- lane 拆成子 lane 時，可從母 lane 的 session fork（codex `exec fork`、claude `--resume <id> --fork-session`），子 lane 直接繼承母 lane 對模組的理解。可同時 fork，彼此隔離，母 session 不受影響。
- claude fork 幾乎完全命中母 session 的快取；codex fork 的第一次呼叫會全價重讀母 session 的歷史。母 session 很長時，codex 改用「交接摘要 ＋ 新 session」可能更划算。

## CLI 呼叫約束（實測得出）

- codex resume 一律 `codex exec -C <本次 worktree> resume <id>`；不加 `-C` 會在建立 session 時的舊目錄執行，寫錯 worktree。fork 不加 `-C` 雖然正確，仍統一加上。
- 所有 CLI 呼叫一律 `stdin < /dev/null`；codex 會等待 stdin 關閉而卡住。
- claude 使用 `--allowedTools` 時，prompt 要放在 `--` 之後，否則會被當成工具清單。
- codex usage 是 thread 累計值，Runner 以前後差值計量；fork 出來的子 thread 從母 thread 當下的累計值起算，基準要設成母 session 的值。
