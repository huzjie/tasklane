"""事务小工具：``atomic`` 上下文、冲突重试、以及三个跨 repo 共用的零碎工具。

为什么这些看起来"不属于事务"的东西（状态归一化、时间运算）也放这里？
因为它们被 tasks / events / leases 三个 repo 反复用到，而本子包的依赖方向是
``db -> tx -> 各 repo``；放在最底层可以避免 repo 之间互相 import 形成环。
"""

import contextlib
import functools
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Optional, TypeVar

from tasklane.contract import Conflict, now_iso, parse_iso

F = TypeVar("F", bound=Callable[..., Any])

# 契约层给的是 now_iso() 的定长 UTC 格式；这里显式写出解析/格式化模板，
# 保证写进库的字符串和 now_iso() 完全同构（同构才能用 < > 直接比较）。
_ISO_FMT = "%Y-%m-%dT%H:%M:%SZ"


def _looks_locked(exc: sqlite3.OperationalError) -> bool:
    text = str(exc).lower()
    return "database is locked" in text or "database table is locked" in text


@contextlib.contextmanager
def atomic(db):
    """``db.transaction()`` 的薄包装：把 SQLite 的锁冲突翻译成 ``Conflict``。

    为什么不直接用 ``db.transaction()``？
    因为上层（引擎/worker）只认识契约层的异常。``sqlite3.OperationalError:
    database is locked`` 是**瞬时可重试**的失败，如果原样抛出去，
    调用方会当成未知错误而放弃任务；翻译成 ``Conflict``（retryable=True）
    才能被 ``retry_on_conflict`` 自动重试。

    注意：只翻译"锁冲突"，其它 OperationalError（语法错、表不存在）必须原样抛出，
    否则真正的 bug 被当成可重试问题吞掉，越重试越难查。
    """
    try:
        with db.transaction() as conn:
            yield conn
    except sqlite3.OperationalError as exc:
        if _looks_locked(exc):
            raise _conflict("database is locked: %s" % exc) from exc
        raise


def _conflict(message: str, code: Optional[str] = None):
    """构造 ``Conflict``，对契约层构造签名的差异做兼容。

    ``Conflict`` 可能只接受 message，也可能接受 (message, code=...)，
    甚至可能是 (code, message) 或全默认参数的 dataclass 风格异常。
    契约层还在并行开发，签名不确定，所以逐级降级而不是断言某种签名——
    持久层不该因为异常类的构造形状变化而整体不可用。
    """
    if code:
        try:
            return Conflict(message, code=code)
        except TypeError:
            pass
    try:
        return Conflict(message)
    except TypeError:
        exc = Conflict()
        for attr, value in (("message", message), ("code", code)):
            if value is not None:
                try:
                    setattr(exc, attr, value)
                except Exception:  # noqa: BLE001 - 只读属性就放弃
                    pass
        return exc


def retry_on_conflict(fn: F = None, attempts: int = 3, base_delay: float = 0.02):
    """指数退避重试，**只**重试 ``Conflict``。

    支持两种写法::

        @retry_on_conflict
        def f(): ...

        @retry_on_conflict(attempts=5)
        def f(): ...

    为什么只重试 Conflict：``Conflict`` 在契约里被标成 retryable=True，
    语义就是"现在不行、等会儿可能行"（乐观锁撞车、状态被别人改了、库锁争用）。
    ``SpecError`` / ``NotFound`` 重试一万次也还是同样的结果，重试只会放大故障。

    退避用 base_delay * 2**i 而不是固定间隔：撞车的多个 worker 如果同步重试，
    会以相同节拍反复互相踩，指数退避能把它们的相位打散。
    """

    def decorate(func: F) -> F:
        @functools.wraps(func)
        def wrapper(*args: Any, **kwargs: Any):
            last_exc = None
            for i in range(max(1, int(attempts))):
                try:
                    return func(*args, **kwargs)
                except Conflict as exc:
                    last_exc = exc
                    if i == attempts - 1:
                        break
                    time.sleep(base_delay * (2 ** i))
            raise last_exc  # type: ignore[misc]

        return wrapper  # type: ignore[return-value]

    if fn is not None and callable(fn):
        return decorate(fn)
    return decorate


# ---------------------------------------------------------------------------
# 跨 repo 共用的纯函数
# ---------------------------------------------------------------------------
def state_value(state: Any) -> str:
    """把状态统一成"存库用的字符串"。

    入参可能是 ``A2aTaskState`` 枚举、``McpTaskStatus`` 枚举、或已经是个 str。
    取值规则：优先 ``.value``，否则原样 ``str()``。

    这里**不做 MCP->A2A 的语义转换**（working -> TASK_STATE_WORKING 之类），
    那是 gateway 的职责；转换逻辑一旦散落两处，迟早出现两套不一致的映射表。
    """
    if state is None:
        return ""
    value = getattr(state, "value", None)
    if value is None:
        return str(state)
    return str(value)


def parse_any_iso(text: str) -> datetime:
    """解析 ISO 字符串，兼容带毫秒/不带毫秒。"""
    if not text:
        return datetime.utcnow()
    try:
        return parse_iso(text)
    except Exception:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", _ISO_FMT, "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return datetime.utcnow()


def iso_after(now: str, seconds: float) -> str:
    """``now`` 之后 ``seconds`` 秒的时间字符串。用于算租约到期时刻。

    为什么不直接用 ``now_iso() + timedelta``：``now_iso()`` 只给"现在"，
    而这里需要"某个传入的 now + 偏移"（测试要能注入时间），
    所以必须自己解析入参再格式化回同一格式。
    """
    base = parse_any_iso(now)
    return (base + timedelta(seconds=float(seconds))).strftime(_ISO_FMT)


def now_plus(seconds: float) -> str:
    """当前时刻 + seconds。"""
    return iso_after(now_iso(), seconds)
