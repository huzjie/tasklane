"""Worker：抢占任务、执行 handler、把结果写回库。运行时的心脏。

一次完整执行的骨架（``_execute``）::

    acquire 租约（拿不到 = 别的 worker 在跑，直接退出）
      -> 记 CLAIMED 事件
      -> 若任务是「暂停后被唤醒」，先把客户端回传的输入并进去，转回 working
      -> bump attempts / 构造 TaskContext（含 ReplayGuard）
      -> middleware.before -> handler.invoke -> middleware.after
      -> 按结果落库：completed / input_required（交还租约、不结束任务）/ failed
      -> release 租约

**贯穿始终的一条铁律：租约 fencing。**

worker 每次写库前都要校验「租约里还是不是我的 token」。如果租约已被别的 worker
拿走（本 worker 卡顿超过 TTL，任务被判给别人），我必须**立刻停止、丢弃结果、一行都不写**。
否则我的旧结果会覆盖新 worker 写入的新结果——这是分布式编排里最隐蔽的数据损坏来源。
所以所有写库动作前都过一遍 ``_fence``。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from tasklane.contract import (
    A2aTaskState,
    Conflict,
    LeaseLost,
    NotFound,
    TaskView,
    now_iso,
    seal_request_state,
)
from tasklane.contract import is_paused, is_terminal
from tasklane.store import atomic
from tasklane.store.events import (
    EVENT_CANCELED,
    EVENT_CLAIMED,
    EVENT_COMPLETED,
    EVENT_FAILED,
    EVENT_INPUT_RECEIVED,
    EVENT_INPUT_REQUESTED,
    EVENT_RETRIED,
    EVENT_TRANSITIONED,
)

from .context import TaskContext
from .effects import EffectJournal, ReplayGuard
from .handler import HandlerResult, RetryableFailure, invoke
from .middleware import default_chain
from .retry import DeadLetterQueue, classify_error
from .timeout import deadline_after

logger = logging.getLogger("tasklane.runtime.worker")


def _decode(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        return default


def load_task(db: Any, tasks: Any, task_id: str) -> TaskView:
    """读取任务视图，并**从原始 JSON 列补齐** input / output / pending_input / error / metadata。

    为什么要多这一步：契约层的 ``TaskView.from_row`` 期望的是未加后缀的键
    （``input`` / ``pending_input`` / ``metadata`` ...），而 store 的行携带的是
    ``input_json`` / ``pending_input_json`` / ``metadata_json``。两者命名不一致时，
    ``from_row`` 会静默地把这些字段读成空 —— 任务看起来「没有输入、没有挂起信息」。
    运行时不能容忍这种静默丢失（确定性重放与暂停恢复都依赖 input/metadata），
    所以在自己的边界内**防御性地重新水化**这几个 JSON 列，而不去改动别人负责的子包。
    """
    view = tasks.get(task_id)
    try:
        with atomic(db) as conn:
            row = conn.execute(
                "SELECT input_json, output_json, pending_input_json, error_json, metadata_json "
                "FROM tasks WHERE task_id = ?",
                (task_id,),
            ).fetchone()
    except Exception:  # noqa: BLE001 - 读不到原始行就退回 store 给的视图
        return view
    if row is None:
        return view
    m = dict(row)
    inp = _decode(m.get("input_json"), {})
    view.input = inp if isinstance(inp, dict) else {}
    out = _decode(m.get("output_json"), None)
    view.output = out if isinstance(out, dict) else None
    pend = _decode(m.get("pending_input_json"), None)
    view.pending_input = pend if isinstance(pend, dict) else None
    err = _decode(m.get("error_json"), None)
    view.error = err if isinstance(err, dict) else None
    md = _decode(m.get("metadata_json"), {})
    view.metadata = md if isinstance(md, dict) else {}
    return view


@dataclass
class WorkerConfig:
    """Worker 的运行参数。"""

    lane: str = "default"
    poll_interval: float = 0.2       # 队列空时的轮询间隔（秒）
    lease_seconds: float = 30.0      # 租约 TTL；需明显大于单次任务典型耗时
    heartbeat_interval: float = 10.0 # 续租间隔；应小于 lease_seconds
    batch: int = 4                   # 一次 claim 最多拿几个任务
    drain: bool = False              # True = 队列空时尝试自行退出（测试/一次性跑批用）
    max_idle_loops: int = 0          # drain 模式下连续空轮询多少次后退出（0=不限）
    # 下面这个不在规格字段里，但密封 requestState 需要一个稳定密钥；
    # 生产应来自环境变量/配置中心，这里给一个默认值让单机/测试能直接跑。
    seal_key: str = "tasklane-dev-seal"


class Worker:
    """一个后台执行线程（也可只用 ``run_once`` 做同步驱动）。"""

    def __init__(
        self,
        store: Tuple[Any, Any, Any, Any, Any, Any],
        registry: Any,
        config: Optional[WorkerConfig] = None,
        middleware: Optional[Any] = None,
        hooks: Any = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        # store 是 open_store 返回的六元组
        self.db, self.tasks, self.events, self.leases, self.artifacts, self.idem = store
        self.registry = registry
        self.config = config or WorkerConfig()
        self.middleware = middleware if middleware is not None else default_chain(hooks)
        self.hooks = hooks
        self.logger = logger or logging.getLogger("tasklane.runtime.worker")

        self.journal = EffectJournal(self.events)
        self.dead_letters = DeadLetterQueue()
        self.owner_id = "%s-%d-%s" % (
            self.config.lane,
            os.getpid(),
            os.urandom(3).hex(),
        )

        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

        # 统计（跨线程读取用锁保护）
        self._stats_lock = threading.Lock()
        self._stats: Dict[str, float] = {
            "processed": 0.0,
            "completed": 0.0,
            "failed": 0.0,
            "paused": 0.0,
            "retried": 0.0,
            "lost": 0.0,
            "duration_total": 0.0,
            "duration_count": 0.0,
        }

    # ------------------------------------------------------------------ 统计
    def _bump(self, name: str, amount: float = 1.0) -> None:
        with self._stats_lock:
            self._stats[name] = self._stats.get(name, 0.0) + float(amount)

    def stats(self) -> Dict[str, Any]:
        with self._stats_lock:
            s = dict(self._stats)
        avg = (s["duration_total"] / s["duration_count"]) if s["duration_count"] else 0.0
        return {
            "owner": self.owner_id,
            "lane": self.config.lane,
            "processed": int(s["processed"]),
            "completed": int(s["completed"]),
            "failed": int(s["failed"]),
            "paused": int(s["paused"]),
            "retried": int(s["retried"]),
            "lost": int(s["lost"]),
            "avg_duration_s": round(avg, 3),
            "running": bool(self._thread is not None and self._thread.is_alive()),
        }

    # ------------------------------------------------------------------ 单轮
    def run_once(self) -> int:
        """抢占一批任务并逐个执行，返回真正处理过的任务数。

        这是**可单测的入口**（不启动后台线程）。任何异常都只影响单个任务，
        不会中断整批。
        """
        try:
            claimed = self.tasks.claim_due(
                now_iso(),
                self.owner_id,
                self.config.lease_seconds,
                limit=max(1, int(self.config.batch)),
            )
        except Exception as exc:  # noqa: BLE001 - 抢任务失败不该让 worker 死掉
            self.logger.warning("claim_due 失败：%s", exc)
            return 0

        processed = 0
        for task_id in claimed:
            try:
                if self._execute(task_id):
                    processed += 1
            except KeyboardInterrupt:
                raise
            except Exception:  # noqa: BLE001 - 单个任务失败不影响其它任务
                self.logger.exception("执行任务 %s 时发生未预期异常", task_id)
        return processed

    # ------------------------------------------------------------------ 执行
    def _execute(self, task_id: str) -> bool:
        """一个任务的完整生命周期。返回是否「朝终态/暂停态推进了一步」。"""
        token: Optional[str] = None
        try:
            token = self.leases.acquire(task_id, self.owner_id, self.config.lease_seconds)
        except LeaseLost:
            # 别的 worker 持有有效租约，跳过即可（不是错误）
            self._bump("lost")
            return False
        except Exception as exc:  # noqa: BLE001
            self.logger.warning("acquire 租约失败 %s：%s", task_id, exc)
            return False

        started = time.monotonic()
        try:
            ok = self._run(task_id, token)
            self._bump("processed")
            return ok
        except LeaseLost:
            # 铁律：丢租约立刻停手，一行都不写（见模块注释）
            self.logger.info("任务 %s 租约已丢失，放弃本次结果", task_id)
            self._bump("lost")
            return False
        except KeyboardInterrupt:
            raise
        except Exception:  # noqa: BLE001
            self.logger.exception("任务 %s 执行崩溃", task_id)
            return False
        finally:
            # 只有 token 仍属于自己时 release 才有效（否则是空操作，保护了新 worker）
            try:
                self.leases.release(task_id, self.owner_id, token)
            except Exception:  # noqa: BLE001
                pass
            with self._stats_lock:
                self._stats["duration_total"] += time.monotonic() - started
                self._stats["duration_count"] += 1

    # ------------------------------------------------------------------ 内部
    def _fence(self, task_id: str, token: str) -> None:
        """校验租约 token 仍属于自己，否则抛 ``LeaseLost``。每次写库前调用。"""
        info = None
        try:
            info = self.leases.get(task_id)
        except Exception as exc:  # noqa: BLE001 - 读不到也按丢失处理，保守
            raise LeaseLost("无法校验租约 %s：%s" % (task_id, exc))
        if not info or str(info.get("token")) != str(token):
            raise LeaseLost("任务 %s 的租约已不属于本 worker" % task_id)

    def _run(self, task_id: str, token: str) -> bool:
        self.events.append(task_id, EVENT_CLAIMED, actor=self.owner_id)
        task = load_task(self.db, self.tasks, task_id)

        if is_terminal(task.state):
            self.logger.debug("任务 %s 已是终态，跳过", task_id)
            return False

        prepared = self._prepare(task, token)
        if prepared is None:
            # 暂停态但无可恢复的输入：交还租约退出，等下一次被唤醒
            return False
        expected_state, resumed = prepared

        # 取 handler 规格；找不到即判失败（配置错误，重试无意义）
        try:
            spec = self.registry.get(task.kind)
        except NotFound as exc:
            return self._fail(task, token, expected_state, {"code": "HANDLER_NOT_FOUND", "message": str(exc), "retryable": False})

        # attempts 计数：暂停恢复不消耗重试预算（暂停是正常状态，不是失败）
        if resumed:
            attempt = int(task.attempts or 0)
        else:
            self._fence(task_id, token)
            attempt = int(self.tasks.bump_attempts(task_id))
            task.attempts = attempt
            max_attempts = int(task.max_attempts or 3)
            if attempt > max_attempts:
                return self._fail(
                    task, token, expected_state,
                    {"code": "MAX_ATTEMPTS", "message": "超过最大尝试次数 %d" % max_attempts, "retryable": False},
                )

        # 构造上下文
        deadline_at = task.deadline_at or deadline_after(float(getattr(spec.budget, "max_seconds", 600.0)))
        guard = ReplayGuard(self.journal, task_id)
        ctx = TaskContext(
            task=task,
            attempt=attempt,
            repo=self.tasks,
            events=self.events,
            artifacts=self.artifacts,
            leases=self.leases,
            budget=spec.budget,
            trace_id=task.trace_id or "",
            logger=self.logger,
            _guard=guard,
            deadline_at=deadline_at,
        )

        # 中间件 + handler
        result: Optional[HandlerResult] = None
        try:
            self.middleware.before(ctx)
            result = invoke(ctx, spec)
            self.middleware.after(ctx, result)
        except RetryableFailure as rf:
            self._safe_on_error(ctx, rf.cause)
            return self._maybe_retry(task, token, expected_state, spec, rf.cause)
        except LeaseLost:
            raise
        except Exception as exc:  # noqa: BLE001 - before/after 抛出的异常
            self._safe_on_error(ctx, exc)
            from .context import TaskCanceled, TaskTimeout
            from tasklane.contract import BudgetExceeded

            if isinstance(exc, TaskCanceled):
                return self._cancel(task, token, expected_state)
            if isinstance(exc, (TaskTimeout, BudgetExceeded)):
                return self._fail(
                    task, token, expected_state,
                    {"code": getattr(exc, "code", "TIMEOUT"), "message": str(exc), "retryable": False},
                )
            retryable, _after = classify_error(exc)
            if retryable:
                return self._maybe_retry(task, token, expected_state, spec, exc)
            return self._fail(
                task, token, expected_state,
                {"code": getattr(exc, "code", "HANDLER_ERROR"), "message": str(exc), "retryable": False},
            )

        return self._apply_result(task, token, expected_state, spec, ctx, result)

    def _safe_on_error(self, ctx: Any, exc: BaseException) -> None:
        try:
            self.middleware.on_error(ctx, exc)
        except Exception:  # noqa: BLE001
            self.logger.debug("middleware.on_error 失败", exc_info=True)

    # ---------- 准备阶段：唤醒合并 + 状态归一 ----------
    def _prepare(self, task: Any, token: str) -> Optional[Tuple[Any, bool]]:
        """把任务准备好可执行，返回 ``(期望的库内状态, 是否来自暂停恢复)``。

        两种准备动作：
        1. 暂停恢复：metadata 里有 ``input_responses``（由 resume 写入）-> 合并进 input，
           清掉 pending_input，转回 working；
        2. 入队态归一：SUBMITTED -> WORKING（让库内状态真实反映「正在跑」）。
        """
        task_id = task.task_id
        md = dict(task.metadata or {})
        responses = md.get("input_responses")

        if responses is not None:
            merged = dict(task.input or {})
            merged.update(responses)
            task.input = merged
            md.pop("input_responses", None)
            task.metadata = md
            old = task.state
            if is_paused(old):
                task.pending_input = None
                task.request_state = None
                task.request_state_hash = ""
            task.state = A2aTaskState.TASK_STATE_WORKING
            self._fence(task_id, token)
            self.tasks.update(task, expect_state=old)
            self.events.append(
                task_id, EVENT_INPUT_RECEIVED,
                from_state=old, to_state=A2aTaskState.TASK_STATE_WORKING,
                message="合并客户端输入", actor="client",
            )
            return (A2aTaskState.TASK_STATE_WORKING, True)

        old = task.state
        if is_paused(old):
            # 暂停态但没有回传输入：没东西可做，交还租约
            return None
        if old == A2aTaskState.TASK_STATE_SUBMITTED:
            task.state = A2aTaskState.TASK_STATE_WORKING
            self._fence(task_id, token)
            self.tasks.update(task, expect_state=old)
            # 这一步**必须**写事件。漏了它，事件链里 SUBMITTED 会直接跳到
            # 终态（SUBMITTED → COMPLETED），`replay` 与 `doctor` 会报「状态跳步」，
            # 事后追查「这个任务有没有真的开跑过」时没有任何证据。
            # 状态迁移和事件必须成对出现 —— 这是本项目最容易漏的纪律。
            self.events.append(
                task_id, EVENT_TRANSITIONED,
                from_state=A2aTaskState.TASK_STATE_SUBMITTED,
                to_state=A2aTaskState.TASK_STATE_WORKING,
                message="开始执行", actor=self.owner_id,
            )
            return (A2aTaskState.TASK_STATE_WORKING, False)
        # 已是 WORKING（重试场景）
        return (old, False)

    # ---------- 结果落库 ----------
    def _apply_result(self, task, token, expected, spec, ctx, result: HandlerResult) -> bool:
        state = getattr(result, "state", None)
        if state == A2aTaskState.TASK_STATE_COMPLETED:
            return self._complete(task, token, expected, ctx, result)
        if state in (A2aTaskState.TASK_STATE_INPUT_REQUIRED, A2aTaskState.TASK_STATE_AUTH_REQUIRED):
            return self._pause(task, token, expected, ctx, result)
        if state == A2aTaskState.TASK_STATE_CANCELED:
            return self._cancel(task, token, expected)
        # 其余一律按失败处理（非可重试）
        err = result.error or {"code": "HANDLER_FAILED", "message": "handler 失败", "retryable": False}
        return self._fail(task, token, expected, err)

    def _complete(self, task, token, expected, ctx, result: HandlerResult) -> bool:
        self._fence(task.task_id, token)

        output = result.output if result.output is not None else (ctx.output or None)
        # 产物落库（内容寻址自动去重）；失败不应阻断任务完成
        persisted = []
        for art in (result.artifacts or ctx.collected_artifacts or []):
            try:
                persisted.append(self.artifacts.put(task.task_id, art))
            except Exception as exc:  # noqa: BLE001
                self.logger.warning("产物落库失败 %s：%s", getattr(art, "name", "?"), exc)

        task.state = A2aTaskState.TASK_STATE_COMPLETED
        task.result_type = "complete"
        task.output = output or {}
        task.artifacts = persisted
        task.pending_input = None
        task.request_state = None
        task.error = None
        task.lease_owner = None
        task.lease_expires_at = None
        task.updated_at = now_iso()
        self.tasks.update(task, expect_state=expected)
        self.events.append(
            task.task_id, EVENT_COMPLETED,
            to_state=A2aTaskState.TASK_STATE_COMPLETED, message="任务完成", actor=self.owner_id,
        )
        self._fire_hooks("on_complete", task)
        self._bump("completed")
        return True

    def _pause(self, task, token, expected, ctx, result: HandlerResult) -> bool:
        """挂起等人：写 pending_input + 密封 request_state，交还租约但**不结束任务**。"""
        self._fence(task.task_id, token)

        payload = ctx.pending_input_payload or {"message": "需要补充输入", "requestedSchema": {"type": "object"}}
        sealed = seal_request_state(
            {
                "taskId": task.task_id,
                "kind": task.kind,
                "attempt": int(task.attempts or 0),
                "pending": payload,
                "inputs": sorted((task.input or {}).keys()),
            },
            self.config.seal_key,
        )

        task.state = A2aTaskState.TASK_STATE_INPUT_REQUIRED
        task.result_type = "input_required"
        task.pending_input = payload
        task.request_state = sealed
        task.lease_owner = None
        task.lease_expires_at = None
        task.updated_at = now_iso()
        self.tasks.update(task, expect_state=expected)
        # 补写 request_state_hash（按挂起载荷算指纹，防「问 A 答 B」串台）
        self.tasks.set_pending_input(task.task_id, payload, sealed)

        self.events.append(
            task.task_id, EVENT_INPUT_REQUESTED,
            to_state=A2aTaskState.TASK_STATE_INPUT_REQUIRED,
            message=str(payload.get("message", "需要输入")), actor=self.owner_id,
        )
        self._fire_hooks("on_pause", task)
        self._bump("paused")
        return True

    def _cancel(self, task, token, expected) -> bool:
        self._fence(task.task_id, token)
        task.state = A2aTaskState.TASK_STATE_CANCELED
        task.lease_owner = None
        task.lease_expires_at = None
        task.updated_at = now_iso()
        self.tasks.update(task, expect_state=expected)
        self.events.append(task.task_id, EVENT_CANCELED, to_state=A2aTaskState.TASK_STATE_CANCELED, actor=self.owner_id)
        self._fire_hooks("on_cancel", task)
        return True

    def _maybe_retry(self, task, token, expected, spec, cause: BaseException) -> bool:
        """按重试策略决定：回到 working（再试）还是判 failed。"""
        retryable, retry_after = classify_error(cause)
        attempt = int(task.attempts or 0)
        max_attempts = int(task.max_attempts or 3)
        error = {
            "code": getattr(cause, "code", "RETRYABLE_ERROR"),
            "message": "%s: %s" % (type(cause).__name__, cause),
            "retryable": bool(retryable),
        }

        if retryable and attempt < max_attempts:
            self._fence(task.task_id, token)
            # 回到 working：租约交还，下一轮由 claim_due 重新领走（退避交给轮询节奏）
            task.state = A2aTaskState.TASK_STATE_WORKING
            task.error = error
            task.lease_owner = None
            task.lease_expires_at = None
            task.updated_at = now_iso()
            self.tasks.update(task, expect_state=expected)
            self.events.append(
                task.task_id, EVENT_RETRIED,
                message="第 %d 次失败，稍后重试：%s" % (attempt, error["message"]), actor=self.owner_id,
            )
            self._fire_hooks("on_retry", task)
            self._bump("retried")
            return True

        # 重试耗尽或不可重试 -> 失败 + 死信
        return self._fail(task, token, expected, error, dead_letter=not retryable or attempt >= max_attempts)

    def _fail(self, task, token, expected, error: Dict[str, Any], dead_letter: bool = True) -> bool:
        self._fence(task.task_id, token)
        task.state = A2aTaskState.TASK_STATE_FAILED
        task.error = dict(error)
        task.pending_input = None
        task.lease_owner = None
        task.lease_expires_at = None
        task.updated_at = now_iso()
        self.tasks.update(task, expect_state=expected)
        self.events.append(
            task.task_id, EVENT_FAILED,
            to_state=A2aTaskState.TASK_STATE_FAILED,
            message=str(error.get("message", "任务失败")), actor=self.owner_id,
        )
        self._fire_hooks("on_fail", task)
        self._bump("failed")
        if dead_letter:
            self.dead_letters.push(task.task_id, str(error.get("message", "failed")), {"code": error.get("code")})
        return True

    def _fire_hooks(self, name: str, task) -> None:
        if self.hooks is None:
            return
        # 直接以字符串事件名触发（与 hooks.Hooks 的 ON_* 常量值一致）
        state_value = getattr(task, "state_value", None)
        state = state_value() if callable(state_value) else str(getattr(task, "state", ""))
        try:
            self.hooks.fire(name, {"taskId": getattr(task, "task_id", ""), "state": state})
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------ 恢复
    def resume(self, task_id: str, responses: Dict[str, Any]) -> Any:
        """把客户端的输入回传进任务，使它能被下一轮 ``run_once`` 领走并续跑。

        实现要点：
        * 只在**暂停态**允许 resume（否则是调用方时序错误，抛 Conflict）；
        * 把 responses 暂存到 ``metadata.input_responses``，真正的「合并进 input」
          在 ``_prepare`` 里做——这样「合并」与「执行」发生在同一个 fencing 保护下，
          不会出现「合并了但没跑、结果对不上」的窗口；
        * 状态转回 WORKING 并清空租约标记，让 ``claim_due`` 能重新抢占。
        """
        task = load_task(self.db, self.tasks, task_id)
        if not is_paused(task.state):
            raise Conflict("任务 %s 不在暂停态（当前 %s），无法 resume" % (task_id, task.state_value()))

        old = task.state
        md = dict(task.metadata or {})
        md["input_responses"] = dict(responses or {})
        task.metadata = md
        task.state = A2aTaskState.TASK_STATE_WORKING
        task.lease_owner = None
        task.lease_expires_at = None
        task.updated_at = now_iso()
        self.tasks.update(task, expect_state=old)
        if self.hooks is not None:
            try:
                self.hooks.fire("on_resume", {"taskId": task_id, "responses": dict(responses or {})})
            except Exception:  # noqa: BLE001
                pass
        return load_task(self.db, self.tasks, task_id)

    # ------------------------------------------------------------------ 线程
    def start(self) -> "Worker":
        if self._thread is not None and self._thread.is_alive():
            return self
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="worker-%s" % self.owner_id, daemon=False)
        self._thread.start()
        return self

    def _loop(self) -> None:
        idle = 0
        try:
            while not self._stop.is_set():
                try:
                    n = self.run_once()
                except KeyboardInterrupt:
                    self.logger.info("worker 收到 KeyboardInterrupt，准备退出")
                    self._stop.set()
                    break
                if n == 0:
                    idle += 1
                    if (
                        self.config.drain
                        and self.config.max_idle_loops > 0
                        and idle >= self.config.max_idle_loops
                    ):
                        self.logger.info("worker drain 完成（连续空转 %d 次），退出", idle)
                        break
                    # 用 Event.wait 代替 sleep：stop() 能立刻唤醒，不等满 poll_interval
                    self._stop.wait(max(0.0, float(self.config.poll_interval)))
                else:
                    idle = 0
        except Exception:  # noqa: BLE001 - 线程绝不能带着未捕获异常退出
            self.logger.exception("worker 线程异常退出")

    def stop(self) -> None:
        self._stop.set()

    def join(self, timeout: Optional[float] = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def is_alive(self) -> bool:
        return bool(self._thread is not None and self._thread.is_alive())


__all__ = ["WorkerConfig", "Worker", "load_task"]
