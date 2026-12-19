# 讀取 API 與狀態 UI

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

設計來源：[提案 02](../../proposal/02-providers-capacity-ui/providers-capacity-ui.md)。

## 原則

- **只有一組讀取 API**：UI、`org status`、orchestrator 的工具都讀同一組 API，數據才不會各說各話。
- **UI 不存自己的狀態**：它只是看板與 runtime 狀態的另一個檢視。
- **UI 的寫入只限本來就該由人做的事**：登入、核准職位 `draft → active`、解除 `blocked`、調整並發上限。
- **只監聽 localhost**；不顯示任何憑證、email 或組織名稱。

## 讀取 API（Runner 提供；可用 MCP 實作）

| 端點 | 內容 |
|---|---|
| `board` | 各狀態的卡片；進行中的卡附上職位、run、provider/模型、已執行時間 |
| `card_history(id)` | 時間軸：開卡、領單、每次執行、審查結果、打回原因、token 成本 |
| `providers` | 各 profile 的登入狀態、額度桶、可用等級；以及 adapter 狀態（CLI 版本是否已驗證、失效的能力） |
| `roles` | registry、版本、`draft` / `active` |
| `usage(group_by, since)` | 依職位、provider、日期統計 token 與快取命中率 |

orchestrator 的 `get_capacity()` 是 `providers` 的精簡版（見 [providers.md](providers.md#路由等級到實際模型)）。

## UI 頁面

| 頁面 | 內容 |
|---|---|
| 看板 | 各狀態的卡片；**誰正在做**：職位、provider/模型、已執行多久 |
| 任務歷史 | 每張卡的時間軸 |
| 帳號與額度 | 各 profile 登入狀態、各額度桶的剩餘與重置時間、觀察時間；過舊或 `unknown` 的數據要標示；CLI 版本未驗證時顯示警告 |
| 職位 | registry 與版本 |
| 用量 | token 用量與快取命中率 |

## 階段

| 階段 | 內容 |
|---|---|
| Phase 1 | 讀取 API、`org status`（文字輸出，涵蓋上表各頁的摘要） |
| Phase 2 | 網頁 UI（同一組 API） |
