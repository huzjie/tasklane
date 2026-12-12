"""Supervisor：在一个进程里管理多个 worker 线程，提供健康检查与回收。

**为什么优雅关闭不能直接杀 daemon 线程？**

Python 线程没有「安全终止」原语。如果我把它设成 daemon，进程退出时它会被**硬杀**——
而它很可能正停在一个 SQLite 写事务中间（BEGIN 已发、COMMIT 未发）。硬杀会留下
一个写到一半的事务：要么被 SQLite 回滚（丢失本轮工作，任务卡在 working 直到租约过期），
要么更糟，WAL 里留下需要恢复的状态。更隐蔽的是：硬杀发生在 `update` 之后、`leases.release`
之前，任务会带着「我还在跑」的租约躺尸，直到 TTL 过期才被别人捡走。

所以正确做法是**协作式关闭**：先 ``stop()``（置停止标志，worker 在下一轮循环检查到就退出），
``join`` 等它把手头这个任务跑完（worker 在每个任务边界检查标志），超过超时才不得不放弃。
这样绝大多数关闭都发生在任务之间的干净边界上，不会产生半截事务。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from tasklane.contract import now_iso

from .lanes import LaneManager
from .retry import DeadLetterQueue
from .worker import Worker, WorkerConfig

logger = logging.getLogger("tasklane.runtime.supervisor")


class Supervisor:
    """进程内多 worker 管理器。"""

    def __init__(
        self,
        store: Tuple[Any, Any, Any, Any, Any, Any],
        registry: Any,
        lanes: Optional[LaneManager] = None,
        workers: int = 4,
        config: Optional[WorkerConfig] = None,
        hooks: Any = None,
        dead_letters: Optional[DeadLetterQueue] = None,
    ) -> None:
        self.db, self.tasks, self.events, self.leases, self.artifacts, self.idem = store
        self.registry = registry
        self.lanes = lanes or LaneManager.with_defaults()
        self.n_workers = max(1, int(workers))
        self._base_config = config or WorkerConfig()
        self.hooks = hooks
        self.dead_letters = dead_letters or DeadLetterQueue()
        self._workers: List[Worker] = []
        self._lock = threading.RLock()
        self._started = False

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> "Supervisor":
        with self._lock:
            if self._started:
                return self
            if not self._workers:
                lanes = self.lanes.lanes()
                for i in range(self.n_workers):
                    # 轮流分配到不同 lane，让长短任务天然隔离（见 lanes.py）
                    lane_name = lanes[i % len(lanes)].name if lanes else self._base_config.lane
                    cfg = WorkerConfig(
                        lane=lane_name,
                        poll_interval=self._base_config.poll_interval,
                        lease_seconds=self._base_config.lease_seconds,
                        heartbeat_interval=self._base_config.heartbeat_interval,
                        batch=self._base_config.batch,
                        drain=self._base_config.drain,
                        max_idle_loops=self._base_config.max_idle_loops,
                        seal_key=self._base_config.seal_key,
                    )
                    w = Worker(store=(self.db, self.tasks, self.events, self.leases, self.artifacts, self.idem),
                               registry=self.registry, config=cfg, hooks=self.hooks, logger=logger)
                    w.dead_letters = self.dead_letters
                    self._workers.append(w)
            for w in self._workers:
                w.start()
            self._started = True
        return self

    def stop(self, timeout: float = 10.0) -> None:
        """优雅关闭：置停止标志 -> join（等当前任务跑完）-> 超时才放弃。"""
        with self._lock:
            workers = list(self._workers)
        for w in workers:
            w.stop()
        deadline = time.monotonic() + max(0.0, timeout)
        for w in workers:
            remain = max(0.0, deadline - time.monotonic())
            w.join(timeout=remain)
        with self._lock:
            self._started = False
        logger.info("supervisor 已停止（%d 个 worker）", len(workers))

    def wait_idle(self, timeout: Optional[float] = None) -> bool:
        """等待「没有可跑任务」为止；返回是否在超时前达成。"""
        start = time.monotonic()
        while True:
            if self.backlog() == 0:
                return True
            if timeout is not None and (time.monotonic() - start) >= timeout:
                return False
            time.sleep(0.2)

    # ------------------------------------------------------------------ 观测
    def backlog(self) -> int:
        """待处理任务数（SUBMITTED + WORKING 里尚未到终态的）。"""
        try:
            counts = self.tasks.count_by_state()
        except Exception:  # noqa: BLE001
            return 0
        return int(counts.get("TASK_STATE_SUBMITTED", 0)) + int(counts.get("TASK_STATE_WORKING", 0))

    def health(self) -> Dict[str, Any]:
        """每个 worker 的状态 + 库健康 + 积压数。"""
        with self._lock:
            workers = [w.stats() for w in self._workers]
        try:
            integrity = self.db.integrity_check()
        except Exception as exc:  # noqa: BLE001
            integrity = "error: %s" % exc
        try:
            counts = self.tasks.count_by_state()
        except Exception:  # noqa: BLE001
            counts = {}
        return {
            "started": self._started,
            "workers": workers,
            "worker_count": len(workers),
            "alive": sum(1 for w in workers if w.get("running")),
            "backlog": self.backlog(),
            "state_counts": counts,
            "db_integrity": integrity,
            "lanes": self.lanes.snapshot(),
            "dead_letters": len(self.dead_letters),
        }

    # ------------------------------------------------------------------ 回收
    def reap(self) -> Dict[str, int]:
        """清理过期租约 + 回收过期任务的租约标记 + 清理死信。"""
        now = now_iso()
        cleaned_leases = 0
        requeued = 0
        try:
            cleaned_leases = len(self.leases.sweep_expired(now))
        except Exception:  # noqa: BLE001
            logger.exception("清理过期租约失败")
        try:
            requeued = int(self.tasks.requeue_expired(now))
        except Exception:  # noqa: BLE001
            logger.exception("回收过期任务失败")
        drained = len(self.dead_letters.drain())
        return {"leases_swept": cleaned_leases, "requeued": requeued, "dead_letters_drained": drained}

    # ------------------------------------------------------------------ 便捷
    def workers(self) -> List[Worker]:
        with self._lock:
            return list(self._workers)


__all__ = ["Supervisor"]
