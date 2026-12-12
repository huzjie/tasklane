"""契约层异常体系。

为什么要分层：调用方需要按「谁能修」来分派，而不是去匹配错误文本。
- `SpecError` / `NotFound` 是调用方的问题（参数不合法、状态机用错、资源不存在），重试一万次也一样；
- `Conflict` / `StoreError` 是时序或环境的问题（乐观锁、幂等键撞车、磁盘抖动），重试有意义；
- `CapabilityMissing` / `LeaseLost` / `BudgetExceeded` 是子系统语义，继承自上面某一层，
  这样上层既能 `except Conflict` 粗粒度兜住租约问题，也能精确定位到 `LeaseLost`。

错误码用字符串而不是数字，唯一强制数字的是 MCP 规范绑定的 `-32021`。
"""

from __future__ import annotations

from typing import Any, Dict, Optional


class TasklaneError(Exception):
    """所有契约层异常的基类。

    `code` 供上层做稳定的机器可读分派（日志、指标、JSON-RPC error.data.code），
    `retryable` 供调度器决定「要不要再排一次」——不要用 `isinstance` 猜，显式声明更可靠。
    """

    code = "TASKLANE_ERROR"
    retryable = False

    def __init__(
        self,
        message: str,
        detail: Optional[Dict[str, Any]] = None,
        code: Optional[str] = None,
        retryable: Optional[bool] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        # 一律拷贝，避免调用方后续改动 dict 导致异常里的上下文被悄悄改写
        self.detail: Dict[str, Any] = dict(detail or {})
        if code is not None:
            self.code = code
        if retryable is not None:
            self.retryable = bool(retryable)

    def to_dict(self) -> Dict[str, Any]:
        """转成可直接塞进 JSON-RPC error / A2A error 对象的形状。"""
        return {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "detail": dict(self.detail),
        }

    def __repr__(self) -> str:  # 调试时一眼看到码与可重试性
        return "{0}(code={1!r}, message={2!r}, retryable={3})".format(
            type(self).__name__, self.code, self.message, self.retryable
        )


class SpecError(TasklaneError):
    """契约违规：数据不合法、非法状态迁移、成员互斥被违反。

    重试没有意义——同样的输入会得到同样的拒绝。
    """

    code = "SPEC_ERROR"
    retryable = False


class NotFound(TasklaneError):
    """资源不存在（taskId 未知、artifact 已被回收）。"""

    code = "NOT_FOUND"
    retryable = False


class Conflict(TasklaneError):
    """乐观锁冲突 / 幂等键冲突 / 重复提交。

    这类错误往往在下一刻就自愈（对方提交完成、锁释放），所以默认可重试。
    """

    code = "CONFLICT"
    retryable = True


class CapabilityMissing(SpecError):
    """客户端未声明服务端必需的扩展能力。

    错误码固定 `-32021`（MCP 的 Missing Required Client Capability），
    因为客户端会按这个数字做分支，不能自造。
    消息里必须点名缺的是哪个扩展，否则用户面对配置错误无从下手。
    """

    code = "-32021"
    retryable = False

    def __init__(
        self,
        extension: str,
        message: Optional[str] = None,
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.extension = extension
        msg = message or "缺少扩展 {0}：客户端需在 _meta.capabilities 中声明".format(extension)
        merged: Dict[str, Any] = {"extension": extension}
        if detail:
            merged.update(detail)
        super().__init__(msg, detail=merged, code="-32021")


class StoreError(TasklaneError):
    """持久化层失败（SQLite busy、磁盘满、行损坏）。

    归为可重试，但调用方仍应配合退避，避免把库打崩。
    """

    code = "STORE_ERROR"
    retryable = True


class LeaseLost(Conflict):
    """租约已被别的 worker 抢走（本 worker 还在跑，但结果必须丢弃）。

    继承 Conflict：租约问题本质是时序冲突，上层用 `except Conflict` 也能兜住。
    """

    code = "LEASE_LOST"
    retryable = True


class BudgetExceeded(TasklaneError):
    """超出预算（尝试次数、时长、产物体积、分片数、嵌套深度）。

    不可重试：同样的预算再跑一次必然再次超限，应该升级给用户或降级输出。
    """

    code = "BUDGET_EXCEEDED"
    retryable = False


__all__ = [
    "TasklaneError",
    "SpecError",
    "NotFound",
    "Conflict",
    "CapabilityMissing",
    "StoreError",
    "LeaseLost",
    "BudgetExceeded",
]
