---
name: role-design
description: 設計或審查職位包（role.yaml、soul.md）的原則：何時新增職位、上下文預算、權限最小化、輸入輸出契約、模型等級、版本與 session 失效。新增職位或寫 role_request 卡之前使用。
---

# 職位設計原則

職位包只有兩個檔：`roles/<id>/role.yaml`（機器讀）與 `roles/<id>/soul.md`（模型讀）。規格見 `doc/agent-org-bootstrap/roles.md`。
Phase 1 由人搭配開發 agent 使用本 skill；之後 role-architect 職位載入同一份。

## 原則 1：先問四題，再決定要不要新職位

**寫程式不是職位。** agent 天生會寫程式，每個執行職位需要改程式時都自己改（在自己的 worktree、經 Runner 驗收）。職位依**職責**劃分（負責哪個領域、交付什麼），不要設「開發者」「工程師」這類只代表寫程式能力的職位。

先比對 `roles/registry.yaml`。以下四題**至少一題答「是」**才新增職位；全部答「否」就改為替既有職位加 skill。

| 問題 | 答「是」的例子 |
|---|---|
| 權限不同？ | 一個要改 repo，一個只能讀、只能審查 |
| 需要獨立驗證？ | 做的人不能自己驗自己（reviewer 與 implementer） |
| 上下文差異大到會互相污染？ | 前端設計稿與資料庫遷移，各自的固定前綴互不相關 |
| 節奏或模型不同？ | 一個要 high 等級慢慢想，一個要 low 等級大量跑 |

「想要不同的口吻」「想要不同的名字」都不是理由。

## 原則 2：能用腳本做的事，不設職位

格式轉換、統計、掃描、固定流程的檢查，寫成 Runner 的無 LLM 腳本或工具。職位是留給需要判斷的工作。

## 原則 3：用輸入輸出定義職位

soul 只回答三件事，其餘都是多餘的：

- **接什麼卡**：哪種 `labels`、`scope.paths`、卡片欄位要齊到什麼程度。
- **產出什麼**：哪些 artifact、放哪裡、格式為何。
- **怎樣算完成**：可被機器或獨立審查者檢查的條件（見 `verification-gate`）。

卡片驗收標準必須是可檢查的句子（「`pytest tests/billing` 通過」），不是形容詞（「品質良好」）。

## 原則 4：上下文要有預算

固定前綴每次呼叫都付費，所以：

- **soul.md 控制在約 100 行內**，只放身分、邊界、輸入輸出、工具、回報格式。
- **常駐 skill（`preload: true`）只放每次都用得到的**，其餘用 `get_skill` 現取。
- 示例、長表格、範本放 skill 的附屬檔案，需要時才讀。
- 固定前綴順序固定（soul → skill 目錄與常駐 skill → 架構地圖），內容不放時間、卡片 id 等會變的東西，才能命中快取。
- `context_budget.max_input_files` 設一個實際上限。

## 原則 5：權限給到最小

- `tools.allow` 只列這個職位真的會呼叫的工具；`tools.deny` 明列高風險項目（至少 `destructive_shell`）。
- **任何職位都不能改自己的定義**：一律 deny `write_roles`（寫入 `roles/**`），也不能登入 provider。
- 只讀職位不給寫入類工具；寫入類職位的寫入範圍受卡片 `scope.paths` 與 worktree 限制。
- **有沒有 `write_repo`、`edit_repo`、`git_commit` 決定交付什麼**：有就必須交出新的 commit；都沒有就交回報，執行中改動的檔案不會保留。只跑測試的職位給 `run_tests`，不給寫入類工具。
- 交件（`submit_result`）與技能類工具（`get_skill`、`search_skills`、`run_tool`、`propose_skill`）一律提供，不用列。
- 職位需要超出權限的能力時，不放寬，改開卡請人處理。

## 原則 6：預設模型等級、允許的 CLI、版本

- `routing.model_tier` 用 `high | medium | low`，**不寫實際模型**（模型對應在 `runner/providers.yaml`）。判斷與規劃用 high 或 medium；機械性高量工作用 low。
- 等級選能做好這份工作的最低一級；偶爾才有的難題由卡片的 `model_tier` 調高，不要為此調高職位預設。
- `allowed_cli` 只列已驗證能跑這個職位的 CLI，並盡量列兩家以上：只列一家時，那家額度用完工作就會停住。需要 `web` 的職位至少列 codex 與 claude，因為 agy 只能搜尋、不能打開網頁，只會接到 `low` 等級的卡；`preferred_cli`、`fallback_cli` 必須在其中。
- **改任何影響行為的內容（soul、skills、tools、routing）就升 `version`。** session 表的 key 含 `role_version`，版本改變後舊 session 失效；所以不要為了改錯字頻繁升版，也不要不升版就改行為。
- 新職位 `status: draft`，經人核准才改 `active`（原則在 `roles.md`）；除役改 `deprecated`。
- 必須通過 `schemas/role.schema.json` 驗證。

## 新職位檢查清單

- [ ] 已查 `registry.yaml`，沒有能加 skill 解決的既有職位
- [ ] 四題至少一題答「是」，理由寫在 `role_request` 或提交說明
- [ ] 不是能寫成腳本的工作
- [ ] soul.md 有輸入、輸出、完成條件、邊界，且約 100 行內
- [ ] `tools.allow` 都是會用到的；`tools.deny` 含 `destructive_shell`、`write_roles`
- [ ] `skills:` 只有真正需要的，preload 的每一個都是每次必用
- [ ] `model_tier` 有理由；`allowed_cli` 包含 preferred 與 fallback，且兩者是不同的 CLI（只有一家能跑時寫明原因）
- [ ] `session` 區塊已設（`max_idle_seconds`、`auto_compact_tokens`）
- [ ] `title` 是職稱，唸起來像一個人的頭銜（「公司設立專員」），不是任務或職責清單（「公司設立研究與進度追蹤」）
- [ ] `status: draft`、`version` 已填；schema 驗證通過
- [ ] 已加入 `registry.yaml`（狀態 `draft`）
- [ ] 已寫 `verify` 區塊，能自動檢查的條件放在 `checks`，不放入 `rubric`

## role.yaml 範本

```yaml
id: billing-owner               # 小寫、連字號；與資料夾同名；以職責命名
version: "1"
status: draft                   # draft | active | deprecated
title: "帳務專員"                 # 職稱，用使用者的語言
capabilities: [billing, payments-api]  # 職責領域標籤（寫程式是基本能力，不必列）
routing:
  model_tier: medium
  allowed_cli: [codex, claude]
  preferred_cli: codex
  fallback_cli: claude
  timeout_seconds: 1200
tools:
  allow: [read_repo, write_repo, run_tests, git_commit, get_card, search_lessons]
  deny: [destructive_shell, write_roles]
context_budget:
  max_input_files: 30
session:
  reuse: task                   # none | task | lane
  max_idle_seconds: 3000
  auto_compact_tokens: 150000
  rotate_after_compactions: 2
skills:
  - {path: org-skills/git-workflow, preload: true}
  - {path: org-skills/verification-gate, preload: true}
```

欄位的完整語意見 `roles.md`；session 區塊見 `session.md`。

## role_request 卡的寫法

缺職位時由 orchestrator 開卡（附屬範例：[role-request-example.md](role-request-example.md)），必須寫明：缺口（需要什麼能力與工具）、為什麼現有職位與加 skill 都不夠（對應四題哪一題）、建議的 `model_tier` 與權限。
