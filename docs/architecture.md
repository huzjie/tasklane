# 架构

## 分层

```
gateway/   协议适配：HTTP 路由、JSON-RPC、MCP 语义、A2A 语义、SSE、鉴权
   │        职责：把外部协议翻译成 runtime 的调用；把 runtime 结果翻译回协议信封
   ▼
runtime/   执行：handler 注册、worker 循环、执行上下文、副作用重放、重试、分道
   │        职责：一个任务从抢占到终结的完整生命周期
   ▼
store/     持久化：任务行、事件流、产物、租约、幂等键
   │        职责：所有 SQL；所有并发控制（CAS / 事务）
   ▼
contract/  契约：状态机、Part 校验、数据模型、信封、ID、预算
            职责：纯数据与纯函数，零 IO、零时间、零随机
```

**依赖只能向下，且只能依赖直接下层。** `contract` 不知道 `store` 存在。
这条纪律的回报：`contract/` 整个包可以被穷举单测，测试里不需要任何 mock。

## 各层的关键职责边界

### contract —— 唯一的"真理源"

状态迁移合法性与 Part 成员互斥规则只在这里定义一次。
gateway 校验 Part、runtime 校验状态、store 落库前校验，都调同一套函数。
写两遍的后果是两边漂移——gateway 放过了、store 拒了，排查时不知道信谁。

`contract` 不 import `time` / `random` / `os`。时间一律由调用方传入
（`now_iso()` 之外没有 `datetime.now()`）。这让「同一份输入两次调用
逐字节相同」成为可测试的性质。

### store —— 所有 SQL 都在这里

外面看不到一条 SQL。好处是：
- 换数据库时改动范围有界（`store/` + `migrations/`）
- 注入面收敛到一处（所有值走 `?` 绑定，只有表名/列名/排序字段拼接，
  而它们来自白名单）
- 事务边界显式（`atomic(db)` 上下文管理器，嵌套降级 SAVEPOINT）

**一个刻意的设计**：`TaskRepo.transition()` 只改状态、**不写事件**。
事件由调用方在同一事务边界里显式 `events.append()`。
这样"改了状态但事件没写进去"就不可能发生。代价是调用方多写一行。

### runtime —— 生命周期

```
claim_due  →  leases.acquire  →  events(CLAIMED)
   ↓
_prepare: 暂停恢复合并输入 / SUBMITTED→WORKING（两次都要写事件）
   ↓
bump_attempts（超限 → FAILED）
   ↓
middleware.before → invoke(handler) → middleware.after
   ↓
_apply_result:
   completed      → 产物落库 + output + events(COMPLETED)
   input_required → pending + 密封 state + 交还租约 + events(INPUT_REQUESTED)
   failed         → 可重试则回 WORKING + events(RETRIED)
                    不可重试则 FAILED + events(FAILED)
   ↓
leases.release（暂停时也要 release）
```

中间任何一步抛 `LeaseLost` → 立刻 return，**不写任何东西**。

### gateway —— 协议翻译

MCP 与 A2A 有两个同名的 `tasks/get`，但返回结构完全不同。所以
`Gateway` 持有**两个独立的 Router**，靠 URL 路径（`/rpc` vs `/a2a`）分流。

`tools/call` 是否返回任务句柄，由**服务端**判断：
- handler 声明了长预算（`budget.max_seconds > 5`）→ 任务化
- 客户端声明了 `io.modelcontextprotocol/tasks` 能力 → 才可以任务化
- 否则同步跑完直接返回（避免一个简单查询退化成一整套轮询循环）

## 数据流：一次完整往返

```
客户端                    gateway              runtime             store
  │                         │                     │                 │
  ├─ tools/call ───────────▶│                     │                 │
  │                         ├─ 能力握手            │                 │
  │                         ├─ Part/Schema 校验    │                 │
  │                         ├─ Dispatcher.submit ────────────────▶ │ INSERT
  │◀── resultType:"task" ───┤                     │                 │
  │                         │                     │                 │
  │                         │        worker.run_once()              │
  │                         │                     ├─ claim_due ────▶│ CAS
  │                         │                     ├─ handler 跑     │
  │                         │                     │   └ request_input → 抛异常
  │                         │                     ├─ 密封 state     │
  │                         │                     └─ release ─────▶│
  │                         │                     │                 │
  ├─ tools/call(带答案) ───▶│                     │                 │
  │                         ├─ open_request_state  │                 │
  │                         │  （验签 + TTL）      │                 │
  │                         │                     ├─ handler 重跑   │
  │                         │                     │   └ effect 命中缓存
  │                         │                     │   └ 真正扣款一次
  │                         │                     ├─ 产物落库 ─────▶│ CAS
  │◀── resultType:"complete"│                     │                 │
```

## 并发模型

- **worker 之间**：靠 `claim_due` 的单条 CAS UPDATE 互斥，靠租约 TTL 处理崩溃
- **同一进程内多线程**：`Database` 用单连接 + `RLock` 串行化
  （省 fd，代价是并发度受限——单机场景够用）
- **读写并发**：WAL 模式下读不阻塞写。这是轮询客户端不至于拖慢 worker 的关键
- **HTTP**：`ThreadingHTTPServer` + `daemon_threads`，请求之间无共享可变状态

## 失败模式与对应设计

| 失败 | 症状 | 对应设计 |
|---|---|---|
| worker 崩溃 | 任务停在 WORKING，租约过期 | `claim_due` 覆盖过期租约 |
| worker 假死 | 同上，但它还活着 | fencing token 阻止它写库 |
| 下游抖动 | handler 抛异常 | 指数退避 + 抖动重试 |
| 客户端断线 | 不知道任务还在不在 | 任务持久化，凭 taskId 继续查 |
| 客户端重试 | 可能提交两次 | 幂等键 |
| 恢复时重放 | 副作用执行两遍 | ReplayGuard + 内容寻址产物 |
| 崩在 effect 中间 | 不确定做没做 | 写前日志 + 判失败 |
| 恶意大 body | OOM | `MAX_BODY` 上限 |
| 篡改 requestState | 跳过审批 | HMAC 密封 + TTL |
