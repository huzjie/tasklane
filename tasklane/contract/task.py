"""任务与产物的数据模型：纯数据，不做任何 IO。

设计取舍：
- `Artifact` / `StatusUpdate` / `Message` 用 frozen dataclass —— 它们一旦发出就不该被改，
  否则"我看到的产物"和"别人看到的产物"会不一致，审计也就无从谈起；
- `TaskView` 故意是可变 dataclass —— engine 在推进过程中会就地更新它，
  每改一次就重建一个不可变对象会让大任务的内循环产生大量垃圾；
- 时间一律存 ISO8601 UTC 字符串（`2026-12-12T05:00:00Z`），**不用时间戳浮点**：
  浮点时间戳在跨机器、跨时区、跨语言时会被反复误读成本地时间，
  而字符串形式在 SQLite 里还能按字典序直接排序。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .errors import SpecError
from .ids import new_message_id
from .part import Part
from .state import A2aTaskState, coerce_a2a_state, is_paused, is_terminal

TASK_ROW = "TASK_ROW"

# 结果信封里表示「本次请求已结束、无需恢复」的 resultType。
# "task" 与 "input_required" 都是可恢复的（后者等用户回话），不能算终态。
TERMINAL_RESULT_TYPES = frozenset({"complete", "failed", "cancelled"})

# A2A 只有这两种 role
VALID_ROLES = frozenset({"user", "agent"})

_ISO_FMT = "%Y-%m-%dT%H:%M:%SZ"


def now_iso() -> str:
    """当前 UTC 时间，秒级精度，带 `Z` 后缀。

    秒级足够：任务编排的时间精度需求到不了毫秒，截断反而让同一秒内的多次写入
    在字典序里稳定并列，避免"看起来倒流"的日志。
    """
    return datetime.now(timezone.utc).strftime(_ISO_FMT)


def parse_iso(s: Optional[str]) -> Optional[datetime]:
    """容错解析 ISO8601，返回带时区的 UTC datetime；空值返回 None。

    容错点：`Z`（fromisoformat 在 3.8~3.10 不认）、空格分隔、只有日期、
    以及库/人工写进来的 `+0800` 无冒号偏移。解析不出来就返回 None 而不是抛错——
    时间戳坏了不该让整个任务读不出来。
    """
    if not s:
        return None
    if isinstance(s, datetime):
        dt: Optional[datetime] = s
    else:
        text = str(s).strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        text = text.replace(" ", "T", 1)
        dt = None
        for candidate in (text, text.replace("+0000", "+00:00")):
            try:
                dt = datetime.fromisoformat(candidate)
                break
            except ValueError:
                continue
        if dt is None:
            try:
                dt = datetime.strptime(text[:10], "%Y-%m-%d")
            except ValueError:
                return None
    if dt.tzinfo is None:
        # 无时区的一律按 UTC 解释：本项目写出去的时间都是 UTC，读回来也按 UTC
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(value: Any) -> Optional[str]:
    """序列化辅助：datetime 转 ISO 字符串，字符串原样返回，None 保持 None。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).strftime(_ISO_FMT)
    return str(value)


def _state_value(state: Any) -> str:
    """把 state 统一成线上字符串；未知值原样输出，避免序列化时把任务打死。"""
    try:
        return coerce_a2a_state(state).value
    except SpecError:
        return str(state)


@dataclass(frozen=True)
class Artifact:
    """A2A Artifact：一次任务交付的产物（文件 / 结构化结果 / 引用链接）。"""

    artifact_id: str
    name: str
    parts: Tuple[Part, ...]
    mime: str = "application/json"
    sha256: str = ""
    size: int = 0
    created_at: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)

    def is_empty(self) -> bool:
        """没有任何有效内容（用于跳过空产物，而不是把空壳发给用户）。"""
        return not self.parts or all(p.content_member is None for p in self.parts)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "artifactId": self.artifact_id,
            "name": self.name,
            "parts": [p.to_dict() for p in self.parts],
            "mime": self.mime,
            "sha256": self.sha256,
            "size": self.size,
            "createdAt": _iso(self.created_at),
            "metadata": dict(self.metadata or {}),
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Artifact":
        if not isinstance(d, dict):
            raise SpecError("Artifact 必须是对象", detail={"type": type(d).__name__}, code=TASK_ROW)
        raw_parts = d.get("parts") or []
        parts: List[Part] = []
        for item in raw_parts:
            parts.append(item if isinstance(item, Part) else Part.from_dict(item))
        return cls(
            artifact_id=str(d.get("artifactId", d.get("artifact_id", ""))),
            name=str(d.get("name", "")),
            parts=tuple(parts),
            mime=str(d.get("mime", "application/json")),
            sha256=str(d.get("sha256", "") or ""),
            size=int(d.get("size", 0) or 0),
            created_at=str(_iso(d.get("createdAt", d.get("created_at", ""))) or ""),
            metadata=dict(d.get("metadata") or {}),
        )


@dataclass(frozen=True)
class StatusUpdate:
    """一条对外可见的状态更新（A2A 的 status 字段 + MCP 的心跳）。"""

    state: A2aTaskState
    message: str = ""
    at: str = ""
    progress: Optional[float] = None
    seq: int = 0

    def __post_init__(self) -> None:
        object.__setattr__(self, "state", coerce_a2a_state(self.state))
        if self.progress is not None and not (0.0 <= float(self.progress) <= 1.0):
            # 0~1 是 A2A 的约定；有人会传 50 表示 50%，早报错好过页面停在 5000%
            raise SpecError(
                "progress 必须在 0~1 之间",
                detail={"progress": self.progress},
                code="STATUS_UPDATE",
            )

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "state": self.state.value,
            "message": self.message,
            "timestamp": _iso(self.at) or "",
            "seq": self.seq,
        }
        if self.progress is not None:
            out["progress"] = float(self.progress)
        return out

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "StatusUpdate":
        if not isinstance(d, dict):
            raise SpecError("StatusUpdate 必须是对象", code=TASK_ROW)
        return cls(
            state=coerce_a2a_state(d.get("state")),
            message=str(d.get("message", "") or ""),
            at=str(_iso(d.get("timestamp", d.get("at", ""))) or ""),
            progress=d.get("progress"),
            seq=int(d.get("seq", 0) or 0),
        )


@dataclass(frozen=True)
class Message:
    """A2A Message：用户提问与代理回复都走这一个结构。"""

    message_id: str
    role: str
    parts: Tuple[Part, ...]
    task_id: Optional[str] = None
    context_id: Optional[str] = None
    created_at: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.role not in VALID_ROLES:
            # 多出来的 role（如 system）会让对端做未知分支，宁可在这里拦
            raise SpecError(
                "role 必须是 user 或 agent",
                detail={"role": self.role},
                code="MESSAGE",
            )

    @classmethod
    def of_text(
        cls,
        role: str,
        text: str,
        task_id: Optional[str] = None,
        context_id: Optional[str] = None,
        message_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> "Message":
        """最常见场景：一句话消息。"""
        return cls(
            message_id=message_id or new_message_id(),
            role=role,
            parts=(Part.text_part(text),),
            task_id=task_id,
            context_id=context_id,
            created_at=now_iso(),
            metadata=dict(metadata or {}),
        )

    def text(self) -> str:
        """把所有文本片段拼起来（只取 text 成员，二进制与引用不参与）。"""
        return "\n".join(p.text for p in self.parts if p.text is not None)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "messageId": self.message_id,
            "role": self.role,
            "parts": [p.to_dict() for p in self.parts],
            "taskId": self.task_id,
            "contextId": self.context_id,
            "createdAt": _iso(self.created_at),
            "metadata": dict(self.metadata or {}),
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Message":
        if not isinstance(d, dict):
            raise SpecError("Message 必须是对象", code=TASK_ROW)
        raw_parts = d.get("parts") or []
        parts = tuple(
            item if isinstance(item, Part) else Part.from_dict(item) for item in raw_parts
        )
        return cls(
            message_id=str(d.get("messageId", d.get("message_id", "")) or new_message_id()),
            role=str(d.get("role", "user")),
            parts=parts,
            task_id=d.get("taskId", d.get("task_id")),
            context_id=d.get("contextId", d.get("context_id")),
            created_at=str(_iso(d.get("createdAt", d.get("created_at", ""))) or ""),
            metadata=dict(d.get("metadata") or {}),
        )


def _as_mapping(row: Any) -> Dict[str, Any]:
    """把 sqlite3.Row / dict / 其它映射统一成 dict。

    sqlite3.Row 支持 keys() 与下标，但没有 `.get()`，所以不能直接把 Row 当 dict 用。
    """
    if row is None:
        raise SpecError("row 不能为 None", code=TASK_ROW)
    if isinstance(row, dict):
        return dict(row)
    keys = getattr(row, "keys", None)
    if callable(keys):
        return {k: row[k] for k in keys()}
    try:
        return dict(row)
    except (TypeError, ValueError):
        raise SpecError("无法把行对象转换为映射", detail={"type": type(row).__name__}, code=TASK_ROW)


_JSON_COLUMNS = {
    "input": "input_json",
    "output": "output_json",
    "pending_input": "pending_input_json",
    "error": "error_json",
    "artifacts": "artifacts_json",
    "metadata": "metadata_json",
}


def _col(m: Dict[str, Any], name: str) -> Any:
    """按「逻辑名 → 列名」取列，两种写法都认。

    存储层的列名统一带 ``_json`` 后缀（``input_json``），而 TaskView 的字段名
    是逻辑名（``input``）。只认一种写法会静默丢字段：``m.get("input")`` 在
    sqlite3.Row 转出来的 dict 里恒为 None，任务带着空输入进入 handler，最后
    表现为「handler 说缺少参数」，而数据其实好好躺在库里。这类错误最难查，
    因为它不报错、只是少了点东西。所以这里显式做双向兜底。
    """
    if name in m:
        return m[name]
    alt = _JSON_COLUMNS.get(name)
    if alt is not None:
        return m.get(alt)
    return None


def _json_value(raw: Any, default: Any) -> Any:
    """解析 JSON 列：None / 空串 / "null" 都回落到默认值。

    踩坑点：SQLite 的 TEXT 列读出来是空串而不是 NULL 的情况很常见（写入端用过 ""），
    不兜底就会在 json.loads("") 上炸掉整个任务读取路径。
    """
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    text = str(raw).strip()
    if not text or text == "null":
        return default
    try:
        return json.loads(text)
    except ValueError:
        raise SpecError(
            "JSON 列内容损坏",
            detail={"value": text[:120]},
            code=TASK_ROW,
        )


def _json_dict(raw: Any) -> Dict[str, Any]:
    value = _json_value(raw, {})
    return dict(value) if isinstance(value, dict) else {}


def _int_value(raw: Any, default: int = 0) -> int:
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default


@dataclass
class TaskView:
    """任务的完整视图：状态机的当前快照 + 恢复所需的全部上下文。

    字段分三组：
    1. 身份与状态：task_id / context_id / state / result_type / kind
    2. 业务载荷：input / output / artifacts / pending_input / error
    3. 编排元数据：租约、重试计数、requestState、父子关系、追踪 id
    """

    task_id: str = ""
    context_id: str = ""
    state: A2aTaskState = A2aTaskState.TASK_STATE_SUBMITTED
    result_type: str = "task"
    kind: str = ""
    input: Dict[str, Any] = field(default_factory=dict)
    output: Optional[Dict[str, Any]] = None
    artifacts: List[Artifact] = field(default_factory=list)
    # input_required 时挂起的问题：{"message": ..., "requested_schema": ...}
    pending_input: Optional[Dict[str, Any]] = None
    # 不透明状态：客户端原样回传，服务端据此做确定性重放
    request_state: Optional[str] = None
    request_state_hash: str = ""
    attempts: int = 0
    max_attempts: int = 3
    lease_owner: Optional[str] = None
    lease_expires_at: Optional[str] = None
    created_at: str = ""
    updated_at: str = ""
    deadline_at: Optional[str] = None
    trace_id: str = ""
    idem_key: Optional[str] = None
    parent_task_id: Optional[str] = None
    error: Optional[Dict[str, Any]] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    # ---------- 便捷判断 ----------

    def is_terminal(self) -> bool:
        return is_terminal(self.state)

    def is_paused(self) -> bool:
        return is_paused(self.state)

    def is_terminal_result(self) -> bool:
        return self.result_type in TERMINAL_RESULT_TYPES

    def state_value(self) -> str:
        return _state_value(self.state)

    # ---------- 序列化 ----------

    def to_dict(self) -> Dict[str, Any]:
        """全量序列化（时间统一成 ISO 字符串，枚举统一成线上字符串）。"""
        return {
            "taskId": self.task_id,
            "contextId": self.context_id,
            "state": _state_value(self.state),
            "resultType": self.result_type,
            "kind": self.kind,
            "input": dict(self.input or {}),
            "output": self.output,
            "artifacts": [
                a.to_dict() if isinstance(a, Artifact) else dict(a) for a in (self.artifacts or [])
            ],
            "pendingInput": self.pending_input,
            "requestState": self.request_state,
            "requestStateHash": self.request_state_hash,
            "attempts": self.attempts,
            "maxAttempts": self.max_attempts,
            "leaseOwner": self.lease_owner,
            "leaseExpiresAt": _iso(self.lease_expires_at),
            "createdAt": _iso(self.created_at),
            "updatedAt": _iso(self.updated_at),
            "deadlineAt": _iso(self.deadline_at),
            "traceId": self.trace_id,
            "idemKey": self.idem_key,
            "parentTaskId": self.parent_task_id,
            "error": self.error,
            "metadata": dict(self.metadata or {}),
        }

    @classmethod
    def from_row(cls, row: Any) -> "TaskView":
        """从数据库行构造视图。

        这里集中处理两类坑：JSON 列的解析（None / 空串 / 已解析对象三种形态）
        和 state 列的字符串化（老行可能带 UNSPECIFIED 或已废弃的状态名）。
        """
        m = _as_mapping(row)

        state_raw = m.get("state")
        if state_raw is None:
            raise SpecError("行数据缺少 state 列", detail={"columns": sorted(m.keys())}, code=TASK_ROW)
        state = coerce_a2a_state(state_raw)
        if state is A2aTaskState.TASK_STATE_UNSPECIFIED:
            raise SpecError(
                "行里的 state 是 UNSPECIFIED，说明写入端跳过了状态校验",
                detail={"task_id": m.get("task_id")},
                code=TASK_ROW,
            )

        raw_artifacts = _json_value(_col(m, "artifacts"), [])
        artifacts: List[Artifact] = []
        if isinstance(raw_artifacts, list):
            for item in raw_artifacts:
                artifacts.append(item if isinstance(item, Artifact) else Artifact.from_dict(item))

        output_raw = _json_value(_col(m, "output"), None)
        pending_raw = _json_value(_col(m, "pending_input"), None)
        error_raw = _json_value(_col(m, "error"), None)

        return cls(
            task_id=str(m.get("task_id") or ""),
            context_id=str(m.get("context_id") or ""),
            state=state,
            result_type=str(m.get("result_type") or "task"),
            kind=str(m.get("kind") or ""),
            input=_json_dict(_col(m, "input")),
            output=output_raw if isinstance(output_raw, dict) else None,
            artifacts=artifacts,
            pending_input=pending_raw if isinstance(pending_raw, dict) else None,
            request_state=m.get("request_state"),
            request_state_hash=str(m.get("request_state_hash") or ""),
            attempts=_int_value(m.get("attempts"), 0),
            max_attempts=_int_value(m.get("max_attempts"), 3),
            lease_owner=m.get("lease_owner"),
            lease_expires_at=m.get("lease_expires_at"),
            created_at=str(m.get("created_at") or ""),
            updated_at=str(m.get("updated_at") or ""),
            deadline_at=m.get("deadline_at"),
            trace_id=str(m.get("trace_id") or ""),
            idem_key=m.get("idem_key"),
            parent_task_id=m.get("parent_task_id"),
            error=error_raw if isinstance(error_raw, dict) else None,
            metadata=_json_dict(_col(m, "metadata")),
        )


__all__ = [
    "Artifact",
    "StatusUpdate",
    "Message",
    "TaskView",
    "TERMINAL_RESULT_TYPES",
    "VALID_ROLES",
    "TASK_ROW",
    "now_iso",
    "parse_iso",
]
