#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""示例 06：幂等键 —— 同一个请求提交两次，只跑一次。

为什么这条很值钱：客户端超时重试是**常态**，不是异常。
一个 POST 发出去没收到响应，客户端不知道服务端到底收没收到，
只能再发一次。如果没有幂等键，第二次会被当成新任务，
于是一笔订单被扣两次款。

`idem_key` 的语义是「同一件事」：
  · 第一次提交 → 建任务
  · 第二次提交同一个 key + 相同载荷 → 返回**原来那个任务**
  · 同一个 key 但载荷变了 → 报 Conflict（客户端搞错了，不能静默复用）

跑法：
    python examples/06_idempotent_submit.py
"""

from __future__ import annotations

import hashlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tasklane.contract import Conflict  # noqa: E402
from tasklane.runtime import Registry, Worker, WorkerConfig  # noqa: E402
from tasklane.runtime.scheduler import Dispatcher  # noqa: E402
from tasklane.store import open_store  # noqa: E402

RUNS = {"n": 0}


def main() -> int:
    reg = Registry()

    @reg.register("place_order")
    def place_order(ctx):
        RUNS["n"] += 1
        ctx.effect("place:%s" % ctx.task.input.get("sku"),
                   lambda: None, critical=True)
        return {"order": ctx.task.input.get("sku"),
                "exec_no": RUNS["n"]}

    store = open_store(":memory:")
    d = Dispatcher(store, reg)
    w = Worker(store, reg, WorkerConfig(batch=1))

    payload = {"sku": "SKU-42", "qty": 1}
    key = "order-" + hashlib.sha256(
        json.dumps(payload, sort_keys=True).encode()).hexdigest()[:12]

    print("① 第一次提交（幂等键 %s）" % key)
    t1 = d.submit("place_order", payload, idem_key=key)
    w.run_once()
    v1 = store[1].get(t1.task_id)
    print("   task_id = %s  状态 = %s" % (v1.task_id, v1.state.value))

    print("\n② 客户端超时，重发一次（同一个 key、同一个载荷）")
    t2 = d.submit("place_order", payload, idem_key=key)
    print("   返回 task_id = %s" % t2.task_id)
    print("   和第一次是同一个任务：%s" % (t2.task_id == v1.task_id))

    w.run_once()
    print("   真实执行次数 = %d（应为 1）" % RUNS["n"])

    print("\n③ 同一个 key 但载荷变了 —— 必须报错")
    conflict_raised = False
    try:
        d.submit("place_order", {"sku": "SKU-42", "qty": 99}, idem_key=key)
    except Conflict as exc:
        conflict_raised = True
        print("   ✓ 正确拒绝：%s" % str(exc)[:80])

    print("\n④ 库里总共几个任务：%d（应为 1）" % len(store[1].list_tasks()))

    ok = (t2.task_id == v1.task_id
          and RUNS["n"] == 1
          and conflict_raised
          and len(store[1].list_tasks()) == 1)
    print("\n%s" % ("✓ 通过：幂等生效" if ok else "✗ 失败"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
