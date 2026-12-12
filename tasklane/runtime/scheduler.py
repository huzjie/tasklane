"""调度：周期任务、优先级队列、以及唯一的对外提交入口 Dispatcher。

**为什么提交只能走 Dispatcher 一个门？**

如果一个任务能从三个地方被创建（HTTP 接口、定时器、内部脚本各写一遍 INSERT），
那么「幂等键怎么写」「初始事件发不发」「钩子调不调」「lane 塞哪里」必然出现三种实现，
迟早不一致。把它们收敛到一个 ``submit`` 之后，所有创建语义只此一处，
新增提交来源只是换个调用方，不新增一处分叉。
"""

from __future__ import annotations

import heapq
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from tasklane.contract import (
    A2aTaskState,
    Conflict,
    TaskView,
    new_context_id,
    new_task_id,
    new_trace_id,
    normalize_idem_key,
    now_iso,
)
from tasklane.store import make_fingerprint
from tasklane.store.events import EVENT_CREATED

from .timeout import deadline_after

logger = logging.getLogger("tasklane.runtime.scheduler")


@dataclass
class Schedule:
    """一条周期任务定义。"""

    name: str
    handler: str
    interval_seconds: float
    lane: str = "default"
    idem_key_template: Optional[str] = None   # 例如 "cron:{name}:{window}"
    enabled: bool = True
    payload: Dict[str, Any] = field(default_factory=dict)
    # 上次触发的窗口编号（内部状态，不参与初始化）
    _last_window: Optional[int] = None


class PriorityQueue:
    """基于 heapq 的优先级队列，同优先级按插入序（FIFO）稳定出队。

    **为什么需要稳定序？** 想象一批 priority 都是 0 的任务，如果只按 priority 排序，
    出队顺序取决于堆内部结构，可能是 ABC 也可能是 CBA。对用户而言「我先提交的却没先跑」
    是不可预期、也无法重现的行为。用单调递增的计数器做次级键，就能保证真正的先进先出。
    """

    def __init__(self) -> None:
        self._heap: List[Tuple[int, int, str]] = []
        self._seq = 0
        self._lock = threading.Lock()

    def push(self, task_id: str, priority: int = 0) -> None:
        with self._lock:
            self._seq += 1
            heapq.heappush(self._heap, (int(priority), self._seq, str(task_id)))

    def pop(self) -> Optional[str]:
        with self._lock:
            if not self._heap:
                return None
            return heapq.heappop(self._heap)[2]

    def size(self) -> int:
        with self._lock:
            return len(self._heap)

    def peek(self) -> Optional[str]:
        with self._lock:
            return self._heap[0][2] if self._heap else None


class Dispatcher:
    """**唯一对外提交入口**：建 TaskView、写库、发事件、调钩子。"""

    def __init__(self, store: Tuple[Any, Any, Any, Any, Any, Any], registry: Any, lanes: Any = None, hooks: Any = None) -> None:
        self.db, self.tasks, self.events, self.leases, self.artifacts, self.idem = store
        self.registry = registry
        self.lanes = lanes
        self.hooks = hooks

    def submit(
        self,
        kind: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        lane: str = "default",
        context_id: Optional[str] = None,
        idem_key: Optional[str] = None,
        deadline_seconds: Optional[float] = None,
        parent_task_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> TaskView:
        """提交一个任务，返回它的 TaskView（幂等命中时返回既有任务）。"""
        spec = self.registry.get(kind)  # 未注册 -> NotFound，早失败
        body = dict(payload or {})

        idem_norm = normalize_idem_key(idem_key) if idem_key else None
        task_id = new_task_id()

        if idem_norm:
            fingerprint = make_fingerprint(body)
            # reserve 返回非 None 字符串 = 命中既有任务（相同指纹），直接回放
            existing = self.idem.reserve(idem_norm, fingerprint, task_id)
            if isinstance(existing, str):
                return self.tasks.get(existing)

        md = dict(metadata or {})
        md.setdefault("lane", lane)
        now = now_iso()
        view = TaskView(
            task_id=task_id,
            context_id=context_id or new_context_id(),
            state=A2aTaskState.TASK_STATE_SUBMITTED,
            result_type="task",
            kind=kind,
            input=body,
            max_attempts=int(getattr(spec.budget, "max_attempts", 3)),
            created_at=now,
            updated_at=now,
            trace_id=new_trace_id(),
            idem_key=idem_norm,
            parent_task_id=parent_task_id,
            deadline_at=deadline_after(deadline_seconds) if deadline_seconds else None,
            metadata=md,
        )

        try:
            self.tasks.insert(view)
        except Conflict:
            # 并发下同一 idem_key 被抢：读回既有任务返回（幂等重放）
            if idem_norm:
                alias = self.tasks.find_by_idem(idem_norm)
                if alias is not None:
                    return alias
            raise

        self.events.append(task_id, EVENT_CREATED, to_state=A2aTaskState.TASK_STATE_SUBMITTED, message="任务已提交", actor="dispatcher")
        if self.hooks is not None:
            try:
                self.hooks.fire("on_create", {"taskId": task_id, "kind": kind})
            except Exception:  # noqa: BLE001
                pass
        return view


class Scheduler:
    """定期把 ``Schedule`` 到期项提交成任务（简化版 cron）。"""

    def __init__(self, dispatcher: Dispatcher) -> None:
        self.dispatcher = dispatcher
        self._schedules: Dict[str, Schedule] = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def add(self, schedule: Schedule) -> Schedule:
        with self._lock:
            self._schedules[schedule.name] = schedule
        return schedule

    def remove(self, name: str) -> None:
        with self._lock:
            self._schedules.pop(str(name), None)

    def schedules(self) -> List[Schedule]:
        with self._lock:
            return list(self._schedules.values())

    def _window(self, schedule: Schedule, now: float) -> int:
        interval = max(1.0, float(schedule.interval_seconds))
        return int(now // interval)

    def due(self, now: Optional[float] = None) -> List[Schedule]:
        """返回当前时刻应该触发的 schedule 列表（每个窗口最多一次）。"""
        now = time.time() if now is None else float(now)
        out: List[Schedule] = []
        with self._lock:
            for s in self._schedules.values():
                if not s.enabled:
                    continue
                win = self._window(s, now)
                if s._last_window is None or win > s._last_window:
                    out.append(s)
        return out

    def tick(self) -> int:
        """触发所有到期任务，返回成功提交数。

        用 idem_key（模板含窗口号）去重：即使 tick 被并发调用多次，同一窗口
        也只会真正创建一个任务，避免「定时任务在一个窗口里提交两遍」的重复副作用。
        """
        now = time.time()
        count = 0
        for s in self.due(now):
            win = self._window(s, now)
            idem_key = None
            if s.idem_key_template:
                try:
                    idem_key = s.idem_key_template.format(name=s.name, window=win)
                except (KeyError, IndexError, ValueError):
                    idem_key = "cron:%s:%d" % (s.name, win)
            else:
                idem_key = "cron:%s:%d" % (s.name, win)
            try:
                self.dispatcher.submit(
                    s.handler,
                    dict(s.payload or {}),
                    lane=s.lane,
                    idem_key=idem_key,
                )
                with self._lock:
                    s._last_window = win
                count += 1
            except Exception:  # noqa: BLE001 - 单条 schedule 失败不影响其它
                logger.exception("触发 schedule %s 失败", s.name)
        return count

    def start(self, interval: float = 1.0) -> "Scheduler":
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, args=(float(interval),), name="scheduler", daemon=False)
        self._thread.start()
        return self

    def _loop(self, interval: float) -> None:
        try:
            while not self._stop.is_set():
                try:
                    self.tick()
                except KeyboardInterrupt:
                    self._stop.set()
                    break
                except Exception:  # noqa: BLE001
                    logger.exception("scheduler tick 异常")
                self._stop.wait(max(0.05, interval))
        except Exception:  # noqa: BLE001
            logger.exception("scheduler 线程异常退出")

    def stop(self) -> None:
        self._stop.set()

    def join(self, timeout: Optional[float] = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout=timeout)


__all__ = ["Schedule", "PriorityQueue", "Dispatcher", "Scheduler"]
