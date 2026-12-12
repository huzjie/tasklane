"""一键启动网关（含 supervisor 后台推进）。

为什么需要这个"胶水"函数：
手工起网关要按顺序做四件事——装配 Gateway、绑定端口、启动 supervisor 的
worker 线程、注册信号处理。顺序错一步就会"网关起来了但任务永远不动"
（supervisor 没启动）或"任务动了一半被 Ctrl-C 打断后库里有租约没释放"（没优雅关停）。
把顺序固化在这里，``tasklane serve`` 和 Python 里 ``serve(...)`` 用同一套流程。

**为什么 supervisor 从 config 里取而不是当参数：**
本项目的 runtime 由另一个子包实现，``serve`` 的调用方（CLI / 测试 / 集成代码）
拿到 supervisor 的方式各不相同。用配置槽位传递，可以不改函数签名就接入，
也不会出现"参数越来越多、旧调用方全都要改"的连锁改动。
"""

from __future__ import annotations

import sys
import threading
import time
from typing import Any, Dict, List, Optional

from .http import Gateway


def _log(line: str) -> None:
    try:
        sys.stderr.write(line.rstrip("\n") + "\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass


def _start_supervisor(supervisor: Any, workers: int) -> List[threading.Thread]:
    """尽力启动 supervisor 的后台推进。

    候选 API 按"最具体到最通用"排序：``start(workers=N)`` > ``start()`` >
    ``run_forever()``（每 worker 一线程） > ``tick()`` 轮询（兜底）。
    并行开发期不能假设 runtime 的方法名，所以这里按能力探测；
    探测失败只记一条日志，不阻止网关启动——"能查询但暂时不推进"
    比"整个服务起不来"好得多，而且客户端会看到 working 状态而不是 connection refused。
    """
    if supervisor is None:
        return []
    threads: List[threading.Thread] = []

    start = getattr(supervisor, "start", None)
    if callable(start):
        for kwargs in ({"workers": int(workers)}, {}):
            try:
                start(**kwargs)
                return threads
            except TypeError:
                continue
            except Exception as exc:  # noqa: BLE001
                _log("supervisor.start 失败：{0}".format(exc))
                return threads

    for name in ("run_forever", "serve_forever", "run"):
        fn = getattr(supervisor, name, None)
        if not callable(fn):
            continue
        for index in range(max(1, int(workers))):
            thread = threading.Thread(
                target=_guard(fn), name="tasklane-worker-{0}".format(index), daemon=True
            )
            thread.start()
            threads.append(thread)
        return threads

    tick = getattr(supervisor, "tick", None) or getattr(supervisor, "step", None)
    if callable(tick):

        def pump() -> None:
            # 兜底轮询：100ms 一次，足够灵敏，也不会把 CPU 吃满
            while True:
                try:
                    tick()
                except Exception as exc:  # noqa: BLE001
                    _log("supervisor tick 异常：{0}".format(exc))
                time.sleep(0.1)

        thread = threading.Thread(target=pump, name="tasklane-worker-pump", daemon=True)
        thread.start()
        threads.append(thread)
        return threads

    _log("supervisor 无可识别的启动入口，网关将以只读/被动模式运行")
    return threads


def _guard(fn: Any) -> Any:
    """包一层异常隔离：单个 worker 崩掉不该带走整个进程。"""

    def wrapper() -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            _log("worker 退出：{0}".format(exc))

    return wrapper


def serve(
    store: Any = None,
    registry: Any = None,
    host: str = "127.0.0.1",
    port: int = 8787,
    workers: int = 2,
    config: Optional[Dict[str, Any]] = None,
) -> None:
    """起网关并阻塞到 Ctrl-C。

    端口传 0 时由内核分配，真实地址会打印出来（测试/CI 必须用这种方式，
    否则并行跑两个测试就会互撞端口，然后被误判成 flaky）。
    """
    cfg: Dict[str, Any] = dict(config or {})
    cfg["host"] = host
    cfg["port"] = int(port)
    supervisor = cfg.pop("supervisor", None)
    cfg.setdefault("workers", int(workers))

    gateway = Gateway(store=store, registry=registry, supervisor=supervisor, config=cfg)
    server = gateway.build_app()

    print("tasklane gateway listening on {0}".format(server.url), flush=True)
    print(
        "  MCP   -> POST {0}/rpc        (JSON-RPC 2.0, tasks/get 轮询)".format(server.url),
        flush=True,
    )
    print("  A2A   -> POST {0}/a2a        (JSON-RPC 2.0)".format(server.url), flush=True)
    print("  Card  -> GET  {0}/.well-known/agent-card.json".format(server.url), flush=True)
    print("  Health-> GET  {0}/healthz".format(server.url), flush=True)

    threads = _start_supervisor(supervisor, workers)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        # Ctrl-C 是**正常**关停路径，不该打印堆栈（用户每次退出都看到
        # KeyboardInterrupt traceback 会以为是崩溃）
        print("\nshutting down...", flush=True)
    finally:
        gateway.shutdown()
        for thread in threads:
            thread.join(timeout=1.0)


__all__ = ["serve"]
