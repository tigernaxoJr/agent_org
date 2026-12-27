# 18 Cortex OAuth 授權

狀態：已採納

工作區選好職位後由瀏覽器前往 Cortex 同意頁，Agent Org 不接觸員工登入資料。手動碼保留給舊部署。採用預先登記的公開客戶端、MCP 受保護資源探索、授權碼及 PKCE S256。只接受管理員設定的服務與回呼。回呼須比對網頁 session、能力版本、職位、state 和 issuer。現有職位工具及企業／個人分隔不變。初版到期需重新連接。

操作與部署請參閱 [Cortex MCP](../../doc/agent-org-bootstrap/cortex.md)。
