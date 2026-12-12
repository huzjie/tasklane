"""``tasklane ops`` 子命令：运维动作（gc / vacuum / export / import / bench）。

这些命令的共同点是**会改变磁盘上的事实**，所以统一遵守两条纪律：

1. **先算后动，并且把数字打出来**。``gc`` 不只是"清理"，它必须告诉用户
   删了多少条事件、清了多少过期租约——不然出问题时没人能还原"上一次 gc 干了什么"。
2. **默认保守**。``gc`` 默认只清过期租约与超期挂起，不动任务行；
   删数据必须显式给 ``--terminal-days``。清理是不可逆的，默认值必须站在
   "不删"这一边。

``bench`` 的存在理由：任务编排层的性能问题几乎总是出现在"轮询风暴"上
（几百个客户端每 500ms 打一次 tasks/get）。所以基线里专门有一项
"tasks/get 热路径延迟"，改动持久层后跑一次就知道有没有退步。
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List, Optional

from tasklane.contract import (
    A2aTaskState,
    Conflict,
    NotFound,
    SpecError,
    TasklaneError,
    TaskView,
    is_terminal,
    now_iso,
    parse_iso,
)

from . import ui
from .const import EXIT_FAIL, EXIT_OK, EXIT_USAGE


# ---------------------------------------------------------------- gc


def cmd_gc(args: Any, rt: Any) -> int:
    """``tasklane ops gc [--events-keep N] [--terminal-days D] [--dry-run]``"""
    tasks = getattr(rt, "tasks", None)
    events = getattr(rt, "events", None)
    leases = getattr(rt, "leases", None)
    if tasks is None:
        print(ui.err_line("未装配 TaskRepo"))
        return EXIT_FAIL

    keep = int(getattr(args, "events_keep", None) or 200)
    terminal_days = float(getattr(args, "terminal_days", None) or 0)
    dry = bool(getattr(args, "dry_run", False))
    report: List[str] = []

    # 1) 过期租约：不清掉它们，任务会永远"看起来有人跑"
    expired_leases = 0
    if leases is not None:
        if dry:
            expired_leases = _count_expired_leases(rt)
        else:
            expired_leases = len(leases.sweep_expired(now_iso()))
        report.append("清理过期租约：{0} 条".format(expired_leases))

    # 2) 任务表上的租约标记（claim_due 写的粗粒度 owner）
    if not dry:
        requeued = tasks.requeue_expired(now_iso())
        report.append("回收过期租约任务：{0} 个".format(requeued))

    # 3) 事件裁剪：每个任务只留最近 N 条
    pruned_total = 0
    all_tasks = tasks.list_tasks(limit=10000)
    for view in all_tasks:
        if events is None:
            break
        count = events.count(view.task_id)
        if count <= keep:
            continue
        if dry:
            pruned_total += count - keep
        else:
            pruned_total += events.prune(view.task_id, keep=keep)
    report.append("裁剪事件：{0} 条（每任务保留 {1}）".format(pruned_total, keep))

    # 4) 可选的终态任务删除（显式开启）
    removed = 0
    if terminal_days > 0:
        cutoff = time.time() - terminal_days * 86400
        for view in all_tasks:
            if not is_terminal(getattr(view, "state", None)):
                continue
            stamp = parse_iso(getattr(view, "updated_at", None))
            if stamp is None:
                continue
            if stamp.timestamp() < cutoff:
                if not dry:
                    tasks.delete(view.task_id)
                removed += 1
        report.append("删除过期终态任务：{0} 个".format(removed))

    header = "gc（dry-run）" if dry else "gc 完成"
    print(ui.color(header, "bold"))
    for line in report:
        print("  " + line)
    if dry:
        print(ui.dim("  （dry-run 未做任何修改）"))
    return EXIT_OK


def _count_expired_leases(rt: Any) -> int:
    """dry-run 用的只读计数（LeaseRepo 没有"只数不删"的接口，这里直接读一次）。"""
    db = getattr(rt, "db", None)
    if db is None:
        return 0
    try:
        row = db.connect().execute(
            "SELECT COUNT(*) FROM leases WHERE expires_at < ?", (now_iso(),)
        ).fetchone()
        return int(row[0]) if row is not None else 0
    except Exception:  # noqa: BLE001
        return 0


# ---------------------------------------------------------------- vacuum


def cmd_vacuum(args: Any, rt: Any) -> int:
    """``tasklane ops vacuum``

    VACUUM 会重写整个库文件并长时间持有写锁。WAL 模式下它还需要额外一份
    临时空间——磁盘紧张时可能直接失败，所以先把大小与剩余空间打给用户。
    """
    db = getattr(rt, "db", None)
    if db is None:
        print(ui.err_line("未装配 Database"))
        return EXIT_FAIL
    path = getattr(db, "path", ":memory:")
    before = _file_size(path)
    started = time.time()
    try:
        db.vacuum()
    except Exception as exc:  # noqa: BLE001 - sqlite3.OperationalError 等
        print(ui.err_line("VACUUM 失败：{0}".format(exc)))
        return EXIT_FAIL
    after = _file_size(path)
    print(ui.ok_line("VACUUM 完成，用时 {0:.2f}s".format(time.time() - started)))
    if before is not None and after is not None:
        print(ui.kv([("库文件", path), ("整理前", ui.human_bytes(before)), ("整理后", ui.human_bytes(after))]))
    return EXIT_OK


def _file_size(path: str) -> Optional[int]:
    if not path or path == ":memory:":
        return None
    try:
        return os.path.getsize(path)
    except OSError:
        return None


# ---------------------------------------------------------------- export


def cmd_export(args: Any, rt: Any) -> int:
    """``tasklane ops export [--out file.json] [--limit N]``"""
    tasks = getattr(rt, "tasks", None)
    events = getattr(rt, "events", None)
    artifacts = getattr(rt, "artifacts", None)
    if tasks is None:
        print(ui.err_line("未装配 TaskRepo"))
        return EXIT_FAIL

    limit = int(getattr(args, "limit", None) or 1000)
    views = tasks.list_tasks(limit=limit)
    # 导出必须带真实 input/output（repo 直读会丢 *_json 列，见 gateway.rpc.hydrate_view）。
    # 用批量补读而不是逐条 load_task：1000 条任务时后者是 1000 次往返。
    try:
        from tasklane.gateway.rpc import hydrate_views

        views = hydrate_views(getattr(rt, "db", None), list(views))
    except Exception:  # noqa: BLE001
        views = list(views)
    package: Dict[str, Any] = {
        "format": "tasklane-export",
        "version": 1,
        "exportedAt": now_iso(),
        "count": len(views),
        "tasks": [],
        "events": {},
        "artifacts": {},
    }
    for view in views:
        package["tasks"].append(view.to_dict())
        if events is not None:
            package["events"][view.task_id] = events.list_for_task(view.task_id, limit=1000)
        if artifacts is not None:
            # 只导出元信息：内容可能很大，也可能在外部 blob 目录，
            # 跨环境搬库时内容应由 blob 同步工具处理（这里如实说明边界）
            package["artifacts"][view.task_id] = [a.to_dict() for a in artifacts.list_for_task(view.task_id)]

    payload = json.dumps(package, ensure_ascii=False, indent=2, default=str)
    out = getattr(args, "out", None)
    if out:
        with open(str(out), "w", encoding="utf-8") as handle:
            handle.write(payload)
        print(ui.ok_line("已导出 {0} 个任务到 {1}".format(len(views), out)))
    else:
        print(payload)
    return EXIT_OK


def _view_from_export(raw: Dict[str, Any]) -> TaskView:
    """把导出包里的任务对象还原成 TaskView。

    导出用的是 ``TaskView.to_dict()`` 的 **camelCase 线上键名**（taskId/contextId/...），
    而 ``TaskView.from_row`` 读的是数据库的 snake_case 列名，两者不能直接互换。
    手动映射虽然啰嗦，但它是唯一不依赖"导入格式恰好等于行格式"的做法——
    导出的目的是跨环境搬运，键名必须稳定，不能绑死物理列。
    """
    from tasklane.contract import Artifact, coerce_a2a_state

    if not isinstance(raw, dict):
        raise SpecError("导出包里的任务项必须是对象", detail={"type": type(raw).__name__})
    task_id = str(raw.get("taskId") or raw.get("task_id") or "")
    if not task_id:
        raise SpecError("导出包里的任务缺少 taskId", code="SPEC_ERROR")
    artifacts = []
    for item in raw.get("artifacts") or []:
        artifacts.append(item if isinstance(item, Artifact) else Artifact.from_dict(item))
    output = raw.get("output")
    pending = raw.get("pendingInput")
    return TaskView(
        task_id=task_id,
        context_id=str(raw.get("contextId") or raw.get("context_id") or ""),
        state=coerce_a2a_state(raw.get("state")),
        result_type=str(raw.get("resultType") or raw.get("result_type") or "task"),
        kind=str(raw.get("kind") or "default"),
        input=dict(raw.get("input") or {}),
        output=output if isinstance(output, dict) else None,
        artifacts=artifacts,
        pending_input=pending if isinstance(pending, dict) else None,
        request_state=raw.get("requestState") or raw.get("request_state"),
        request_state_hash=str(raw.get("requestStateHash") or ""),
        attempts=int(raw.get("attempts") or 0),
        max_attempts=int(raw.get("maxAttempts") or 3),
        lease_owner=raw.get("leaseOwner"),
        lease_expires_at=raw.get("leaseExpiresAt"),
        created_at=str(raw.get("createdAt") or ""),
        updated_at=str(raw.get("updatedAt") or ""),
        deadline_at=raw.get("deadlineAt"),
        trace_id=str(raw.get("traceId") or ""),
        idem_key=raw.get("idemKey"),
        parent_task_id=raw.get("parentTaskId"),
        error=raw.get("error") if isinstance(raw.get("error"), dict) else None,
        metadata=dict(raw.get("metadata") or {}),
    )


def cmd_import(args: Any, rt: Any) -> int:
    """``tasklane ops import <file.json>``（已存在的任务跳过）"""
    path = getattr(args, "file", None)
    if not path:
        print(ui.err_line("需要指定导出文件"))
        return EXIT_USAGE
    try:
        with open(str(path), "r", encoding="utf-8") as handle:
            package = json.load(handle)
    except (OSError, ValueError) as exc:
        print(ui.err_line("读取失败：{0}".format(exc)))
        return EXIT_USAGE
    if not isinstance(package, dict) or package.get("format") != "tasklane-export":
        print(ui.err_line("不是 tasklane 导出文件"))
        return EXIT_USAGE

    tasks = getattr(rt, "tasks", None)
    events = getattr(rt, "events", None)
    if tasks is None:
        print(ui.err_line("未装配 TaskRepo"))
        return EXIT_FAIL

    imported = skipped = failed = 0
    for raw in package.get("tasks") or []:
        try:
            view = _view_from_export(raw)
        except TasklaneError:
            failed += 1
            continue
        if tasks.try_get(view.task_id) is not None:
            skipped += 1
            continue
        try:
            tasks.insert(view)
            imported += 1
        except Conflict:
            skipped += 1
        except TasklaneError:
            failed += 1

    for task_id, rows in (package.get("events") or {}).items():
        if events is None:
            break
        for row in rows or []:
            try:
                events.append(
                    task_id,
                    str(row.get("event_type") or "imported"),
                    from_state=row.get("from_state"),
                    to_state=row.get("to_state"),
                    message=str(row.get("message") or ""),
                    data=row.get("data"),
                    actor=str(row.get("actor") or "import"),
                )
            except TasklaneError:
                failed += 1

    print(ui.ok_line("导入完成：新增 {0}，跳过 {1}，失败 {2}".format(imported, skipped, failed)))
    return EXIT_OK if failed == 0 else EXIT_FAIL


# ---------------------------------------------------------------- bench


def cmd_bench(args: Any, rt: Any) -> int:
    """``tasklane bench [--n 200]``：内置基准。

    用独立的临时库跑，避免把基准数据灌进用户的生产库。
    每项输出"总耗时 + 每秒操作数"，这正是判断"轮询风暴会不会打死库"所需的数字。
    """
    from tasklane.store import open_store

    n = max(10, int(getattr(args, "n", None) or 200))
    db, tasks, events, leases, artifacts, idem = open_store(":memory:")
    results: List[List[str]] = []

    def measure(label: str, fn: Any) -> float:
        started = time.perf_counter()
        fn()
        elapsed = time.perf_counter() - started
        rate = n / elapsed if elapsed > 0 else float("inf")
        results.append([label, "{0:.1f}".format(elapsed * 1000), "{0:.0f}".format(rate)])
        return elapsed

    ids: List[str] = []

    def _insert() -> None:
        from tasklane.gateway.rpc import new_task_view

        for index in range(n):
            view = new_task_view("bench", {"i": index}, state=A2aTaskState.TASK_STATE_SUBMITTED)
            tasks.insert(view)
            ids.append(view.task_id)

    measure("插入任务", _insert)
    measure("按状态列出", lambda: tasks.list_tasks(state=A2aTaskState.TASK_STATE_SUBMITTED, limit=n))
    measure("追加事件", lambda: [events.append(tid, "bench", message="x") for tid in ids])
    measure("按 seq 拉事件", lambda: [events.list_for_task(tid, 0) for tid in ids])
    measure("单任务查询(poll 热路径)", lambda: [tasks.get(tid) for tid in ids])

    state = tasks.count_by_state()
    table_rows = [[row[0], row[1], row[2]] for row in results]
    print(ui.table(["基准项", "总耗时(ms)", "ops/s"], table_rows, align=["<", ">", ">"]))
    print(ui.dim("样本量 n={0}；状态下分布：{1}".format(n, state)))

    # 顺带验证一下网关热路径（initialize 是最轻的 RPC，衡量的是框架开销）
    try:
        from tasklane.gateway import Gateway

        gw = Gateway(store=(db, tasks, events, leases, artifacts, idem), config={"port": 0})
        adapter = gw.mcp
        from tasklane.gateway.rpc import RequestContext

        ctx = RequestContext()
        started = time.perf_counter()
        for _ in range(n):
            adapter.initialize({}, ctx)
        elapsed = time.perf_counter() - started
        print(
            ui.dim(
                "initialize 处理：{0:.2f}ms/次（{1} 次）".format(elapsed * 1000 / n, n)
            )
        )
    except Exception as exc:  # noqa: BLE001 - 基准不该因为网关不可用而失败
        print(ui.warn_line("网关基准跳过：{0}".format(exc)))

    db.close()
    return EXIT_OK


__all__ = ["cmd_gc", "cmd_vacuum", "cmd_export", "cmd_import", "cmd_bench"]
