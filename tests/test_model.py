# -*- coding: utf-8 -*-
"""数据模型与信封测试。

TaskView / Artifact / Message 是跨层流动的数据，它们的序列化一旦出错，
症状会非常分散：日志里字段名变了、产物丢失、客户端收到 null。
所以单独测一遍。
"""

from __future__ import annotations

import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tasklane.contract import (  # noqa: E402
    A2aTaskState,
    Artifact,
    Message,
    Part,
    SpecError,
    TaskView,
    complete_result,
    input_required_result,
    now_iso,
    task_result,
)
from tests.helpers import assert_raises_code, make_task  # noqa: E402

S = A2aTaskState


class TaskViewTests(unittest.TestCase):
    def test_defaults_are_sane(self) -> None:
        t = make_task()
        self.assertEqual(t.state, S.TASK_STATE_SUBMITTED)
        self.assertEqual(t.attempts, 0)
        self.assertEqual(t.artifacts, [])
        self.assertEqual(t.input, {"value": 1})

    def test_is_terminal(self) -> None:
        self.assertFalse(make_task().is_terminal())
        self.assertTrue(make_task(state=S.TASK_STATE_COMPLETED).is_terminal())
        self.assertTrue(make_task(state=S.TASK_STATE_FAILED).is_terminal())

    def test_is_paused(self) -> None:
        self.assertTrue(make_task(
            state=S.TASK_STATE_INPUT_REQUIRED).is_paused())
        self.assertFalse(make_task().is_paused())

    def test_from_row_accepts_dict(self) -> None:
        t = make_task()
        row = {
            "task_id": t.task_id, "context_id": t.context_id,
            "kind": t.kind, "state": t.state.value,
            "result_type": "task", "input_json": '{"a": 1}',
            "output_json": None, "pending_input_json": None,
            "request_state": None, "request_state_hash": "",
            "attempts": 0, "max_attempts": 3, "error_json": None,
            "lease_owner": None, "lease_expires_at": None,
            "deadline_at": None, "created_at": t.created_at,
            "updated_at": t.updated_at, "trace_id": "x",
            "idem_key": None, "parent_task_id": None,
            "artifacts_json": "[]", "metadata_json": "{}",
        }
        back = TaskView.from_row(row)
        self.assertEqual(back.task_id, t.task_id)
        self.assertEqual(back.input, {"a": 1})
        self.assertEqual(back.artifacts, [])

    def test_from_row_rejects_unspecified(self) -> None:
        """行里出现 UNSPECIFIED 说明写入端跳过了校验，必须在读取时就炸。"""
        with assert_raises_code(SpecError, "TASK_ROW"):
            TaskView.from_row({"task_id": "x",
                               "state": "TASK_STATE_UNSPECIFIED"})

    def test_from_row_handles_empty_json_string(self) -> None:
        """空串（而非 NULL）是历史数据的常见形态，不能让它把整行读崩。"""
        row = {
            "task_id": "x", "context_id": "c", "kind": "k",
            "state": "TASK_STATE_WORKING", "result_type": "task",
            "input_json": "", "output_json": "", "pending_input_json": "",
            "error_json": "", "artifacts_json": "", "metadata_json": "",
            "attemps_dummy": None, "request_state": None,
            "request_state_hash": "", "attempts": 0, "max_attempts": 3,
            "created_at": now_iso(), "updated_at": now_iso(),
            "trace_id": "", "idem_key": None, "parent_task_id": None,
            "lease_owner": None, "lease_expires_at": None,
            "deadline_at": None,
        }
        back = TaskView.from_row(row)
        self.assertEqual(back.input, {})
        self.assertIsNone(back.output)

    def test_to_dict_round_trip(self) -> None:
        t = make_task(artifacts=[
            Artifact(artifact_id="a1", name="x.json",
                     parts=(Part.json_part({"k": 1}),))])
        d = t.to_dict()
        self.assertEqual(d["taskId"], t.task_id)
        self.assertEqual(len(d["artifacts"]), 1)


class ArtifactTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        a = Artifact(artifact_id="a1", name="r.json",
                     parts=(Part.json_part({"x": 1}),), mime="application/json")
        d = a.to_dict()
        back = Artifact.from_dict(d)
        self.assertEqual(back.name, "r.json")
        self.assertEqual(back.parts[0].data, {"x": 1})

    def test_snake_case_tolerated(self) -> None:
        """from_dict 同时接受 camelCase 与 snake_case。

        外部（A2A / 老数据）给的是 camelCase，库里我们自己写的是 to_dict
        的 camelCase，但手工构造的测试数据可能是 snake_case。
        两边都认，省掉一层适配。
        """
        back = Artifact.from_dict({
            "artifact_id": "a2", "name": "s.json",
            "parts": [{"text": "hi"}],
        })
        self.assertEqual(back.artifact_id, "a2")
        self.assertEqual(back.parts[0].text, "hi")

    def test_is_empty(self) -> None:
        self.assertTrue(Artifact(artifact_id="a", name="n", parts=()).is_empty())
        self.assertFalse(Artifact(
            artifact_id="a", name="n", parts=(Part.text_part("x"),)).is_empty())


class MessageTests(unittest.TestCase):
    def test_of_text(self) -> None:
        m = Message.of_text("user", "你好")
        self.assertEqual(m.role, "user")
        self.assertEqual(m.parts[0].text, "你好")

    def test_round_trip(self) -> None:
        m = Message.of_text("agent", "done", task_id="t1", context_id="c1")
        back = Message.from_dict(m.to_dict())
        self.assertEqual(back.task_id, "t1")
        self.assertEqual(back.parts[0].text, "done")


class EnvelopeTests(unittest.TestCase):
    def test_complete_result(self) -> None:
        t = make_task(state=S.TASK_STATE_COMPLETED, output={"ok": True})
        r = complete_result(t)
        self.assertEqual(r["resultType"], "complete")
        self.assertEqual(r["taskId"], t.task_id)

    def test_task_result(self) -> None:
        t = make_task(state=S.TASK_STATE_WORKING)
        r = task_result(t)
        self.assertEqual(r["resultType"], "task")
        self.assertIn("status", r)

    def test_input_required_result_has_request_state(self) -> None:
        """input_required 信封必须带 requestState，否则客户端无法恢复。

        这是最容易漏的字段：客户端拿到 inputRequests 却没法带着
        现场回去，只能从头重新提交。
        """
        t = make_task(state=S.TASK_STATE_INPUT_REQUIRED,
                      pending_input={"message": "请填地址"},
                      request_state="sealed.token.sig")
        r = input_required_result(t)
        self.assertEqual(r["resultType"], "input_required")
        self.assertIn("requestState", r)
        self.assertEqual(r["requestState"], "sealed.token.sig")


if __name__ == "__main__":
    unittest.main(verbosity=2)
