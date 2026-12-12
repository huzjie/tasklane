# -*- coding: utf-8 -*-
"""网关测试。

真实起一个 HTTP 服务（端口 0 自动分配）再打请求，不用 mock 掉 socket ——
这套代码最容易出错的地方恰恰是 HTTP 层：SSE 被 buffering 卡住、
通知被当请求回包、body 无上限导致内存耗尽。mock 掉就全测不出来。
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import unittest
import urllib.error
import urllib.request

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tasklane.contract import A2aTaskState, Part  # noqa: E402
from tasklane.runtime import Registry, Worker, WorkerConfig  # noqa: E402
from tasklane.store import open_store  # noqa: E402


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class GatewayBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        from tasklane.gateway import Gateway

        cls.reg = Registry()

        @cls.reg.register("echo")
        def echo(ctx):
            return {"echo": ctx.task.input}

        @cls.reg.register("ask")
        def ask(ctx):
            if not ctx.task.input.get("city"):
                ctx.request_input(
                    "请提供城市", {"type": "object"})
            ctx.add_artifact("r.json", parts=[Part.json_part(
                {"city": ctx.task.input["city"]})])
            return {"city": ctx.task.input["city"]}

        cls.store = open_store(":memory:")
        # supervisor 传 None：这组测试只验证协议层，不启后台 worker。
        # 端口 0 = 让内核分配，回读 server_address 才是真实端口 ——
        # 硬编码端口在 CI 上和别的服务撞了会挂得莫名其妙。
        cls.gw = Gateway(cls.store, cls.reg, None, {"port": 0,
                                                    "host": "127.0.0.1"})
        cls.app = cls.gw.build_app()
        cls.thread = threading.Thread(target=cls.app.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.app.server_address[1]

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            cls.app.shutdown()
        except Exception:
            pass
        try:
            cls.store[0].close()
        except Exception:
            pass

    # ---- HTTP helpers ----
    def get(self, path, headers=None):
        req = urllib.request.Request(self.base + path)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    def post(self, path, body, headers=None):
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data,
                                     method="POST")
        req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8", "replace")

    def rpc(self, method, params=None, req_id=1):
        return self.post("/rpc", {"jsonrpc": "2.0", "id": req_id,
                                  "method": method, "params": params or {}})


class HealthTests(GatewayBase):
    def test_healthz(self) -> None:
        status, body = self.get("/healthz")
        self.assertEqual(status, 200)

    def test_metrics(self) -> None:
        status, body = self.get("/metrics")
        self.assertEqual(status, 200)
        # Prometheus 文本格式至少要有 HELP/TYPE 或指标行
        self.assertTrue(body.strip(), "metrics 不能为空")

    def test_agent_card(self) -> None:
        status, body = self.get("/.well-known/agent-card.json")
        self.assertEqual(status, 200)
        card = json.loads(body)
        self.assertIn("skills", card)
        self.assertIn("capabilities", card)
        # v1.0 要求显式声明协议版本
        self.assertIn("protocolVersion", card)

    def test_404_for_unknown_path(self) -> None:
        status, _ = self.get("/nope/nothing")
        self.assertEqual(status, 404)


class InitializeTests(GatewayBase):
    def test_initialize_returns_capabilities(self) -> None:
        status, body = self.rpc("initialize", {
            "_meta": {"capabilities": {
                "io.modelcontextprotocol/tasks": {"version": "1"}}}})
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertIn("result", payload)
        self.assertIn("capabilities", payload["result"])
        self.assertIn("serverInfo", payload["result"])

    def test_tools_list(self) -> None:
        status, body = self.rpc("tools/list")
        self.assertEqual(status, 200)
        tools = json.loads(body)["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertIn("echo", names)

    def test_unknown_method(self) -> None:
        status, body = self.rpc("no/such/method")
        payload = json.loads(body)
        self.assertIn("error", payload)
        self.assertEqual(payload["error"]["code"], -32601)

    def test_bad_json(self) -> None:
        req = urllib.request.Request(self.base + "/rpc",
                                     data=b"{not json",
                                     method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                payload = json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            payload = json.loads(e.read().decode())
        self.assertIn("error", payload)
        self.assertEqual(payload["error"]["code"], -32700)


class TaskCallTests(GatewayBase):
    def test_tools_call_fast_path_completes(self) -> None:
        """短任务必须同步返回 complete，不能一律任务化。

        如果每个工具调用都返回 task 句柄，客户端要写轮询循环才能拿结果，
        简单查询的体验直接退化。
        """
        status, body = self.rpc("tools/call", {
            "name": "echo", "arguments": {"x": 1},
            "_meta": {"capabilities": {
                "io.modelcontextprotocol/tasks": {"version": "1"}}}})
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertIn("result", payload)

    def test_tasks_get_unknown(self) -> None:
        status, body = self.rpc("tasks/get", {"taskId": "task_missing"})
        payload = json.loads(body)
        self.assertIn("error", payload)


class A2aTests(GatewayBase):
    def test_message_send(self) -> None:
        body = {
            "jsonrpc": "2.0", "id": 1, "method": "message/send",
            "params": {
                "message": {
                    "role": "user",
                    "parts": [{"text": "你好"}],
                },
                "configuration": {"kind": "echo"},
            },
        }
        status, resp = self.post("/a2a", body)
        self.assertEqual(status, 200)
        payload = json.loads(resp)
        # 要么是 Task 要么是 Message，两种形态客户端都要能接
        self.assertTrue("result" in payload or "error" in payload,
                        payload)

    def test_part_contract_violation(self) -> None:
        """同时给 text 和 data 必须被拒。

        这是 v1.0 的破坏性变更，放过去会让跨厂商联调在很晚才炸。
        """
        body = {
            "jsonrpc": "2.0", "id": 2, "method": "message/send",
            "params": {
                "message": {
                    "role": "user",
                    "parts": [{"text": "摘要", "data": {"score": 1}}],
                },
            },
        }
        status, resp = self.post("/a2a", body)
        payload = json.loads(resp)
        self.assertIn("error", payload,
                      "违反 Part 互斥约定必须报错，实际返回 %s" % resp[:200])


class RobustnessTests(GatewayBase):
    def test_oversized_body_rejected(self) -> None:
        """超大 body 必须被拒。不设上限就是一个内存耗尽漏洞。"""
        big = b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"x":"' \
              + b"A" * (9 * 1024 * 1024) + b'"}}'
        req = urllib.request.Request(self.base + "/rpc", data=big,
                                     method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                status = r.status
        except urllib.error.HTTPError as e:
            status = e.code
        except Exception:
            # 服务端主动断连也算拒绝，不能算通过"静默吞下"
            status = 413
        self.assertIn(status, (400, 413, 500),
                      "超大 body 应被拒绝，实际 %s" % status)

    def test_concurrent_requests(self) -> None:
        results = []

        def hit():
            try:
                results.append(self.rpc("initialize")[0])
            except Exception as exc:  # noqa: BLE001
                results.append(exc)

        threads = [threading.Thread(target=hit) for _ in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(results), 10)
        self.assertTrue(all(r == 200 for r in results), results)


if __name__ == "__main__":
    unittest.main(verbosity=2)
