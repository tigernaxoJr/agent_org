# Repo 目錄結構

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

```text
.
├── doc/                         # 規格文件：doc/<名稱>/<名稱>.md（精簡主檔）+ 細節檔
│   └── agent-org-bootstrap/
├── proposal/                    # 修訂提案：proposal/<編號-名稱>/<名稱>.md + 相關資料（實驗腳本等）
├── org-skills/                  # 集中版控的共用 Skills（供職位透過 symlink 引用）
│   ├── git-workflow/
│   │   └── SKILL.md
│   └── verification-gate/
│       └── SKILL.md
├── roles/                       # 各 AI 職位獨立版控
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
├── board/                       # 看板任務契約與狀態（MVP 階段可先用檔案/SQLite）
│   ├── schema/
│   │   └── task.schema.json
│   └── tasks/
│       ├── queued/
│       ├── claimed/
│       ├── in_review/
│       ├── changes_requested/
│       ├── blocked/
│       └── done/
└── runner/                      # 看板派工器（事件觸發 + Cron 兜底）
    ├── config.yaml              # CLI provider 映射、並發上限、timeout、profile 路徑
    ├── state.db                 # session 表（Runner 私有快取，不屬於看板；可整個刪除）
    └── README.md
```

## 文件慣例

- `doc/<名稱>/<名稱>.md` 是主檔，只放概要、原則與索引；細節放在同資料夾的其他檔案，由主檔連結。
- `proposal/<編號-名稱>/<名稱>.md` 是修訂提案；實驗腳本與數據放在同一個資料夾。提案採納後，把結論寫回 `doc/`，並在提案開頭標註採納狀態。
