# 職位

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

## 種子職位

### orchestrator（調度 AI）

- **定位**：人類唯一對話窗口。負責拆解目標、查 `roles/registry.yaml`、建立看板任務卡、設定驗收標準。
- **開卡時**：檢索相關歷史與教訓寫進卡片（[retrieval.md](retrieval.md)）；只寫需要的模型等級，不指定實際模型（[providers.md](providers.md)）。
- **禁區**：不直接撰寫大量業務程式碼，不自行放行高風險變更。
- **缺職位處理**：產出 `role_request` 卡片給 `role-architect`；待新職位通過 Schema 檢核與核准後再派工。

### role-architect（職位設計 AI）

- **定位**：根據 `role_request` 產生標準化職位包（`role.yaml`、`soul.md`、`skills/` symlinks）。
- **規則**：
  1. 先比對 `registry.yaml` 是否可透過新增 Skill 擴充既有職位，避免重複造輪子。
  2. 新職位必須通過 `roles/role-architect/schemas/role.schema.json` 驗證。
  3. 初期狀態預設為 `draft`，經人類核准後才轉為 `active` 可被派工。

## role.yaml 最小欄位規格

```yaml
id: orchestrator
version: "0.1.0"
status: active                  # draft | active | deprecated
title: "Task Orchestrator"
capabilities:
  - planning
  - delegation
  - acceptance-criteria
routing:                        # 見 providers.md
  model_tier: medium            # 預設等級：high | medium | low
  allowed_cli: [claude, codex]  # 允許的 provider
  preferred_cli: claude
  fallback_cli: codex
  timeout_seconds: 600
tools:
  allow:
    - read_repo
    - write_task_card
    - get_capacity              # 額度摘要（providers.md）
    - search_history            # 檢索工具（retrieval.md）
    - search_lessons
  deny:
    - destructive_shell
context_budget:
  max_input_files: 20
session:                        # 見 session.md
  reuse: task                   # none | task | lane
  max_idle_seconds: 3000        # 距上次使用超過此值視為快取已冷，不 resume
  auto_compact_tokens: 150000   # 自動壓縮門檻（約模型視窗的 1/3）
  rotate_after_compactions: 2   # 壓縮 N 次後輪替為新 session
skills:
  - org-skills/git-workflow
  - org-skills/verification-gate
```

`session` 區塊的語意見 [session.md](session.md)。
