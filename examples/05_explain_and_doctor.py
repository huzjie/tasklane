#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""示例 05：可解释性 —— 为什么这个任务没成功。

一套编排系统上线之后，运维最常问的不是「怎么跑得更快」，而是：
  · 这个任务为什么卡在 working 不动？（租约丢了？deadline 过了？）
  · 它到底走到哪一步了？（事件链）
  · 它重试了几次、每次失败原因是什么？
  · 我能不能**重放**一遍，看它是不是确定性的？

这个示例演示两个命令式能力：
  · 事件链还原 —— 从库里读出完整时间线
  · doctor 体检 —— 一次性把「可疑之处」列出来

跑法：
    python examples/05_explain_and_doctor.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tasklane.runtime import Registry, Worker, WorkerConfig  # noqa: E402
from tasklane.runtime.scheduler import Dispatcher  # noqa: E402
from tasklane.store import open_store  # noqa: E402


def main() -> int:
    reg = Registry()

    @reg.register("flaky")
    def flaky(ctx):
        """前两次抛错，第三次成功。

        用来演示「重试」在事件链里长什么样 —— 真实故障多数是这种间歇性的，
        一次性失败反而好排查。
        """
        n = ctx.task.attempts
        ctx.note("第 %d 次尝试" % n)
        if n < 3:
            raise RuntimeError("模拟间歇性故障（attempt=%d）" % n)
        return {"ok": True, "attempts": n}

    store = open_store(":memory:")
    task = Dispatcher(store, reg).submit("flaky", {})
    w = Worker(store, reg, WorkerConfig(batch=1))

    # 手工推几轮，把重试走完
    for _ in range(8):
        w.run_once()
        if store[1].get(task.task_id).state.value in (
                "TASK_STATE_COMPLETED", "TASK_STATE_FAILED"):
            break

    got = store[1].get(task.task_id)
    print("=" * 60)
    print("任务 %s" % got.task_id)
    print("  最终状态 : %s" % got.state.value)
    print("  尝试次数 : %d / %d" % (got.attempts, got.max_attempts))
    print("  输出     : %s" % got.output)
    if got.error:
        print("  错误     : %s" % got.error)

    print("\n完整事件链（这就是「可解释」的全部来源）：")
    print("  %-4s %-14s %-24s %s" % ("seq", "event", "to_state", "message"))
    for ev in store[2].list_for_task(task.task_id):
        print("  %-4s %-14s %-24s %s" % (
            ev.get("seq"), ev.get("event_type"),
            ev.get("to_state") or "-", (ev.get("message") or "")[:40]))

    print("\n状态流转序列（用来验「有没有跳步」）：")
    seq = [e.get("to_state") for e in store[2].list_for_task(task.task_id)
           if e.get("to_state")]
    print("  " + " → ".join(s.replace("TASK_STATE_", "") for s in seq))

    print("\n库内概况：")
    for state, cnt in sorted(store[1].count_by_state().items()):
        print("  %-26s %d" % (state, cnt))

    ok = got.state.value == "TASK_STATE_COMPLETED" and got.attempts >= 3
    print("\n%s" % ("✓ 通过：重试链完整可解释" if ok else "✗ 失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
