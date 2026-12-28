---
name: git-workflow
description: 職位在自己的 worktree 分支上工作的 git 規則：不碰預設分支、衝突時怎麼整合、commit 訊息格式、不提交秘密與 runtime 內容。有寫入程式碼或文件的任務都要遵守。
---

# Git 工作流程

## 基本規則

- **只在 Runner 給你的 worktree 與分支工作。** cwd 就是你的 worktree；不要 `cd` 到別的 repo 或別的 worktree，也不要自己建立或刪除 worktree。
- **不 commit 到預設分支**（`master` / `main` 等，以 `projects.yaml` 的預設分支為準）。發現自己在預設分支上，立刻停止並回報，不要先 commit。
- **不改動預設分支、不 force push、不刪分支。** 把你的分支合併進預設分支是 Runner 或人的工作。
- **一直留在 Runner 開好的分支上提交**，不要另開分支。
- 不改 git 設定、不改 hooks、不用 `--no-verify` 跳過檢查。
- 一張卡一條分支；不要把不屬於這張卡 `scope.paths` 的變更帶進來。

## Commit

- 小步 commit，每個 commit 是一個可說明的完整變更；完成前先通過 `verification-gate`。
- 訊息格式：

  ```text
  <卡片 id>: <動詞開頭的一行摘要，約 50 字內>

  <選填：為什麼這樣改、取捨、需要審查者注意的地方>
  ```

  範例：`T-0123: 付款重試加入冪等鍵`。摘要寫「做了什麼」，內文寫「為什麼」。
- **沙盒不讓你 `git commit`，或找不到跑測試的程式，都不算 `blocked`。** 把完成的檔案留在工作目錄，結果填 `done`，並在摘要寫明哪些測試沒跑。Runner 會代為提交，並在沙盒外跑專案的檢查，所以摘要不用提沒能提交。
- commit 前執行 `git status` 與 `git diff --staged`，確認只包含預期的檔案。逐檔 `git add <路徑>`，不用 `git add -A`。

## 絕不 commit

- 憑證、token、`.env`、金鑰、任何看起來像秘密的字串。發現已被 stage，立即 `git restore --staged` 並在回報中說明。
- runtime 目錄的任何內容：`board.db`、`state.db`、session 資料、`runs/`、`artifacts/`、`profiles/`、`index/`。
- 自帶 `.git` 的子目錄：裡面的檔案不會進入提交，只會留下一個連結。要納入內容就先刪掉那個 `.git`。
- 大型二進位檔、log、暫存檔、依賴目錄（`node_modules/`、`.venv/` 等）。專案若沒有對應的 `.gitignore`，回報而不是自行擴大範圍。

## 遇到衝突或意外狀態

- **打回原因是和預設分支衝突，或整合後檢查沒過**：開始時預設分支已經合併到你的分支，尚未提交，衝突的檔案裡有衝突標記。保留雙方需要的內容，刪掉標記，重跑測試後提交。二進位檔和只有一邊刪除的檔案沒有標記，要寫入正確的內容、刪除，或用 `git add` 確認保留。不能執行 `git commit` 時，把檔案改好即可，Runner 會代為提交。也可以先 `git merge --abort`，再用 `git rebase refs/heads/<預設分支>` 自己整合。
- **不知道該保留哪一邊**：不要猜，也不要強行覆蓋。把狀況寫進回報，結果填 `blocked` 交人處理。
- worktree 有不是你產生的未提交變更：不要丟棄。前一次執行沒做完的工作會留在這裡，先看過再接著做。
- 需要 push：只在卡片明確要求時才做，且只 push 你的分支。
