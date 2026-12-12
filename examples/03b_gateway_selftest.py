#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""示例 03b：网关自检 —— 起服务、打几个请求、断言、退出。

`03_serve_http.py` 是给人手动玩的（常驻，Ctrl-C 退出）。
但在 CI / 发布流水线里，常驻进程会被 300 秒超时判死，看起来像"示例挂了"。

所以这个文件做同一件事，只是**跑完就退**：
  1. 端口 0 起服务（让内核分配，避免和别的服务撞）
  2. POST /rpc 发 initialize，断言返回 capabilities
  3. GET /.well-known/agent-card.json，断言有 skills
  4. GET /healthz、/metrics
  5. 关服务，按断言结果设退出码

用法：
    python examples/03b_gateway_selftest.py
"""

from __future__ import annotations

import json
import os
import sys
import threading
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tasklane.contract import Part  # noqa: E402
from tasklane.gateway import Gateway  # noqa: E402
from tasklane.runtime import Registry  # noqa: E402
from tasklane.runtime.scheduler import Dispatcher  # noqa: E402
from tasklane.store import open_store  # noqa: E402

CHECKS = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, ok, detail))
    print("  %s %-34s %s" % ("✓" if ok else "✗", name, detail))


def main() -> int:
    reg = Registry()

    @reg.register("echo", description="回显输入")
    def echo(ctx):
        return {"echo": ctx.task.input}

    store = open_store(":memory:")
    Dispatcher(store, reg).submit("echo", {"x": 1})

    # 端口 0 = 内核分配。硬编码端口在 CI 上和别的服务撞了会挂得莫名其妙。
    gw = Gateway(store, reg, None, {"host": "127.0.0.1", "port": 0})
    app = gw.build_app()
    port = app.server_address[1]
    base = "http://127.0.0.1:%d" % port

    t = threading.Thread(target=app.serve_forever, daemon=True)
    t.start()

    def get(path):
        try:
            with urllib.request.urlopen(base + path, timeout=10) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    def rpc(method, params=None):
        data = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                           "params": params or {}}).encode()
        req = urllib.request.Request(base + "/rpc", data=data, method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    try:
        print("网关已启动：%s" % base)

        st, body = get("/healthz")
        check("GET /healthz", st == 200, "status=%d" % st)

        st, body = get("/metrics")
        check("GET /metrics", st == 200 and bool(body.strip()),
              "%d bytes" % len(body))

        st, body = get("/.well-known/agent-card.json")
        card = json.loads(body) if st == 200 else {}
        check("Agent Card", st == 200 and "skills" in card,
              "skills=%d" % len(card.get("skills") or []))

        st, payload = rpc("initialize", {
            "_meta": {"capabilities": {
                "io.modelcontextprotocol/tasks": {"version": "1"}}}})
        result = payload.get("result") or {}
        caps = result.get("capabilities") or {}
        has_tasks = "io.modelcontextprotocol/tasks" in caps
        check("initialize 声明 tasks 能力", st == 200 and has_tasks,
              result.get("protocolVersion", "?"))

        st, payload = rpc("tools/list")
        tools = (payload.get("result") or {}).get("tools") or []
        check("tools/list", st == 200 and len(tools) >= 1,
              "tools=%d" % len(tools))

        st, payload = rpc("no/such/method")
        err = payload.get("error") or {}
        check("未知方法返回 -32601", err.get("code") == -32601,
              "code=%s" % err.get("code"))

        st, body = get("/definitely/not/a/route")
        check("未知路径返回 404", st == 404, "status=%d" % st)
    finally:
        app.shutdown()
        try:
            store[0].close()
        except Exception:
            pass

    failed = [c for c in CHECKS if not c[1]]
    print("\n%d/%d 项通过" % (len(CHECKS) - len(failed), len(CHECKS)))
    if failed:
        print("失败：%s" % ", ".join(c[0] for c in failed))
        return 1
    print("✓ 网关自检通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
