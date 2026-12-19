# role_request 卡範例

```yaml
labels: [role_request]
role_id: orchestrator          # 這張卡由人處理，不派給其他職位
title: "需要一個唯讀的程式碼審查職位"
context:
  gap: "要對 backend-dev 的產出做獨立審查，需要能讀 worktree、跑測試，但不能修改程式碼"
  why_not_existing:
    - "backend-dev 有寫入權限；讓同一職位自審，違反獨立驗證（四題之二）"
    - "加 skill 無法縮減權限（四題之一）"
  capabilities: [code-review, test-reading]
  tools_needed: [read_repo, run_tests, get_card, search_lessons]
  suggested_model_tier: high
  suggested_cli: [claude, codex]
acceptance:
  - "roles/code-reviewer/ 的 role.yaml 通過 schemas/role.schema.json"
  - "tools.deny 含 write_repo、write_roles、destructive_shell"
  - "registry.yaml 登記為 draft"
```
