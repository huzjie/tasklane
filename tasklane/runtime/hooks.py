"""生命周期钩子：任务创建/领取/暂停/恢复/完成/失败/取消/产出。

**为什么钩子里的异常必须被吞掉？**

钩子是「附带的观察者」，不是主流程的一部分。用户注册一个 webhook 想接收
「任务完成」通知，结果那个 webhook 服务挂了 —— 如果异常往外冒，会把
「任务其实已经成功」这件事变成一个失败事务，主流程被一个可选的旁路拖垮。
这类事故在真实系统里极其常见（监控回调、审计上报、通知推送）。

所以约定：**任何钩子抛出的异常都在 fire() 内部被捕获、记 warning、然后丢弃**。
主流程永远不知道钩子失败过。代价是钩子失败只能靠日志发现，这是有意的取舍：
可观测性可以降级，正确性不能。

**为什么 webhook 放在 runtime 而不是 gateway？**

因为它是一个**副作用**：真的对外发了一次 HTTP 请求。既然有副作用，就必须
受重放保护 —— 任务挂起重跑时，同一个「任务完成」webhook 绝不能发两次。
把它放在 runtime，就能与 ``ctx.effect(...)`` 的 ReplayGuard 共享同一套去重逻辑；
放在 gateway 层则脱离了重放上下文，很容易被重复触发。
"""

from __future__ import annotations

import json
import logging
import threading
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("tasklane.runtime.hooks")

# 钩子函数签名：接收一个 payload（dict），无返回值。
HookFn = Callable[[Dict[str, Any]], None]


class Hooks:
    """简单的「事件 -> 回调列表」分发器（所有异常吞掉）。"""

    ON_CREATE = "on_create"
    ON_CLAIM = "on_claim"
    ON_PAUSE = "on_pause"
    ON_RESUME = "on_resume"
    ON_COMPLETE = "on_complete"
    ON_FAIL = "on_fail"
    ON_CANCEL = "on_cancel"
    ON_ARTIFACT = "on_artifact"

    # 运行时内部还会用到这两个（不进 ON_* 语义表，但允许订阅）
    ON_RETRY = "on_retry"

    def __init__(self) -> None:
        self._subs: Dict[str, List[HookFn]] = {}
        self._lock = threading.Lock()

    def on(self, event: str, fn: HookFn) -> HookFn:
        """注册一个钩子，返回原函数便于做装饰器。"""
        with self._lock:
            self._subs.setdefault(str(event), []).append(fn)
        return fn

    def off(self, event: str, fn: HookFn) -> None:
        with self._lock:
            try:
                self._subs.get(str(event), []).remove(fn)
            except ValueError:
                pass

    def fire(self, event: str, payload: Optional[Dict[str, Any]] = None) -> int:
        """触发事件，返回成功执行的回调数。

        每个回调单独 try/except：一个订阅者炸了不影响其它订阅者，更不影响主流程。
        """
        with self._lock:
            subs = list(self._subs.get(str(event), []))
        if not subs:
            return 0
        data = dict(payload or {})
        data.setdefault("event", event)
        ok = 0
        for fn in subs:
            try:
                fn(data)
                ok += 1
            except Exception as exc:  # noqa: BLE001 - 钩子异常必须吞掉，见模块注释
                logger.warning("hook %r 执行失败（已忽略）：%s", event, exc)
        return ok

    def events(self) -> List[str]:
        with self._lock:
            return sorted(self._subs.keys())


class HookBus:
    """多订阅者 + 优先级排序的钩子总线。

    与 ``Hooks`` 的区别：同一个事件可以有多个订阅者，按 ``priority`` 从小到大执行
    （小的先跑，便于「先做高危审计、再做通知」这种排序）。同样吞异常。
    """

    def __init__(self) -> None:
        # event -> [(priority, seq, fn)]
        self._subs: Dict[str, List[Tuple[int, int, HookFn]]] = {}
        self._seq = 0
        self._lock = threading.Lock()

    def subscribe(self, event: str, fn: HookFn, priority: int = 0) -> None:
        with self._lock:
            self._seq += 1
            self._subs.setdefault(str(event), []).append((int(priority), self._seq, fn))
            # 稳定排序：priority 相同时按注册顺序
            self._subs[str(event)].sort(key=lambda t: (t[0], t[1]))

    def unsubscribe(self, event: str, fn: HookFn) -> None:
        with self._lock:
            lst = self._subs.get(str(event), [])
            self._subs[str(event)] = [t for t in lst if t[2] is not fn]

    def fire(self, event: str, payload: Optional[Dict[str, Any]] = None) -> int:
        with self._lock:
            subs = list(self._subs.get(str(event), []))
        data = dict(payload or {})
        data.setdefault("event", event)
        ok = 0
        for _prio, _seq, fn in subs:
            try:
                fn(data)
                ok += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("hookbus %r 执行失败（已忽略）：%s", event, exc)
        return ok


def webhook_hook(url: str, timeout: float = 3.0, headers: Optional[Dict[str, str]] = None) -> HookFn:
    """构造一个「POST JSON 到 URL」的钩子。

    失败（网络错、非 2xx、超时）只记日志、返回 None，绝不抛 —— 见模块注释。
    超时固定 3 秒：外部回调服务再慢也不该拖住任务生命周期，宁可丢弃这次通知。
    """

    def _hook(payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        req = urllib.request.Request(url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            req.add_header(str(k), str(v))
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - url 由使用者显式提供
                if getattr(resp, "status", 200) >= 300:
                    logger.warning("webhook %s 返回非 2xx：%s", url, getattr(resp, "status", "?"))
        except Exception as exc:  # noqa: BLE001 - 通知失败不影响主流程
            logger.warning("webhook %s 发送失败（已忽略）：%s", url, exc)

    return _hook


__all__ = [
    "HookFn",
    "Hooks",
    "HookBus",
    "webhook_hook",
]
