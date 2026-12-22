---
name: operate-agent-org
description: 透過 HTTP API 操作已經在執行的 Agent Org：交辦工作、開卡、追蹤進度、處理封鎖的卡片。只在使用者要你「使用」它時讀；要啟動或排除問題請改讀 run-agent-org，要改程式請改讀 develop-agent-org。
---

# 用 API 操作 Agent Org

你是 Agent Org 外面的 agent。它有自己的 AI 職位會寫程式、跑檢查並合併，你負責把工作講清楚、看結果。

## 開始前

- 需要**網址**（預設 `http://127.0.0.1:8766`）和**存取權杖**。權杖由使用者在網頁的「設定 → 外部 agent」建立後交給你。沒有就請使用者建立，不要自己產生，也不要去讀 runtime 目錄。
- 每個請求都帶 `Authorization: Bearer <權杖>`。權杖不要寫進檔案、commit 或卡片內容。
- 完整的端點與欄位在 `GET /api/v1/openapi.json`（不用權杖），以它為準。

## 流程

1. **先看現況**：`GET /api/v1/status` 有可用的專案與職位 ID、進行中與封鎖的卡片，以及派工是否暫停。
2. **交辦**，二選一：
   - 你已經知道要做什麼：`POST /api/v1/cards`。一張卡是一個職位在一個專案裡的一個成果。執行的 AI 只看得到卡片內容，所以背景、限制和檔案位置都要寫進 `description`，`acceptance` 要寫成可以檢查的條件。填 `paths` 可以讓不相關的卡同時進行。
   - 需要先規劃或拆解：`POST /api/v1/messages`，用一般的話告訴調度助理，再用 `GET /api/v1/messages/{turn}?wait=60` 等回覆與它開的卡片。這是使用者也看得到的同一段對話。
3. **等結果**：`GET /api/v1/cards/{id}?wait=60`。時間到還沒完成就再送一次，不要密集輪詢。
   - `done`：看 `result` 與 `merged_sha`。
   - `blocked`：看 `blocked_reason`。你能解決就用 `POST /api/v1/cards/{id}/unblock` 附上 `note` 說明下一次該怎麼做；需要使用者決定的，轉告使用者。

## 界線

- 核准職位、選擇模型、登入、建立權杖和管理執行資料只有使用者能做，API 沒有這些功能。需要時請使用者在網頁操作。
- 暫停派工、停止對話會影響使用者正在進行的工作，沒有使用者的要求不要做。
- 你的每次寫入都會以權杖名稱記在使用者的操作紀錄裡。
- 回應是 4xx 時，`error` 會說明原因。`401` 是權杖無效或已撤銷，請使用者處理；對話的 `409` 是上一輪還沒結束，等它完成再送。
