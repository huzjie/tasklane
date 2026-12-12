#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""示例 01：最小可跑 —— 提交、推进、拿结果。

这个示例只做一件事：让你在 30 秒内看到「任务被持久化、被 worker 推进、
最终交付产物」的全过程。没有网络、没有并发、没有暂停。

跑法：
    python examples/01_hello_task.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tasklane.contract import Part  # noqa: E402
from tasklane.runtime import Registry, Worker, WorkerConfig  # noqa: E402
from tasklane.runtime.scheduler import Dispatcher  # noqa: E402
from tasklane.store import open_store  # noqa: E402


def main() -> int:
    reg = Registry()

    @reg.register("add")
    def add(ctx):
        """最简单的 handler：读输入、算结果、产出一个文件。

        handler 的签名永远是 ``fn(ctx)``，同步返回一个 dict 就是 output。
        """
        a = int(ctx.task.input.get("a", 0))
        b = int(ctx.task.input.get("b", 0))
        total = a + b
        ctx.add_artifact(
            "sum.json",
            parts=[Part.json_part({"a": a, "b": b, "sum": total})],
        )
        return {"sum": total}

    # 内存库：进程退出就没了，适合试跑
    store = open_store(":memory:")

    task = Dispatcher(store, reg).submit("add", {"a": 2, "b": 3})
    print("已提交：%s（状态 %s）" % (task.task_id, task.state.value))

    w = Worker(store, reg, WorkerConfig(batch=1))
    n = w.run_once()
    print("worker 本轮处理：%d 个" % n)

    got = store[1].get(task.task_id)
    print("最终状态：%s" % got.state.value)
    print("输出：%s" % got.output)
    print("产物：%s" % [a.name for a in got.artifacts])

    print("\n事件链：")
    for ev in store[2].list_for_task(task.task_id):
        print("  [%s] %-14s %s"
              % (ev.get("seq"), ev.get("event_type"), ev.get("to_state") or ""))

    ok = got.state.value == "TASK_STATE_COMPLETED" and got.output.get("sum") == 5
    print("\n%s" % ("✓ 通过" if ok else "✗ 失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
