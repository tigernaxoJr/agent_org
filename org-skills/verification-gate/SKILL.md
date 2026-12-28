---
name: verification-gate
description: 完成卡片前的自我檢查與提交格式：執行專案的測試與 lint 指令、逐條對照驗收標準、提交 outcome 與變更摘要、何時寫 lesson。準備提交結果前使用。
---

# 驗收關卡

你**不能**自行把卡片標為 `done`。你提交結果，Runner 會再執行一次檢查，必要時由獨立審查者審；通過才是 `done`，沒通過就打回。自我檢查的目的是不要浪費一次打回。

## 提交前自我檢查

依序做，任何一步失敗就修好再重來，不要帶著失敗提交：

1. **跑專案檢查指令**：提示裡「Checks of this project」列出這個專案的 `test` 與 `lint`。在你的 worktree 實際執行，記下指令與結果。不要自己編指令，也不要只跑一部分來讓它變綠。
2. **逐條對照驗收標準**：卡片的每一條都要有證據（指令輸出、檔案路徑、行為說明）。無法驗證的條目要直說，不要略過。
3. **檢查範圍**：`git diff --stat` 只包含卡片 `scope.paths` 內的檔案；沒有多餘檔案、除錯碼、秘密（見 `git-workflow`）。
4. **查教訓**：卡片 `context.lessons` 列的每一條，確認你的變更沒有違反。

指令在沙盒裡跑不起來（找不到程式、沒有網路）時：不要修改檢查指令，也不要跳過測試。在摘要寫明哪些沒跑與原因，結果照樣填 `done`，Runner 會在沙盒外重跑。與你的變更無關的既有失敗也寫進摘要；它讓這張卡無法完成、又不在 `scope.paths` 內時，才填 `blocked`。

## 提交格式

用看板 MCP 的提交結果工具，內容簡短、可被機器與審查者讀：

```yaml
outcome: done              # done：認為已滿足所有驗收標準；blocked：做不下去
summary: |                 # 變更摘要：3～6 行，做了什麼、改了哪些檔案
  付款重試改為帶冪等鍵；新增 tests/billing/test_retry.py。
checks:
  - {cmd: "uv run pytest tests/billing", result: pass}
  - {cmd: "uv run ruff check src/billing", result: pass}
criteria:                  # 對照卡片驗收標準，一條一行
  - {item: "重試帶冪等鍵", evidence: "src/billing/retry.py:42；新測試覆蓋"}
artifacts: [artifacts/T-0123/report.md]   # 有產出才填
blocked_reason: ""         # outcome 為 blocked 時必填：卡在哪、需要人做什麼
lesson: null               # 見下
```

- `outcome: done` 只代表你認為完成，最終狀態由 Runner 判定。
- 失敗要誠實：自己的變更讓檢查失敗時，不得提交 `outcome: done`。
- 不改專案的卡（查資料、審查、跑測試）交的是回報：完整答案寫在 `summary`，需要人看的檔案列在 `artifacts`，其他改動不會保留。這種卡如實回報「測試沒過」也是 `done`。
- 回報不要貼整份 log；只放結論與失敗的關鍵行。

## 什麼時候寫 lesson

只在值得下次避免時寫，一兩句「下次要注意什麼」，不要流水帳：

- 這張卡**曾被打回**（`retry_count` > 0，看 `rejections`），你修好後，寫出根因與預防方式。
- 你踩到卡片與 `context.lessons` 都沒提到的坑（隱性限制、容易誤用的 API）。
- 沒有新發現就留 `null`，不要湊數。

```yaml
lesson:
  summary: "付款重試必須帶冪等鍵，否則重送會重複扣款"
  applies_to: {paths: [src/billing/**], labels: [billing, retry]}
  source_card: T-0123
```

## 被打回後重做

先讀 `rejections` 最新一條，只處理它指出的問題，同時重跑整套檢查（修一處可能壞另一處），再提交。
