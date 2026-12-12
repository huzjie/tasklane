# -*- coding: utf-8 -*-
"""tasklane —— 可恢复的长任务编排层。

一句话：**把「一次请求-响应」升级成「提交 → 后台推进 → 挂起等人 → 恢复 → 交付」。**

## 为什么需要它

智能体真正开始干活之后，任务的时长从「毫秒」变成了「分钟到小时」，
于是三件麻烦事同时出现：

1. **连接守不住。** 同步 `tools/call` 的客户端超时往往只有几十秒，
   而一次 CI 流水线、一批数据导入、一场深度调研要跑几分钟。
   硬等必断，断了任务也丢了。
2. **半路要人拍板。** 前九步都是只读查询，第十步要花钱 / 改线上配置 / 删数据。
   这时候不敢让模型自己决定，也不想在调用前写死一堆一刀切的权限弹窗。
3. **断线就重来。** 网络抖一下，任务跑到一半，客户端既不知道它还活着没有，
   也不知道结果去哪了。

tasklane 的回答是把「任务」变成一等公民：有唯一 ID、有状态机、有持久化、
有可恢复的暂停态、有可解释的事件链。

## 三条设计主线

**① 状态机而不是布尔值。** A2A v1.0 的 9 状态里，`INPUT_REQUIRED` 与
`AUTH_REQUIRED` 是**可恢复的暂停态**，不是失败。把它们和 `FAILED` 分开，
是整套系统能不能长跑的前提 —— 混在一起，用户答完就再也没有第二次机会。

**② 确定性重放而不是序列化 continuation。** 恢复执行时 handler 从**头**重跑，
靠 `requestState`（客户端回传的密封令牌）恢复现场，靠 `ReplayGuard`
跳过已完成的副作用。代价是 handler 必须可重入，收益是服务端两次之间
**不持有任何内存状态**，崩了、扩容了、换机器了都不影响。

**③ 代价不对称的地方，规则就要不对称。** `critical` 副作用（扣款、删数据）
先写日志再执行，宁可崩在中间被判「不确定」失败，也不重复执行一次；
进度更新丢了只是体验差，尽力而为即可。

## 快速开始

```bash
pip install -e .        # 零依赖，装它只是为了让 `tasklane` 命令可用

python examples/01_hello_task.py          # 最小可跑
python examples/02_pause_and_resume.py    # 挂起 → 恢复 → 副作用只跑一次
python examples/03_serve_http.py          # 起 MCP + A2A 双协议网关
python examples/04_multi_worker.py        # 5 个 worker 抢任务，无重复执行
python examples/05_explain_and_doctor.py  # 从事件链回答「为什么失败」
python examples/06_idempotent_submit.py   # 同一请求提交两次只跑一次
python examples/07_background_worker.py   # 后台线程跑批 + 优雅关停

python -m tasklane doctor                 # 20 项体检
python -m tasklane serve --port 8787      # 起网关
python -m tasklane worker --workers 4     # 起后台执行器
```

## 写一个 handler

```python
from tasklane.runtime import Registry
from tasklane.contract import Part

reg = Registry()

@reg.register("ship_order")
def ship_order(ctx):
    # 缺信息就停下来问人 —— 这是暂停，不是失败
    if not ctx.task.input.get("address"):
        ctx.request_input(
            message="请填写收货地址",
            requested_schema={"type": "object",
                              "properties": {"address": {"type": "string"}},
                              "required": ["address"]},
        )

    # 要花钱的动作，包进 effect 并标 critical：
    # 恢复时 handler 会重跑，但这一步只真正执行一次
    receipt = ctx.effect(
        "charge:%s" % ctx.task.input["order_id"],
        lambda: payment_api.charge(ctx.task.input["order_id"]),
        critical=True,
    )

    ctx.add_artifact("shipment.json",
                     parts=[Part.json_part({"receipt": receipt})])
    return {"receipt": receipt}
```

## 协议支持

| 能力 | MCP Tasks 扩展 | A2A v1.0 |
|---|---|---|
| 提交 | `tools/call` → `resultType: "task"` | `message/send` |
| 轮询 | `tasks/get` | `tasks/get` |
| 暂停等人 | `resultType: "input_required"` + `requestState` | `TASK_STATE_INPUT_REQUIRED` |
| 取消 | `tasks/cancel` | `tasks/cancel` |
| 推送 | 轮询 / 通知 | `message/stream`（SSE）、pushNotificationConfig |
| 发现 | `initialize` / `server/discover` | `/.well-known/agent-card.json` |

## 零依赖

纯 Python 3.8+ 标准库。单文件 SQLite。没有 Flask、没有 SQLAlchemy、
没有 pydantic。理由是：这一层是别人系统里的**基础设施**，
它不该再往依赖树里塞东西 —— 你今天多装一个包，三个月后就是一次
「某个传递依赖炸了，全线下线」的事故。

## 相关文档

- `docs/why.md` —— 三个设计取舍的完整推演
- `docs/architecture.md` —— 分层与数据流
- `adr/` —— 16 条架构决策记录（含「替代方案为什么不行」）
- `docs/runbook.md` —— 值班手册：五个典型故障的现象与处置
- `docs/compat.md` —— MCP 与 A2A 字段对照
"""

__version__ = "1.0.0"
__all__ = ["__version__"]
