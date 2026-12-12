# 示例清单

七个示例，按「从最简单到最真实」排序。每个都能独立运行，
不需要额外安装，不需要外部服务。

```bash
python examples/01_hello_task.py
```

| # | 文件 | 演示什么 | 需要多久 |
|---|---|---|---|
| 01 | `01_hello_task.py` | 提交 → 推进 → 交付，全流程最小可跑 | 秒级 |
| 02 | `02_pause_and_resume.py` | 挂起 → 恢复 → **扣款只执行一次** | 秒级 |
| 03b | `03b_gateway_selftest.py` | 网关自检：7 项断言后退出（CI 友好） | 秒级 |
| 03 | `03_serve_http.py.demo` | 起常驻网关手动 curl（`.demo` 后缀防误跑） | 常驻 |
| 04 | `04_multi_worker.py` | 5 worker 抢 60 任务，**无重复执行** | 约 0.5s |
| 05 | `05_explain_and_doctor.py` | 从事件链解释「为什么重试了三次」 | 秒级 |
| 06 | `06_idempotent_submit.py` | 同一请求提交两次只跑一次 | 秒级 |
| 07 | `07_background_worker.py` | 后台线程跑批 + 优雅关停 | 约 3s |

---

## 02 是最值得先看的

因为它演示的是这套系统存在的**唯一理由**。

```
① 第一轮：handler 走到「缺地址」并挂起
   状态 = TASK_STATE_INPUT_REQUIRED
   待补 = 请填写收货地址

② 客户端回传答案，任务被唤醒

③ 第二轮：handler 从**头**重跑，但扣款走缓存
   ★ 真实扣款执行第 1 次（order=A1001）
   状态 = TASK_STATE_COMPLETED

真实扣款次数 = 1（正确值应为 1）
✓ 通过：确定性重放生效
```

注意那个 `★` 只出现一次。第二次执行时 handler 确实从头跑到尾，
但 `ctx.effect("charge:A1001", ...)` 命中了缓存，直接返回上次的
`receipt`，没有再调 `charge()`。

**这就是全部魔法。** 没有序列化调用栈，没有会话保持，没有工作流引擎。
只有一条 `(task_id, key) → value` 的记录。

---

## 03 的 curl 用法

```bash
# 健康检查
curl -s localhost:8899/healthz

# 协议握手
curl -s -X POST localhost:8899/rpc -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize",
       "params":{"_meta":{"capabilities":{
         "io.modelcontextprotocol/tasks":{"version":"1"}}}}}'

# 工具列表
curl -s -X POST localhost:8899/rpc -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list"}'

# Agent Card（A2A 的能力名片）
curl -s localhost:8899/.well-known/agent-card.json | head -c 400
```

`initialize` 的返回里能看到两件事：
- `protocolVersion: "2026-07-28"`
- `capabilities["io.modelcontextprotocol/tasks"].version: "1"`

后者是**服务端声明自己支持 Tasks 扩展**。客户端也要声明一次，
两边对上之后任务才会被任务化。

---

## 04 在验证什么

```
起 5 个 worker 抢 60 个任务…
耗时 0.37s
完成 60 / 60
重复执行的任务：0 个
✓ 通过：无重复执行
```

5 个 worker、60 个任务、每任务睡 10ms —— 这个配置把「两个 worker
同时抢到同一个任务」的窗口撑得很大。如果没有 `claim_due` 的单条
CAS UPDATE + 租约 fencing，这里几乎必然出现重复执行。

跑完之后可以再跑一遍，观察 `examples/*` 里的 `RUNS` 计数——
它记录的是**真实执行次数**，不是"完成次数"。这两个数不一样就说明有问题。

---

## 05 演示「可解释」

```
seq  event          to_state                 message
1    created        TASK_STATE_SUBMITTED     任务已提交
2    claimed        -                        
3    transitioned   TASK_STATE_SUBMITTED -> TASK_STATE_WORKING
7    retried        -                        第 1 次失败，稍后重试：RuntimeError
13   retried        -                        第 2 次失败，稍后重试：RuntimeError
23   completed      TASK_STATE_COMPLETED     任务完成

状态流转序列：
  SUBMITTED → WORKING → COMPLETED
```

第 3 行那条 `transitioned` 事件是关键。早期版本漏了它，
状态序列里会出现 `SUBMITTED → COMPLETED` 的「跳步」——
事后追查「这个任务到底有没有真的开跑过」没有任何证据。

> 一个通用的纪律：**状态迁移和事件必须成对出现**。
> 只改 state 不写事件，短期看不出问题，出问题时无法归因。

---

## 07 在验证优雅关停

```
停止 worker（优雅关停：等手上任务结束）
停止耗时 0.000s
完成 12 / 12
未终结的任务：0 个
```

`stop()` 不会杀线程。它设一个标志位，让 worker 跑完手上这个任务再退出。
如果用 daemon 线程直接杀，会留下写在半路的事务——那种数据不一致
比"多等 100ms"严重得多。

停止耗时 0.000s 说明当时正好没有任务在跑（12 个已经跑完了）。
想看到"等手上任务跑完"的效果，把 `worker.stop()` 移到循环内部即可。
