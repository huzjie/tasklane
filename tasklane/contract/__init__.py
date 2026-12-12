"""tasklane 契约层（contract）。

这一层是**纯数据 + 纯计算**：没有 IO、没有 sqlite、没有网络、没有线程。
它存在的唯一理由是让「什么算合法」只有一处定义，engine / gateway / store / CLI
都从这里取类型和校验函数，而不是各自复制一份 if-else 判断。

包含七块：
- `errors`   分层异常，按「谁能修」而不是按「哪里出错」分类；
- `state`    两套协议的状态机（MCP 5 档 / A2A 9 档）与双向投影；
- `part`     A2A v1.0 Part：text/raw/url/data 四选一（v0.3 的 kind 判别符已废弃）；
- `task`     Artifact / StatusUpdate / Message / TaskView，以及 ISO8601 时间工具；
- `envelope` 结果信封（resultType）、能力握手、requestState 的 HMAC 密封；
- `budget`   预算阈值、内联 vs 引用判定、Part 分片；
- `ids`      长度受控的 id 生成与幂等键规范化。

约束：纯标准库、Python 3.8+ 语法（不使用 `X | Y`、`match`、内置泛型下标）。
"""

from __future__ import annotations

from .budget import (
    DEFAULT_INLINE_LIMIT,
    Budget,
    PartChunk,
    check_deadline,
    estimate_parts_bytes,
    should_inline_artifact,
    split_parts,
)
from .envelope import (
    CAPABILITY_ALIASES,
    CAP_ELICITATION,
    CAP_ROOTS,
    CAP_SAMPLING,
    CAP_TASKS,
    REQUEST_STATE,
    REQUEST_STATE_TTL,
    RESULT_TYPE_COMPLETE,
    RESULT_TYPE_INPUT_REQUIRED,
    RESULT_TYPE_TASK,
    complete_result,
    failure_result,
    input_required_result,
    negotiate,
    normalize_capability,
    open_request_state,
    seal_request_state,
    stamp_result_type,
    task_result,
)
from .errors import (
    BudgetExceeded,
    CapabilityMissing,
    Conflict,
    LeaseLost,
    NotFound,
    SpecError,
    StoreError,
    TasklaneError,
)
from .ids import (
    id_pattern_ok,
    new_artifact_id,
    new_context_id,
    new_message_id,
    new_task_id,
    new_trace_id,
    normalize_idem_key,
    short_id,
)
from .part import (
    CONTENT_MEMBERS,
    LEGACY_DISCRIMINATOR,
    PART_CONTRACT,
    Part,
    b64_decode,
    b64_encode,
    part_size_bytes,
    part_text,
    validate_part,
)
from .state import (
    A2A_TO_MCP,
    ILLEGAL_TRANSITION,
    INITIAL_STATES,
    LEGAL_TRANSITIONS,
    MCP_TO_A2A,
    PAUSED_STATES,
    STATE_UNKNOWN,
    TERMINAL_STATES,
    A2aTaskState,
    McpTaskStatus,
    a2a_to_mcp,
    assert_legal_transition,
    coerce_a2a_state,
    coerce_mcp_status,
    is_paused,
    is_terminal,
    mcp_to_a2a,
)
from .task import (
    TASK_ROW,
    TERMINAL_RESULT_TYPES,
    VALID_ROLES,
    Artifact,
    Message,
    StatusUpdate,
    TaskView,
    now_iso,
    parse_iso,
)

__all__ = [
    # errors
    "TasklaneError",
    "SpecError",
    "NotFound",
    "Conflict",
    "CapabilityMissing",
    "StoreError",
    "LeaseLost",
    "BudgetExceeded",
    # state
    "McpTaskStatus",
    "A2aTaskState",
    "TERMINAL_STATES",
    "PAUSED_STATES",
    "INITIAL_STATES",
    "LEGAL_TRANSITIONS",
    "MCP_TO_A2A",
    "A2A_TO_MCP",
    "ILLEGAL_TRANSITION",
    "STATE_UNKNOWN",
    "assert_legal_transition",
    "mcp_to_a2a",
    "a2a_to_mcp",
    "is_terminal",
    "is_paused",
    "coerce_a2a_state",
    "coerce_mcp_status",
    # part
    "Part",
    "CONTENT_MEMBERS",
    "LEGACY_DISCRIMINATOR",
    "PART_CONTRACT",
    "validate_part",
    "part_size_bytes",
    "part_text",
    "b64_encode",
    "b64_decode",
    # task
    "Artifact",
    "StatusUpdate",
    "Message",
    "TaskView",
    "TERMINAL_RESULT_TYPES",
    "VALID_ROLES",
    "TASK_ROW",
    "now_iso",
    "parse_iso",
    # envelope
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
    # budget
    "Budget",
    "PartChunk",
    "DEFAULT_INLINE_LIMIT",
    "check_deadline",
    "estimate_parts_bytes",
    "should_inline_artifact",
    "split_parts",
    # ids
    "new_task_id",
    "new_context_id",
    "new_artifact_id",
    "new_message_id",
    "new_trace_id",
    "short_id",
    "normalize_idem_key",
    "id_pattern_ok",
]
