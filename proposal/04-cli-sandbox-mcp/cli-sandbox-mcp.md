# 提案 04：CLI 沙盒、工具限制、MCP 與系統指示

**狀態：已採納—實測結論已寫入 [cli-adapters.md](../../doc/agent-org-bootstrap/cli-adapters.md)**

目的：Runner 要讓各職位「只能寫自己的工作目錄、只能用被允許的工具、只掛本次需要的 MCP、不被使用者全域設定干擾」。本提案記錄三家 CLI（codex、claude、agy）在無頭模式下各能做到多少，以及 Runner 的建議用法。具體旗標與版本只以 cli-adapters.md 為準，這裡只寫結論。

## 結論總表

| 能力 | codex | claude | agy |
|---|---|---|---|
| 寫入限制在工作目錄 | 可：`-s workspace-write -C <dir>`；注意系統暫存目錄也可寫 | 部分：`--permission-mode acceptEdits` 時工作目錄外的寫入在無頭模式被拒；`--restricted` 把檔案工具限制在工作目錄 | **不可**：`--sandbox` 不擋工作目錄外的寫入 |
| 唯讀 | 可：`-s read-only`（連 cwd 都不能寫） | 可：`--tools Read,Glob,Grep` | `--mode plan` 會拒絕 shell；寫入類未單獨驗證 |
| 禁止 shell／限制工具 | `--disable shell_tool` 整個移除 shell；沒有逐指令白名單 | `--tools "<清單>"` 只保留列出的內建工具；`--allowedTools` 放行指定工具；`--restricted` 移除指令工具 | 沒有工具白名單旗標；只有 `--mode`（plan 拒絕 shell） |
| 掛載 stdio MCP | `-c mcp_servers.<名>.command=… -c …args=[…]`，每次呼叫即時生效 | `--mcp-config <json>` | 只能 `agy mcp add`（寫進設定目錄），沒有單次旗標 |
| 只用本次 MCP、不讀全域 | `--ignore-user-config` | `--strict-mcp-config` | 以改 `USERPROFILE` 隔離設定目錄 |
| 無頭放行 MCP 工具 | 需 `default_tools_approval_mode="approve"`，否則 `approval_policy=never` 會拒絕 | `--allowedTools mcp__<名>__<工具>` | 實測被拒（`denied_actions`），未找到不用危險旗標的放行方式 |
| 系統指示 | `-c developer_instructions="…"`、`-c model_instructions_file=<檔>`、工作目錄 `AGENTS.md` | `--append-system-prompt` / `--system-prompt`（及 `-file`） | 工作目錄 `AGENTS.md` 會讀；設定目錄的 `AGENTS.md` 在隔離 home 下沒有生效 |
| 不載入使用者 hooks／設定 | `--ignore-user-config`（Windows 有副作用，見下） | `--setting-sources ""`（實測 hooks 歸零） | 以改 `USERPROFILE` 隔離 |

## 各 CLI 重點與 Runner 建議

### codex

- **一律明確傳 `-s`**。使用者的設定可能是 `danger-full-access`，不傳就繼承它。
- `-s workspace-write -C <工作目錄>`：可寫 cwd 與系統暫存目錄；家目錄下的工作目錄外路徑被拒。因此**職位的敏感輸出不要放在系統暫存目錄**。
- `-s read-only`：任何寫入都被拒，包含 cwd。審查類職位用這個。
- 免費驗證沙盒語意：`codex sandbox -P :workspace|:read-only -C <dir> -- <指令>`，不呼叫模型，可當契約測試（見 `experiments/codex_sandbox_free.py`）。
- 移除 shell：`--disable shell_tool`。其他功能可用 `--disable <feature>`（例如 `--disable apps` 移除內建 `codex_apps`）。
- MCP：以 `-c` 內嵌，不必產生設定檔。`default_tools_approval_mode="approve"` 是無頭必要條件，因為 `approval_policy=never` 會把需要核准的 MCP 呼叫直接拒絕。單一 server 還支援 `enabled_tools`／`disabled_tools`（二進位字串與設定鍵，未實測），可做 MCP 層級的工具白名單。
- **陷阱（Windows）**：`--ignore-user-config` 會連使用者的 `[windows] sandbox="elevated"` 一起忽略，之後 workspace-write 下的 shell 寫入全被回報 `command rejected by policy`（連工作目錄內也是）。Runner 若要隔離使用者設定，要另外處理 Windows 沙盒設定（候選：專用 `CODEX_HOME` 且不放在系統暫存目錄、或 `-c windows.sandbox="unelevated"`），本次沒有用 exec 驗證，列為未驗證。若不隔離設定，則每個 `-c` 覆蓋即可，但使用者全域 MCP 與外掛會被載入。
- 系統指示：`developer_instructions` 與 `model_instructions_file` 都會出現在 `codex debug prompt-input`（免費、不呼叫模型）；非 git 目錄中的 `AGENTS.md` 也會被注入。Runner 的職位上下文建議用 `developer_instructions` 或 `model_instructions_file`，避免依賴目錄裡的檔案。

### claude

- 隔離組合（實測可用）：`--setting-sources "" --strict-mcp-config --mcp-config <json> --tools "Read,Glob,Grep" --allowedTools mcp__<名>__<工具> --append-system-prompt "<文字>"`。基準呼叫會載入 4 個 hook 事件與使用者 MCP；加上隔離旗標後 hook 事件為 0、只剩本次 MCP 與指定內建工具。
- 寫入範圍：`--permission-mode acceptEdits --tools Read,Write,Edit`，工作目錄內寫入成功，目錄外的 Write 在無頭模式被拒（需要核准而無人可核准）。不要依賴它當安全邊界：Bash 一旦存在，指令可寫任何地方。要硬限制就不給 Bash。
- `--restricted`：移除指令工具與 WebFetch、忽略使用者／專案／本機設定、檔案工具限制在工作目錄（實測：cwd 內寫入成功，目錄外與 Bash 都不可用）。這是最接近「安全職位」預設的單一旗標；仍保留 WebSearch、Skill、Task 等工具，需要的話再用 `--tools` 收斂。
- `--allowedTools` 會吃掉後面的位置參數，prompt 要放在 `--` 之後（沿用既有陷阱）。
- 系統指示：`--append-system-prompt` 實測有效；注意 `--system-prompt-snapshot` 預設 on，resume 時沿用舊指示（既有記錄）。

### agy

- **沒有可靠的寫入沙盒**：`--sandbox` 只標示「terminal restrictions」，實測 `--mode auto` 下家目錄內、工作目錄外的檔案照樣被寫入（預設 mode 下外部暫存路徑也可寫）。需要寫入隔離的職位不要交給 agy，或由 Runner 以 OS 層級手段限制。
- `--mode plan`：實測拒絕 shell 指令（`denied_actions` 有 `Bash`），沒有寫出檔案。可當唯讀職位的降級方案，但寫入類工具是否同樣被擋只間接證實。
- 工作目錄：以行程 cwd 為準（啟動時的目錄即工作目錄，`--add-dir` 另加目錄）；resume 從另一個目錄呼叫也能接續。
- 設定目錄：只有 `USERPROFILE` 能改（設定目錄是 `%USERPROFILE%\.gemini\antigravity-cli`）；`GEMINI_HOME`、`HOME` 等環境變數無效。登入狀態不受影響（憑證不在該目錄）。第一次使用時會在新目錄建立骨架。
- MCP：沒有單次旗標。流程是「隔離 `USERPROFILE` → `agy mcp add <名> <command> [args…]`（旗標放名稱前）→ 啟動」。實測 stdio server 會連線並列出工具，但**工具呼叫被拒**（`denied_actions: [{action: mcp}]`），預設與 `--mode auto` 都一樣；使用者自己設定的 `toolPermission` 為 always-proceed 才會放行，但這等於自動核准全部，未採用，列為未驗證。結論：agy 暫不適合需要 MCP 的職位。
- resume：`--conversation <id>` 實測真的接續記憶（從另一個 cwd 呼叫，答出先前交代的字），`conversation_id` 相同，`num_turns` 累加。
- usage：`--output-format json` 的欄位為 `usage.{input_tokens, output_tokens, thinking_tokens, cache_read_tokens, total_tokens}`，另有 `num_turns`、`duration_seconds`、`denied_actions`。resume 的 usage 看起來是整段對話的累計（第二次 `input_tokens` 約為第一次的 2 倍），要取差值（與 codex 相同）。
- 系統指示：工作目錄的 `AGENTS.md` 會讀（實測引用了標記）；設定目錄內的 `AGENTS.md` 在改 `USERPROFILE` 後沒有生效。

## 對 Runner 的建議（摘要）

1. 職位的權限設定用「能力」描述（`write_scope`、`tools`、`mcp`、`isolate_user_config`），由 adapter 翻成各家旗標；某家不支援就降級（見 cli-adapters.md 能力清單）。
2. 寫入類職位優先排給 codex（`workspace-write`）；審查／唯讀職位用 codex `read-only` 或 claude `--restricted`。
3. 需要 MCP 的職位：codex（`-c` 內嵌）或 claude（`--strict-mcp-config`）；agy 不用。
4. 隔離使用者設定：claude `--setting-sources ""`；codex 視 Windows 沙盒副作用決定；agy 用 `USERPROFILE`。
5. 契約測試可用免費或近乎免費的項目：`codex sandbox`、`codex debug prompt-input`、`agy mcp list`、`claude` 的 init 事件（tools、mcp_servers）。

## 附錄 A：實測方法與版本

- 版本：codex-cli 0.179.0、Claude Code 2.1.353、agy 1.6.1；日期 2026-12-20；Windows 11。
- 腳本：`experiments/probe.py <工作目錄> <codex|claude|agy|all>`（`PROBE_ONLY=c1,c2` 可只重跑指定步驟）、`experiments/stub_mcp_server.py`（stdlib 的 stdio MCP server，一個工具 `probe_secret`，記錄被呼叫）、`experiments/codex_sandbox_free.py`（不呼叫模型的沙盒檢查）。
- 原始輸出放在 repo 外，已遮蔽 email；全部使用最便宜的模型（codex `gpt-6.1-terra` low、claude `haiku`、agy `gemini-4-neon-low`），stdin 接 `/dev/null`，`codex exec` 帶 `-c approval_policy=never`，沒有使用任何 dangerously-bypass 旗標，沒有動使用者全域設定與憑證（agy 隔離只作用在被啟動的子行程）。
- 實際模型呼叫：codex 5 次（腳本調整後重跑一次）、claude 4 次、agy 5 次（其中兩次重跑／追加步驟）。
- 暫存目錄陷阱：codex workspace-write 預設可寫系統暫存目錄，所以「工作目錄外」的測試路徑必須放在家目錄下，不能放暫存目錄。

## 附錄 B：未驗證項目

- codex：`exec` 下 workspace-write 對家目錄外路徑的寫入（只用 `codex sandbox` 驗證了寫入範圍）；`--ignore-user-config` 在 Windows 的沙盒副作用之解法（專用 `CODEX_HOME`、`windows.sandbox="unelevated"` 在 exec 下是否可行）；`sandbox_workspace_write.writable_roots`／`exclude_tmpdir_env_var` 的效果；MCP `enabled_tools`／`disabled_tools` 的實際行為；`--ignore-rules` 與 `AGENTS.md` 的關係。
- claude：`--setting-sources ""` 是否也停止載入 `CLAUDE.md`；`--bare` 與 `--safe-mode` 未測（`--bare` 需 `ANTHROPIC_API_KEY`）；Bash 存在時的檔案寫入邊界；權限被拒時 `permission_denials` 的結構。
- agy：無頭模式放行 MCP 工具的方式（`--settings` 的 `toolPermission` 因等同自動核准未測）；`--sandbox` 在其他平台的效果；`--settings` 能否帶 MCP／hooks；`--mode plan` 對檔案寫入類工具的限制；設定目錄 `AGENTS.md` 為何沒生效；額度用完的錯誤特徵。
