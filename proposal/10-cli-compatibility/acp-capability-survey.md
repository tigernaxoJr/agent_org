# ACP 能力調研

回到[提案 10](cli-compatibility.md)

**結論。** 三家都提供透過 ACP 選模型及送出 prompt 的路徑。查詢額度的成熟度不同，Codex 和 Claude 的 bridge 已實作結構化額度草案，Antigravity 官方文件提供 ACP 內的互動查詢及 CLI 的結構化查詢。Agent Org 可以共用會話執行流程，並依 provider 取得額度和其他派工所需的能力。

調研比對 ACP v1、`codex-acp` v2.17.0、`claude-agent-acp` v0.118.1 及 Antigravity 官方文件。兩個 bridge 的能力以對應版本的文件、發行紀錄與原始碼為依據，Antigravity 1.6.1 也曾完成無模型呼叫的交握。後續的 Windows 實測涵蓋三家的低成本模型執行、取消、續接、看板 MCP、額度與檔案工具權限。Antigravity 1.6.4 在工作區外成功寫檔，接入順位已依實測調整。[即時實測](acp-live-results.md) · [Codex bridge 發行版](https://github.com/agentclientprotocol/codex-acp/releases/tag/v2.17.0) · [Claude bridge 發行版](https://github.com/agentclientprotocol/claude-agent-acp/releases/tag/v0.118.1) · [Antigravity ACP 文件](https://antigravity.google/docs/ide/extensions/acp/)

## 模型、prompt 與額度

| 能力 | ACP v1 接入方式 | Codex bridge | Claude bridge | Antigravity 原生 ACP |
|---|---|---|---|---|
| 送 prompt、串流與停止 | 使用 `session/prompt`、`session/update`、`session/cancel`。Runner 另外管理逾時與子行程。 [ACP Prompt Turn](https://agentclientprotocol.com/protocol/v1/prompt-turn) | Bridge 支援。需驗證取消後背景工具與子 agent 是否都停止。 | Bridge 支援。需驗證取消後背景工具與子 agent 是否都停止。 | 官方文件確認支援提示詞、工具事件、串流與取消。 |
| 列模型、指定模型與 effort | 有宣告 `sessionCapabilities.options` 才用 `session/options` 預覽，並在建立或續接時帶初始選項。也可從建立會話後回傳的選項選擇。 [ACP Session Config Options](https://agentclientprotocol.com/protocol/v1/session-config-options) | 支援預覽、選模型及 reasoning effort。 [版本文件](https://github.com/agentclientprotocol/codex-acp/blob/v2.17.0/README.md) | 宣告預覽能力並支援選模型。bridge 會呼叫 SDK 設定模型，effort 依模型選項而定。 [ACP 實作](https://github.com/agentclientprotocol/claude-agent-acp/blob/v0.118.1/src/v1/acp-agent.ts) · [模型設定](https://github.com/agentclientprotocol/claude-agent-acp/blob/v0.118.1/src/session-config-options.ts) | 官方文件確認會話內有模型及 thinking level 選項。本機交握未宣告 `session/options`，可用現有的模型清單查詢供 UI 顯示，會話建立後再用回報的選項設定。 [模型與模式](https://antigravity.google/docs/ide/extensions/acp/#models-thinking-level-and-modes) |
| 帳號剩餘額度、重置時間 | `quota/status` 與 `quota/status_update` 仍是草案，需 agent 宣告 `quota`。 [ACP v1 SDK 草案介面](https://agentclientprotocol.github.io/typescript-sdk/unstable/index.html) | 支援結構化額度桶及重置時間，可在建立會話前查詢。沒有適用的額度來源會回空清單。官方 App Server 也可直接查 ChatGPT 額度。 [Bridge 額度](https://github.com/agentclientprotocol/codex-acp/blob/v2.17.0/docs/account-quota.md) · [App Server 額度](https://learn.chatgpt.com/docs/app-server#6-rate-limits-chatgpt) | 支援結構化查詢與更新。該版透過既有的 SDK session 讀取用量，也會吸收回合中的 `rate_limit_event`。冷啟動無 session 時，可能只有空結果。 [Bridge 額度實作](https://github.com/agentclientprotocol/claude-agent-acp/blob/v0.118.1/src/quota-status.ts) | 1.6.1 交握未宣告 `quota`。ACP 的互動式用量查詢免推論，有無帳號額度則依登入方式和方案。供 Runner 路由與 UI 使用的機器可讀額度先沿用 CLI。 [官方額度文件](https://antigravity.google/docs/cli/commands/usage/) |
| 單輪 token、快取、上下文 | 協定的 `usage_update` 可回報上下文視窗及選填的累計成本。單輪用量欄位另行驗證，並記錄來源與累計範圍。 [ACP 用量事件](https://agentclientprotocol.com/protocol/v1/prompt-turn#session-usage-updates) | Bridge 回報用量，需鎖定版本並核對單輪欄位及快取計量。若需退回原生介面，App Server 有 thread 用量事件。 [Bridge 實作](https://github.com/agentclientprotocol/codex-acp/blob/v2.17.0/src/CodexAcpServer.ts) · [App Server 事件](https://learn.chatgpt.com/docs/app-server#turn-events) | 該版實作單輪用量及快取計量，官方 SDK 有 per-model 結果可供核對。 [Bridge 用量實作](https://github.com/agentclientprotocol/claude-agent-acp/blob/v0.118.1/src/session-usage.ts) · [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/typescript) | 官方文件確認 ACP 可顯示會話用量。實際串流事件是否有單輪及快取明細待驗證，先保留既有 CLI 用量來源。 [官方額度與用量文件](https://antigravity.google/docs/cli/commands/usage/) |

設定模型時先選模型，再依回報的選項設 effort，最後核對生效值再送 prompt。職位明確指定某個模型時，如果 agent 採用預設值就中止這次送出，回交既有路由處理。模型清單代表當前可選的項目，必須由登入後的成功推論驗證帳號可用性。若執行期間收到模型改派通知，run 應保存實際模型及改派資訊。[ACP 選項的套用順序](https://agentclientprotocol.com/protocol/v1/session-config-options#initial-values) · [Codex 模型清單與帳號權限](https://developers.openai.com/siwc/token-sharing-open-source/codex-app-server) · [Codex 執行事件](https://learn.chatgpt.com/docs/app-server#turn-events)

額度應區分「有數值」「來源沒有適用額度」「資料暫時未知」與「已用盡」。空清單、過期結果或沒有重置時間的資料都不能推成剩餘 0 或無限。保留各時間窗的來源及更新時間，切換 profile 後重新讀取。互動式查詢可供人查看，Runner 使用結構化來源進行派工。[Codex 額度回應語意](https://github.com/agentclientprotocol/codex-acp/blob/v2.17.0/docs/account-quota.md) · [現有 CLI 降級方式](../../doc/agent-org-bootstrap/cli-adapters.md)

## 其他派工契約

| 能力 | 調研結果與驗收重點 |
|---|---|
| 工作目錄、續接與 fork | ACP 可傳工作目錄。Codex、Claude 和 Antigravity 有相應的續接及 fork 路徑，本機 Antigravity 交握也宣告 load、resume、fork。需驗證跨行程續接能用新工作目錄、fork 不污染原會話，以及搬移接入方式時的相容性。Runner 繼續持有 lease。 [ACP Session Setup](https://agentclientprotocol.com/protocol/v1/session-setup) · [Codex bridge](https://github.com/agentclientprotocol/codex-acp/blob/v2.17.0/README.md) · [Claude bridge](https://github.com/agentclientprotocol/claude-agent-acp/blob/v0.118.1/src/v1/acp-agent.ts) · [Antigravity 會話](https://antigravity.google/docs/ide/extensions/acp/#sessions) |
| 職位的系統指示 | `systemPrompt` 已標準化，須確認 agent 宣告的模式。Codex 支援純文字追加，續接後變更可能等到下次壓縮才進入保留的上下文。Claude bridge 宣告這個能力。Antigravity 1.6.1 未宣告，可用現有首則訊息降級，並標示沒有系統層級的指示。需要立即採用新指示時開新會話。 [ACP 系統指示](https://agentclientprotocol.com/announcements/client-system-prompt-stabilized) · [Codex bridge 指示語意](https://github.com/agentclientprotocol/codex-acp/blob/v2.17.0/readme-dev.md#client-system-prompts) · [Claude bridge 實作](https://github.com/agentclientprotocol/claude-agent-acp/blob/v0.118.1/src/v1/acp-agent.ts) |
| 單次會話的看板 MCP | 三家都有文件或原始碼支持由 client 提供 MCP server。需驗證無頭回合能實際呼叫授權的工具、拒絕越權呼叫，以及續接時會使用本次指定的 server。Claude 組織設定可能禁止掛載，Antigravity 仍可能載入既有設定及 hooks。 [Codex bridge](https://github.com/agentclientprotocol/codex-acp/blob/v2.17.0/README.md) · [Claude bridge](https://github.com/agentclientprotocol/claude-agent-acp/blob/v0.118.1/README.md) · [Antigravity MCP 與 hooks](https://antigravity.google/docs/ide/extensions/acp/#mcp-servers) |
| 唯讀、寫入隔離、工具限制 | ACP 傳遞工作目錄與權限請求，檔案與子行程的限制由 agent 或 OS 執行。Codex 有唯讀、工作區寫入與 permission profile 選項。Claude 的 bridge 有權限模式，需嚴格控制工具時評估 SDK。Antigravity 有 Plan 和終端限制，目前 ACP 路徑的目錄外寫入是否受限仍待驗證。三家都要用測試檔證明隔離效果，才可派送依賴該能力的職位。 [Codex 權限](https://github.com/agentclientprotocol/codex-acp/blob/v2.17.0/docs/permissions.md) · [Claude SDK 權限](https://code.claude.com/docs/en/agent-sdk/permissions) · [Antigravity 權限](https://antigravity.google/docs/ide/extensions/acp/#permissions) |
| 登入狀態與 profile | `auth/status` 已標準化，依 `auth.status` 宣告使用。三家的現有登入方式仍由人操作，profile 隔離由 Runner 啟動各自的 agent 行程，需測試兩個 profile 的會話及額度確實各自對應。Antigravity 的 ACP 有文件說明可沿用本機登入。 [ACP 登入狀態](https://agentclientprotocol.com/announcements/auth-status-stabilized) · [Antigravity 登入](https://antigravity.google/docs/ide/extensions/acp/#authentication) |
| 錯誤、用量與修改階段 | Codex 和 Claude bridge 可映射已確認的額度用盡到草案錯誤 `-32003`。只有收到明確的額度類型才觸發額度排除，暫時限流和未知錯誤依既有重試或錯誤流程處理。另需驗證未登入、取消與 session 忙碌。探索／修改階段用量須同時有工具事件及可對齊的 token 證據，分攤不足時顯示未知。 [Codex 額度錯誤](https://github.com/agentclientprotocol/codex-acp/blob/v2.17.0/docs/account-quota.md#quota-failures) · [Claude 額度錯誤](https://github.com/agentclientprotocol/claude-agent-acp/blob/v0.118.1/src/quota-status.ts) · [現有計量規格](../../doc/agent-org-bootstrap/cli-adapters.md) |

## 初始調研的驗證順序

1. 先用 Antigravity 原生 ACP 試共用執行流程。驗證讀取會話內模型選項、指定模型與 effort、發出一輪短 prompt、取消及跨行程續接。UI 的會話前模型清單和帳號額度先接既有 CLI 查詢。
2. 用固定版 Codex bridge 驗證可在第一輪 prompt 前查額度，並以兩個 profile 驗證數值、重置時間與空清單的呈現。如 bridge 缺少必要設定，優先評估 App Server。
3. Claude bridge 分別量測「還沒有 SDK session」和「已有 session」時的額度回覆，確認可以依何種時機更新 UI 與路由。缺少可靠來源時標記未知，沿用既有的原生事件來源。
4. 三家通過模型、工作目錄、看板 MCP、工具限制及取消的對應契約後，再按能力開放正式派工。保留可退回原有 adapter 的測試組合。
