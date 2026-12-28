# 職位

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

## 種子職位

Phase 1 的種子職位只有 orchestrator；其他職位由人依 `role-design` skill 設計後加入。

### orchestrator（調度 AI）

- **定位**：人類唯一對話窗口。負責拆解目標、查現有職位、建立看板任務卡、設定驗收標準。
- **開卡時**：檢索相關歷史與教訓寫進卡片（[retrieval.md](retrieval.md)）；只寫需要的模型等級，不指定實際模型（[providers.md](providers.md)）。
- **禁區**：不直接撰寫大量業務程式碼，不自行放行高風險變更，不得寫入 `roles/**`。
- **缺職位處理**：用 `role-design` 的四題評估缺口，需要新職位時以 `propose_role` 提出草稿。
- **缺專案處理**：人給了本機 repo 路徑時，以 `register_project` 自行登記，不請人改 `projects.yaml`。
- **沒有 MCP 時**：開卡、職位草稿、專案登記都改寫成 outbox 檔案（`card`、`role`、`project`），Runner 在回覆後依「專案 → 職位 → 卡片」的順序套用，並把結果附在回覆下方。系統能做的事不轉交給人；唯一的人工步驟是核准草稿，對話頁可直接核准。

## 職位設計

- **Phase 1 由人設計**：你搭配開發用的 agent，依 `org-skills/role-design/SKILL.md` 的原則產生職位包（`role.yaml`、`soul.md`）。
- **Phase 2 提案**：只有 orchestrator 可以呼叫 `propose_role`。工具先做與 `org validate` 相同的校驗，通過後才寫入職位包。重新提出同一草稿會遞增版本。人可在 UI 的職位頁或對話核准，核准後才可派工，系統也會請執行長在提出草稿的那件工作接著安排。執行長不為核准另開卡片。
- **規則**：
  1. 先比對現有職位，能透過新增 skill 擴充既有職位，就不新增職位。
  2. 新職位必須通過 `schemas/role.schema.json` 驗證。
  3. 初始狀態為 `draft`，經人類核准後才轉為 `active` 可被派工。

`role-design` skill 的原則摘要：

0. 寫程式不是職位：每個執行職位需要改程式時都自己改；職位依職責劃分。
1. 新增職位前先問四題，至少一題答「是」才新增：權限不同？需要獨立驗證？上下文差異大到會互相污染？節奏或模型不同？
2. 能用腳本做的事，不設職位。
3. 用輸入輸出定義職位：接哪種卡、產出什麼 artifact、怎樣才算完成。
4. 上下文要有預算：soul 要短；常駐 skill 只放每次都用得到的。
5. 權限給到最小；任何職位都不能改自己的定義。
6. 每個職位有預設模型等級與允許的 CLI；改版就升版本號。

## Skill 載入

職位不用捷徑（symlink）引用共用 skill。`role.yaml` 的 `skills:` 清單就是該職位能用的 skill 允許清單，由 Runner 分層載入：

| 層 | 內容 | 位置 | 時機 |
|---|---|---|---|
| 目錄 | 每個 skill 的名稱與一行說明（取自 `SKILL.md` 開頭的 `name`、`description`） | 固定前綴 | 每次 |
| 常駐 | 標 `preload: true` 的 skill 全文 | 固定前綴 | 每次 |
| 完整內容 | 其他 skill 的 `SKILL.md` 全文 | 對話中 | 職位呼叫 `get_skill(名稱)` 時 |
| 附屬檔案 | skill 內的範例、參考資料、腳本 | 對話中 | `SKILL.md` 提到、真的要用時 |

- `get_skill` 由看板 MCP 提供。不在該職位 `skills:` 清單，也不在工具箱可用範圍內的一律拒絕。
- 取用了哪些 skill、哪個版本，記進 run log。
- `SKILL.md` 採通用格式（開頭有 `name` 與 `description`），將來若改用 CLI 內建的 skill 功能也不必重寫。

## 員工自製的技能與工具（工具箱）

職位可以用 `propose_skill` 把重複的做法存下來。技能是文字說明。附上 `tool` 就是工具：一段只用 Python 標準函式庫的程式，由排程直接執行，不用 AI（見 [runner.md](runner.md#排程工具)），員工也可在工作途中執行。內容、版本與權限決定存在 `settings.db`，不寫進 `role.yaml`。設計理由見[提案 15](../../proposal/15-org-toolbox/org-toolbox.md)。

- **路徑決定誰能用**：`roles/<職位>`、`projects/<專案>` 或 `org`（全公司），後面可再加兩層資料夾。員工做的先放在自己的職位下，馬上可用。要擴大範圍時送出申請，由執行長用 `assign_skill` 決定。人也可以在網頁調整。
- **權限**：工具只能要求讀取本專案的任務卡，以及固定的 https 網頁。負責職位原本就能做的，自動允許；超出的部分才問人。等待或被拒絕時，繼續用權限齊全的舊版本，沒有舊版本就由 AI 處理。
- **測試**：工具至少附 3 個案例，其中一個的結果不是 `ok`。每個案例在沙盒跑兩次，輸出都要與預期完全相同才會儲存。
- **版本**：每次更新都是新版本，舊版本不修改，可在網頁還原。只有負責的職位與執行長能更新。
- **載入**：可用的項目以一行說明附在提示的變動部分。超過 12 項時，只列出與任務最相關的 8 項，其他用 `search_skills` 查詢。全文由 `get_skill` 取得。沒有 MCP 的 CLI 直接附上最相關的 3 份全文。
- **途中執行**：看得到工具的職位可用 `run_tool(id, input)` 執行，結果直接回給該職位。輸入會蓋過工具的預設值，欄位說明在 `get_skill`。讀任務卡時只讀該任務所屬的專案，對話中則要指定專案。工具仍使用負責職位的權限，因此共用前要確認結果適合給範圍內的職位看。輸出上限 2 萬字。`needs_person` 不會自動開卡，由職位自己轉告。失敗時由職位自己做，不計入自動暫停，因為原因可能是輸入錯誤。沒有 MCP 的 CLI（目前是 agy）不能途中執行。
- `get_skill`、`search_skills`、`run_tool`、`propose_skill` 每個職位都有，不用寫進 `role.yaml`，可用 `deny` 關閉。`assign_skill` 只給執行長。

## 職位檔案放在哪裡

| 位置 | 內容 | 誰會寫 |
|---|---|---|
| repo 的 `roles/<id>/` | 程式附的職位（執行長） | 只隨程式更新 |
| `settings.db` 旁邊的 `roles/<id>/`：預設 `runner/roles/`，設了 `ORG_DATA_DIR` 就是 `<ORG_DATA_DIR>/roles/` | 你新增或修改的職位，不進版控 | 提案、核准、在網頁修改 |

- 兩處合成一份名冊。有 `role.yaml` 的資料夾就是一個職位，資料夾名稱必須等於 `id`。同一個 `id` 以你的為準。
- 修改程式附的職位時，系統會先複製一份到你的資料夾，再改那一份，版本接在原版後面：`7` 改成 `7.1`、`7.2`。
- 程式之後附了新版，仍然使用你的版本。職位頁與 `org validate` 會提示有新版；在職位頁按「改用附的版本」才會換。你的檔案留在原資料夾，只有 `role.yaml` 改名為 `role.yaml.old`。
- 舊版程式留下的職位不用搬：寫進 repo `roles/` 的照樣讀得到；複製到 `<ORG_DATA_DIR>/roles/` 而沒人改過的，不會蓋過程式附的新版。

## role.yaml 最小欄位規格

```yaml
id: orchestrator
version: "0.1.0"
status: active                  # draft | active | deprecated
title: "執行長"
capabilities:
  - planning
  - delegation
  - acceptance-criteria
routing:                        # 見 providers.md
  model_tier: medium            # 預設等級：high | medium | low
  allowed_cli: [codex, claude, agy]
  preferred_cli: codex
  fallback_cli: claude
  models: {codex: {effort: high}} # 選填，按 CLI 覆寫
  timeout_seconds: 600
tools:
  allow:
    - read_repo
    - write_task_card
    - list_cards                # 看板現況（retrieval.md）
    - get_skill                 # 取 skill 全文（見上方 Skill 載入）
    - get_capacity              # 額度摘要（providers.md）
    - search_history            # 檢索工具（retrieval.md）
    - search_lessons
  deny:
    - destructive_shell
    - write_roles               # 不得寫入 roles/**
context_budget:
  max_input_files: 20
session:                        # 見 session.md
  reuse: task                   # none | task | lane
  max_idle_seconds: 3000        # 距上次使用超過此值視為快取已冷，不 resume
  auto_compact_tokens: 150000   # 自動壓縮門檻（約模型視窗的 1/3）
  rotate_after_compactions: 2   # 壓縮 N 次後輪替為新 session
skills:
  - {path: org-skills/git-workflow, preload: true}
  - {path: org-skills/verification-gate}
```

`routing.models` 以 `allowed_cli` 裡的 CLI 為鍵。每個 CLI 可設定 `model`（非空字串）或 `effort`（小寫英數與 `-`，例如 `low`、`xhigh`；可用值依 CLI 與模型而定，網頁上的選項取自 CLI 的模型清單）。覆寫優先於卡片與職位的等級對應，省略的欄位沿用等級預設。Runner 只會傳送 adapter 支援的 effort，並以選定的模型名稱比對額度群組。草稿與啟用職位都可在網頁調整路由，覆寫值存於本機 `settings.db`（不改寫 `role.yaml`），職位版本號維持原值。

`session` 區塊的語意見 [session.md](session.md)。

## 職位自訂檢查

在 `role.yaml` 的 `verify` 區塊定義自動檢查與獨立審查條件。

```yaml
verify:
  checks:
    - project: [test, lint]
    - schema: schemas/report.schema.json
    - run: scripts/check_links.py {artifact}
  rubric:
    - 每個結論都附資料來源
  review_tier: low
```

- `project` 選用 `projects.yaml` 的 `test` 或 `lint`。`schema` 以 worktree 內的 JSON Schema 檢查每個已提交的 JSON artifact。
- `run` 在 worktree 執行自訂指令，以退出碼判斷結果。`{artifact}` 會代入提交的 worktree 相對路徑，每個 artifact 各執行一次。
- `rubric` 是可逐條判斷的條件。能自動檢查的條件寫在 `checks`。獨立審查合併 `rubric` 與卡片的 `acceptance`，`review_tier` 預設為 `low`。
- 省略 `verify` 時，寫入類任務沿用專案的 `test` 與 `lint`。有 `verify` 時，Runner 只執行區塊列出的自訂檢查，並照常檢查提交及變更範圍。
