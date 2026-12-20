# 修訂提案 01：職位精簡、Session 管理與 Codebase 上下文成本

- 狀態：部分採納。§3 固定前綴、§4 Session 管理（重用、session 表、lease、自動壓縮、fork、CLI 約束）與 §7 量測欄位已於 2026-12-20 併入 `doc/agent-org-bootstrap/`（主檔核心原則與 Phase 1、`roles.md`、`board.md`、`runner.md`、`session.md`）；§2 職位（Phase 1 只有 orchestrator、schema 移到 `schemas/`）已於 2026-12-20 採納，並改為「職位設計原則寫成 `role-design` skill」；§6 看板的 `retry_count` 取代 `changes_requested` 亦已採納；其餘項目（§5 codebase 上下文，以及 §4.5 中的路徑鎖與 merge queue）仍待審；其中卡片的 `scope.paths` 與 `context` 欄位已隨提案 03 寫入 `board.md`，session key 的 `home_slot` 已由提案 02 的 `profile` 取代。 2026-12-20 更新：§4.5 路徑鎖與 merge queue 已採納（自動合併到目標 repo 預設分支，見 `doc/phase2-plan/phase2-plan.md` E1）；§5 只採納「探索／修改階段量測」，其餘（程式碼索引、上下文包快取、便宜模型探索）暫緩，等有實際執行數據再評估。
- 日期：2026-12-20
- 修訂對象：`doc/agent-org-bootstrap/`（提案撰寫時為單一檔案 `doc/AGENT_ORG_BOOTSTRAP.md`，下文的 §編號指該舊檔；現已拆為主檔與細節檔）
- 路徑慣例：除上一行外，本提案提到的路徑皆相對於本提案資料夾（例如 `experiments/session-resume/`）

---

## 0. 背景與動機

討論中浮現三個問題：

1. **是否過度分工**：`role-architect` 與 `orchestrator` 職責有重疊（兩者都比對 registry 判斷能否複用）。
2. **Session 成本**：每次無狀態啟動都重新付出完整上下文成本；但 §1.3 又要求不依賴隱含會話狀態，兩者衝突。
3. **Codebase 上下文成本**：寫軟體的職位每次都要重新探索 codebase，這通常是最大宗 token 開銷。

## 1. 總原則（新增至 §1）

1. **能用確定性工具就不用 LLM**：索引、派工、租約回收、驗證交給腳本。
2. **Session 是快取，不是狀態**：任何任務都必須能只靠「卡片 + artifact」重建；session 遺失只影響成本，不影響正確性。此原則讓 session reuse 與 §1.3 無狀態啟動相容。
3. **先量測再優化**：Phase 1 只做低風險機制與量測，進階機制依數據在 Phase 2 開啟。

## 2. 職位：不合併，但降級 role-architect

### 2.1 不合併的理由

判斷是否該拆職位的標準：權限不同、需要獨立驗證、上下文差異大、節奏/模型不同——至少符合一項才拆。`role-architect` 符合前兩項：

- **權限**：合併後對人窗口取得 `roles/` 寫入權，包含改寫自己的 `soul.md` / `role.yaml`。
- **利益衝突**：自己開缺自己派工，違反 §1.2 防職位爆炸。

### 2.2 調整

| 項目 | 原設計 | 提案 |
|---|---|---|
| 種子職位 | orchestrator + role-architect | **僅 orchestrator**；role-architect 移至 Phase 2 |
| Phase 1 職位設計 | role-architect 產出職位包 | orchestrator 開 `role_request` 卡，**人類**撰寫職位包並以 schema 驗證 |
| Schema 位置 | `roles/role-architect/schemas/role.schema.json` | **`schemas/role.schema.json`**（與 `task.schema.json` 同層，屬組織契約） |
| 複用判斷 | 兩者皆比對 registry | orchestrator 只做 `capabilities` 標籤比對，`role_request` 須寫明缺口；architect（或人類）做深度判斷，結論為「新建 / 擴充既有職位加 Skill / 駁回改派」三者之一 |
| 權限 | 未明訂 | orchestrator `tools.deny` 加入寫 `roles/**`；`registry.yaml` 的 `status` 僅人類可改 |

手寫 3～5 個職位包、模式穩定後，再將經驗寫成 role-architect 的 soul 並自動化。

## 3. Prompt 結構：固定前綴（無狀態也吃快取）

Runner 組裝 prompt 時一律採用以下順序：

```text
[固定前綴，順序不變]  soul.md → skills → repo 架構地圖（AGENTS.md，數 KB 以內）
[變動後綴]            任務卡 → 上下文包 → 打回摘要（若有）
```

快取 TTL 內的同職位呼叫即可命中前綴快取，不需要保存任何 session 狀態。架構地圖的維護納入 `verification-gate`：改動模組邊界時須同步更新地圖。

## 4. Session 管理

### 4.1 Reuse 等級

| 等級 | 情境 | Phase |
|---|---|---|
| `none` | 不相關任務、provider fallback | 1 |
| `task` | **同一張卡被打回後重做**：resume 該卡的 session，只補打回摘要 | **1** |
| `lane` | 同一工作線（epic/模組）的連續任務，且距上次 < TTL、token < 門檻、無人佔用 | 2（依數據開啟） |

注意：超過快取 TTL 的 resume 會以全價重讀整段歷史，可能比新 session 更貴，因此 resume 必須有 `max_idle_seconds` 條件。

### 4.2 Session 表（Runner 私有快取）

Session id 是**執行期快取指標**，不是任務契約：它綁定 provider、會失效、只有 Runner 需要知道。因此**不寫在任務卡上**，由 Runner 維護一張 session 表（例如 SQLite `runner/state.db`）。

**邊界：看板是 SSOT，session 表是 Runner 的快取。** 刪掉整張 session 表，系統仍能正確運作，只是比較耗 token。

| 欄位 | 用途 |
|---|---|
| `role_id`, `role_version`, `provider`, `model`, `lane_id` | **複合 key**：五者都相同才可以 reuse |
| `session_id` | provider 的 thread / session id |
| `last_cwd`, `last_used_at` | 判斷快取是否仍有效；codex resume 時須以 `-C` 切到本次的 worktree |
| `usage_cumulative` | codex usage 為 thread 累計值，用來計算單次呼叫的差值 |
| `compactions` | 達到 `rotate_after_compactions` 即輪替 |
| `lease_holder`, `lease_expires_at` | session lease：同時只允許一個 run 持有 |
| `home_slot` | 建立 session 時使用的 CLI 設定目錄（見 §4.5）；resume 必須回到同一個目錄 |

- **task 級 reuse 共用同一張表**：以卡片 id 作為 `lane_id`（例如 `task:<card_id>`），卡片不需要任何 session 欄位。
- **`role_version` 或 `model` 改變，舊 session 即失效**：舊 session 帶的是舊版 soul / 舊模型的上下文，不可沿用。
- **session lease 是必要的，不是保險**（附錄 A.4）：claude 允許兩個 run 同時 resume 同一個 session，兩邊都回報成功，但歷史會分岔，之後的 resume 只接續最後寫入的那一支，另一支的內容**靜默遺失**。codex 則會拒絕第二個寫入者（`thread/resume failed: ... already has an active writer`，code -32600，exit 1）；Runner 應把這個錯誤視為「lease 被佔用」，卡片回到 queued，不計入 `retry_count`。
- **判斷能否 resume**：key 命中、`now - last_used_at < max_idle_seconds`、lease 沒被佔用，三者都成立才 resume；否則開新 session（有交接摘要就從摘要開始）。
- run log 記錄每次執行實際使用的 `session_id`，作為追溯用的**紀錄**，不是狀態。

### 4.3 規則

- Session lease 被佔用時，開新 session 或留在 queued。
- **輪替**時寫交接摘要 artifact 回看板（含進度與上下文包），新 session 從摘要開始。
- **Compact 門檻**由 Runner 轉成 CLI 參數：codex 使用 `-c model_auto_compact_token_limit=N`（exec 模式下 `/compact` 無效）；claude 依實驗結果決定；agy 無 session reuse，一律從摘要開始。
- Session **不可跨 provider 搬移**；fallback 一律新 session + 摘要。
- **Session 可跨 worktree resume**（附錄 A）：lane 不必綁定固定 worktree 路徑。但 codex 一律要以 `codex exec -C <worktree> resume <id>` 呼叫，否則會在建立 session 時的舊目錄執行、寫錯 worktree。
- Runner 呼叫 CLI 一律 `stdin < /dev/null`（codex 會等待 stdin 關閉而卡住）。

### 4.4 role.yaml 新增欄位

```yaml
max_concurrency: 3               # 同職位最多同時幾個實例（另受 provider 併發上限約束）
session:
  reuse: task                    # none | task | lane
  max_idle_seconds: 3000         # 超過視為快取已冷，不 resume
  auto_compact_tokens: 150000
  rotate_after_compactions: 2
```

### 4.5 同職位多實例併發

一個職位可以同時有多個 agent 實例在工作。**併發的單位是 lane，不是職位**：

- **lane 內序列、lane 間平行。** 同一個 lane 的卡彼此相關，通常會碰同一批檔案，平行執行只會製造合併衝突。所以每個 lane 同時最多一個 run；同一職位的多個實例分別處理不同的 lane，各自持有自己的 session。
- 因此 session 表**不需要 session pool**：key 中含 `lane_id`，平行的實例自然落在不同的 key 上。真的需要在一條 lane 內平行時，由 orchestrator 把 lane 拆成子 lane（例如 `epic-auth/api`、`epic-auth/ui`）。
- 沒有 `lane_id` 的卡視為各自獨立，可以任意平行（每張卡只做 task 級 reuse）。

**併發上限有三層**，Runner 派工時同時檢查，任一層超限就留在 queued：

| 層級 | 上限 | 來源 |
|---|---|---|
| provider | 依帳號額度與 rate limit | `runner/config.yaml` |
| 職位 | `max_concurrency` | `role.yaml` |
| lane | 固定為 1 | 規則 |

**路徑鎖（避免平行實例改到同一批檔案）**

- 卡片宣告的 `scope.paths` 作為路徑鎖。兩張卡的 `scope.paths` 有交集時不可同時執行，後到的卡留在 queued。
- 這是確定性的檢查，不需要 LLM。沒宣告 `scope.paths` 的寫入類卡片視為鎖定整個 repo（迫使 orchestrator 填寫範圍）。
- 加鎖順序固定為：**卡片 lease → 路徑鎖 → session lease**，任一步失敗就依相反順序釋放，避免死結。

**CLI 設定目錄與 session 的衝突**

- 原文件 §6 為了避免平行執行互相覆寫 token 或鎖檔，要求每個 provider 使用獨立的設定目錄。但 session 存放在設定目錄裡（codex 的 `CODEX_HOME`、claude 的設定目錄）：**如果每個平行實例各用一個設定目錄，session 就只能在同一個目錄下 resume。**
- 做法：每個 provider **共用一個**設定目錄。附錄 A.4 實測 3 個實例平行建立與 resume，沒有衝突也沒有串線，所以 Phase 1 不需要分 slot。
- 只有在更高併發或 token 刷新時出現衝突，才改為固定數量的 slot（`home_slot` 0..N-1），並在 session 表記錄 `home_slot`，resume 時取回同一個 slot。
- 原文件 §6 的「憑證隔離」應理解為**不同 provider 之間**隔離，而不是同一 provider 的每個實例各一個目錄。

**合併**

- 平行實例各在自己的 worktree 和分支上產出，通過 verification-gate 後，由 Runner 依序合併（merge queue），**不由 agent 自行合併**。
- 合併時 rebase 發生衝突，就打回該卡（`retry_count += 1`），附上衝突摘要。
- 程式碼索引在每次合併後增量更新，同樣由 merge queue 依序觸發。

**平行帶來的快取好處**：同職位的平行實例共用固定前綴（§3），任一實例的呼叫都會讓其他實例命中前綴快取。

**Phase 2 選項：fork 溫熱的 session**

- codex（`codex exec fork`）和 claude（`--fork-session`）都能從既有 session 分支出新 session。lane 拆成子 lane 時，可以先從母 lane 的 session fork，讓子 lane 從已經熟悉模組的上下文開始，而不是從零探索。
- fork 出來的 session 歸屬子 lane，不回寫母 lane。
- 實測（附錄 A.5）：兩家都能同時 fork、繼承上下文、彼此隔離、不污染母 session。claude fork 幾乎完全命中母 session 的快取；codex fork 的第一次呼叫要全價重讀母 session 的歷史。所以母 session 很長時，codex 改用「交接摘要 + 新 session」可能更划算。
- codex 子 thread 的 usage 累計值接續母 thread，session 表要以母 session 的累計值作為子 session 的計量基準。

## 5. Codebase 上下文成本

CLI agent 不會一次吃進整個 codebase；成本在於每次執行都重新**探索**（grep、開檔、讀檔）。對策依 ROI 排序：

1. **確定性程式碼索引（Phase 1）**：Runner 在 merge / SHA 變動後以腳本增量更新（knowledge graph、ctags 或 LSP），所有職位與 session 共用；agent 以查詢代替讀檔。不消耗 LLM token。
2. **卡片附上下文包（Phase 1）**：orchestrator 開卡時填 `context.files / symbols / tests`，把 `context_budget.max_input_files` 從「上限」變成「清單」。
3. **上下文包快取（Phase 2）**：以 `(模組路徑, commit SHA)` 為 key 存成 artifact，路徑未變動即沿用。比 session reuse 可靠（不受 TTL 與 compact 影響）。
4. **便宜模型探索（Phase 2）**：orchestrator 無法判斷改哪裡時，以便宜模型跑一次「探索 skill」產出上下文包，貴模型只負責修改。以 skill 實作，**不新增 explorer 職位**。
5. **依模組邊界切卡**：卡片宣告 `scope.paths`，縮小探索範圍並提高上下文包快取命中率。

## 6. 看板與卡片

- 以 `retry_count` 欄位取代 `changes_requested` 狀態目錄（打回 = 回到 `queued` 且 `retry_count += 1`，超過上限轉 `blocked`）。狀態精簡為 `queued / claimed / in_review / blocked / done`。
- `task.schema.json` 新增欄位：

```yaml
lane_id: "epic-auth"        # 業務語意：所屬工作線，由 orchestrator 決定；可省略（= 不參與 lane reuse）
scope:
  paths: ["src/auth/**"]
context:
  files: []
  symbols: []
  tests: []
retry_count: 0
```

- **卡片不放 session 欄位**（`session_id`、provider、最後使用時間等）。這些屬於 Runner 的執行期快取，見 §4.2。卡片只描述「要做什麼、驗收標準、產出在哪」，任何職位、任何 provider 讀到都是同一個意思。

## 7. 量測（run log 新增欄位，§5 記錄與追溯）

- `session_id`、`resumed`（bool）
- input tokens 拆分 `cached / uncached`；output tokens
- 階段拆分：**探索**（第一次 edit 之前）vs **修改與驗證**
- codex usage 為 thread 累計值，記錄**差值**而非累加

## 8. Phase 2 開啟條件

| 數據顯示 | 開啟 |
|---|---|
| 探索階段 token 佔比 > 50% | 上下文包快取 + 便宜模型探索 skill |
| 同 lane 任務常在 TTL 內接續 | `lane` 級 reuse + compact / 輪替規則 |
| 已手寫 3～5 個職位包且模式穩定 | 自動化 role-architect |
| 修改/驗證階段反覆打回 | 改善任務切分與驗收標準（非 session 問題） |

## 9. 對原文件的修訂清單

- §1.3：補充「session 是快取不是狀態」。
- §2：移除 `roles/role-architect/`（Phase 1），新增 `schemas/`；`board/tasks/` 移除 `changes_requested/`。
- §3：改為單一種子；新增 Phase 1 人類兼任 architect 流程與權限邊界。
- §4：`role.yaml` 新增 `session` 區塊。
- §2 / §6：`runner/` 新增 session 表（`runner/state.db`），屬 Runner 私有快取，不屬於看板。
- §6：併發守門擴充為 provider / 職位 / lane 三層，新增路徑鎖與 merge queue；「憑證隔離」改為預設每個 provider 共用一個設定目錄，必要時才改用 slot。
- §5：打回機制改用 `retry_count`；run log 新增量測欄位。
- §7：Phase 1 清單同步調整；新增程式碼索引與 prompt 固定前綴。

---

## 附錄 A：Session resume 跨 cwd 實驗

- 日期：2026-12-20；環境：Windows 11、codex-cli 0.179.0、Claude Code 2.1.353（`--model haiku`）
- 腳本：`experiments/session-resume/run.sh`（記憶與 token）、`write_test.sh`（實際寫檔位置）、`summarize.py`
- 配置：A = 主 repo，B = 同 repo 的 git worktree，C = 不相干目錄。在 A 建立 session 並要求記住暗號，再到 B、C、A 依序 resume。

### A.1 結果

| 項目 | codex `exec resume` | claude `-p --resume` |
|---|---|---|
| 在 B / C 找得到 session | ✅ | ✅（未受專案目錄限制） |
| 記得先前內容 | ✅ | ✅ |
| 模型認知的 cwd | ❌ 仍為建立時的 A（環境描述沒有更新） | ✅ 更新為目前 cwd |
| **實際執行/寫檔位置**（在 B resume） | ❌ **寫入 A**（錯誤的 worktree） | ✅ 寫入 B |
| 修正方式 | `codex exec -C <B> resume <id>` → 寫入 B ✅ | 不需修正 |
| 快取（連續呼叫，TTL 內） | 每次 resume 的 input 約 11.8k，其中只有約 60 token 未命中快取 | cache_read 約 31k，cache_creation 約 0.4～0.6k（換 cwd 只讓末段重寫） |
| usage 計量 | **thread 累計值**（11.7k→23.5k→35.4k→47.4k），須取差值 | 單次呼叫值 |

### A.2 結論

1. **lane 級 reuse 在技術上可行**，不需要讓 lane 固定使用同一個 worktree；每張卡仍可擁有獨立的 worktree。
2. **codex 是安全風險點**：resume 時沒加 `-C` 就會靜默寫入舊目錄，破壞 §6 的 workspace 隔離。Runner 必須強制加上 `-C`，並建議在 verification-gate 檢查「改動只出現在本卡的 worktree」。
3. 換 cwd 對快取的影響很小，主要成本取決於距上次呼叫的時間，與 §4.1 的 `max_idle_seconds` 條件一致。
4. 其他踩雷：codex 未關閉 stdin 會卡住；claude 的 `--allowedTools` 會吃掉後續的位置參數，prompt 要放在 `--` 之後。

### A.3 尚未驗證

- 超過快取 TTL 後 resume 的實際成本（需要隔 5 分鐘 / 1 小時再測）。
- 長 session（接近 compact 門檻）resume 後的行為，以及 compact 後「記憶」保留的程度。
- agy 的 session 行為。
- 更高併發（> 3）、長時間執行，以及執行期間遇到 OAuth token 刷新時，共用設定目錄是否仍然安全。
- ~~`codex exec fork` 與 claude `--fork-session` 的行為與快取命中情形~~ → 已驗證，見附錄 A.5。
- codex fork 首輪未命中快取的原因（快取路由或其他因素），以及母 session 多長時 fork 不再划算的損益平衡點。
- 各 CLI 關閉自動載入專案說明檔的方式（codex 可能是 `project_doc_max_bytes`，未實測）。職位 cwd 在 runtime 目錄時用不到，作為保險。
- 各 CLI 在**互動模式**下接受指示的方式：自動讀取的說明檔名、系統提示參數、第一則訊息（見 `doc/agent-org-bootstrap/runner.md` 對人入口）。
- compact 之後，CLI 是否會重新讀取它自動載入的說明檔（決定對人入口預設交付方式是否成立）。

## 附錄 A.4：同 provider 平行執行、共用設定目錄

- 日期：2026-12-20；版本同 A；腳本：`experiments/session-resume/parallel_test.sh`、`parallel_summarize.py`
- 配置：codex 與 claude 各 3 個實例（共 6 個行程同時執行），全部使用預設設定目錄，各自在獨立的工作目錄執行。

| 回合 | 內容 | codex | claude |
|---|---|---|---|
| R1 | 平行建立 3 個 session，各記一個不同的暗號 | ✅ 3/3 成功 | ✅ 3/3 成功 |
| R2 | 平行 resume 這 3 個 session | ✅ 各自答對自己的暗號，無串線 | ✅ 同左 |
| R3 | 兩個 run **同時 resume 同一個 session**，各要求記住 ALPHA / BRAVO | 第二個被拒：`already has an active writer`（exit 1） | **兩個都成功**（exit 0） |
| R3 驗證 | 再 resume 一次，列出所有暗號 | `WORD-codex-1, ALPHA`（歷史完整） | `WORD-claude-1, BRAVO`（**ALPHA 遺失**） |

claude 的 session 紀錄檔顯示，ALPHA 和 BRAVO 兩則訊息掛在同一個父節點下，形成分支；resume 時只接續最後寫入的那一支，另一支成為孤兒，且沒有任何錯誤或警告。

**結論**

1. 同 provider 的多個實例**可以共用一個設定目錄**，Phase 1 不需要 `home_slot`。
2. **session lease 必須由 Runner 強制執行**：claude 沒有內建保護，會靜默遺失上下文；codex 有內建的寫入者鎖，但 Runner 要辨識這個錯誤並當成「忙碌」處理，不能當成任務失敗。

## 附錄 A.5：Fork session

- 日期：2026-12-20；版本同 A；腳本：`experiments/session-resume/fork_test.sh`（彙整沿用 `parallel_summarize.py`）
- 配置：在 P 目錄建立母 session，讀入約 300 行的「模組說明」（約 8k token），並記住 WORD-PARENT。接著**同時** fork 兩個子 session 到 A、B 目錄，各記 ALPHA / BRAVO，執行 `pwd` 並寫 marker 檔。最後分別 resume 子 A、子 B、母 session，請它們列出暗號，並回答一個只出現在說明文件裡的事實（module_137 → t_55）。
- codex 子 A 用 `codex exec -C <A> fork`，子 B 只 `cd B`、不加 `-C`。claude 用 `--resume <id> --fork-session`。

### A.5.1 結果

| 項目 | codex `exec fork` | claude `--resume --fork-session` |
|---|---|---|
| 同時 fork 同一個母 session | ✅ 兩個都成功（沒有觸發 active writer 鎖） | ✅ |
| 子 session 繼承母 session 的上下文 | ✅ 兩個都答對 t_55 | ✅ |
| 子 session 彼此隔離 | ✅ A 只記得 ALPHA、B 只記得 BRAVO | ✅ |
| 母 session 不受影響 | ✅ 只記得 WORD-PARENT | ✅ |
| 寫檔位置 | ✅ 寫在本次目錄；**不加 `-C` 也正確**（與 resume 不同） | ✅ |
| fork 第一次呼叫命中母 session 的快取 | ❌ 只命中通用系統前綴（約 9.7k），母 session 的歷史（約 8k）全價重讀 | ✅ cache_write 僅約 3k，其餘皆讀快取 |
| fork 之後在子 session 內 resume | ✅ 約 18k input 中只有 75 未命中 | ✅ cache_write 約 0.1k |
| usage 計量 | **子 thread 的累計值接續母 thread**（從 17,470 起算），不是從 0 開始 | 單次呼叫值 |

### A.5.2 結論

1. **fork 適合「拆 lane」**：子 lane 直接帶著母 lane 對模組的理解開始，不必重新探索；可同時 fork，彼此隔離，母 session 不受污染。
2. **快取效益兩家不同**：claude fork 幾乎不必重付母 session 的歷史；codex fork 第一次呼叫會全價重讀母 session 的歷史（推測是新 thread 換了快取路由），之後才回到高命中率。因此 codex 的 fork 省下的是**探索的回合數**，不是第一次呼叫的 token。母 session 歷史越長，codex fork 的首輪成本越高，此時改用「交接摘要 + 新 session」可能更划算。
3. **Runner 計量**：codex fork 出來的子 thread，累計值從 fork 當下母 thread 的累計值起算。session 表建立子 session 時，`usage_cumulative` 的基準要設成母 session 的值，否則第一次的差值會多算。
4. Runner 仍一律加上 `-C`，讓 resume 與 fork 的呼叫方式一致。
