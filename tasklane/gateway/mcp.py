"""MCP 语义适配（``io.modelcontextprotocol/tasks`` 扩展）。

**这一层只做一件事：把 MCP 的方法名翻译成 tasklane 的提交/轮询语义。**

关键认知（很多人第一次接 MCP Tasks 会踩）：
服务端**不主动发请求**。MCP 2026-07-28 明确禁止服务端反向调用客户端
（所以 ``elicitation/create`` 这类"服务端问用户"的旧做法在长任务场景里不可用）。
"要人确认"只有一个正确姿势：

  1. 本次 ``tools/call`` 返回 ``resultType="input_required"``，
     附上 ``inputRequests``（要什么）和 ``requestState``（服务端状态的密封句柄）；
  2. 客户端把问题展示给人，人答完后**重发同一个 tools/call**，带上
     ``_meta.inputResponses``（答案）和回显的 ``_meta.requestState``；
  3. 服务端用 ``open_request_state`` 校验句柄没被篡改/过期，合并答案后**重跑 handler**。

这条路径叫 deterministic replay：服务端不保存"半个会话"，所有续跑信息
都在客户端手里，所以服务端可以随时重启、可以水平扩容，也不会因为丢了内存而卡死任务。

**任务化由服务端决定，不由客户端请求参数决定。** 客户端能做的是"声明我支持 tasks 扩展"，
声明过之后，服务端对长工具自行返回 ``resultType="task"``，客户端去 ``tasks/get`` 轮询。
如果客户端没声明却遇到长工具，服务端必须回 -32021（Missing Required Client Capability），
而不是硬跑一个注定超时的同步调用。
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from tasklane.contract import (
    A2aTaskState,
    CAP_TASKS,
    CapabilityMissing,
    Conflict,
    NotFound,
    SpecError,
    TasklaneError,
    a2a_to_mcp,
    complete_result,
    failure_result,
    input_required_result,
    is_terminal,
    now_iso,
    open_request_state,
    seal_request_state,
    task_result,
)

from .jsonrpc import INVALID_PARAMS, JsonRpcError
from .rpc import (
    RequestContext,
    ServerDeps,
    execute_sync,
    find_spec,
    finish_completed,
    fingerprint,
    iter_specs,
    load_task,
    new_task_view,
    persist_task,
    should_task,
    spec_meta,
    submit_task,
    try_load_task,
    hydrate_view,
)

# 同步执行的时间上限（秒）。超过它的工具应当任务化——这个阈值的选择依据是
# HTTP 客户端的默认读超时普遍在 10s 左右：给 5s 留出一半余量，
# 既有机会"直接拿到结果"（少一次轮询），又不会撞客户端超时。
QUICK_TOOL_SECONDS = 5.0


class McpAdapter:
    """把 MCP 方法注册到 Router 上。"""

    def __init__(self, deps: ServerDeps) -> None:
        self.deps = deps

    # ------------------------------------------------------------------ 注册
    def register(self, router: Any) -> None:
        router.register("initialize", self.initialize)
        router.register("server/discover", self.discover)
        # ping 是 MCP 基础协议里的存活探测（双向都可能有），与任务扩展无关：
        # 很多客户端在长轮询间隙用它探活，缺了它会一路 METHOD_NOT_FOUND 刷日志。
        if not router.has("ping"):
            router.register("ping", self.ping)
        router.register("tools/list", self.tools_list)
        # tools/call 内部自己判断能力（是否需要 tasks 取决于工具预算，不取决于方法），
        # 所以这里不声明 capabilities，避免把"同步工具"也卡在能力门上
        router.register("tools/call", self.tools_call)
        router.register("tasks/get", self.tasks_get, capabilities=[CAP_TASKS])
        router.register("tasks/list", self.list_tasks, capabilities=[CAP_TASKS])
        router.register("tasks/cancel", self.tasks_cancel, capabilities=[CAP_TASKS])
        # 兼容旧客户端：同一能力的别名方法名（老实现常用 tasks/result 代替 tasks/get）
        if not router.has("tasks/result"):
            router.register("tasks/result", self.tasks_get, capabilities=[CAP_TASKS])

    # ------------------------------------------------------------------ 握手
    def ping(self, params: Dict[str, Any], ctx: RequestContext) -> Dict[str, Any]:
        """存活探测：返回空对象即可。

        MCP 规定 ``ping`` 的响应体是 ``{}``（不是 ``{"pong": true}``）——
        多余字段会让严格的客户端 schema 校验失败。顺带把需要时间的
        积压情况放进 _meta 里提示，但不影响 result 形状。
        """
        self.deps.counter("mcp_ping_total")
        return {}

    def initialize(self, params: Dict[str, Any], ctx: RequestContext) -> Dict[str, Any]:
        """初始化握手。

        ``capabilities.tasks`` 的形状必须是 ``{"version": "1"}``：
        客户端据此判断服务端任务扩展的版本，缺 version 会被严格实现拒收。
        """
        deps = self.deps
        deps.counter("mcp_initialize_total")
        return {
            "protocolVersion": deps.protocol_version,
            "capabilities": {
                "tools": {"listChanged": False},
                # 扩展名用逆域名，与本项目 contract 层常量保持一致
                CAP_TASKS: {"version": "1"},
            },
            "serverInfo": {
                "name": str(deps.config.get("name") or "tasklane"),
                "version": str(deps.config.get("version") or "1.0.0"),
            },
            "instructions": (
                "tasklane: 提交任务用 tools/call；长任务会返回 resultType=task，"
                "请用 tasks/get 轮询（可带 sinceSeq 拿增量事件）；"
                "resultType=input_required 时带上 inputResponses + requestState 重发原请求即可续跑。"
            ),
        }

    def discover(self, params: Dict[str, Any], ctx: RequestContext) -> Dict[str, Any]:
        deps = self.deps
        tools = [meta["name"] for _, spec in iter_specs(deps.registry) for meta in [spec_meta(spec)]]
        return {
            "serverInfo": {
                "name": str(deps.config.get("name") or "tasklane"),
                "version": str(deps.config.get("version") or "1.0.0"),
            },
            "protocolVersion": deps.protocol_version,
            "capabilities": {
                "tasks": {"version": "1", "polling": True, "sinceSeq": True},
                "tools": {"count": len([t for t in tools if t])},
            },
            "extensions": dict(deps.server_caps),
            "tools": [t for t in tools if t],
        }

    # ------------------------------------------------------------------ 工具
    def tools_list(self, params: Dict[str, Any], ctx: RequestContext) -> Dict[str, Any]:
        """把 Registry 的 handler 转成 MCP tool 定义。

        inputSchema 缺失时给一个空的 object schema：MCP 客户端会按 schema 生成表单，
        给 None 会让它们报错——"没有参数"也应该是一个合法的 schema。
        """
        tools: List[Dict[str, Any]] = []
        for name, spec in iter_specs(self.deps.registry):
            meta = spec_meta(spec)
            tool_name = meta["name"] or name
            if not tool_name:
                continue
            tools.append(
                {
                    "name": tool_name,
                    "description": meta["description"] or "tasklane handler: {0}".format(name),
                    "inputSchema": meta["input_schema"],
                }
            )
        return {"tools": tools}

    def tools_call(self, params: Dict[str, Any], ctx: RequestContext) -> Dict[str, Any]:
        """调用工具：三种返回形态（complete / task / input_required）。"""
        deps = self.deps
        name = params.get("name") or params.get("tool")
        if not name:
            raise JsonRpcError(INVALID_PARAMS, "tools/call 缺少 name", {"params": sorted(params)})
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise JsonRpcError(
                INVALID_PARAMS, "arguments 必须是对象", {"type": type(arguments).__name__}
            )
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        deps.counter("mcp_tools_call_total")

        spec = find_spec(deps.registry, str(name))
        if spec is None:
            raise JsonRpcError(
                INVALID_PARAMS, "未知工具：{0}".format(name), {"tool": name, "known": self._tool_names()}
            )
        info = spec_meta(spec)

        # ---- 确定性重放：客户端带回了 requestState + inputResponses ----
        replay_token = meta.get("requestState") or params.get("requestState")
        input_responses = meta.get("inputResponses") or params.get("inputResponses")
        if replay_token:
            payload = self._merge_replay(str(name), arguments, str(replay_token), input_responses)
            return self._run_now(info, payload, ctx, replay_of=str(replay_token))

        taskized = should_task(spec, deps.quick_tool_seconds or QUICK_TOOL_SECONDS)
        if taskized:
            # 客户端没声明 tasks 能力就没法轮询，此时必须明确报 -32021，
            # 而不是硬跑一个同步调用（那会在客户端超时后留下一个幽灵任务）
            self._require_tasks_capability(ctx, str(name))
            return self._submit_task(info, arguments, ctx, meta)

        return self._run_now(info, arguments, ctx)

    # ------------------------------------------------------------------ 任务化
    def _submit_task(
        self,
        info: Dict[str, Any],
        payload: Dict[str, Any],
        ctx: RequestContext,
        meta: Dict[str, Any],
    ) -> Dict[str, Any]:
        deps = self.deps
        kind = info["name"] or "default"

        # 幂等：客户端可用 _meta.idempotencyKey 声明"重发同一请求"
        idem_key = meta.get("idempotencyKey") or meta.get("idempotency_key")
        if idem_key and deps.idem is not None:
            fp = fingerprint({"tool": kind, "arguments": payload})
            existing = deps.idem.reserve(str(idem_key), fp)
            if existing:
                # 已有任务：直接把它的当前信封返回，客户端按 resultType 继续
                view = try_load_task(deps, existing)
                if view is not None:
                    return self._envelope(view)

        view = new_task_view(
            kind,
            payload,
            context_id=meta.get("contextId"),
            idem_key=str(idem_key) if idem_key else None,
            max_attempts=int(info.get("max_attempts") or 3),
            metadata={"source": "mcp/tools/call", "client": getattr(ctx.principal, "subject", "")},
        )
        stored = persist_task(deps, view, actor="gateway/mcp")
        dispatched = submit_task(deps, stored)
        deps.counter("mcp_tasks_created_total")
        if not dispatched:
            # 没有 supervisor 时，任务只是"已入库待 worker"，客户端轮询时状态是 working。
            # 这不是错误，但要留下痕迹方便排障。
            deps.counter("mcp_tasks_undispatched_total")
        return task_result(stored)

    def _run_now(
        self,
        info: Dict[str, Any],
        payload: Dict[str, Any],
        ctx: RequestContext,
        replay_of: str = "",
    ) -> Dict[str, Any]:
        """同步跑完一个 handler 并返回结果信封。"""
        deps = self.deps
        kind = info["name"] or "default"
        view = new_task_view(
            kind,
            payload,
            max_attempts=int(info.get("max_attempts") or 3),
            metadata={"source": "mcp/tools/call", "replay": bool(replay_of)},
        )
        stored = None
        if deps.tasks is not None:
            try:
                stored = persist_task(deps, view, actor="gateway/mcp")
            except TasklaneError:
                # 落库失败不该让同步调用也失败：退化成"内存任务"，结果照回
                stored = None

        target = stored if stored is not None else view
        try:
            result = execute_sync(deps, target, info.get("spec"))
        except TasklaneError as exc:
            return self._fail(target, exc, stored)
        except Exception as exc:  # noqa: BLE001 - handler 抛任何异常都要变成失败信封
            # "挂起等人/等授权"不是失败：runtime 用异常表达控制流（InputRequiredError），
            # 若当成普通异常落成 FAILED，用户就没有任何地方可以补输入——整个
            # "submit → 停 → 人补 → 续跑"的核心场景直接断掉。所以先认这两种控制流。
            suspended = self._suspend(target, exc, stored)
            if suspended is not None:
                return suspended
            return self._fail(target, exc, stored)

        if stored is not None and deps.tasks is not None:
            # handler 可能自己写了 output / 状态，以库里的权威版本为准；
            # finish_completed 负责 set_result + 按状态机收尾到 COMPLETED
            stored = finish_completed(deps, stored.task_id, result, actor="gateway/mcp")
            if stored is not None:
                return self._envelope(stored)

        # 无持久层：构造一个内存里的终态视图，形状与持久化版本保持一致
        view.output = result if isinstance(result, dict) else {"value": result}
        view.state = A2aTaskState.TASK_STATE_COMPLETED
        view.updated_at = now_iso()
        return complete_result(view)

    def _suspend(self, view: Any, exc: BaseException, stored: Any) -> Any:
        """把 ``InputRequiredError`` / ``AuthRequiredError`` 翻译成挂起信封。

        runtime 用异常表达"我要停车等人"，网关必须把它变成
        ``resultType=input_required`` + 密封 ``requestState``；否则客户端拿到的
        只有一个 FAILED，用户在界面上连"输入框"都不会出现。

        识别方式按类名/属性做（不 import runtime）：两个子包要能各自独立安装，
        网关不能因为缺 runtime 就连带崩掉。
        """
        deps = self.deps
        name = type(exc).__name__
        payload = getattr(exc, "payload", None)
        if name not in ("InputRequiredError", "AuthRequiredError") and not isinstance(payload, dict):
            return None
        pending = dict(payload or {})
        state = (
            A2aTaskState.TASK_STATE_AUTH_REQUIRED
            if name == "AuthRequiredError"
            else A2aTaskState.TASK_STATE_INPUT_REQUIRED
        )
        # pending_input 是"客户端要看到的问题"，requestState 是"续跑凭据"：
        # 两者都要落库，进程重启后还能接着问。
        token = self.seal_state(getattr(view, "kind", "") or "", 
                                dict(getattr(view, "input", None) or {}), 
                                getattr(view, "task_id", "") or "")
        view.pending_input = pending
        view.request_state = token
        view.updated_at = now_iso()
        if stored is not None and deps.tasks is not None:
            try:
                deps.tasks.set_pending_input(stored.task_id, pending, token)
                # 状态迁移：submitted → working → input_required（不许跳步）
                if getattr(stored, "state", None) is A2aTaskState.TASK_STATE_SUBMITTED:
                    deps.tasks.transition(
                        stored.task_id, A2aTaskState.TASK_STATE_WORKING, actor="gateway/mcp"
                    )
                stored = deps.tasks.transition(stored.task_id, state, actor="gateway/mcp")
                stored = hydrate_view(deps.db, stored) or stored
                if deps.events is not None:
                    deps.events.append(
                        stored.task_id,
                        "input_required" if state is A2aTaskState.TASK_STATE_INPUT_REQUIRED else "auth_required",
                        from_state=A2aTaskState.TASK_STATE_WORKING,
                        to_state=state,
                        message="handler 挂起，等待用户补充输入",
                        actor="gateway/mcp",
                    )
                stored.pending_input = pending
                stored.request_state = token
                return self._envelope(stored)
            except Exception:  # noqa: BLE001 - 落库失败也要给客户端回挂起信封
                pass
        view.state = state
        return self._envelope(view)

    def _fail(self, view: Any, exc: BaseException, stored: Any) -> Dict[str, Any]:
        """把执行异常落成失败信封（同时尽量把失败写进库，方便事后查）。"""
        deps = self.deps
        message = getattr(exc, "message", None) or str(exc)
        code = str(getattr(exc, "code", "") or type(exc).__name__)
        error = {
            "code": code,
            "message": message,
            "retryable": bool(getattr(exc, "retryable", False)),
        }
        view.error = error
        view.state = A2aTaskState.TASK_STATE_FAILED
        view.updated_at = now_iso()
        view.result_type = "complete"
        if stored is not None and deps.tasks is not None:
            try:
                deps.tasks.set_error(
                    stored.task_id,
                    code,
                    message,
                    retryable=bool(getattr(exc, "retryable", False)),
                    detail=getattr(exc, "detail", None),
                )
                deps.tasks.transition(
                    stored.task_id, A2aTaskState.TASK_STATE_FAILED, actor="gateway/mcp"
                )
                if deps.events is not None:
                    deps.events.append(
                        stored.task_id,
                        "failed",
                        to_state=A2aTaskState.TASK_STATE_FAILED,
                        message=message,
                        data={"code": code},
                        actor="gateway/mcp",
                    )
                view = load_task(deps, stored.task_id)
            except TasklaneError:
                pass
        deps.counter("mcp_tool_failures_total")
        return failure_result(view)

    # ------------------------------------------------------------------ 轮询
    def _require_task(self, task_id: Any) -> Any:
        if self.deps.tasks is None:
            raise SpecError("未装配 TaskRepo，无法查询任务", code="STORE_ERROR")
        tid = str(task_id or "")
        if not tid:
            raise JsonRpcError(INVALID_PARAMS, "缺少 taskId")
        # load_task 会顺带修复 JSON 列（input/output 等），
        # 否则 handler 重放时拿到的是空输入（见 rpc.hydrate_view 的说明）
        return load_task(self.deps, tid)  # NotFound -> -32004

    def tasks_get(self, params: Dict[str, Any], ctx: RequestContext) -> Dict[str, Any]:
        """轮询任务。

        ``sinceSeq`` 只回增量事件：客户端轮询间隔短（常见 500ms），
        每次把历史事件全量回一遍，一个跑 10 分钟的任务会把响应撑到几十 MB。
        """
        deps = self.deps
        deps.counter("mcp_tasks_get_total")
        view = self._require_task(params.get("taskId") or params.get("task_id"))
        since = params.get("sinceSeq", params.get("since_seq", 0))
        try:
            since = int(since or 0)
        except (TypeError, ValueError):
            raise JsonRpcError(INVALID_PARAMS, "sinceSeq 必须是整数", {"sinceSeq": since})

        envelope = self._envelope(view)
        events: List[Dict[str, Any]] = []
        if deps.events is not None:
            events = deps.events.list_for_task(view.task_id, since_seq=since, limit=200)
        envelope["events"] = [self._event_summary(e) for e in events]
        envelope["nextSeq"] = int(events[-1].get("seq") or since) if events else since
        envelope["kind"] = getattr(view, "kind", "")
        return envelope

    def list_tasks(self, params: Dict[str, Any], ctx: RequestContext) -> Dict[str, Any]:
        deps = self.deps
        if deps.tasks is None:
            raise SpecError("未装配 TaskRepo，无法列出任务", code="STORE_ERROR")
        state_raw = params.get("state")
        state = None
        if state_raw:
            # MCP 用 lowercase 状态名；库内存的是 A2A 大写值，必须转换后再过滤
            from tasklane.contract import coerce_mcp_status, mcp_to_a2a

            state = mcp_to_a2a(coerce_mcp_status(state_raw))
        try:
            limit = int(params.get("limit") or 50)
        except (TypeError, ValueError):
            limit = 50
        views = deps.tasks.list_tasks(
            state=state,
            kind=params.get("kind"),
            context_id=params.get("contextId") or params.get("context_id"),
            limit=max(1, min(limit, 500)),
        )
        return {
            "tasks": [
                {
                    "taskId": v.task_id,
                    "kind": getattr(v, "kind", ""),
                    "status": {"state": a2a_to_mcp(v.state).value, "timestamp": v.updated_at},
                    "contextId": getattr(v, "context_id", ""),
                }
                for v in views
            ]
        }

    def tasks_cancel(self, params: Dict[str, Any], ctx: RequestContext) -> Dict[str, Any]:
        deps = self.deps
        deps.counter("mcp_tasks_cancel_total")
        view = self._require_task(params.get("taskId") or params.get("task_id"))
        if is_terminal(view.state):
            if view.state is A2aTaskState.TASK_STATE_CANCELED:
                # 幂等：重复取消是正常行为（客户端重试、用户连点），不该报错
                return self._envelope(view)
            raise Conflict(
                "任务已结束（{0}），无法取消".format(getattr(view.state, "value", view.state)),
                detail={"taskId": view.task_id},
            )
        updated = deps.tasks.transition(
            view.task_id, A2aTaskState.TASK_STATE_CANCELED, actor="gateway/mcp"
        )
        if deps.events is not None:
            deps.events.append(
                view.task_id,
                "canceled",
                from_state=view.state,
                to_state=A2aTaskState.TASK_STATE_CANCELED,
                message=str(params.get("reason") or "cancelled via tasks/cancel"),
                actor="gateway/mcp",
            )
        return self._envelope(updated)

    # ------------------------------------------------------------------ 信封
    def _envelope(self, view: Any) -> Dict[str, Any]:
        """按任务状态选信封类型，并把 status.state 换成 MCP 的小写状态。

        契约层的 envelope 辅助函数输出 A2A 的 SCREAMING_SNAKE 状态（它是全项目
        唯一真值表示）；MCP 客户端只认小写，所以在边界处覆盖——**只在这里覆盖**，
        库里的表示绝不跟着客户端协议走。
        """
        state = getattr(view, "state", None)
        if state is not None and is_terminal(state):
            if state is A2aTaskState.TASK_STATE_COMPLETED:
                payload = complete_result(view)
            else:
                payload = failure_result(view)
        elif state in (
            A2aTaskState.TASK_STATE_INPUT_REQUIRED,
            A2aTaskState.TASK_STATE_AUTH_REQUIRED,
        ):
            payload = input_required_result(view)
        else:
            payload = task_result(view)

        payload["status"] = self._mcp_status(view)
        payload["state"] = payload["status"]["state"]
        return payload

    @staticmethod
    def _mcp_status(view: Any) -> Dict[str, Any]:
        state = getattr(view, "state", None)
        try:
            value = a2a_to_mcp(state).value
        except Exception:  # noqa: BLE001 - 未知状态原样透出，别把响应打死
            value = str(getattr(state, "value", state))
        status: Dict[str, Any] = {
            "state": value,
            "timestamp": getattr(view, "updated_at", "") or now_iso(),
        }
        error = getattr(view, "error", None)
        if isinstance(error, dict) and error.get("message"):
            status["message"] = str(error.get("message"))
        return status

    @staticmethod
    def _event_summary(event: Dict[str, Any]) -> Dict[str, Any]:
        """事件瘦身：data 只保留业务相关键，避免把整份 payload 回灌给客户端。"""
        return {
            "seq": event.get("seq"),
            "type": event.get("event_type"),
            "from": event.get("from_state"),
            "to": event.get("to_state"),
            "message": event.get("message") or "",
            "at": event.get("at") or "",
            "actor": event.get("actor") or "",
        }

    def _tool_names(self) -> List[str]:
        return [name for name, _ in iter_specs(self.deps.registry)]

    # ------------------------------------------------------------------ 能力/重放
    def _require_tasks_capability(self, ctx: RequestContext, tool: str) -> None:
        """长工具必须要求客户端声明 tasks 扩展。"""
        from tasklane.contract import negotiate as _negotiate

        try:
            _negotiate(ctx.client_caps or {}, self.deps.server_caps, [CAP_TASKS])
        except CapabilityMissing:
            raise CapabilityMissing(
                CAP_TASKS,
                message=(
                    "工具 {0} 会任务化，但客户端未在 _meta.capabilities 声明 {1}，"
                    "无法轮询结果".format(tool, CAP_TASKS)
                ),
                detail={"tool": tool},
            )

    def _merge_replay(
        self,
        tool: str,
        arguments: Dict[str, Any],
        token: str,
        input_responses: Any,
    ) -> Dict[str, Any]:
        """校验 requestState 并把用户答案合并进原始输入。

        校验失败（篡改 / 过期 / 结构坏）一律抛 SpecError(REQUEST_STATE)，
        由错误映射转成 -32602。**不要**降级成"当作第一次调用"——
        那会让用户填的答案被静默丢弃，任务重新挂起，人以为是系统卡了。
        """
        self.deps.counter("mcp_replay_total")
        state = open_request_state(token, self.deps.request_state_key)
        prior = state.get("input")
        merged: Dict[str, Any] = dict(prior) if isinstance(prior, dict) else {}
        merged.update(arguments or {})
        responses = input_responses if isinstance(input_responses, dict) else {}
        if responses:
            merged["inputResponses"] = responses
            # 同时展开到顶层：handler 往往直接读 input["answer"] 而不是嵌套结构
            for key, value in responses.items():
                merged.setdefault(str(key), value)
        merged["_replay_of"] = state.get("taskId") or state.get("task_id") or ""
        merged["_replay_tool"] = tool
        return merged

    def seal_state(self, kind: str, payload: Dict[str, Any], task_id: str = "") -> str:
        """供 handler 构造 input_required 时使用（也导出给 runtime 用）。"""
        return seal_request_state(
            {"kind": kind, "taskId": task_id, "input": payload, "at": now_iso()},
            self.deps.request_state_key,
        )


def register(router: Any, deps: ServerDeps) -> McpAdapter:
    adapter = McpAdapter(deps)
    adapter.register(router)
    return adapter


__all__ = ["McpAdapter", "register", "QUICK_TOOL_SECONDS"]
