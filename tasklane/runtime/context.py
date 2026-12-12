"""handler 拿到的执行上下文 ``TaskContext``，以及两种「控制流异常」。

**为什么「请求输入」用抛异常而不是返回值来挂起？**

handler 可能嵌套很深：``main() -> step2() -> fetch() -> need_city()``。如果挂起
要靠返回值逐层传递，每一层都得写 ``x = need_city(); if is_pause(x): return x``，
任何一层忘了透传，挂起就会在中间被吞掉，任务表现得像「什么都没发生」却不结束。
异常能**穿透任意深度的调用栈**直达 runtime 边界：只要在某一层 ``raise``，
沿途所有栈帧自动展开，不需要每层配合。这就是把挂起建在异常上的唯一理由——
控制流的安全性，而不是风格。

同理 ``TaskTimeout`` / ``TaskCanceled`` 也走异常，让 handler 可以在任意检查点退出。
"""

from __future__ import annotations

import hashlib
import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, NoReturn, Optional, TypeVar

from tasklane.contract import (
    Artifact,
    Budget,
    Part,
    TaskView,
    check_deadline,
    new_artifact_id,
    now_iso,
)

from .effects import ReplayGuard

logger = logging.getLogger("tasklane.runtime.context")

T = TypeVar("T")

# 上下文内部事件类型
_EVENT_STATUS = "status"
_EVENT_NOTE = "note"


# ---------------------------------------------------------------------------
# 控制流异常（内嵌在 runtime，不进契约层：它们只对 handler 与 worker 有意义）
# ---------------------------------------------------------------------------
class InputRequiredError(Exception):
    """handler 主动挂起「请给我输入」。

    携带 ``payload``：``{"message": str, "requestedSchema": dict, ...}``，
    worker 会把它写进 ``task.pending_input`` 并密封进 requestState。
    """

    def __init__(self, payload: Dict[str, Any]) -> None:
        self.payload: Dict[str, Any] = dict(payload or {})
        super().__init__(str(self.payload.get("message", "input required")))


class AuthRequiredError(Exception):
    """handler 主动挂起「请给我授权」。"""

    def __init__(self, provider: str, scopes: List[str], payload: Optional[Dict[str, Any]] = None) -> None:
        self.provider = provider
        self.scopes = list(scopes or [])
        self.payload: Dict[str, Any] = dict(payload or {})
        self.payload.setdefault("provider", provider)
        self.payload.setdefault("scopes", self.scopes)
        super().__init__("auth required: %s" % provider)


class TaskTimeout(Exception):
    """超出截止时间（协作式超时，见 timeout.py）。"""


class TaskCanceled(Exception):
    """任务被取消（外部置位 cancel 标志）。"""


def _hash_key(*parts: Any) -> str:
    """把若干字段折叠成稳定的 8+ 位短哈希，用于事件去重 key。"""
    raw = "|".join(str(p) for p in parts).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


@dataclass
class TaskContext:
    """一次 handler 执行的完整上下文。

    字段分三类：
    1. **数据**：``task``（当前任务快照）、``budget``、``deadline_at``、``trace_id``；
    2. **仓库引用**：``repo`` / ``events`` / ``artifacts`` / ``leases``，handler 可以
       直接读写，但**写库前务必经过 runtime 的 fencing 与重放保护**——直接写会产生
       未被日记化的副作用，重放时会重复。
    3. **内部机制**：``_guard``（重放守卫）、``_progress``（进度上报）、
       ``_cancel_flag``（取消标志）、累积器（output / artifacts / effect 计数）。

    跨线程说明：一个 ``TaskContext`` 只服务**一个执行中的任务**，且该任务只被一个
    worker 线程执行，因此大部分字段不需要加锁；唯一会被其他线程读的是
    ``_cancel_flag``（取消信号从外部置位），它本身是线程安全的 ``Event``。
    """

    task: TaskView = field(default_factory=TaskView)
    attempt: int = 0
    repo: Any = None            # TaskRepo
    events: Any = None          # EventRepo
    artifacts: Any = None       # ArtifactRepo
    leases: Any = None          # LeaseRepo
    budget: Budget = field(default_factory=Budget)
    trace_id: str = ""
    logger: Any = None
    _guard: Optional[ReplayGuard] = None
    _progress: Any = None
    _cancel_flag: Optional[threading.Event] = None
    deadline_at: Optional[str] = None
    # ---- 累积器（handler 产出，worker 收尾时统一落库）----
    _outputs: Dict[str, Any] = field(default_factory=dict)
    _collected_artifacts: List[Artifact] = field(default_factory=list)
    _effect_count: int = 0
    # 挂起载荷：invoke 捕获 InputRequiredError 后写到这里，worker 读取
    pending_input_payload: Optional[Dict[str, Any]] = None

    def __post_init__(self) -> None:
        if self.logger is None:
            self.logger = logger
        if self._cancel_flag is None:
            self._cancel_flag = threading.Event()
        if self._guard is None:
            # 无 journal 的退化守卫：仅本次执行内去重，不做跨执行重放（测试/简单场景用）
            self._guard = ReplayGuard(None, getattr(self.task, "task_id", "") or "")
        if self._progress is None:
            # 延迟构造，避免 import 环：progress 只依赖契约层与 events 引用
            from .progress import ProgressReporter

            self._progress = ProgressReporter(self)

    # ------------------------------------------------------------------ 身份
    @property
    def task_id(self) -> str:
        return getattr(self.task, "task_id", "") or ""

    @property
    def kind(self) -> str:
        return getattr(self.task, "kind", "") or ""

    # ------------------------------------------------------------------ 状态写入
    def emit(self, message: str, progress: Optional[float] = None) -> None:
        """写一条 ``StatusUpdate`` 事件。

        重放去重：同一段代码第二次跑时，靠 guard 里的 key 判断是否已经发过，
        避免「重跑一遍日志翻倍」。key 由 message + progress 内容决定，因此
        内容不同（如带时间戳）就不会被误去重，这是有意的：只有**完全相同**的
        状态更新才视为重复。
        """
        key = "emit:" + _hash_key(message, progress)
        if self._guard.done(key):
            return
        seq = 0
        if self.events is not None and self.task_id:
            seq = self.events.append(
                self.task_id,
                _EVENT_STATUS,
                message=message,
                data={"progress": progress, "traceId": self.trace_id},
                actor="handler",
            )
        self._guard.record(key, seq, critical=False)

    def note(self, text: str) -> None:
        """写一条备注事件（同样按内容去重，重跑时不重复记）。"""
        key = "note:" + _hash_key(text)
        if self._guard.done(key):
            return
        seq = 0
        if self.events is not None and self.task_id:
            seq = self.events.append(self.task_id, _EVENT_NOTE, message=text, actor="handler")
        self._guard.record(key, seq, critical=False)

    # ------------------------------------------------------------------ 产出
    def set_output(self, data: Dict[str, Any]) -> None:
        """合并输出字段（多次调用是 update 语义，不是覆盖）。"""
        if data:
            self._outputs.update(dict(data))

    @property
    def output(self) -> Dict[str, Any]:
        return dict(self._outputs)

    def add_artifact(
        self,
        name: str,
        parts: List[Part],
        mime: str = "application/json",
        inline: bool = True,
    ) -> Artifact:
        """登记一个产物。这里只**收集**，真正落库由 worker 在本轮结束时统一做。

        为什么不在 handler 里直接 ``artifacts.put``？因为产物写入也是副作用：
        挂在暂停之前的部分，重跑时会重复写。集中到 worker 收尾、配合重放守卫，
        才能保证「同一产物只登记一次」。
        """
        art = Artifact(
            artifact_id=new_artifact_id(),
            name=str(name),
            parts=tuple(parts or ()),
            mime=str(mime or "application/json"),
            created_at=now_iso(),
            metadata={"inline": bool(inline)},
        )
        self._collected_artifacts.append(art)
        return art

    @property
    def collected_artifacts(self) -> List[Artifact]:
        return list(self._collected_artifacts)

    # ------------------------------------------------------------------ 挂起
    def request_input(
        self,
        message: str,
        requested_schema: Dict[str, Any],
        state: Optional[Dict[str, Any]] = None,
    ) -> NoReturn:
        """**handler 主动挂起的唯一方式**：抛 ``InputRequiredError``。

        为什么是异常而不是 return（见模块顶部）：让任意深度的调用栈一次挂起，
        不必层层 return。挂起后 worker 会交还租约、退出本次执行，等客户端回传
        答案后任务从头重跑（靠 ReplayGuard 跳过已完成的副作用）。
        """
        payload: Dict[str, Any] = {
            "message": str(message),
            "requestedSchema": dict(requested_schema or {"type": "object"}),
        }
        if state:
            # state 用于携带「挂起时的现场」，客户端原样回传，服务端据此恢复
            payload["state"] = dict(state)
        raise InputRequiredError(payload)

    def require_auth(self, provider: str, scopes: List[str]) -> NoReturn:
        """**handler 主动挂起等授权的方式**：抛 ``AuthRequiredError``。

        MCP 侧没有独立的 auth 状态，统一降级成 input_required（见 handler.invoke）。
        """
        raise AuthRequiredError(provider, list(scopes or []), {"message": "需要授权：%s" % provider})

    # ------------------------------------------------------------------ 检查点
    def check_deadline(self) -> None:
        """检查是否超时；超时抛 ``TaskTimeout``。handler 应在每个循环里调用。"""
        if check_deadline(self.deadline_at):
            raise TaskTimeout("任务超出截止时间 %s" % self.deadline_at)

    def check_cancel(self) -> None:
        """检查是否被取消；取消抛 ``TaskCanceled``。"""
        if self._cancel_flag is not None and self._cancel_flag.is_set():
            raise TaskCanceled("任务已被取消")

    def cancel(self) -> None:
        """从外部（另一个线程）请求取消。线程安全。"""
        if self._cancel_flag is not None:
            self._cancel_flag.set()

    # ------------------------------------------------------------------ 副作用
    def effect(self, key: str, fn: Callable[[], T], *, critical: bool = False) -> T:
        """执行一个带重放保护的副作用，**这是本类的核心方法**。

        语义（务必读懂，这是「确定性重放」的心脏）：

        1. 若 ``key`` 在本次或历史执行中已完成 -> **直接返回缓存值，不执行 fn**。
           这就是重放安全：handler 挂起后从头重跑，之前扣过的款不会再扣一次。
        2. 否则执行 ``fn()``，然后登记 key -> 返回值。

        ``critical`` 决定登记的**时机**（代价不对称）：

        * ``critical=True``（扣款/删除/转账）：**写前日志**——先登记「我即将执行」，
          再执行，再补「已完成」。
          为什么必须「写前」？设想先执行、后登记，进程恰好在两者之间崩溃：
          钱扣了，但没有登记，重放时会被当成「没扣过」再扣一次——重复扣款是灾难。
          写前日志让重放能识别「有 begin、无 done = 结果未知」，此时**拒绝重跑**
          （抛错交给人处理），符合「宁可报错也不能重复」的不对称原则。
        * ``critical=False``（进度/埋点/通知）：执行后再尽力登记。丢了最多重复一次，
          无伤大雅，换来更低的关键路径开销。

        返回值必须可 JSON 序列化，否则跨执行重放时会退化成字符串（见 effects 模块）。
        """
        key = str(key)
        # 1. 命中去重：重放安全的关键一步
        if self._guard.done(key):
            return self._guard.get(key)  # type: ignore[return-value]

        # 2. critical 且「崩溃在中间」：结果不确定，拒绝盲目重跑
        if critical and self._guard.is_uncertain(key):
            from tasklane.contract import SpecError

            raise SpecError(
                "critical 副作用 %r 在上次执行中未完成（可能已部分生效），拒绝自动重放" % key,
                detail={"effect_key": key},
                code="EFFECT_UNCERTAIN",
            )

        # 3. 写前日志（仅 critical）
        if critical:
            self._guard.begin(key, critical=True)

        self._effect_count += 1
        value = fn()

        # 4. 登记「已完成」
        self._guard.record(key, value, critical=critical)
        return value

    @property
    def effect_count(self) -> int:
        """本次执行已触发的 effect 数量（EffectAuditMiddleware 用它做预算检查）。"""
        return int(self._effect_count)


__all__ = [
    "TaskContext",
    "InputRequiredError",
    "AuthRequiredError",
    "TaskTimeout",
    "TaskCanceled",
]
