# k3s 部署（`https://tigernaxo.com/ai/`）

## 1. 準備 `.env`（本機不進 Git）

```bash
cp .env.example .env
# 編輯 .env，設定 ORG_ADMIN_USER（預設 admin）與強密碼 ORG_ADMIN_PASSWORD
```

## 2. 建置映像並推到 registry（或在 k3s 節點上建置 / import）

> 若要在 Pod 內使用 `codex` / `claude` / `agy`，請先在 `Dockerfile` 補上對應 CLI 安裝步驟。

```bash
docker build -t agent-org:latest .
# 方式 A：推送到自己的 registry 後更新 k8s/deployment.yaml 的 image
# 方式 B：直接匯入 k3s 節點（透過 SSH）
docker save agent-org:latest | ssh <k3s-host> sudo k3s ctr images import -
```

## 3. 建立 namespace 與 Secret（從 `.env` 匯入密碼）

```bash
kubectl apply -f k8s/namespace.yaml
kubectl -n agent-org create secret generic agent-org-secret \
  --from-env-file=.env \
  --dry-run=client -o yaml | kubectl apply -f -
```

## 4. 部署

確認 `k8s/ingress.yaml` 的 TLS `secretName`（或 cert-manager ClusterIssuer）符合你的叢集設定後：

```bash
kubectl apply -k k8s/
kubectl -n agent-org rollout status deploy/agent-org
```

## 5. 登入 AI CLI 與放入專案

```bash
# 登入 CLI（憑證保存在 agent-org-home PVC）
kubectl -n agent-org exec -it deploy/agent-org -- org login claude

# 把目標專案 clone 到 /workspace（保存在 agent-org-workspace PVC），之後在網頁登記為 /workspace/<repo>
kubectl -n agent-org exec -it deploy/agent-org -- git clone <repo-url> /workspace/<repo>
```

開啟 `https://tigernaxo.com/ai/`，使用 `.env` 設定的 `admin` 與密碼登入即可。
