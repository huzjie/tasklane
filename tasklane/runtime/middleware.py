"""中间件洋葱模型：在一次 handler 调用前后插入通用逻辑。

**为什么 after 要逆序执行？**

把中间件想象成一层层洋葱：
``before`` 由外向内穿过每层（正序），handler 在圆心，
``after`` 由内向外离开每层（**逆序**）。

这样每一层的 ``before`` 和 ``after`` 天然成对，且是「后进先出」：
最外层先设好前提（比如打开计量），最内层最贴近 handler。若 ``after`` 也正序，
就会出现「外层还没准备好就已经收到内层的结果」——资源释放顺序错乱、
日志时序颠倒、Span 的父子关系反了。洋葱模型的逆序是保证「成对且对称」的唯一正确顺序。
"""

from __future__ import annotations

import logging
import time
from typing import Any, List, Optional

from tasklane.contract import BudgetExceeded

logger = logging.getLogger("tasklane.runtime.middleware")


class Middleware:
    """中间件基类：默认全是空操作，子类按需覆盖。"""

    def before(self, ctx: Any) -> None:
        """handler 之前调用（正序）。"""

    def after(self, ctx: Any, result: Any) -> None:
        """handler 正常返回后调用（逆序）。"""

    def on_error(self, ctx: Any, exc: BaseException) -> None:
        """handler 抛异常时调用（逆序）。默认吞下，交由上层处理。"""


class MiddlewareChain:
    """把若干中间件串成一条链。

    * ``before`` 正序调用；
    * ``after`` 逆序调用；
    * ``on_error`` 逆序调用（与 after 同理，由内向外回滚）。

    链本身不捕获异常：``before`` 里抛的异常直接冒泡给 worker（例如 GuardMiddleware
    抛的 TaskTimeout），由 worker 统一分派。
    """

    def __init__(self, middlewares: Optional[List[Middleware]] = None) -> None:
        self._chain: List[Middleware] = list(middlewares or [])

    def add(self, mw: Middleware) -> "MiddlewareChain":
        self._chain.append(mw)
        return self

    def __len__(self) -> int:
        return len(self._chain)

    def before(self, ctx: Any) -> None:
        for mw in self._chain:
            mw.before(ctx)

    def after(self, ctx: Any, result: Any) -> None:
        for mw in reversed(self._chain):
            mw.after(ctx, result)

    def on_error(self, ctx: Any, exc: BaseException) -> None:
        for mw in reversed(self._chain):
            try:
                mw.on_error(ctx, exc)
            except Exception:  # noqa: BLE001 - 错误钩子自己炸了也不能掩盖原始异常
                logger.debug("middleware %r on_error 失败", type(mw).__name__, exc_info=True)


# ---------------------------------------------------------------------------
# 内置中间件
# ---------------------------------------------------------------------------
class LoggingMiddleware(Middleware):
    """进出各记一条事件（便于在事件流里看到「handler 开始/结束」）。"""

    def before(self, ctx: Any) -> None:
        try:
            ctx.emit("handler 开始执行（第 %s 次）" % getattr(ctx, "attempt", 0))
        except Exception:  # noqa: BLE001
            pass

    def after(self, ctx: Any, result: Any) -> None:
        try:
            state = getattr(result, "state", None)
            ctx.emit("handler 执行结束：%s" % getattr(state, "value", state))
        except Exception:  # noqa: BLE001
            pass


class TimingMiddleware(Middleware):
    """记录 handler 耗时，写进 ``ctx.note`` 与 ``ctx.task.metadata``。"""

    def __init__(self) -> None:
        self._starts = {}

    def before(self, ctx: Any) -> None:
        self._starts[id(ctx)] = time.monotonic()

    def after(self, ctx: Any, result: Any) -> None:
        start = self._starts.pop(id(ctx), None)
        if start is None:
            return
        elapsed = time.monotonic() - start
        try:
            ctx.note("handler 耗时 %.3fs" % elapsed)
        except Exception:  # noqa: BLE001
            pass
        md = getattr(getattr(ctx, "task", None), "metadata", None)
        if isinstance(md, dict):
            md["last_duration_s"] = round(elapsed, 3)

    def on_error(self, ctx: Any, exc: BaseException) -> None:
        start = self._starts.pop(id(ctx), None)
        if start is not None:
            logger.debug("handler 失败前耗时 %.3fs", time.monotonic() - start)


class GuardMiddleware(Middleware):
    """每次进入 handler 前检查截止时间与取消标志（最快的失败路径放最外层）。"""

    def before(self, ctx: Any) -> None:
        ctx.check_deadline()
        ctx.check_cancel()


class EffectAuditMiddleware(Middleware):
    """统计本次执行触发了几个 effect，超预算抛 ``BudgetExceeded``。

    为什么放在 ``after`` 检查而不是 ``before``：effect 数量只有在执行过程中才增长，
    进入 handler 前永远是 0。这里做的是「事后审计 + 熔断下一轮」——
    超限的任务会被判失败而不再重跑，防止一个病态 handler 无限放大副作用。
    """

    def __init__(self, max_effects: int = 1000) -> None:
        self._max = int(max_effects)

    def after(self, ctx: Any, result: Any) -> None:
        count = int(getattr(ctx, "effect_count", 0) or 0)
        if self._max > 0 and count > self._max:
            raise BudgetExceeded(
                "本次执行触发 %d 个 effect，超过上限 %d" % (count, self._max),
            )


class HookMiddleware(Middleware):
    """把 handler 的进入/退出/异常转成钩子事件。"""

    def __init__(self, hooks: Any) -> None:
        self._hooks = hooks

    def _fire(self, event: str, ctx: Any, extra: Optional[dict] = None) -> None:
        if self._hooks is None:
            return
        payload = {"taskId": getattr(ctx, "task_id", ""), "kind": getattr(ctx, "kind", "")}
        if extra:
            payload.update(extra)
        try:
            self._hooks.fire(event, payload)
        except Exception:  # noqa: BLE001 - 钩子层已吞异常，这里再兜一层
            pass

    def before(self, ctx: Any) -> None:
        self._fire("handler.enter", ctx)

    def after(self, ctx: Any, result: Any) -> None:
        self._fire("handler.exit", ctx, {"state": getattr(getattr(result, "state", None), "value", None)})

    def on_error(self, ctx: Any, exc: BaseException) -> None:
        self._fire("handler.error", ctx, {"error": str(exc)})


def default_chain(hooks: Any = None) -> MiddlewareChain:
    """默认的四个中间件组合，按「外层 -> 内层」顺序：

    ``Guard``（最快失败）-> ``Timing`` -> ``Logging`` -> ``EffectAudit``。
    若传入 ``hooks``，额外追加 ``HookMiddleware`` 作为最内层。
    """
    chain = MiddlewareChain(
        [
            GuardMiddleware(),
            TimingMiddleware(),
            LoggingMiddleware(),
            EffectAuditMiddleware(),
        ]
    )
    if hooks is not None:
        chain.add(HookMiddleware(hooks))
    return chain


__all__ = [
    "Middleware",
    "MiddlewareChain",
    "LoggingMiddleware",
    "TimingMiddleware",
    "GuardMiddleware",
    "EffectAuditMiddleware",
    "HookMiddleware",
    "default_chain",
]
