"""``tasklane task`` 子命令：面向任务本身的读与写。

这里的每个命令都遵循同一条契约：**只通过 repo 读写，不自己拼 SQL**。
CLI 一旦开始直接 SQL，就会绕过 store 层的 CAS 与事务边界，
出现"命令行改出来的状态引擎不认识"的影子状态。

所有命令返回退出码（见 const.py 的四个语义），便于脚本链式调用::

    tasklane submit report --input '{"topic":"x"}' --wait && tasklane artifacts $ID
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, Dict, List, Optional

from tasklane.contract import (
    A2aTaskState,
    Conflict,
    NotFound,
    SpecError,
    TasklaneError,
    coerce_a2a_state,
    is_terminal,
    now_iso,
    parse_iso,
)

from . import ui
from .const import EXIT_CONFLICT, EXIT_FAIL, EXIT_OK, EXIT_USAGE, DEFAULT_LIMIT, shortcut_state


def _parse_json_arg(raw: Optional[str], what: str = "input") -> Dict[str, Any]:
    """解析 ``--input`` 的 JSON。

    失败信息要带上原始串的**前 80 个字符**：命令行里最常见的是引号被 shell 吃掉，
    不回显原文的话用户根本看不出哪里少了一层引号。
    """
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise SpecError(
            "--{0} 不是合法 JSON：{1}".format(what, exc),
            detail={"raw": str(raw)[:80]},
            code="SPEC_ERROR",
        )
    if not isinstance(value, dict):
        raise SpecError("--{0} 必须是 JSON 对象".format(what), detail={"type": type(value).__name__})
    return value


def _require_repo(rt: Any, name: str) -> Any:
    repo = getattr(rt, name, None)
    if repo is None:
        raise SpecError("未装配 {0}（检查运行时是否构建成功）".format(name), code="STORE_ERROR")
    return repo


def _view_or_fail(rt: Any, task_id: str) -> Any:
    """读任务：优先走 rt.load_task（会修复 JSON 列），否则退回 repo。

    统一把 NotFound 包成中文提示：repo 层的原文是 ``task not found: xxx``，
    直接给终端用户看等于让人去读英文堆栈。
    """
    loader = getattr(rt, "load_task", None)
    if callable(loader):
        try:
            return loader(task_id)
        except NotFound:
            raise NotFound("任务不存在：{0}".format(task_id), detail={"taskId": task_id})
    view = _require_repo(rt, "tasks").try_get(task_id)
    if view is None:
        raise NotFound("任务不存在：{0}".format(task_id), detail={"taskId": task_id})
    return view


# ---------------------------------------------------------------- list


def cmd_list(args: Any, rt: Any) -> int:
    """``tasklane task list [--state] [--kind] [--limit]``"""
    tasks = _require_repo(rt, "tasks")
    state = None
    if getattr(args, "state", None):
        raw = args.state
        # 用户可能写 working / TASK_STATE_WORKING / WORKING；统一走 contract 的归一
        upper = shortcut_state(raw)
        state = coerce_a2a_state("TASK_STATE_" + upper if upper else raw)
    limit = int(getattr(args, "limit", None) or DEFAULT_LIMIT)

    views = tasks.list_tasks(
        state=state,
        kind=getattr(args, "kind", None),
        limit=max(1, limit),
        order="updated_at DESC",
    )
    # 列表也要补 JSON 列：否则 --json 里 input/output 全是空的（store 与 contract
    # 的列名不一致，见 gateway.rpc.hydrate_view）。批量补读，一次 SELECT。
    try:
        from tasklane.gateway.rpc import hydrate_views

        views = hydrate_views(getattr(rt, "db", None), list(views))
    except Exception:  # noqa: BLE001 - 展示降级可接受
        views = list(views)
    if getattr(args, "json", False):
        ui.print_json([v.to_dict() for v in views])
        return EXIT_OK

    if not views:
        print(ui.dim("（没有匹配的任务）"))
        return EXIT_OK

    rows = []
    for view in views:
        rows.append(
            [
                view.task_id,
                view.kind or "-",
                ui.state_badge(view.state),
                str(view.attempts or 0),
                view.updated_at or "-",
            ]
        )
    print(ui.table(["ID", "KIND", "STATE", "TRY", "UPDATED"], rows, align=["<", "<", "<", ">", "<"]))
    print(ui.dim("共 {0} 个任务".format(len(views))))
    return EXIT_OK


# ---------------------------------------------------------------- show


def cmd_show(args: Any, rt: Any) -> int:
    """``tasklane task show <id> [--events] [--json]``"""
    view = _view_or_fail(rt, args.id)
    if getattr(args, "json", False):
        payload = view.to_dict()
        if getattr(args, "events", False):
            payload["events"] = _events_of(rt, view.task_id)
        ui.print_json(payload)
        return EXIT_OK

    print(ui.color("任务 {0}".format(view.task_id), "bold"))
    print(
        ui.kv(
            [
                ("状态", ui.state_badge(view.state)),
                ("类型", view.kind or "-"),
                ("上下文", view.context_id or "-"),
                ("尝试", "{0}/{1}".format(view.attempts or 0, view.max_attempts or 0)),
                ("创建", view.created_at or "-"),
                ("更新", view.updated_at or "-"),
                ("租约", view.lease_owner or "-"),
                ("追踪", view.trace_id or "-"),
                ("结果类型", getattr(view, "result_type", "") or "-"),
            ]
        )
    )

    if getattr(view, "pending_input", None):
        print(ui.color("\n等待输入", "yellow"))
        print(ui.kv([(str(k), _short_json(v)) for k, v in view.pending_input.items()]))

    if view.input:
        print(ui.color("\n输入", "bold"))
        print(_pretty_json(view.input))
    if view.output:
        print(ui.color("\n输出", "bold"))
        print(_pretty_json(view.output))
    if view.error:
        print(ui.color("\n错误", "red"))
        print(_pretty_json(view.error))
    if view.artifacts:
        print(ui.color("\n产物", "bold"))
        print(
            ui.table(
                ["ID", "NAME", "MIME", "SIZE"],
                [
                    [a.artifact_id, a.name, a.mime, ui.human_bytes(getattr(a, "size", 0))]
                    for a in view.artifacts
                ],
                align=["<", "<", "<", ">"],
            )
        )
    if getattr(args, "events", False):
        print(ui.color("\n事件", "bold"))
        print(_render_events(_events_of(rt, view.task_id)))
    return EXIT_OK


def _events_of(rt: Any, task_id: str, since: int = 0, limit: int = 200) -> List[Dict[str, Any]]:
    events = getattr(rt, "events", None)
    if events is None:
        return []
    return events.list_for_task(task_id, since_seq=since, limit=limit)


def _render_events(items: List[Dict[str, Any]]) -> str:
    if not items:
        return ui.dim("（无事件）")
    rows = []
    for item in items:
        rows.append(
            [
                str(item.get("seq") or ""),
                item.get("at") or "",
                item.get("event_type") or "",
                "{0}→{1}".format(item.get("from_state") or "-", item.get("to_state") or "-"),
                ui.truncate(item.get("message") or "", 40),
            ]
        )
    return ui.table(["SEQ", "AT", "TYPE", "TRANSITION", "MESSAGE"], rows, align=[">", "<", "<", "<", "<"])


def _pretty_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str)


def _short_json(obj: Any, limit: int = 60) -> str:
    text = json.dumps(obj, ensure_ascii=False, default=str)
    return ui.truncate(text, limit)


# ---------------------------------------------------------------- submit


def cmd_submit(args: Any, rt: Any) -> int:
    """``tasklane task submit <kind> --input '{...}' [--idem KEY] [--wait]``"""
    from tasklane.gateway.rpc import find_spec, new_task_view, persist_task, submit_task

    payload = _parse_json_arg(getattr(args, "input", None))
    context_id = getattr(args, "context", None)
    idem = getattr(args, "idem", None)
    tasks = _require_repo(rt, "tasks")

    # 先验工具名：库里躺着一个"永远失败"的任务比当场提示难查得多。
    # 只是提醒不拦截——允许先提交、后注册 handler 是完全合理的用法。
    registry = getattr(rt, "registry", None)
    unknown_kind = registry is not None and find_spec(registry, str(args.kind)) is None

    if idem:
        existing = tasks.find_by_idem(idem)
        if existing is not None:
            # 幂等命中：原样返回已有任务（与 MCP 的 _meta.idempotencyKey 语义一致）
            print(ui.dim("幂等键命中，复用已有任务 {0}".format(existing.task_id)))
            return _maybe_wait(args, rt, existing.task_id)

    view = new_task_view(
        args.kind,
        payload,
        context_id=context_id,
        state=A2aTaskState.TASK_STATE_SUBMITTED,
        idem_key=idem,
        max_attempts=int(getattr(args, "max_attempts", 3) or 3),
        metadata={"source": "cli/submit"},
    )
    stored = persist_task(rt.deps, view, actor="cli")
    dispatched = submit_task(rt.deps, stored)

    if not getattr(args, "json", False):
        print(ui.ok_line("已提交 {0}（{1}）".format(stored.task_id, ui.state_badge(stored.state))))
        if unknown_kind:
            print(
                ui.warn_line(
                    "registry 里没有名为 {0} 的 handler：worker 执行时会立刻失败（输入先按原样落库）".format(
                        args.kind
                    )
                )
            )
        if not dispatched:
            print(
                ui.warn_line(
                    "没有在线的 worker 接收该任务；请另起 `tasklane worker`，或确认 supervisor 已启动"
                )
            )
    else:
        ui.print_json(stored.to_dict())

    return _maybe_wait(args, rt, stored.task_id)


def _maybe_wait(args: Any, rt: Any, task_id: str) -> int:
    """轮询到终态，带进度条。

    为什么用"已等待秒数 / 最大预算秒数"做进度：任务没有真实的完成百分比
    （handler 可能根本不报进度），给一个假进度条只会骗人。用时间预算算出的
    比例至少是诚实的"还在推进范围内"。
    """
    if not getattr(args, "wait", False):
        return EXIT_OK
    tasks = _require_repo(rt, "tasks")
    budget = float(getattr(args, "timeout", 0) or 60.0)
    started = time.time()
    view = None
    while True:
        loader = getattr(rt, "try_load_task", None)
        view = loader(task_id) if callable(loader) else tasks.try_get(task_id)
        if view is None:
            print(ui.err_line("任务在等待过程中消失：{0}".format(task_id)))
            return EXIT_FAIL
        elapsed = time.time() - started
        if getattr(args, "json", False) is False:
            sys.stdout.write(
                "\r{0} {1}".format(
                    ui.bar(min(1.0, elapsed / budget) if budget > 0 else 0.0),
                    ui.state_badge(view.state),
                )
            )
            sys.stdout.flush()
        if is_terminal(view.state):
            break
        if budget > 0 and elapsed > budget:
            if not getattr(args, "json", False):
                sys.stdout.write("\n")
            print(ui.err_line("等待超时（{0:.0f}s），任务仍是 {1}".format(elapsed, view.state_value())))
            return EXIT_FAIL
        time.sleep(0.25)
    if not getattr(args, "json", False):
        sys.stdout.write("\n")
    state = view.state_value()
    if view.state is A2aTaskState.TASK_STATE_COMPLETED:
        print(ui.ok_line("完成 {0}".format(task_id)))
        if view.output:
            print(_pretty_json(view.output))
        return EXIT_OK
    print(ui.err_line("结束于 {0}".format(state)))
    if view.error:
        print(_pretty_json(view.error))
    return EXIT_FAIL


# ---------------------------------------------------------------- cancel / resume


def cmd_cancel(args: Any, rt: Any) -> int:
    """``tasklane task cancel <id>``"""
    tasks = _require_repo(rt, "tasks")
    view = _view_or_fail(rt, args.id)
    if view.state is A2aTaskState.TASK_STATE_CANCELED:
        print(ui.dim("任务已取消（幂等）"))
        return EXIT_OK
    if is_terminal(view.state):
        print(ui.err_line("任务已结束（{0}），无法取消".format(view.state_value())))
        return EXIT_USAGE
    updated = tasks.transition(
        view.task_id, A2aTaskState.TASK_STATE_CANCELED, actor="cli"
    )
    events = getattr(rt, "events", None)
    if events is not None:
        events.append(
            view.task_id,
            "canceled",
            from_state=view.state,
            to_state=updated.state,
            message="cancelled via cli",
            actor="cli",
        )
    print(ui.ok_line("已取消 {0}".format(view.task_id)))
    return EXIT_OK


def cmd_resume(args: Any, rt: Any) -> int:
    """``tasklane task resume <id> --input '{...}'``

    恢复的本质是"把人的答案交回去并重新排程"。两条路径：
      * 任务在暂停态（input_required / auth_required）：清挂起信息 + 迁回 working；
      * 任务在 working：只把输入合并进去（等价于"追加一条消息"）。
    两种都要记一条 ``input_received`` 事件，否则事件流里看不出"人在什么时候答了什么"。
    """
    from tasklane.gateway.rpc import submit_task

    tasks = _require_repo(rt, "tasks")
    view = _view_or_fail(rt, args.id)
    if is_terminal(view.state):
        print(ui.err_line("任务已结束（{0}），无法恢复".format(view.state_value())))
        return EXIT_USAGE

    answers = _parse_json_arg(getattr(args, "input", None))
    merged = dict(view.input or {})
    merged.update(answers)
    # inputResponses 是 MCP 的字段名：handler 无论走 CLI 还是走 MCP 都能读到同一形状
    if answers:
        merged["inputResponses"] = dict(answers)
    view.input = merged

    was_paused = view.state in (
        A2aTaskState.TASK_STATE_INPUT_REQUIRED,
        A2aTaskState.TASK_STATE_AUTH_REQUIRED,
    )
    tasks.update(view)
    events = getattr(rt, "events", None)
    if events is not None:
        events.append(
            view.task_id,
            "input_received",
            from_state=view.state,
            to_state=view.state,
            message="resumed via cli",
            data={"keys": sorted(answers.keys())},
            actor="cli",
        )
    if was_paused:
        tasks.clear_pending_input(view.task_id)
        view = tasks.transition(view.task_id, A2aTaskState.TASK_STATE_WORKING, actor="cli")

    dispatched = submit_task(rt.deps, view)
    print(ui.ok_line("已恢复 {0}（{1}）".format(view.task_id, ui.state_badge(view.state))))
    if not dispatched:
        print(ui.warn_line("没有在线 worker；任务会在 worker 启动后被领取"))
    return _maybe_wait(args, rt, view.task_id)


# ---------------------------------------------------------------- events / artifacts


def cmd_events(args: Any, rt: Any) -> int:
    """``tasklane task events <id> [--follow] [--since N]``"""
    view = _view_or_fail(rt, args.id)
    items = _events_of(rt, view.task_id, since=int(getattr(args, "since", 0) or 0))
    if getattr(args, "json", False):
        ui.print_json(items)
    else:
        print(_render_events(items))

    if not getattr(args, "follow", False):
        return EXIT_OK

    # 跟随模式：从当前 seq 继续，终态自动退出（与 SSE 同一套生成器）
    from tasklane.gateway.sse import stream_task_events

    since = int(items[-1].get("seq") or 0) if items else int(getattr(args, "since", 0) or 0)
    events = getattr(rt, "events", None)
    if events is None:
        return EXIT_OK
    print(ui.dim("--- 跟随事件（Ctrl-C 退出）---"))
    try:
        for row in stream_task_events(
            events,
            view.task_id,
            since_seq=since,
            poll=0.3,
            idle_timeout=float(getattr(args, "timeout", 60) or 60),
            task_repo=getattr(rt, "tasks", None),
        ):
            line = "[{0}] {1} {2} {3}".format(
                row.get("seq"),
                row.get("at") or "",
                row.get("event_type") or "",
                row.get("message") or "",
            )
            print(line)
    except KeyboardInterrupt:
        print(ui.dim("（已停止跟随）"))
    return EXIT_OK


def cmd_artifacts(args: Any, rt: Any) -> int:
    """``tasklane task artifacts <id> [--dump NAME] [--out PATH]``"""
    view = _view_or_fail(rt, args.id)
    artifacts_repo = getattr(rt, "artifacts", None)
    listed = artifacts_repo.list_for_task(view.task_id) if artifacts_repo is not None else list(view.artifacts)

    if getattr(args, "dump", None):
        target = str(args.dump)
        match = None
        for item in listed:
            if item.artifact_id == target or item.name == target:
                match = item
                break
        if match is None:
            print(ui.err_line("找不到产物：{0}（可用 `--json` 看列表）".format(target)))
            return EXIT_USAGE
        # 内容可能内联在库里、也可能在 blob 文件里，ArtifactRepo.get 会两种都处理
        _artifact, blob = artifacts_repo.get(view.task_id, match.artifact_id)
        if blob is None:
            print(ui.warn_line("该产物没有内联内容（可能只登记了外部引用）"))
            ui.print_json(match.to_dict())
            return EXIT_OK
        out_path = str(getattr(args, "out", None) or match.name or match.artifact_id)
        # 只写相对当前目录的文件名，避免误覆盖系统路径（用户显式给绝对路径才写绝对路径）
        with open(out_path, "wb") as handle:
            handle.write(blob)
        print(ui.ok_line("已写出 {0}（{1}）".format(out_path, ui.human_bytes(len(blob)))))
        return EXIT_OK

    if getattr(args, "json", False):
        ui.print_json([a.to_dict() for a in listed])
        return EXIT_OK
    if not listed:
        print(ui.dim("（没有产物）"))
        return EXIT_OK
    print(
        ui.table(
            ["ID", "NAME", "MIME", "SIZE", "SHA256"],
            [
                [
                    a.artifact_id,
                    ui.truncate(a.name, 24),
                    a.mime,
                    ui.human_bytes(getattr(a, "size", 0)),
                    (getattr(a, "sha256", "") or "")[:12],
                ]
                for a in listed
            ],
            align=["<", "<", "<", ">", "<"],
        )
    )
    return EXIT_OK


__all__ = [
    "cmd_list",
    "cmd_show",
    "cmd_submit",
    "cmd_cancel",
    "cmd_resume",
    "cmd_events",
    "cmd_artifacts",
]
