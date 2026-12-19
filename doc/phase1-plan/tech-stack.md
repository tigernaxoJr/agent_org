# 技術選型：Runner 用什麼語言

回到主文件：[phase1-plan.md](phase1-plan.md)

## 先講結論

建議 **Python**（用 `uv` 管理環境與相依套件）。Runner 的工作幾乎都在「等 CLI 跑完」：啟動子行程、等模型回應（數秒到數分鐘）、寫 SQLite。語言本身的效能不是瓶頸，選擇的重點是開發速度、SQLite 與 MCP 的支援、在 Windows 上少踩雷。

## 效能：差距存在，但對這個系統不重要

| | Python | TypeScript（Node） | Go | Rust |
|---|---|---|---|---|
| 常駐記憶體（約略） | 30–60 MB | 50–100 MB | 10–20 MB | 5–10 MB |
| 啟動時間 | 約 0.1–0.3 秒 | 約 0.1–0.3 秒 | 幾乎即時 | 幾乎即時 |
| 適合這個系統的併發模型 | asyncio 管理子行程，足夠 | 事件迴圈，足夠 | goroutine，很好 | async，很好但較複雜 |

對照：每個 codex 或 claude 行程本身就要數百 MB，模型回應要數秒到數分鐘。Runner 多幾十 MB、慢零點幾秒，在整體成本裡看不出來。

## 優缺點

| | 優點 | 缺點 |
|---|---|---|
| **Python** | 標準庫內建 `sqlite3`（含 FTS5），sqlite-vec 可直接載入；官方 MCP SDK 是一級支援；實驗腳本已經是 Python；寫腳本、解析 JSON 最快 | 要安裝執行環境（`uv` 可簡化）；型別檢查要另外加工具；網頁 UI 仍需另寫前端 |
| **TypeScript** | 官方 MCP SDK 是一級支援；之後的網頁 UI 可以同一種語言；型別系統好 | Windows 上原生 SQLite 套件（例如 better-sqlite3）常有編譯問題；內建的 `node:sqlite` 還不成熟 |
| **Go** | 單一執行檔、資源用量低、併發好寫 | MCP SDK 較晚出現；SQLite 走 cgo 或純 Go 移植，各有取捨；寫腳本型邏輯比較囉唆 |
| **Rust** | 最省資源；適合之後做成桌面 App（Tauri） | 開發速度最慢；對這個以 I/O 為主的系統是殺雞用牛刀 |

## 我比較有把握的語言

Python 與 TypeScript 都是我最熟、寫起來最不容易出錯的語言。這個專案選 Python 稍好：實驗已經用 Python，內建 SQLite 不必處理 Windows 編譯問題，而且照你的全域規則委派給 codex 時，它對 Python 也同樣熟悉。

## SQLite 要注意的地方

- 每個 CLI 執行時會各自啟動一個 MCP server 行程，所以**會有多個行程同時寫同一個 SQLite 檔**。
- 做法：開啟 WAL 模式、設定 `busy_timeout`、交易保持很短。看板的寫入量很小，這樣就足夠。
- 領單用單一交易完成（`UPDATE ... WHERE state='queued' AND id=? RETURNING`），確保同一張卡只會被一個 run 領走。
