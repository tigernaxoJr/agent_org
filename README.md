# Agent Org

Agent Org 是以看板為真實來源的 AI 職位協作系統；Runner 派工到 worktree，並執行驗收檢查。

## 安裝與設定

```sh
uv sync
```

編輯 `runner/config.yaml` 的 `runtime_root`，指定系統暫存目錄以外的持久目錄；相對路徑以設定檔位置為準。編輯 `runner/projects.yaml`，設定專案 ID、儲存庫路徑、預設分支與測試、lint 指令。

## 常用指令

```sh
uv run org login codex
uv run org chat --provider codex
uv run org runner
uv run org status
uv run org stop
uv run org resume-dispatch
uv run org api
uv run org ui
```

各指令的參數可用 `uv run org <指令> --help` 查詢。

## 文件

- [系統主規格](doc/agent-org-bootstrap/agent-org-bootstrap.md)
- [Phase 1 實作計畫](doc/phase1-plan/phase1-plan.md)
- [讀取 API 與狀態介面](doc/agent-org-bootstrap/status-ui.md)
