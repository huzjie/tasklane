#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""示例 04：多 worker 并发 + 分道（lane）隔离。

要演示的只有一件事：**两个 worker 不会把同一个任务跑两遍**。

这一点看起来理所当然，实际是这套系统里最容易出错的地方：
SQLite 没有行锁，靠的是「单条 CAS UPDATE 抢占 + 租约 fencing」。
写错了不会报错，只会在高负载下偶尔把副作用执行两次。

分道（lane）解决的是另一个问题：长任务把线程占满，短任务饿死。
按 lane 分并发配额，是成本最低的隔离手段。

跑法：
    python examples/04_multi_worker.py
"""

from __future__ import annotations

import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tasklane.runtime import Registry, Worker, WorkerConfig  # noqa: E402
from tasklane.runtime.scheduler import Dispatcher  # noqa: E402
from tasklane.store import open_store  # noqa: E402

# 记录每个任务的真实执行次数。锁是必须的：多个 worker 线程会同时写。
RUNS = {}
LOCK = threading.Lock()


def main() -> int:
    reg = Registry()

    @reg.register("job")
    def job(ctx):
        jid = ctx.task.input["id"]
        with LOCK:
            RUNS[jid] = RUNS.get(jid, 0) + 1
        # 故意睡一下，把「两个 worker 同时抢到同一个任务」的窗口撑大。
        # 不睡的话竞争太短，反而掩盖问题。
        time.sleep(0.01)
        return {"id": jid, "ran": RUNS[jid]}

    db_path = os.environ.get("TASKTALK_DB", ":memory:")
    store = open_store(db_path)

    total = 60
    dispatcher = Dispatcher(store, reg)
    ids = []
    for i in range(total):
        lane = "bulk" if i % 2 else "default"
        ids.append(dispatcher.submit("job", {"id": "j%03d" % i},
                                     lane=lane).task_id)

    workers = [Worker(store, reg, WorkerConfig(batch=4, lane="default"))
               for _ in range(3)]
    workers += [Worker(store, reg, WorkerConfig(batch=4, lane="bulk"))
                for _ in range(2)]

    print("起 %d 个 worker 抢 %d 个任务…" % (len(workers), total))

    def pump(w, rounds=40):
        for _ in range(rounds):
            try:
                if w.run_once() == 0:
                    time.sleep(0.005)
            except Exception:  # noqa: BLE001
                pass

    threads = [threading.Thread(target=pump, args=(w,)) for w in workers]
    t0 = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    elapsed = time.time() - t0

    done = sum(1 for t in ids
               if store[1].get(t).state.value == "TASK_STATE_COMPLETED")
    dupes = [k for k, v in RUNS.items() if v > 1]
    missing = [t for t in ids
               if store[1].get(t).state.value != "TASK_STATE_COMPLETED"]

    print("耗时 %.2fs" % elapsed)
    print("完成 %d / %d" % (done, total))
    print("重复执行的任务：%d 个%s"
          % (len(dupes), (" " + str(dupes[:5])) if dupes else ""))

    ok = done == total and not dupes
    if not ok and missing:
        print("未完成：%s" % missing[:5])
    print("\n%s" % ("✓ 通过：无重复执行" if ok else "✗ 失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
