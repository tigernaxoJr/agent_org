---
name: run-agent-org
description: 幫使用者搭建、啟動、使用 Agent Org，以及排除啟動問題。只在任務是執行而不是修改本 repo 時讀；要改程式或文件請改讀 develop-agent-org。
---

# 執行 Agent Org

你的工作是讓 Agent Org 跑起來，不是修改它。

## 怎麼做

1. 照 `doc/setup/setup.md` 的步驟搭建並啟動。最短路徑：Windows 執行 `start.cmd`，其他系統執行 `sh start.sh`；啟動檔會自己檢查 Git 與 uv、安裝依賴並啟動。
2. 網頁開啟後交給使用者：在首頁引導中**自己**登入 CLI、登記專案、開始對話。登記專案時指令欄位可以留空，系統會自動偵測。
3. 程序要保持運行；關閉時在終端機按 Ctrl+C，會等進行中的卡片收尾。再按一次就立刻關閉，那些卡片會放回排隊。

## 更新既有的 k3s 部署

確認 `kubectl` 已連到目標叢集，從 repo 根目錄執行 `uv run --no-sync python k8s/deploy.py`。工具會等待工作收尾、更新程式、重啟並校驗健康狀態與部署檔案。可先加 `--check` 預覽；首次安裝或部署中斷時見 `k8s/README.md`。

## 重置、切換或刪除 Agent Org 的執行資料

每個 runtime 目錄有自己的看板、對話、執行紀錄與知識索引。切換 runtime 使用同一份 Runner 設定及專案登記。保留的 runtime 會持續占用磁碟空間。

網頁的 **設定 → 執行資料** 可以建立、切換或永久刪除 runtime。先關閉另行啟動的 Runner 或 CLI 對話。網頁會等內建 Runner 已開始的任務完成，再以原網址重新連線。

從命令列操作時，先停止使用這些 runtime 的 Runner、網頁與對話程序，再從 repo 根目錄執行下列指令。相對路徑以設定檔所在目錄為準。如果平常用 `--config` 指定設定檔，這裡也加上相同的 `--config`。

1. **建立空白 runtime。** 指定父目錄已存在的新路徑。工具會切到新 runtime 並印出原路徑，獨立審查的開關沿用原本的設定。

   ```sh
   uv run python .agents/skills/run-agent-org/reset-runtime.py ../../agent_org-runtime-fresh
   ```

2. **切換到現有 runtime。** 把路徑換成要開啟的 runtime，再用平常的方式啟動。

   ```sh
   uv run python .agents/skills/run-agent-org/reset-runtime.py --switch ../../agent_org-runtime
   ```

3. **永久刪除指定 runtime。** 先確認路徑和裡面的資料都可刪除。裡面有不是 Agent Org 建立的內容時，指令會拒絕並列出名稱。指令會刪除整個目錄與其中尚未提交的 worktree 變更，並移除這些 linked worktree 的 Git 登記。目標 repo 裡的分支與已提交的變更會保留。若刪的是目前的 runtime，重新啟動後會在原路徑建立空白資料。刪除中途若碰到檔案占用，排除後可重跑同一條指令。

   ```sh
   uv run python .agents/skills/run-agent-org/reset-runtime.py --delete ../../agent_org-runtime-fresh
   ```

目標 repo 裡由舊 runtime 建立的 `org/<卡片 ID>` 分支會保留，新 runtime 遇到同名分支時會自動改用別的名稱。如需要重新登入，由使用者自行操作。

## 界線

- **不改 repo 內的檔案**（程式、文件、`roles/`、`org-skills/`）。唯一例外是 `doc/setup/setup.md` 明確指示可調整的設定，例如 `runner/config.yaml` 的 `runtime_root`。
- 不 commit、不切分支、不 push。
- 依搭建指南的「常見問題」排除不了，就把錯誤訊息整理給使用者，說明可能需要開發者處理；不要自己動手改程式。
- 不讀 `doc/` 其他規格、`proposal/` 或開發規則；那些是給開發者的，與執行無關。
