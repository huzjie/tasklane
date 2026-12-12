"""handler 调用与结果归一，以及输入校验。

handler 是一个普通函数：``def fn(ctx: TaskContext) -> Optional[dict]``。它可能：

* 正常返回一个 dict（作为 output）；
* 通过 ``ctx.set_output`` / ``ctx.add_artifact`` 产出（返回 None 也行）；
* 通过 ``ctx.request_input`` / ``ctx.require_auth`` 抛控制流异常挂起；
* 超时（``TaskTimeout``）、超预算（``BudgetExceeded``）、被取消（``TaskCanceled``）；
* 抛出普通异常（可能是可重试的）。

``invoke`` 把这些杂乱的结果**归一**成 ``HandlerResult``，或抛出 ``RetryableFailure``
把「是否重试」的决定权交回给 worker。这样 worker 的状态机只面对少数几种情形，
不需要在每个分支里重复判断异常类型。

**为什么自己做极简 JSON Schema 校验，而不引入 jsonschema？**

零依赖是这个项目的硬承诺：任何第三方库都会把一个 `pip install` 的负担带给使用者，
并且在受限环境（离线、审计、单文件分发）里寸步难行。而我们真正需要的校验非常窄——
一个任务入参的顶层 type / required / properties / additionalProperties。
这四样用几十行就能覆盖 95% 的误用，远比拖进一个依赖树划算。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from tasklane.contract import A2aTaskState, BudgetExceeded, SpecError

from .context import (
    AuthRequiredError,
    InputRequiredError,
    TaskCanceled,
    TaskContext,
    TaskTimeout,
)
from .retry import classify_error

# JSON Schema 的 type 关键字到 Python 类型的映射。注意 bool 是 int 的子类，
# 校验 integer 时要显式排除 bool（否则 True 会被当成整数 1 通过）。
_TYPE_MAP: Dict[str, Any] = {
    "object": dict,
    "array": (list, tuple),
    "string": str,
    "number": (int, float),
    "integer": int,
    "boolean": bool,
    "null": type(None),
}


@dataclass
class HandlerResult:
    """一次 handler 调用的归一化结果。"""

    output: Optional[dict] = None
    artifacts: List[Any] = field(default_factory=list)
    state: A2aTaskState = A2aTaskState.TASK_STATE_COMPLETED
    # 失败相关（非失败态时忽略）
    error: Optional[Dict[str, Any]] = None
    retryable: bool = False
    retry_after: float = 0.0


class RetryableFailure(Exception):
    """包装一个「可重试」的失败，把决定权交回 worker。

    为什么不让 invoke 直接返回 failed：因为「是否重试」依赖 worker 才知道的上下文
    （还剩几次尝试、是否 drain、退避策略），invoke 只负责判断异常**能不能**重试。
    """

    def __init__(self, cause: BaseException, retry_after: float = 0.0) -> None:
        self.cause = cause
        self.retry_after = float(retry_after)
        super().__init__("retryable failure: %s" % cause)


def _fail(message: str, code: str, retryable: bool = False) -> HandlerResult:
    return HandlerResult(
        state=A2aTaskState.TASK_STATE_FAILED,
        error={"code": code, "message": message, "retryable": bool(retryable)},
        retryable=retryable,
    )


def invoke(ctx: TaskContext, spec: Any) -> HandlerResult:
    """调用 handler 并归一结果。可能抛 ``RetryableFailure``（可重试失败）。

    处理顺序刻意把「控制流异常」放最前面：它们不是错误，而是正常的协议动作。
    """
    fn = getattr(spec, "func", None)
    if not callable(fn):
        return _fail("handler %r 不可调用" % getattr(spec, "name", "?"), "HANDLER_NOT_CALLABLE")

    try:
        raw = fn(ctx)
    except InputRequiredError as exc:
        # 正常挂起，不是失败。载荷写回 ctx 供 worker 读取。
        ctx.pending_input_payload = dict(exc.payload)
        return HandlerResult(
            output=None,
            artifacts=ctx.collected_artifacts,
            state=A2aTaskState.TASK_STATE_INPUT_REQUIRED,
        )
    except AuthRequiredError as exc:
        # MCP 侧没有独立的 auth 态，统一降级成 input_required。
        # 这样无论客户端说 MCP 还是 A2A，都能收到「需要人介入」的同一档信号。
        payload = dict(exc.payload)
        payload["authRequired"] = True
        payload["provider"] = exc.provider
        payload["scopes"] = list(exc.scopes)
        ctx.pending_input_payload = payload
        return HandlerResult(
            output=None,
            artifacts=ctx.collected_artifacts,
            state=A2aTaskState.TASK_STATE_INPUT_REQUIRED,
        )
    except TaskCanceled:
        return HandlerResult(
            state=A2aTaskState.TASK_STATE_CANCELED,
            artifacts=ctx.collected_artifacts,
            error={"code": "CANCELED", "message": "handler 检测到取消", "retryable": False},
        )
    except TaskTimeout as exc:
        # 超时不可重试：同样的截止时间再跑一次必然再次超时。
        return _fail("handler 超时：%s" % exc, "TIMEOUT", retryable=False)
    except BudgetExceeded as exc:
        return _fail("超出预算：%s" % exc, "BUDGET_EXCEEDED", retryable=False)
    except Exception as exc:  # noqa: BLE001 - 统一分类，交由 worker 决策
        retryable, retry_after = classify_error(exc)
        if retryable:
            # 可重试：抛给 worker，由它结合剩余次数决定
            raise RetryableFailure(exc, retry_after=retry_after)
        # 不可重试：直接判失败
        return _fail(
            "%s: %s" % (type(exc).__name__, exc),
            getattr(exc, "code", "HANDLER_ERROR"),
            retryable=False,
        )

    # ---- 正常返回：合并 output 与 artifacts ----
    output: Dict[str, Any] = dict(ctx.output or {})
    if isinstance(raw, dict):
        output.update(raw)
    elif raw is not None:
        # handler 返回了非 dict 的非空值：放进 result 字段，避免直接丢弃用户结果
        output["result"] = raw

    return HandlerResult(
        output=output or None,
        artifacts=ctx.collected_artifacts,
        state=A2aTaskState.TASK_STATE_COMPLETED,
    )


# ---------------------------------------------------------------------------
# 极简 JSON Schema 校验
# ---------------------------------------------------------------------------
def _type_ok(value: Any, expected: str) -> bool:
    """判断 value 是否符合 JSON Schema 的某个 type 名字。"""
    if expected == "integer":
        # bool 是 int 的子类，必须排除，否则 True 会被当整数通过
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    py = _TYPE_MAP.get(expected)
    if py is None:
        return True  # 不认识的 type：放行（宽松，避免误伤自定义扩展）
    return isinstance(value, py)


def _validate(schema: Dict[str, Any], value: Any, path: str) -> None:
    """递归校验一个值。只支持 type / required / properties / additionalProperties。"""
    if not isinstance(schema, dict):
        return

    expected = schema.get("type")
    if expected is not None:
        if isinstance(expected, (list, tuple)):
            if not any(_type_ok(value, str(t)) for t in expected):
                raise SpecError(
                    "字段 %s 类型不符：期望 %s，实际 %s" % (path, "|".join(map(str, expected)), type(value).__name__),
                    detail={"path": path},
                    code="INPUT_SCHEMA",
                )
        elif not _type_ok(value, str(expected)):
            raise SpecError(
                "字段 %s 类型不符：期望 %s，实际 %s" % (path, expected, type(value).__name__),
                detail={"path": path},
                code="INPUT_SCHEMA",
            )

    # required / properties / additionalProperties 只对 object 生效
    if isinstance(value, dict):
        required = schema.get("required") or []
        for name in required:
            if name not in value:
                raise SpecError(
                    "缺少必填字段 %s 于 %s" % (name, path),
                    detail={"path": path, "field": name},
                    code="INPUT_SCHEMA",
                )
        props = schema.get("properties") or {}
        for name, subschema in props.items():
            if name in value:
                _validate(subschema, value[name], "%s.%s" % (path, name))
        if schema.get("additionalProperties") is False:
            extra = [k for k in value.keys() if k not in props]
            if extra:
                raise SpecError(
                    "存在多余的字段 %s 于 %s" % (",".join(map(str, extra)), path),
                    detail={"path": path, "extra": extra},
                    code="INPUT_SCHEMA",
                )


def validate_input(spec: Any, payload: Any) -> None:
    """若有 input_schema，对入参做极简校验；不合法抛 ``SpecError(code=INPUT_SCHEMA)``。"""
    schema = getattr(spec, "input_schema", None)
    if not schema:
        return
    _validate(schema, payload, "$")


__all__ = [
    "HandlerResult",
    "RetryableFailure",
    "invoke",
    "validate_input",
]
