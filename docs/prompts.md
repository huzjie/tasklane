# 提示词模板库

写 handler 时最容易出错的地方不是语法，而是**对"重放安全"的理解**。
这些模板把那些理解变成硬约束，让 AI 生成出来的代码能直接用。

每个模板都标了「它防的是什么故障」，出问题时对照着查。

---

## 模板 1：生成一个新 handler

**防的是什么**：漏包 effect 导致的副作用重复执行；
用 `return error` 代替 `request_input` 导致任务一次就死。

```text
为一个 tasklane 项目写一个 handler，任务类型名 `{KIND}`。
业务逻辑：{描述}

硬约束（逐条遵守，不要自行简化，不要"为了简洁"省略任何一条）：

1. 函数签名必须是 `def {kind}(ctx)`，同步函数，返回 dict 作为 output。

2. 缺信息时**不要** return 错误、**不要**抛异常，必须调用：
   ctx.request_input(
       message="给用户看的、具体的问题（不要写'需要更多信息'）",
       requested_schema={"type": "object", "properties": {...},
                         "required": [...]},
   )
   这是「暂停」，不是「失败」。用 return/raise 会让任务进终态，
   用户答完也没有第二次机会。

3. 任何会产生外部副作用的动作必须包进 ctx.effect()：
   ctx.effect("<稳定的key>", lambda: <动作>, critical=<bool>)
   
   critical 的判据：如果这个动作重复执行会让你需要写事故报告，
   它就是 True。典型：扣款、删数据、改线上配置、发对外消息。
   典型 False：写日志、打指标、预热缓存。

4. effect 的 key 只能由**稳定输入**算出。禁止出现：
   time.time() / random / uuid4() / id() / 自增计数 / 列表索引。
   需要多个值时用：
   ctx.fingerprint("charge", order_id, amount)

5. 进度更新用 ctx.emit("消息", progress=0.0~1.0)，不要 print。

6. 交付物用 ctx.add_artifact("name.json", parts=[Part.json_part(obj)])，
   不要自己 open() 写文件。

7. 全部中文注释，解释**为什么**这么做，不要逐行复述代码。

8. 返回值必须可 JSON 序列化（不能有 tuple / set / datetime / bytes）。

做完后额外输出一节「重放分析」：
  · 这个 handler 在什么情况下会被从第一行重跑
  · 重跑时哪几行会走到缓存、哪几行会重新执行
  · 如果所有 effect 都被正确保护，重复执行次数应该是几次
```

---

## 模板 2：审查已有 handler

**防的是什么**：`ctx.task.attempts` 判进度（最容易犯且最难发现）；
effect key 里混了不稳定值；产物用 open() 写。

```text
审查下面这个 tasklane handler。
只报**会导致重复副作用、任务永久卡死、或静默丢数据**的问题。
不要给"建议考虑"这类模糊结论，只报确定会出事的。

逐条给结论（通过写 PASS，不通过给行号 + 为什么错 + 具体改法）：

1. 每个外部副作用是否都包在 ctx.effect() 里？漏一个就是重复执行。
2. critical 标记是否正确？花钱/删除类必须是 True。
3. effect 的 key 是否只由稳定输入构成？
   出现 time/random/uuid/id()/自增计数/列表下标 → 错的，
   缓存永不命中，等于没保护。
4. 是否有「靠 ctx.task.attempts 判断走到第几步」的写法？
   if ctx.task.attempts < 2: do_step_a()   ← 这种是错的。
   原因：恢复时会 bump_attempts，第二次进来 attempts 已经是 2，
   但 step_a 可能还**没执行过**（第一次在它之前就挂起了）。
   必须改成 ctx.effect("step-a", do_step_a)。
5. 缺信息的地方是 request_input 还是 return / raise？
   后者会让任务进终态，用户答完没有第二次机会。
6. 有没有在 handler 里直接写文件 / 开数据库连接 / 建 socket？
   这些动作重放时会再执行一遍。
7. 返回值是否可 JSON 序列化？tuple / set / datetime / bytes 都不行。
8. 长循环里有没有调 ctx.check_deadline()？没有的话软超时形同虚设。

最后输出：
  · 这个 handler 在最坏情况下副作用会被执行几次
  · 给出修正后的完整代码（不要只给 diff）
```

---

## 模板 3：把现有同步脚本改造成 handler

**防的是什么**：把同步脚本直接搬过来，导致重跑时前面所有步骤重做。

```text
把下面这个同步脚本改造成 tasklane handler。脚本：{粘贴}

要求：
1. 先列出脚本里的**所有外部调用**（HTTP 请求、DB 写入、文件写、
   发消息、调外部命令），标出哪些有副作用、哪些是只读。
2. 对每个有副作用的调用，判断能不能幂等化：
   · 支持幂等键的 API → 传幂等键 + ctx.effect(critical=False)
   · 不支持且重要 → ctx.effect(critical=True)，接受"崩在中间判失败"
   · 确实无害的（日志、指标）→ ctx.effect(critical=False)
3. 脚本里所有"等用户输入"的地方（input()、命令行参数缺失），
   改成 ctx.request_input()。
4. 脚本里所有 print 的进度，改成 ctx.emit(msg, progress=)。
5. 脚本的最终产物，改成 ctx.add_artifact()。

输出三部分：
  A. 副作用清单表（调用 / 有副作用? / 幂等化方式 / critical）
  B. 改造后的完整代码
  C. 一段说明：哪些地方的重放行为变了、运维需要知道什么
```

---

## 模板 4：设计一个长任务的拆分

**防的是什么**：把 40 分钟的活做成一个任务，任何中断都要从头跑。

```text
我有一个耗时约 {N} 分钟的任务，流程是：{逐步描述}

帮我判断该拆成几个 tasklane 任务，以及怎么拆。
判断依据（按优先级）：
1. 哪些步骤会**等人**？等人处必须是一个任务的结束（因为
   input_required 会释放执行权）。如果等很多次，就是多个任务。
2. 哪些步骤**互相独立**、可以并行？并行的部分应该是多个任务
   由同一个 parent_task_id 串起来，而不是一个任务里开线程。
3. 哪个步骤的失败**不可恢复**（比如已扣款）？它应该是最后一个任务，
   或者放在 critical effect 里。
4. 订阅/回调类的等待（等 CI 完成、等审批）**不应该**用
   input_required —— 那是等人，不是等系统。应该拆成两个任务 +
   事件驱动，或者在一个任务里同步等 + 超时重试。

输出：
  · 拆分方案（每个任务的 kind / 输入 / 输出 / 依赖关系）
  · 用 parent_task_id 还是 context_id 串（说明理由）
  · 一份 Mermaid 流程图
  · 至少指出一个「不该拆但容易拆多了」的地方
```

> 第 4 条的措辞值得注意：`input_required` 是**等人**。
> 用它等 CI 流水线，一旦流水线没人管，任务就永久挂着，
> 而 `doctor` 会把它列进"长时间挂起"，运维会误以为是用户忘了点。

---

## 模板 5：排查一个卡住的任务

**防的是什么**：盲目重启 worker，把可诊断的问题变成不可诊断。

```text
我有一个 tasklane 任务卡住了。帮我按顺序定位。

已知信息：
  任务 ID：{id}
  doctor 输出：{粘贴}
  事件链（tasklane show <id> --events）：{粘贴}

按这个顺序分析，每一步给出判断依据：
1. 它停在哪个状态？这个状态是终态、暂停态，还是执行中？
2. 如果停在 WORKING：
   · 租约还在吗？（leases 表的 expires_at）
   · 有没有大量 claimed 事件？（租约风暴 → lease_seconds 太小）
   · 事件链最后一条是不是 "handler 开始执行" 之后再无记录？
     （handler 卡在不检查 deadline 的循环里）
3. 如果停在 INPUT_REQUIRED：
   · pending_input 里等的是什么？是问用户还是问系统？
   · 等了多少小时？（超过 24h 该考虑 cancel）
4. 有没有 uncertain 的 critical effect？
   （有 begin 没 done → 崩在中间，这类任务应该判失败而不是重跑）
5. 状态迁移有没有跳步？SUBMITTED 直接到 COMPLETED 说明
   某处只改了 state 没写事件。

最后给：根因判断 + 具体处置动作 + 怎么防止再发生。
不要建议"重启试试" —— 那只是把问题藏起来。
```

---

## 一个通用的原则

上面五个模板有一个共同点：**它们都不让 AI 自己判断"这个够不够安全"**，
而是把判据写成可对照的条目（"如果重复执行要写事故报告，就是 critical"）。

原因是"够不够安全"这类判断，让模型自由发挥时结果不稳定——
同一个 handler 问三次可能得到三种结论。而"这个动作重复执行要不要写事故报告"
是一个**具体的问题**，答案稳定得多。

写提示词时，把"判断标准"从"抽象形容词"换成"具体情境"，是最有效的一招。
