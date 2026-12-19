# 目錄結構

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

分成兩塊：**org repo** 放有版控的定義，**runtime 目錄**放執行期狀態。兩者分開，是為了：

- 搬卡、寫 session 表不會在 git 裡產生變動。
- 職位執行時的 cwd 不在 org repo 內，不會讀到或改到職位定義與 repo 的 `AGENTS.md`（見 [runner.md](runner.md)）。

## Org repo（本 repo，有版控）

```text
.
├── AGENTS.md                    # 給開發本 repo 的 agent；職位執行時不會讀到
├── doc/                         # 規格文件：doc/<名稱>/<名稱>.md（精簡主檔）+ 細節檔
│   └── agent-org-bootstrap/
├── proposal/                    # 修訂提案：proposal/<編號-名稱>/<名稱>.md + 相關資料（實驗腳本等）
├── org-skills/                  # 集中版控的共用 Skills（供職位透過 symlink 引用）
│   ├── git-workflow/
│   │   └── SKILL.md
│   └── verification-gate/
│       └── SKILL.md
├── roles/                       # 職位定義（職務說明書，不是工作目錄）
│   ├── registry.yaml            # 職位總表（名稱、能力標籤、預設 CLI/模型、版本、狀態）
│   ├── orchestrator/            # [種子職位 1] 調度 AI（唯一對人窗口）
│   │   ├── role.yaml
│   │   ├── soul.md
│   │   └── skills/              # 指向 ../../org-skills/* 的 symlinks 或專屬 skill
│   └── role-architect/          # [種子職位 2] 職位設計 AI
│       ├── role.yaml
│       ├── soul.md
│       └── schemas/
│           └── role.schema.json
├── board/
│   └── schema/
│       └── task.schema.json     # 看板只有契約在 repo；卡片狀態在 runtime 目錄
└── runner/                      # 看板派工器（事件觸發 + Cron 兜底）與對人入口
    ├── config.yaml              # 並發上限、timeout、額度門檻、runtime 目錄路徑
    ├── providers.yaml           # 模型目錄（政策）：允許的模型、等級對應（見 providers.md）
    ├── adapters/                # 供應商差異只放這裡（見 cli-adapters.md）
    │   ├── <cli>.yaml           # 能力 manifest：指令、解析方式、驗證版本
    │   └── tests/               # 契約測試
    └── README.md
```

## Runtime 目錄（repo 外，路徑由 `runner/config.yaml` 指定，不進版控）

```text
<runtime_root>/
├── board/
│   └── tasks/                   # 卡片狀態（MVP 可先用檔案或 SQLite）
│       ├── queued/
│       ├── claimed/
│       ├── in_review/
│       ├── changes_requested/
│       ├── blocked/
│       └── done/
├── state.db                     # session 表、profile 表、provider_status、adapter_status（Runner 私有；可整個刪除）
├── profiles/<provider>/<profile>/  # 非預設 profile 的 CLI 設定目錄（憑證由 CLI 自己管理）
├── index/knowledge.db           # 知識檢索索引（衍生資料；可整個刪除重建）
├── runs/<run_id>/               # 每次執行的工作目錄（職位的 cwd）與 run log
├── artifacts/                   # 職位產出與交接摘要
└── worktrees/                   # 目標 repo 的 worktree（寫入類任務）
```

## 文件慣例

- `doc/<名稱>/<名稱>.md` 是主檔，只放概要、原則與索引；細節放在同資料夾的其他檔案，由主檔連結。
- `proposal/<編號-名稱>/<名稱>.md` 是修訂提案；實驗腳本與數據放在同一個資料夾。提案採納後，把結論寫回 `doc/`，並在提案開頭標註採納狀態。
- repo 內不放特定 CLI 專用的設定檔（例如只有某一家 CLI 會讀的說明檔）；需要時由 Runner adapter 在 runtime 目錄產生。
- **CLI 會變**：CLI 的具體指令、參數與輸出格式只寫在 [cli-adapters.md](cli-adapters.md) 的對照表與 adapter manifest，並標註實測版本、日期與來源（實測或 help）；其他文件只寫能力。提案的實驗紀錄同樣要附版本與日期。
