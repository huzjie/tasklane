# tasklane 部署手册

本文覆盖五种落地路径：**本地裸跑 / Docker / Docker Compose / Kubernetes / systemd**。
每种都尽量给出"最小可跑命令"，最后附常见故障排查。

> 前置认知：tasklane 是**单机编排层**，核心存储是**单文件 SQLite**。这不是缺陷，
> 而是为了"离线可跑、零依赖"的取舍。它决定了部署时最重要的一条铁律：
> **所有需要在同一份任务数据上协作的进程，必须指向同一个 `.db` 文件。**

---

## 0. 通用准备

- Python **3.8 ~ 3.13**，无需安装任何第三方包。
- 装好即用：
  ```bash
  pip install -e .           # 开发；或 pip install . 生产
  tasklane version           # 确认版本
  tasklane doctor --db ./tasklane.db   # 体检：迁移能否过、库结构对不对
  ```

命令速查：

| 目的 | 命令 |
| --- | --- |
| 看版本 | `tasklane version` |
| 体检 | `tasklane doctor --db <path>` |
| 起网关 | `tasklane serve --host 0.0.0.0 --port 8787 --db <path>` |
| 起 worker | `tasklane worker --workers 4 --lane default --db <path>` |
| 提交任务 | `tasklane task submit <kind> --input '{"k":"v"}' --wait` |
| 导出/导入 | `tasklane ops export --out bundle.json` / `tasklane ops import bundle.json` |

---

## 1. 本地裸跑（开发/调试）

```bash
# 终端 A：网关（会自动建库 + 迁移）
tasklane serve --db ./tasklane.db --port 8787

# 终端 B：worker（指向**同一个** --db）
tasklane worker --workers 4 --db ./tasklane.db

# 终端 C：提交一个任务并等待结果
tasklane task submit hello --input '{"name":"world"}' --wait
curl -s localhost:8787/metrics | head
```

要点：A、B 两条命令的 `--db` 必须**完全一致**，否则 worker 看不到网关提交的任务。

---

## 2. Docker（单容器）

```bash
# 在仓库根目录构建（Dockerfile 在 deploy/，但构建上下文需要根目录的 tasklane/）
docker build -f deploy/Dockerfile -t tasklane:1.0.0 .

# 起网关，把数据卷挂到宿主机 ./data
docker run -d --name tasklane-api \
  -p 8787:8787 \
  -v "$PWD/data:/data" \
  -e TASKLANE_STATE_KEY="$(openssl rand -hex 32)" \
  tasklane:1.0.0 serve --host 0.0.0.0 --port 8787 --db /data/tasklane.db

# 另起一个 worker，挂**同一个** ./data
docker run -d --name tasklane-worker \
  -v "$PWD/data:/data" \
  tasklane:1.0.0 worker --workers 4 --db /data/tasklane.db

docker exec tasklane-api python -m tasklane doctor --db /data/tasklane.db
```

镜像特性：非 root（uid 10001）、`/data` 为数据卷、内置 `HEALTHCHECK` 打 `/healthz`。

---

## 3. Docker Compose（推荐单机方案）

```bash
cd deploy
cp .env.example .env          # 改 TASKLANE_STATE_KEY
docker compose -f docker-compose.yml up --build

# 叠加监控（Prometheus + Grafana）
docker compose -f docker-compose.yml -f docker-compose.observability.yml up --build
# Grafana: http://localhost:3000  Prometheus: http://localhost:9090
```

compose 里 api 与 worker 共享 `./data` 卷、worker `depends_on: api(healthy)`，
保证"库先建好、worker 后启动"。

---

## 4. Kubernetes

### 4.1 纯清单（kustomize）

```bash
# 先构建并推送镜像到你的 registry，并改 kustomization 的 images.newTag
kubectl apply -k deploy/k8s

kubectl -n tasklane get pods,pvc,svc
kubectl -n tasklane port-forward svc/tasklane-api 8787:8787
curl localhost:8787/healthz
```

关键约束（务必读 `deploy/k8s/deployment-worker.yaml` 顶部注释）：
- worker 用 **`Recreate`** + **`ReadWriteOnce`** PVC。SQLite 单写者，**不能**用 RollingUpdate，
  否则滚动时会瞬间起两个 pod 抢同一块卷。
- HPA 默认 `minReplicas=1`：在 RWO 下扩到多副本会因卷不能跨节点挂载而卡住。要真正多副本，
  必须换 `ReadWriteMany`（NFS/CephFS）并自担文件锁语义。

### 4.2 Helm

```bash
helm install tasklane deploy/helm \
  --namespace tasklane --create-namespace \
  --set image.repository=<registry>/tasklane \
  --set secrets.stateKey=$(openssl rand -hex 32) \
  --set ingress.enabled=true --set ingress.hosts[0].host=tasklane.example.com

helm test  # 若启用了 test hook
```

`values.yaml` 已默认把 Ingress 的 `proxy-buffering` 关掉、`proxy-read-timeout` 拉长——
SSE 能实时推送的前提。

---

## 5. systemd（裸机/VM 常驻）

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin tasklane
sudo install -d -o tasklane -g tasklane /var/lib/tasklane
sudo install -d -o tasklane -g tasklane /etc/tasklane

# 放密钥（别写进 unit 文件）
echo 'TASKLANE_STATE_KEY='"$(openssl rand -hex 32)" | sudo tee /etc/tasklane/api.env

sudo cp deploy/systemd/tasklane-api.service deploy/systemd/tasklane-worker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tasklane-api tasklane-worker
sudo systemctl status tasklane-api
journalctl -u tasklane-worker -f
```

unit 已启用 `NoNewPrivileges`、`PrivateTmp`、`ProtectSystem=strict`，只用 `ReadWritePaths` 放行
`/var/lib/tasklane`。若换库路径，记得同步改 unit 里的 `ReadWritePaths` 与 `Environment`。

> 已有 nginx 时，把 `deploy/nginx/tasklane.conf` 放进 `/etc/nginx/conf.d/` 反代即可；
> 或直接用 supervisor：`deploy/supervisor/tasklane.conf`。systemd / supervisor 二选一。

---

## 6. 常见故障排查

### 6.1 数据库被锁（`database is locked` / `STORE_ERROR`）

- **现象**：提交或 worker 推进时报 `database is locked`，甚至 500。
- **定位**：
  ```bash
  python tools/inspect_db.py --db /data/tasklane.db        # 看是否有长事务/大 WAL
  ls -lh /data/tasklane.db*                                 # 关注 .db-wal 是否异常膨胀
  ```
- **处置**：确认没有别的进程（另一个 worker / 手动 sqlite3 / 备份脚本）在长时间占用写锁；
  `busy_timeout` 默认 5s，瞬时争用会自动重试。持续锁多半是**两个进程指向不同库路径却又互相干扰**，
  或某处开了事务没提交。
- **根因预防**：始终让 api/worker 指向同一个库；不要用 `ATTACH`/长事务；定期 `tasklane ops vacuum`。

### 6.2 端口被占用（`Address already in use`）

- **定位**：`ss -ltnp | grep 8787` 或 Windows `netstat -ano | findstr 8787`。
- **处置**：杀掉旧进程，或 `--port` 换端口（网关端口不要写死成 8787 依赖）。
- **根因预防**：CI/测试用 `--port 0` 让内核分配；生产用固定端口并配 systemd `Restart`。

### 6.3 SSE 不推送 / 前端"卡住"

- **现象**：`message/stream` 或 `/tasks/{id}/events` 建立后长时间收不到事件。
- **定位**：绕过反代直连网关 `curl -N http://127.0.0.1:8787/tasks/<id>/events`；
  若直连能吐、经反代不吐 → 就是代理缓冲问题。
- **处置**：在 nginx/ingress 关闭 `proxy_buffering`、设置 `proxy_read_timeout` 足够长
  （见 `deploy/nginx/tasklane.conf` 与 Helm ingress 注释）。
- **根因预防**：把"SSE 必须关缓冲"写进部署模板默认值（本项目已默认）。

### 6.4 租约抖动（任务被反复抢占 / `LEASE_LOST`）

- **现象**：任务状态在 working 之间来回跳，日志里 `LEASE_LOST` 频发。
- **定位**：`tasklane task show <id> --events` 看租约建立/过期时间线；
  `python tools/inspect_db.py --db <path>` 看 `leases` 表是否有大量过期行。
- **处置**：确认机器时钟同步（NTP）；确认 worker 没有因 GC/负载导致心跳超时；
  适当调大租约时长与心跳间隔。
- **根因预防**：租约 + fencing token 是防"脑裂写"的核心（见 ADR 0007）；
  多 worker 必须共享同一库，且各自 worker 数别超过实际并发能力。

更多排障剧本见 `docs/runbook.md`，指标含义与告警阈值见 `docs/metrics.md`。
