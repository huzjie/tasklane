"""A2A v1.0 语义适配。

**和 MCP 的根本差别，决定了这里为什么不能复用 mcp.py：**

  * MCP 是"工具调用 + 任务句柄"，一次调用对应用户的一个明确动作；
  * A2A 是"代理间委派"，消息是**对话**：同一个 ``contextId`` 下会有多次委派，
    每次委派是一个独立的 ``taskId``。所以要严格区分这两个 id：
      - ``contextId``：会话（可以跨多次任务存活，客户端用它拼多轮上下文）；
      - ``taskId``：单次委派（生命周期止于终态）。
    把两者混用会导致"第二轮消息覆盖第一轮任务"，这在多轮代理协作里是灾难性的。

**v1.0 相对 v0.3 的两个破坏性变更，混用直接互操作失败：**

  1. 任务状态改成 SCREAMING_SNAKE_CASE（``TASK_STATE_WORKING``）。
     v0.3 的 ``working`` / ``completed`` 小写值在 v1.0 客户端里是**未知枚举**，
     多数实现会直接抛错而不是降级。注意 ``TASK_STATE_CANCELED`` 是**单 L**。
  2. Part 不再是多成员 + ``kind`` 判别符，而是 text/raw/url/data **四选一**。
     v0.3 客户端发 ``{"kind": "file", "file": {...}}`` 上来必须被 ``validate_part``
     拒掉（-32602），否则我们会按 v1.0 语义读出 null 然后回一个"空产物"，
     客户端以为成功了，实际什么都没交付。

**两种返回形态（Task / Message）**：A2A 允许同步完成时直接回 Message
（客户端拿内容就走，不必再查任务），异步时回 Task（客户端持有 taskId 轮询/订阅）。
客户端**必须两种都能接**——本实现按"是否产生了需要后台推进的工作"来选择。
"""

from __future__ import annotations

import json
from typing import Any, Dict, Generator, List, Optional
from urllib.parse import urlparse

from tasklane.contract import (
    A2aTaskState,
    Conflict,
    Message,
    NotFound,
    Part,
    SpecError,
    TasklaneError,
    TaskView,
    a2a_to_mcp,
    is_terminal,
    new_context_id,
    new_message_id,
    new_task_id,
    now_iso,
    parse_iso,
    validate_part,
)

from .jsonrpc import INVALID_PARAMS
from . import sse
from .rpc import (
    RequestContext,
    ServerDeps,
    execute_sync,
    find_spec,
    finish_completed,
    iter_specs,
    load_task,
    new_task_view,
    persist_task,
    should_task,
    submit_task,
    try_load_task,
)


def _state_value(state: Any) -> str:
    """状态 -> 线上字符串。**统一 SCREAMING_SNAKE_CASE**（v1.0 唯一合法形态）。"""
    if isinstance(state, A2aTaskState):
        return state.value
    return str(getattr(state, "value", state))


class A2aAdapter:
    """把 A2A 方法注册到（独立的）Router 上。

    为什么用独立 Router 而不是和 MCP 共用一个：两边都有 ``tasks/get``，
    但返回结构完全不同（Task 对象 vs MCP 信封）。共用一个方法表就必须在
    handler 里按 transport 分支，那是把"协议适配"重新塞回业务层。
    """

    def __init__(self, deps: ServerDeps) -> None:
        self.deps = deps

    # ------------------------------------------------------------------ 注册
    def register(self, router: Any) -> None:
        router.register("message/send", self.message_send)
        router.register("message/stream", self.message_stream)
        router.register("tasks/get", self.tasks_get)
        router.register("tasks/cancel", self.tasks_cancel)
        router.register("tasks/resubscribe", self.tasks_resubscribe)
        router.register("tasks/pushNotificationConfig/set", self.push_config_set)

    # ------------------------------------------------------------------ 消息
    def message_send(self, params: Dict[str, Any], ctx: RequestContext) -> Dict[str, Any]:
        deps = self.deps
        deps.counter("a2a_message_send_total")
        message = self._parse_message(params)
        task_ref = message.task_id or params.get("taskId") or params.get("id")

        if task_ref:
            view = self._existing_task(str(task_ref))
            if is_terminal(view.state):
                raise Conflict(
                    "任务已结束（{0}），请新建任务继续".format(_state_value(view.state)),
                    detail={"taskId": view.task_id, "state": _state_value(view.state)},
                )
            return self._resume(view, message)

        # 新委派：context 可复用，taskId 必须新建
        context_id = message.context_id or params.get("contextId") or new_context_id()
        text = message.text()
        kind = self._pick_kind(params, message)
        payload = self._payload_of(message, params, text)
        view = new_task_view(
            kind,
            payload,
            context_id=str(context_id),
            state=A2aTaskState.TASK_STATE_SUBMITTED,  # A2A 语义：先入队，worker 再置 working
            metadata={
                "source": "a2a/message/send",
                "messageId": message.message_id,
                "client": getattr(ctx.principal, "subject", ""),
                "parts": [p.to_dict() for p in message.parts],
            },
        )
        stored = persist_task(deps, view, actor="gateway/a2a")
        dispatched = submit_task(deps, stored)
        deps.counter("a2a_tasks_created_total")

        # A2A 允许两种返回形态：同步完成的直接回 Message（客户端拿内容就走），
        # 异步推进的回 Task（客户端持有 taskId 轮询/订阅）。选择依据是客户端
        # 显式要求 blocking 且该 handler 本来就够快（不做任务化）。
        # 这样"打个招呼"这类请求不必绕一圈任务表，而长任务也不会占死连接。
        if self._wants_blocking(params):
            message = self._try_blocking(stored, kind)
            if message is not None:
                return message

        if not dispatched:
            # 没有 worker 在线：保持 submitted，客户端会继续轮询/订阅。
            # 同一进程内同步跑完在本项目里是**禁止**的：message/send 语义是"委派"，
            # 同步跑会让长任务把 HTTP 连接占死（客户端超时后任务被误判失败）。
            pass
        return self._task_payload(stored)

    def message_stream(self, params: Dict[str, Any], ctx: RequestContext) -> Any:
        """流式发送：先发 Task 快照，再持续推状态更新，直到终态。"""
        deps = self.deps
        deps.counter("a2a_message_stream_total")
        message = self._parse_message(params)
        task_ref = message.task_id or params.get("taskId") or params.get("id")
        if task_ref:
            view = self._existing_task(str(task_ref))
        else:
            context_id = message.context_id or params.get("contextId") or new_context_id()
            view = new_task_view(
                self._pick_kind(params, message),
                self._payload_of(message, params, message.text()),
                context_id=str(context_id),
                state=A2aTaskState.TASK_STATE_SUBMITTED,
                metadata={"source": "a2a/message/stream"},
            )
            view = persist_task(deps, view, actor="gateway/a2a")
            submit_task(deps, view)

        since = int(params.get("sinceSeq") or 0)
        return sse.SSEStream(lambda: self._stream_generator(view.task_id, since))

    def tasks_get(self, params: Dict[str, Any], ctx: RequestContext) -> Dict[str, Any]:
        deps = self.deps
        deps.counter("a2a_tasks_get_total")
        view = self._existing_task(self._task_id_of(params))
        payload = self._task_payload(view)
        since = params.get("historyLength", params.get("sinceSeq"))
        if since is not None and deps.events is not None:
            try:
                limit = int(since)
            except (TypeError, ValueError):
                limit = 0
            events = deps.events.list_for_task(view.task_id, 0, limit=200)
            payload["history"] = [self._event_to_update(e) for e in events[-limit:]] if limit else []
        return payload

    def tasks_cancel(self, params: Dict[str, Any], ctx: RequestContext) -> Dict[str, Any]:
        deps = self.deps
        deps.counter("a2a_tasks_cancel_total")
        view = self._existing_task(self._task_id_of(params))
        if is_terminal(view.state):
            if view.state is A2aTaskState.TASK_STATE_CANCELED:
                return self._task_payload(view)  # 幂等
            raise Conflict(
                "任务已结束（{0}），无法取消".format(_state_value(view.state)),
                detail={"taskId": view.task_id},
            )
        updated = deps.tasks.transition(
            view.task_id, A2aTaskState.TASK_STATE_CANCELED, actor="gateway/a2a"
        )
        if deps.events is not None:
            deps.events.append(
                view.task_id,
                "canceled",
                from_state=view.state,
                to_state=A2aTaskState.TASK_STATE_CANCELED,
                message=str(params.get("reason") or "canceled via tasks/cancel"),
                actor="gateway/a2a",
            )
        return self._task_payload(updated)

    def tasks_resubscribe(self, params: Dict[str, Any], ctx: RequestContext) -> Any:
        """断线重连后重新订阅：从 ``Last-Event-ID`` 或 sinceSeq 续推。"""
        deps = self.deps
        deps.counter("a2a_resubscribe_total")
        view = self._existing_task(self._task_id_of(params))
        since = params.get("sinceSeq")
        if since is None:
            since = ctx.header("last-event-id", "0")
        try:
            since_seq = int(since or 0)
        except (TypeError, ValueError):
            since_seq = 0
        return sse.SSEStream(lambda: self._stream_generator(view.task_id, since_seq))

    def push_config_set(self, params: Dict[str, Any], ctx: RequestContext) -> Dict[str, Any]:
        """注册 webhook 配置。

        **本项目只存不推**：真正的推送必须由 worker/hooks 在状态迁移时触发，
        网关层如果自己起线程去 POST，会在网关重启时丢推送、也无法重试。
        这里把配置写进 ``tasks.metadata['pushNotificationConfigs']``，
        hooks 读到就按它推送（实现见 runtime 的 Hooks）。

        url 必须校验为绝对 http(s)：否则可以被塞进 ``file://`` 让对端读本地文件，
        或者 ``http://169.254.169.254`` 打云元数据接口（SSRF 的经典入口）。
        """
        deps = self.deps
        deps.counter("a2a_push_config_total")
        view = self._existing_task(self._task_id_of(params))
        cfg = params.get("pushNotificationConfig") or params.get("config") or {}
        if not isinstance(cfg, dict):
            raise SpecError("pushNotificationConfig 必须是对象", code="PART_CONTRACT")
        url = str(cfg.get("url") or "")
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise SpecError(
                "webhook url 必须是绝对 http/https 地址",
                detail={"url": url, "scheme": parsed.scheme},
                code="PART_CONTRACT",
            )
        entry = {
            "id": str(cfg.get("id") or new_message_id()),
            "url": url,
            "token": str(cfg.get("token") or ""),
            "authentication": cfg.get("authentication") or {},
            "createdAt": now_iso(),
        }
        metadata = dict(getattr(view, "metadata", None) or {})
        listed = list(metadata.get("pushNotificationConfigs") or [])
        # 同一个 id 视为更新：重复注册不该堆出多份，否则 hooks 会重复推送
        listed = [item for item in listed if item.get("id") != entry["id"]]
        listed.append(entry)
        metadata["pushNotificationConfigs"] = listed
        view.metadata = metadata
        deps.tasks.update(view)
        return {"taskId": view.task_id, "pushNotificationConfig": entry}

    # ------------------------------------------------------------------ 同步完成
    @staticmethod
    def _wants_blocking(params: Dict[str, Any]) -> bool:
        cfg = params.get("configuration")
        if isinstance(cfg, dict) and cfg.get("blocking"):
            return True
        return bool(params.get("blocking"))

    def _try_blocking(self, view: TaskView, kind: str) -> Optional[Dict[str, Any]]:
        """尝试同步跑完；只有"确实快"且成功完成时才回 Message，否则回 None（走 Task）。"""
        deps = self.deps
        spec = find_spec(deps.registry, kind)
        if spec is None:
            return None
        if should_task(spec, deps.quick_tool_seconds):
            # 有预算说明可能长跑：宁可回 Task 让客户端轮询，也不要把连接挂住
            return None
        try:
            result = execute_sync(deps, view, spec)
            # 收尾必须走状态机（submitted -> working -> completed），
            # 直接 submitted -> completed 是非法的，会被 assert_legal_transition 拦住
            refreshed = finish_completed(deps, view.task_id, result, actor="gateway/a2a")
        except TasklaneError as exc:
            if deps.tasks is not None:
                try:
                    deps.tasks.set_error(view.task_id, str(exc.code), exc.message)
                except TasklaneError:
                    pass
                try:
                    if view.state is A2aTaskState.TASK_STATE_SUBMITTED:
                        deps.tasks.transition(
                            view.task_id, A2aTaskState.TASK_STATE_WORKING, actor="gateway/a2a"
                        )
                    deps.tasks.transition(
                        view.task_id, A2aTaskState.TASK_STATE_FAILED, actor="gateway/a2a"
                    )
                except TasklaneError:
                    pass
            return None
        except Exception:  # noqa: BLE001 - handler 崩溃交给后台重试路径
            return None
        if refreshed is None or refreshed.state is not A2aTaskState.TASK_STATE_COMPLETED:
            return None
        deps.counter("a2a_blocking_completed_total")
        return self._message_payload(refreshed)

    def _message_payload(self, view: TaskView) -> Dict[str, Any]:
        """Agent 回复消息。

        A2A 里 Message 是"对话回合"的载体，不是"结果容器"：正文放 text part，
        结构化结果另放 ``output``（客户端按需取）。只塞 text 会让客户端必须
        再翻 Task 才能拿到数据；只塞 data 又会让纯对话客户端显示空白。
        """
        output = getattr(view, "output", None) or {}
        text = ""
        if isinstance(output, dict):
            candidate = output.get("text") or output.get("message") or output.get("summary")
            if candidate:
                text = str(candidate)
        if not text:
            text = json.dumps(output, ensure_ascii=False, default=str)[:2000]
        message = Message.of_text(
            "agent",
            text,
            task_id=view.task_id,
            context_id=view.context_id,
        )
        payload = message.to_dict()
        payload["kind"] = "message"  # 对象类型判别符：客户端据此走 message 分支
        payload["output"] = output
        return payload

    # ------------------------------------------------------------------ 内部
    def _task_id_of(self, params: Dict[str, Any]) -> str:
        for key in ("id", "taskId", "task_id"):
            value = params.get(key)
            if value:
                return str(value)
        raise SpecError("缺少任务 id", detail={"params": sorted(params)}, code="SPEC_ERROR")

    def _existing_task(self, task_id: str) -> TaskView:
        if self.deps.tasks is None:
            raise SpecError("未装配 TaskRepo，无法查询任务", code="STORE_ERROR")
        view = try_load_task(self.deps, str(task_id))
        if view is None:
            raise NotFound("任务不存在：{0}".format(task_id), detail={"taskId": task_id})
        return view

    def _parse_message(self, params: Dict[str, Any]) -> Message:
        """解析并**完整校验** Message（Part 走 validate_part）。"""
        raw = params.get("message")
        if not isinstance(raw, dict):
            raise SpecError(
                "message/send 需要 message 对象",
                detail={"params": sorted(params)},
                code="SPEC_ERROR",
            )
        parts_raw = raw.get("parts")
        if not isinstance(parts_raw, list) or not parts_raw:
            raise SpecError("message.parts 必须是非空数组", code="PART_CONTRACT")
        parts: List[Part] = []
        for index, item in enumerate(parts_raw):
            try:
                part = item if isinstance(item, Part) else Part.from_dict(item)
                validate_part(part)  # from_dict 已校验，这里显式再走一遍统一错误来源
            except SpecError as exc:
                # 把第几个 Part 出错带上：客户端发的 parts 可能几十个，
                # 只说"某个 Part 非法"等于没说
                detail = dict(getattr(exc, "detail", None) or {})
                detail["index"] = index
                raise SpecError(exc.message, detail=detail, code="PART_CONTRACT")
            parts.append(part)
        role = str(raw.get("role") or "user")
        created = raw.get("createdAt") or now_iso()
        return Message(
            message_id=str(raw.get("messageId") or raw.get("message_id") or new_message_id()),
            role=role,
            parts=tuple(parts),
            task_id=raw.get("taskId") or raw.get("task_id"),
            context_id=raw.get("contextId") or raw.get("context_id"),
            created_at=str(created),
            metadata=dict(raw.get("metadata") or {}),
        )

    def _pick_kind(self, params: Dict[str, Any], message: Message) -> str:
        """决定这次委派交给哪个 handler。

        优先级：显式参数 > 消息 metadata.skillId > 单 handler 时的唯一兜底。
        没有 skillId 时**不猜**：猜错方向（例如把"写周报"派给"跑测试"）比直接报错
        更难排查，所以退回 "default"，由 runtime 决定是否有 default handler。
        """
        for key in ("skillId", "skill", "kind"):
            value = params.get(key) or (message.metadata or {}).get(key)
            if value:
                return str(value)
        names = [name for name, _ in iter_specs(self.deps.registry)]
        if len(names) == 1:
            return names[0]
        return "default"

    def _payload_of(self, message: Message, params: Dict[str, Any], text: str) -> Dict[str, Any]:
        """把消息压成 handler 的输入。

        结构化优先：客户端若在 metadata 里给了 ``input``，就以它为准
        （A2A 的 message 是对话载体，不适合直接当业务参数）；
        否则把文本放进 ``prompt``，并保留原始 parts 以便 handler 自己解析附件。
        """
        meta = message.metadata or {}
        structured = meta.get("input") or params.get("input")
        payload: Dict[str, Any] = dict(structured) if isinstance(structured, dict) else {}
        if text and "prompt" not in payload:
            payload["prompt"] = text
        payload.setdefault("messageId", message.message_id)
        payload.setdefault("contextId", message.context_id or "")
        if meta.get("input") is None and params.get("input") is None:
            payload["parts"] = [p.to_dict() for p in message.parts]
        return payload

    def _resume(self, view: TaskView, message: Message) -> Dict[str, Any]:
        """已有任务收到新消息：把消息当作"补充输入"续跑。

        如果任务在暂停态（input_required / auth_required），必须显式迁回 WORKING
        并清掉挂起信息；否则 worker 看到 pending_input 会以为人还没回答，
        任务永远卡在等待里。
        """
        deps = self.deps
        prior_state = view.state
        payload = dict(getattr(view, "input", None) or {})
        text = message.text()
        if text:
            # 追加而不是覆盖：多轮对话的语义是累积（handler 自己按 messageId 去重）
            history = list(payload.get("history") or [])
            history.append({"messageId": message.message_id, "role": message.role, "text": text})
            payload["history"] = history
            payload["prompt"] = text
        payload["messageId"] = message.message_id

        view.input = payload
        view.updated_at = now_iso()
        deps.tasks.update(view)
        if deps.events is not None:
            deps.events.append(
                view.task_id,
                "input_received",
                from_state=prior_state,
                to_state=prior_state,
                message="收到新消息",
                data={"messageId": message.message_id, "role": message.role},
                actor="gateway/a2a",
            )

        if view.state in (
            A2aTaskState.TASK_STATE_INPUT_REQUIRED,
            A2aTaskState.TASK_STATE_AUTH_REQUIRED,
        ):
            deps.tasks.clear_pending_input(view.task_id)
            view = deps.tasks.transition(
                view.task_id, A2aTaskState.TASK_STATE_WORKING, actor="gateway/a2a"
            )
            submit_task(deps, view)
        deps.counter("a2a_resume_total")
        return self._task_payload(view)

    # ------------------------------------------------------------------ 序列化
    def _task_payload(self, view: TaskView) -> Dict[str, Any]:
        """Task 对象的线上形态。

        同时给 ``id`` 与 ``taskId``：v1.0 的 proto 字段是 ``id``，但大量 SDK 的
        JSON 绑定沿用了 ``taskId``；两个都写，客户端用哪个都能读到，
        而多写一个键对严格解析器的成本只是忽略它。
        """
        state = _state_value(getattr(view, "state", None))
        status: Dict[str, Any] = {"state": state, "timestamp": getattr(view, "updated_at", "") or now_iso()}
        error = getattr(view, "error", None)
        if isinstance(error, dict) and error.get("message"):
            status["message"] = str(error["message"])
        elif state == A2aTaskState.TASK_STATE_INPUT_REQUIRED.value and isinstance(
            getattr(view, "pending_input", None), dict
        ):
            status["message"] = str(view.pending_input.get("message") or "")

        payload = view.to_dict()
        payload.update(
            {
                "kind": "task",  # 对象类型判别符（客户端据此走 task 分支）
                "id": view.task_id,
                "status": status,
            }
        )
        # 内部字段不下发：客户端改不了它们，下发只会诱导客户端依赖实现细节
        for key in ("requestStateHash", "requestState", "leaseOwner", "leaseExpiresAt", "idemKey"):
            payload.pop(key, None)
        if not payload.get("history"):
            payload["history"] = []
        return payload

    def _event_to_update(self, event: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "status": {
                "state": event.get("to_state") or event.get("from_state") or "",
                "timestamp": event.get("at") or "",
                "message": event.get("message") or "",
            }
        }

    def _stream_generator(self, task_id: str, since_seq: int = 0) -> Generator[Dict[str, Any], None, None]:
        """SSE 事件生成器：先一条 task 快照，再逐条 status-update。

        http 层只认 ``{"event", "data", "id"}`` 三件套，所以这里把行数据翻译成
        A2A 的事件语义；不在 http 层做，是为了让 /tasks/{id}/events 这类
        "通用事件流"接口复用同一套行数据而不被协议细节污染。
        """
        deps = self.deps
        config = deps.config or {}
        poll = float(config.get("sse_poll") or 0.3)
        idle = float(config.get("sse_idle_timeout") or 60.0)
        try:
            view = load_task(deps, task_id)
        except TasklaneError:
            yield {"event": "error", "data": {"taskId": task_id, "message": "任务不存在"}}
            return
        yield {"event": "task", "data": self._task_payload(view)}
        if is_terminal(view.state) and since_seq <= 0:
            yield {"event": "end", "data": {"taskId": task_id, "state": _state_value(view.state)}}
            return

        last_state = _state_value(view.state)
        for row in sse.stream_task_events(
            deps.events,
            task_id,
            since_seq=since_seq,
            poll=poll,
            idle_timeout=idle,
            task_repo=deps.tasks,
        ):
            to_state = row.get("to_state") or last_state
            final = False
            try:
                final = is_terminal(to_state)
            except Exception:  # noqa: BLE001
                final = False
            last_state = to_state
            data = {
                "taskId": task_id,
                "contextId": getattr(view, "context_id", ""),
                "status": {
                    "state": to_state,
                    "timestamp": row.get("at") or now_iso(),
                    "message": row.get("message") or "",
                },
                "final": final,
                "seq": row.get("seq"),
            }
            yield {"event": "status-update", "data": data, "id": str(row.get("seq") or "")}
            if final:
                break
        yield {"event": "end", "data": {"taskId": task_id, "state": last_state}}


def register(router: Any, deps: ServerDeps) -> A2aAdapter:
    adapter = A2aAdapter(deps)
    adapter.register(router)
    return adapter


__all__ = ["A2aAdapter", "register"]
