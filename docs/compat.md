# 协议对照：MCP Tasks ↔ A2A v1.0

同一套内核说两种协议。这份表是翻译字典——**联调时对照它，比读两遍规范快**。

---

## 状态对照

| 语义 | A2A v1.0（SCREAMING） | MCP Tasks（lowercase） | 备注 |
|---|---|---|---|
| 刚提交，未开始 | `TASK_STATE_SUBMITTED` | `working` | MCP 没有 submitted 这一档 |
| 执行中 | `TASK_STATE_WORKING` | `working` | |
| 等人补充信息 | `TASK_STATE_INPUT_REQUIRED` | `input_required` | |
| 等用户授权 | `TASK_STATE_AUTH_REQUIRED` | `input_required` | **降维**：MCP 只有一档暂停 |
| 完成 | `TASK_STATE_COMPLETED` | `completed` | 终态 |
| 失败 | `TASK_STATE_FAILED` | `failed` | 终态 |
| 取消 | `TASK_STATE_CANCELED` | `cancelled` | 终态。注意 A2A 单 L，MCP 双 L |
| 拒绝 | `TASK_STATE_REJECTED` | `failed` | 终态。MCP 无对应档 |
| 零值占位 | `TASK_STATE_UNSPECIFIED` | — | **禁止**出现在运行时快照 |

**三条硬规则**

1. 库里统一存 **A2A 的 SCREAMING 值**。混入小写会让 SQL 过滤条件全部失配。
2. `auth_required` → `input_required` 是单向降维，反向**不许猜**
   （把 input 猜成 auth 会让客户端去要 OAuth 授权）。
3. 终态不可回退。`completed → working` 抛 `ILLEGAL_TRANSITION`。

---

## ID 对照

| 概念 | A2A | MCP | 本项目 |
|---|---|---|---|
| 一次具体委派 | `taskId` | `taskId` | `tasks.task_id` |
| 会话脉络 | `contextId` | — | `tasks.context_id` |
| 单条消息 | `messageId` | — | `messages.message_id` |
| 追踪 | `traceId`（惯例） | — | `tasks.trace_id` |
| 父任务 | — | — | `tasks.parent_task_id` |

**`taskId` 与 `contextId` 必须分离。** 同一 context 下可以多次委派
（"再帮我查一遍"），每次有独立 `taskId`——这样重试、审计、分布式追踪
都有干净的边界。混成一个，重试就变成"重新开一个会话"。

**长度上限**：A2A/MCP 都允许较长 ID，但 Claude Code 2.1.332 曾把
task ID 上限从 128 字符放宽到 1024。带签名/加密句柄的服务器要留意
这个边界。本项目生成 40 字符以内。

---

## 提交与轮询

| 动作 | MCP（JSON-RPC over `/rpc`） | A2A（`/a2a`） |
|---|---|---|
| 握手 | `initialize` | `GET /.well-known/agent-card.json` |
| 能力发现 | `server/discover` | Agent Card 的 `capabilities` |
| 工具列表 | `tools/list` | Agent Card 的 `skills` |
| 提交 | `tools/call` | `message/send` |
| 轮询 | `tasks/get` | `tasks/get`（**同名，结构不同**） |
| 取消 | `tasks/cancel` | `tasks/cancel` |
| 推送 | 通知（不推荐） | `message/stream`（SSE）/ pushNotificationConfig |

**同名不同构的处理**：`Gateway` 持有两个独立 Router，靠路径分流。
不要在同一个 handler 里 `if protocol == ...`——那会让两边字段互相污染。

---

## 结果信封

### MCP

```json
{
  "resultType": "complete",
  "taskId": "task_xxx",
  "status": { "state": "working" },
  "output": { ... },
  "artifacts": [ ... ]
}
```

`resultType` 三种取值，**客户端三种都要能接**：

| 值 | 含义 | 客户端动作 |
|---|---|---|
| `complete` | 已跑完 | 直接取 `output` |
| `task` | 转入后台 | 拿 `taskId` 去轮询 |
| `input_required` | 停下等人 | 展示 `inputRequests`，拿到答案后**重发原请求**并带上 `inputResponses` + 回显 `requestState` |

MCP 2026-07-28 起，`resultType` 成为每个 result 的必备字段
（缺省视为 `complete`，但新服务器必须显式标注）。

> 一个关键约束：**是否任务化由服务端决定**。
> 客户端只要声明过一次 `io.modelcontextprotocol/tasks` 能力，
> 之后不必给每个请求打标记。服务端判断会跑很久就返回任务句柄，
> 判断秒回就给普通结果。

### A2A

`message/send` 的返回值**可能是 Task，也可能是 Message**。
简单问题当场回复，耗时工作先返回任务。通用客户端必须识别两种形态。

```json
// Task 形态
{ "id": "task_xxx", "contextId": "ctx_yyy",
  "status": { "state": "TASK_STATE_WORKING" },
  "artifacts": [ ... ] }

// Message 形态
{ "messageId": "msg_zzz", "role": "agent",
  "parts": [{ "text": "..." }] }
```

---

## Part 契约（最容易踩的地方）

A2A v1.0 相对 v0.3 的**破坏性变更**：

| | v0.3 | v1.0 |
|---|---|---|
| 判别符 | `{"kind": "text", ...}` | **移除**，靠成员是否存在判断 |
| 成员 | 可多个共存 | **恰好一个**：`text` / `raw` / `url` / `data` |
| URL | 相对路径也行 | 必须绝对 `http(s)` |
| raw | 可为空 | 必须非空且是合法 base64 |

```python
# ❌ v0.3 写法，v1.0 会报错
{"kind": "text", "text": "摘要", "data": {"score": 95}}

# ✅ v1.0：拆成两个 Part
{"text": "摘要"}, {"data": {"score": 95}}
```

**为什么必须互斥**：允许共存会带来"以哪个为准"的歧义。
消费者不知道该渲染 `text` 还是 `data`，最后各实现一套规则，互操作失败。
强制互斥的代价是作者要多拆一次——一次性成本，换来长期确定性。

---

## 错误码对照

| 语义 | JSON-RPC 码 | HTTP | 可重试 |
|---|---|---|---|
| 解析失败 | `-32700` | 400 | 否 |
| 请求不合法 | `-32600` | 400 | 否 |
| 方法不存在 | `-32601` | 404 | 否 |
| 参数不合法 | `-32602` | 400 | 否 |
| 内部错误 | `-32603` | 500 | 视情况 |
| **缺少客户端能力** | `-32021` | 400 | 否 |
| 任务不存在 | `-32004` | 404 | 否 |
| 任务冲突（状态已变） | `-32009` | 409 | **是** |
| 未授权 | — | 401 | 否 |
| 无权限 | — | 403 | 否 |
| 请求体过大 | — | 413 | 否 |
| 限流 | — | 429 | **是** |

**错误必须可归因**：客户端要能分清「我错了」（4xx，别重试）
和「你错了」（5xx / retryable，可以退避重试）。混在一起，
客户端只能盲目重试，把一个用户输入错误放大成一场重试风暴。

---

## 何时用哪个

| 场景 | 建议 |
|---|---|
| 只是调一个工具，秒级返回 | MCP `tools/call` 同步（不要任务化） |
| 长任务（分钟~小时） | MCP `tools/call` → 任务句柄 |
| 跨组织 / 跨厂商的自治 Agent 协作 | A2A（`message/send` + 9 状态机） |
| 需要中途反问补充信息 | 两者都支持；A2A 更细（区分 auth） |
| 同进程里的子任务 | **都不要**，直接函数调用 |

最后一行值得强调：同进程拆三个小 Agent 然后架 A2A HTTP 服务，
是典型的过度工程。协议解决的是「陌生方协作」，不是「模块划分」。
