# 目錄結構

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

分成三塊：**org repo** 放有版控的程式與預設定義，**本機設定（`settings.db`）** 放這台機器或容器透過 UI／API 調整的設定，**runtime 目錄**放執行期狀態。三者分開，是為了：

- 搬卡、寫 session 表、調整 UI 設定、登記本機專案或核准職位都不會在 git 裡產生變動，更新程式時不會衝突。
- 刪除或切換 runtime 不會遺失已登記的專案清單、並發上限或職位路由覆寫。
- 職位執行時的 cwd 不在 org repo 內，不會讀到或改到職位定義與 repo 的 `AGENTS.md`（見 [runner.md](runner.md)）。

## Org repo（本 repo，有版控）

```text
.
├── AGENTS.md                    # 給在本 repo 工作的 agent：只放共用規則，並依任務指向下列其一；職位執行時不會讀到
├── .agents/skills/              # 給在本 repo 工作的 agent（不是給職位），放在跨供應商的標準 skill 目錄；執行與開發分開，避免交叉汙染
│   ├── run-agent-org/SKILL.md   # 搭建、啟動、排除啟動問題；不改 repo
│   ├── operate-agent-org/SKILL.md  # 透過 API 交辦工作、查進度
│   └── develop-agent-org/SKILL.md  # 開發規則：提案、文件結構、測試、Git
├── src/agent_org/               # 程式
├── tests/                       # 測試
├── scripts/                     # 展示用的假資料與假對話
├── k8s/、Dockerfile、docker-compose*.yml  # 容器與叢集部署
├── doc/                         # 規格文件：doc/<名稱>/<名稱>.md（精簡主檔）+ 細節檔
│   ├── agent-org-bootstrap/     # 架構與啟動規格
│   ├── setup/                   # 安裝與排除問題
│   ├── e2e-audit/               # 端到端檢查的情境與結果
│   └── phase1-plan/、phase2-plan/  # 各階段實作計畫（checklist）
├── proposal/                    # 修訂提案：proposal/<編號-名稱>/<名稱>.md + 相關資料（實驗腳本等）
├── schemas/                     # 組織層級的契約（不屬於任何職位）
│   ├── role.schema.json         # 職位包格式
│   └── task.schema.json         # 卡片格式；卡片狀態在 runtime 目錄
├── org-skills/                  # 集中版控的共用 skills（由 role.yaml 的 skills 清單引用，見 roles.md）
│   ├── role-design/
│   │   └── SKILL.md             # 職位設計原則（Phase 1 由人使用；之後供 role-architect 使用）
│   ├── git-workflow/
│   │   └── SKILL.md
│   └── verification-gate/
│       └── SKILL.md
├── roles/                       # 程式附的職位定義（職務說明書，不是工作目錄）
│   ├── registry.yaml            # 舊的職位總表，已不使用；內容不可更動，否則改過它的舊安裝無法 git pull
│   └── orchestrator/            # 種子職位：調度 AI（唯一對人窗口）
│       ├── role.yaml
│       ├── soul.md
│       └── skills/              # （可選）只屬於這個職位的 skill
└── runner/                      # 看板派工器（事件觸發 + Cron 兜底）與對人入口
    ├── config.yaml              # 預設並發上限、timeout、額度門檻、預設 runtime 目錄路徑
    ├── projects.yaml            # 預設專案清單範本（UI／API 登記的專案存於 settings.db）
    ├── providers.yaml           # 模型目錄（政策）：允許的模型、等級對應（見 providers.md）
    ├── roles/                   # 你新增或修改的職位（執行時建立，不進版控，見 roles.md）
    └── adapters/                # 供應商差異只放這裡（見 cli-adapters.md）
        ├── <cli>.yaml           # 能力 manifest：指令、解析方式、驗證版本
        └── tests/               # 契約測試
```

## 本機設定資料庫（`settings.db`，不進版控）

存放跨 runtime 共用的本機動態設定（SQLite WAL，首次寫入時建立）：

- `settings`：目前啟用的 `runtime_root`、並發上限（`max_concurrency`）。
- `projects`：透過 UI、外部 agent API 或 orchestrator 登記的本機專案（讀取時與 `projects.yaml` 合併）。
- `role_routing`：透過 UI 調整的職位路由與模型覆寫（讀取時疊加於 `roles/*/role.yaml` 之上，不改寫版控檔）。
- `library`、`library_versions`、`library_grants`：員工自製的技能與工具、各版本內容，以及人對額外權限的決定（見 [roles.md](roles.md)）。

位置規則：

- 設定環境變數 `ORG_DATA_DIR`（例如 Docker 掛載 `/data`）時，位於 `<ORG_DATA_DIR>/settings.db`，預設 runtime 為 `<ORG_DATA_DIR>/runtime`（此時即使沒有 `config.yaml` 也可啟動），你新增或修改的職位位於 `<ORG_DATA_DIR>/roles`，重建容器不會遺失。
- 未設定 `ORG_DATA_DIR` 時，位於 `--config` 同目錄的 `settings.db` 與 `roles/`（預設在 `runner/`，已由 `.gitignore` 忽略）。
- 職位的兩個來源怎麼合併、更新時以誰為準，見 [roles.md](roles.md#職位檔案放在哪裡)。

## Runtime 目錄（repo 外，路徑由 `settings.db`、`ORG_DATA_DIR` 或 `runner/config.yaml` 決定，不進版控）

```text
<runtime_root>/
├── board.db                     # 看板：卡片、狀態轉換、run log（SQLite；只能透過看板 MCP 寫入）
├── state.db                     # session 表、profile 表、provider_status、adapter_status（Runner 私有；可整個刪除）
├── profiles/<provider>/<profile>/  # 非預設 profile 的 CLI 設定目錄（憑證由 CLI 自己管理）
├── index/knowledge.db           # 知識檢索索引（衍生資料；可整個刪除重建）
├── runs/<run_id>/               # 每次執行的工作目錄（職位的 cwd）與 run log
├── artifacts/                   # 職位產出與交接摘要
├── attachments/                 # 人在對話與工作中附上的檔案
└── worktrees/                   # 目標 repo 的 worktree（寫入類任務）
```

另有 `audit.jsonl` 和各種鎖用的小目錄（`locks/`、`chat/`、`merge/`、`projects/`、`role-admin/`）。使用中的鎖檔 `.<runtime 名稱>.lock` 放在 runtime 旁邊，因此上層目錄要能寫入；刪除 runtime 後它會留下，可以重複使用。

刪除 runtime 時只接受上列項目，有其他內容就拒絕；在 runtime 裡新增檔案或目錄時，要一併加進 `runtime_admin.py` 的清單。worktree 先由程式刪檔案，再用 `git worktree remove --force --force` 移除登記，因為 Git for Windows 會連 junction 指向的內容一起刪掉。

## 文件慣例

- `doc/<名稱>/<名稱>.md` 是主檔，只放概要、原則與索引；細節放在同資料夾的其他檔案，由主檔連結。
- `proposal/<編號-名稱>/<名稱>.md` 是修訂提案；實驗腳本與數據放在同一個資料夾。提案採納後，把結論寫回 `doc/`，並在提案開頭標註採納狀態。
- repo 內不放特定 CLI 專用的設定檔（例如只有某一家 CLI 會讀的說明檔）；需要時由 Runner adapter 在 runtime 目錄產生。
- **CLI 會變**：CLI 的具體指令、參數與輸出格式只寫在 [cli-adapters.md](cli-adapters.md) 的對照表與 adapter manifest，並標註實測版本、日期與來源（實測或 help）；其他文件只寫能力。提案的實驗紀錄同樣要附版本與日期。
