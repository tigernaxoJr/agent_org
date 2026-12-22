---
name: develop-agent-org
description: 開發 Agent Org 這個 repo（程式、規格、文件、測試、提案）時的規則。只在任務是修改本 repo 時讀；單純搭建或啟動請改讀 run-agent-org。
---

# 開發 Agent Org

> **你是開發者，不是 orchestrator。** 這個 repo 定義並建造 Agent Org；orchestrator 等職位由 Runner 依 `roles/` 組裝上下文後啟動。

## 閱讀順序

1. `doc/agent-org-bootstrap/agent-org-bootstrap.md`：主規格（原則、組成、Phase 1）。細節檔需要時再讀，不要一次全讀。
2. `proposal/*/`：開頭狀態不是「已採納」的提案，代表仍在討論中的設計。

## 修改規則

- **文件結構**：`doc/<名稱>/<名稱>.md` 是精簡主檔，只放概要、原則與索引；細節放同資料夾的其他檔案。慣例見 `doc/agent-org-bootstrap/repo-structure.md`。
- **改規格先寫提案**：放在 `proposal/<編號-名稱>/<名稱>.md`；採納後把結論寫回 `doc/`，並在提案開頭標註採納狀態。小範圍修正可直接改 `doc/`，但要在 commit 訊息說明理由。
- **實驗**：腳本放在該提案的 `experiments/` 底下；結論要附 CLI 版本與日期。已記錄的實測數據不要改寫，結果有變就新增一筆。
- **CLI 會變**：CLI 的具體指令、參數、輸出格式與已知陷阱只寫在 `doc/agent-org-bootstrap/cli-adapters.md`（標註實測版本、日期與來源），其他文件只寫能力。新的 CLI 事實先更新那份對照表。
- **供應商中立**：repo 內不放任何特定 CLI 專用的設定檔；供應商差異只寫在 Runner 的 adapter。
- **分開兩種 agent 的內容**：只給開發者的寫在這份 skill，只給執行者的寫在 `.agents/skills/run-agent-org/`；`AGENTS.md` 只放兩者共用的內容。

## 開發指令

- 安裝依賴：`uv sync`；測試：`uv run pytest`；靜態檢查：`uv run ruff check`；校驗：`uv run org validate`。
- 邊改邊看：`uv run org start --dev`（或 `start.cmd --dev`）。原始碼改變時自動重新啟動，網頁檔案改變時直接更新已開啟的頁面。它使用真正的 runtime 並會派工；只想看介面就用 `org stop` 先暫停派工。
- 外部 API 的端點只在 `src/agent_org/api/agent.py` 的 `ROUTES` 定義，OpenAPI 說明由它產生。
- 即時契約測試設定環境變數 `ORG_LIVE_CONTRACT=1`。

## Git

- 不直接 commit 到 `main`，在分支上工作。
- 委派給其他 agent 執行的工作不由執行者 commit，由驗收者檢查後 commit。

## 未決事項在哪

不在這裡列清單（容易過時）。看各提案開頭的狀態欄，以及提案中「尚未驗證」的附錄。
