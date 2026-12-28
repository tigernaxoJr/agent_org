# 知識檢索：任務歷史與組織經驗

回到主文件：[agent-org-bootstrap.md](agent-org-bootstrap.md)

設計來源：[提案 03](../../proposal/03-knowledge-retrieval/knowledge-retrieval.md)。

讓職位能查到過去的任務與教訓，避免一再開出類似的卡、一再犯同樣的錯。**Phase 1 不做檢索，只讓資料之後能被索引；Phase 2 先用全文檢索，量測後再加向量檢索。**

## 原則

1. **索引是衍生資料，不是事實的來源**：被索引的內容一定先存在於看板或 artifact；索引可以整個刪除重建。與 `state.db` 分開存放。
2. **檢索在開卡時做一次，結果寫進卡片**：執行者不必重查；同一張卡重跑時看到的上下文一樣，可以追溯。
3. **檢索要留紀錄**：執行者自己查詢時，run log 記下查詢、回傳的 id 與索引版本。
4. **不放進固定開頭**：檢索結果只放在 prompt 的變動部分，否則快取失效。
5. **兩步取用**：搜尋只回傳 id 與一行摘要；需要細節再取完整內容。
6. **本機、供應商中立**：索引與 embedding 都在本機，不佔各家 CLI 的額度，資料也不外流。
7. **遵守範圍**：工具端依卡片所屬專案強制過濾，不交給職位自行決定。

## 檢索對象

| 資料 | 處理 |
|---|---|
| 組織經驗（審查產出的教訓、決策紀錄） | 主要對象 |
| 任務歷史（卡片、審查結果、打回原因、交接摘要） | 主要對象 |
| 程式碼 | **不放進這個索引**；結構性問題交給確定性的程式碼索引 |
| 規格與職位包 | 職位多到 capability 標籤配不準時，再對 registry 做語意比對 |

## Phase 1：讓資料可被索引

卡片與審查結果帶上結構化欄位（欄位定義見 [board.md](board.md#卡片欄位)）：

- 卡片：`project`、`labels`（開卡時填）；`retry_count`、`rejections`、`outcome`（由 Runner 維護）。
- 審查結果：`lesson`，被打回時必填，執行本身失敗（例如逾時）時除外。由審查者撰寫一兩句話，寫「下次要注意什麼」，不是這次錯在哪一行。

## 索引（Phase 2）

- 位置：`<runtime_root>/index/knowledge.db`（SQLite），可整個刪除重建。
- 先用 **FTS5 全文檢索** + 中繼資料欄位（`project`、`role_id`、`paths`、`labels`、`outcome`、時間）做條件過濾。
- **中文斷詞**：內容以繁體中文為主，FTS5 預設分詞器不會切中文詞。先用 FTS5 的 `trigram` 分詞器，量測召回品質後再決定是否改用中文斷詞器（待驗證）。
- **比對方式**：查詢依空白與標點拆成詞，任一詞符合就算找到；整句也當成一個詞，所以整句相同的通常排在前面。中文連續文字超過三個字時再切成重疊的三字片段；兩個字的詞改用子字串比對，排在三字以上的結果之後。其餘依 bm25 排序，最多回傳 `k` 筆。
- 量測後再加 **sqlite-vec** 與本機 embedding（必須支援中文）做混合檢索；資料量很大時改用 LanceDB。
- 文件單位：`card`（標題、目標、驗收標準、結果、打回原因）、`lesson`、`handoff`（交接摘要）、`decision`。每份帶 `source`，取完整內容時讀回原始檔案。
- 更新：由 Runner 的無 LLM 腳本在卡片轉 `done` / `blocked`、產出 `lesson`、寫入交接摘要時增量更新；Runner 維護時補上人工完成及預算封鎖的任務；`org index rebuild` 全量重建並遞增 `index_version`。

## 工具（以 MCP 提供）

| 工具 | 回傳 | 主要使用者 |
|---|---|---|
| `search_history(query, filters, k)` | 相似卡片：id、標題、結果、打回原因一行摘要 | orchestrator、審查者 |
| `search_lessons(query, paths, labels, k)` | 相關教訓：id、摘要、適用範圍 | orchestrator、執行職位 |
| `get_card(id)` | 卡片完整內容與歷史 | 所有職位 |
| `list_cards(state, project, limit)` | 看板現況：`total` 與每張卡的 id、標題、狀態、專案、職位、等待或封鎖原因。省略 `state` 時不含已完成的卡，最多 100 張 | orchestrator |
| `get_artifact(path, range)` | artifact 的指定片段 | 所有職位 |
| `find_roles(需求描述)` | 語意比對 registry（職位多時才需要） | orchestrator |

`filters` 可用 `project`、`role_id`、`paths`、`labels`、`outcome`、`since`。職位能用哪些工具由 `role.yaml` 的 `tools.allow` 控制。

工具箱的技能與工具也用同一套全文檢索（trigram），比對名稱、說明與路徑。項目少，因此每次查詢時在記憶體建索引，不使用向量（見 [roles.md](roles.md)）。

## 使用流程

1. **orchestrator 開卡時**：用 `search_history`、`search_lessons` 查詢，把結果寫進卡片的 `context.related_cards` 與 `context.lessons`。
2. **Runner 組 prompt**：教訓摘要放進變動部分；相關卡片只列 id，執行者需要時再用 `get_card` 取。
3. **執行者**：遇到卡片沒涵蓋的問題時可以自己查；每次查詢記進 run log 的 `retrieval`。

## 啟用條件與量測

**從 Phase 1 進到 Phase 2**，出現任一訊號即可：orchestrator 常開出與歷史卡片高度相似的卡；同類原因的打回一再出現；卡片多到人工翻找不實際。

**上線後量測**：

| 指標 | 意義 |
|---|---|
| 引用率 | 檢索回傳的項目，有多少被實際取用或在產出中提及 |
| 重複打回率 | 有教訓可查之後，同類原因的打回是否減少 |
| 探索 token | 執行時「下第一個修改之前」的 token 是否下降 |

**何時加向量檢索**：全文檢索明顯漏掉語意相近但用詞不同的內容（抽樣檢查時，人工判斷相關的卡沒被找到）。
