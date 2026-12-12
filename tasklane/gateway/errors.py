"""HTTP / JSON-RPC 错误映射。

**为什么错误必须可归因？**

客户端重试策略完全取决于"这是谁的错"：
  * **4xx + 不可重试**：请求本身不合法（参数错、Part 混了 kind、没权限、幂等键被复用）。
    客户端应该改请求，重试一万次结果一样，还会把故障放大成流量风暴。
  * **5xx / 429 + retryable**：服务端或环境的问题（库锁争用、磁盘抖动、下游超时）。
    客户端应该指数退避重试——这类错误下一毫秒可能就好了。

所以本模块只做两件事：
1. 把契约层异常（按"谁能修"分类）翻译成 ``(HTTP status, JSON-RPC code)``；
2. 保证同样的异常在任何一条协议路径上得到同样的分类，不让 MCP 和 A2A
   对同一个错误给出不同答案（那会让跨协议客户端写出两套兜底逻辑）。

注意 HTTP 状态码与 JSON-RPC code 是**两套**语义：JSON-RPC 规范建议协议错误也回
HTTP 200，让客户端只看 body；但网关层对"连 HTTP 语义都不满足"的错误（解析失败、
请求体超限）仍返回 4xx，便于前面的 LB / WAF / 监控按状态码分流。
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from tasklane.contract import (
    BudgetExceeded,
    CapabilityMissing,
    Conflict,
    LeaseLost,
    NotFound,
    SpecError,
    StoreError,
    TasklaneError,
)

from .jsonrpc import (
    CAPABILITY_MISSING,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    PARSE_ERROR,
    TASK_CONFLICT,
    TASK_NOT_FOUND,
    JsonRpcError,
    err,
)

# 异常类型 -> (HTTP 状态, JSON-RPC code)
# 用 MRO 兜底：子类（LeaseLost / CapabilityMissing）没单列时自动继承父类映射，
# 这样新增异常不会因为漏了映射而掉进 500。
_TYPE_MAP: Dict[type, Tuple[int, int]] = {
    NotFound: (404, TASK_NOT_FOUND),
    CapabilityMissing: (400, CAPABILITY_MISSING),
    LeaseLost: (409, TASK_CONFLICT),
    Conflict: (409, TASK_CONFLICT),
    BudgetExceeded: (422, INVALID_PARAMS),
    StoreError: (503, INTERNAL_ERROR),
    SpecError: (400, INVALID_PARAMS),
    TasklaneError: (500, INTERNAL_ERROR),
}

# 业务 code（TasklaneError.code 字符串）-> (HTTP 状态, JSON-RPC code)
# 同一类异常可能用 code 表达不同含义（SpecError 既能是参数错也能是认证错），
# 必须在类型映射之后用 code 二次细化，否则 401/403/413 会被压成 400。
_CODE_MAP: Dict[str, Tuple[int, int]] = {
    "AUTH": (401, INVALID_REQUEST),
    "UNAUTHORIZED": (401, INVALID_REQUEST),
    "FORBIDDEN": (403, INVALID_REQUEST),
    "SCOPE": (403, INVALID_REQUEST),
    "BODY_TOO_LARGE": (413, INVALID_REQUEST),
    "RATE_LIMITED": (429, INTERNAL_ERROR),
    "REQUEST_STATE": (400, INVALID_PARAMS),
    "PART_CONTRACT": (400, INVALID_PARAMS),
    "ILLEGAL_TRANSITION": (409, TASK_CONFLICT),
    "STATE_UNKNOWN": (400, INVALID_PARAMS),
    "IDEM_CONFLICT": (409, TASK_CONFLICT),
    "TASK_ROW": (500, INTERNAL_ERROR),
    "NOT_FOUND": (404, TASK_NOT_FOUND),
    "CONFLICT": (409, TASK_CONFLICT),
    "BUDGET_EXCEEDED": (422, INVALID_PARAMS),
    "STORE_ERROR": (503, INTERNAL_ERROR),
    "LEASE_LOST": (409, TASK_CONFLICT),
    "SPEC_ERROR": (400, INVALID_PARAMS),
}


def _type_status(exc: BaseException) -> Optional[Tuple[int, int]]:
    for klass in type(exc).__mro__:
        if klass in _TYPE_MAP:
            return _TYPE_MAP[klass]
    return None


def classify(exc: BaseException) -> Tuple[int, int, str, bool]:
    """把异常归成 ``(http_status, rpc_code, code_string, retryable)``。

    顺序很重要：**先按类型确定基线，再按业务 code 细化**。
    反过来做会让 `Conflict(retryable=True)` 这种"环境类冲突"被某个业务 code
    覆盖掉重试语义，而重试语义恰恰是客户端唯一关心的那部分。
    """
    if isinstance(exc, JsonRpcError):
        # 协议错误：PARSE_ERROR 说明连 JSON 都不是，用 400 让前面第一跳就能分流；
        # 其它协议错误按 JSON-RPC 惯例回 200，客户端只看 body。
        status = 400 if exc.code == PARSE_ERROR else 200
        return status, exc.code, "JSONRPC_ERROR", exc.code == INTERNAL_ERROR

    base = _type_status(exc)
    if base is not None:
        status, rpc_code = base
    else:
        status, rpc_code = (500, INTERNAL_ERROR)

    code = str(getattr(exc, "code", "") or "")
    override = _CODE_MAP.get(code)
    if override is not None:
        status, rpc_code = override

    retryable = bool(getattr(exc, "retryable", status >= 500 or status == 429))
    return status, rpc_code, code or type(exc).__name__, retryable


def _detail(exc: BaseException) -> Dict[str, Any]:
    detail = getattr(exc, "detail", None)
    out: Dict[str, Any] = {}
    if isinstance(detail, dict):
        out.update(detail)
    msg = exc.message if isinstance(exc, TasklaneError) else str(exc)
    out.setdefault("message", msg)
    return out


def to_http(exc: BaseException) -> Tuple[int, Dict[str, Any]]:
    """转成 ``(HTTP status, 响应体)``。响应体形状与 JSON-RPC 错误对象保持同构，
    这样同一个客户端解析器既能读 /rpc 的错误也能读 /a2a 的错误。"""
    status, rpc_code, code, retryable = classify(exc)
    body: Dict[str, Any] = {
        "error": {
            "code": rpc_code,
            "message": getattr(exc, "message", None) or str(exc),
            "data": {
                "code": code,
                "retryable": retryable,
                "detail": _detail(exc),
            },
        }
    }
    return status, body


def to_rpc(exc: BaseException, id_: Any = None) -> Dict[str, Any]:
    """转成 JSON-RPC error 响应。

    data 里带上业务 code 与 retryable：客户端按 -32603 这类粗粒度数字分支时
    拿不到"到底该不该重试"，把细信息塞进 data 是唯一不破坏协议的做法。
    """
    _status, rpc_code, code, retryable = classify(exc)
    data: Dict[str, Any] = {
        "code": code,
        "retryable": retryable,
        "detail": _detail(exc),
    }
    if isinstance(exc, CapabilityMissing):
        data["extension"] = getattr(exc, "extension", None)
    return err(id_, rpc_code, getattr(exc, "message", None) or str(exc), data)


def status_only(exc: BaseException) -> int:
    """只要 HTTP 状态（SSE 建立阶段、日志记录用）。"""
    return classify(exc)[0]


__all__ = ["classify", "to_http", "to_rpc", "status_only"]
