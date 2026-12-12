"""tasklane 运行时（runtime）子包。

运行时负责把「一个已落库的任务」真正推进起来：抢占、执行 handler、按结果落库、
在需要时挂起等人、被唤醒后**从头重跑并靠重放守卫跳过已完成的副作用**。
它建立在 contract（纯数据/状态机）与 store（SQLite 持久化）之上，只依赖标准库。

对外的主入口有两个：
* ``build_runtime(...)``：一行装配出 ``open_store + Supervisor + Dispatcher``；
* 直接组合 ``Worker`` / ``Dispatcher`` / ``Scheduler`` / ``Supervisor`` 做更细控制。

子模块概览：
  context     TaskContext 与挂起/超时/取消三种控制流异常
  registry    handler 与 lane 的注册表
  handler     handler 调用归一与极简 schema 校验
  middleware  洋葱式前后置逻辑
  retry       重试策略、错误分类、死信队列
  timeout     协作式超时
  lanes       执行车道隔离
  effects     副作用日志与确定性重放守卫
  progress    进度上报 / ETA / 心跳
  hooks       生命周期钩子
  worker      核心执行单元
  scheduler   定时调度 / 优先级队列 / 提交入口 Dispatcher
  supervisor  多 worker 管理与健康检查
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from .context import (
    AuthRequiredError,
    InputRequiredError,
    TaskCanceled,
    TaskContext,
    TaskTimeout,
)
from .effects import Effect, EffectJournal, ReplayGuard, side_effect_key
from .handler import HandlerResult, RetryableFailure, invoke, validate_input
from .hooks import HookBus, Hooks, webhook_hook
from .lanes import Lane, LaneManager
from .middleware import (
    EffectAuditMiddleware,
    GuardMiddleware,
    HookMiddleware,
    LoggingMiddleware,
    Middleware,
    MiddlewareChain,
    TimingMiddleware,
    default_chain,
)
from .progress import Eta, Heartbeat, ProgressReporter
from .registry import GLOBAL, HandlerSpec, LaneDef, LaneRegistry, Registry, get_default_registry
from .retry import DeadLetter, DeadLetterQueue, RetryPolicy, classify_error, compute_delay, should_retry
from .scheduler import Dispatcher, PriorityQueue, Schedule, Scheduler
from .supervisor import Supervisor
from .timeout import Deadline, SoftTimeout, deadline_after, soft_timeout, with_soft_timeout
from .worker import Worker, WorkerConfig, load_task

logger = logging.getLogger("tasklane.runtime")


class Runtime:
    """装配好的运行时句柄：``start/stop/submit/health``。

    同时暴露底层组件（``dispatcher`` / ``supervisor`` / ``store``），
    需要更细控制（比如手动 ``run_once`` 做确定性测试）时可以直接取用。
    """

    def __init__(self, store: Any, registry: Any, supervisor: Supervisor, dispatcher: Dispatcher, lanes: LaneManager) -> None:
        self.store = store
        self.db = store[0]
        self.registry = registry
        self.supervisor = supervisor
        self.dispatcher = dispatcher
        self.lanes = lanes
        self._scheduler: Optional["Scheduler"] = None

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> "Runtime":
        self.supervisor.start()
        return self

    def stop(self, timeout: float = 10.0) -> None:
        if self._scheduler is not None:
            self._scheduler.stop()
            self._scheduler.join(timeout=2.0)
        self.supervisor.stop(timeout)
        try:
            self.db.close()
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ 提交
    def submit(self, kind: str, payload: Optional[Dict[str, Any]] = None, **kwargs: Any) -> Any:
        return self.dispatcher.submit(kind, payload, **kwargs)

    def health(self) -> Dict[str, Any]:
        try:
            return self.supervisor.health()
        except Exception:  # noqa: BLE001
            return {"error": "health check failed"}

    # ------------------------------------------------------------------ 便捷
    @property
    def scheduler(self) -> "Scheduler":
        if self._scheduler is None:
            self._scheduler = Scheduler(self.dispatcher)
        return self._scheduler

    def workers(self):
        return self.supervisor.workers()


def build_runtime(
    db_path: str,
    registry: Optional[Registry] = None,
    workers: int = 4,
    blob_dir: Optional[str] = None,
    hooks: Any = None,
) -> Runtime:
    """便捷装配：建库（迁移）+ 起 Supervisor + 建 Dispatcher。

    返回的 ``Runtime`` 尚未 ``start()``：调用方可以先注册 handler、提交任务，
    再决定何时启动 worker 线程（也便于单测里只用 ``run_once`` 手动推进）。
    """
    from tasklane.store import open_store

    store = open_store(db_path, blob_dir=blob_dir)
    reg = registry or get_default_registry()
    lanes = LaneManager.with_defaults()
    supervisor = Supervisor(store, reg, lanes=lanes, workers=workers, hooks=hooks)
    dispatcher = Dispatcher(store, reg, lanes=lanes, hooks=hooks)
    return Runtime(store, reg, supervisor, dispatcher, lanes)


__all__ = [
    # context
    "TaskContext",
    "InputRequiredError",
    "AuthRequiredError",
    "TaskTimeout",
    "TaskCanceled",
    # effects
    "Effect",
    "EffectJournal",
    "ReplayGuard",
    "side_effect_key",
    # handler
    "HandlerResult",
    "RetryableFailure",
    "invoke",
    "validate_input",
    # hooks
    "Hooks",
    "HookBus",
    "webhook_hook",
    # lanes
    "Lane",
    "LaneManager",
    # middleware
    "Middleware",
    "MiddlewareChain",
    "LoggingMiddleware",
    "TimingMiddleware",
    "GuardMiddleware",
    "EffectAuditMiddleware",
    "HookMiddleware",
    "default_chain",
    # progress
    "ProgressReporter",
    "Eta",
    "Heartbeat",
    # registry
    "HandlerSpec",
    "Registry",
    "LaneDef",
    "LaneRegistry",
    "GLOBAL",
    "get_default_registry",
    # retry
    "RetryPolicy",
    "compute_delay",
    "classify_error",
    "should_retry",
    "DeadLetter",
    "DeadLetterQueue",
    # scheduler / dispatcher
    "Schedule",
    "Scheduler",
    "PriorityQueue",
    "Dispatcher",
    # supervisor
    "Supervisor",
    # timeout
    "Deadline",
    "SoftTimeout",
    "soft_timeout",
    "with_soft_timeout",
    "deadline_after",
    # worker
    "WorkerConfig",
    "Worker",
    "load_task",
    # assembly
    "Runtime",
    "build_runtime",
]
