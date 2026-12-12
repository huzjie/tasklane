"""两套协议的状态机，以及它们之间的映射。

为什么要有两套枚举而不是只用一套：
- MCP Tasks 只有 5 档（working / input_required / completed / failed / cancelled），
  把「等人」压成一档；
- A2A v1.0 有 9 档，且区分 submitted（已入队未开始）、input_required（缺用户输入）、
  auth_required（缺授权）、rejected（服务端拒绝）、canceled（注意单 L 拼写）。

内部一律以 A2A 全状态为真值（信息更多，MCP 侧靠投影降维），
对外按调用方协议做映射。映射表写成模块级 dict，方便一眼审阅、也方便单测遍历。
"""

from __future__ import annotations

import enum
from typing import Dict, FrozenSet, Optional, Union

from .errors import SpecError

ILLEGAL_TRANSITION = "ILLEGAL_TRANSITION"
STATE_UNKNOWN = "STATE_UNKNOWN"


class McpTaskStatus(enum.Enum):
    """MCP `io.modelcontextprotocol/tasks` 扩展的 task status（全小写）。"""

    WORKING = "working"
    INPUT_REQUIRED = "input_required"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    def __str__(self) -> str:
        return self.value


class A2aTaskState(enum.Enum):
    """A2A v1.0 TaskState（proto3 枚举，SCREAMING_SNAKE_CASE，值即线上字符串）。"""

    TASK_STATE_SUBMITTED = "TASK_STATE_SUBMITTED"
    TASK_STATE_WORKING = "TASK_STATE_WORKING"
    TASK_STATE_INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
    TASK_STATE_AUTH_REQUIRED = "TASK_STATE_AUTH_REQUIRED"
    TASK_STATE_COMPLETED = "TASK_STATE_COMPLETED"
    TASK_STATE_FAILED = "TASK_STATE_FAILED"
    TASK_STATE_CANCELED = "TASK_STATE_CANCELED"  # A2A 是单 L，别写成 CANCELLED
    TASK_STATE_REJECTED = "TASK_STATE_REJECTED"
    # 零值占位符：proto3 必须有 0 值，但它表示「未设置」，绝不能落进运行时快照
    TASK_STATE_UNSPECIFIED = "TASK_STATE_UNSPECIFIED"

    def __str__(self) -> str:
        return self.value


# A2A 的 4 个终态：到达后任务不再推进，只能幂等重放自环
TERMINAL_STATES: FrozenSet[A2aTaskState] = frozenset(
    {
        A2aTaskState.TASK_STATE_COMPLETED,
        A2aTaskState.TASK_STATE_FAILED,
        A2aTaskState.TASK_STATE_CANCELED,
        A2aTaskState.TASK_STATE_REJECTED,
    }
)

# 暂停态：任务在等外部输入（人 / 授权），worker 应当释放租约而不是空转
PAUSED_STATES: FrozenSet[A2aTaskState] = frozenset(
    {
        A2aTaskState.TASK_STATE_INPUT_REQUIRED,
        A2aTaskState.TASK_STATE_AUTH_REQUIRED,
    }
)

# 允许作为「任务刚被创建」的初始状态。A2A 语义从 submitted 起步；
# 但 MCP 没有 submitted 这一档，创建即 working，所以两者都放行。
INITIAL_STATES: FrozenSet[A2aTaskState] = frozenset(
    {A2aTaskState.TASK_STATE_SUBMITTED, A2aTaskState.TASK_STATE_WORKING}
)

# 完整迁移表。终态刻意只给自环：terminal regression（failed -> working 之类）是
# 恢复逻辑里最隐蔽的 bug 来源——一旦允许回退，历史产物与状态就会出现不一致的窗口。
LEGAL_TRANSITIONS: Dict[A2aTaskState, FrozenSet[A2aTaskState]] = {
    A2aTaskState.TASK_STATE_SUBMITTED: frozenset(
        {
            A2aTaskState.TASK_STATE_WORKING,
            A2aTaskState.TASK_STATE_REJECTED,
            A2aTaskState.TASK_STATE_CANCELED,
        }
    ),
    A2aTaskState.TASK_STATE_WORKING: frozenset(
        {
            A2aTaskState.TASK_STATE_WORKING,  # 心跳 / 进度回报，允许自环
            A2aTaskState.TASK_STATE_INPUT_REQUIRED,
            A2aTaskState.TASK_STATE_AUTH_REQUIRED,
            A2aTaskState.TASK_STATE_COMPLETED,
            A2aTaskState.TASK_STATE_FAILED,
            A2aTaskState.TASK_STATE_CANCELED,
        }
    ),
    # 暂停态只能被「恢复」回 working，或直接被失败 / 取消收尾。
    # 不允许 input_required -> auth_required：那意味着挂起原因被偷换，客户端可能永远等错东西。
    A2aTaskState.TASK_STATE_INPUT_REQUIRED: frozenset(
        {
            A2aTaskState.TASK_STATE_WORKING,
            A2aTaskState.TASK_STATE_FAILED,
            A2aTaskState.TASK_STATE_CANCELED,
        }
    ),
    A2aTaskState.TASK_STATE_AUTH_REQUIRED: frozenset(
        {
            A2aTaskState.TASK_STATE_WORKING,
            A2aTaskState.TASK_STATE_FAILED,
            A2aTaskState.TASK_STATE_CANCELED,
        }
    ),
    A2aTaskState.TASK_STATE_COMPLETED: frozenset({A2aTaskState.TASK_STATE_COMPLETED}),
    A2aTaskState.TASK_STATE_FAILED: frozenset({A2aTaskState.TASK_STATE_FAILED}),
    A2aTaskState.TASK_STATE_CANCELED: frozenset({A2aTaskState.TASK_STATE_CANCELED}),
    A2aTaskState.TASK_STATE_REJECTED: frozenset({A2aTaskState.TASK_STATE_REJECTED}),
    # TASK_STATE_UNSPECIFIED 故意不建键：它永远不是合法的上一态或下一态
}


# MCP -> A2A：MCP 只有一档暂停，无法区分「等人」与「等授权」，默认投影成 input_required
MCP_TO_A2A: Dict[McpTaskStatus, A2aTaskState] = {
    McpTaskStatus.WORKING: A2aTaskState.TASK_STATE_WORKING,
    McpTaskStatus.INPUT_REQUIRED: A2aTaskState.TASK_STATE_INPUT_REQUIRED,
    McpTaskStatus.COMPLETED: A2aTaskState.TASK_STATE_COMPLETED,
    McpTaskStatus.FAILED: A2aTaskState.TASK_STATE_FAILED,
    McpTaskStatus.CANCELLED: A2aTaskState.TASK_STATE_CANCELED,
}

# A2A -> MCP：降维时信息有损，方向是确定的（多个 A2A 态可投影成同一个 MCP 态）
A2A_TO_MCP: Dict[A2aTaskState, McpTaskStatus] = {
    # MCP 没有 submitted，入队态对外就算 working——否则 MCP 客户端看到未知状态会直接报错
    A2aTaskState.TASK_STATE_SUBMITTED: McpTaskStatus.WORKING,
    A2aTaskState.TASK_STATE_WORKING: McpTaskStatus.WORKING,
    # auth_required 也投影成 input_required：MCP 只有一档暂停，客户端照样要「等人介入」
    A2aTaskState.TASK_STATE_AUTH_REQUIRED: McpTaskStatus.INPUT_REQUIRED,
    A2aTaskState.TASK_STATE_INPUT_REQUIRED: McpTaskStatus.INPUT_REQUIRED,
    A2aTaskState.TASK_STATE_COMPLETED: McpTaskStatus.COMPLETED,
    A2aTaskState.TASK_STATE_FAILED: McpTaskStatus.FAILED,
    A2aTaskState.TASK_STATE_CANCELED: McpTaskStatus.CANCELLED,
    # 服务端拒绝在 MCP 语义里就是失败
    A2aTaskState.TASK_STATE_REJECTED: McpTaskStatus.FAILED,
}

StateLike = Union[A2aTaskState, str]
McpStatusLike = Union[McpTaskStatus, str]


def coerce_a2a_state(value: StateLike) -> A2aTaskState:
    """把字符串或枚举归一成 A2aTaskState，未知值抛 SpecError。

    踩坑点：SQLite 里存的是字符串，跨版本升级可能读到已废弃的状态名；
    这里必须显式报错而不是猜一个默认值——静默降级会让任务卡在奇怪的态上。
    """
    if isinstance(value, A2aTaskState):
        return value
    try:
        return A2aTaskState(value)
    except (ValueError, KeyError):
        raise SpecError(
            "未知的 A2A 任务状态：{0!r}".format(value),
            detail={"state": value},
            code=STATE_UNKNOWN,
        )


def coerce_mcp_status(value: McpStatusLike) -> McpTaskStatus:
    """把字符串或枚举归一成 McpTaskStatus。"""
    if isinstance(value, McpTaskStatus):
        return value
    try:
        return McpTaskStatus(value)
    except (ValueError, KeyError):
        raise SpecError(
            "未知的 MCP 任务状态：{0!r}".format(value),
            detail={"status": value},
            code=STATE_UNKNOWN,
        )


def is_terminal(state: StateLike) -> bool:
    """是否为终态（UNSPECIFIED 不算终态，它压根不该出现）。"""
    return coerce_a2a_state(state) in TERMINAL_STATES


def is_paused(state: StateLike) -> bool:
    """是否处于「等外部输入」的挂起态。"""
    return coerce_a2a_state(state) in PAUSED_STATES


def assert_legal_transition(
    prev: Optional[A2aTaskState], nxt: A2aTaskState
) -> None:
    """校验一次状态迁移，非法则抛 `SpecError(code=ILLEGAL_TRANSITION)`。

    `prev=None` 表示首次落库（不是迁移，是初始化），只允许落到初始态。
    """
    nxt_state = coerce_a2a_state(nxt)
    if nxt_state is A2aTaskState.TASK_STATE_UNSPECIFIED:
        # 零值占位符一旦落库，下游所有「按状态分派」都会走进兜底分支
        raise SpecError(
            "TASK_STATE_UNSPECIFIED 禁止写入运行时状态",
            detail={"next": nxt_state.value},
            code=ILLEGAL_TRANSITION,
        )

    if prev is None:
        if nxt_state in INITIAL_STATES:
            return
        raise SpecError(
            "新任务只能以 submitted 或 working 起步，得到 {0}".format(nxt_state.value),
            detail={"next": nxt_state.value},
            code=ILLEGAL_TRANSITION,
        )

    prev_state = coerce_a2a_state(prev)
    if prev_state is A2aTaskState.TASK_STATE_UNSPECIFIED:
        raise SpecError(
            "上一状态是 UNSPECIFIED，无法判断迁移是否合法",
            detail={"prev": prev_state.value, "next": nxt_state.value},
            code=ILLEGAL_TRANSITION,
        )

    allowed = LEGAL_TRANSITIONS.get(prev_state, frozenset())
    if nxt_state in allowed:
        return

    # 单独给终态回退一句人话：这是最容易被误写成「重试」的地方
    if prev_state in TERMINAL_STATES:
        raise SpecError(
            "终态不可回退：{0} -> {1}".format(prev_state.value, nxt_state.value),
            detail={
                "prev": prev_state.value,
                "next": nxt_state.value,
                "reason": "terminal_regression",
            },
            code=ILLEGAL_TRANSITION,
        )

    raise SpecError(
        "非法状态迁移：{0} -> {1}".format(prev_state.value, nxt_state.value),
        detail={"prev": prev_state.value, "next": nxt_state.value},
        code=ILLEGAL_TRANSITION,
    )


def mcp_to_a2a(status: McpStatusLike) -> A2aTaskState:
    """MCP status -> A2A state（升维：信息不足处取保守值）。"""
    return MCP_TO_A2A[coerce_mcp_status(status)]


def a2a_to_mcp(state: StateLike) -> McpTaskStatus:
    """A2A state -> MCP status（降维）。

    `input_required` 一律映射成 MCP 的 input_required 而不猜 auth_required：
    猜错会让客户端弹错表单，比少一档信息严重得多。
    """
    st = coerce_a2a_state(state)
    if st is A2aTaskState.TASK_STATE_UNSPECIFIED:
        raise SpecError(
            "UNSPECIFIED 无法映射到 MCP 状态",
            detail={"state": st.value},
            code=STATE_UNKNOWN,
        )
    return A2A_TO_MCP[st]


__all__ = [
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
]
