"""重试策略、错误分类与死信队列。

**为什么重试要集中成一个策略对象，而不是各个 worker 里写 ``for i in range(3)``？**

因为重试是一堆策略参数的组合：重几次、退避多久、抖多少、哪类异常才值得重试。
把它们散落在调用点，调参时必然漏掉某条分支，最终表现为「线上偶发、测试不复现」。
集中成 ``RetryPolicy`` 之后，改参数只改一处，且能被单测逐一覆盖。

**为什么退避必须带抖动？**

想象 20 个 worker 同时因为数据库抖动失败，它们的重试时刻高度同步：
第 1 次都在 t+0.5s，第 2 次都在 t+1s…… 于是每一波重试都把库存瞬间打满，
形成「同步风暴（thundering herd）」，本已脆弱的依赖被自己的重试锤死。
抖动把每个 worker 的退避时间随机缩放 ±20%，相位被打散，压力变成平缓的斜坡。
这不是优化，是**正确性要求**：没有抖动的重试在生产上是有害的。
"""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from tasklane.contract import (
    BudgetExceeded,
    Conflict,
    NotFound,
    SpecError,
    StoreError,
)

# 默认「值得重试」的异常类型。都是「此刻不行、下一刻可能行」的那一类。
_RETRYABLE_TYPES: Tuple[type, ...] = (Conflict, StoreError, TimeoutError, ConnectionError, OSError)
# 明确「重试也没用」的：同样的输入会得到同样的拒绝。
_NON_RETRYABLE_TYPES: Tuple[type, ...] = (SpecError, NotFound, BudgetExceeded)


@dataclass
class RetryPolicy:
    """一次任务允许的重试策略。"""

    max_attempts: int = 3
    base_delay: float = 0.5
    max_delay: float = 30.0
    jitter: float = 0.2                       # 0.2 表示 ±20%
    backoff: str = "exponential"              # exponential | linear | fixed
    retry_on: Tuple[type, ...] = _RETRYABLE_TYPES


def compute_delay(policy: RetryPolicy, attempt: int) -> float:
    """计算第 ``attempt`` 次重试（从 1 起）应等待的秒数。

    退避公式：
      * exponential：``min(max_delay, base * 2**(attempt-1))``
      * linear：``min(max_delay, base * attempt)``
      * fixed：``base``

    然后按 ``jitter`` 做**对称随机缩放**：``delay * uniform(1-j, 1+j)``。
    用对称缩放而不是「只加不减」，是为了让平均等待不变；
    上限再 cap 一次 ``max_delay``，避免抖动把单次等待顶过界。
    """
    attempt = max(1, int(attempt))
    base = max(0.0, float(policy.base_delay))
    if policy.backoff == "linear":
        raw = base * attempt
    elif policy.backoff == "fixed":
        raw = base
    else:  # exponential（默认）
        raw = base * (2 ** (attempt - 1))
    raw = min(float(policy.max_delay), raw)

    j = max(0.0, min(1.0, float(policy.jitter)))
    if j > 0:
        # uniform(1-j, 1+j)：均值 1，范围 [0.8,1.2]（j=0.2 时）
        raw = raw * random.uniform(1.0 - j, 1.0 + j)
    return max(0.0, min(float(policy.max_delay), raw))


# handler 里「作者自己抛出来的」异常，默认按**可重试**处理。
#
# 为什么和契约层异常反着来：契约层异常（SpecError/NotFound 等）表达的是
# 「这次请求本身就不成立」，重试一百次还是同样的拒绝；而 handler 抛出的
# 普通异常多半是**外部依赖**的问题 —— 第三方接口 502、数据库连接断了一下、
# 临时文件被占用。这类失败重一次往往就好了。
#
# 代价不对称：误判可重试的代价只是多跑一两轮（且受 max_attempts 与退避约束，
# 不会形成风暴）；误判不可重试的代价是一个本来能成的任务被判死刑，
# 而用户看到的是「失败了」，没有第二次机会。
#
# 想显式表达「这个错重试也没用」，把异常的 retryable 属性设成 False 即可。
_HANDLER_ERROR_TYPES: Tuple[type, ...] = (
    RuntimeError, ValueError, TypeError, KeyError, LookupError,
    ArithmeticError, AssertionError, IOError, OSError,
)


def classify_error(exc: BaseException) -> Tuple[bool, float]:
    """判断一个异常是否可重试，返回 ``(可重试, retry_after)``。

    判定顺序（顺序本身就是设计）：
      1. 契约层的「明确不可重试」优先 —— 子类关系下更安全，
         例如 CapabilityMissing 既是 SpecError 也是它自己
      2. 作者显式声明的 retryable 优先于一切默认值
      3. 契约层的「可重试」
      4. handler 抛出的普通异常 → 默认可重试（见 _HANDLER_ERROR_TYPES 注释）
      5. 剩下真正未知的（SystemExit / KeyboardInterrupt 等）→ 不可重试，
         盲目重试只会把问题复制很多遍

    ``retry_after`` 默认 0，表示交给退避策略算。
    """
    if isinstance(exc, _NON_RETRYABLE_TYPES):
        return (False, 0.0)

    flag = getattr(exc, "retryable", None)

    if isinstance(exc, _RETRYABLE_TYPES):
        return (True if flag is None else bool(flag), 0.0)
    if flag is not None:
        return (bool(flag), 0.0)
    if isinstance(exc, _HANDLER_ERROR_TYPES):
        return (True, 0.0)
    return (False, 0.0)


def should_retry(policy: RetryPolicy, attempt: int, exc: BaseException) -> bool:
    """综合策略与异常，判断是否还要再试一次。

    ``attempt`` 是「已经用掉的次数」（第 1 次执行后 attempt==1）。
    只有「还有剩余次数」且「异常可重试」且「异常类型在 policy.retry_on 内」才返回 True。
    ``retry_on`` 默认覆盖了所有可重试类型；调用方可以收窄成更保守的白名单。
    """
    if int(attempt) >= int(policy.max_attempts):
        return False
    if policy.retry_on and not isinstance(exc, tuple(policy.retry_on)):
        # 显式白名单：即便 classify 认为可重试，只要不在白名单里也不重试
        ok, _ = classify_error(exc)
        if not ok:
            return False
    ok, _ = classify_error(exc)
    return bool(ok)


@dataclass
class DeadLetter:
    """一条死信：重试耗尽或不可重试而被放弃的任务。

    这里只是内存记录，**真实场景应落库**（新建 dead_letters 表或复用事件表），
    但 runtime 子包的承诺是「不引入新表、不改 schema」，所以保持内存实现。
    进程重启后死信列表会丢失，这被有意接受：死信是运维信号而非权威状态，
    权威状态始终在 tasks 表里（state=FAILED）。
    """

    task_id: str
    reason: str
    at: float = field(default_factory=time.time)
    metadata: dict = field(default_factory=dict)


class DeadLetterQueue:
    """死信队列（内存、线程安全、有上限）。"""

    def __init__(self, limit: int = 1000) -> None:
        self._items: List[DeadLetter] = []
        self._limit = int(limit)
        self._lock = threading.Lock()

    def push(self, task_id: str, reason: str, metadata: Optional[dict] = None) -> None:
        with self._lock:
            self._items.append(DeadLetter(task_id=task_id, reason=reason, metadata=dict(metadata or {})))
            # 超上限时丢最老的：死信只是信号，不需要无限堆积
            overflow = len(self._items) - self._limit
            if overflow > 0:
                del self._items[:overflow]

    def list(self, limit: int = 100) -> List[DeadLetter]:
        with self._lock:
            # 返回最近 limit 条（按入队顺序，老的在前）
            return list(self._items[-int(limit):]) if limit else list(self._items)

    def drain(self) -> List[DeadLetter]:
        """取走并清空全部死信（运维批处理用）。"""
        with self._lock:
            items = list(self._items)
            self._items = []
            return items

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


__all__ = [
    "RetryPolicy",
    "compute_delay",
    "classify_error",
    "should_retry",
    "DeadLetter",
    "DeadLetterQueue",
]
