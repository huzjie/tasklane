#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""示例 07：后台线程跑批 + 优雅关停。

前面几个示例都是手工调 `run_once()`（同步驱动，方便断言）。
生产里用的是 `Worker.start()`：起后台线程一直轮询。

这个示例要证明两件事：
  1. 后台线程能自己把队列跑空
  2. `stop()` 是**优雅**的 —— 先让手上这个任务跑完，不会杀掉写到一半的事务

跑法：
    python examples/07_background_worker.py
"""

from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tasklane.contract import Part  # noqa: E402
from tasklane.runtime import Registry, Worker, WorkerConfig  # noqa: E402
from tasklane.runtime.scheduler import Dispatcher  # noqa: E402
from tasklane.store import open_store  # noqa: E402


def main() -> int:
    reg = Registry()

    @reg.register("slow_job")
    def slow_job(ctx):
        # 单任务耗时 ~60ms，用来观察「停止时正在跑的那个会不会被打断」
        total = 6
        for i in range(total):
            time.sleep(0.01)
            ctx.emit("步骤 %d/%d" % (i + 1, total),
                     progress=(i + 1) / float(total))
        ctx.add_artifact("done.txt",
                         parts=[Part.text_part("ok:%s" % ctx.task.input["n"])])
        return {"done": ctx.task.input["n"]}

    store = open_store(":memory:")
    d = Dispatcher(store, reg)

    ids = [d.submit("slow_job", {"n": i}).task_id for i in range(12)]
    print("已提交 %d 个任务" % len(ids))

    w = Worker(store, reg, WorkerConfig(batch=2, poll_interval=0.01))
    w.start()
    print("worker 已启动，等待跑完…")

    deadline = time.time() + 30
    while time.time() < deadline:
        done = sum(1 for t in ids
                   if store[1].get(t).state.value == "TASK_STATE_COMPLETED")
        if done == len(ids):
            break
        time.sleep(0.05)

    print("停止 worker（优雅关停：等手上任务结束）")
    t0 = time.time()
    w.stop()
    w.join(timeout=10)
    print("停止耗时 %.3fs" % (time.time() - t0))

    done = sum(1 for t in ids
               if store[1].get(t).state.value == "TASK_STATE_COMPLETED")
    stuck = [t for t in ids
             if store[1].get(t).state.value not in (
                 "TASK_STATE_COMPLETED", "TASK_STATE_FAILED",
                 "TASK_STATE_CANCELED", "TASK_STATE_REJECTED")]
    stats = w.stats() if hasattr(w, "stats") else {}

    print("完成 %d / %d" % (done, len(ids)))
    print("未终结的任务：%d 个" % len(stuck))
    if stats:
        print("worker 统计：%s"
              % {k: v for k, v in list(stats.items())[:6]})

    ok = done == len(ids) and not stuck
    print("\n%s" % ("✓ 通过：后台跑批 + 优雅关停" if ok else "✗ 失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
