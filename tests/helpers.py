# -*- coding: utf-8 -*-
"""测试公用夹具。

这里刻意不引第三方测试库：项目承诺零依赖，测试也要能在裸 Python 上跑。
`unittest` 缺少 fixture 注入，所以用「工厂函数 + 上下文管理器」代替。

另外提供一个 `assert_raises_code` 断言：本项目大量错误靠 `code` 区分，
只断言异常类型会把「Rejected 与 Failed 混用」这类 bug 放过去。
"""

from __future__ import annotations

import contextlib
import os
import sys
import tempfile
from typing import Any, Dict, Iterator, List, Optional, Tuple

# 允许 `python tests/test_x.py` 直接跑（不进 discovery 也能用）
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tasklane.contract import (  # noqa: E402
    A2aTaskState,
    Budget,
    TaskView,
    new_task_id,
    now_iso,
)
from tasklane.store import open_store  # noqa: E402


@contextlib.contextmanager
def memory_store() -> Iterator[Any]:
    """内存库 + 五个 repo。退出时关闭连接。"""
    db, tasks, events, leases, artifacts, idem = open_store(":memory:")
    try:
        yield SimpleNamespace(
            db=db,
            tasks=tasks,
            events=events,
            leases=leases,
            artifacts=artifacts,
            idem=idem,
        )
    finally:
        with contextlib.suppress(Exception):
            db.close()


@contextlib.contextmanager
def file_store() -> Iterator[Any]:
    """临时文件库。用于需要重开连接、验证 WAL 的场景。"""
    tmp = tempfile.mkdtemp(prefix="tasklane-test-")
    path = os.path.join(tmp, "tasks.db")
    db, tasks, events, leases, artifacts, idem = open_store(path)
    try:
        yield SimpleNamespace(
            db=db,
            path=path,
            tasks=tasks,
            events=events,
            leases=leases,
            artifacts=artifacts,
            idem=idem,
        )
    finally:
        with contextlib.suppress(Exception):
            db.close()
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)


class SimpleNamespace:
    """比 types.SimpleNamespace 好一点：支持 repr 里带字段名，方便失败时排查。

    不用 types.SimpleNamespace 是因为它在 pytest 的断言 diff 里显示得很糟。
    """

    def __init__(self, **kw: Any) -> None:
        self.__dict__.update(kw)

    def __repr__(self) -> str:  # pragma: no cover - 仅调试用
        body = ", ".join("%s=%r" % (k, v) for k, v in self.__dict__.items())
        return "SimpleNamespace(%s)" % body


def make_task(**over: Any) -> TaskView:
    """造一个合法的 TaskView，只覆盖需要的字段。

    默认 state 用 SUBMITTED 而不是 WORKING：很多测试要验证「提交后能否被抢占」
    这条路径，从 SUBMITTED 起步更贴近真实流程。
    """
    now = now_iso()
    base: Dict[str, Any] = dict(
        task_id=new_task_id(),
        context_id="ctx_test",
        state=A2aTaskState.TASK_STATE_SUBMITTED,
        result_type="task",
        kind="demo",
        input={"value": 1},
        output=None,
        artifacts=[],
        pending_input=None,
        request_state=None,
        request_state_hash="",
        attempts=0,
        max_attempts=3,
        lease_owner=None,
        lease_expires_at=None,
        created_at=now,
        updated_at=now,
        deadline_at=None,
        trace_id="trace_test",
        idem_key=None,
        parent_task_id=None,
        error=None,
        metadata={},
    )
    base.update(over)
    return TaskView(**base)


def make_budget(**over: Any) -> Budget:
    b = Budget()
    for k, v in over.items():
        setattr(b, k, v)
    return b


@contextlib.contextmanager
def assert_raises_code(exc_type: type, code: Optional[str] = None):
    """断言抛出的异常类型正确，且 `code` 属性匹配。

    没传 code 就只校验类型 —— 给那些还没有错误码的异常用。
    """
    try:
        yield
    except exc_type as exc:  # type: ignore[misc]
        if code is not None:
            actual = getattr(exc, "code", None)
            if actual != code:
                raise AssertionError(
                    "错误码不符：期望 %r，实际 %r（消息：%s）"
                    % (code, actual, exc)
                )
        return
    except BaseException as exc:  # noqa: BLE001
        raise AssertionError(
            "异常类型不符：期望 %s，实际 %s（%s）"
            % (exc_type.__name__, type(exc).__name__, exc)
        )
    raise AssertionError("期望抛出 %s，但没有抛出" % exc_type.__name__)


def event_types(events: Any, task_id: str) -> List[str]:
    """取某任务的事件类型序列，用于断言状态流转顺序。"""
    return [e.get("event_type", "") for e in events.list_for_task(task_id)]


def state_seq(events: Any, task_id: str) -> List[str]:
    """取 `to_state` 序列，用于断言「没有跳步」。"""
    out: List[str] = []
    for e in events.list_for_task(task_id):
        to_state = e.get("to_state")
        if to_state:
            out.append(to_state)
    return out


def count_by(rows: List[Dict[str, Any]], key: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in rows:
        out[str(r.get(key))] = out.get(str(r.get(key)), 0) + 1
    return out


def pairs(items: List[Tuple[str, int]]) -> Dict[str, int]:
    return dict(items)
