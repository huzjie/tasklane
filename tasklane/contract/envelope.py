"""结果信封与能力协商。

MCP 2026-07-28 起，每个 result 必须带 `resultType`：
- 缺省会被当作 `"complete"`，但这只是兼容期的默认值，新服务器必须显式标注，
  否则客户端无法区分「真的做完了」和「还没升级的服务器」；
- 三个值各有语义：`task`（已建任务，去轮询）、`input_required`（挂起等人）、
  `complete`（本次调用真的结束了，成败看 status）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any, Dict, List, Optional

from .errors import CapabilityMissing, SpecError
from .task import Artifact, TaskView, now_iso

REQUEST_STATE = "REQUEST_STATE"

# 能力的规范键名（逆域名风格）。写全名最保险，但配置里手写太长，容易写错一个字母就静默失效，
# 所以下面提供缩写别名。
CAP_TASKS = "io.modelcontextprotocol/tasks"
CAP_ELICITATION = "io.modelcontextprotocol/elicitation"
CAP_SAMPLING = "io.modelcontextprotocol/sampling"
CAP_ROOTS = "io.modelcontextprotocol/roots"

CAPABILITY_ALIASES: Dict[str, str] = {
    "tasks": CAP_TASKS,
    "task": CAP_TASKS,
    "elicitation": CAP_ELICITATION,
    "elicit": CAP_ELICITATION,
    "sampling": CAP_SAMPLING,
    "sample": CAP_SAMPLING,
    "roots": CAP_ROOTS,
    "root": CAP_ROOTS,
}

RESULT_TYPE_COMPLETE = "complete"
RESULT_TYPE_TASK = "task"
RESULT_TYPE_INPUT_REQUIRED = "input_required"

# requestState 的 TTL。
#
# 15 分钟太短 —— 这个值的第一版就是 900，理由是「限制重放窗口」。
# 但它保护的对象是**等人回答一个问题的现场**，而人在会上、在通勤、在睡觉。
# 实测里最常见的失败是「用户第二天早上点开消息，令牌已过期」，
# 于是任务永久卡在 input_required，只能人工 cancel 重来。
#
# 24 小时是权衡后的值：覆盖一个完整工作日跨时区，同时仍然是一个有限窗口。
# 真正的重放防护不靠 TTL，靠 HMAC —— TTL 只是「别让陈旧现场无限期有效」。
# 对安全性要求高的场景（如审批），调用方应显式传更短的 ttl。
REQUEST_STATE_TTL = 24 * 3600
# 允许的时钟前跳（秒）：分布式节点之间时间不会完全一致，但也不能无限信任未来时间戳
_MAX_CLOCK_SKEW = 60


# --------------------------------------------------------------- 能力协商


def normalize_capability(name: str) -> str:
    """把缩写别名展开成规范键名；不认识的保留原样（便于第三方扩展透传）。"""
    if not isinstance(name, str):
        raise SpecError("能力名必须是字符串", detail={"type": type(name).__name__})
    key = name.strip()
    if key in CAPABILITY_ALIASES:
        return CAPABILITY_ALIASES[key]
    if "/" in key:
        return key
    lowered = key.lower()
    return CAPABILITY_ALIASES.get(lowered, key)


def _declared(caps: Optional[Any]) -> set:
    """把各种形态的能力声明归一成「已声明能力名」集合。

    支持三种常见写法，因为配置文件、握手报文、代码常量风格各不相同：
    `{"tasks": true}`、`{"io.../tasks": {}}`、`["tasks", "roots"]`。
    """
    declared = set()
    if not caps:
        return declared
    if isinstance(caps, dict):
        for raw_name, value in caps.items():
            # 值为 False / None / 空 dict 表示显式关闭，不算声明
            if value is None or value is False:
                continue
            if isinstance(value, dict):
                if value.get("enabled") is False:
                    continue
                declared.add(normalize_capability(raw_name))
                continue
            if isinstance(value, (list, tuple, set, str, int, float)) or value is True:
                declared.add(normalize_capability(raw_name))
        return declared
    if isinstance(caps, (list, tuple, set, frozenset)):
        for item in caps:
            if item:
                declared.add(normalize_capability(str(item)))
        return declared
    return declared


def negotiate(
    client_caps: Dict[str, Any],
    server_caps: Dict[str, Any],
    required: List[str],
) -> Dict[str, List[str]]:
    """能力握手。

    只有「双方都声明」的能力才算启用：客户端没声明就没法应答 elicitation，
    服务端没实现就没法发起 sampling，任一侧缺失都只能降级。
    `required` 里出现未启用的能力即抛 `CapabilityMissing`（错误码 -32021），
    因为继续跑下去只会在深层报一个更难懂的错误。
    """
    client = _declared(client_caps)
    server = _declared(server_caps)
    enabled = sorted(client & server)

    missing: List[str] = []
    for name in required or []:
        full = normalize_capability(name)
        if full not in enabled:
            missing.append(full)

    if missing:
        # 去重但保持顺序：报错时列全，方便用户一次性改完配置
        uniq: List[str] = []
        for name in missing:
            if name not in uniq:
                uniq.append(name)
        raise CapabilityMissing(
            uniq[0],
            message="缺少扩展 {0}：客户端需在 _meta.capabilities 中声明".format(uniq[0]),
            detail={"missing": uniq, "enabled": enabled},
        )

    return {"enabled": enabled, "missing": []}


# --------------------------------------------------------------- 结果信封


def _state_str(task_view: TaskView) -> str:
    """取状态字符串；对非法枚举值容错，避免序列化路径把整个响应打死。"""
    state = getattr(task_view, "state", None)
    value = getattr(state, "value", None)
    return str(value if value is not None else state)


def _status_payload(task_view: TaskView, message: str = "") -> Dict[str, Any]:
    """构造 A2A 风格的 status 对象。"""
    status: Dict[str, Any] = {
        "state": _state_str(task_view),
        "timestamp": task_view.updated_at or now_iso(),
    }
    if message:
        status["message"] = message
    elif getattr(task_view, "error", None):
        status["message"] = str(task_view.error.get("message", "")) or "任务失败"
    return status


def _artifacts_payload(task_view: TaskView) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for item in getattr(task_view, "artifacts", None) or []:
        out.append(item.to_dict() if isinstance(item, Artifact) else dict(item))
    return out


def complete_result(task_view: TaskView) -> Dict[str, Any]:
    """终局结果：带上全部产物与 output。

    注意 resultType 用 `complete` 而不是 `completed`——它是信封的判别值，
    与任务状态（state=completed）不是一个词汇表，混用会让客户端的分支直接走空。
    """
    return {
        "resultType": RESULT_TYPE_COMPLETE,
        "taskId": task_view.task_id,
        "status": _status_payload(task_view),
        "artifacts": _artifacts_payload(task_view),
        "output": task_view.output if task_view.output is not None else {},
    }


def task_result(task_view: TaskView) -> Dict[str, Any]:
    """已受理：返回 taskId，让客户端去轮询 / 订阅。"""
    return {
        "resultType": RESULT_TYPE_TASK,
        "taskId": task_view.task_id,
        "status": _status_payload(task_view),
    }


def input_required_result(task_view: TaskView) -> Dict[str, Any]:
    """挂起等人：`inputRequests` 描述要什么，`requestState` 是密封的续跑凭据。"""
    pending = task_view.pending_input or {}
    return {
        "resultType": RESULT_TYPE_INPUT_REQUIRED,
        "taskId": task_view.task_id,
        "status": _status_payload(task_view),
        "inputRequests": pending,
        "requestState": task_view.request_state or "",
    }


def failure_result(task_view: TaskView, result_type: str = RESULT_TYPE_COMPLETE) -> Dict[str, Any]:
    """失败结果。

    resultType 默认 `complete`：MCP 没有独立的 "failed" 信封值，
    失败信息放在 status.state=FAILED 与 error 里，客户端按 status 分支即可。
    """
    payload = {
        "resultType": result_type,
        "taskId": task_view.task_id,
        "status": _status_payload(task_view),
        "error": task_view.error or {},
        "isError": True,
    }
    return payload


def stamp_result_type(payload: Dict[str, Any]) -> Dict[str, Any]:
    """给没有 resultType 的旧信封补上默认值（就地修改并返回，便于链式调用）。"""
    if not isinstance(payload, dict):
        raise SpecError("result 必须是对象", detail={"type": type(payload).__name__})
    if not payload.get("resultType"):
        payload["resultType"] = RESULT_TYPE_COMPLETE
    return payload


# --------------------------------------------------------------- requestState 密封


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64u_decode(text: str) -> bytes:
    # 补回 padding：urlsafe_b64decode 对长度不是 4 的倍数会直接报错
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _key_bytes(key: str) -> bytes:
    if isinstance(key, bytes):
        return key
    if not key:
        raise SpecError("requestState 密钥不能为空", code=REQUEST_STATE)
    return str(key).encode("utf-8")


def seal_request_state(payload: Dict[str, Any], key: str) -> str:
    """把服务端状态密封成 `body.ts.sig` 的不透明串交给客户端回传。

    为什么是 HMAC 而不是 AES：标准库没有对称加密实现，引入第三方库就违背零依赖；
    而这里真正需要的性质是「客户端改不了」——防篡改，不是保密。
    状态本身是服务端自己写的，不含用户隐私，读出来也改不动签名，所以 HMAC 足够。

    额外用 sort_keys 固化序列化顺序：否则同一份 dict 在不同版本里可能算出不同签名，
    造成"自己签的自己验不过"的幽灵 bug。
    """
    body = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ts = int(time.time())
    ts_token = format(ts, "x").encode("ascii")
    mac = hmac.new(_key_bytes(key), body + b"." + ts_token, hashlib.sha256).digest()
    return "{0}.{1}.{2}".format(_b64u_encode(body), _b64u_encode(ts_token), _b64u_encode(mac[:16]))


def open_request_state(token: str, key: str, ttl_seconds: int = REQUEST_STATE_TTL) -> Dict[str, Any]:
    """校验并还原 requestState。

    requestState 是**客户端可控输入**，因此每一步都必须假设它被篡改过：
    分段数量、base64 合法性、签名、时间窗，任何一步失败都抛 `SpecError(REQUEST_STATE)`，
    且错误信息不泄露"签名错了还是过期了"之外的细节。
    """
    if not isinstance(token, str) or not token:
        raise SpecError("requestState 为空", code=REQUEST_STATE)
    segments = token.split(".")
    if len(segments) != 3:
        raise SpecError("requestState 结构非法", detail={"segments": len(segments)}, code=REQUEST_STATE)

    body_b64, ts_b64, sig_b64 = segments
    try:
        body = _b64u_decode(body_b64)
        ts_token = _b64u_decode(ts_b64)
        signature = _b64u_decode(sig_b64)
    except (ValueError, TypeError) as exc:
        raise SpecError("requestState 不是合法 base64url：{0}".format(exc), code=REQUEST_STATE)

    expected = hmac.new(_key_bytes(key), body + b"." + ts_token, hashlib.sha256).digest()[:16]
    # 用 compare_digest 而不是 ==，避免通过比较耗时侧信道逐字节猜签名
    if not hmac.compare_digest(signature, expected):
        raise SpecError("requestState 签名校验失败", code=REQUEST_STATE)

    try:
        issued = int(ts_token.decode("ascii"), 16)
    except (ValueError, UnicodeDecodeError):
        raise SpecError("requestState 时间戳非法", code=REQUEST_STATE)

    age = int(time.time()) - issued
    # 三种 TTL 语义要分清，混用会造成「以为在守住时间窗、其实完全没守」：
    #   ttl_seconds > 0  ：正常校验最大年龄
    #   ttl_seconds == 0 ：显式要求「已过期的立即拒绝」，即 age > 0 就算过期
    #   ttl_seconds < 0  ：调用方传错了，直接报错而不是静默跳过
    #
    # 早期实现写成 `if ttl_seconds and ttl_seconds > 0 and age > ttl:`，
    # 结果传负数被当成「不校验」—— 一个本该更严格的参数反而把保护关掉了。
    # 这种"负值走默认分支"的写法在安全检查里特别危险，宁可报错。
    if ttl_seconds is None:
        ttl_seconds = 0
    try:
        ttl_int = int(ttl_seconds)
    except (TypeError, ValueError):
        raise SpecError("ttl_seconds 必须是整数", code=REQUEST_STATE)
    if ttl_int < 0:
        raise SpecError(
            "ttl_seconds 不能为负（负值会让过期检查失效）",
            detail={"ttl": ttl_int},
            code=REQUEST_STATE,
        )
    if age > ttl_int:
        raise SpecError(
            "requestState 已过期",
            detail={"age": age, "ttl": ttl_int},
            code=REQUEST_STATE,
        )
    if age < -_MAX_CLOCK_SKEW:
        # 未来时间戳说明签发方的时钟乱了，或者有人在伪造重放窗口
        raise SpecError("requestState 时间戳来自未来", detail={"age": age}, code=REQUEST_STATE)

    try:
        payload = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise SpecError("requestState 内容损坏：{0}".format(exc), code=REQUEST_STATE)
    if not isinstance(payload, dict):
        raise SpecError("requestState 必须是对象", detail={"type": type(payload).__name__}, code=REQUEST_STATE)
    return payload


__all__ = [
    "CAP_TASKS",
    "CAP_ELICITATION",
    "CAP_SAMPLING",
    "CAP_ROOTS",
    "CAPABILITY_ALIASES",
    "RESULT_TYPE_COMPLETE",
    "RESULT_TYPE_TASK",
    "RESULT_TYPE_INPUT_REQUIRED",
    "REQUEST_STATE",
    "REQUEST_STATE_TTL",
    "normalize_capability",
    "negotiate",
    "complete_result",
    "task_result",
    "input_required_result",
    "failure_result",
    "stamp_result_type",
    "seal_request_state",
    "open_request_state",
]
