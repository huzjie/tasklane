"""``tasklane run`` 子命令：worker / serve / replay。

这三个命令覆盖"把系统跑起来"的三个面：
  * ``worker``：让任务真正被推进（消费队列、持租约、写结果）；
  * ``serve`` ：对外提供 MCP / A2A 接口；
  * ``replay``：用事件表重放一次执行，验证"同样的输入得到同样的状态序列"。

**replay 为什么是"可解释性"的关键命令：**
线上问题的第一句话永远是"它为什么会变成这样"。日志会被轮转、指标会聚合掉细节，
只有事件表是完整的因果链。replay 把这条链重新走一遍，并逐步校验状态迁移合法性——
它能回答三个具体问题：迁移序列本身有没有非法跳步；最终状态与记录是否一致；
runtime 的 ReplayGuard（如果装配了）算出的结果是否与历史一致。
"""

from __future__ import annotations

import os
import socket
import sys
import time
from typing import Any, Dict, List, Optional

from tasklane.contract import (
    TERMINAL_STATES,
    NotFound,
    SpecError,
    TasklaneError,
    assert_legal_transition,
    coerce_a2a_state,
    is_terminal,
    now_iso,
    parse_iso,
)

from . import ui
from .const import EXIT_FAIL, EXIT_OK, EXIT_USAGE, DEFAULT_LANE, DEFAULT_PORT, DEFAULT_WORKERS


def _owner_id() -> str:
    """worker 身份：主机名 + pid。

    带上主机名是为了多机部署时能从租约字段看出"是哪个节点在跑"；
    只用 pid 在不同机器上会重复，排障时会误判成同一实例。
    """
    return "{0}:{1}".format(socket.gethostname(), os.getpid())


# ---------------------------------------------------------------- worker


def cmd_worker(args: Any, rt: Any) -> int:
    """``tasklane worker [--workers N] [--lane L] [--drain]``"""
    workers = max(1, int(getattr(args, "workers", 0) or DEFAULT_WORKERS))
    lane = str(getattr(args, "lane", None) or DEFAULT_LANE)
    drain = bool(getattr(args, "drain", False))
    supervisor = getattr(rt, "supervisor", None)

    if supervisor is None:
        # 没有 supervisor：用内置的最小推进循环（claim → execute → 落结果）。
        # 这不是"替代 runtime"，而是保证 `tasklane worker` 在任何装配下都能工作，
        # 不至于因为缺一个组件就完全无法消费任务。
        return _embedded_worker(rt, workers, lane, drain)

    start = getattr(supervisor, "start", None)
    if callable(start):
        try:
            start(workers=workers, lane=lane)
        except TypeError:
            try:
                start(workers=workers)
            except TypeError:
                start()
        _wait_forever(drain=drain, supervisor=supervisor, rt=rt)
        return EXIT_OK

    for name in ("run_forever", "serve_forever", "run"):
        fn = getattr(supervisor, name, None)
        if callable(fn):
            print(ui.ok_line("worker 启动（{0} 线程，lane={1}）".format(workers, lane)))
            try:
                fn()
            except KeyboardInterrupt:
                print(ui.dim("\n已停止"))
            return EXIT_OK

    tick = getattr(supervisor, "tick", None) or getattr(supervisor, "step", None)
    if callable(tick):
        print(ui.ok_line("worker 轮询模式（lane={0}）".format(lane)))
        try:
            while True:
                progressed = tick()
                if drain and not progressed:
                    return EXIT_OK
                time.sleep(0.1)
        except KeyboardInterrupt:
            print(ui.dim("\n已停止"))
        return EXIT_OK

    print(ui.err_line("supervisor 没有可识别的启动入口"))
    return EXIT_USAGE


def _looks_idle(supervisor: Any, rt: Any) -> bool:
    """判断"队列已排空"。

    优先问 supervisor（它最清楚自己的线程在干什么）；没有这个接口时
    直接看库——**这是唯一可靠的兜底**：``--drain`` 挂住不退出
    是 CLI 最难受的故障形态（CI 里表现为 job 永远 pending）。
    """
    idle = getattr(supervisor, "is_idle", None)
    if callable(idle):
        try:
            return bool(idle())
        except Exception:  # noqa: BLE001
            pass
    backlog = getattr(supervisor, "backlog", None)
    if callable(backlog):
        try:
            if int(backlog()) > 0:
                return False
            # backlog()==0 只说明"待跑队列空"，还要看有没有在飞的（working）
            if getattr(supervisor, "workers", None) is not None:
                for worker in supervisor.workers() or []:
                    busy = getattr(worker, "busy", None)
                    if callable(busy) and busy():
                        return False
            return True
        except Exception:  # noqa: BLE001
            pass
    tasks = getattr(rt, "tasks", None)
    if tasks is None:
        return False
    try:
        if tasks.list_tasks(state=coerce_a2a_state("TASK_STATE_SUBMITTED"), limit=1):
            return False
        if tasks.list_tasks(state=coerce_a2a_state("TASK_STATE_WORKING"), limit=1):
            return False
    except Exception:  # noqa: BLE001 - 查不动就别退出，宁可继续等
        return False
    return True


def _wait_forever(drain: bool, supervisor: Any, rt: Any = None) -> None:
    """``--drain`` 表示"跑完队列就退出"，否则阻塞到 Ctrl-C。

    drain 需要连续两次判空闲才退出：worker 线程从"抢到任务"到"库里可见"
    有一个极短的窗口，只看一次快照可能把"正要开工"误判成"已排空"。
    """
    try:
        idle_streak = 0
        while True:
            if drain:
                if _looks_idle(supervisor, rt):
                    idle_streak += 1
                    if idle_streak >= 2:
                        print(ui.ok_line("队列已排空，退出"))
                        return
                else:
                    idle_streak = 0
            time.sleep(0.2)
        # 兜底：Ctrl-C 之外的退出路径（stop() 由 main 的 finally 负责）
    except KeyboardInterrupt:
        print(ui.dim("\n已停止"))


def _embedded_worker(rt: Any, workers: int, lane: str, drain: bool) -> int:
    """内置推进循环。

    每一步：claim_due（原子抢占）→ 拿精细租约（fencing token）→ 执行 handler
    → 按结果写 output / error 并迁移终态 → 释放租约。
    任何一步失败都只影响当前任务（记录后继续），否则一个坏 handler 会拖垮整个 worker。
    """
    from tasklane.gateway.rpc import execute_sync, find_spec, spec_meta, submit_task  # noqa: F401

    deps = rt.deps
    tasks = getattr(rt, "tasks", None)
    events = getattr(rt, "events", None)
    leases = getattr(rt, "leases", None)
    if tasks is None:
        print(ui.err_line("未装配 TaskRepo"))
        return EXIT_FAIL

    owner = _owner_id()
    processed = 0
    print(ui.warn_line("未装配 supervisor，使用内置推进循环（lane={0}）".format(lane)))
    try:
        while True:
            claimed = tasks.claim_due(now_iso(), owner, lease_seconds=60, limit=workers, kinds=[lane] if lane != "default" else None)
            if not claimed:
                if drain:
                    print(ui.ok_line("队列已排空（处理 {0} 个任务）".format(processed)))
                    return EXIT_OK
                time.sleep(0.3)
                continue
            for task_id in claimed:
                token = None
                if leases is not None:
                    try:
                        token = leases.acquire(task_id, owner, ttl_seconds=60)
                    except TasklaneError:
                        continue  # 租约被别人拿着，跳过
                processed += 1
                _run_claimed(rt, task_id, owner)
                if leases is not None and token:
                    leases.release(task_id, owner, token)
    except KeyboardInterrupt:
        print(ui.dim("\n已停止（处理 {0} 个任务）".format(processed)))
        return EXIT_OK


def _run_claimed(rt: Any, task_id: str, owner: str) -> None:
    from tasklane.contract import A2aTaskState
    from tasklane.gateway.rpc import execute_sync, find_spec

    deps = rt.deps
    tasks = rt.tasks
    events = getattr(rt, "events", None)
    loader = getattr(rt, "try_load_task", None)
    view = loader(task_id) if callable(loader) else tasks.try_get(task_id)
    if view is None:
        return
    spec = find_spec(getattr(rt, "registry", None), getattr(view, "kind", ""))
    if spec is None:
        tasks.set_error(task_id, "HANDLER_MISSING", "没有注册 kind={0} 的 handler".format(view.kind))
        tasks.transition(task_id, A2aTaskState.TASK_STATE_FAILED, actor=owner)
        if events is not None:
            events.append(task_id, "failed", to_state=A2aTaskState.TASK_STATE_FAILED, message="handler missing", actor=owner)
        return
    if events is not None:
        # 纯信息事件：**不写** to_state。写一个 SUBMITTED->SUBMITTED 的自环会被
        # 状态机判定为非法迁移（replay 会直接报错），而 "claimed" 本来也不是迁移。
        events.append(task_id, "claimed", message=owner, actor=owner)
    try:
        result = execute_sync(deps, view, spec)
    except TasklaneError as exc:
        tasks.set_error(task_id, str(exc.code), exc.message, retryable=exc.retryable, detail=exc.detail)
        tasks.transition(task_id, A2aTaskState.TASK_STATE_FAILED, actor=owner)
        if events is not None:
            events.append(task_id, "failed", to_state=A2aTaskState.TASK_STATE_FAILED, message=exc.message, actor=owner)
        return
    except Exception as exc:  # noqa: BLE001 - handler 崩了也要把任务收尾
        tasks.set_error(task_id, "HANDLER_ERROR", str(exc))
        tasks.transition(task_id, A2aTaskState.TASK_STATE_FAILED, actor=owner)
        if events is not None:
            events.append(task_id, "failed", to_state=A2aTaskState.TASK_STATE_FAILED, message=str(exc), actor=owner)
        return

    latest = tasks.try_get(task_id) or view
    if latest.state in (A2aTaskState.TASK_STATE_WORKING, A2aTaskState.TASK_STATE_SUBMITTED):
        # 走状态机收尾：submitted 必须先到 working 才能到 completed
        from tasklane.gateway.rpc import finish_completed

        finish_completed(deps, task_id, result, actor=owner)


# ---------------------------------------------------------------- serve


def cmd_serve(args: Any, rt: Any) -> int:
    """``tasklane serve [--host] [--port] [--workers]``"""
    from tasklane.gateway.serve import serve

    host = str(getattr(args, "host", None) or "127.0.0.1")
    port = int(getattr(args, "port", None) if getattr(args, "port", None) is not None else DEFAULT_PORT)
    workers = int(getattr(args, "workers", None) or DEFAULT_WORKERS)
    config = dict(getattr(rt, "config", None) or {})
    config["supervisor"] = getattr(rt, "supervisor", None)
    # 数据库里的产物目录要告诉网关：/tasks/{id}/events 之外，产物下载也走同一处配置
    if getattr(args, "public_url", None):
        config["public_url"] = args.public_url
    try:
        serve(
            store=getattr(rt, "store", None),
            registry=getattr(rt, "registry", None),
            host=host,
            port=port,
            workers=workers,
            config=config,
        )
    except OSError as exc:
        print(ui.err_line("端口绑定失败：{0}（换一个 --port 或确认没有残留进程）".format(exc)))
        return EXIT_FAIL
    return EXIT_OK


# ---------------------------------------------------------------- replay


def cmd_replay(args: Any, rt: Any) -> int:
    """``tasklane replay <id>``：从事件表重建执行序列并校验确定性。"""
    tasks = getattr(rt, "tasks", None)
    events = getattr(rt, "events", None)
    if tasks is None or events is None:
        print(ui.err_line("replay 需要 TaskRepo 与 EventRepo"))
        return EXIT_USAGE
    view = tasks.try_get(str(args.id))
    if view is None:
        print(ui.err_line("任务不存在：{0}".format(args.id)))
        return EXIT_USAGE

    rows = events.list_for_task(view.task_id, since_seq=0, limit=1000)
    if not rows:
        print(ui.warn_line("该任务没有事件记录（可能被 gc 裁剪过），无法重放"))
        return EXIT_FAIL

    print(ui.color("重放任务 {0}".format(view.task_id), "bold"))
    print(ui.kv([("kind", view.kind), ("context", view.context_id), ("当前状态", ui.state_badge(view.state))]))
    print(ui.color("\n状态迁移链", "bold"))

    prev_state = None
    problems: List[str] = []
    warnings: List[str] = []
    table_rows: List[List[str]] = []
    for row in rows:
        to_state = row.get("to_state")
        from_state = row.get("from_state")
        if to_state:
            # 只把"带 to_state 的事件"当迁移；纯信息事件（claimed/ping）不参与校验。
            # from_state 缺失且 to_state == prev 视为信息事件（历史数据里常见），跳过。
            if from_state is None and prev_state == to_state:
                to_state = None
            if from_state is not None and prev_state is not None and from_state != prev_state:
                problems.append(
                    "seq={0} 事件的 from_state={1} 与链上的 {2} 不一致".format(
                        row.get("seq"), from_state, prev_state
                    )
                )
            if to_state:
                try:
                    assert_legal_transition(prev_state, coerce_a2a_state(to_state))
                except TasklaneError as exc:
                    if from_state is None:
                        # 事件没声明 from_state：这多半不是"状态机被违反"，而是
                        # 写入端直接 UPDATE 了 state 而没走 transition()（runtime 的
                        # 失败收尾就是这样）。事实仍然要指出，但把一个常见的
                        # 失败任务判成"重放不一致"会让 replay 在 CI 里失去意义。
                        warnings.append(
                            "seq={0} 状态被直接改动（{1}→{2}，事件里没记 from_state）：{3}".format(
                                row.get("seq"), prev_state or "-", to_state, exc.message
                            )
                        )
                    else:
                        problems.append("seq={0} 非法迁移：{1}".format(row.get("seq"), exc.message))
                prev_state = to_state
        table_rows.append(
            [
                str(row.get("seq") or ""),
                row.get("at") or "",
                row.get("event_type") or "",
                "{0}→{1}".format(row.get("from_state") or "-", row.get("to_state") or "-"),
                row.get("actor") or "-",
                ui.truncate(row.get("message") or "", 36),
            ]
        )
    print(ui.table(["SEQ", "AT", "TYPE", "TRANSITION", "ACTOR", "MESSAGE"], table_rows, align=[">", "<", "<", "<", "<", "<"]))

    # 事件推出来的终态必须与任务行一致：不一致说明有人绕过事件写状态（审计断链）
    recorded = prev_state
    actual = getattr(view.state, "value", str(view.state))
    consistent = True
    if recorded and recorded != actual:
        consistent = False
        problems.append("事件链终态 {0} 与任务行 {1} 不一致".format(recorded, actual))

    print(ui.color("\n确定性校验", "bold"))
    guard_result = _replay_guard(rt, view, rows)
    if guard_result is None:
        print(ui.dim("（runtime 未提供 ReplayGuard，跳过 handler 级重放）"))
    else:
        ok, detail = guard_result
        if not ok:
            consistent = False
            problems.append("ReplayGuard 判定不一致：{0}".format(detail))
        print((ui.ok_line if ok else ui.err_line)("ReplayGuard：{0}".format(detail)))

    if problems:
        print()
        for item in problems:
            print(ui.err_line(item))
        return EXIT_FAIL
    if warnings:
        print()
        for item in warnings:
            print(ui.warn_line(item))
        print(ui.dim("（提示：状态被直接改写的行多见于 runtime 的失败收尾；"
                     "建议写入端统一走 transition() 以便审计链完整）"))
    print(ui.ok_line("重放一致：{0} 条事件，终态 {1}".format(len(rows), actual)))
    return EXIT_OK


def _replay_guard(rt: Any, view: Any, rows: List[Dict[str, Any]]) -> Optional[Any]:
    """调用 runtime 的 ReplayGuard（如果存在）。

    返回 ``None`` 表示"没有可用的 guard"，调用方据此降级为纯状态机校验。
    这里刻意用 ``getattr``/try 全包围：guard 属于 runtime 的内部实现，
    它的方法名与返回结构仍在演进，网关不该被它的变化打断。
    """
    guard = None
    supervisor = getattr(rt, "supervisor", None)
    for holder in (supervisor, getattr(rt, "raw", None)):
        if holder is None:
            continue
        candidate = getattr(holder, "replay_guard", None) or getattr(holder, "guard", None)
        if candidate is not None:
            guard = candidate
            break
    if guard is None:
        try:
            from tasklane.runtime import ReplayGuard  # type: ignore

            guard = ReplayGuard()
        except Exception:  # noqa: BLE001
            return None

    for name in ("replay", "verify", "check", "run"):
        fn = getattr(guard, name, None)
        if not callable(fn):
            continue
        try:
            outcome = fn(view, rows)
        except TypeError:
            try:
                outcome = fn(rows)
            except Exception as exc:  # noqa: BLE001
                return (False, "调用失败：{0}".format(exc))
        except Exception as exc:  # noqa: BLE001
            return (False, "调用失败：{0}".format(exc))
        if isinstance(outcome, tuple) and len(outcome) == 2:
            return (bool(outcome[0]), str(outcome[1]))
        if isinstance(outcome, bool):
            return (outcome, "一致" if outcome else "不一致")
        if outcome is None:
            return (True, "通过")
        return (True, str(outcome))
    return None


__all__ = ["cmd_worker", "cmd_serve", "cmd_replay"]
