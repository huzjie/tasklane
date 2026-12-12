"""``tasklane`` 命令行入口。

**为什么 runtime 必须"延迟构造"：**

``tasklane version`` 和 ``tasklane doctor`` 是运维最常用的两条命令——
前者用于确认装的是哪个版本，后者用于在库出问题时定位原因。
如果它们也要先 ``build_runtime``（构造 registry、拉起 supervisor、打开连接池），
那么"runtime 装配失败"时用户连体检都做不了，正好在最需要工具的时机失效。
所以这里把 runtime 构造成一个可选步骤：``version`` 不碰任何资源，
``doctor`` 只开一个只读用的 store 连接。

**子命令树**（与 README 的用法一一对应）::

    tasklane task   list|show|submit|cancel|resume|events|artifacts
    tasklane run    worker|serve|replay
    tasklane worker / serve                          （顶层快捷方式）
    tasklane ops    gc|vacuum|export|import|bench
    tasklane doctor
    tasklane version
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

from tasklane.contract import (
    Conflict,
    NotFound,
    SpecError,
    StoreError,
    TasklaneError,
)

from . import cmd_doctor, cmd_ops, cmd_run, cmd_task, ui
from .const import (
    DEFAULT_DB_PATH,
    DEFAULT_HOST,
    DEFAULT_LANE,
    DEFAULT_PORT,
    DEFAULT_WORKERS,
    EXIT_CONFLICT,
    EXIT_FAIL,
    EXIT_OK,
    EXIT_USAGE,
    __version__,
)


class RuntimeHandle:
    """CLI 侧对"运行时"的薄封装。

    字段刻意用语义名（tasks / events / ...）而不是 repo 类名：
    命令实现只关心"有没有仓库可用"，不关心它是 TaskRepo 还是别的实现。

    ``deps`` 是 gateway 的 ServerDeps（延迟构造）：只有真正要提交任务
    或起网关时才需要它，``list``/``show`` 这类只读命令不必付这个开销。
    """

    def __init__(
        self,
        path: str,
        db: Any,
        tasks: Any,
        events: Any,
        leases: Any,
        artifacts: Any,
        idem: Any,
        registry: Any = None,
        supervisor: Any = None,
        config: Optional[Dict[str, Any]] = None,
        raw: Any = None,
        closers: Optional[List[Any]] = None,
    ) -> None:
        self.path = path
        self.db = db
        self.tasks = tasks
        self.events = events
        self.leases = leases
        self.artifacts = artifacts
        self.idem = idem
        self.registry = registry
        self.supervisor = supervisor
        self.config: Dict[str, Any] = dict(config or {})
        self.raw = raw
        self._closers = list(closers or [])
        self._deps: Any = None

    @property
    def store(self) -> Any:
        """给 gateway.Gateway 用的六元组（与 open_store 的返回顺序一致）。"""
        return (self.db, self.tasks, self.events, self.leases, self.artifacts, self.idem)

    @property
    def deps(self) -> Any:
        from tasklane.gateway.rpc import ServerDeps

        if self._deps is None:
            self._deps = ServerDeps(
                store=self.store,
                registry=self.registry,
                supervisor=self.supervisor,
                config=self.config,
            )
        return self._deps

    def load_task(self, task_id: str) -> Any:
        """读任务（含 JSON 列修复）。

        直接 ``tasks.get`` 时 input/output 可能读成空（store 与 contract 的列名
        不一致，见 gateway.rpc.hydrate_view）；展示与导出必须拿到真实内容，
        所以命令层统一走这个方法。
        """
        from tasklane.gateway.rpc import load_task

        return load_task(self.deps, task_id)

    def try_load_task(self, task_id: str) -> Any:
        from tasklane.gateway.rpc import try_load_task

        return try_load_task(self.deps, task_id)

    def close(self) -> None:
        for closer in reversed(self._closers):
            try:
                closer()
            except Exception:  # noqa: BLE001 - 关停失败不该影响退出码
                pass


def _call_flexible(fn: Any, **kwargs: Any) -> Any:
    """按目标函数的签名挑出可用的 kwargs 调用。

    ``build_runtime`` 属于 runtime 子包，签名在并行开发期会变；
    这里只传"它明确接受的参数"，并把明显必需的缺失参数报成清晰错误，
    而不是让 TypeError 冒到用户面前（"missing 1 required positional argument"
    对用户来说是完全没有信息量的报错）。
    """
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return fn()
    accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    call_kwargs: Dict[str, Any] = {}
    for name, value in kwargs.items():
        if accepts_var_kw or name in params:
            call_kwargs[name] = value
    missing = [
        name
        for name, param in params.items()
        if param.default is inspect.Parameter.empty
        and param.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        and name not in call_kwargs
        and name not in ("self", "cls")
    ]
    if missing:
        raise SpecError(
            "build_runtime 需要额外参数 {0}，CLI 无法自动提供".format(", ".join(missing)),
            detail={"signature": str(params)},
            code="SPEC_ERROR",
        )
    return fn(**call_kwargs)


def _extract_handle(raw: Any, path: str, config: Dict[str, Any]) -> Optional[RuntimeHandle]:
    """从 build_runtime 的返回值里抽取仓库与 registry。"""
    if raw is None:
        return None
    if isinstance(raw, (tuple, list)) and len(raw) >= 6:
        return RuntimeHandle(path, raw[0], raw[1], raw[2], raw[3], raw[4], raw[5], config=config, raw=raw)
    if isinstance(raw, dict):
        return RuntimeHandle(
            path,
            raw.get("db"),
            raw.get("tasks") or raw.get("task_repo"),
            raw.get("events") or raw.get("event_repo"),
            raw.get("leases") or raw.get("lease_repo"),
            raw.get("artifacts") or raw.get("artifact_repo"),
            raw.get("idem") or raw.get("idem_repo"),
            registry=raw.get("registry"),
            supervisor=raw.get("supervisor"),
            config=config,
            raw=raw,
        )
    # 对象形态：Runtime 暴露的是 ``store`` 六元组 + ``db``/``registry``/``supervisor``，
    # 而没有 ``tasks``/``events`` 这些具名属性。先整体解 store，再回落到逐个 getattr——
    # 这样任何"只要给我一个能取出六个仓库的对象"的装配都能被接上。
    bundle = getattr(raw, "store", None)
    if isinstance(bundle, (tuple, list)) and len(bundle) >= 6:
        db, tasks, events, leases, artifacts, idem = bundle[:6]
    else:
        db = getattr(raw, "db", None)
        tasks = getattr(raw, "tasks", None) or getattr(raw, "task_repo", None)
        events = getattr(raw, "events", None) or getattr(raw, "event_repo", None)
        leases = getattr(raw, "leases", None) or getattr(raw, "lease_repo", None)
        artifacts = getattr(raw, "artifacts", None) or getattr(raw, "artifact_repo", None)
        idem = getattr(raw, "idem", None) or getattr(raw, "idem_repo", None)
    if db is None or tasks is None:
        return None
    # 关闭顺序：优先 ``close``（Runtime 没有它），再退到 ``stop``——
    # Runtime.stop() 才会停 supervisor 线程并关 db；漏了它进程退出前
    # 可能残留 WAL 未 checkpoint。
    closer = getattr(raw, "close", None) or getattr(raw, "stop", None)
    closers = [closer] if callable(closer) else []
    return RuntimeHandle(
        path,
        db,
        tasks,
        events,
        leases,
        artifacts,
        idem,
        registry=getattr(raw, "registry", None),
        supervisor=getattr(raw, "supervisor", None),
        config=config,
        raw=raw,
        closers=closers,
    )


def make_runtime(args: Any, need_runtime: bool = True) -> RuntimeHandle:
    """构造 RuntimeHandle。

    两条路径：
      * ``need_runtime=True``：优先 ``tasklane.runtime.build_runtime``（拿 registry/supervisor）；
        失败或不存在则退回 ``open_store``（只读命令仍可工作，并提示缺 runtime）。
      * ``need_runtime=False``：只 ``open_store`` —— doctor/ops 不需要 handler，
        但仍尽力挂上默认 registry，好让 ``doctor`` 能如实报告 handler 数量。
    """
    from tasklane.store import open_store

    config = _load_config(getattr(args, "config", None))
    path = str(getattr(args, "db", None) or config.get("db_path") or DEFAULT_DB_PATH)
    config.setdefault("port", int(getattr(args, "port", None) or DEFAULT_PORT))

    if need_runtime:
        try:
            from tasklane.runtime import build_runtime  # type: ignore

            raw = _call_flexible(
                build_runtime,
                path=path,
                db_path=path,
                store_path=path,
                config=config,
                registry=None,
                supervisor=None,
            )
            handle = _extract_handle(raw, path, config)
            if handle is not None:
                return handle
        except ImportError:
            _warn_once("未找到 tasklane.runtime，退回仅持久层模式（提交/执行类命令不可用）")
        except TasklaneError as exc:
            _warn_once("build_runtime 失败：{0}；退回仅持久层模式".format(exc.message))
        except Exception as exc:  # noqa: BLE001
            # 装配失败不该让只读命令也一起死掉——降级并说清原因，用户才有机会自救。
            _warn_once("build_runtime 异常（{0}）：{1}；退回仅持久层模式".format(type(exc).__name__, exc))

    # 降级路径：只开 store。registry 能拿到就拿（不拉线程、不建 worker），
    # 拿不到也无所谓——doctor 会把这一项标成提醒而不是失败。
    registry = None
    try:
        from tasklane.runtime import get_default_registry  # type: ignore

        registry = get_default_registry()
    except Exception:  # noqa: BLE001
        registry = None

    db, tasks, events, leases, artifacts, idem = open_store(path)
    return RuntimeHandle(
        path, db, tasks, events, leases, artifacts, idem,
        registry=registry,
        config=config,
        closers=[db.close],
    )


def _warn_once(message: str) -> None:
    sys.stderr.write(ui.warn_line(message) + "\n")


def _load_config(path: Optional[str]) -> Dict[str, Any]:
    if not path:
        return {}
    try:
        with open(str(path), "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except (OSError, ValueError) as exc:
        raise SpecError("配置文件读取失败：{0}".format(exc), detail={"path": str(path)}, code="SPEC_ERROR")
    if not isinstance(loaded, dict):
        raise SpecError("配置文件必须是 JSON 对象", detail={"path": str(path)}, code="SPEC_ERROR")
    return dict(loaded)


# ---------------------------------------------------------------- 解析器


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db", default=None, help="SQLite 库路径（默认 {0}）".format(DEFAULT_DB_PATH))
    parser.add_argument("--config", default=None, help="JSON 配置文件路径")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出（便于脚本消费）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tasklane",
        description="tasklane：零依赖长任务编排层（MCP Tasks 扩展 + A2A v1.0）",
    )
    parser.add_argument("--version", action="version", version="tasklane {0}".format(__version__))
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    # ---------------- task ----------------
    task_p = sub.add_parser("task", help="任务的查看与操作")
    task_sub = task_p.add_subparsers(dest="task_command", metavar="<action>")

    p = task_sub.add_parser("list", help="列出任务")
    _add_common(p)
    p.add_argument("--state", default=None, help="按状态过滤（working / input_required / ...）")
    p.add_argument("--kind", default=None, help="按任务类型过滤")
    p.add_argument("--limit", type=int, default=20, help="最多显示多少条")
    p.set_defaults(func=cmd_task.cmd_list, wants_runtime=True)

    p = task_sub.add_parser("show", help="查看任务详情")
    _add_common(p)
    p.add_argument("id", help="任务 id")
    p.add_argument("--events", action="store_true", help="同时打印事件流")
    p.set_defaults(func=cmd_task.cmd_show, wants_runtime=True)

    p = task_sub.add_parser("submit", help="提交任务")
    _add_common(p)
    p.add_argument("kind", help="任务类型（对应 registry 里的 handler）")
    p.add_argument("--input", default="{}", help="输入 JSON，例如 '{\"topic\":\"x\"}'")
    p.add_argument("--context", default=None, help="contextId（同一会话串任务）")
    p.add_argument("--idem", default=None, help="幂等键")
    p.add_argument("--max-attempts", type=int, default=3, dest="max_attempts")
    p.add_argument("--wait", action="store_true", help="提交后轮询到终态")
    p.add_argument("--timeout", type=float, default=60.0, help="--wait 的最长等待秒数")
    p.set_defaults(func=cmd_task.cmd_submit, wants_runtime=True)

    p = task_sub.add_parser("cancel", help="取消任务")
    _add_common(p)
    p.add_argument("id", help="任务 id")
    p.set_defaults(func=cmd_task.cmd_cancel, wants_runtime=True)

    p = task_sub.add_parser("resume", help="恢复（挂起）任务")
    _add_common(p)
    p.add_argument("id", help="任务 id")
    p.add_argument("--input", default="{}", help="回答 JSON（作为 inputResponses 传入）")
    p.add_argument("--wait", action="store_true")
    p.add_argument("--timeout", type=float, default=60.0)
    p.set_defaults(func=cmd_task.cmd_resume, wants_runtime=True)

    p = task_sub.add_parser("events", help="查看事件流")
    _add_common(p)
    p.add_argument("id", help="任务 id")
    p.add_argument("--follow", action="store_true", help="持续跟随（终态自动退出）")
    p.add_argument("--since", type=int, default=0, help="从哪个 seq 之后开始")
    p.add_argument("--timeout", type=float, default=60.0, help="跟随模式的空闲超时秒数")
    p.set_defaults(func=cmd_task.cmd_events, wants_runtime=True)

    p = task_sub.add_parser("artifacts", help="查看/导出产物")
    _add_common(p)
    p.add_argument("id", help="任务 id")
    p.add_argument("--dump", default=None, help="按 id 或名字导出某个产物内容")
    p.add_argument("--out", default=None, help="导出路径（默认用产物名）")
    p.set_defaults(func=cmd_task.cmd_artifacts, wants_runtime=True)

    # ---------------- run ----------------
    run_p = sub.add_parser("run", help="运行组件（worker / serve / replay）")
    run_sub = run_p.add_subparsers(dest="run_command", metavar="<action>")

    p = run_sub.add_parser("worker", help="跑 worker")
    _add_common(p)
    p.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    p.add_argument("--lane", default=DEFAULT_LANE, help="只消费该 lane 的任务")
    p.add_argument("--drain", action="store_true", help="队列排空后退出")
    p.set_defaults(func=cmd_run.cmd_worker, wants_runtime=True)

    p = run_sub.add_parser("serve", help="起网关")
    _add_common(p)
    p.add_argument("--host", default=DEFAULT_HOST)
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--workers", type=int, default=2, help="后台推进线程数")
    p.add_argument("--public-url", default=None, dest="public_url", help="对外地址（Agent Card 用）")
    p.set_defaults(func=cmd_run.cmd_serve, wants_runtime=True)

    p = run_sub.add_parser("replay", help="用事件表重放执行")
    _add_common(p)
    p.add_argument("id", help="任务 id")
    p.set_defaults(func=cmd_run.cmd_replay, wants_runtime=True)

    # ---------------- 顶层快捷方式 ----------------
    p = sub.add_parser("worker", help="等同 run worker")
    _add_common(p)
    p.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    p.add_argument("--lane", default=DEFAULT_LANE)
    p.add_argument("--drain", action="store_true")
    p.set_defaults(func=cmd_run.cmd_worker, wants_runtime=True)

    p = sub.add_parser("serve", help="等同 run serve")
    _add_common(p)
    p.add_argument("--host", default=DEFAULT_HOST)
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--workers", type=int, default=2)
    p.add_argument("--public-url", default=None, dest="public_url")
    p.set_defaults(func=cmd_run.cmd_serve, wants_runtime=True)

    # ---------------- ops ----------------
    ops_p = sub.add_parser("ops", help="运维动作")
    ops_sub = ops_p.add_subparsers(dest="ops_command", metavar="<action>")

    p = ops_sub.add_parser("gc", help="回收租约 / 裁剪事件")
    _add_common(p)
    p.add_argument("--events-keep", type=int, default=200, dest="events_keep")
    p.add_argument("--terminal-days", type=float, default=0, dest="terminal_days")
    p.add_argument("--dry-run", action="store_true", dest="dry_run")
    p.set_defaults(func=cmd_ops.cmd_gc, wants_runtime=True)

    p = ops_sub.add_parser("vacuum", help="整理数据库文件")
    _add_common(p)
    p.set_defaults(func=cmd_ops.cmd_vacuum, wants_runtime=True)

    p = ops_sub.add_parser("export", help="导出任务包")
    _add_common(p)
    p.add_argument("--out", default=None, help="输出文件（默认打到标准输出）")
    p.add_argument("--limit", type=int, default=1000)
    p.set_defaults(func=cmd_ops.cmd_export, wants_runtime=True)

    p = ops_sub.add_parser("import", help="导入任务包")
    _add_common(p)
    p.add_argument("file", help="导出文件路径")
    p.set_defaults(func=cmd_ops.cmd_import, wants_runtime=True)

    p = ops_sub.add_parser("bench", help="内置基准")
    _add_common(p)
    p.add_argument("--n", type=int, default=200, help="样本量")
    p.set_defaults(func=cmd_ops.cmd_bench, wants_runtime=True)

    # ---------------- doctor / version ----------------
    p = sub.add_parser("doctor", help="体检")
    _add_common(p)
    p.set_defaults(func=cmd_doctor.cmd_doctor, wants_runtime=False)

    p = sub.add_parser("version", help="打印版本")
    p.set_defaults(func=_cmd_version, wants_runtime=False, no_store=True)

    return parser


def _cmd_version(args: Any, rt: Any) -> int:
    print("tasklane {0}".format(__version__))
    return EXIT_OK


# ---------------------------------------------------------------- 入口


def _exit_code_for(exc: BaseException) -> int:
    """异常 -> 退出码（让脚本能区分"改参数"和"重试"）。"""
    if isinstance(exc, Conflict):
        return EXIT_CONFLICT
    if isinstance(exc, (SpecError, NotFound)):
        return EXIT_USAGE
    if isinstance(exc, StoreError):
        return EXIT_FAIL
    return EXIT_FAIL


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return EXIT_USAGE

    if getattr(args, "no_store", False):
        try:
            return int(args.func(args, None) or EXIT_OK)
        except TasklaneError as exc:
            sys.stderr.write(ui.err_line(exc.message) + "\n")
            return _exit_code_for(exc)

    rt: Optional[RuntimeHandle] = None
    try:
        rt = make_runtime(args, need_runtime=bool(getattr(args, "wants_runtime", True)))
        return int(args.func(args, rt) or EXIT_OK)
    except TasklaneError as exc:
        sys.stderr.write(ui.err_line(exc.message) + "\n")
        detail = getattr(exc, "detail", None)
        if detail and getattr(args, "json", False):
            sys.stderr.write(json.dumps(detail, ensure_ascii=False, default=str) + "\n")
        return _exit_code_for(exc)
    except FileNotFoundError as exc:
        sys.stderr.write(ui.err_line("文件不存在：{0}".format(exc)) + "\n")
        return EXIT_USAGE
    except KeyboardInterrupt:
        sys.stderr.write("\n已中断\n")
        return 130
    except Exception as exc:  # noqa: BLE001 - 兜底：绝不把 traceback 直接甩给用户
        sys.stderr.write(ui.err_line("未预期错误：{0}".format(exc)) + "\n")
        if os.environ.get("TASKLANE_DEBUG"):
            raise
        return EXIT_FAIL
    finally:
        if rt is not None:
            rt.close()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


__all__ = ["main", "build_parser", "make_runtime", "RuntimeHandle"]
