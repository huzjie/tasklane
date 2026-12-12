# ADR 0002：任务状态统一存 A2A 的 SCREAMING 值

- **状态**：已接受
- **日期**：2026-12-12
- **影响范围**：`store/schema.py`、`store/tasks.py`、所有状态过滤查询

## 背景

项目同时支持 MCP Tasks 与 A2A v1.0，两套协议的状态命名不一样：

```
A2A:  TASK_STATE_WORKING / TASK_STATE_INPUT_REQUIRED / TASK_STATE_CANCELED
MCP:  working / input_required / cancelled
```

（注意 `CANCELED` vs `cancelled` —— 单 L 和双 L，最容易拼错的一处。）

数据库里只能存一种。问题是怎么选。

## 决策

**统一存 A2A 的 SCREAMING_SNAKE_CASE 值**，在 `contract/state.py` 的
`a2a_to_mcp` / `mcp_to_a2a` 两个映射函数里做转换。

映射是**单向降维**：

| A2A | MCP |
|---|---|
| `TASK_STATE_AUTH_REQUIRED` | `input_required` |
| `TASK_STATE_INPUT_REQUIRED` | `input_required` |
| `TASK_STATE_SUBMITTED` | `working` |
| `TASK_STATE_REJECTED` | `failed` |

反向时 `input_required` **只回到** `TASK_STATE_INPUT_REQUIRED`，不猜 auth。

## 理由

**① A2A 是超集。** A2A 有 9 个状态，MCP 只有 5 个。存超集才能无损降维；
存子集则永久丢失信息（比如"这个任务是拒绝的还是失败的"，
以后想区分都没数据）。

**② SCREAMING 值更不容易被误当变量名。** 在 Python 代码里
`"working"` 是一个普通字符串，很容易和变量名、字段名混淆；
`"TASK_STATE_WORKING"` 一眼能看出是常量。

**③ 状态名即文档。** 日志里看到 `TASK_STATE_AUTH_REQUIRED`
比看到 `input_required` 更明确——后者需要读者去猜"这是在等人还是在等授权"。

## 后果

**正面**

- 换协议、加协议都不需要迁移数据
- `auth_required` 与 `input_required` 的区别被保留，前端能显示不同提示
- 状态名自解释

**负面**

- 每条 SQL 的过滤条件都要写全大写字面量，容易拼错
  → 缓解：所有查询走 `state_value()` 归一化，不手写字符串
- 与 MCP 客户端对接时必须过一次映射，多一层
  → 缓解：映射函数在 `contract` 层，被单测穷举
- `CANCELED`（A2A）/ `cancelled`（MCP）拼写差异是持续的坑
  → 缓解：`tests/test_state.py` 里有专门的映射测试

## 替代方案

**方案 A：存 MCP 的小写值。** 简单，但丢掉 `auth_required` 与
`rejected` 两个区分。前端无法提示"请完成 OAuth 授权"，
只能笼统说"需要输入"。否掉。

**方案 B：存整数枚举。** 性能最好，但日志和 SQL 里全是数字，
排查时要去查表。可读性的价值远大于那点性能。否掉。

**方案 C：存两列（a2a_state / mcp_state）。** 两个真相源，
同步出错时不知道信哪个。否掉。

## 相关

- `contract/state.py` 的 `LEGAL_TRANSITIONS` 表
- ADR 0015：终态不可回退
- `docs/compat.md` 的完整状态对照表
