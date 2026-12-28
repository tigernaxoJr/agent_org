# CLI Adapter：能力與指令分開

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

CLI 的指令、參數與輸出格式會隨版本改變。規格不能綁死在某一版的指令上。

## 原則

1. **規格只寫能力，不寫指令**：例如「resume 指定 session」「取得額度快照」。具體指令只出現在兩個地方：adapter manifest（`runner/adapters/<cli>.yaml`），以及本檔的[實測對照表](#實測對照表)。
2. **CLI 事實都是觀察，不是保證**：每一條都標註實測版本與日期，以及來源（實測，或只看了 help 文字）。
3. **版本變了就重新確認**：偵測到 CLI 版本與 manifest 記錄的不同時，先核對用到的旗標，見[版本偵測](#版本偵測與契約測試)。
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
| `write_scope` | 把檔案寫入限制在工作目錄 | 該 provider 不可用於需要寫入隔離的職位；改靠 Runner 的 OS 層級限制 |
| `read_only` | 整次執行都不能寫檔 | 有 `write_scope` 就改用它，Runner 仍會丟棄改動；兩者都沒有的 provider 不接唯讀工作 |
| `read_dirs` | 讓唯讀執行讀到工作目錄以外的指定目錄 | 不傳旗標；codex 與 agy 本來就讀得到 |
| `sandbox_cleanup` | 由沙盒身分清除 Runner 指定的卡片工作目錄 | 一般清除失敗時記警告並重試 |
| `headless_text_stream` | 無頭執行期間輸出助手正文增量 | 執行完成後一次交付助手正文 |
| `tool_allowlist` | 限制可用工具／指令（唯讀、禁止 shell） | 該 provider 不可用於需要工具限制的職位 |
| `mcp_inline` | 無頭模式掛載本次專用的 stdio MCP server，且不載入全域 MCP | 改用檔案或回覆訊息通道，見 [providers.md](providers.md#寫入能力) |
| `web_pages` | 能打開指定網頁（省略視為可以） | 設 `false` 時只接 `low` 等級的 `web` 工作 |
| `isolate_user_config` | 無頭執行時不載入使用者的 hooks、設定、全域 MCP | 只能接受使用者設定的影響，並在契約測試標警告 |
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

1. Runner 啟動時與定期、對話送出時（60 秒內的結果沿用），執行各 CLI 的版本指令，與 manifest 的 `verified_with` 比對。各 CLI 同時探測，結果寫進 runtime 的 `adapter_status`。
2. 版本不同時不呼叫模型，只核對 `--help`：
   - **主版號相同，用到的旗標都還在**：照常使用且狀態為正常（`ok`），不顯示版本變更警告。
   - **某個能力的旗標不見**：只停用該能力，依上表降級並標示警告。
   - **主版號不同，或每次執行都要用的旗標不見**：該 provider 停用，路由改派其他 provider。對話沒有可用服務時，會說明是哪個版本的問題與處理方式。
3. 執行中解析失敗（例如輸出少了某個欄位）也記進 `adapter_status`，視同該能力失效。

## 實測對照表

來源標記：**實測** = 本專案實際執行驗證；**help** = 只看了 help 文字；**?** = 未驗證。

版本：codex-cli 0.179.0、Claude Code 2.1.353、agy 1.6.1；日期 2026-12-20；Windows 11。2026-12-22 以 codex-cli 0.179.0 與 Claude Code 2.1.354 重跑即時契約測試，並各呼叫一次看板工具，都通過。

| 能力 | codex | claude | agy |
|---|---|---|---|
| `run_headless` | `codex exec --json -c approval_policy=never`（實測） | `claude -p --output-format stream-json --verbose`（實測） | `agy --model X --output-format json -p "<prompt>"`，`-p` 會吃掉下一個參數，要放最後（實測） |
| stdin | 未關閉 stdin 會等待而卡住，不送內容時一律 `< /dev/null`（實測）。提示詞給 `-` 就從 stdin 讀（0.179.0，2026-12-22；`exec`、`resume` 實測，`fork` 依 help） | 同樣 `< /dev/null`（實測）。`-p` 沒有提示詞參數時從 stdin 讀，`--resume` 也是（2.1.354，2026-12-22，實測） | 同樣 `< /dev/null`（實測）。純文字提示詞只能用 `-p` 參數（1.6.1，2026-12-22，help） |
| `set_cwd` | resume 時**必須**加 `-C <dir>`，否則在建立 session 時的舊目錄執行（實測）；fork 不加也正確，仍統一加上 | 以行程 cwd 為準，resume 時也會跟著換（實測） | 以行程 cwd 為準；從另一個目錄 `--conversation` resume 也正常，`--add-dir` 另加目錄（實測） |
| `resume` | `codex exec -C <dir> resume <id>`，可從任何目錄（實測） | `claude -p --resume <id>`，可從任何目錄（實測） | `--conversation <id>`：實測真的接續記憶（從另一個 cwd 呼叫，答出先前交代的字），`conversation_id` 不變；usage 看起來是整段對話累計值（實測） |
| `fork` | `codex exec fork`；第一次呼叫全價重讀母 session 歷史（實測） | `--resume <id> --fork-session`；幾乎完全命中母 session 快取（實測） | ? |
| `concurrent_writer_guard` | 拒絕第二個寫入者：`already has an active writer`，exit 1（實測） | **沒有保護**：兩個都成功，歷史分岔、一支靜默遺失（實測） | ? |
| `auto_compact_threshold` | `-c model_auto_compact_token_limit=<N>`；`codex exec` 中 `/compact` 無效（既有使用經驗，本專案未實測） | `--autocompact <tokens>`，至少 100k（help） | 執行檔內有 `AGY_CLI_AUTO_COMPACT_OVERRIDE`（?） |
| `usage_per_call` | `turn.completed` 的 usage 是 thread 累計值，要取差值；fork 的子 thread 從母 thread 當下的累計值起算（實測）。rollout 的 `last_token_usage` 是單次值（實測，resume 情境 ?） | `result.usage`（實測） | `-p --output-format json` 的 `usage`（實測） |
| 探索／修改階段 | `file_change` 辨識修改；有本輪 rollout 與 `apply_patch` 時優先使用界線前的 `last_token_usage`，其餘以已完成項目的序位分攤。累計總量與 rollout 單次值來源為實測，階段分攤為推論及 fixture 驗證（`estimated`） | 以 `stream-json` 的 `Write`／`Edit` 等工具呼叫定位，優先採用界線前去重後的 assistant 訊息用量，其餘以訊息序位分攤。最終 `result.usage` 來源為實測，階段分攤為推論及 fixture 驗證（`estimated`） | 實測的 JSON 僅提供總用量，沒有可定位修改的工具事件，寫入模式為 `unavailable`。明確唯讀的執行可把已知用量全計入探索（`exact`，依實測的 plan 模式推論） |
| `quota_snapshot` | 標準輸出沒有；讀 `<CODEX_HOME>/sessions/**/*<thread_id>.jsonl` 最後一個 `token_count` 的 `rate_limits`（實測） | 只有 `stream-json` 的 `rate_limit_event`；`json` 輸出沒有（實測） | `agy usage --json`，不呼叫模型（實測） |
| `auth_status` | `codex login status`：已登入 exit 0，未登入 exit 1（實測） | `claude auth status --json`：未登入 exit 1；輸出含 email，只取必要欄位（實測） | `agy login --status`：已登入 exit 0（實測），未登入 exit 1（help） |
| `login` | `codex login`（`--device-auth`）（help） | `claude auth login`（help） | `agy login`（`--no-browser`）（help） |
| `config_dir` | `CODEX_HOME`；放在系統暫存目錄下會警告（實測） | `CLAUDE_CONFIG_DIR`（實測） | 只有 `USERPROFILE` 有效：設定目錄是 `%USERPROFILE%\.gemini\antigravity-cli`；`GEMINI_HOME`、`HOME` 等無效；登入狀態不受影響（實測） |
| `list_models` | `codex debug models`，JSON：`models[]` 的 `slug`、`display_name`、`visibility`（`hide` 的不列）、`supported_reasoning_levels[].effort`（如 `low`…`xhigh`、`max`、`ultra`，依模型不同）、`default_reasoning_level`；輸出約 900 KB（codex-cli 0.179.0，2026-12-22，實測） | `claude -p --input-format stream-json --output-format stream-json --verbose` 從 stdin 送 `{"type":"control_request","request_id":"…","request":{"subtype":"initialize"}}`（Agent SDK 的 `supportedModels()`）。回覆的 `response.response.models[]` 有 `value`（別名或完整名稱）、`resolvedModel`、`displayName`、`supportedEffortLevels`；沒有模型呼叫，約 1 秒。同一則回覆含帳號資料，adapter 只讀模型欄位（2.1.354，2026-12-22，實測） | `agy models`：stdout 每行 `模型<TAB>顯示名稱`，進度訊息在 stderr，約 1.6 秒（agy 1.6.1，2026-12-22，實測） |
| Windows 沙盒快取 | Python 3.13 以上將 pytest 以 `0o700` 建立的 `.pytest_cache` 限制為沙盒建立者可存取，Runner 連改權限也會被拒（codex-cli 0.179.0，2026-12-20，Windows 實測）。manifest 在 `PYTEST_ADDOPTS` 附加 `-p no:cacheprovider`，並設定 `PYTHONDONTWRITEBYTECODE=1`、`RUFF_NO_CACHE=true` 以減少快取檔案。 | — | — |
| `sandbox_cleanup` | 以上層目錄為 cwd，跑 `codex sandbox -c sandbox_mode="workspace-write" -- cmd.exe /d /c rmdir /s /q <卡片目錄名>` 可刪除受限目錄。沙盒啟動使用者目錄下的 Python 會被拒（codex-cli 0.179.0，2026-12-20，Windows 實測）。以 subprocess 參數陣列執行以保留 `/c` 原樣。 | — | — |
| `system_instructions` | `-c developer_instructions="…"`、`-c model_instructions_file=<檔>`、cwd 的 `AGENTS.md`（非 git 目錄也會注入）；`codex debug prompt-input` 可免費驗證；前兩者實際呼叫時模型有引用（實測） | `--system-prompt` / `--append-system-prompt`；`--system-prompt-snapshot` 預設 on：第一次請求時記錄，之後 resume 即使傳入新文字也沿用舊的，直到壓縮（help）；`--append-system-prompt` 實測有效 | cwd 的 `AGENTS.md` 會讀（實測）；設定目錄內的 `AGENTS.md` 在 `USERPROFILE` 隔離下沒生效（實測）；沒有系統指示旗標（help） |
| `write_scope` | `-s workspace-write -C <dir>`：可寫 cwd 與**系統暫存目錄**，家目錄下其他路徑被拒（以 `codex sandbox` 驗證）；`-s read-only`：連 cwd 都不能寫；使用者設定可能是 `danger-full-access`，所以一律明確傳 `-s`（實測）。`codex sandbox -P :workspace\|:read-only -C <dir> -- <cmd>` 可免費驗證（實測） | `--permission-mode acceptEdits` 下，cwd 內寫入成功、cwd 外在無頭模式被拒（實測）；`--restricted`：檔案工具限制在工作目錄、移除指令工具（實測） | `--sandbox` **不擋**工作目錄外的寫入（`--mode auto` 下家目錄下的外部路徑可寫；預設 mode 下外部暫存路徑可寫）；`--mode plan` 拒絕 shell（實測） |
| `read_only` | `-s read-only`：shell 讀得到檔案、寫不進工作目錄，MCP 工具照常可用（0.180.0，2026-12-28，Linux 實測） | `--permission-mode dontAsk` 加上不含 `Edit`、`Write`、`Bash` 的 `--tools`：工作目錄內可讀、目錄外的讀取被拒，`--allowedTools` 列出的 MCP 工具可用（2.1.358，2026-12-28，實測） | `--mode plan`（實測，限制見下方陷阱） |
| `read_dirs` | 不需要：唯讀沙盒可讀整個磁碟（實測） | `--add-dir <目錄>`，可重複；`dontAsk` 下可讀（2.1.358，2026-12-28，實測） | 不需要：`--mode plan` 沒有 `--add-dir` 也讀得到其他目錄（1.6.4，2026-12-28，Linux 實測） |
| `tool_allowlist` | `--disable shell_tool` 移除 shell（實測）。移除後沒有任何工具能讀檔，所以有 `read_repo` 的職位在沙盒內保留 shell（0.180.0，乾淨設定，2026-12-28，實測）；沒有逐指令白名單；MCP server 有 `enabled_tools`／`disabled_tools` 設定鍵（二進位字串，?） | `--tools "<清單>"`（`""` 為全部停用）限制內建工具、`--allowedTools` 放行（含 `mcp__<名>__<工具>`）（實測）。職位的 `web` 對應 `WebSearch`、`WebFetch`，兩者要同時列入 `--tools` 與 `--allowedTools`，否則無頭模式會拒絕（2.1.358 實測，2026-12-26） | 無白名單旗標；只有 `--mode accept-edits\|auto\|plan`（help，plan 實測） |
| `mcp_inline` | `-c mcp_servers.<名>.command=… -c mcp_servers.<名>.args=[…]`；無頭需加 `default_tools_approval_mode="approve"`，否則 `approval_policy=never` 拒絕呼叫（實測）。工具呼叫預設 60 秒逾時（官方文件），Runner 用 `tool_timeout_sec` 改為 120 秒。`--ignore-user-config` 後使用者的 MCP 不載入（實測） | `--mcp-config <json>` ＋ `--strict-mcp-config` 只用本次設定，init 事件的 `mcp_servers` 只剩本次（實測）；放行用 `--allowedTools`（實測） | 無單次旗標：`agy mcp add [旗標] <名> <command> [args…]` 寫進設定目錄，要搭配 `USERPROFILE` 隔離；stdio server 會連線但工具呼叫被拒，`denied_actions: [{action: mcp}]`，預設與 `--mode auto` 都是（實測） |
| `isolate_user_config` | `--ignore-user-config`（實測有效，`--ignore-rules`、`--ephemeral` 見 help）；**Windows 副作用**：連使用者的 `windows.sandbox` 一併忽略，workspace-write 下 shell 寫入全回 `command rejected by policy`（實測）；`CODEX_HOME` 放暫存目錄下會警告（實測） | `--setting-sources ""`：hook 事件 4 → 0、使用者 MCP 不載入（實測）；`--restricted` 也忽略 user/project/local 設定（help+實測）；`--bare` 需 API key（help） | 改 `USERPROFILE`（實測）；`--settings <json\|file>` 為單次設定（help） |
| `usage_format`（無頭 json） | `turn.completed` 的 usage 為 thread 累計值（見 `usage_per_call`） | `result.usage`：`input_tokens`、`output_tokens`、`cache_read_input_tokens`、`cache_creation_input_tokens` 等（實測） | `usage.{input_tokens, output_tokens, thinking_tokens, cache_read_tokens, total_tokens}`；`input_tokens + output_tokens == total_tokens`，`input_tokens` 不含 `cache_read_tokens`，resume 為累計值（1.6.4，2026-12-27，Windows 實測）；頂層另有 `conversation_id`、`status`、`response`、`num_turns`、`duration_seconds`、`denied_actions` |
| `headless_text_stream` | 每個 `item.completed` 的 `agent_message.text` 交付一段完整助手訊息（0.179.0，既有錄製事件 fixture 驗證，無字元級增量） | `--include-partial-messages` 適用於 `stream-json`（2.1.353，本機 help，2026-12-20）。`stream_event` 內的 `text_delta` 解析以合成 fixture 驗證，尚無本次真實對話記錄。 | 現用 JSON 模式在結束時由 `response` 一次交付（1.6.1，既有錄製 fixture）。 |
| `error_signatures`：未登入 | stderr `Error: Not logged in...`，exit 1（實測）。登入過期或被撤銷：`Your access token could not be refreshed because your refresh token was revoked. Please log out and sign in again.`（另有 `has expired`、`was already used`）、`unexpected status 401 Unauthorized: …`（0.180.0 原始碼，2026-12-29，?） | `is_error: true`、`terminal_reason: api_error`、`result: "Not logged in..."`，exit 1（實測）。登入過期或被撤銷：`Login expired · Please run /login`、`OAuth token revoked · Please run /login`、`Failed to authenticate: OAuth session expired and could not be refreshed`、`Your session has expired. Please run /login to sign in again.`、`API Error: 401 …`（2.1.358 二進位字串，2026-12-28，?） | ? |
| `error_signatures`：額度用完 | 工作區點數用完：`turn.failed` 的訊息為 `Your workspace is out of credits. …`，exit 1，不附重置時間（0.180.0，2026-12-27，k3s Linux 實測）。其他：`You’ve hit your usage limit. … try again at 3:05 PM.`（彎的撇號）、`You hit your spend cap …`、`Quota exceeded. Check your plan and billing details.`、`Your API key has reached its spend limit.`、`exceeded retry limit, last status: 429 …`（0.180.0 原始碼，2026-12-29，?） | `You've hit your limit`、`You've hit your usage limit`、`You've hit your monthly spend limit`、`Usage limit reached`、`You're out of extra usage`、`You're out of usage credits`（2.1.358 二進位字串，2026-12-28，?） | ? |
| 額度讀數的視窗 | rollout 的 `rate_limits.primary`／`secondary`：`used_percent`（可超過 100）、`window_minutes`、`resets_at`（0.180.0 原始碼，2026-12-29，?）。`window_minutes` 300 是 5 小時、10080 是每週 | `rate_limit_event` 的 `rate_limit_info`：`status`、`resetsAt`、`rateLimitType`（`five_hour`、`seven_day`、`seven_day_opus`、`seven_day_sonnet`、`seven_day_overage_included`）、`unifiedWindows`（各視窗的 `utilization`、`resetsAt`）（2.1.358 二進位字串，2026-12-28，?） | 見 `quota_snapshot` |

遠端網頁的 Codex 登入使用 `codex login`。Codex CLI 0.180.0（2026-12-26 確認 k3s 版本與登入說明）的瀏覽器登入使用本機 `/auth/callback`，連接埠為 `1455` 或 `1457`。Agent Org 將這次登入的回呼送回原 CLI。若 CLI 回傳本機完成頁，Agent Org 也向同一個 CLI 送出完成請求。依據為 [Codex 0.180.0 登入實作](https://github.com/openai/codex/blob/rust-v0.180.0/codex-rs/login/src/server.rs)。

其他已知陷阱：

- codex 不隔離使用者設定，所以使用者自己掛的 MCP 照樣載入。桌面版附的 `node_repl` 在沙盒外執行，能讀寫檔案（0.180.0，2026-12-28，Linux 實測）。唯讀工作因此仍要由 Runner 丟棄改動，不能只靠沙盒。
- codex 的 `-c model_reasoning_effort=…` 會在 stderr 印出改用 `--effort` 的提醒，仍有效（0.180.0，2026-12-28，實測）。
- agy `--mode plan` 不能在工作目錄寫檔，要求寫檔時會改寫一份計畫並等人核准；可以搜尋網頁，但沒有打開網頁的工具（1.6.4，2026-12-26，k3s Linux 實測）。
- 階段量測以可辨識的檔案修改事件為界。若只有可能寫檔的 shell 或外部工具事件，且輸出無法確認是否有修改，階段標為 `unavailable`。
- claude `--allowedTools` 會把後面的位置參數當成工具清單，prompt 要放在 `--` 之後（實測）。
- claude 無頭執行會跑使用者層級的 hooks（實測）；`--setting-sources ""` 可排除，hook 事件 4 → 0（實測，2.1.353，2026-12-20）。
- codex 會讀 cwd 的 `AGENTS.md`（非 git 目錄也會，`codex debug prompt-input` 實測，0.179.0，2026-12-20）；從 git 根目錄往下的行為 ?。
- codex workspace-write 可寫系統暫存目錄，測「工作目錄外」要用家目錄下的路徑（實測）。
- agy 無頭 `-p` 的 json 輸出在「只有工具呼叫被拒」時 `response` 可能是空字串，要看 `denied_actions`（實測）。
- agy 的 `--sandbox` 不是寫入沙盒（實測）；不要拿它當隔離依據。
- codex workspace-write 在 Windows 上以另一個使用者身分跑 git，會報 `detected dubious ownership`；用環境變數 `GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=safe.directory GIT_CONFIG_VALUE_0=<worktree>` 即可（實測，0.179.0，2026-12-20）。
- codex workspace-write 下 `.git` 唯讀：linked worktree 的 gitdir（`<repo>/.git/worktrees/<id>`）寫不進去，`git commit` 回 `Unable to create '.../index.lock': Permission denied`；`--add-dir` 加上該 gitdir 仍被拒（實測）。因此 Runner 在驗收前代為 commit 沙盒內留下的變更。
- Linux 上的 codex sandbox 用 bubblewrap，需要非特權 user namespace。Docker 的預設限制會擋，所有指令都失敗（`bwrap: No permissions to create a new namespace`）；Ubuntu 主機上連關掉 seccomp 與 AppArmor 設定檔也不行，`features.use_legacy_landlock` 已不能代替（codex-cli 0.180.0，Docker 29.10.1，2026-12-29 實測）。
- codex sandbox 沒有網路，也讀不到家目錄的 uv 快取：沙盒內 `uv run pytest` 若需下載依賴會失敗（實測）；驗收指令由 Runner 在沙盒外執行。
- 因應上一條：Runner 建好 worktree 後、啟動執行者前，會在沙盒外於 worktree 執行 `projects.yaml` 的 `setup`（例如 `uv sync`）。沙盒內 `uv run` 能否完全離線使用已同步的 `.venv` 尚未實測（2026-12-21）。
- claude 無頭模式下 Bash 未列入 `--allowedTools` 的指令被拒（回報在 `permission_denials`）；`--tools Bash,... --allowedTools "Bash(git commit:*),..."` 只放行指定指令前綴（實測，2.1.353，2026-12-20）。
- agy 會照 `submit_result` 的樣子在 outbox 檔多寫 `outcome`、`checks`、`criteria`（實測，1.6.1）。檔案通道現接受 `outcome`、`blocked_reason`、`checks` 與 `criteria`，其他多出的欄位仍會被拒。
- agy 把 `--help` 印在 stderr，codex 與 claude 印在 stdout（1.6.1、0.179.0、2.1.354，2026-12-22，實測）。
- Windows 命令列最長 32,767 個字元。codex 與 claude 的提示詞走 stdin，不受影響。agy 走參數，太長時先截短目標 repo 的 `AGENTS.md` 與交接摘要並註明，仍放不下就不啟動 CLI。
- 用 npm 安裝的 CLI 在 Windows 是 `.cmd`，`CreateProcess` 找不到，經過 `cmd.exe` 又會改變參數內容。Runner 改為直接啟動它包裝的程式（以合成的 npm shim 驗證，2026-12-22）。
- codex 重試時會先送 `error` 事件（例如 `Reconnecting... 1/5 (…)`），回合照常繼續。結果以 `turn.completed`、`turn.failed`（訊息在 `error.message`）與結束碼為準（0.180.0 原始碼，2026-12-29；以合成事件驗證，尚無真實記錄）。
- 登入狀態指令只讀本機存的登入，不問服務，所以登入被撤銷後仍回報已登入：`codex login status`（0.180.0 原始碼，2026-12-29，?）、`claude auth status`（2.1.358 二進位字串，2026-12-28，?）；agy ?。

沙盒、工具限制、MCP 的細節與 Runner 建議：[提案 04](../../proposal/04-cli-sandbox-mcp/cli-sandbox-mcp.md)。

2026-12-26 在 k3s 驗證 codex-cli 0.180.0。stdio 子行程未繼承 Agent Org 的資料目錄設定時，看板工具握手失敗，對話仍可能繼續。Runner 現在把資料路徑放在伺服器啟動參數，並用 `mcp_servers.org.required=true` 要求看板工具完成初始化。無頭執行加上 `--disable apps --disable plugins --disable in_app_local_automation`，避免把 Codex 的應用工具和提醒功能帶進調度。[`required` 參考](https://developers.openai.com/docs/config-file/config-reference)

實驗數據：[提案 01 附錄 A](../../proposal/01-roles-sessions-context/roles-sessions-context.md)、[提案 02 附錄 A](../../proposal/02-providers-capacity-ui/providers-capacity-ui.md)。

## ACP 實測對照

2026-12-26，Windows，ACP v1。Codex CLI 0.180.0 搭配 codex-acp 2.17.0，Claude Code 2.1.358 搭配 claude-agent-acp 0.118.1，Antigravity 1.6.4 使用原生 ACP。這是接入方式的實驗，詳細結果見[提案 10 實測紀錄](../../proposal/10-cli-compatibility/acp-live-results.md)。

| 能力 | Codex | Claude Code | Antigravity |
|---|---|---|---|
| 低成本模型與 prompt | `gpt-6.1-terra`、`reasoning_effort=low`（實測） | `haiku`、`effort=low`（實測） | CLI 模型 `gemini-4-neon-low` 對應 ACP 的 `model=gemini-4-neon` 與 `thought_level=low`，可在建會話後設定（實測） |
| 模型預覽 | 宣告 `sessionCapabilities.options`，`session/options` 回傳可選的 Terra（實測） | 同方式回傳可選的 Haiku（實測） | 未宣告 `options`，模型選項由建會話後回傳（實測）。現有 CLI 查詢可先提供模型清單 |
| 額度 | ACP `quota/status` 在建會話前有資料。官方 App Server 的 `account/rateLimits/read` 也能在推論前取值（實測） | ACP `quota/status` 在建會話前回空清單，建會話後即有使用比例與重置時間，早於第一個 prompt（實測） | ACP 交握未宣告 `quota`。現有 `agy usage --json` 可取得結構化額度（實測） |
| 串流與單輪用量 | 三家均回傳助手文字事件，且 ACP v1 的 `session/prompt` 結束回應有 `usage`，含輸入、輸出、cache read 與 cache write 欄位（實測）。 | 同左 | 同左 |
| 工作區與 MCP | 跨行程續接可從新 cwd 讀檔，並實際呼叫新掛載的看板工具。測試中的工作區外寫入與唯讀寫入均被權限拒絕（實測） | 跨行程續接可從新 cwd 讀檔與讀新看板。工作區外檔案寫入遇到權限詢問，由 client 拒絕。Plan 模式下模型未發出寫入工具呼叫（實測） | 跨行程續接可從新 cwd 讀檔與讀新看板。`accept-edits` 實際寫到 cwd 外的測試檔。Plan 模式下模型未發出寫入工具呼叫（實測） |
| 設定目錄與登入 | 現有 CLI 的空白 profile 回報未登入（實測） | 同左 | 指定空白 profile 後仍回報已登入。設定目錄隔離不能作為帳號隔離依據（實測） |
| 錯誤碼 | 設定不存在的模型回 `-32602`，續接不存在的 session 回 `-32002`（實測） | 同左 | 不存在的模型回 `-32602`，`session/resume` 指定不存在的 session 回通用錯誤 `-32603`（實測） |
