"""执行车道（lane）：把线程池按任务类型切分成互相隔离的小池子。

**为什么要把线程池分成多条 lane？**

一个纯 FIFO 的线程池最怕「长任务占满」。设想 8 个 worker 全在跑 30 分钟的报表任务，
这时来了一堆 50ms 的轻量任务（查状态、发通知）——它们排在长任务后面，要等半小时，
表现为「系统卡死」。这叫**队头阻塞 / 饥饿**。

分道是成本最低的隔离手段：让长任务待在 ``bulk`` 道、短任务待在 ``critical``/``default`` 道，
各自有独立并发额度。长任务把 ``bulk`` 占满，也动不了 ``critical`` 的一根线程。
比「优先级抢占调度」「独立进程池」都简单，却能消除绝大多数饥饿问题。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional


@dataclass
class Lane:
    """一条 lane：并发上限 + 优先级（priority 越小越先被调度）。"""

    name: str
    max_concurrency: int = 4
    priority: int = 100


class LaneManager:
    """lane 的运行时管理：定义、选取、并发计数。

    用 ``threading.Semaphore`` 做并发闸门：``acquire(blocking=False)`` 拿不到说明
    这条道满了，调用方应当把这批任务留到下一轮。计数 ``in_flight`` 单独维护，
    供 ``pick`` 在不真正占用的前提下估算剩余容量。
    """

    def __init__(self, lanes: Optional[List[Lane]] = None) -> None:
        self._lock = threading.RLock()
        self._lanes: Dict[str, Lane] = {}
        self._sem: Dict[str, threading.Semaphore] = {}
        self._in_flight: Dict[str, int] = {}
        for lane in lanes or []:
            self.define(lane)

    # ------------------------------------------------------------------ 定义
    def define(self, lane: Lane) -> Lane:
        with self._lock:
            self._lanes[lane.name] = lane
            # 并发上限至少 1，0 或负数会让 Semaphore 永远拿不到
            cap = max(1, int(lane.max_concurrency))
            self._sem[lane.name] = threading.Semaphore(cap)
            self._in_flight.setdefault(lane.name, 0)
        return lane

    def lanes(self) -> List[Lane]:
        with self._lock:
            return [self._lanes[n] for n in sorted(self._lanes.keys())]

    def has(self, name: str) -> bool:
        with self._lock:
            return str(name) in self._lanes

    def get(self, name: str) -> Optional[Lane]:
        with self._lock:
            return self._lanes.get(str(name))

    # ------------------------------------------------------------------ 调度
    def _lane_of(self, task: Any) -> str:
        """从任务推断它属于哪条道：优先 metadata.lane，其次 kind 同名，最后 default。"""
        md = getattr(task, "metadata", None) or {}
        name = md.get("lane") if isinstance(md, dict) else None
        if name and name in self._lanes:
            return str(name)
        kind = getattr(task, "kind", None)
        if kind and kind in self._lanes:
            return str(kind)
        return "default" if "default" in self._lanes else (self.lanes()[0].name if self._lanes else "default")

    def pick(self, candidates: List[Any]) -> List[Any]:
        """按 lane 优先级排序并裁剪到各道剩余容量以内。

        只**估算**容量、不真正占用（真正的占用在 ``acquire``），因为 pick 只是
        「这一轮该处理谁」的建议，实际并发由 acquire 兜底。
        """
        with self._lock:
            if not self._lanes:
                return list(candidates)
            # 剩余容量快照
            headroom = {
                name: max(0, self._lanes[name].max_concurrency - self._in_flight.get(name, 0))
                for name in self._lanes
            }
            order = {name: self._lanes[name].priority for name in self._lanes}

        def sort_key(t: Any):
            name = self._lane_of(t)
            return (order.get(name, 10 ** 6), str(getattr(t, "created_at", "") or ""))

        picked: List[Any] = []
        for task in sorted(candidates, key=sort_key):
            name = self._lane_of(task)
            if headroom.get(name, 0) > 0:
                headroom[name] -= 1
                picked.append(task)
        return picked

    def in_flight(self, lane: str) -> int:
        with self._lock:
            return int(self._in_flight.get(str(lane), 0))

    def acquire(self, lane: str) -> bool:
        """非阻塞地占用一个并发槽；拿到返回 True，满了返回 False。"""
        with self._lock:
            sem = self._sem.get(str(lane))
        if sem is None:
            return True  # 未定义的 lane 不限制
        ok = sem.acquire(blocking=False)
        if ok:
            with self._lock:
                self._in_flight[str(lane)] = self._in_flight.get(str(lane), 0) + 1
        return ok

    def release(self, lane: str) -> None:
        with self._lock:
            sem = self._sem.get(str(lane))
            if self._in_flight.get(str(lane), 0) > 0:
                self._in_flight[str(lane)] -= 1
        if sem is not None:
            try:
                sem.release()
            except ValueError:
                pass

    # ------------------------------------------------------------------ 默认
    @classmethod
    def with_defaults(cls) -> "LaneManager":
        """三条默认道：critical(2) / default(4) / bulk(8)。

        数值是经验值：critical 给小并发（它通常重要、要留余量），
        bulk 给大并发（它长、多、互相不敏感）。priority 越小越先。
        """
        return cls(
            [
                Lane("critical", max_concurrency=2, priority=10),
                Lane("default", max_concurrency=4, priority=100),
                Lane("bulk", max_concurrency=8, priority=500),
            ]
        )

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            return {
                name: {
                    "maxConcurrency": lane.max_concurrency,
                    "priority": lane.priority,
                    "inFlight": self._in_flight.get(name, 0),
                }
                for name, lane in self._lanes.items()
            }


__all__ = ["Lane", "LaneManager"]
