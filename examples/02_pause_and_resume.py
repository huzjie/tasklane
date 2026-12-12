#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""示例 02：中途停下来问人，然后接着跑。

这是长任务编排里**最容易被写错**的一段。多数实现有两种坏法：

  1. 拿同步请求死等 —— 客户端超时断了，任务也丢了
  2. 把「等人」当成失败 —— 用户答完再提交一个新任务，前面干的活白做

正确做法是第三种：把任务落成一个**可恢复的暂停态**，交还执行权，
等答案回来再从断点继续。难点在于 handler 恢复时是**从头重跑**的，
所以已经做过的事不能做第二遍。

跑法：
    python examples/02_pause_and_resume.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tasklane.contract import Part  # noqa: E402
from tasklane.runtime import Registry, Worker, WorkerConfig  # noqa: E402
from tasklane.runtime.scheduler import Dispatcher  # noqa: E402
from tasklane.store import open_store  # noqa: E402

# 假装这是「真的付了钱」。用模块级计数器记录真实执行次数 ——
# 如果重放没做好，这里会变成 2。
CHARGES = {"n": 0}


def charge(order_id: str) -> str:
    CHARGES["n"] += 1
    print("    ★ 真实扣款执行第 %d 次（order=%s）" % (CHARGES["n"], order_id))
    return "receipt-%s" % order_id


def main() -> int:
    reg = Registry()

    @reg.register("ship_order")
    def ship_order(ctx):
        order_id = ctx.task.input.get("order_id") or "A1001"

        # 第一次进来：缺地址，问人。注意这里用 ctx.request_input 而不是 return，
        # 它内部抛一个控制流异常，让任意深度的调用栈都能一次挂起。
        if not ctx.task.input.get("address"):
            ctx.request_input(
                message="请填写收货地址",
                requested_schema={
                    "type": "object",
                    "properties": {"address": {"type": "string"}},
                    "required": ["address"],
                },
                state={"stage": "need_address"},
            )

        # 关键：这是「钱」，必须只执行一次。
        # ctx.effect 会记住这个 key 已完成，重放时直接返回上次的返回值。
        receipt = ctx.effect(
            "charge:%s" % order_id,
            lambda: charge(order_id),
            critical=True,
        )

        address = ctx.task.input["address"]
        ctx.add_artifact(
            "shipment.json",
            parts=[Part.json_part({
                "order_id": order_id,
                "address": address,
                "receipt": receipt,
            })],
        )
        return {"order_id": order_id, "receipt": receipt,
                "address": address}

    store = open_store(":memory:")
    task = Dispatcher(store, reg).submit("ship_order", {"order_id": "A1001"})
    w = Worker(store, reg, WorkerConfig(batch=1))

    print("① 第一轮：handler 会走到「缺地址」并挂起")
    w.run_once()
    got = store[1].get(task.task_id)
    print("   状态 = %s" % got.state.value)
    print("   待补 = %s" % (got.pending_input or {}).get("message"))
    assert got.state.value == "TASK_STATE_INPUT_REQUIRED"
    assert CHARGES["n"] == 0, "还没到扣款就该挂起了"

    print("\n② 客户端回传答案，任务被唤醒")
    w.resume(task.task_id, {"address": "杭州市西湖区某路 1 号"})

    print("\n③ 第二轮：handler 从**头**重跑，但扣款走缓存")
    w.run_once()
    got = store[1].get(task.task_id)
    print("   状态 = %s" % got.state.value)
    print("   输出 = %s" % got.output)
    print("   产物 = %s" % [a.name for a in got.artifacts])

    ok = (got.state.value == "TASK_STATE_COMPLETED"
          and CHARGES["n"] == 1
          and got.output.get("receipt"))

    print("\n真实扣款次数 = %d（正确值应为 1）" % CHARGES["n"])
    print("%s" % ("✓ 通过：确定性重放生效" if ok else "✗ 失败：副作用被执行了多次"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
