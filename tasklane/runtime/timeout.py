"""协作式超时：Deadline、软超时上下文、以及一个便利包装。

**为什么不用 ``signal.alarm`` 做超时？**

三个致命限制让它在编排层根本不能用：

1. 信号只在**主线程**可用。worker 大多跑在后台线程里，``signal.alarm`` 会直接抛
   ``ValueError: signal only works in main thread``；
2. Windows 上不支持 ``SIGALRM``，而本项目要跨平台；
3. 即便能发信号，Python 的信号处理器只能在**字节码之间**执行，无法中断一个
   卡在 C 扩展里（``time.sleep``、网络 recv、大文件读）的调用 —— 恰恰是这些
   才是真正需要超时兜底的场景。

所以选择**协作式中断**：设置一个「已超时」标志，由 handler 在可控的检查点
（``ctx.check_deadline()``）主动抛 ``TaskTimeout`` 退出。它不能打断失控的 C 调用，
但能保证 handler 在每个循环、每次 await 间隙都有机会体面收场 —— 这是 Python 里
唯一可靠、可移植的选项。真正防「卡死」要靠租约过期把任务判给别的 worker。
"""

from __future__ import annotations

import contextlib
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator, Optional

_ISO_FMT = "%Y-%m-%dT%H:%M:%SZ"


class Deadline:
    """一个绝对的截止时刻，基于单调时钟（``time.monotonic``）。

    用单调时钟而非墙钟：墙钟会被 NTP 校正、用户改系统时间，导致「剩余时间」瞬间
    变成负数或突然变长。单调时钟只保证向前，用它测「还剩几秒」才可靠。
    """

    def __init__(self, seconds: Optional[float]) -> None:
        if seconds is None:
            self._end = None  # 无截止
        else:
            self._end = time.monotonic() + max(0.0, float(seconds))

    def remaining(self) -> Optional[float]:
        """剩余秒数（不为负）；无截止返回 None。"""
        if self._end is None:
            return None
        return max(0.0, self._end - time.monotonic())

    def expired(self) -> bool:
        if self._end is None:
            return False
        return time.monotonic() >= self._end

    def __enter__(self) -> "Deadline":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


def deadline_after(seconds: Optional[float]) -> Optional[str]:
    """``now`` 之后 ``seconds`` 秒的 ISO 字符串（写进 task.deadline_at）。

    ``None`` 表示无截止，返回 None。用墙钟（``now_iso``）是因为要落库、要给外部看，
    必须是人能读、能与其他节点对齐的时间；单调时钟只用于进程内测间隔。
    """
    if seconds is None:
        return None
    dt = datetime.now(timezone.utc) + timedelta(seconds=float(seconds))
    return dt.strftime(_ISO_FMT)


class SoftTimeout:
    """一个可被轮询的「软超时」标志 + 定时触发的回调。

    内部起一个 ``threading.Timer``：到点时把 ``expired`` 置 True 并调用 ``on_timeout``。
    它**不杀死任何线程**（Python 无法安全地强杀线程），只提供标志与通知；
    真正的退出由 handler 在检查点读到标志后自己完成（见模块注释）。
    """

    def __init__(self, seconds: Optional[float], on_timeout: Optional[Callable[[], None]] = None) -> None:
        self._seconds = seconds
        self._on_timeout = on_timeout
        self._lock = threading.Lock()
        self._expired = False
        self._timer: Optional[threading.Timer] = None

    def _fire(self) -> None:
        with self._lock:
            self._expired = True
        if self._on_timeout is not None:
            try:
                self._on_timeout()
            except Exception:  # noqa: BLE001 - 回调炸了不能带崩计时器线程
                pass

    def start(self) -> "SoftTimeout":
        if self._seconds is not None and self._seconds >= 0:
            self._timer = threading.Timer(float(self._seconds), self._fire)
            self._timer.daemon = True
            self._timer.start()
        return self

    def cancel(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None

    @property
    def expired(self) -> bool:
        with self._lock:
            return self._expired

    def remaining(self) -> Optional[float]:
        # 软超时不跟踪精确剩余时间，交给外层 Deadline 做；这里只回答「过没过」
        return None if not self.expired else 0.0


@contextlib.contextmanager
def soft_timeout(seconds: Optional[float], on_timeout: Optional[Callable[[], None]] = None) -> Iterator[SoftTimeout]:
    """上下文管理器：进入时启动计时器，退出时取消。

    用法::

        with soft_timeout(30, on_timeout=lambda: ctx._cancel_flag.set()) as guard:
            while work_left():
                if guard.expired:
                    raise TaskTimeout("超出软超时")
                step()

    注意它只「设置标志」，不会在主线程之外强杀 —— 见模块顶部对 signal 的说明。
    """
    guard = SoftTimeout(seconds, on_timeout).start()
    try:
        yield guard
    finally:
        guard.cancel()


def with_soft_timeout(fn: Callable[[], Any], seconds: Optional[float]) -> Any:
    """在软超时保护下执行 ``fn``；**已超时**则抛 ``TaskTimeout``。

    这里是「事后判定」：``fn`` 正常返回后若发现已超时，仍按失败处理，
    因为继续使用一个超时后才算完的结果，通常比失败更糟（数据可能已陈旧）。
    """
    from .context import TaskTimeout  # 局部导入，避免与 context 形成导入环

    with soft_timeout(seconds) as guard:
        result = fn()
    if guard.expired:
        raise TaskTimeout("handler 执行超出软超时 {0}s".format(seconds))
    return result


__all__ = [
    "Deadline",
    "deadline_after",
    "SoftTimeout",
    "soft_timeout",
    "with_soft_timeout",
]
