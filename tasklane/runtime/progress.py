"""进度上报、ETA 估算与租约心跳。

**为什么进度更新要节流（throttle）？**

前端轮询客户端通常 200ms 拉一次状态，而一个 handler 的循环可能每几毫秒就
调一次 ``reporter.update()``。不加限制的话，一条 10 万次迭代的任务会往
``task_events`` 里写 10 万条进度事件 —— 事件表被刷爆，WAL 膨胀，列表查询变慢，
而用户真正看到的只是「进度条跳得很快」。所以按 ``min_interval`` 做时间节流：
间隔不足的更新**直接丢弃**，只保留最近的、有意义的几次。

这是「代价不对称」的又一个例子：进度丢几条只是体验差一点，事件表被打爆是灾难。
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Any, Deque, Iterator, Optional, Tuple

logger = logging.getLogger("tasklane.runtime.progress")


class ProgressReporter:
    """按任务写进度事件（带时间节流）。

    依赖 ``ctx.events`` 与 ``ctx.task.task_id``：进度是一类轻量事件，
    直接走事件表，不经过 handler 返回值，也不需要幂等（丢几条无所谓）。
    """

    def __init__(self, ctx: Any, min_interval: float = 0.5) -> None:
        self._ctx = ctx
        self._min_interval = max(0.0, float(min_interval))
        self._last = 0.0
        self._lock = threading.Lock()
        self._last_fraction: Optional[float] = None

    def update(self, fraction: float, message: str = "") -> bool:
        """上报一个进度（0~1）。返回是否真的写入了事件（被节流则返回 False）。

        节流只拦「太频繁」的更新；进度**回退**（比如重跑）也允许写，
        因为它是一个新阶段的真实信号，不是噪音。
        """
        try:
            frac = float(fraction)
        except (TypeError, ValueError):
            return False
        frac = 0.0 if frac < 0.0 else (1.0 if frac > 1.0 else frac)

        now = time.monotonic()
        with self._lock:
            if self._min_interval > 0 and (now - self._last) < self._min_interval:
                # 距上次写入太近，丢弃 —— 见模块注释
                return False
            self._last = now
            self._last_fraction = frac

        try:
            task_id = getattr(getattr(self._ctx, "task", None), "task_id", "")
            events = getattr(self._ctx, "events", None)
            if events is not None and task_id:
                events.append(
                    task_id,
                    "progress",
                    message=message,
                    data={"progress": frac},
                    actor="handler",
                )
                return True
        except Exception as exc:  # noqa: BLE001 - 进度失败不能影响主流程
            logger.debug("写进度事件失败（已忽略）：%s", exc)
        return False

    def steps(self, total: int) -> Iterator[int]:
        """``for i in reporter.steps(10):`` —— 每次迭代自动上报 i/total。

        迭代值从 1 开始（``i/total`` 表示「已完成 i 步」），调用方拿来当计数器用即可。
        """
        total = max(1, int(total))
        for i in range(1, total + 1):
            self.update(i / float(total))
            yield i

    def done(self, message: str = "完成") -> bool:
        return self.update(1.0, message)


class Eta:
    """滑动窗口的剩余时间估算。

    只保留最近一段观测，用「窗口内完成量的增速」外推剩余，而不是用全程平均：
    任务前半段往往慢（冷启动、拉数据），用全程平均会系统性高估剩余时间。
    窗口让估算对「最近变快/变慢」更敏感。
    """

    def __init__(self, window: int = 8) -> None:
        self._obs: Deque[Tuple[float, float]] = deque(maxlen=max(2, int(window)))
        self._total = 0.0
        self._lock = threading.Lock()

    def observe(self, done: float, total: float) -> None:
        with self._lock:
            self._total = max(0.0, float(total))
            self._obs.append((time.monotonic(), max(0.0, float(done))))

    def eta_seconds(self) -> Optional[float]:
        """估算剩余秒数；样本不足或进度停顿时返回 None。"""
        with self._lock:
            if len(self._obs) < 2 or self._total <= 0:
                return None
            t0, d0 = self._obs[0]
            t1, d1 = self._obs[-1]
            dt = t1 - t0
            dd = d1 - d0
            if dt <= 0 or dd <= 0:
                return None  # 没有推进，无法外推
            rate = dd / dt  # 每秒完成量
            remaining = self._total - d1
            if remaining <= 0:
                return 0.0
            return remaining / rate


class Heartbeat:
    """后台线程定期给租约续命。

    **续租失败要立刻置 lost 让主流程退出。** 续租失败说明租约已被别的 worker
    接管（本 worker 的 token 不再匹配）——此时继续执行会产生「双写」，覆盖新
    worker 的结果。所以一旦 ``heartbeat`` 返回 False，立刻把 ``lost`` 置 True，
    主流程（``ctx.check_cancel`` / worker 的 fencing 检查）会据此中止，不再写库。
    """

    def __init__(
        self,
        leases: Any,
        task_id: str,
        owner: str,
        token: str,
        interval: float = 10.0,
        ttl: float = 30.0,
    ) -> None:
        self._leases = leases
        self._task_id = task_id
        self._owner = owner
        self._token = token
        self._interval = max(0.1, float(interval))
        self._ttl = float(ttl)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.lost = False
        self._lock = threading.Lock()

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                ok = self._leases.heartbeat(self._task_id, self._owner, self._token, self._ttl)
            except Exception as exc:  # noqa: BLE001 - 续租异常也按「丢租约」处理
                logger.warning("租约续期异常（视为丢失）：%s", exc)
                ok = False
            if not ok:
                with self._lock:
                    self.lost = True
                logger.warning("任务 %s 续租失败，租约已丢失，停止心跳", self._task_id)
                return

    def start(self) -> "Heartbeat":
        if self._thread is not None:
            return self
        self._thread = threading.Thread(target=self._loop, name="hb-%s" % self._task_id, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def is_lost(self) -> bool:
        with self._lock:
            return self.lost


__all__ = ["ProgressReporter", "Eta", "Heartbeat"]
