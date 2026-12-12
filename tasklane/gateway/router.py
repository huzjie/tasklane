"""HTTP 路由（``BaseHTTPRequestHandler`` 之上的一层）。

**为什么不把路径判断写在 do_GET/do_POST 里：**

``http.server`` 的 handler 是"一个类处理所有请求"，逻辑一多就变成一坨 if/elif：
加一个端点要动三个方法（GET/POST/DELETE），漏改一处就是 405 或者走进了错误的
handler。把"路径 -> 函数"抽成表之后，端点声明变成一行 ``add()``，
而且可以在测试里直接对表做匹配断言，不用起服务。

**路由匹配的关键约定：**
  * pattern 里的 ``{id}`` 只匹配**单个**路径段（不含 ``/``）。
    允许贪心匹配会带来路径穿越风险（``/tasks/..%2f..%2fetc/passwd/events``）；
  * 匹配按注册顺序做，先注册的先命中——所以 ``/tasks/{id}/events`` 必须与
    ``/tasks/{id}`` 的注册顺序无关（它们的段数不同，天然不冲突）；
  * 命中路径但方法不对，返回 405 并带 ``Allow`` 头（而不是 404）：
    客户端据此知道"这个端点存在、只是方法用错了"，这是可自愈的信息。

**请求体上限为什么必须有：**
``Content-Length`` 是客户端说了算的数字。没有上限时，一个 ``Content-Length: 99999999999``
的请求会让 ``rfile.read(n)`` 直接申请 100GB —— 单进程几个连接就能把机器拖死
（这是最廉价的一种 DoS，甚至不需要攻击工具）。所以先看 Content-Length，
超限立刻回 413 并且**不读 body**；连接随之关闭（否则残留的 body 会被当作下一个请求）。
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

from tasklane.contract import NotFound, SpecError, is_terminal

from . import agentcard, sse
from .jsonrpc import PARSE_ERROR, JsonRpcError, parse as parse_single, parse_batch
from .rpc import (
    RequestContext,
    ServerDeps,
    dispatch_batch,
)

# 8 MB：够放一份带内联 base64 的产物（契约层默认内联上限 32KB，A2A 报文
# 通常远小于此），但远小于"能把进程内存打爆"的量级。
MAX_BODY = 8 * 1024 * 1024

# 一次 GET 事件流最多回多少历史事件（防止首连就拉几十万条）
EVENT_PAGE = 500


class HttpResponse:
    """handler 的统一返回类型。

    raw 用于非 JSON（Prometheus 文本、占位二进制）；body 是结构化 JSON。
    显式区分二者，避免"把 dict 当文本发出去"这种低级但难查的错。
    """

    __slots__ = ("status", "body", "raw", "headers", "content_type")

    def __init__(
        self,
        status: int = 200,
        body: Any = None,
        raw: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        content_type: str = "application/json; charset=utf-8",
    ) -> None:
        self.status = int(status)
        self.body = body
        self.raw = raw
        self.headers = dict(headers or {})
        self.content_type = content_type


class Route:
    """一条路由：方法 + 模式 + handler + 是否必须认证。"""

    __slots__ = ("method", "pattern", "handler", "auth_required", "regex", "names")

    def __init__(
        self,
        method: str,
        pattern: str,
        handler: Callable[..., Any],
        auth_required: bool = False,
    ) -> None:
        self.method = method.upper()
        self.pattern = pattern
        self.handler = handler
        self.auth_required = bool(auth_required)
        self.regex, self.names = _compile(pattern)

    def match(self, path: str) -> Optional[Dict[str, str]]:
        found = self.regex.match(path)
        if not found:
            return None
        return {
            name: unquote(value)
            for name, value in zip(self.names, found.groups())
        }

    def __repr__(self) -> str:
        return "Route({0} {1})".format(self.method, self.pattern)


def _compile(pattern: str) -> Tuple[re.Pattern, List[str]]:
    """把 ``/tasks/{id}/events`` 编译成正则。

    ``{id}`` 的捕获组用 ``[^/]+``：不允许跨段，也不允许空段（``//events`` 不该命中）。
    """
    text = "/" + str(pattern or "").strip("/")
    if text == "/":
        return re.compile(r"^/$"), []
    names: List[str] = []
    pieces: List[str] = []
    for segment in text.strip("/").split("/"):
        if segment.startswith("{") and segment.endswith("}"):
            names.append(segment[1:-1])
            pieces.append(r"([^/]+)")
        else:
            pieces.append(re.escape(segment))
    return re.compile("^/" + "/".join(pieces) + "$"), names


def parse_query(path: str) -> Tuple[str, Dict[str, List[str]]]:
    """拆出纯路径与查询参数。

    返回 ``(path, {key: [values]})``：值用列表保留重复键（``?state=a&state=b``），
    只取第一个会让"多选过滤"静默丢条件。
    """
    parts = urlsplit(path)
    query = parse_qs(parts.query, keep_blank_values=True)
    clean = parts.path or "/"
    # 去掉重复斜杠与结尾斜杠：/rpc/ 与 /rpc 是同一个端点
    if len(clean) > 1 and clean.endswith("/"):
        clean = clean.rstrip("/") or "/"
    return clean, query


def read_body(handler: Any, limit: int = MAX_BODY) -> bytes:
    """读请求体，超限抛 ``SpecError(code="BODY_TOO_LARGE")``（HTTP 413）。"""
    headers = getattr(handler, "headers", None)
    length_raw = None
    if headers is not None:
        length_raw = headers.get("Content-Length") or headers.get("content-length")
    if length_raw is None:
        # 没有 Content-Length：按 HTTP/1.1 语义就是没有 body。
        # 不支持 chunked（http.server 不解码它），客户端应带 Content-Length。
        return b""
    try:
        length = int(str(length_raw))
    except (TypeError, ValueError):
        raise SpecError("Content-Length 非法", detail={"value": str(length_raw)}, code="SPEC_ERROR")
    if length < 0:
        raise SpecError("Content-Length 不能为负", detail={"value": length}, code="SPEC_ERROR")
    if length > limit:
        # 不读 body：读进来就是把内存交给客户端支配（见模块注释）
        raise SpecError(
            "请求体超过上限",
            detail={"limit": limit, "contentLength": length},
            code="BODY_TOO_LARGE",
        )
    if length == 0:
        return b""
    body = handler.rfile.read(length)
    if body is None:
        return b""
    return bytes(body)


def read_json(handler: Any, limit: int = MAX_BODY) -> Any:
    """读并解析 JSON 请求体。

    空 body 返回 ``{}``：很多客户端（curl -X POST 不带 -d）会发空 body，
    报 PARSE_ERROR 会让"探活一下"变成一条告警。
    """
    raw = read_body(handler, limit)
    if not raw.strip():
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise JsonRpcError(PARSE_ERROR, "请求体不是 UTF-8：{0}".format(exc))
    except ValueError as exc:
        raise JsonRpcError(PARSE_ERROR, "请求体不是合法 JSON：{0}".format(exc))


class HttpRouter:
    """路由表。"""

    def __init__(self) -> None:
        self._routes: List[Route] = []

    def add(
        self,
        method: str,
        pattern: str,
        handler: Callable[..., Any],
        auth_required: bool = False,
    ) -> Route:
        route = Route(method, pattern, handler, auth_required)
        self._routes.append(route)
        return route

    def routes(self) -> List[Route]:
        return list(self._routes)

    def match(self, method: str, path: str) -> Tuple[Optional[Callable[..., Any]], Dict[str, str]]:
        """返回 ``(handler, params)``；没命中返回 ``(None, {})``。

        方法不匹配时也返回 None（而不是抛错），由 http 层区分 404 与 405 ——
        判定 405 需要知道"这个路径有哪些方法"，那是 allowed 的职责。
        """
        wanted = str(method or "GET").upper()
        for route in self._routes:
            if route.method != wanted:
                continue
            params = route.match(path)
            if params is not None:
                return route.handler, params
        return None, {}

    def allowed(self, path: str) -> List[str]:
        """该路径允许的方法列表（用于 405 的 Allow 头）。"""
        return sorted({r.method for r in self._routes if r.match(path) is not None})

    def auth_required(self, method: str, path: str) -> bool:
        wanted = str(method or "GET").upper()
        for route in self._routes:
            if route.method == wanted and route.match(path) is not None:
                return route.auth_required
        return False


# ---------------------------------------------------------------- 默认端点


def rpc_endpoint(deps: ServerDeps, rpc_router: Any) -> Callable[..., HttpResponse]:
    """``POST /rpc``：MCP / JSON-RPC 入口。"""

    def handler(req: Any, params: Dict[str, str], query: Dict[str, List[str]], ctx: RequestContext) -> HttpResponse:
        deps.counter("http_rpc_total")
        raw = read_body(req)
        if _is_batch(raw):
            # 批量：单条非法不拖垮整批，错误在 dispatch_batch 里被物化成响应项
            responses = dispatch_batch(rpc_router, parse_batch(raw), ctx)
            if not responses:
                # 全是通知：规范要求不回响应体
                return HttpResponse(status=204, raw=b"")
            return HttpResponse(body=responses)

        request = parse_single(raw)
        ctx.request_id = request.get("id")
        is_notification = isinstance(request, dict) and "id" not in request
        try:
            resp = rpc_router.dispatch(request, ctx)
        except Exception:  # noqa: BLE001
            # 通知即使出错也不回包（JSON-RPC 2.0 "MUST NOT reply"）：
            # 否则客户端会收到一个 id 为 null 的 error，与它的请求对不上。
            if is_notification:
                return HttpResponse(status=204, raw=b"")
            raise
        if resp is None:
            # 通知：JSON-RPC 规定不回响应体
            return HttpResponse(status=204, raw=b"")
        return HttpResponse(body=resp)

    return handler


def _is_batch(raw: bytes) -> bool:
    stripped = raw.strip()
    return bool(stripped) and stripped[:1] == b"["


def a2a_endpoint(deps: ServerDeps, a2a_router: Any) -> Callable[..., HttpResponse]:
    """``POST /a2a``：A2A 入口（同样是 JSON-RPC 2.0 信封）。"""

    def handler(req: Any, params: Dict[str, str], query: Dict[str, List[str]], ctx: RequestContext) -> Any:
        deps.counter("http_a2a_total")
        ctx.transport = "a2a"
        raw = read_body(req)
        request = parse_single(raw)
        ctx.request_id = request.get("id")
        result = a2a_router.dispatch(request, ctx)
        if result is None:
            return HttpResponse(status=204, raw=b"")
        # message/stream 与 tasks/resubscribe 返回的是延迟响应标记：
        # 一旦被包进 HttpResponse，它会被当成普通 JSON 序列化 → 500
        # （症状是 "Object of type SSEStream is not JSON serializable"）。
        if isinstance(result, sse.SSEStream):
            return result
        return HttpResponse(body=result)

    return handler


def agent_card_endpoint(deps: ServerDeps) -> Callable[..., HttpResponse]:
    def handler(req: Any, params: Dict[str, str], query: Dict[str, List[str]], ctx: RequestContext) -> HttpResponse:
        deps.counter("http_agent_card_total")
        cfg = deps.config or {}
        key = cfg.get("card_signing_key")
        card = agentcard.card_for(deps, key=str(key) if key else None)
        # Agent Card 允许被任意客户端拉取，但不应被中间缓存篡改后长期留存，
        # 所以给一个短缓存并声明 variant。
        return HttpResponse(
            body=card,
            headers={"Cache-Control": "public, max-age=60", "Vary": "Accept-Encoding"},
        )

    return handler


def healthz_endpoint(deps: ServerDeps) -> Callable[..., HttpResponse]:
    def handler(req: Any, params: Dict[str, str], query: Dict[str, List[str]], ctx: RequestContext) -> HttpResponse:
        started = time.time()
        db_ok = True
        detail: Dict[str, Any] = {}
        try:
            if deps.db is not None:
                conn = deps.db.connect()
                conn.execute("SELECT 1").fetchone()
            if deps.tasks is not None:
                detail["states"] = deps.tasks.count_by_state()
        except Exception as exc:  # noqa: BLE001 - 健康检查自己绝不能 500
            db_ok = False
            detail["error"] = str(exc)
        payload = {
            "status": "ok" if db_ok else "degraded",
            "uptimeSec": round(time.time() - getattr(deps, "started_at", time.time()), 3),
            "version": str((deps.config or {}).get("version") or "1.0.0"),
            "tasks": detail.pop("states", {}),
            "checkMs": round((time.time() - started) * 1000, 3),
        }
        payload.update(detail)
        return HttpResponse(status=200 if db_ok else 503, body=payload)

    return handler


def metrics_endpoint(deps: ServerDeps) -> Callable[..., HttpResponse]:
    """Prometheus 文本格式（text/plain; version=0.0.4）。"""

    def handler(req: Any, params: Dict[str, str], query: Dict[str, List[str]], ctx: RequestContext) -> HttpResponse:
        lines: List[str] = [
            "# HELP tasklane_tasks 任务数（按状态）",
            "# TYPE tasklane_tasks gauge",
        ]
        counts: Dict[str, int] = {}
        try:
            if deps.tasks is not None:
                counts = deps.tasks.count_by_state()
        except Exception:  # noqa: BLE001 - 指标接口永远不该 500
            counts = {}
        for state, value in sorted(counts.items()):
            lines.append('tasklane_tasks{{state="{0}"}} {1}'.format(state, int(value)))
        lines.append("# HELP tasklane_uptime_seconds 进程启动时长")
        lines.append("# TYPE tasklane_uptime_seconds gauge")
        lines.append(
            "tasklane_uptime_seconds {0:.3f}".format(
                time.time() - getattr(deps, "started_at", time.time())
            )
        )
        lines.append("# HELP tasklane_events_total 网关内计数（按名字）")
        lines.append("# TYPE tasklane_events_total counter")
        for key, value in sorted(deps.counters().items()):
            safe = re.sub(r"[^a-zA-Z0-9_]", "_", str(key))
            lines.append("tasklane_events_total{{name=\"{0}\"}} {1}".format(safe, int(value)))
        text = "\n".join(lines) + "\n"
        return HttpResponse(
            raw=text.encode("utf-8"), content_type="text/plain; version=0.0.4; charset=utf-8"
        )

    return handler


def task_events_endpoint(deps: ServerDeps) -> Callable[..., Any]:
    """``GET /tasks/{id}/events``：通用 SSE 事件流。"""

    def handler(req: Any, params: Dict[str, str], query: Dict[str, List[str]], ctx: RequestContext) -> Any:
        deps.counter("http_task_events_total")
        task_id = str(params.get("id") or "")
        if deps.tasks is None:
            raise SpecError("未装配 TaskRepo", code="STORE_ERROR")
        view = deps.tasks.try_get(task_id)
        if view is None:
            raise NotFound("任务不存在：{0}".format(task_id), detail={"taskId": task_id})

        since_raw = (query.get("since") or ["0"])[0]
        try:
            since = int(since_raw or 0)
        except (TypeError, ValueError):
            since = 0
        cfg = deps.config or {}
        poll = float(cfg.get("sse_poll") or 0.3)
        idle = float(cfg.get("sse_idle_timeout") or 60.0)

        def generate() -> Any:
            yield {
                "event": "task",
                "data": {
                    "taskId": view.task_id,
                    "state": getattr(view.state, "value", str(view.state)),
                    "kind": getattr(view, "kind", ""),
                },
            }
            if is_terminal(view.state) and since <= 0:
                yield {"event": "end", "data": {"taskId": task_id}}
                return
            for row in sse.stream_task_events(
                deps.events,
                task_id,
                since_seq=since,
                poll=poll,
                idle_timeout=idle,
                task_repo=deps.tasks,
            ):
                yield {
                    "event": "task-event",
                    "data": row,
                    "id": str(row.get("seq") or ""),
                }
            yield {"event": "end", "data": {"taskId": task_id}}

        return sse.SSEStream(generate)

    return handler


def register_defaults(
    router: HttpRouter,
    deps: ServerDeps,
    rpc_router: Any = None,
    a2a_router: Any = None,
) -> HttpRouter:
    """注册全部默认端点。

    ``/rpc`` 与 ``/a2a`` 各挂一个独立的 JSON-RPC 方法表（见 a2a.py 的说明），
    这里只负责把它们接到 HTTP 路径上。
    """
    if rpc_router is not None:
        router.add("POST", "/rpc", rpc_endpoint(deps, rpc_router))
    if a2a_router is not None:
        router.add("POST", "/a2a", a2a_endpoint(deps, a2a_router))
    router.add("GET", agentcard.AGENT_CARD_PATH, agent_card_endpoint(deps))
    router.add("GET", "/healthz", healthz_endpoint(deps))
    router.add("GET", "/metrics", metrics_endpoint(deps))
    # 事件流包含任务详情，必须认证（本地开发默认允许匿名，但生产必须关）
    router.add("GET", "/tasks/{id}/events", task_events_endpoint(deps), auth_required=True)
    return router


__all__ = [
    "MAX_BODY",
    "HttpResponse",
    "Route",
    "HttpRouter",
    "parse_query",
    "read_body",
    "read_json",
    "register_defaults",
    "rpc_endpoint",
    "a2a_endpoint",
    "agent_card_endpoint",
    "healthz_endpoint",
    "metrics_endpoint",
    "task_events_endpoint",
]
