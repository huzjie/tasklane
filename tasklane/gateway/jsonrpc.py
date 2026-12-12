"""JSON-RPC 2.0 编解码。

为什么把编解码单独一层、而不是散在 HTTP handler 里：
JSON-RPC 的报错要区分 **解析层** 与 **业务层** —— 请求体不是合法 JSON 是 -32700，
JSON 合法但结构不对是 -32600，方法不存在是 -32601。这三类错误都发生在"还没有
进入业务 handler"之前，如果混在 handler 里抛，就会出现"handler 里 try/except
兜底把解析错误也吞成 500"的经典事故。这里先在门口把请求解析成规范结构，
后面所有代码只面对"已验证的 dict"，分支数一下子就少了一半。

错误码的出处必须写清楚，否则下一个人会把 -32004 当成 JSON-RPC 标准码去查文档：
  * ``-32700 / -32600 / -32601 / -32602 / -32603``：JSON-RPC 2.0 规范标准码；
  * ``-32021``：MCP 规范的 Missing Required Client Capability（客户端没声明扩展）；
  * ``-32004 / -32009``：本项目在 tasks 扩展语义上的自有扩展码（任务不存在 / 状态冲突），
    落在规范保留给"实现自定义错误"的 -32000 ~ -32099 区间内。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Union

# ---------------------------------------------------------------- 错误码
PARSE_ERROR = -32700  # JSON-RPC 2.0：请求体不是合法 JSON
INVALID_REQUEST = -32600  # JSON-RPC 2.0：结构非法（缺 jsonrpc / method / id 类型错）
METHOD_NOT_FOUND = -32601  # JSON-RPC 2.0：方法未注册
INVALID_PARAMS = -32602  # JSON-RPC 2.0：参数不合法（A2A Part 违规也落这里）
INTERNAL_ERROR = -32603  # JSON-RPC 2.0：服务端内部错误

CAPABILITY_MISSING = -32021  # MCP：缺少必需的客户端扩展能力
TASK_NOT_FOUND = -32004  # 本项目扩展：taskId 未知
TASK_CONFLICT = -32009  # 本项目扩展：状态冲突 / 幂等键冲突 / 终态不可回退

# id 允许 null（通知场景下客户端也可能显式写 null），但不允许 bool——
# Python 里 True/False 是 int 的子类，不显式排除就会把 {"id": true} 当成 id=1。
_ID_MISSING = object()


class JsonRpcError(Exception):
    """JSON-RPC 协议层异常：只承载 code / message / data，不做业务判断。

    为什么不用契约层的 TasklaneError：这一层的错误在"业务之前"发生，
    它的 code 是协议数字而不是业务字符串，硬塞进 TasklaneError 的 code 字段
    会让 `errors.py` 的映射表出现大量"字符串装数字"的脏数据。
    """

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__("{0}: {1}".format(code, message))
        self.code = int(code)
        self.message = str(message)
        self.data = data

    def to_response(self, id_: Any = None) -> Dict[str, Any]:
        """转成完整的 JSON-RPC error 响应（id 由调用方决定，通常是原请求的 id）。"""
        return err(id_, self.code, self.message, self.data)


# ---------------------------------------------------------------- 构造响应
def ok(id_: Any, result: Any) -> Dict[str, Any]:
    """成功响应。

    result 为 None 时补成 {}：规范要求成功必须有 result 字段，
    而 MCP / A2A 的一些方法（如 tasks/cancel 的无内容返回）天然没有结果体，
    缺字段会让严格客户端直接判定协议错误。
    """
    return {"jsonrpc": "2.0", "id": id_, "result": {} if result is None else result}


def err(id_: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    """错误响应。data 只在非 None 时出现，避免客户端把 null 当成"有附加信息"。"""
    error: Dict[str, Any] = {"code": int(code), "message": str(message)}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": id_, "error": error}


def notification(method: str, params: Any = None) -> Dict[str, Any]:
    """服务端主动通知（无 id）。注意 MCP 2026-07-28 起服务端不得反向请求，
    但 JSON-RPC 通知（如进度、日志）仍是合法单向消息。"""
    out: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        out["params"] = params
    return out


def is_notification(request: Dict[str, Any]) -> bool:
    """没有 id 字段（不是 id=null）的请求是通知，服务端不得回响应。"""
    return isinstance(request, dict) and "id" not in request


# ---------------------------------------------------------------- 解析
def _decode(body: Union[bytes, str]) -> Any:
    if isinstance(body, (bytes, bytearray)):
        try:
            text = bytes(body).decode("utf-8")
        except UnicodeDecodeError as exc:
            # 非 UTF-8 的请求体一律按"不是合法 JSON"处理：JSON 规范只允许 UTF-8
            raise JsonRpcError(PARSE_ERROR, "请求体不是 UTF-8：{0}".format(exc))
    else:
        text = str(body)
    try:
        return json.loads(text)
    except ValueError as exc:
        raise JsonRpcError(
            PARSE_ERROR,
            "请求体不是合法 JSON：{0}".format(exc),
            {"offset": getattr(exc, "pos", None)},
        )


def validate_request(obj: Any) -> Dict[str, Any]:
    """校验单条请求的结构，返回原对象。

    校验项刻意单调：只拦"必然解析不了"的错。像 params 内容、method 拼写这类
    属于业务判断，留给 Router 和具体 handler——在这里做太多会让报错信息离现场太远。
    """
    if not isinstance(obj, dict):
        raise JsonRpcError(
            INVALID_REQUEST, "请求必须是 JSON 对象", {"type": type(obj).__name__}
        )
    if obj.get("jsonrpc") != "2.0":
        # 1.0 客户端会带 "jsonrpc": "1.0"，直接放行会让后续响应格式对不上
        raise JsonRpcError(
            INVALID_REQUEST, "jsonrpc 必须为 \"2.0\"", {"jsonrpc": obj.get("jsonrpc")}
        )
    method = obj.get("method")
    if not isinstance(method, str) or not method.strip():
        raise JsonRpcError(INVALID_REQUEST, "method 必须是非空字符串", {"method": method})

    id_ = obj.get("id", _ID_MISSING)
    if id_ is not _ID_MISSING:
        # bool 必须先排除：isinstance(True, int) 为真，会悄悄把 true 当成 1
        if isinstance(id_, bool) or not isinstance(id_, (str, int, type(None))):
            raise JsonRpcError(
                INVALID_REQUEST,
                "id 只能是字符串、数字或 null",
                {"type": type(id_).__name__},
            )

    params = obj.get("params", _ID_MISSING)
    if params is not _ID_MISSING and not isinstance(params, (dict, list)):
        raise JsonRpcError(
            INVALID_REQUEST, "params 必须是对象或数组", {"type": type(params).__name__}
        )
    return obj


def parse(body: Union[bytes, str]) -> Dict[str, Any]:
    """解析单条请求。

    批量请求请用 ``parse_batch``：这里遇到数组会直接报 INVALID_REQUEST，
    因为"批量"意味着响应也必须是一个数组，调用方需要不同的响应封装逻辑，
    假装它们是单条会导致协议级错误（客户端按数组解析，收到对象直接崩）。
    """
    obj = _decode(body)
    if isinstance(obj, list):
        raise JsonRpcError(
            INVALID_REQUEST, "批量请求请使用 parse_batch()", {"batch_size": len(obj)}
        )
    if obj is None:
        # JSON 字面量 null 是合法 JSON 但不是合法请求
        raise JsonRpcError(INVALID_REQUEST, "请求不能为 null")
    return validate_request(obj)


def parse_batch(body: Union[bytes, str]) -> List[Union[Dict[str, Any], JsonRpcError]]:
    """解析批量请求，逐条校验。

    返回值里同时可能出现 **合法请求** 与 **JsonRpcError**：JSON-RPC 2.0 规定
    批量中单条非法不能拖垮整批（其余请求照常执行），所以错误在这里被"物化"成
    值而不是抛出。空数组按规范必须回 INVALID_REQUEST。
    """
    obj = _decode(body)
    if not isinstance(obj, list):
        raise JsonRpcError(INVALID_REQUEST, "不是批量请求：顶层必须是数组")
    if not obj:
        raise JsonRpcError(INVALID_REQUEST, "批量请求不能为空数组")
    out: List[Union[Dict[str, Any], JsonRpcError]] = []
    for item in obj:
        try:
            out.append(validate_request(item))
        except JsonRpcError as exc:
            out.append(exc)
    return out


def dumps(response: Any) -> bytes:
    """序列化响应体。

    ensure_ascii=False：中文原文输出，既省带宽也让人肉 curl 时能直接读；
    separators 收紧：少 2 字节/键，长轮询场景下累计可观。
    """
    return json.dumps(response, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


__all__ = [
    "PARSE_ERROR",
    "INVALID_REQUEST",
    "METHOD_NOT_FOUND",
    "INVALID_PARAMS",
    "INTERNAL_ERROR",
    "CAPABILITY_MISSING",
    "TASK_NOT_FOUND",
    "TASK_CONFLICT",
    "JsonRpcError",
    "ok",
    "err",
    "notification",
    "is_notification",
    "validate_request",
    "parse",
    "parse_batch",
    "dumps",
]
