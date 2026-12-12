# -*- coding: utf-8 -*-
"""状态机测试。

这组用例的**核心价值**在于钉住三条不可让步的规则：
  1. 终态不可回退（terminal regression）
  2. UNSPECIFIED 不能出现在运行时快照
  3. MCP 与 A2A 的状态映射是**单向降维**，反向不能瞎猜

这三条一旦破，整个确定性重放的语义基础就没了：任务可以在完成之后被
重新打开，客户端拿到的终态会来回翻转，重试与幂等全部失效。
"""

from __future__ import annotations

import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tasklane.contract import SpecError  # noqa: E402
from tasklane.contract.state import (  # noqa: E402
    A2aTaskState,
    LEGAL_TRANSITIONS,
    McpTaskStatus,
    TERMINAL_STATES,
    a2a_to_mcp,
    assert_legal_transition,
    is_paused,
    is_terminal,
    mcp_to_a2a,
)
from tests.helpers import assert_raises_code  # noqa: E402

S = A2aTaskState


class TerminalStateTests(unittest.TestCase):
    def test_four_terminal_states(self) -> None:
        # A2A v1.0 的终态恰好四个。多一个少一个都会让客户端判终逻辑出错。
        self.assertEqual(len(TERMINAL_STATES), 4)
        for st in (S.TASK_STATE_COMPLETED, S.TASK_STATE_FAILED,
                   S.TASK_STATE_CANCELED, S.TASK_STATE_REJECTED):
            self.assertTrue(is_terminal(st), st)

    def test_working_is_not_terminal(self) -> None:
        self.assertFalse(is_terminal(S.TASK_STATE_WORKING))
        self.assertFalse(is_terminal(S.TASK_STATE_INPUT_REQUIRED))

    def test_terminal_self_loop_allowed(self) -> None:
        # 幂等重放：同一个终态再来一次是允许的，否则客户端断线重连后
        # 拿同一个 taskId 再问一次会被判非法。
        for st in TERMINAL_STATES:
            assert_legal_transition(st, st)

    def test_terminal_regression_rejected(self) -> None:
        # 最要紧的一条：completed 之后不许回到 working。
        with assert_raises_code(SpecError, "ILLEGAL_TRANSITION"):
            assert_legal_transition(S.TASK_STATE_COMPLETED,
                                    S.TASK_STATE_WORKING)
        with assert_raises_code(SpecError, "ILLEGAL_TRANSITION"):
            assert_legal_transition(S.TASK_STATE_FAILED,
                                    S.TASK_STATE_INPUT_REQUIRED)
        with assert_raises_code(SpecError, "ILLEGAL_TRANSITION"):
            assert_legal_transition(S.TASK_STATE_CANCELED,
                                    S.TASK_STATE_COMPLETED)

    def test_terminal_to_other_terminal_rejected(self) -> None:
        # failed -> canceled 看起来「都是坏的」，但也不行：语义不同，
        # 客户端看到 canceled 会去核对副作用回滚，failed 不会。
        with assert_raises_code(SpecError, "ILLEGAL_TRANSITION"):
            assert_legal_transition(S.TASK_STATE_FAILED,
                                    S.TASK_STATE_CANCELED)


class UnspecifiedTests(unittest.TestCase):
    def test_unspecified_always_rejected(self) -> None:
        # proto3 零值占位符只能出现在 schema 里，不能出现在运行时。
        with assert_raises_code(SpecError, "ILLEGAL_TRANSITION"):
            assert_legal_transition(None, S.TASK_STATE_UNSPECIFIED)
        with assert_raises_code(SpecError, "ILLEGAL_TRANSITION"):
            assert_legal_transition(S.TASK_STATE_WORKING,
                                    S.TASK_STATE_UNSPECIFIED)

    def test_unspecified_not_in_transition_table(self) -> None:
        self.assertNotIn(S.TASK_STATE_UNSPECIFIED, LEGAL_TRANSITIONS)


class LegalPathTests(unittest.TestCase):
    def test_happy_path(self) -> None:
        assert_legal_transition(None, S.TASK_STATE_SUBMITTED)
        assert_legal_transition(S.TASK_STATE_SUBMITTED, S.TASK_STATE_WORKING)
        assert_legal_transition(S.TASK_STATE_WORKING, S.TASK_STATE_COMPLETED)

    def test_pause_and_resume(self) -> None:
        # 暂停是可恢复态，不是失败。这条路径必须一路通。
        assert_legal_transition(S.TASK_STATE_WORKING,
                                S.TASK_STATE_INPUT_REQUIRED)
        assert_legal_transition(S.TASK_STATE_INPUT_REQUIRED,
                                S.TASK_STATE_WORKING)
        assert_legal_transition(S.TASK_STATE_WORKING,
                                S.TASK_STATE_AUTH_REQUIRED)
        assert_legal_transition(S.TASK_STATE_AUTH_REQUIRED,
                                S.TASK_STATE_WORKING)

    def test_reject_only_from_submitted(self) -> None:
        # rejected 表达「还没开始就拒了」。跑起来之后再拒应该走 failed。
        assert_legal_transition(S.TASK_STATE_SUBMITTED,
                                S.TASK_STATE_REJECTED)
        with assert_raises_code(SpecError, "ILLEGAL_TRANSITION"):
            assert_legal_transition(S.TASK_STATE_WORKING,
                                    S.TASK_STATE_REJECTED)

    def test_all_legal_transitions_are_really_legal(self) -> None:
        # 反向自检：表里写的每一条都要真能走通，防止手写表时漏了某条。
        for prev, nexts in LEGAL_TRANSITIONS.items():
            for nxt in nexts:
                assert_legal_transition(prev, nxt)


class MappingTests(unittest.TestCase):
    def test_auth_required_degrades_to_input_required(self) -> None:
        # MCP 只有一档暂停，A2A 有两档。降维时 auth 必须并进 input_required，
        # 不能丢成 working —— 丢了客户端会以为还在跑，一直等到超时。
        self.assertEqual(a2a_to_mcp(S.TASK_STATE_AUTH_REQUIRED),
                         McpTaskStatus.INPUT_REQUIRED)
        self.assertEqual(a2a_to_mcp(S.TASK_STATE_INPUT_REQUIRED),
                         McpTaskStatus.INPUT_REQUIRED)

    def test_submitted_maps_to_working(self) -> None:
        self.assertEqual(a2a_to_mcp(S.TASK_STATE_SUBMITTED),
                         McpTaskStatus.WORKING)

    def test_rejected_maps_to_failed(self) -> None:
        self.assertEqual(a2a_to_mcp(S.TASK_STATE_REJECTED),
                         McpTaskStatus.FAILED)

    def test_reverse_does_not_guess_auth(self) -> None:
        # 反向映射不能猜：input_required 一律回到 INPUT_REQUIRED，
        # 不许猜成 AUTH_REQUIRED（会触发客户端去要 OAuth 授权）。
        self.assertEqual(mcp_to_a2a(McpTaskStatus.INPUT_REQUIRED),
                         S.TASK_STATE_INPUT_REQUIRED)

    def test_round_trip_for_lossless_states(self) -> None:
        # 只在 MCP 域内的状态应该能来回不丢。
        for st in (McpTaskStatus.WORKING, McpTaskStatus.COMPLETED,
                   McpTaskStatus.FAILED, McpTaskStatus.CANCELLED):
            a2a = mcp_to_a2a(st)
            self.assertEqual(a2a_to_mcp(a2a), st, st)

    def test_paused_helper(self) -> None:
        self.assertTrue(is_paused(S.TASK_STATE_INPUT_REQUIRED))
        self.assertTrue(is_paused(S.TASK_STATE_AUTH_REQUIRED))
        self.assertFalse(is_paused(S.TASK_STATE_WORKING))

    def test_state_values_are_screaming_snake(self) -> None:
        # 库里统一存 SCREAMING 值。混入小写会让 SQL 过滤条件全部失配。
        for st in A2aTaskState:
            self.assertEqual(st.value, st.name, st)


if __name__ == "__main__":
    unittest.main(verbosity=2)
