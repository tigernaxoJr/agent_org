# 19 多租戶 OIDC 登入與核准

狀態：已採納

企業可在多租戶入口設定一個通用 OIDC 供應商，例如 Google。保留原管理員和本機密碼，不依賴 Cortex 登入。通過授權碼、PKCE、state、nonce 與 ID token 驗證才登記申請。用 issuer 和 subject 識別，不依姓名、信箱或外部角色配對。首次只登記待核准的身分，admin 或 superadmin 在工作區核准後才建立個人帳號並套用當下預設能力。停權維持停權。拒絕以外部登入取得企業管理權。Cortex 另行核准，MCP 仍需本人同意。

管理員使用個人工作區，只處理申請。superadmin 是最高系統維護角色，負責任免 admin、維護能力和帳號狀態。
