# CLI 相容性與升級驗證

狀態：提案中

Agent Org 應優先透過 Agent Client Protocol（ACP）執行各家的 coding agent。CLI 或 bridge 有新版時，先驗證 Runner 依賴的行為，再切換正式派工。AI 可以讀文件、重現相容性問題和提出修正，由契約測試決定候選版本可以提供哪些能力。

## 現況

Runner 已透過共用 `Adapter` 介面接入 Codex、Claude Code 與 Antigravity。各家 CLI 的參數、輸出欄位和錯誤判定仍由 manifest 與解析器維護。現有版本檢查能辨識旗標消失，但旗標名稱未變時，續接的工作目錄、用量欄位、MCP 連線或工具權限仍可能改變。即時契約測試已驗證無頭執行、續接與用量，可作為升級驗證的起點。[CLI adapter 規格](../../doc/agent-org-bootstrap/cli-adapters.md) · [提案 09](../09-reliability/reliability.md) · [即時契約測試](../../runner/adapters/tests/test_live.py)

## 接入方式

在現有 [`Adapter` 介面](../../src/agent_org/adapters/base.py)後加入共用 ACP v1 client，處理交握、建會話、送出提示詞、串流、結束狀態與取消。續接由交握取得的能力決定。Runner 繼續管理工作目錄、session lease、逾時與子行程生命週期。ACP 傳遞每次執行的工作目錄與 MCP 設定，看板 MCP 伺服器依既有職位權限核對每次工具呼叫。卡片與產出仍是看板驗收與重建上下文的依據。[ACP 初始化](https://agentclientprotocol.com/protocol/v1/initialization) · [ACP 會話](https://agentclientprotocol.com/protocol/v1/session-setup) · [ACP 執行與取消](https://agentclientprotocol.com/protocol/v1/prompt-turn) · [Runner 規格](../../doc/agent-org-bootstrap/runner.md)

| Provider | 接入方案 |
|---|---|
| Antigravity | 先試原生 ACP，驗證它能否在無人值守的派工中使用本次掛載的看板工具。 [Antigravity ACP 文件](https://antigravity.google/docs/ide/extensions/acp/) |
| Codex | 評估透過 `codex-acp` 接到官方 App Server。若工作區限制或其他必要能力只能透過 App Server 提供，可由 Codex adapter 直接接入。 [Codex ACP bridge](https://github.com/agentclientprotocol/codex-acp) · [Codex App Server](https://learn.chatgpt.com/docs/app-server) |
| Claude Code | 評估透過 `claude-agent-acp` 接入 Claude Agent SDK。若工具限制或其他必要能力需要 SDK 的細部控制，可由 Claude adapter 直接接入。 [Claude ACP bridge](https://github.com/agentclientprotocol/claude-agent-acp) · [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview) |

CLI adapter 在遷移期間也走同一套契約。ACP 交握回報的是可用介面，Runner 仍需以實測確認工作區隔離、工具限制、登入與 profile 相容性，以及續接時是否使用本次指定的工作目錄。會話快取按 provider、profile 與接入方式區分。切換接入方式時，只有經測試可互通的會話才重用，其他任務由卡片與交接摘要開新會話。[Session 規格](../../doc/agent-org-bootstrap/session.md)

[ACP 能力調研](acp-capability-survey.md)比較三家的模型清單、指定模型執行、額度、用量與派工所需能力。[Windows 實測](acp-live-results.md)確認三家都能執行、續接及存取當次看板，額度的讀取時機及來源各有差異。Codex 可在會話前查詢，Claude 建會話後讀取，Antigravity 沿用 CLI 的結構化查詢。派工前按職位能力選擇 ACP 或已驗證的原生路線，模型清單及額度可由同一帳號的另一個介面提供。

## 升級與故障處理

1. **保留已驗證的執行組合。** Runner 使用固定版本的 CLI 或 agent 執行檔與 bridge。具備並存安裝條件時，候選版本裝在獨立路徑。若可用的執行檔已被替換，先把受影響的能力標成待驗證，派工改選有相同能力的已驗證路線。
2. **分階段驗證候選。** 先做版本與協定交握，再用錄製事件或測試替身驗證解析與錯誤處理。最後在暫存工作區和測試看板跑即時契約，使用由人建立或登入的測試 profile。驗證結果對應到作業系統、CLI 或 agent 版本、bridge 版本及 adapter 修訂。同一組合共用驗證結果，例行啟動和每次派工只做不呼叫模型的探測。
3. **依能力切換。** 候選只接手已通過契約的任務。切換以新開的 run 為單位，執行中的 run 由原本的版本收尾。候選上線後若出現回歸，新 run 回到仍符合契約的舊版本或其他 provider。已開始且結果不明的執行，先依現有租約與看板紀錄確認結果，再決定是否重派，以免重複寫入。
4. **沿用現有狀態入口。** 在 `adapter_status` 記錄生效版、候選版及各能力的驗證結果。無法派工時，說明缺少的能力與驗證失敗的項目。沒有合格路線的卡片沿用既有路由封鎖處理。

| 能力失效 | Runner 行為 |
|---|---|
| 無頭執行、逾時或取消時的行程回收 | 停止用該執行組合接新任務。 |
| 工作目錄、唯讀或寫入隔離、必要工具限制、看板 MCP | 只派給已驗證符合該職位要求的組合。 |
| 續接或 fork | 從卡片及交接摘要開新會話。 |
| 串流 | 若仍能取得可靠的最終回覆，完成時一次交付。 |
| 用量或額度 | 記為未知，沿用現有的保守路由。 |

## AI 維護流程

版本變動或契約失敗時，由驗證流程產生一份可重現的報告，記錄版本、平台、受影響能力及已去除敏感資訊的測試證據。同一個組合的同類失敗共用一份報告，避免每張卡都觸發一次修復。

維護工作可交給仍正常的 provider，沿用現有開發與審查流程。AI 讀供應商正式文件、發行說明及候選版本的本機說明，對照最小重現，在獨立的開發分支提交 adapter 或 manifest 修正建議與回歸測試。外部文件與 CLI 輸出作為相容性證據。維護工作只取用去識別的測試資料，登入仍由人操作，憑證與 CLI 設定目錄由原有工具管理。

既有審查與測試通過後，才將修正納入正式版本並重新驗證候選。測試通過也可確認「新版沿用現有 adapter」，此時只需記錄新版本的驗證結果。缺少測試登入、遇到規格不明，或測試結果仍不一致時，報告保留待處理原因，Runner 繼續使用已驗證的路線。

## 試點與驗收

第一輪已在獨立測試看板驗證三家的 ACP 能力。Codex 優先作為完整派工的試點，因為已通過額度與 MCP 測試，在本次檔案測試也能透過權限回應限制寫入。Claude 可逐項驗證職位所需權限。Antigravity 原生 ACP 先保留在試驗路線，其工作區寫入測試未通過。[實測與重跑方式](acp-live-results.md)

接入正式 Runner 前，用可重現的契約測試覆蓋下列情況。每種職位只使用符合該職位要求的執行路線。

| 驗收項目 | 通過條件 |
|---|---|
| 一次無頭執行 | 能指定本次工作目錄，串流顯示助手回覆，並辨識最終成功或錯誤。 |
| 模型清單與指定執行 | 用測試 profile 取得模型及適用的 effort，送 prompt 前確認實際採用的設定。模型不可用時回報失敗，若供應商回報改派模型則明確標示。 |
| 額度與 token 用量 | 分別顯示帳號額度、重置時間、單輪 token 與上下文用量。缺少來源、讀取失敗及額度用盡各自呈現。查額度與模型清單時不發起推論。 |
| 跨行程續接 | 重新啟動 agent 後能讀回前一輪交代的測試內容。在另一個暫存工作目錄續接，只使用本次指定的目錄。 |
| 看板工具 | 職位允許的 MCP 操作在測試看板實際成功。未授權操作被伺服器拒絕，下一個會話只取得自身被授權的看板工具。 |
| 工作區與工具限制 | 用暫存測試檔驗證允許的寫入成功、未允許的寫入未發生，並核對唯讀及被禁止工具的行為。只有通過相關項目的職位可選此路線。 |
| 取消與逾時 | 回合終止，子行程結束，維持既有卡片與 session lease 的回收行為。 |
| 升級及回退 | 模擬旗標仍在但回傳或行為改變。候選能力依契約被停用，正式任務由已驗證路線接手。等原 run 收尾後才允許依看板狀態重派。 |

### 已有觀察與待驗證

- 本機實測（Windows，2026-12-26，Antigravity 1.6.1）完成 ACP v1 交握，agent 宣告支援載入會話。這次探測的範圍是交握。
- 後續用 Antigravity 1.6.4 與兩個 ACP bridge 做低成本模型的即時測試。工作目錄、續接、MCP 與取消已量測，Antigravity 的寫入隔離未通過，兩個 bridge 的完整角色工具限制仍待 Runner 整合驗證。 [即時實測](acp-live-results.md) · [無頭 CLI 基線](../04-cli-sandbox-mcp/cli-sandbox-mcp.md)
- Windows 已驗證兩個 bridge 可用本機已登入的 CLI，也驗證了空白設定目錄的行為。其他平台及兩個已登入帳號的區隔列為後續接入前的驗證項目。
