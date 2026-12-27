# 連接 Cortex MCP

## 多租戶網頁授權

1. 依[多租戶說明](tenants.md)啟用 Cortex 能力。管理員設定 `ORG_CORTEX_URL=https://example.org/cortex/api/v1/mcp`。若內部使用回環網址，再設定瀏覽器可達的 `ORG_CORTEX_OAUTH_ISSUER=https://example.org/cortex`。Agent Org 透過此 MCP 端點探索工具與授權資訊，僅接受設定的 Cortex 服務。
2. Cortex 管理員設定 `CORTEX_PUBLIC_URL=https://example.org/cortex`、開放的 `CORTEX_MCP_TOOLS` 以及 `CORTEX_MCP_OAUTH_CLIENTS={"agent-org":"https://agents.example.org/oauth/cortex/callback"}`。用戶端名稱預設為 `agent-org`，可用 `ORG_CORTEX_CLIENT_ID` 調整。回呼必須與 Agent Org 網頁來源、部署子路徑和 `/oauth/cortex/callback` 完全相符。請用相同來源開啟工作區。
3. 在「工作區與能力」選職位，按「連接 Cortex」。在 Cortex 登入並選擇工具及期限，企業職位另選自己擁有的專案。完成後自動回到工作區。取消會保留原連線。到期後按「重新授權」。同一工作階段限最新一次連接，十分鐘內完成。
4. 舊版 Cortex 可使用「手動輸入授權碼」。兩種方式皆不需在 Agent Org 設定 Cortex 的登入供應商。解除或替換連線時需另到 Cortex 撤銷舊授權。請避免在代理伺服器存取紀錄中保留回呼查詢參數。

## 單機命令列

Cortex 提供無狀態 HTTP MCP。Agent Org 將選定工具加到指定職位的看板 MCP。未連接時無網路依賴，連接後只有操作 Cortex 工具時才連線。需使用支援 MCP 的路由。只讀取 outbox 的路由不提供此功能。

### 初次啟用

在 Cortex 任務頁開啟「AI 助理授權」，按用途選擇工具和期限。每個職位用自己的授權碼。個人助理與企業職位使用不同作業系統帳戶或容器，分開資料卷、模型登入、對話及工作區。在對應的 Agent Org 根目錄執行以下其中一組指令，網址按 Cortex 顯示的值替換。

```sh
# 個人環境，可替本人查看及建立待辦
uv run org cortex connect --role orchestrator --url https://example.org/cortex/api/v1/mcp --tool list_my_tasks --tool create_my_task

# 企業環境，限 Cortex 管理員擁有並授權的單一專案
uv run org cortex connect --role orchestrator --url https://example.org/cortex/api/v1/mcp --tool list_project_members --tool list_project_tasks --tool request_human_action
```

使用信任的 HTTPS 網址，HTTP 限本機回環。終端機提示時輸入專用授權碼。禁止放進對話、卡片、網址或版控。每個 runtime 的每個職位只有一組連線。完成後新一輪對話或領卡可使用名稱帶 `cortex_` 前綴的工具。職位 deny 清單仍生效。執行時檢查職位及當輪狀態，工作卡還須持有有效租約。查詢記錄只存工具名與執行關聯，模型對話本身可能留存工具結果。

要求真人協助時，先查成員，再以接收人的 user_id、標題和唯一 request_id 建立待確認任務。保留回傳的 task_id，後續用 list_project_tasks 查狀態。逾時後先查詢，重試須沿用原 request_id 及內容。已受阻的工作卡沿用看板人工解除流程。

## 維護

- `uv run org cortex list --role orchestrator` 顯示本機登記的工具。Cortex 每次呼叫都會再驗權。授權或工具規格變更後重新 connect。
- 先在 Cortex 撤銷，再用 `uv run org cortex disconnect --role orchestrator` 移除本機設定。替換授權或刪除 runtime 前也要撤銷舊碼。
- 憑證及工具規格以本機檔案存在使用者家目錄下的 `.agent-org/cortex`，以 runtime 路徑、隨機識別碼及職位區分。檔案未加密，限可信任的帳戶及主機，Windows 須限制個人資料夾 ACL。同一帳戶能自由執行程式的職位可能讀取彼此檔案。不同信任範圍應分開部署。
- 企業可沿用本專案的 Docker Compose 常駐部署。先在映像安裝所需的模型 CLI，再於容器內登入，透過 `docker compose exec agent-org org cortex connect ...` 連線。Cortex 主動交辦另用 Agent Org 外部 API 權杖，兩者分開管理。
