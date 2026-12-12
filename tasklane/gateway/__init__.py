"""tasklane 网关层（gateway）。

这一层把「契约（contract）+ 持久化（store）+ 运行时（runtime）」暴露成三种线上形态：

  * **MCP Tasks 扩展**（``io.modelcontextprotocol/tasks``）：``POST /rpc``，
    ``initialize`` / ``tools/list`` / ``tools/call`` / ``tasks/get`` 轮询；
  * **A2A v1.0**：``POST /a2a``（``message/send`` / ``tasks/get`` / ``message/stream``）
    以及 ``GET /.well-known/agent-card.json`` 的服务发现；
  * **运维面**：``GET /healthz``、``GET /metrics``（Prometheus 文本）、
    ``GET /tasks/{id}/events``（SSE 增量事件流）。

分层意图（每一层只知道自己下面那层）::

    http.py    TCP / 请求生命周期 / 认证 / 限流 / 错误映射  ← 唯一懂 HTTP 的模块
      └ router.py  路径 -> handler 的表
          └ mcp.py / a2a.py  协议语义（信封、状态词汇表、Part 契约）
              └ rpc.py     方法表 + 能力门控 + 运行时桥
                  └ jsonrpc.py / errors.py / auth.py / sse.py / agentcard.py

零依赖、纯标准库。``ThreadingHTTPServer`` 保证并发，SSE 的客户端断开
在 sse.py 里被安静吞掉（否则日志会被断连堆栈淹没）。
"""

from __future__ import annotations

from .agentcard import (
    AGENT_CARD_PATH,
    build_card,
    card_for,
    card_from_registry,
    sign_card,
    verify_card,
)
from .auth import (
    ANONYMOUS,
    Principal,
    RateLimiter,
    TokenVerifier,
    build_verifier,
    parse_bearer,
    require_scope,
)
from .errors import classify, to_http, to_rpc
from .http import ApiHandler, ApiServer, Gateway
from .jsonrpc import (
    CAPABILITY_MISSING,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    TASK_CONFLICT,
    TASK_NOT_FOUND,
    JsonRpcError,
    err,
    notification,
    ok,
)
from .mcp import McpAdapter, QUICK_TOOL_SECONDS
from .a2a import A2aAdapter
from .rpc import RequestContext, Router, ServerDeps, dispatch_batch
from .router import HttpResponse, HttpRouter, Route, register_defaults
from .serve import serve
from .sse import SSEStream, SSEWriter, stream_task_events

__all__ = [
    # 装配
    "Gateway",
    "ApiServer",
    "ApiHandler",
    "serve",
    "ServerDeps",
    # 路由
    "HttpRouter",
    "Route",
    "HttpResponse",
    "register_defaults",
    # JSON-RPC
    "Router",
    "RequestContext",
    "dispatch_batch",
    "JsonRpcError",
    "ok",
    "err",
    "notification",
    "PARSE_ERROR",
    "INVALID_REQUEST",
    "METHOD_NOT_FOUND",
    "INVALID_PARAMS",
    "INTERNAL_ERROR",
    "CAPABILITY_MISSING",
    "TASK_NOT_FOUND",
    "TASK_CONFLICT",
    # 协议适配
    "McpAdapter",
    "A2aAdapter",
    "QUICK_TOOL_SECONDS",
    # Agent Card
    "AGENT_CARD_PATH",
    "build_card",
    "sign_card",
    "verify_card",
    "card_from_registry",
    "card_for",
    # 认证
    "Principal",
    "ANONYMOUS",
    "TokenVerifier",
    "build_verifier",
    "parse_bearer",
    "require_scope",
    "RateLimiter",
    # 错误
    "classify",
    "to_http",
    "to_rpc",
    # SSE
    "SSEWriter",
    "SSEStream",
    "stream_task_events",
]
