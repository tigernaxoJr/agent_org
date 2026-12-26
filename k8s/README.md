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

## 3. 同步原始碼到 `/app`

等 Pod 進入 `Running` 後，將專案檔打包傳進 `/app`（啟動腳本會自動執行 `uv sync --frozen --no-dev` 並啟動 `org start`）：

```bash
# 更新程式後重新同步並重啟
tar --exclude='__pycache__' --exclude='runner/settings.db*' -czf /tmp/app.tar.gz \
  pyproject.toml uv.lock src schemas org-skills roles runner
POD=$(kubectl -n agent-org get pod -l app=agent-org -o jsonpath='{.items[0].metadata.name}')
kubectl -n agent-org cp /tmp/app.tar.gz "$POD:/tmp/app.tar.gz"
kubectl -n agent-org exec "$POD" -- sh -c "tar -xzf /tmp/app.tar.gz -C /app && rm -f /tmp/app.tar.gz"
kubectl -n agent-org rollout restart deploy/agent-org
```

## 4. 在網頁 UI 完成 CLI 登入與專案登記

`initContainer`（`install-clis`）會在首次啟動時自動把 Node.js 22、`codex` 與 `claude` 安裝到持久化的 `/home/org/.local`（後續重啟直接略過）。

開啟 `https://home.tigernaxo.com/ai/`，使用 `admin` 與 Secret 設定的密碼登入後，即可全部從網頁操作：
- **登入 CLI**：到「帳號與額度」頁（或首次使用引導）按「登入」，再依畫面開啟官方驗證頁。Codex 使用一般瀏覽器登入。完成官方授權後，即使瀏覽器顯示本機頁面無法連線，也可複製網址列的完整網址，貼回 Agent Org 並點「完成登入」。
- **加入專案**：到「專案」頁直接貼上 Git 儲存庫網址（例如 `https://github.com/owner/repo.git`），系統會自動 `git clone` 到 `/workspace/<id>` 並偵測分支與指令。
