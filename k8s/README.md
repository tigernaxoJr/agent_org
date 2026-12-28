# k3s 部署（`https://home.tigernaxo.com/ai/`）

## 1. 建立 Namespace 與 Secret（設定 `admin` 密碼）

```bash
kubectl apply -f k8s/namespace.yaml
kubectl -n agent-org create secret generic agent-org-secret \
  --from-literal=ORG_ADMIN_USER=admin \
  --from-literal=ORG_ADMIN_PASSWORD='<你的強密碼>' \
  --dry-run=client -o yaml | kubectl apply -f -
```

## 2. 部署資源（使用官方 `uv` 映像，免 Docker daemon）

```bash
kubectl apply -k k8s/
```

Ingress 已整合 k3s 預設的 Traefik（`/ai` → `/ai/` 轉址與去前綴）以及 `cert-manager` 的 `letsencrypt-dns` 自動 TLS。

## 3. 部署程式

更新既有部署時，在 repo 根目錄執行：

```powershell
uv run --no-sync python k8s/deploy.py
```

工具使用目前 `kubectl` context 的 `agent-org` Deployment。部署來源是 Git 已追蹤檔案的工作區內容，新程式檔先納入暫存即可。工具會等待任務及對話收尾、同步程式、重啟並驗證健康狀態及檔案校驗碼。程式附的職位會一起更新。`/data` 裡你新增或修改的職位、本機設定、執行資料，以及 `/workspace` 的專案都會保留。

- 加 `--check` 可預覽會更新的檔案。
- 驗證失敗時會嘗試還原程式。部署中斷後，等 Pod 可連線再加 `--recover` 還原。

首次安裝時，等 Pod 進入 `Running` 後，在一小時內將已版控的初始檔案傳進 `/app`（超過時間 Pod 會重新啟動，再傳即可）。啟動腳本會自動安裝依賴並啟動服務，之後 Pod 才會顯示 `Ready`。

```bash
git archive --format=tar.gz -o /tmp/app.tar.gz HEAD \
  pyproject.toml uv.lock src schemas org-skills roles runner
POD=$(kubectl -n agent-org get pod -l app=agent-org -o jsonpath='{.items[0].metadata.name}')
kubectl -n agent-org cp /tmp/app.tar.gz "$POD:/tmp/app.tar.gz"
kubectl -n agent-org exec "$POD" -- sh -c "tar -xzf /tmp/app.tar.gz -C /app && rm -f /tmp/app.tar.gz"
```

## 4. 在網頁 UI 完成 CLI 登入與專案登記

`initContainer`（`install-clis`）會在首次啟動時自動把 Node.js 22、`codex`、`claude` 與 `agy` 安裝到持久化的 `/home/org/.local`（後續重啟直接略過）。

開啟 `https://home.tigernaxo.com/ai/`，使用 `admin` 與 Secret 設定的密碼登入後，即可全部從網頁操作：
- **登入 CLI**：到「帳號與額度」頁（或首次使用引導）按「登入」，再依畫面開啟官方驗證頁。Codex 使用一般瀏覽器登入。完成官方授權後，即使瀏覽器顯示本機頁面無法連線，也可複製網址列的完整網址，貼回 Agent Org 並點「完成登入」。
- **建立專案**：首次引導可直接在 `/workspace/<專案代號>` 建立空白專案並啟用本機版本控制。日後可從「設定 → 專案管理」匯入現有專案，或為個別專案設定遠端伺服器。
