# AGENTS.md

給在這個 repo 工作的 agent（不限 CLI 供應商）。這份只放共用內容；依任務讀對應的 skill，**不要讀其他份**，避免把開發規則帶進執行、或把執行習慣帶進開發。

## 第一步：先判斷任務是哪一種

| 使用者要的是 | 例子 | 讀這份 |
|---|---|---|
| **執行**：搭建、啟動、登入、登記專案、排除啟動問題 | 「幫我啟動 Agent Org」「網頁打不開」 | `.agents/skills/run-agent-org/SKILL.md` |
| **操作**：對已經在執行的 Agent Org 交辦工作、看進度 | 「用 Agent Org 做這件事」「那張卡完成了嗎」 | `.agents/skills/operate-agent-org/SKILL.md` |
| **開發**：改程式、規格、文件、測試、提案 | 「修這個 bug」「加一個功能」 | `.agents/skills/develop-agent-org/SKILL.md` |

判斷不出來就問使用者，不要全部都讀。任務中途變成另一種（例如啟動失敗後要改程式），先告訴使用者，再改讀對應的那份。

## 這是什麼

AI 員工協作系統（Agent Org）：以看板為唯一真實來源，由 Runner 驅動無頭 CLI（`codex` / `claude` / `agy`）執行各職位的任務，網頁介面讓使用者交辦、看進度。

`org-skills/` 與 `roles/` 是**Agent Org 裡各職位**用的，不是給你的；職位執行時也不會讀到這份檔案。

## 共用規則

- 不讀取、不回報、不貼出任何憑證或 CLI 設定目錄的內容；登入與密碼輸入一律由使用者自己操作。
- 不 commit 憑證、session 資料或 runtime 目錄的任何內容。
