# CLI Adapter：能力與指令分開

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

CLI 的指令、參數與輸出格式會隨版本改變。規格不能綁死在某一版的指令上。

## 原則

1. **規格只寫能力，不寫指令**：例如「resume 指定 session」「取得額度快照」。具體指令只出現在兩個地方：adapter manifest（`runner/adapters/<cli>.yaml`），以及本檔的[實測對照表](#實測對照表)。
2. **CLI 事實都是觀察，不是保證**：每一條都標註實測版本與日期，以及來源（實測，或只看了 help 文字）。
3. **版本變了就重新驗證**：Runner 偵測到 CLI 版本與 manifest 記錄的不同時，先跑契約測試，通過才照常使用。
4. **解析失敗要降級，不要中斷**：輸出格式變了、讀不到額度，就標成 `unknown` 並採用保守的預設行為，不能讓整個 Runner 停擺。
5. **更新要有計畫**：Runner 使用的 CLI 關閉自動更新或固定版本。升級的流程是：升級 → 跑契約測試 → 更新 manifest 與對照表 → commit。

## 能力清單

| 能力 | 用途 | 不支援或失效時的降級 |
|---|---|---|
| `run_headless` | 無頭執行一次任務 | 該 provider 不可用 |
| `set_cwd` | 指定本次執行的工作目錄 | 該 provider 不可用於寫入類任務 |
| `resume` | 接續既有 session | 一律開新 session（從交接摘要開始） |
| `fork` | 從既有 session 分支 | 改用交接摘要 + 新 session |
| `concurrent_writer_guard` | 同一 session 被同時寫入時的行為 | 一律靠 Runner 的 session lease（本來就必須做） |
| `auto_compact_threshold` | 設定自動壓縮門檻 | 不重用長 session；改以 `rotate_after_compactions` 之外的長度上限輪替 |
| `usage_per_call` | 取得單次呼叫的 token 用量 | 用量標 `unknown`，不中斷 |
| `quota_snapshot` | 取得額度桶（剩餘比例、重置時間） | 額度標 `unknown`；路由時排在有數據的 provider 之後 |
| `auth_status` | 不呼叫模型就能確認登入狀態 | 以執行時的錯誤判斷登入失效 |
| `login` | 互動式登入 | 請使用者手動登入 |
| `config_dir` | 用環境變數指定設定目錄 | 只支援 `default` 一個 profile |
| `list_models` | 列出可用模型 | 只依 `providers.yaml` 的人工目錄 |
| `system_instructions` | 互動模式下交付指示 | 改用「第一則訊息」交付 |
| `error_signatures` | 辨識未登入、額度用完、session 忙碌 | 無法辨識的失敗一律當一般失敗處理（計入打回） |

## Adapter manifest

每個 CLI 一份 `runner/adapters/<cli>.yaml`，記錄能力的實作方式與驗證版本：

```yaml
cli: codex
verified_with: "codex-cli 0.179.0"
verified_at: 2026-12-20
capabilities:
  resume:
    cmd: ["codex", "exec", "-C", "{cwd}", "resume", "{session_id}"]
    test: session-resume/write_test
  quota_snapshot:
    source: rollout_token_count     # 由 adapter 程式碼解析
    test: cli-probe/codex
  auth_status:
    cmd: ["codex", "login", "status"]
    ok_exit: 0
    test: cli-probe/codex
```

- `test` 指向契約測試。契約測試由提案中的實驗腳本整理而來（`proposal/01-roles-sessions-context/experiments/session-resume/`、`proposal/02-providers-capacity-ui/experiments/cli-probe/`）。
- 解析邏輯（例如從輸出取額度）寫在 adapter 程式碼，manifest 只記錄用哪一種解析。

## 版本偵測與契約測試

1. Runner 啟動時，以及定期，執行各 CLI 的版本指令，與 manifest 的 `verified_with` 比對。
2. 版本不同時，Runner 先跑該 CLI 的契約測試（使用最便宜的模型），結果寫進 runtime 的 `adapter_status`：
   - **全部通過**：照常使用，並提醒人更新 manifest 的 `verified_with`（manifest 有版控，由人或開發 agent commit）。
   - **部分失敗**：失敗的能力標為不可用，依上表降級；UI 與 `org status` 顯示警告。
   - **`run_headless` 失敗**：該 provider 整個停用，路由改派其他 provider。
3. 執行中解析失敗（例如輸出少了某個欄位）也記進 `adapter_status`，視同該能力失效。

## 實測對照表

來源標記：**實測** = 本專案實際執行驗證；**help** = 只看了 help 文字；**?** = 未驗證。

版本：codex-cli 0.179.0、Claude Code 2.1.353、agy 1.6.1；日期 2026-12-20；Windows 11。

| 能力 | codex | claude | agy |
|---|---|---|---|
| `run_headless` | `codex exec --json -c approval_policy=never`（實測） | `claude -p --output-format stream-json --verbose`（實測） | `agy --model X --output-format json -p "<prompt>"`，`-p` 會吃掉下一個參數，要放最後（實測） |
| stdin | 未關閉 stdin 會等待而卡住，一律 `< /dev/null`（實測） | 同樣 `< /dev/null`（實測） | 同樣 `< /dev/null`（實測） |
| `set_cwd` | resume 時**必須**加 `-C <dir>`，否則在建立 session 時的舊目錄執行（實測）；fork 不加也正確，仍統一加上 | 以行程 cwd 為準，resume 時也會跟著換（實測） | ? |
| `resume` | `codex exec -C <dir> resume <id>`，可從任何目錄（實測） | `claude -p --resume <id>`，可從任何目錄（實測） | `--conversation <id>`（help；行為 ?） |
| `fork` | `codex exec fork`；第一次呼叫全價重讀母 session 歷史（實測） | `--resume <id> --fork-session`；幾乎完全命中母 session 快取（實測） | ? |
| `concurrent_writer_guard` | 拒絕第二個寫入者：`already has an active writer`，exit 1（實測） | **沒有保護**：兩個都成功，歷史分岔、一支靜默遺失（實測） | ? |
| `auto_compact_threshold` | `-c model_auto_compact_token_limit=<N>`；`codex exec` 中 `/compact` 無效（既有使用經驗，本專案未實測） | `--autocompact <tokens>`，至少 100k（help） | 執行檔內有 `AGY_CLI_AUTO_COMPACT_OVERRIDE`（?） |
| `usage_per_call` | `turn.completed` 的 usage 是 thread 累計值，要取差值；fork 的子 thread 從母 thread 當下的累計值起算（實測）。rollout 的 `last_token_usage` 是單次值（實測，resume 情境 ?） | `result.usage`（實測） | `-p --output-format json` 的 `usage`（實測） |
| `quota_snapshot` | 標準輸出沒有；讀 `<CODEX_HOME>/sessions/**/*<thread_id>.jsonl` 最後一個 `token_count` 的 `rate_limits`（實測） | 只有 `stream-json` 的 `rate_limit_event`；`json` 輸出沒有（實測） | `agy usage --json`，不呼叫模型（實測） |
| `auth_status` | `codex login status`：已登入 exit 0，未登入 exit 1（實測） | `claude auth status --json`：未登入 exit 1；輸出含 email，只取必要欄位（實測） | `agy login --status`：已登入 exit 0（實測），未登入 exit 1（help） |
| `login` | `codex login`（`--device-auth`）（help） | `claude auth login`（help） | `agy login`（`--no-browser`）（help） |
| `config_dir` | `CODEX_HOME`；放在系統暫存目錄下會警告（實測） | `CLAUDE_CONFIG_DIR`（實測） | 未找到（?） |
| `list_models` | `codex debug models`，JSON（實測） | 無；`--model` 接受別名或完整名稱 | `agy models`（實測） |
| `system_instructions` | ? | `--system-prompt` / `--append-system-prompt`；`--system-prompt-snapshot` 預設 on：第一次請求時記錄，之後 resume 即使傳入新文字也沿用舊的，直到壓縮（help） | ? |
| `error_signatures`：未登入 | stderr `Error: Not logged in...`，exit 1（實測） | `is_error: true`、`terminal_reason: api_error`、`result: "Not logged in..."`，exit 1（實測） | ? |
| `error_signatures`：額度用完 | ? | ? | ? |

其他已知陷阱：

- claude `--allowedTools` 會把後面的位置參數當成工具清單，prompt 要放在 `--` 之後（實測）。
- claude 無頭執行會跑使用者層級的 hooks（實測）；能否用 `--setting-sources` 排除 ?
- codex 會從 git 根目錄往下自動讀 `AGENTS.md`（?）。

實驗數據：[提案 01 附錄 A](../../proposal/01-roles-sessions-context/roles-sessions-context.md)、[提案 02 附錄 A](../../proposal/02-providers-capacity-ui/providers-capacity-ui.md)。
