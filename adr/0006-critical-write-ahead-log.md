# ADR 0006：critical 写前日志，best_effort 后置记录

- **状态**：已接受
- **日期**：2026-12-12
- **影响范围**：`runtime/effects.py`、`runtime/context.py`

## 背景

副作用要防重复执行。防法有两种，差别在于"日志写在前还是写在后"：

```
写前日志（write-ahead）：
    journal.put(key, "begin")
    result = fn()
    journal.put(key, "done", value=result)

后置记录（write-behind）：
    result = fn()
    journal.put(key, "done", value=result)
```

两者在"正常结束"时行为一样。差别只出现在**崩在中间**的那一瞬。

## 决策

两种都实现，由 `critical` 参数选择：

| | critical=True | critical=False |
|---|---|---|
| 顺序 | 先 begin → 执行 → done | 执行 → done |
| 崩溃在中途 | 状态"不确定" → **拒绝重跑，判失败** | 无记录 → 重跑一次 |
| 适用 | 扣款、删除、改线上配置 | 日志、指标、缓存预热 |

## 理由：代价不对称

崩在中间那一刻，只有两个选择：

**选择一：赌它没执行，重跑一次。**
- 赌赢了：省几分钟人工
- 赌输了：**重复扣款 / 重复删除**

**选择二：判不确定，失败等人看。**
- 代价：人工介入一次，几分钟
- 收益：绝不重复

把这两个放在一起，答案很清楚：**误判失败的成本是分钟级，
误判重复的成本是事故级。** 所以 critical 走选择二。

这不是孤例。同一个原则在项目里出现三次：

1. **critical effect** 宁可失败不重复（本文）
2. **GC 默认 dry-run**（ADR 0013）：该删没删只多占几 MB，
   该留删了会摧毁回滚能力
3. **must 约束允许超预算**：超预算最多让调用方看到报错，
   丢约束会让模型在无约束下直接行动

三条都是"两个方向的代价量级不同，所以规则不能对称"。

## 实现细节

```python
# effects.py
def put(self, task_id, key, phase, value=None, critical=False):
    if critical and phase == "begin":
        # 先落 begin，再让 fn 执行
        ...
```

重放时的判定：

```python
def has_done(task_id, key):
    ...

def is_uncertain(task_id, key):
    """有 begin 但没有 done"""
    return has_begin(key) and not has_done(key)
```

`worker._execute` 在构造 `TaskContext` 时检查：如果发现任何
uncertain 的 critical effect，直接把这个任务标为 failed，
错误码 `EFFECT_UNCERTAIN`，并在 error detail 里写明是哪个 key。

## 后果

**正面**

- 花钱/删除类操作绝不重复
- 崩溃后的状态是**显式**的（failed 带明确原因），不是"可能重复了但没人知道"
- 排查时有据可查：事件链里能看到 begin 但没 done

**负面**

- critical effect 多两次数据库写入（begin + done）
  → 可接受：critical 的数量天然很少（一个任务通常 0~2 个）
- 崩在中间时任务必然失败，需要人工重新提交
  → 可接受：这正是想要的。人工确认过再重跑，比自动重跑安全
- 使用者要判断"这个副作用算不算 critical"
  → 缓解：给了一条简单判据——**如果这个动作重复执行会让你需要写事故报告，
  它就是 critical**

## 替代方案

**方案 A：全用写前日志。** 安全但是过度。进度更新、日志上报
这类操作多写两次库，会让 events 表膨胀几倍，而收益是零
（重复一条日志没有任何后果）。

**方案 B：全用后置记录。** 简单，但扣款重复执行一次就是事故。否掉。

**方案 C：让使用者自己实现幂等。** 理论上正确，实际是把正确性
推给了最不了解全局的人。而且"我忘了"是最常见的人为错误。

## 一个补充设计

critical effect 的 done 记录里必须存**返回值**。因为重放时
handler 要继续用这个值（比如 `receipt`），只记"做过了"不记结果是没用的。

这也是为什么不能用一张简单的 `(task_id, key)` 去重表——
它存不下返回值。

## 相关

- ADR 0004：确定性重放
- ADR 0013：GC 默认 dry-run
- `runtime/effects.py` 的 `EffectJournal`
