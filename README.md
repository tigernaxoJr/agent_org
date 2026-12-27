# Agent Org

Agent Org 是以看板協調 AI 職位執行任務並驗收成果的協作系統。

支援[企業多租戶模式](doc/agent-org-bootstrap/tenants.md)，在同一個容器內分開帳號、訂閱與 AI 職位。

## 快速開始

- **Windows**：雙擊 `start.cmd`。
- **其他系統**：執行 `sh start.sh`。

啟動檔會檢查 Git 與 uv（沒有 uv 會問你要不要自動安裝）、第一次自動安裝依賴，然後啟動。熟悉指令的話也可以直接執行 `uv run org start`。

瀏覽器會自動開啟（沒開的話，打開終端機顯示的網址），照首頁引導做三步：

1. **登入 CLI**：codex、claude、agy 至少登入一家。登入在終端機視窗由你自己操作，系統不經手密碼。
2. **登記專案**：貼上要讓 AI 處理的本機 git repo 路徑。安裝依賴、測試、靜態檢查指令可以留空，系統會自動偵測並顯示在專案頁。
3. **交辦工作**：在工作台用一般的話描述要做的事，執行長（orchestrator）會接手。

之後就是日常工作：

- **交辦**：在工作台寫下需求，執行長會拆成任務，交給合適的職位。
- **驗收**：完成的工作會列在工作台的「等你驗收」，打開可看成果，再選擇接受或要求修改。
- **看進度**：「所有工作」看每件工作做到哪裡，也可切換成看板；「設定」裡的帳號與額度看各家用量。
- **成果**：卡片通過檢查後，Runner 自動合併到專案的預設分支（可在登記專案時關閉）。
- **卡住時**：工作台的「等你回覆」會列出原因，直接在那裡回覆並重新開始。
- **結束**：在終端機按 Ctrl+C，進行中的卡片收尾後才會關閉。不想等就再按一次，進行中的卡片會放回排隊，下次啟動重新執行。

## 讓其他 agent 使用 Agent Org

Claude Code、Codex 或你自己的腳本可以透過 HTTP API 開卡、看進度、處理封鎖的卡片：

1. 在網頁的「設定 → 外部 agent」按「建立權杖」，取一個名字。
2. 把畫面上那段文字貼給你的 agent，它會自己讀 API 說明。

核准職位、登入與執行資料仍然只有你能操作。權杖可以隨時撤銷，只交給你信任的 agent。規則見 [外部 agent 的 API](doc/agent-org-bootstrap/api.md)。

## 啟動不起來？請你的 agent 幫忙

在本專案資料夾打開 Codex、Claude Code 或其他 coding agent，跟它說「幫我啟動 Agent Org」。它會依 `AGENTS.md` 指向的[搭建指南](doc/setup/setup.md)處理；登入一律由你自己操作。

## 需求

- Windows 已實測；其他作業系統尚未實測。
- uv、Git。
- 至少一家 CLI（codex、claude 或 agy）及其帳號。

## 常用指令

| 指令 | 用途 |
|---|---|
| `uv run org start` | 啟動 Runner 與網頁介面 |
| `uv run org cortex connect --role orchestrator --url URL --tool 工具名` | [接入 Cortex](doc/agent-org-bootstrap/cortex.md)，授權碼由終端機隱藏輸入 |
| `start.cmd --dev`／`sh start.sh --dev` | 開發模式：改了原始碼會自動重新啟動並更新網頁 |
| `uv run org login codex` | 登入指定 CLI，亦可選 claude 或 agy |
| `uv run org status` | 查看狀態 |
| `uv run org stop` / `uv run org resume-dispatch` | 暫停／恢復派工 |
| `uv run org chat --provider codex` | 在終端機與 orchestrator 對話 |
| `uv run org token create <名稱>` | 建立外部 agent 的存取權杖，另有 `list`、`revoke` |
| `uv run org ui` / `uv run org runner` | 分別啟動網頁介面或 Runner |

## 文件

- [搭建指南](doc/setup/setup.md)
- [系統主規格](doc/agent-org-bootstrap/agent-org-bootstrap.md)
- [狀態介面](doc/agent-org-bootstrap/status-ui.md)
- [外部 agent 的 API](doc/agent-org-bootstrap/api.md)
- 開發者請看 [AGENTS.md](AGENTS.md)。
