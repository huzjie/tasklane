# 为什么这样设计

这份文档记录三个关键取舍的**完整推演过程**，包括被否掉的方案为什么不行。
ADR（`adr/`）记的是"决定了什么"，这里记的是"当时怎么想的"——后者
在半年后有人想改设计时更有用。

---

## 一、为什么不用 Postgres

第一反应一定是"任务队列当然用 Postgres + `SELECT FOR UPDATE SKIP LOCKED`"。
这是对的——如果你已经有 Postgres 的话。

问题在于这个项目的定位：它是**别人系统里的基础设施层**。
引入 Postgres 意味着使用者要多运维一个数据库实例、多一套备份策略、
多一层连接池配置、多一个"数据库连不上"的故障模式。

而它真实要承载的量级是：单机每秒几十到几百个任务，总量几十万条。
这个量级下 SQLite（WAL 模式）的写入性能完全够用，读更是无压力
（WAL 让读不阻塞写，这是轮询客户端不会拖慢 worker 的关键）。

代价是明确的：**不能水平扩展 worker**。承认这一点，并在 README 里
写清楚，比假装能扩展好。真要扩展时，路径也是清楚的——把 `store/`
换掉，`contract/` 和 `runtime/` 一行不动。这是分层设计换来的。

> 顺带一个坑：SQLite 的 `RETURNING` 子句要 3.35+。`claim_due` 用了它
> （`UPDATE ... RETURNING task_id` 一条语句完成抢占 + 返回）。低版本
> 要有 fallback（`SELECT` + 逐条 CAS UPDATE），`doctor` 会检查版本。

---

## 二、为什么是确定性重放

### 被否掉的方案 A：序列化调用栈

挂起时把整个 Python 调用栈 pickle 下来，恢复时 unpickle。
理论优美，实际不可行：

- Python 的 frame 对象不可 pickle（含 C 层状态、生成器、文件句柄）
- 即便用 `dill` 之类的库做，函数代码变一行，旧栈就废了——**没法滚动发布**
- 依赖版本升级（比如 `requests` 2.x → 3.x）会让旧栈反序列化后行为不同

最关键的是：它把「能不能恢复」和「代码有没有改动」绑在一起。
一个需要长期运行的编排系统，代码是必然会改的。

### 被否掉的方案 B：持久化状态机

handler 写成显式的状态机，每个状态一个函数，中间结果全部落库。

这个方案能跑，但把复杂度推给了使用者：写一个 30 行的业务逻辑，
要拆成 6 个状态、7 个跳转、一张状态表。而大多数任务并不需要这种粒度。

### 选择的方案：从头重放

```python
def ship_order(ctx):
    if not ctx.task.input.get("address"):     # ← 重放时这里会再判一次，
        ctx.request_input(...)                 #    此时已有 address，跳过

    receipt = ctx.effect("charge:X", pay)      # ← 重放时命中缓存，不执行
    
    ctx.add_artifact(...)                      # ← 重放时会再调一次，
    return {...}                               #    但产物是内容寻址的，重复无害
```

关键洞察：**绝大多数副作用都可以被幂等化**。
- 调用第三方 API → 传幂等键（这是支付行业的标配）
- 写数据库 → `INSERT OR REPLACE` / 条件更新
- 写文件 → 内容寻址（同内容同路径）
- 发消息 → 带 message_id 去重

剩下真正不能幂等化的（第三方不支持幂等键的支付接口），
就靠 `critical` 的写前日志来兜底：宁可失败，也不赌。

代价说清楚：**handler 必须可重入**。这是对使用者的一条硬要求，
写进提示词模板（README §6 模板 A 第 3、4 条）就是为了让 AI 也守这条。

---

## 三、为什么 `requestState` 用 HMAC 而不是 JWS

A2A 规范里，`requestState` 是"不透明令牌，由服务端解释"。规范没说怎么密封。

### 可选方案

| 方案 | 优点 | 问题 |
|---|---|---|
| 不密封（明文 JSON） | 最简单 | **客户端可任意篡改**，审批环节能被跳过 |
| 服务端存会话 | 客户端拿到的是随机 ID | 违反"服务端无状态"，崩了就丢 |
| JWS（RS256） | 标准、可验签 | 标准库无 RSA，破零依赖承诺 |
| **HMAC-SHA256** | 标准库有、防篡改、零依赖 | 密钥需多进程共享；不提供机密性 |

选 HMAC。理由：这里要防的是**篡改**，不是**机密性**——内容本来就是
客户端自己给的答案，加密没有意义。而 JWS 的"可验签"优势在
单服务场景下用不上（对称密钥就够了）。

实现：

```python
body_b64 = b64url(json.dumps(payload, sort_keys=True, ensure_ascii=False))
ts_b64   = b64url(str(int(time.time())))
sig      = b64url(hmac.new(key, body_b64 + b"." + ts_b64, sha256).digest()[:16])
token    = body_b64 + b"." + ts_b64 + b"." + sig
```

三个细节：
1. **签名覆盖时间戳**。否则攻击者可以改时间戳来绕过 TTL。
2. **`sort_keys=True` + `ensure_ascii=False`**。前者让字典顺序无关，
   后者避免中文被转成 `\u90e8\u7f72`（字节数差 4 倍，签名对不上）。
3. **`compare_digest` 而不是 `==`**。避免时序攻击。

不做的：不做重放防护（同一个 `requestState` 用两次）。原因是
`requestState` 只是恢复现场用的，重复恢复最多让任务重跑一次，
而 effect 的缓存会挡住副作用。加 nonce 表会让 GC 变复杂，收益不划算。

---

## 四、为什么分开 `critical` 和 `best_effort`

`effect` 的两个分支差别不只是"先记和后记"，而是**崩溃时怎么办**：

```
critical:
    journal.put(key, "begin")
    result = fn()
    journal.put(key, key, "done", value=result)
    
    重放时看到 "begin" 但没有 "done" → 不确定 → 拒绝重跑，判失败

best_effort:
    result = fn()
    journal.put(key, "done", value=result)
    
    重放时没有记录 → 再执行一次（无害）
```

`critical` 走"不确定就失败"这条路，是因为**赌错的代价不对称**：
- 判失败：人工介入一次，成本是几分钟
- 赌赢了：省几分钟
- 赌输了：重复扣款 / 重复删除，成本是事故

这条规则的镜像在别处也成立：GC 默认 `dry-run`（该删没删只多占几 MB，
该留删了会摧毁回滚能力）、`must` 约束允许超预算（丢约束比超预算危险）。
**同一个原则在三个地方以不同形式出现**——这是设计不是巧合。

---

## 五、为什么事件表复用存 effect 日志

effect 日志本可以单独建一张表。选择复用 `task_events.data_json` 的理由：

- 省一次 schema 迁移（这个项目的迁移是手写的，每次都要写 idempotent 的 DDL）
- 事件表本来就要按 `task_id` 查、按 `seq` 排序，effect 日志的访问模式完全一致
- 排查时"事件链"和"effect 记录"在同一个视图里，一眼能对上时间

代价：查询要按 `message` 前缀过滤（`effect:`），没有专用索引。
在几十万条量级下 `(task_id, seq)` 索引已经把范围缩到单个任务，
前缀过滤是内存里的字符串比较，可以接受。

> 如果哪天 effect 数量涨到单任务上千条，就该拆表了。
> 现在不拆，是因为**过早优化会换来更多需要维护的东西**。
