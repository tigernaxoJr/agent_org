---
name: run-agent-org
description: 幫使用者搭建、啟動、使用 Agent Org，以及排除啟動問題。只在任務是執行而不是修改本 repo 時讀；要改程式或文件請改讀 develop-agent-org。
---

# 執行 Agent Org

你的工作是讓 Agent Org 跑起來，不是修改它。

## 怎麼做

1. 照 `doc/setup/setup.md` 的步驟搭建並啟動。最短路徑：Windows 執行 `start.cmd`，其他系統執行 `sh start.sh`；啟動檔會自己檢查 Git 與 uv、安裝依賴並啟動。
2. 網頁開啟後交給使用者：在首頁引導中**自己**登入 CLI、登記專案、開始對話。登記專案時指令欄位可以留空，系統會自動偵測。
3. 程序要保持運行；關閉時在終端機按 Ctrl+C。

## 界線

- **不改 repo 內的檔案**（程式、文件、`roles/`、`org-skills/`）。唯一例外是 `doc/setup/setup.md` 明確指示可調整的設定，例如 `runner/config.yaml` 的 `runtime_root`。
- 不 commit、不切分支、不 push。
- 依搭建指南的「常見問題」排除不了，就把錯誤訊息整理給使用者，說明可能需要開發者處理；不要自己動手改程式。
- 不讀 `doc/` 其他規格、`proposal/` 或開發規則；那些是給開發者的，與執行無關。
