# 监控指标

`GET /metrics` 输出 Prometheus 文本格式（`# HELP` / `# TYPE` + `name{label} value`），
零依赖手写，不引 `prometheus_client`。

> **实现现状（以代码为准）**：当前 `tasklane/gateway/router.py` 的 `metrics_endpoint`
> 实际暴露三个指标族——
> `tasklane_tasks{state}`（gauge，各状态任务数）、
> `tasklane_uptime_seconds`（gauge，进程时长）、
> `tasklane_events_total{name}`（counter，网关内部命名计数，如
> `http_rpc_total` / `http_a2a_total` / `mcp_tool_failures_total` / `a2a_message_stream_total` 等）。
> 下表是**监控的设计目标集**，部分指标（耗时 summary、backlog、db_size 等）需在
> runtime/store 侧补充采集后才会出现在 `/metrics`；抓取与告警可按"已实现的三族"先行接入，
> 其余待实现后再启用对应规则。

---

## 任务计数

| 指标 | 类型 | 含义 | 告警建议 |
|---|---|---|---|
| `tasklane_tasks_total{state="..."}` | gauge | 各状态任务数 | `working` 连续 10 分钟增长 → P2 |
| `tasklane_tasks_created_total` | counter | 累计提交数 | 突增 3 倍 → P3（可能是客户端重试风暴） |
| `tasklane_tasks_completed_total` | counter | 累计完成数 | — |
| `tasklane_tasks_failed_total` | counter | 累计失败数 | 5 分钟内 > 10 → P2 |
| `tasklane_tasks_paused_total` | counter | 累计进入暂停次数 | — |

**为什么 `working` 的告警要看增长率而不是绝对值**：稳态下总有任务在跑，
绝对值本来就不该是 0。有意义的是"堆积"——增长速率持续大于完成速率。

---

## 执行耗时

| 指标 | 类型 | 含义 | 告警建议 |
|---|---|---|---|
| `tasklane_task_duration_seconds{quantile="0.5"}` | summary | 单任务耗时中位数 | — |
| `tasklane_task_duration_seconds{quantile="0.95"}` | summary | p95 | > 60s → P3 |
| `tasklane_task_duration_seconds{quantile="0.99"}` | summary | p99 | 用它来定 `lease_seconds` |
| `tasklane_handler_seconds{kind="..."}` | summary | 按 handler 分 | 某个 kind 独高 → 查那个 handler |

**p99 是 `lease_seconds` 的下限依据。** 设得比 p99 小，
就会出现"任务还没跑完租约就过期"的租约风暴（见 runbook 故障 2）。

---

## 队列与并发

| 指标 | 类型 | 含义 | 告警建议 |
|---|---|---|---|
| `tasklane_claim_seconds` | summary | `claim_due` 耗时 | p95 > 100ms → 库锁竞争 |
| `tasklane_inflight{lane="..."}` | gauge | 各道在跑数 | 持续等于上限 → 需要加 worker 或提并发 |
| `tasklane_lane_capacity{lane="..."}` | gauge | 各道并发上限 | 配置值，用于算饱和度 |
| `tasklane_backlog` | gauge | 可被抢占但未跑的任务数 | > 100 持续 5 分钟 → P2 |

---

## 重试与失败

| 指标 | 类型 | 含义 | 告警建议 |
|---|---|---|---|
| `tasklane_retries_total` | counter | 累计重试次数 | 增速 > 完成数 → 下游有问题 |
| `tasklane_deadletters_total` | counter | 进死信数 | > 0 → P2，逐条看 |
| `tasklane_lease_lost_total` | counter | 租约丢失次数 | 1 小时内 > 3 → P2（租约太短或 worker 假死） |
| `tasklane_lease_claims_total{task="..."}` | counter | 单任务被抢次数 | 同一任务 > 3 → 租约风暴 |

---

## HTTP 层

| 指标 | 类型 | 含义 | 告警建议 |
|---|---|---|---|
| `tasklane_http_requests_total{path,status}` | counter | 请求数 | 4xx 占比 > 20% → 客户端有问题 |
| `tasklane_http_duration_seconds{path}` | summary | 处理耗时 | `/rpc` p95 > 500ms → P3 |
| `tasklane_http_body_rejected_total` | counter | 超大 body 被拒数 | > 0 → 可能被探测 |

---

## 存储

| 指标 | 类型 | 含义 | 告警建议 |
|---|---|---|---|
| `tasklane_db_size_bytes` | gauge | 库文件大小 | 周增长 > 2GB → 查产物 |
| `tasklane_artifacts_bytes` | gauge | 产物总字节 | 同上 |
| `tasklane_events_total` | gauge | 事件表行数 | 单任务 > 500 → 该 prune 了 |
| `tasklane_wal_size_bytes` | gauge | WAL 文件大小 | 持续 > 100MB → checkpoint 失败 |

---

## 指标设计的两条原则

**① 只暴露能行动的指标。** 每个指标都要能回答"看到这个数字我做什么"。
`tasklane_gc_runs_total` 这种纯粹记录性的指标不进 `/metrics`——
它只会稀释真正需要看的信号。

**② 标签基数必须可控。** 不要给指标加 `task_id` 标签，
那会让基数爆炸（百万任务 = 百万时间序列）。需要按任务维度看时，
用 `tasklane show <id>` 或 `inspect_db.py`，那是排查工具不是监控。

---

## 最小可用告警集

只有四条。其余都是噪音，会让人对告警脱敏。

```yaml
- alert: TaskBacklogGrowing
  expr: delta(tasklane_backlog[10m]) > 50
  for: 10m
  severity: P2

- alert: HighFailureRate
  expr: rate(tasklane_tasks_failed_total[5m]) > 0.2
  severity: P2

- alert: LeaseStorm
  expr: rate(tasklane_lease_lost_total[1h]) > 3
  severity: P2

- alert: DeadLetter
  expr: increase(tasklane_deadletters_total[10m]) > 0
  severity: P2
```

注意四条都是 **P2 而不是 P1**：这套系统设计上"坏得比较慢"——
任务不会丢，只会堆积。用 P1 会把人半夜叫起来处理一个可以早上再看的事，
代价是一周后所有人开始忽略告警。
