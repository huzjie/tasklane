# tasklane

**可恢复的长任务编排层。** 零依赖、纯 Python 标准库、单文件 SQLite。

把「一次请求-响应」升级成 **提交 → 后台推进 → 挂起等人 → 恢复 → 交付产物**。
同一套内核同时说 MCP Tasks 扩展与 A2A v1.0 两种协议。

```
python -m tasklane doctor          # 20 项体检
python -m tasklane serve --port 8787
python -m tasklane worker --workers 4
```

---

## §1 问题的形状

智能体开始"干活"之后，任务时长从毫秒变成分钟到小时。这不是量的变化，是**质的变化**——
同步 `tools/call` 的三个假设同时失效：

| 假设 | 现实 | 后果 |
|---|---|---|
| 请求会在几十秒内返回 | 一次 CI 流水线要 6 分钟 | 客户端超时，连接断了 |
| 一个任务只需要一次交互 | 第十步要花钱，得问人 | 要么写死权限弹窗，要么撞墙 |
| 失败就重试整个请求 | 前九步已经产生了副作用 | 删数据 / 付款被执行两遍 |

三件事指向同一个结论：**「任务」必须是一等公民**——有身份、有状态机、
有持久化、有可恢复的暂停态、有可解释的事件链。

而绝大多数实现停在了「加个 job_id 就算异步」这一步。本文档往下挖的，
是那条路上真正会出事的地方。

---

## §2 三条设计主线

### 主线一：暂停是可恢复态，不是失败

A2A v1.0 把任务状态规范成 9 个值，其中两个是**暂停**：

```
TASK_STATE_SUBMITTED ──▶ TASK_STATE_WORKING ──▶ TASK_STATE_COMPLETED
                              │  ▲
                              ▼  │
                  TASK_STATE_INPUT_REQUIRED      （等人答话）
                  TASK_STATE_AUTH_REQUIRED       （等 OAuth 授权）
                              │  ▲
                              ▼  │
                 TASK_STATE_FAILED / CANCELED / REJECTED  （终态，不可回退）
```

把它和 `FAILED` 混在一起的代价是具体的：用户答完话之后，
任务**没有第二次机会**——因为库里的状态已经是终态了，
worker 不会再捞它。这条规则在 `contract/state.py` 里被钉死成
`LEGAL_TRANSITIONS` 表，任何终态回退都直接抛 `ILLEGAL_TRANSITION`。

一个常被忽略的细节：`submitted` 是独立状态，不是 `working` 的一种。
它表达"还没开始"。所以 `rejected` 只能从 `submitted` 出发——跑起来之后再拒，
语义上应该走 `failed`。

### 主线二：确定性重放，而不是序列化 continuation

恢复执行时怎么办？两条路：

| 方案 | 做法 | 代价 |
|---|---|---|
| continuation | 挂起时把整个调用栈序列化，恢复时反序列化 | Python 做不了；即便能做，跨版本迁移会炸 |
| **确定性重放** | handler 从**头**重跑，靠密封令牌恢复现场 | handler 必须可重入 |

选后者。代价换来的是：服务端两次执行之间**不持有任何内存状态**。
进程崩了、扩容了、换机器了、滚动发布了，统统不影响。
代价也很明确——handler 里每一个副作用都必须被保护住。

保护的方式是 `ctx.effect()`：

```python
receipt = ctx.effect(
    "charge:%s" % order_id,          # key 必须由「稳定的输入」算出
    lambda: payment_api.charge(order_id),
    critical=True,                   # 花钱的动作标 critical
)
```

`critical` 走**写前日志**：先落一条 `begin`，执行，再落一条 `done`。
崩在中间的状态是「不确定」——这时候**拒绝重跑**，宁可判失败等人看，
也不能赌一把再扣一次。`best_effort` 相反：执行后记录，丢了只是重跑一次，
最多多花点时间。

> 这就是「代价不对称的地方，规则就要不对称」。
> 进度更新丢了的代价是体验差；重复扣款的代价是事故。

### 主线三：`requestState` 是客户端可控输入

暂停时服务端要告诉客户端"我在等什么"。这个上下文（`pending_input` +
已完成到哪一步）需要跨两次执行传递，而服务端不能存会话（见主线二）。
于是它被编码成 `requestState` 交给客户端保管，恢复时回传。

**关键：客户端传来的东西一律不可信。**

```python
# 错误做法：直接 json.loads 客户端回传的 state
state = json.loads(params["requestState"])     # ← 客户端可以改成任何东西

# 正确做法：HMAC 密封 + TTL
state = open_request_state(token, key, ttl_seconds=900)
```

`contract/envelope.py` 的实现是 `base64url(body) + "." + base64url(ts) + "." +
base64url(hmac_sha256[:16])`，校验时用 `hmac.compare_digest`。
没上 AES 不是因为懒——标准库没有对称加密，而这里要防的是**篡改**，
不是**机密性**（内容本来就是客户端自己给的答案），HMAC 够了。

不密封的后果非常具体：攻击者把 `{"stage": "need_city"}` 改成
`{"stage": "skip_approval"}`，你的审批环节就被跳过了。

---

## §3 四个必做对的地方

这一节是可以直接抄走的干货。每一条都对应一个**会静默失效**的坑。

### ① 抢任务必须是单条 CAS UPDATE

```sql
-- 正确：一条语句完成「检查 + 抢占」
UPDATE tasks
   SET lease_owner = ?, lease_expires_at = ?
 WHERE task_id = ?
   AND (lease_owner IS NULL OR lease_expires_at < ?)
```

```python
# 错误：先读后写
task = repo.get(task_id)
if task.lease_owner is None:            # ← 两个 worker 都会进这个分支
    task.lease_owner = worker_id
    repo.update(task)
```

SQLite 没有行锁，`BEGIN IMMEDIATE` 只锁写事务。先读后写在高并发下
必然出现两个 worker 同时跑同一个任务——**而且不报错**，只在副作用
被执行两遍的时候才会被发现。

状态迁移同理：`WHERE task_id = ? AND state = ?`，`rowcount == 0` 抛 `Conflict`。

> 验证方法：`tests/test_store.py::TransitionTests::test_concurrent_threads_only_one_wins`
> 起 8 个线程抢同一个任务，断言只有 1 个成功。这条测试跑不绿，说明你的 CAS 写错了。

### ② 租约必须带 fencing token

租约过期了，另一个 worker 接手。这时**旧 worker 可能还活着**（GC 卡了、
网络分区、机器假死），它回来 release 一下，就把新 worker 的锁放掉了。

```python
# acquire 返回 token
token = leases.acquire(task_id, "w1", ttl=30)

# release / heartbeat 必须校验 token
leases.release(task_id, "w1", token)     # token 不匹配 → 返回 False
```

更进一步：**每次写库前都要 fence 一次**。worker 在 `_fence()` 里
比对 token，不匹配立刻抛 `LeaseLost` 并放弃整段——绝不写库。
写一半再发现租约丢了，比一开始就不写危险得多。

### ③ 重试必须带抖动

```python
delay = min(max_delay, base * 2 ** (attempt - 1))
delay *= random.uniform(1 - jitter, 1 + jitter)   # ← 这一行不能省
```

不加抖动会发生什么：10 个 worker 同时因为下游 502 失败，
同时等 0.5s，同时重试，下游又被 10 个请求打一遍——**同步风暴**。
退避的意义是拉开时间差，没有抖动的退避只是把风暴推后了一轮。

另一半是「什么该重试」。这里的默认值是反着来的：

```python
# 契约层异常：表达「请求本身不成立」→ 不可重试
SpecError / NotFound / BudgetExceeded  → False

# handler 抛出的普通异常 → 默认可重试
RuntimeError / ValueError / OSError ... → True
```

为什么和直觉相反？`RuntimeError` 多半是外部依赖的问题（接口 502、
连接断了、临时文件被占）。误判可重试的代价是多跑一两轮；
误判不可重试的代价是一个本来能成的任务被判死刑。
代价不对称，所以默认值不保守。

### ④ 超大 body 必须有上限

```python
MAX_BODY = 8 * 1024 * 1024
if len(body) > MAX_BODY:
    return 413
```

不设上限就是一个**内存耗尽漏洞**——任何人发一个 2GB 的 JSON，
你的服务就 OOM 了。`gateway/http.py` 在读取前先看 `Content-Length`，
没有该头就流式读到上限为止。

> 验证：`tests/test_gateway.py::RobustnessTests::test_oversized_body_rejected`
> 发 9MB body，断言返回 413。

---

## §4 架构

```
                    ┌─────────────────────────────────────┐
   MCP / A2A 客户端 ─┤ gateway/  http · jsonrpc · mcp · a2a │
                    │           agentcard · sse · auth     │
                    └──────────────┬──────────────────────┘
                                   │  解析 / 能力握手 / Part 校验
                    ┌──────────────▼──────────────────────┐
                    │ runtime/  registry · worker          │
                    │           context · effects          │◀─ 你的 handler
                    │           retry · lanes · supervisor │
                    └──────────────┬──────────────────────┘
                                   │  CAS 抢占 / 租约 / 事件
                    ┌──────────────▼──────────────────────┐
                    │ store/    tasks · events · artifacts │
                    │           leases · idempotency       │
                    └──────────────┬──────────────────────┘
                                   │
                             SQLite（WAL）
                                   │
                    ┌──────────────▼──────────────────────┐
                    │ contract/ 纯数据与纯函数（零 IO）     │
                    │  state · part · task · envelope · ids│
                    └─────────────────────────────────────┘
```

**依赖只能向下。** `contract` 不知道 `store` 存在，`store` 不知道 `runtime` 存在。
这条纪律的回报是 `contract/` 整个包都能被穷举单测——它没有 IO、没有时间、
没有随机（`now_iso()` 只接受显式时间参数）。

### 数据流：一个会暂停的任务

```
t0  客户端 POST /rpc  tools/call("ship_order", {...})
       └─▶ Dispatcher.submit() → 建 TaskView(SUBMITTED) → 返回 taskId

t1  worker.run_once()
       ├─ CAS 抢占 → lease_token
       ├─ SUBMITTED → WORKING（写事件）
       ├─ handler 执行到 ctx.request_input() → 抛 InputRequiredError
       ├─ 落 pending_input + 密封 requestState
       ├─ 交还租约（任务保留）
       └─ 返回 input_required_result

t2  客户端答完，POST /rpc  tools/call 带 inputResponses + requestState
       └─ open_request_state() 验签 + 验 TTL

t3  worker.run_once() 再次抢占
       ├─ handler 从**头**重跑
       ├─ 前面的 effect 命中 ReplayGuard → 直接返回缓存
       ├─ 这一次有了 address，走到扣款 → 真正执行一次
       ├─ 产物落库（内容寻址）
       └─ 返回 complete_result
```

---

## §5 快速开始

```bash
git clone <repo> && cd tasklane
pip install -e .                 # 零依赖，这步只为拿到 `tasklane` 命令

python examples/01_hello_task.py            # 30 秒看懂全流程
python examples/02_pause_and_resume.py      # 挂起→恢复→扣款只跑一次
python examples/03b_gateway_selftest.py     # 网关自检：7 项断言后退出
python examples/03_serve_http.py.demo       # 起常驻网关手动 curl（.demo 后缀防误跑）
python examples/04_multi_worker.py          # 5 worker / 60 任务 / 0 重复
python examples/05_explain_and_doctor.py    # 从事件链回答「为什么失败」
python examples/06_idempotent_submit.py     # 同一请求提交两次只跑一次
python examples/07_background_worker.py     # 后台跑批 + 优雅关停
```

写一个 handler：

```python
from tasklane.runtime import Registry
from tasklane.contract import Part

reg = Registry()

@reg.register(
    "ship_order",
    input_schema={"type": "object",
                  "properties": {"order_id": {"type": "string"}},
                  "required": ["order_id"]},
)
def ship_order(ctx):
    if not ctx.task.input.get("address"):
        ctx.request_input(
            message="请填写收货地址",
            requested_schema={"type": "object",
                              "properties": {"address": {"type": "string"}},
                              "required": ["address"]},
        )

    receipt = ctx.effect("charge:%s" % ctx.task.input["order_id"],
                         lambda: charge(ctx.task.input["order_id"]),
                         critical=True)

    ctx.add_artifact("shipment.json",
                     parts=[Part.json_part({"receipt": receipt})])
    return {"receipt": receipt, "address": ctx.task.input["address"]}
```

---

## §6 直接可复制的提示词模板

如果你要让 AI 帮你**生成一个可恢复的长任务 handler**，这两段提示词
可以直接用。它们的作用不是让模型"写得像"，而是把上面那些坑变成硬约束。

### 模板 A：生成一个新 handler

```text
为一个 tasklane 项目写一个 handler，任务类型名 `{KIND}`。

硬约束（逐条遵守，不要自行简化）：
1. 函数签名必须是 `def {kind}(ctx)`，同步函数，返回 dict 作为 output。
2. 缺信息时**不要** return 错误、**不要**抛异常，必须调用
   `ctx.request_input(message=..., requested_schema=...)`。这是暂停，不是失败。
3. 任何会产生外部副作用的动作（写库、调支付、发消息、删文件）必须包进
   `ctx.effect("<稳定key>", fn, critical=<bool>)`。
   - 花钱 / 删除 / 改线上配置 → critical=True
   - 日志上报 / 指标打点 / 缓存预热 → critical=False
4. effect 的 key 只能由**稳定输入**算出，禁止用时间戳、随机数、内存地址。
   如果 key 里需要多个值，用 `ctx.fingerprint("name", arg1, arg2)`。
5. 进度更新用 `ctx.emit(message, progress=0.0~1.0)`，不要 print。
6. 交付物用 `ctx.add_artifact(name, parts=[Part.json_part(...)])`，
   不要自己 open() 写文件。
7. 全部中文注释，解释**为什么**这么做，不要复述代码。

最后额外输出一段「这个 handler 在什么情况下会被重放，以及重放时哪几行
会走缓存」，帮我校验 3、4 两条有没有写对。
```

### 模板 B：审一个已有的 handler

```text
审查下面这个 tasklane handler，只报**会导致重复副作用或任务永久卡死**的问题。

检查清单（逐条给结论，通过就写 PASS）：
1. 每个外部副作用是否都包在 ctx.effect() 里？漏掉一个就是重复执行。
2. critical 标记是否正确？花钱/删除类必须是 True。
3. effect 的 key 是否只由稳定输入构成？出现 time/random/uuid/自增计数就是错的。
4. 是否存在「靠 ctx.task.attempts 判断走到第几步」的写法？
   重放时 attempts 会变，这种判断会错位 —— 必须用 ctx.effect 的缓存值。
5. 缺信息的地方是 request_input 还是 return / raise？
   后者会让任务进终态，用户答完也没有第二次机会。
6. 有没有可能在 handler 里直接写文件 / 连数据库并准备回滚？
   重放时这些动作会再执行一遍。
7. 返回值是否可 JSON 序列化？（tuple / set / datetime 都不行）

对每个问题给出：行号、为什么错、具体改法。
不要给"建议考虑"这类模糊结论 —— 只报确定会出事的地方。
```

> 第 4 条特别值得留意：`if ctx.task.attempts < 2: do_step_a()`
> 看起来像"只做一次"，实际在暂停恢复时会错位——因为恢复会
> `bump_attempts`，第二次进来 `attempts` 已经是 2 了，
> 而 `step_a` 可能还没执行过。

---

## §7 CLI

```bash
tasklane doctor                          # 20 项体检（含 SQLite 版本、索引命中、孤儿数据）
tasklane list --state TASK_STATE_WORKING # 列出在跑的
tasklane show <id> --events              # 完整时间线
tasklane submit greet --input '{"city":"杭州"}' --wait
tasklane resume <id> --input '{"address":"..."}'
tasklane replay <id>                     # 按事件表重放，验证确定性
tasklane tools                           # 已注册的 handler 目录
tasklane worker --workers 4 --drain
tasklane serve --port 8787
tasklane bench                           # 吞吐基准
```

`doctor` 的价值在于把"排查"变成"读一行结论"：

```
✓ SQLite 版本  3.53.1（支持 RETURNING，claim_due 走单语句原子抢占）
✓ 索引命中     关键查询均使用索引（无 SCAN）
✓ 过期租约     0 条
△ handler 注册 0 个（网关能起来，但 tools/list 为空）
```

> 提醒项（△）和失败项（✗）分开：前者"能跑但不对"，后者"跑不起来"。
> 混在一起会让人对告警脱敏。

---

## §8 项目结构

```
tasklane/
├── tasklane/
│   ├── contract/     纯数据与纯函数，零 IO（state/part/task/envelope/ids/budget）
│   ├── store/        SQLite：schema/db/tasks/events/leases/artifacts/idempotency
│   ├── runtime/      worker/context/effects/retry/lanes/supervisor/scheduler/hooks
│   ├── gateway/      http/jsonrpc/rpc/mcp/a2a/agentcard/sse/auth
│   └── cli/          ui/main/cmd_task/cmd_run/cmd_ops/cmd_doctor
├── tests/            132 条单测与端到端（含并发抢任务、租约 fencing、超大 body）
├── examples/         7 个可直接跑的示例
├── adr/              16 条架构决策记录
├── configs/          主配置 + 6 份场景预设 + JSON Schema
├── deploy/           Docker / Compose / K8s / Helm / systemd / nginx / supervisor
├── docs/             architecture / why / runbook / threat-model / compat / metrics
├── tools/            loadgen / inspect_db / replay_task / migrate_check / export_bundle
└── .github/          CI（6 个 Python 版本 × 3 个 OS）/ release / CodeQL
```

---

## §9 已知边界

诚实写在这里，比藏在 issue 里好：

1. **单机。** SQLite 单写者。多副本 worker 必须共享同一个卷（K8s 里用
   `Recreate` 策略 + `RWO` PVC，不能用 `RollingUpdate`）。要真水平扩展，
   得把 `store/` 换成 Postgres——`contract/` 和 `runtime/` 不用动，
   这是分层带来的好处。
2. **软超时。** Python 杀不掉线程，`timeout.py` 只能设标志位让 handler
   自己 `check_deadline()` 退出。handler 里一个不检查的长循环能拖住整个 worker。
3. **事件表会涨。** 每个 effect 落两条记录。`gc` 命令做裁剪，但裁剪策略
   是「留最近 N 条」，不是「按时间归档」——后者需要外部存储，超出零依赖范围。
4. **`requestState` 用 HMAC 不是 JWS。** 多进程部署必须共享同一个 key。
   `worker.seal_key` 默认值是开发用的，生产必须换。

---

## §10 许可

Apache-2.0
