# Agent Org

Agent Org 是以看板協調 AI 職位執行任務並驗收成果的協作系統。

支援[企業多租戶模式](doc/agent-org-bootstrap/tenants.md)，在同一個容器內分開帳號、訂閱與 AI 職位。

## 快速開始

- **Windows**：雙擊 `start.cmd`。
- **其他系統**：執行 `sh start.sh`。

啟動檔會檢查 Git 與 uv（沒有 uv 會問你要不要自動安裝）、第一次自動安裝依賴，然後啟動。熟悉指令的話也可以直接執行 `uv run org start`。

瀏覽器會自動開啟（沒開的話，打開終端機顯示的網址），照首頁引導做三步：

1. **登入 CLI**：在「帳號與額度」安裝並登入 codex、claude、agy，至少一家（安裝 codex 與 claude 需要先有 [Node.js](https://nodejs.org/)）。Windows 會另開終端機視窗讓你登入，Linux 與 macOS 直接在網頁上照步驟登入。密碼只輸入在官方的登入畫面，系統不經手。
2. **登記專案**：貼上要讓 AI 處理的本機 git repo 路徑。安裝依賴、測試、靜態檢查指令可以留空，系統會自動偵測並顯示在專案頁。
3. **交辦工作**：在工作台用一般的話描述要做的事，執行長（orchestrator）會接手。

之後就是日常工作：

- **交辦**：在工作台寫下需求，執行長會拆成任務，交給合適的職位。
- **驗收**：完成的工作會列在工作台的「等你驗收」，打開可看成果，再選擇接受或要求修改。
- **看進度**：「所有工作」看每件工作做到哪裡，也可切換成看板；「帳號與額度」看各家用量。
- **成果**：卡片通過檢查後，Runner 自動合併到專案的預設分支（可在登記專案時關閉）。
- **卡住時**：工作台的「等你回覆」會列出原因，直接在那裡回覆並重新開始。
- **結束**：在終端機按 Ctrl+C，進行中的卡片收尾後才會關閉。不想等就再按一次，進行中的卡片會放回排隊，下次啟動重新執行。

## 資料、備份與更新

| 內容 | 位置 |
|---|---|
| 設定、登記的專案、模型選擇 | `runner/settings.db` |
| 你新增或改過的職位 | `runner/roles/` |
| 任務、對話、成果與執行紀錄 | 本資料夾旁邊的 `agent_org-runtime/`，實際位置見「設定 → 資料」 |

設了環境變數 `ORG_DATA_DIR`（也可以寫在 `.env`）時，三者都在那個資料夾。CLI 的登入由各家 CLI 自己保存，不在裡面。

- **備份**：按 Ctrl+C 結束 Agent Org，再複製上面三項；有 `.env` 也一起複製。還原時放回原位再啟動。
- **退回舊版**：還原更新前的備份，再換回舊版程式。舊版看不懂新版寫入的部分資料。
- **更新**：按 Ctrl+C 結束，執行 `git pull`，再用啟動檔啟動，新的依賴會自動安裝。上面的資料都不會變動。
- **`git pull` 說 `roles/orchestrator` 有修改而停下**：舊版把你改過的執行長存在那裡。把這個資料夾複製到 `runner/roles/`，執行 `git checkout -- roles/orchestrator`，再更新一次。你的版本會繼續使用，想改用新版時在「職位」頁切換。

## 用 Docker 執行

```sh
docker compose up -d --build
```

打開 <http://127.0.0.1:8766>，一樣照首頁引導做。CLI 在「帳號與額度」安裝並登入，不用進容器。更新時先 `git pull`，再執行同一行指令。

- 資料在三個 volume：`agent-org-data`（設定、職位、任務）、`agent-org-home`（CLI 與登入）、`agent-org-workspace`（專案）。`docker compose down` 會保留它們，加上 `-v` 就會刪除。
- 備份：`docker compose stop`，再執行 `docker compose cp agent-org:/data ./agent-org-backup`；專案另外複製 `/workspace`。
- 要處理這台電腦上的 repo，照 `docker-compose.yml` 裡的說明掛載資料夾，登記專案時填 `/workspace/<名稱>`。
- codex 的指令沙盒在 Docker 的預設限制下無法啟動，請把會改程式的職位設成偏好 claude（原因見 [CLI 對照表](doc/agent-org-bootstrap/cli-adapters.md)）。
- 要從其他電腦連線時，先照 `.env.example` 設定密碼與網址。

## 讓其他 agent 使用 Agent Org

Claude Code、Codex 或你自己的腳本可以透過 HTTP API 開卡、看進度、處理封鎖的卡片：

1. 在網頁的「設定 → 外部工具」按「建立權杖」，取一個名字。
2. 把畫面上那段文字貼給你的 agent，它會自己讀 API 說明。

核准職位、登入與執行資料仍然只有你能操作。權杖可以隨時撤銷，只交給你信任的 agent。規則見 [外部 agent 的 API](doc/agent-org-bootstrap/api.md)。

## 啟動不起來？請你的 agent 幫忙

在本專案資料夾打開 Codex、Claude Code 或其他 coding agent，跟它說「幫我啟動 Agent Org」。它會依 `AGENTS.md` 指向的[搭建指南](doc/setup/setup.md)處理；登入一律由你自己操作。

## 需求

- Windows 已實測；Linux 用於容器部署；macOS 尚未實測。
- uv、Git。
- 至少一家 CLI（codex、claude 或 agy）及其帳號。

## 常用指令

| 指令 | 用途 |
|---|---|
| `uv run org start` | 啟動 Runner 與網頁介面 |
| `uv run org cortex connect --role orchestrator --url URL --tool 工具名` | [接入 Cortex](doc/agent-org-bootstrap/cortex.md)，授權碼由終端機隱藏輸入 |
| `start.cmd --dev`／`sh start.sh --dev` | 開發模式：改了原始碼會自動重新啟動並更新網頁 |
| `uv run org login codex` | 登入指定 CLI，亦可選 claude 或 agy |
| `uv run org status` | 查看狀態，並列出找不到的 CLI |
| `uv run org validate` | 檢查職位與專案設定，並列出有新版的職位 |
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
