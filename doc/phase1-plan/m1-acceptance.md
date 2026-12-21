# M1 驗收紀錄

日期：2026-12-20（Windows 11）。CLI：codex-cli 0.179.0、Claude Code 2.1.353、agy 1.6.1；uv 0.11.26、git 2.39.2。

## 環境

- 目標專案與 runtime 都在 repo 外：`C:/workspace/agent_org-e2e/`（`target/` 是小型 Python 模組 `mathkit`，有 pytest 與 ruff；`runtime/`；自己的 `config.yaml` 與 `projects.yaml`）。個人路徑不進 repo。
- 覆寫機制：`org runner --config <dir>/config.yaml` 時，若該目錄有 `projects.yaml` 就用它（否則仍用 `runner/projects.yaml`）。
- 新增職位 `roles/developer/`（`role.yaml`、`soul.md`，登記於 `registry.yaml`）。工具：讀寫 repo、shell、`run_tests`、`git_commit`、`get_skill`、`submit_result`；deny `destructive_shell`、`write_roles`。`allow_unscoped_writes: true`（agy 需要）。`status` 為 **active**（`role_package` 只載入 active 職位）；上線前請人確認。
- 三張卡：`provider_pref` 各指定一家、`model_tier: low`、`scope.paths` 限兩個檔案；`max_retries: 1`；用 `uv run org runner --once` 執行。

## 結果

| 家 | 卡片 | 結果 | 模型 | cached／uncached／output（最後一次 run） |
|---|---|---|---|---|
| codex | `e2e-codex`（multiply） | done（第 2 次 run；第 1 次因無法 commit 被打回） | gpt-6.1-terra | 344,903／9,482／1,358 |
| claude | `e2e-claude`（subtract） | done（第 1 次 run） | haiku | 106,371／19,822／2,457 |
| agy | `e2e-agy-r2`（clamp） | done（第 1 次 run；原卡 `e2e-agy` 見下，因修正前的缺陷 blocked） | gemini-4-neon-low | 138,951／—／2,359 |

每家都確認：worktree 建立在 `runtime/worktrees/<card>`、分支 `org/<card>` 有 commit、Runner 在 worktree 執行 `uv run pytest` 與 `uv run ruff check` 並通過、done 後 worktree 清除、run log 有 provider／model／cli_version／token。agy 的 uncached 為空（agy 只回報 cache read 與 output）。

其他 run：codex 第 1 次 96,606／28,123／411（被打回）；agy 原卡兩個 run（皆因下列缺陷被打回）。另有少量手動探測（codex terra 約 4 次、claude haiku 2 次）。

## 發現與修正

| # | 問題 | 嚴重度 | 修正 |
|---|---|---|---|
| 1 | codex `shell_toggle`：只要 `deny` 非空就移除 shell，role-design 要求的 `deny: [destructive_shell]` 讓 codex 完全沒有 shell | 大 | 在寫入範圍（沙盒）內，shell 允許且 deny 不含 shell 類才保留；無範圍時仍保守移除（`adapters/_manifest.py`） |
| 2 | codex Windows 沙盒以另一使用者跑 git → `dubious ownership` | 大 | `RunRequest.git_safe_dirs`，Runner 以環境變數 `safe.directory` 只信任該 worktree |
| 3 | codex 沙盒下 `.git` 唯讀，無法 commit（`--add-dir` 無效） | 大 | `Worktree.commit_pending()`：驗收前 Runner 代為 commit 沙盒內留下的變更（排除 `.org-outbox`）；soul 說明此情況 |
| 4 | claude 在寫入範圍內 Bash 被完全移除，無法 git／跑測試 | 大 | claude manifest 新增 `scoped_commands`：`git_commit`、`run_tests` 對應的指令前綴以 `--allowedTools` 放行，自由 shell 仍不給 |
| 5 | agy outbox schema 嚴格，agy 照 `submit_result` 習慣多寫欄位整份被拒，且錯誤訊息是 `oneOf` 整包 dict，看不出原因 | 中 | 依 `kind` 分別驗證，錯誤指出欄位（`'outcome' was unexpected`）；soul 明講只有三個欄位 |
| 6 | 重試的基準 commit 是 worktree 目前 HEAD：前次已 commit、只是提交被拒時，重試沒新 commit 又被打回，卡片白白 blocked | 中 | `Worktree.original_base()`：重試以該卡第一次 run 的基準計算「新 commit」 |

新增測試：`tests/test_real_adapters.py`（codex shell／safe.directory、claude scoped 指令、outbox 錯誤訊息）、`tests/test_runner.py`（代為 commit、config 旁的 `projects.yaml`、重試沿用先前 commit）。CLI 事實已補進 `doc/agent-org-bootstrap/cli-adapters.md`。`uv run pytest`、`uv run ruff check`、`uv run org validate` 全過。

## 觀察與未解決

- codex 沙盒沒有網路、也讀不到 uv 快取：`uv run pytest` 在沙盒內失敗，第 2 次 run 的 `submit_result` 因此自報 `blocked`；Runner 在沙盒外自行驗收，仍通過並 `done`。「執行者自報」與「Runner 驗收」不一致時以後者為準（符合設計），但執行者沒機會先自測。待決：目標專案預先同步依賴，或讓 Runner 把可用的 venv 放進沙盒可讀處。
  - 2026-12-21：採前者。`projects.yaml` 新增選填 `setup`，Runner 每次 run 前在沙盒外於 worktree 執行；失敗則該 run 失敗、不啟動執行者。
- Runner 代為 commit 的 author 固定為 `Agent Org Runner <runner@agent-org.invalid>`，commit 訊息是 `org(<card>): <title>`；是否需要執行者署名待決。
- claude 的 scoped Bash 白名單前綴是 manifest 內的靜態清單（git、uv run pytest／ruff、pytest、ruff）；其他專案的測試指令要擴充，或改由 `projects.yaml` 的 `test`／`lint` 推導。
- agy 沒有 MCP 也沒有寫入沙盒，只能靠 `allow_unscoped_writes` 與驗收把關；本次 run 沒有越界寫入，但沒有技術保證。
- 每家只各跑 1～2 張小卡；額度告警、`session_busy`、壓縮輪替等路徑沿用既有單元測試，未做真實驗證。

> 驗收後調整：`roles/developer/role.yaml` 的 `routing.allow_unscoped_writes` 預設改回 `false`（agy 沒有寫入隔離）。要讓 agy 接寫入型卡片，需由人明確改成 `true`。

> 再調整：驗收用的 `developer` 是臨時執行職位，不屬於 Phase 1 的職位設計（Phase 1 只有 orchestrator 種子，職位由人依 `role-design` 設計）。已從 repo 移除，檔案保留在 repo 外的 e2e 目錄 `role-fixture/developer/`，重跑驗收時再放回。
