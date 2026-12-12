"""HTTP 服务：请求处理、并发模型、网关装配。

**为什么必须是 ThreadingHTTPServer：**

单线程 ``HTTPServer`` 处理一个请求时，其它连接全在 accept 队列里排队。
本项目的端点里有一个"永远不结束"的：``GET /tasks/{id}/events``（SSE 长连接，
最长能挂 60 秒）。单线程下一旦有一个客户端订阅事件流，``/rpc`` 立刻不可用
——这是最容易被忽略的可用性事故（压测时用单连接测不出来，上线第一个订阅者就到了）。

线程模型选择：
  * 每请求一线程（``ThreadingMixIn``）+ ``daemon_threads = True``；
  * 共享的 Database 自带 RLock（store 层已按"单连接 + 可重入锁"设计），
    所以不需要额外的连接池；
  * daemon 线程保证进程退出时不会被卡住的 SSE 线程拖住（否则 Ctrl-C 要按三次）。

**为什么网关是"装配层"而不是"框架"：**
``Gateway`` 只做三件事：把 deps 拼起来、把两个 JSON-RPC 方法表挂到路径上、
起 TCP 服务。业务全部在 mcp.py / a2a.py 里。这样"起一个只处理 A2A 的网关"
或"在测试里只测某个 handler"都不需要绕过一堆框架代码。
"""

from __future__ import annotations

import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple

from tasklane.contract import SpecError

from . import a2a as a2a_adapter
from . import mcp as mcp_adapter
from .auth import ANONYMOUS, Principal, RateLimiter, build_verifier, parse_bearer
from .errors import to_http
from .jsonrpc import JsonRpcError, dumps
from .rpc import DEFAULT_CONFIG, RequestContext, Router, ServerDeps
from .router import HttpResponse, HttpRouter, parse_query, register_defaults
from .sse import SSEStream, SSEWriter, format_event

# 匿名可读的端点：探活与指标是给"进程外的编排系统"看的，它们不会带 token。
# Agent Card 是发现入口（A2A 要求可公开拉取），也放行。
_PUBLIC_PATHS = frozenset({"/healthz", "/metrics", "/.well-known/agent-card.json"})


def _structured_log(line: str) -> None:
    """写一行结构化日志到 stderr。

    为什么不用 logging 模块：本项目宣称零依赖、单文件，日志需求只有"按行可 grep"，
    引入 logging 的 handler/formatter 配置反而让"库会不会改我的 root logger"
    成为使用方的顾虑。直接写 stderr 最可预测——进程管理器会把它收走。
    """
    try:
        sys.stderr.write(line.rstrip("\n") + "\n")
        sys.stderr.flush()
    except Exception:  # noqa: BLE001 - 日志失败绝不能影响请求
        pass


class ApiHandler(BaseHTTPRequestHandler):
    """单个请求的处理者。

    ``BaseHTTPRequestHandler`` 会为每个连接创建一个实例，因此实例属性天然是
    "请求级"的（不会跨请求串号）——这点是安全的，但要注意：
    **连接可能被复用**（HTTP/1.1 keep-alive），所以任何缓存在 self 上的状态
    都必须在每次 ``handle_one_request`` 时重置。这里只缓存了 trace_id，且每请求重设。
    """

    server_version = "tasklane/1.0"
    sys_version = ""
    protocol_version = "HTTP/1.1"  # 必须配准确的 Content-Length，见 _send_json

    # ---------------------------------------------------------------- 入口
    def do_GET(self) -> None:  # noqa: N802 - http.server 约定
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._handle("DELETE")

    def do_PUT(self) -> None:  # noqa: N802
        self._handle("PUT")

    def do_HEAD(self) -> None:  # noqa: N802
        # HEAD 与 GET 同路由，但只回头部（健康检查探针常用它）
        self._handle("GET", head_only=True)

    def do_OPTIONS(self) -> None:  # noqa: N802
        """预检请求：CORS 必须应答，否则浏览器端一切请求都失败。"""
        origin = getattr(self.server, "cors_origin", None)
        headers = {}
        if origin:
            headers.update(self._cors_headers(origin))
            headers["Access-Control-Allow-Methods"] = "GET, POST, DELETE, PUT, OPTIONS"
            headers["Access-Control-Allow-Headers"] = (
                "Content-Type, Authorization, Mcp-Session-Id, Last-Event-ID"
            )
            headers["Access-Control-Max-Age"] = "600"
        self._send_raw(204, b"", headers, content_type=None)

    # ---------------------------------------------------------------- 分发
    def _handle(self, method: str, head_only: bool = False) -> None:
        started = time.time()
        router: HttpRouter = self.server.router  # type: ignore[attr-defined]
        deps: ServerDeps = self.server.deps  # type: ignore[attr-defined]
        path, query = parse_query(self.path)

        trace_id = self.headers.get("X-Trace-Id") or ""
        if not trace_id:
            # 没带就自己生成：排障时"这一行日志属于哪个请求"是最常用的问题
            from tasklane.contract import new_trace_id

            trace_id = new_trace_id()
        self._trace_id = trace_id
        ctx = RequestContext(
            headers={k.lower(): v for k, v in self.headers.items()},
            trace_id=trace_id,
            server_caps=deps.server_caps,
            transport="http",
        )
        status = 500
        streamed = False
        try:
            handler, params = router.match(method, path)
            if handler is None:
                allowed = router.allowed(path)
                if allowed:
                    status = 405
                    body = {
                        "error": {
                            "code": "METHOD_NOT_ALLOWED",
                            "message": "{0} 不允许 {1}".format(path, method),
                            "data": {"allow": allowed},
                        }
                    }
                    self._send_json(status, body, extra_headers={"Allow": ", ".join(allowed)})
                else:
                    status = 404
                    self._send_json(
                        404,
                        {
                            "error": {
                                "code": "NOT_FOUND",
                                "message": "未知路径：{0}".format(path),
                            }
                        },
                    )
                return

            # ---- 身份 ----
            # 探活/指标/Agent Card 必须匿名可读：负载均衡器与 k8s probe 不会带
            # Bearer token，把它们也要求鉴权等于让编排系统永久判死。
            public = path in _PUBLIC_PATHS
            principal = self._principal(allow_anonymous=public)
            ctx.principal = principal
            ctx.request_id = self.headers.get("X-Request-Id")

            # 需要认证的端点不接受匿名：即使 anonymous_allowed=True 也一样，
            # 否则 "开发模式允许匿名" 会顺带把事件流也敞开。
            # 但**没有配置任何 token 时**不能硬拦：那时不存在"合法身份"，
            # 一律 401 等于把这个端点做成永久不可用（本地单机部署必然踩到）。
            # 所以只有装配了 verifier 才真正要求身份。
            has_verifier = getattr(self.server, "verifier", None) is not None
            if router.auth_required(method, path) and has_verifier and principal.anonymous:
                raise SpecError("该端点需要认证", code="UNAUTHORIZED")

            # ---- 限流 ----
            limiter = getattr(self.server, "rate_limiter", None)
            if limiter is not None and method in ("POST", "DELETE", "PUT"):
                key = principal.subject if not principal.anonymous else self._client_ip()
                if not limiter.allow(key):
                    status = 429
                    retry_after = limiter.retry_after(key)
                    self._send_json(
                        429,
                        {
                            "error": {
                                "code": "RATE_LIMITED",
                                "message": "请求过于频繁，请稍后重试",
                                "data": {"retryAfterSec": round(retry_after, 2)},
                            }
                        },
                        extra_headers={"Retry-After": "{0:.0f}".format(max(1.0, retry_after))},
                    )
                    return

            result = handler(self, params, query, ctx)

            if isinstance(result, SSEStream):
                streamed = True
                status = result.status
                self._stream(result, ctx)
                return
            if isinstance(result, HttpResponse):
                status = result.status
                if result.raw is not None:
                    self._send_raw(
                        result.status,
                        result.raw,
                        result.headers,
                        content_type=result.content_type,
                        head_only=head_only,
                    )
                else:
                    self._send_json(result.status, result.body, extra_headers=result.headers, head_only=head_only)
                return
            # 兜底：handler 直接返回 dict
            status = 200
            self._send_json(200, result, head_only=head_only)

        except Exception as exc:  # noqa: BLE001 - 所有异常统一走映射层
            # 统一错误映射：所有异常都必须经过 errors.to_http，否则同一种错误
            # 会在不同端点上出现不同的状态码，客户端无法统一处理
            try:
                status, payload = to_http(exc)
            except Exception:  # noqa: BLE001 - 映射层自身出错也不能挂掉连接
                status, payload = 500, {"error": {"code": "INTERNAL_ERROR", "message": str(exc)}}
            if status >= 500:
                _structured_log(
                    '{{"ts":"{0}","level":"error","msg":"unhandled","path":"{1}","err":"{2}"}}'.format(
                        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                        _json_escape(path),
                        _json_escape(str(exc)),
                    )
                )
            if not streamed:
                # 413 必须强关连接：body 没读完，keep-alive 会把残留字节当成下一个请求
                force_close = status == 413
                self._send_json(status, payload, force_close=force_close)
        finally:
            elapsed_ms = (time.time() - started) * 1000.0
            self._log(status, method, path, elapsed_ms, ctx)

    # ---------------------------------------------------------------- 认证
    def _principal(self, allow_anonymous: bool = False) -> Principal:
        verifier = getattr(self.server, "verifier", None)
        token = parse_bearer(self.headers)
        if verifier is None:
            # 没配校验器：开发模式。带 token 就当作"已认证的本地用户"，
            # 便于本地调试 require_scope 的分支。
            if token:
                return Principal(subject="dev", scopes=("tasks:*",), tenant="default")
            return ANONYMOUS
        if token is None:
            # 公开端点（探活/指标/card）永远放行；其余看 anonymous_allowed
            if allow_anonymous or getattr(self.server, "anonymous_allowed", True):
                return ANONYMOUS
            raise SpecError("缺少 Authorization: Bearer", code="UNAUTHORIZED")
        return verifier.verify(token)

    def _client_ip(self) -> str:
        try:
            return str(self.client_address[0])
        except Exception:  # noqa: BLE001
            return "unknown"

    # ---------------------------------------------------------------- 响应
    def _cors_headers(self, origin: str) -> Dict[str, str]:
        return {
            "Access-Control-Allow-Origin": origin,
            "Access-Control-Expose-Headers": "X-Trace-Id, X-Request-Id",
        }

    def _base_headers(self, content_type: Optional[str]) -> Dict[str, str]:
        headers: Dict[str, str] = {}
        origin = getattr(self.server, "cors_origin", None)
        if origin:
            headers.update(self._cors_headers(origin))
        if content_type:
            headers["Content-Type"] = content_type
        headers["X-Content-Type-Options"] = "nosniff"
        if getattr(self, "_trace_id", ""):
            headers["X-Trace-Id"] = self._trace_id
        return headers

    def _send_json(
        self,
        status: int,
        obj: Any,
        extra_headers: Optional[Dict[str, str]] = None,
        head_only: bool = False,
        force_close: bool = False,
    ) -> None:
        try:
            payload = dumps(obj)
        except (TypeError, ValueError) as exc:
            # 不可序列化的响应体：宁可回 500 也不要发一半
            status = 500
            payload = dumps({"error": {"code": "SERIALIZATION_ERROR", "message": str(exc)}})
        headers = dict(extra_headers or {})
        self._send_raw(
            status,
            payload,
            headers,
            content_type="application/json; charset=utf-8",
            head_only=head_only,
            force_close=force_close,
        )

    def _send_raw(
        self,
        status: int,
        payload: bytes,
        extra_headers: Optional[Dict[str, str]] = None,
        content_type: Optional[str] = "application/json; charset=utf-8",
        head_only: bool = False,
        force_close: bool = False,
    ) -> None:
        """写完整响应。

        Content-Length 必须精确：HTTP/1.1 keep-alive 下没有 Content-Length
        客户端会一直等（直到超时），表现为"服务端看起来没响应"。
        """
        try:
            self.send_response(int(status))
            for key, value in self._base_headers(content_type).items():
                self.send_header(key, value)
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            if force_close:
                self.close_connection = True
                self.send_header("Connection", "close")
            self.end_headers()
            if not head_only and payload:
                self.wfile.write(payload)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            # 客户端提前走了：不是错误，静默结束即可（否则日志全是噪音）
            self.close_connection = True

    def _stream(self, stream: SSEStream, ctx: RequestContext) -> None:
        """接管连接推送 SSE。"""
        try:
            self.send_response(int(stream.status or 200))
            headers = self._base_headers("text/event-stream; charset=utf-8")
            headers["Cache-Control"] = "no-cache, no-transform"
            headers["Connection"] = "keep-alive"
            # 关闭 Nginx 缓冲：否则事件会被攒到缓冲区满才下发，客户端看起来"不实时"
            headers["X-Accel-Buffering"] = "no"
            for key, value in headers.items():
                self.send_header(key, value)
            for key, value in (stream.headers or {}).items():
                self.send_header(key, value)
            # SSE 没有 Content-Length：用 chunked 之外的方式结束——直接关连接
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True
            return

        writer = SSEWriter(self.wfile)
        writer.send_retry(3000)
        try:
            for item in stream.iterator():
                if writer.closed:
                    break
                if isinstance(item, dict):
                    ok = writer.send_event(
                        str(item.get("event") or "message"),
                        item.get("data"),
                        item.get("id"),
                    )
                else:
                    ok = writer._write(format_event("message", item))  # noqa: SLF001 - 内部路径
                if not ok:
                    break
        except GeneratorExit:
            # 生成器被关闭（客户端断开）：正常结束路径
            pass
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass
        finally:
            writer.close()
            # SSE 用 keep-alive 无意义：没有边界的事件流只能靠关连接通知结束
            self.close_connection = True

    # ---------------------------------------------------------------- 日志
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        """重写默认日志。

        ``BaseHTTPRequestHandler`` 默认会把 ``127.0.0.1 - - [date] "GET / HTTP/1.1" 200 -``
        直接写 stderr，格式不稳定、无法按字段检索，并且在我们已经统一记录
        请求日志的情况下会**重复两遍**。所以把默认实现降级成 debug 级别的一条
        （默认丢弃），真正的访问日志由 ``_log`` 结构化输出。
        """
        return

    def log_error(self, fmt: str, *args: Any) -> None:  # noqa: A003
        _structured_log(
            '{{"ts":"{0}","level":"warn","msg":"{1}"}}'.format(
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                _json_escape(fmt.format(*args) if args else str(fmt)),
            )
        )

    def _log(self, status: int, method: str, path: str, elapsed_ms: float, ctx: RequestContext) -> None:
        subject = getattr(ctx.principal, "subject", "") or "-"
        level = "info" if status < 500 else "error"
        _structured_log(
            '{{"ts":"{0}","level":"{1}","method":"{2}","path":"{3}","status":{4},'
            '"ms":{5:.1f},"subject":"{6}","trace":"{7}"}}'.format(
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                level,
                method,
                _json_escape(path),
                int(status),
                elapsed_ms,
                _json_escape(subject),
                _json_escape(getattr(ctx, "trace_id", "") or ""),
            )
        )


def _json_escape(text: str) -> str:
    """日志字段转义：日志是"一行一条"的，引号/换行必须转掉，否则会破坏解析。"""
    return (
        str(text)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )


class ApiServer(ThreadingHTTPServer):
    """多线程 HTTP 服务。

    ``allow_reuse_address``：重启时不必等 TIME_WAIT 过去（本地开发体验问题，
    但也是"部署脚本连跑两次就报 address in use"的根因）。
    ``daemon_threads``：见模块注释——不设它，Ctrl-C 会被挂住的 SSE 连接拖死。
    """

    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128  # 默认 5 太小：突发连接会被内核直接拒绝

    def __init__(
        self,
        address: Tuple[str, int],
        router: HttpRouter,
        deps: ServerDeps,
        verifier: Any = None,
        rate_limiter: Any = None,
        cors_origin: Optional[str] = None,
        anonymous_allowed: bool = True,
    ) -> None:
        self.router = router
        self.deps = deps
        self.verifier = verifier
        self.rate_limiter = rate_limiter
        self.cors_origin = cors_origin
        self.anonymous_allowed = bool(anonymous_allowed)
        super().__init__(address, ApiHandler)

    @property
    def port(self) -> int:
        return int(self.server_address[1])

    @property
    def url(self) -> str:
        host, port = self.server_address[0], self.server_address[1]
        shown = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
        return "http://{0}:{1}".format(shown, port)

    def handle_error(self, request: Any, client_address: Any) -> None:
        """连接级异常：只记一行，不打印完整堆栈。

        默认实现会 ``traceback.print_exc()``——客户端随便断连就能刷满日志，
        真正的故障反而被埋掉。
        """
        import sys as _sys

        exc = _sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        _structured_log(
            '{{"ts":"{0}","level":"warn","msg":"connection_error","peer":"{1}","err":"{2}"}}'.format(
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                _json_escape(str(client_address)),
                _json_escape(str(exc)),
            )
        )


class Gateway:
    """网关装配层。

    用法::

        gw = Gateway(store, registry, supervisor, {"port": 8787})
        gw.build_app()          # 绑定端口（port=0 时自动分配）
        print(gw.url)
        gw.serve_forever()      # 阻塞；或 gw.start_background() 后自己管理
    """

    def __init__(
        self,
        store: Any = None,
        registry: Any = None,
        supervisor: Any = None,
        config: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.config: Dict[str, Any] = dict(DEFAULT_CONFIG)
        # 记录"调用方到底有没有显式指定"：DEFAULT_CONFIG 里 anonymous_allowed 已经是
        # True，合并之后就分不清"默认打开"和"作者要求打开"了，而这两者的安全含义完全相反。
        self._anonymous_explicit = "anonymous_allowed" in (config or {})
        self.config.update(config or {})
        self.deps = ServerDeps(
            store=store, registry=registry, supervisor=supervisor, config=self.config
        )

        # MCP 与 A2A 各有自己的方法表（两边都有 tasks/get，但返回结构不同）
        self.rpc_router = Router(server_caps=self.deps.server_caps)
        self.a2a_router = Router(server_caps=self.deps.server_caps)
        self.mcp = mcp_adapter.register(self.rpc_router, self.deps)
        self.a2a = a2a_adapter.register(self.a2a_router, self.deps)

        self.router = HttpRouter()
        register_defaults(self.router, self.deps, self.rpc_router, self.a2a_router)

        tokens = self.config.get("tokens") or {}
        self.verifier = build_verifier(tokens) if tokens else None
        limiter_cfg = self.config.get("rate_limit")
        self.rate_limiter = None
        if isinstance(limiter_cfg, dict):
            self.rate_limiter = RateLimiter(
                rate=float(limiter_cfg.get("rate", 20.0)),
                burst=int(limiter_cfg.get("burst", 40)),
            )
        self._server: Optional[ApiServer] = None
        self._thread: Optional[threading.Thread] = None

    # ---------------------------------------------------------------- 生命周期
    def build_app(self) -> ApiServer:
        """绑定端口并返回 server。

        端口 0 表示"让内核分配"——这是测试里唯一可靠的并发安全做法
        （硬编码 8787 在 CI 上必然互撞，再被当成 flaky 忽略掉）。
        绑定后从 ``server_address[1]`` 回读真实端口。
        """
        if self._server is not None:
            return self._server
        host = str(self.config.get("host") or "127.0.0.1")
        port = int(self.config.get("port") or 0)
        # 安全默认：一旦配置了 token（= 这是个正经部署），匿名就必须显式开启。
        # 反过来"配了 token 却还放匿名进来"是配置事故里最常见的一种：
        # 管理员以为已经收紧了，实际任何人都能调。显式写 anonymous_allowed 可覆盖。
        if self._anonymous_explicit:
            anonymous_allowed = bool(self.config.get("anonymous_allowed"))
        else:
            anonymous_allowed = not bool(self.config.get("tokens"))
        server = ApiServer(
            (host, port),
            router=self.router,
            deps=self.deps,
            verifier=self.verifier,
            rate_limiter=self.rate_limiter,
            cors_origin=self.config.get("cors_origin"),
            anonymous_allowed=anonymous_allowed,
        )
        self._server = server
        # 回填真实端口，保证 url 与 agent card 里的地址一致
        self.deps.config["public_url"] = server.url
        return server

    @property
    def url(self) -> str:
        if self._server is not None:
            return self._server.url
        return str(self.config.get("public_url") or "http://127.0.0.1:8787")

    def serve_forever(self) -> None:
        server = self.build_app()
        _structured_log(
            '{{"ts":"{0}","level":"info","msg":"gateway listening","url":"{1}"}}'.format(
                time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), server.url
            )
        )
        try:
            server.serve_forever(poll_interval=0.2)
        finally:
            self.shutdown()

    def start_background(self) -> "Gateway":
        """后台线程起服务（CLI 的 serve 与测试用）。"""
        server = self.build_app()

        def run() -> None:
            try:
                server.serve_forever(poll_interval=0.2)
            except Exception:  # noqa: BLE001
                pass

        self._thread = threading.Thread(target=run, name="tasklane-gateway", daemon=True)
        self._thread.start()
        return self

    def shutdown(self) -> None:
        server = self._server
        if server is None:
            return
        try:
            server.shutdown()
        except Exception:  # noqa: BLE001 - 已停止
            pass
        try:
            server.server_close()
        except Exception:  # noqa: BLE001
            pass
        self._server = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def close(self) -> None:
        self.shutdown()


__all__ = ["ApiHandler", "ApiServer", "Gateway"]
