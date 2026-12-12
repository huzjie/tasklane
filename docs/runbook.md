# 值班手册

五个典型故障。每条按「现象 → 定位 → 处置 → 预防」写。
定位命令都是可以直接复制的。

---

## 故障 1：任务堆积，working 数量一直涨

**现象**

```
tasklane list --state TASK_STATE_WORKING | wc -l   # 持续增长
tasklane doctor                                    # 「working 超时任务」> 0
```

**定位**

```bash
# 1. 先看有没有活着的 worker 在续租
tasklane doctor | grep -E "活动租约|过期租约"

# 2. 看某个任务卡在哪一步
tasklane show <task_id> --events | tail -20

# 3. 看它的租约是谁的、什么时候到期
sqlite3 tasklane.db "SELECT task_id, lease_owner, expires_at, heartbeat_at
                     FROM leases ORDER BY expires_at LIMIT 10;"
```

三种典型原因：

| 证据 | 原因 | 处置 |
|---|---|---|
| `活动租约 = 0` 且任务停在 WORKING | 没有 worker 在跑 | 起 worker：`tasklane worker --workers 4` |
| 租约 owner 全是同一个 id，heartbeat 不更新 | 那个 worker 假死 | 杀掉它；租约过期后会被自动接管 |
| 事件链最后一条是 `status: handler 开始执行`，之后没了 | handler 卡在不检查 deadline 的循环里 | 见故障 5 |

**处置**

```bash
tasklane worker --workers 4 --drain    # 先把积压吃掉
tasklane doctor                         # 确认过期租约被清理
```

**预防**

- `worker --workers` 数量 ≥ CPU 核数的一半
- handler 里凡是循环都必须调 `ctx.check_deadline()`
- 监控 `tasks{state="working"}` 的增长速率，而不是绝对值

---

## 故障 2：租约风暴（同一任务被反复抢占）

**现象**

事件链里同一个任务出现大量 `claimed`，`attempts` 一路涨到上限。

**定位**

```bash
tasklane show <task_id> --events | grep -c claimed
sqlite3 tasklane.db "SELECT data_json FROM task_events
                     WHERE task_id='<id>' AND event_type='retried'
                     ORDER BY seq DESC LIMIT 5;"
```

如果看到大量 `LeaseLost`，说明两个 worker 在互相抢。
根因通常是 **`lease_seconds` 小于单任务实际耗时**——任务还没跑完
租约就过期了，另一个 worker 抢过去，第一个跑完发现自己租约丢了。

**处置**

```yaml
# configs/presets/server.yaml
runtime:
  lease_seconds: 120        # 必须 >> 单任务 p99 耗时
  heartbeat_interval: 20    # 必须 < lease_seconds / 2
```

`heartbeat_interval < lease_seconds / 2` 是硬要求：留一半余量给
一次心跳丢失。心跳线程本身也可能卡住。

**预防**

`doctor` 里有一项「租约抖动」：统计最近一小时每个任务的 `claimed` 次数，
超过 3 次就报警。

---

## 故障 3：`database is locked`

**现象**

日志里出现 `sqlite3.OperationalError: database is locked`，
任务大量进 failed 或 retry。

**定位**

```bash
# 1. 确认 WAL 开着
tasklane doctor | grep journal_mode          # 必须是 WAL

# 2. 看有没有别的进程占着
lsof tasklane.db 2>/dev/null || handle64 tasklane.db

# 3. 看是不是事务开太久
sqlite3 tasklane.db "PRAGMA wal_checkpoint(TRUNCATE);"
```

三种原因：

1. **没开 WAL**：默认 journal 是 DELETE，读写互斥
2. **`busy_timeout` 太短**：默认 5s，高并发下不够
3. **长时间事务**：handler 在事务里做了网络请求

**处置**

第 1、2 种改配置。第 3 种是设计错误——**事务里绝不能做慢操作**。
`store/` 的每个方法都是独立短事务，就是为了避免这种写法。

**预防**

```yaml
store:
  busy_timeout: 10000        # 10s
  wal_autocheckpoint: 1000
```

另外：`tasklane db:checkpoint` 可以手工触发一次 WAL 合并，
长时间高写入后跑一下能让文件变小。

---

## 故障 4：产物目录暴涨

**现象**

磁盘使用量一周涨几十 GB。

**定位**

```bash
du -sh data/blobs
sqlite3 tasklane.db "SELECT COUNT(*), SUM(size)/1024/1024 AS mb FROM artifacts;"
sqlite3 tasklane.db "SELECT name, COUNT(*) c, SUM(size)/1024 AS kb
                     FROM artifacts GROUP BY name ORDER BY kb DESC LIMIT 10;"
```

**关键问题：产物有没有去重？**

```bash
sqlite3 tasklane.db "SELECT COUNT(*) AS total,
                            COUNT(DISTINCT sha256) AS uniq FROM artifacts;"
```

如果 `total` 远大于 `uniq`，说明有大量重复；如果差不多，说明
是真的在产新内容（通常是某个 handler 把大文件当产物了）。

**处置**

```bash
tasklane gc --dry-run              # 先看会删什么，一定要先 dry-run
tasklane gc --older-than 30d       # 30 天前的产物
tasklane vacuum
```

**预防**

- 大产物（>1MB）不要内联进库，走 `ref_path` 外置
- `doctor` 有「超大内联产物」一项：>64KiB 的内联会拖慢备份与轮询
- 定期 `tasklane ops export` 归档老任务，然后 `gc`

---

## 故障 5：任务挂起超过 24 小时没人答

**现象**

`doctor` 报「长时间挂起任务 > 0」。

**定位**

```bash
tasklane list --state TASK_STATE_INPUT_REQUIRED | head
tasklane show <id> | grep -A5 pending_input
```

**处置**

要看清楚**是谁的责任**：

| pending_input 内容 | 责任方 | 处置 |
|---|---|---|
| 问用户的问题 | 用户 / 前端 | 前端补发提醒；超期则 cancel |
| 问用户 OAuth 授权 | 用户的账号 | 同上 |
| 问内部的另一个服务 | **设计错误** | 这类等待不该用 input_required |

最后一行值得展开：`input_required` 是**等人**，不是**等系统**。
等下游系统的正确做法是在 handler 里同步等 + 超时重试，
或者拆成两个任务 + 事件驱动。用 `input_required` 等系统，
一旦那个系统没人管，任务就永久挂着。

**预防**

```yaml
runtime:
  paused_ttl_hours: 24        # 超期自动 cancel 或转人工队列
```

另外前端要显示「这个任务在等什么」，而不是只显示「处理中」。
`pending_input.message` 就是给这个用的——写清楚"请填写收货地址"，
而不是"需要更多信息"。

---

## 应急总表

```bash
tasklane doctor                                  # 永远先跑这个
tasklane list --state TASK_STATE_WORKING         # 在跑的
tasklane list --state TASK_STATE_INPUT_REQUIRED  # 等人的
tasklane show <id> --events                      # 单任务全貌
tasklane replay <id>                             # 验证确定性
tasklane gc --dry-run                            # 永远先 dry-run
tasklane bench                                   # 基准对比
```

**一条经验**：先看 `doctor` 的 20 项，比翻日志快十倍。
它存在的唯一目的就是把"排查"变成"读一行结论"。
