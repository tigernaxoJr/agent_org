# Agent Org

Agent Org 是以看板協調 AI 職位執行任務並驗收成果的協作系統。

## 快速開始

在本專案目錄執行（還沒有環境的話，先看下一節）：

```sh
uv run org start
```

瀏覽器會自動開啟（沒開的話，打開終端機顯示的網址），照首頁引導做三步：

1. **登入 CLI**：codex、claude、agy 至少登入一家。登入在終端機視窗由你自己操作，系統不經手密碼。
2. **登記專案**：貼上要讓 AI 處理的本機 git repo 路徑，可選填測試與 lint 指令。
3. **開始對話**：在對話頁用一般的話，向調度助理（orchestrator）描述要做的事。

之後就是日常工作：

- **交辦**：在對話頁說需求，調度助理（orchestrator）會拆成卡片，回覆下方會列出它開的卡。
- **看進度**：看板頁看誰在做什麼，點卡片看完整歷史；帳號頁看各家額度。
- **成果**：卡片通過檢查後，Runner 自動合併到專案的預設分支（可在登記專案時關閉）。
- **卡住時**：轉成 `blocked` 的卡片會顯示原因，在 UI 寫下指示後放回排隊。
- **結束**：在終端機按 Ctrl+C，進行中的卡片收尾後才會關閉。

## 沒有環境？請你的 agent 幫你搭建

把下面的提示詞貼給 Claude Code、Codex 或其他 coding agent，並將 `<repo>` 換成本專案路徑：

> 請讀 `<repo>/doc/setup/setup.md`，依步驟幫我把 Agent Org 搭建好並啟動。登入時請讓我自己操作，不要讀取或回報憑證。

## 需求

- Windows 已實測；其他作業系統尚未實測。
- uv、Git。
- 至少一家 CLI（codex、claude 或 agy）及其帳號。

## 常用指令

| 指令 | 用途 |
|---|---|
| `uv run org start` | 啟動 Runner 與網頁介面 |
| `uv run org login codex` | 登入指定 CLI，亦可選 claude 或 agy |
| `uv run org status` | 查看狀態 |
| `uv run org stop` / `uv run org resume-dispatch` | 暫停／恢復派工 |
| `uv run org chat --provider codex` | 在終端機與 orchestrator 對話 |
| `uv run org ui` / `uv run org runner` | 分別啟動網頁介面或 Runner |

## 文件

- [搭建指南](doc/setup/setup.md)
- [系統主規格](doc/agent-org-bootstrap/agent-org-bootstrap.md)
- [狀態介面](doc/agent-org-bootstrap/status-ui.md)
- 開發者請看 [AGENTS.md](AGENTS.md)。
