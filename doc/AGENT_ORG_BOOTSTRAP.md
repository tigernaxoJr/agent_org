# AI 員工協作系統（Agent Org）架構與啟動規格

本文件定義一套以 **Context Engineering** 為核心的多 Agent 分工系統：透過「調度 AI + 職位設計 AI」雙種子啟動，以 **看板（Kanban）狀態機** 為唯一真實來源（SSOT），由 Runner 驅動無頭模式 CSP CLI（`codex` / `claude` / `agy`）執行任務。

---

## 1. 核心設計原則

1. **本質是 Context Engineering，不是角色扮演**
   - 每個職位只獲得完成該任務所需的最小上下文（Context Isolation）。
   - 交接一律透過結構化 **Artifact + Contract**，不直接繼承上游整段對話紀錄。
2. **先複用，後新建（防職位爆炸）**
   - `orchestrator` 派工前必須先檢索 `roles/registry.yaml`。
   - 只有在現有職位確實無法覆蓋能力與工具邊界時，才交由 `role-architect` 提案新建職位。
3. **無狀態啟動 + 工作區隔離**
   - 看板任務由外部 Runner 原子領單（Lease），為每次執行建立獨立 Git worktree 或暫存目錄。
   - 不依賴殘留終端機視窗或隱含會話狀態；所有產出與狀態必須回寫看板與檔案。
4. **Hard Gate 驗收**
   - 執行型 Agent 不得自行將任務標記為 `done`；必須通過自動化檢查（測試/Lint/Schema）或獨立審查角色驗證，超限打回則轉 `blocked` 交人類處理。

---

## 2. 建議 Repo 目錄結構

```text
.
├── docs/
│   └── AGENT_ORG_BOOTSTRAP.md   # 本文件：系統架構與啟動規格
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
    └── README.md
```

--


## 3. 兩個種子職位定義
3.1 orchestrator（調度 AI）
定位： 人類唯一對話窗口。負責拆解目標、查 roles/registry.yaml、建立看板任務卡、設定驗收標準。

禁區： 不直接撰寫大量業務程式碼，不自行放行高風險變更。

缺職位處理： 產出 role_request 卡片給 role-architect；待新職位通過 Schema 檢核與核准後再派工。

3.2 role-architect（職位設計 AI）
定位： 根據 role_request 產生標準化職位包（role.yaml、soul.md、skills/ symlinks）。

規則：

先比對 registry.yaml 是否可透過新增 Skill 擴充既有職位，避免重複造輪子。

新職位必須通過 roles/role-architect/schemas/role.schema.json 驗證。

初期狀態預設為 draft，經人類核准後才轉為 active 可被派工。

--

## 4. role.yaml 最小欄位規格

```yaml
id: orchestrator
version: "0.1.0"
status: active                  # draft | active | deprecated
title: "Task Orchestrator"
capabilities:
  - planning
  - delegation
  - acceptance-criteria
routing:
  preferred_cli: claude         # claude | codex | agy
  fallback_cli: codex
  timeout_seconds: 600
tools:
  allow:
    - read_repo
    - write_task_card
  deny:
    - destructive_shell
context_budget:
  max_input_files: 20
skills:
  - org-skills/git-workflow
  - org-skills/verification-gate
```
--

## 5. 看板任務狀態機與派工規則
狀態流轉： queued → claimed（寫入 lease_expires_at / run_id）→ in_review → done

打回機制： 驗證或審查失敗 → changes_requested（附具體錯誤摘要）；同一任務打回超過上限（預設 3 次）→ blocked（交人類介入）。

觸發模式：

主力：事件觸發（卡片進入 queued / changes_requested 時喚醒 Runner）。

兜底：排程輪詢（每 1～5 分鐘由無 LLM 腳本回收逾時租約、重試暫時性錯誤）。

記錄與追溯： 每次執行必須記錄 role_id、role_version、skill_commit_sha、使用的 cli_provider、exit code 與產出 artifact 路徑。


--

## 6. Runner 呼叫無頭 CLI 的約束
憑證隔離： 不同 CLI provider（codex / claude / agy）使用獨立設定目錄或環境變數分桶，避免平行執行互蓋 token 或鎖檔。

純非互動模式： 啟動參數必須停用互動確認、設定明確 timeout，並捕獲 stdout/stderr 寫入 run log。

併發守門： 依 provider 設定同時執行上限，超限任務留在 queued。

Workspace 隔離： 執行寫入類任務時，一律在獨立 Git worktree 或工作目錄進行，禁止多個 Agent 同時寫入同一個 working tree。

-- 

## 7. MVP 啟動階段（Phase 1）
本階段只建立骨架與契約，不提前實作複雜 UI 或自動上線新職位：

初始化上述目錄結構與 Git 版控規範。

建立 org-skills/ 的 2 個基礎 Skill（git-workflow、verification-gate）。

建立 roles/registry.yaml 以及兩個種子職位（orchestrator、role-architect）的 role.yaml、soul.md 與相對路徑 symlinks。

建立 role.schema.json 與 task.schema.json 及 1 支離線校驗腳本（驗證 JSON/YAML 欄位與 symlink 有效性）。

產出 runner/config.yaml 範本與 README.md 啟動說明。