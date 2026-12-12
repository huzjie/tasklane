"""handler 注册表与 lane 定义注册表。

**为什么 handler 要注册而不是被直接 import 调用？**

编排层的入口是「按 kind 派发」：一个任务落库时只存了 ``kind="render_report"``，
worker 需要在不 import 业务代码的前提下把 kind 解析成可调用对象。注册表提供
这层「名字 -> HandlerFn + 预算 + schema」的映射，让 runtime 与业务代码解耦：

* 业务方只需 ``@registry.register("render_report")``；
* runtime 只依赖 ``registry.get(kind)``；
* CLI 的 ``list`` 命令能通过 ``snapshot()`` 拿到纯可序列化的目录，不必 import 全部 handler。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from tasklane.contract import Budget, NotFound

# handler 函数签名：接收 TaskContext，返回可选的 output dict。
HandlerFn = Callable[[Any], Optional[dict]]


@dataclass
class HandlerSpec:
    """一个 handler 的完整描述（注册项）。"""

    name: str
    func: HandlerFn
    budget: Budget = field(default_factory=Budget)
    version: str = "1"
    description: str = ""
    input_schema: Optional[dict] = None
    output_schema: Optional[dict] = None
    tags: Tuple[str, ...] = ()
    idempotent: bool = True          # 是否「纯重放安全」的声明，供审计参考
    max_concurrency: int = 0         # 0 = 不限；>0 时同一 kind 同时最多跑几个

    def to_dict(self) -> Dict[str, Any]:
        """可序列化视图（CLI 的 list 命令直接用）。"""
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "tags": list(self.tags),
            "idempotent": self.idempotent,
            "maxConcurrency": self.max_concurrency,
            "budget": {
                "maxAttempts": self.budget.max_attempts,
                "maxSeconds": self.budget.max_seconds,
                "maxArtifactBytes": self.budget.max_artifact_bytes,
                "maxParts": self.budget.max_parts,
                "maxDepth": self.budget.max_depth,
            },
            "inputSchema": self.input_schema,
            "outputSchema": self.output_schema,
        }


class Registry:
    """handler 注册表（线程安全）。"""

    def __init__(self) -> None:
        self._specs: Dict[str, HandlerSpec] = {}
        self._lock = threading.RLock()

    def register(
        self,
        name: str,
        budget: Optional[Budget] = None,
        **kwargs: Any
    ) -> Callable[[HandlerFn], HandlerFn]:
        """装饰器：把函数登记成名为 ``name`` 的 handler。

        额外参数（version / description / input_schema / tags / idempotent /
        max_concurrency）透传给 ``HandlerSpec``。
        """

        def decorate(fn: HandlerFn) -> HandlerFn:
            spec = HandlerSpec(name=name, func=fn, budget=budget or Budget(), **kwargs)
            self.add(spec)
            return fn

        return decorate

    def add(self, spec: HandlerSpec) -> None:
        with self._lock:
            self._specs[str(spec.name)] = spec

    def get(self, name: str) -> HandlerSpec:
        """取 handler；不存在抛 ``NotFound(code=HANDLER_NOT_FOUND)``。"""
        with self._lock:
            spec = self._specs.get(str(name))
        if spec is None:
            raise NotFound("handler 未注册：%s" % name, code="HANDLER_NOT_FOUND")
        return spec

    def has(self, name: str) -> bool:
        with self._lock:
            return str(name) in self._specs

    def names(self) -> List[str]:
        with self._lock:
            return sorted(self._specs.keys())

    def all(self) -> List[HandlerSpec]:
        with self._lock:
            return [self._specs[n] for n in sorted(self._specs.keys())]

    def find_by_tag(self, tag: str) -> List[HandlerSpec]:
        t = str(tag)
        with self._lock:
            return [s for s in self._specs.values() if t in (s.tags or ())]

    def snapshot(self) -> Dict[str, Any]:
        """导出可序列化的 handler 目录（给 CLI ``list`` 用）。"""
        with self._lock:
            return {"handlers": [self._specs[n].to_dict() for n in sorted(self._specs.keys())]}


@dataclass
class LaneDef:
    """一条 lane 的定义（注册在 LaneRegistry，最终交给 lanes.LaneManager）。"""

    name: str
    max_concurrency: int = 4
    priority: int = 100


class LaneRegistry:
    """lane 定义注册表。与 Registry 同构，但存的是 ``LaneDef``。"""

    def __init__(self) -> None:
        self._lanes: Dict[str, LaneDef] = {}
        self._lock = threading.RLock()

    def define(self, name: str, max_concurrency: int = 4, priority: int = 100) -> LaneDef:
        lane = LaneDef(name=str(name), max_concurrency=int(max_concurrency), priority=int(priority))
        with self._lock:
            self._lanes[str(name)] = lane
        return lane

    def add(self, lane: LaneDef) -> None:
        with self._lock:
            self._lanes[str(lane.name)] = lane

    def get(self, name: str) -> LaneDef:
        with self._lock:
            lane = self._lanes.get(str(name))
        if lane is None:
            raise NotFound("lane 未定义：%s" % name, code="LANE_NOT_FOUND")
        return lane

    def all(self) -> List[LaneDef]:
        with self._lock:
            return [self._lanes[n] for n in sorted(self._lanes.keys())]


# 模块级默认注册表：方便示例和单文件脚本直接 ``from tasklane.runtime.registry import GLOBAL``
GLOBAL: Registry = Registry()
_DEFAULT_LOCK = threading.Lock()
_default: Optional[Registry] = None


def get_default_registry() -> Registry:
    """返回进程内唯一的默认 Registry（懒加载）。

    不用「import 时立刻 new 一个」的原因是：测试可能要干净隔离，延迟构造让
    ``reset`` 更简单。这里用双重检查锁，避免多线程同时初始化两个实例。
    """
    global _default
    if _default is None:
        with _DEFAULT_LOCK:
            if _default is None:
                _default = GLOBAL
    return _default


__all__ = [
    "HandlerFn",
    "HandlerSpec",
    "Registry",
    "LaneDef",
    "LaneRegistry",
    "GLOBAL",
    "get_default_registry",
]
