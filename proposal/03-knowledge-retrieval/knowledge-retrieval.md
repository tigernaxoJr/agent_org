# 修訂提案 03：知識檢索（任務歷史與組織經驗）

- 狀態：已採納（2026-12-20）。結論寫入 `doc/agent-org-bootstrap/retrieval.md`，以及 `board.md`（卡片欄位、`lesson`、`retrieval` 紀錄）、`roles.md`、`repo-structure.md`、主檔。
- 日期：2026-12-20
- 修訂對象：`doc/agent-org-bootstrap/`（`board.md`、`roles.md`、`repo-structure.md`，以及新增細節檔 `retrieval.md`）
- 相關提案：提案 01 §5（上下文包）、提案 02 §5（讀取 API）

---

## 0. 背景

組織運作一段時間後，會累積任務歷史與審查結果。如果職位無法查到這些內容，就會一再開出類似的卡、一再犯同樣的錯。本提案設計一套本機檔案系統上的檢索機制，以及給職位使用的工具。

結論先講：**先用全文檢索，量測後再加向量檢索；Phase 1 不做檢索，只讓資料之後能被索引。**

## 1. 原則

1. **索引是衍生資料，不是事實的來源**：被索引的內容一定先存在於看板或 artifact；索引壞了可以整個重建。定位與 session 表相同，所以與 `state.db` 分開存放。
2. **檢索在開卡時做一次，結果寫進卡片**：orchestrator 開卡時檢索，把相關卡片與教訓寫進卡片的上下文。執行者不必重查；同一張卡重跑時看到的上下文一樣，可以追溯。
3. **檢索要留紀錄**：執行者自己查詢時，run log 記下查詢、回傳的 id 與索引版本，事後才能還原它看到什麼。
4. **不放進固定開頭**：檢索結果每次不同，只能放在 prompt 的變動部分，否則快取失效。
5. **兩步取用**：搜尋只回傳 id 與一行摘要；需要細節再取完整內容。最省 token。
6. **本機、供應商中立**：索引與 embedding 都在本機，不佔各家 CLI 的額度，資料也不外流。
7. **遵守範圍**：只回傳該職位有權看的專案與路徑。

## 2. 檢索哪些資料

| 資料 | 價值 | 處理方式 |
|---|---|---|
| **組織經驗**（審查產出的教訓、決策紀錄） | 最高：避免同樣的錯一犯再犯 | 本提案的主要對象。前提是有人寫：見第 3 節 |
| **任務歷史**（卡片、審查結果、打回原因、交接摘要） | 高：「做過類似的嗎？常在哪裡失敗？」 | 本提案的主要對象 |
| 程式碼 | 結構性問題（誰呼叫了 X）向量檢索不如 code graph | **不放進這個索引**，交給提案 01 §5 的確定性程式碼索引 |
| 規格與職位包 | 低：內容少，固定開頭已涵蓋 | 職位多到 capability 標籤配不準時，再對 registry 做語意比對（`find_roles`） |

## 3. Phase 1：讓資料之後能被索引

沒有資料，檢索就沒有意義。Phase 1 只做這件事：讓卡片與審查結果帶著結構化欄位。

**卡片**（完成或轉 `blocked` 時由 Runner 補齊）：

```yaml
project: <目標 repo 或專案 id>   # 檢索範圍過濾用
role_id: backend-dev
scope:
  paths: [src/billing/**]
labels: [billing, retry]
outcome: done                    # done | blocked
rejections:                      # 每次打回的原因摘要
  - "未處理冪等鍵重複的情況"
```

**審查結果加上 `lesson`**（被打回時必填，通過時可選）：

```yaml
lesson:
  summary: "付款重試必須帶冪等鍵，否則重送會重複扣款"
  applies_to:
    paths: [src/billing/**]
    labels: [billing, retry]
  source_card: T-0123
```

教訓由審查者（自動檢查之外的審查職位或人類）撰寫，一兩句話，寫的是「下次要注意什麼」，不是這次錯在哪一行。

## 4. 索引

### 4.1 儲存

- 位置：`<runtime_root>/index/knowledge.db`（SQLite，與 `state.db` 分開；可整個刪除重建）。
- Phase 2：**FTS5 全文檢索** + 中繼資料欄位（`project`、`role_id`、`paths`、`labels`、`outcome`、時間）做條件過濾。
- 量測後：加 **sqlite-vec** 向量欄位，與 FTS5 做混合檢索。同一個檔案，不必換資料庫。
- 備選：資料量很大時改用 LanceDB（嵌入式、檔案型的向量庫）。

**中文斷詞要特別處理**：內容以繁體中文為主，FTS5 預設的 `unicode61` 分詞器不會切中文詞。可選：

- FTS5 的 `trigram` 分詞器（不需額外套件，支援任意子字串比對；索引較大）。
- 寫入前先用中文斷詞器切詞，再交給 FTS5。

建議先用 `trigram`，量測召回品質後再決定（待驗證）。

### 4.2 文件單位

| 文件類型 | 一份文件的內容 |
|---|---|
| `card` | 標題、目標、驗收標準、結果、打回原因摘要 |
| `lesson` | 教訓摘要與適用範圍 |
| `handoff` | 交接摘要（session 輪替時產生，見 `session.md`） |
| `decision` | 決策紀錄（提案採納結論等） |

每份文件都帶 `source`（看板或 artifact 的路徑與版本），取完整內容時依此讀回原始檔案。

### 4.3 更新

由 Runner 的無 LLM 腳本負責，觸發時機：

- 卡片轉 `done` 或 `blocked`。
- 審查產出 `lesson`。
- 交接摘要寫入。

另提供 `org index rebuild` 從看板與 artifact 全量重建。索引有 `index_version`（重建時遞增），寫進檢索紀錄。

## 5. 工具（以 MCP 提供）

| 工具 | 回傳 | 主要使用者 |
|---|---|---|
| `search_history(query, filters, k)` | 相似卡片：id、標題、結果、打回原因一行摘要 | orchestrator、審查者 |
| `search_lessons(query, paths, labels, k)` | 相關教訓：id、摘要、適用範圍 | orchestrator、執行職位 |
| `get_card(id)` | 卡片完整內容與歷史 | 所有職位 |
| `get_artifact(path, range)` | artifact 的指定片段 | 所有職位 |
| `find_roles(需求描述)` | 語意比對 registry（Phase 2 以後，職位多時才需要） | orchestrator |

- `filters` 可用 `project`、`role_id`、`paths`、`labels`、`outcome`、`since`。
- 回傳一律精簡，例如：

  ```text
  T-0123  done     付款重試加冪等鍵         rejected 1x: 未處理冪等鍵重複
  T-0098  blocked  退款流程重構             rejected 3x: 測試環境無法模擬金流回呼
  ```

- 職位能用哪些工具，照現有規則由 `role.yaml` 的 `tools.allow` 控制。
- `project` 過濾由工具端強制套用（依卡片所屬專案），不交給職位自行決定。

## 6. 使用流程

1. **orchestrator 開卡時**：用 `search_history` 與 `search_lessons` 查相關內容，把結果寫進卡片：

   ```yaml
   context:
     related_cards: [T-0123, T-0098]
     lessons:
       - id: L-0042
         summary: "付款重試必須帶冪等鍵"
   ```

   這就是提案 01 §5 上下文包的一部分。

2. **Runner 組 prompt**：把卡片中的教訓摘要放進變動部分；相關卡片只列 id，執行者需要時再用 `get_card` 取。
3. **執行者**：遇到卡片沒涵蓋的問題時，可以自己查；每次查詢記進 run log：

   ```yaml
   retrieval:
     - tool: search_lessons
       query: "重試 冪等"
       returned: [L-0042, L-0051]
       index_version: 7
   ```

## 7. 量測與啟用條件

**何時從 Phase 1 進到 Phase 2（開始做全文檢索）**，出現任一訊號即可：

- orchestrator 常開出與歷史卡片高度相似的卡。
- 同一類原因的打回一再出現（可用 `rejections` 的關鍵字粗略統計）。
- 卡片數量多到人工翻找不實際。

**檢索上線後要量測**：

| 指標 | 意義 |
|---|---|
| 引用率 | 檢索回傳的項目，有多少被執行者實際取用（`get_card`）或在產出中提及 |
| 重複打回率 | 有教訓可查之後，同類原因的打回是否減少 |
| 探索 token | 提案 01 §7 的「探索階段」token 是否下降 |

**何時加向量檢索**：全文檢索明顯漏掉語意相近但用詞不同的內容（例如抽樣檢查時，人工判斷相關的卡沒被找到）。

## 8. 階段

| 階段 | 內容 |
|---|---|
| Phase 1 | 不做檢索；卡片補 `project`、`labels`、`outcome`、`rejections`；審查結果加 `lesson` |
| Phase 2 | `knowledge.db`（FTS5 trigram）、Runner 增量更新與全量重建、`search_history`、`search_lessons`、`get_card`、`get_artifact`；orchestrator 開卡時檢索並寫進卡片 |
| 量測後 | sqlite-vec 與本機 embedding 做混合檢索；`find_roles` |

## 9. 採納後要修改的文件

- 新增 `doc/agent-org-bootstrap/retrieval.md`：本提案第 1、4、5、6 節的結論。
- `board.md`：卡片欄位（`project`、`labels`、`outcome`、`rejections`、`context.related_cards`、`context.lessons`）、審查結果的 `lesson`、run log 的 `retrieval`。
- `roles.md`：`tools.allow` 可用的檢索工具。
- `repo-structure.md`：runtime 增加 `index/`。
- 主檔：組成表增加「知識檢索」一列；Phase 1 清單加上「卡片與審查結果的結構化欄位」。

## 10. 待驗證

- FTS5 `trigram` 分詞器對繁體中文的召回品質，以及與中文斷詞器方案的比較。
- sqlite-vec 在 Windows 上的安裝與執行。
- 本機 embedding 模型的選擇：必須支援中文；在 CPU 上的速度與索引大小。
- 檢索結果寫進卡片後的 token 成本（多少筆、多長的摘要才划算）。
