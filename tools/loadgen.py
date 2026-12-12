#!/usr/bin/env python3
"""tasklane 压测工具（仅标准库）。

用法：
    # 起好网关后，对一台运行中的 tasklane 提交压力
    python tools/loadgen.py --url http://127.0.0.1:8787 \\
        --concurrency 16 --count 2000 --kind hello

设计：
  * 通过 A2A 的 JSON-RPC `message/send`（POST {url}/a2a）投递任务，走真实网关链路。
  * concurrency 个线程并发提交 count 个任务，记录每个请求耗时；
    结束后打印 p50/p95/p99 与吞吐（req/s）。
  * 只统计"提交"这一步的耗时（网关受理即成）；任务的执行耗时请用
    `tasklane task list --state completed` 与事件流单独观察。

注：纯标准库实现（urllib + threading + statistics），无需任何第三方依赖。
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from typing import List, Optional

# --- 让工具在 `python tools/xxx.py` 直接运行时也能 import 到 tasklane ---
# 直接跑脚本时 sys.path[0] 是 tools/ 而不是项目根，所以 package 导入会失败。
# 这行不能省：少了它，工具会静默退回到「内置清单」模式，看起来在跑、
# 实际没校验任何东西 —— 比报错更糟。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
# ---------------------------------------------------------------------------


def _post_json(url: str, payload: dict, timeout: float) -> int:
    """发一次 JSON-RPC，返回 HTTP 状态码；网络错误抛异常。"""
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        resp.read()  # 读干净，确保连接回收
        return resp.status


def _make_payload(kind: str, idx: int) -> dict:
    """构造一条 A2A message/send 请求。

    用唯一 contextId 让每个任务独立；input 里带上序号便于核对是否丢单。
    """
    return {
        "jsonrpc": "2.0",
        "id": str(uuid.uuid4()),
        "method": "message/send",
        "params": {
            "message": {
                "role": "user",
                "parts": [{"kind": "text", "text": json.dumps({"kind": kind, "n": idx})}],
                "contextId": str(uuid.uuid4()),
                "metadata": {"kind": kind},
            }
        },
    }


def _percentile(sorted_vals: List[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    k = max(0, min(len(sorted_vals) - 1, int(round((pct / 100.0) * len(sorted_vals) + 0.5)) - 1))
    return sorted_vals[k]


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="tasklane 提交压测（p50/p95/p99 + 吞吐）")
    ap.add_argument("--url", default="http://127.0.0.1:8787", help="网关基地址")
    ap.add_argument("--path", default="/a2a", help="JSON-RPC 端点（默认 /a2a）")
    ap.add_argument("--concurrency", type=int, default=16, help="并发线程数")
    ap.add_argument("--count", type=int, default=1000, help="总提交数")
    ap.add_argument("--kind", default="hello", help="任务 kind")
    ap.add_argument("--timeout", type=float, default=30.0, help="单请求超时秒数")
    args = ap.parse_args(argv)

    endpoint = args.url.rstrip("/") + args.path
    latencies: List[float] = []
    errors = [0]
    lock = threading.Lock()
    next_idx = [0]
    count = args.count

    def worker() -> None:
        while True:
            with lock:
                if next_idx[0] >= count:
                    return
                idx = next_idx[0]
                next_idx[0] += 1
            payload = _make_payload(args.kind, idx)
            start = time.perf_counter()
            try:
                status = _post_json(endpoint, payload, args.timeout)
                ok = 200 <= status < 300
            except (urllib.error.URLError, OSError, ValueError):
                ok = False
            elapsed = time.perf_counter() - start
            with lock:
                if ok:
                    latencies.append(elapsed)
                else:
                    errors[0] += 1

    threads = [threading.Thread(target=worker) for _ in range(max(1, args.concurrency))]
    t0 = time.perf_counter()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    total_wall = time.perf_counter() - t0

    latencies.sort()
    ok = len(latencies)
    print("=" * 52)
    print("tasklane loadgen 结果")
    print("=" * 52)
    print("目标端点     :", endpoint)
    print("并发 / 总数  :", args.concurrency, "/", count)
    print("成功 / 失败  :", ok, "/", errors[0])
    if ok:
        print("吞吐(req/s) : %.1f" % (ok / total_wall if total_wall > 0 else 0.0))
        print("墙钟总耗时   : %.3fs" % total_wall)
        print("p50 (ms)     : %.2f" % (_percentile(latencies, 50) * 1000))
        print("p95 (ms)     : %.2f" % (_percentile(latencies, 95) * 1000))
        print("p99 (ms)     : %.2f" % (_percentile(latencies, 99) * 1000))
        print("mean/median  : %.2f / %.2f ms" % (statistics.mean(latencies) * 1000, statistics.median(latencies) * 1000))
        print("max (ms)     : %.2f" % (max(latencies) * 1000))
    else:
        print("没有任何成功请求，检查网关是否可达、端点是否正确。")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
