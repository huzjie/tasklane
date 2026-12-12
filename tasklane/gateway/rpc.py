"""方法注册与分发，以及协议适配层共用的"运行时桥"。

**为什么需要"桥"（``*_spec`` / ``submit_task`` / ``execute_sync``）：**

gateway 依赖 runtime 的 Registry / Supervisor，但 gateway 不该假设它们的具体形状。
这里用 ``getattr`` + 候选方法名列表做适配，把所有"猜 API"的代码收敛到三个函数里：
  * ``iter_specs`` / ``find_spec``  —— 怎么从 Registry 里拿到 handler 定义；
  * ``submit_task``                —— 怎么把一个任务交给后台推进；
  * ``execute_sync``               —— 怎么同步跑完一个 handler。

这样即使 runtime 后续把 ``Registry.resolve`` 改名成 ``Registry.get``，
只需要改这一个文件，而不用在 MCP 与 A2A 两套协议里分别找。

**能力门控为什么在 Router 而不是 handler 里：**
``negotiate`` 需要"客户端声明"与"服务端实现"两侧信息，这两样只有分发层同时持有。
写在 handler 里就会出现"每个 handler 各自拼一遍 client_caps 解析逻辑"的重复，
而只要有一处写错，能力声明就形同虚设。
"""

from __future__ import annotations

import inspect
import json
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from tasklane.contract import (
    A2aTaskState,
    StoreError,
    TasklaneError,
    TaskView,
    negotiate,
    new_context_id,
    new_task_id,
    new_trace_id,
    now_iso,
)

from .jsonrpc import (
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    JsonRpcError,
    ok,
)

# ---------------------------------------------------------------- 上下文


class RequestContext:
    """单次请求的上下文：把"请求级"信息集中传递，而不是靠全局变量。

    一个进程里同时有多个 HTTP 线程在跑请求，用模块级全局存"当前 principal"
    在并发下必然串号——这是最经典的越权 bug 来源（A 用户请求里读到 B 的权限）。
    """

    __slots__ = (
        "request_id",
        "headers",
        "client_caps",
        "principal",
        "trace_id",
        "server_caps",
        "transport",
        "meta",
        "method",
    )

    def __init__(
        self,
        request_id: Any = None,
        headers: Optional[Dict[str, str]] = None,
        client_caps: Optional[Dict[str, Any]] = None,
        principal: Any = None,
        trace_id: str = "",
        server_caps: Optional[Dict[str, Any]] = None,
        transport: str = "jsonrpc",
        meta: Optional[Dict[str, Any]] = None,
        method: str = "",
    ) -> None:
        self.request_id = request_id
        # header 名统一小写：HTTP 大小写不敏感，混着存会让 .get() 到处漏
        self.headers = {str(k).lower(): v for k, v in (headers or {}).items()}
        self.client_caps = dict(client_caps or {})
        self.principal = principal
        self.trace_id = trace_id or ""
        self.server_caps = dict(server_caps or {})
        self.transport = transport
        self.meta = dict(meta or {})
        self.method = method

    def header(self, name: str, default: str = "") -> str:
        return str(self.headers.get(str(name).lower(), default))

    def with_meta(self, meta: Optional[Dict[str, Any]]) -> "RequestContext":
        """把 ``params._meta`` 合并进上下文（MCP 2026 把客户端能力放这里）。"""
        if not meta:
            return self
        merged = dict(self.meta)
        merged.update(meta)
        # 客户端能力可能出现在 _meta.capabilities 或 _meta.clientCapabilities
        for key in ("capabilities", "clientCapabilities"):
            caps = meta.get(key)
            if isinstance(caps, dict) and caps:
                combined = dict(self.client_caps)
                combined.update(caps)
                self.client_caps = combined
        self.meta = merged
        return self

    def __repr__(self) -> str:
        return "RequestContext(id={0!r}, transport={1}, method={2})".format(
            self.request_id, self.transport, self.method
        )


# ---------------------------------------------------------------- 依赖容器

DEFAULT_CONFIG: Dict[str, Any] = {
    "name": "tasklane",
    "version": "1.0.0",
    "protocol_version": "2026-07-28",  # MCP 协议版本（也是 tasks 扩展基线）
    "public_url": "http://127.0.0.1:8787",
    "request_state_key": "tasklane-dev-request-state-key",
    "cors_origin": "*",
    "anonymous_allowed": True,  # 本地开发友好，生产必须显式关掉
    "quick_tool_seconds": 5.0,  # <= 该时长的工具同步执行，不走任务化
    "sse_poll": 0.3,
    "sse_idle_timeout": 60.0,
    "tokens": {},
    "rate_limit": None,  # {"rate": 20, "burst": 40} 或 None 关闭
}


def _bind_store(deps: "ServerDeps", store: Any) -> None:
    """把各种形态的 store 装配成 deps 上的五个 repo。

    支持三种来源，因为 gateway 可能在测试里被直接实例化（没有 open_store）：
      1. ``open_store`` 的六元组 ``(db, tasks, events, leases, artifacts, idem)``；
      2. 带同名属性的容器对象；
      3. dict。
    三种都认，是为了让"用假 store 做单测"不必写一个假的 Database。
    """
    if store is None:
        return
    if isinstance(store, (tuple, list)) and len(store) >= 6:
        deps.db = store[0]
        deps.tasks = store[1]
        deps.events = store[2]
        deps.leases = store[3]
        deps.artifacts = store[4]
        deps.idem = store[5]
        return
    if isinstance(store, dict):
        deps.db = store.get("db")
        deps.tasks = store.get("tasks")
        deps.events = store.get("events")
        deps.leases = store.get("leases")
        deps.artifacts = store.get("artifacts")
        deps.idem = store.get("idem")
        return
    deps.db = getattr(store, "db", None)
    # 属性名允许 repo 类名风格与语义名风格两种（tasks / task_repo）
    deps.tasks = getattr(store, "tasks", None) or getattr(store, "task_repo", None)
    deps.events = getattr(store, "events", None) or getattr(store, "event_repo", None)
    deps.leases = getattr(store, "leases", None) or getattr(store, "lease_repo", None)
    deps.artifacts = getattr(store, "artifacts", None) or getattr(store, "artifact_repo", None)
    deps.idem = getattr(store, "idem", None) or getattr(store, "idem_repo", None)


class ServerDeps:
    """一次网关实例的全部依赖：repo + registry + supervisor + 配置。

    为什么把 metric 计数器也放这里：``/metrics`` 要暴露"这个进程处理了多少请求"，
    而 Prometheus 的 counter 在并发下必须加锁；集中一个锁比每个 handler 各自
    维护一个更省心，也避免"某个 handler 漏计数"导致的监控盲区。
    """

    def __init__(
        self,
        store: Any = None,
        registry: Any = None,
        supervisor: Any = None,
        config: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.config: Dict[str, Any] = dict(DEFAULT_CONFIG)
        self.config.update(config or {})
        self.db: Any = None
        self.tasks: Any = None
        self.events: Any = None
        self.leases: Any = None
        self.artifacts: Any = None
        self.idem: Any = None
        _bind_store(self, store)
        self.registry = registry
        self.supervisor = supervisor
        self.started_at = time.time()
        self._lock = threading.Lock()
        self._counters: Dict[str, float] = {}
        # 服务端能力声明：MCP 只认"双方都声明过"的扩展，服务端侧在这里声明
        self.server_caps: Dict[str, Any] = {
            "io.modelcontextprotocol/tasks": {"version": "1", "enabled": True},
            "io.modelcontextprotocol/sampling": {"enabled": False},
            "io.modelcontextprotocol/roots": {"enabled": True},
            "io.modelcontextprotocol/elicitation": {"enabled": False},
        }
        caps_override = self.config.get("capabilities")
        if isinstance(caps_override, dict):
            self.server_caps.update(caps_override)

    # ---- 配置便捷访问
    @property
    def protocol_version(self) -> str:
        return str(self.config.get("protocol_version") or "2026-07-28")

    @property
    def request_state_key(self) -> str:
        return str(self.config.get("request_state_key") or "tasklane-dev-request-state-key")

    @property
    def quick_tool_seconds(self) -> float:
        try:
            return float(self.config.get("quick_tool_seconds") or 5.0)
        except (TypeError, ValueError):
            return 5.0

    @property
    def public_url(self) -> str:
        return str(self.config.get("public_url") or "").rstrip("/")

    # ---- 计数器
    def counter(self, key: str, inc: float = 1.0) -> None:
        with self._lock:
            self._counters[key] = self._counters.get(key, 0.0) + float(inc)

    def counters(self) -> Dict[str, float]:
        with self._lock:
            return dict(self._counters)

    def __repr__(self) -> str:
        return "ServerDeps(store={0}, registry={1}, supervisor={2})".format(
            self.tasks is not None, self.registry is not None, self.supervisor is not None
        )


# ---------------------------------------------------------------- Router


class Router:
    """方法表 + 能力门控 + 分发。

    为什么不让 handler 直接返回 JSON-RPC 响应：handler 返回"业务结果"，
    信封（id、jsonrpc 字段、错误码）由分发层统一包——否则每个 handler 都要
    自己抄一遍 ``{"jsonrpc": "2.0", "id": ...}``，抄错一个字段就是一个兼容性事故。
    """

    def __init__(self, server_caps: Optional[Dict[str, Any]] = None) -> None:
        self._table: Dict[str, Tuple[Callable[[Dict[str, Any], RequestContext], Any], Tuple[str, ...]]] = {}
        self.server_caps = dict(server_caps or {})

    def register(
        self,
        method: str,
        fn: Callable[[Dict[str, Any], RequestContext], Any],
        *,
        capabilities: Sequence[str] = (),
    ) -> Callable[[Dict[str, Any], RequestContext], Any]:
        if not callable(fn):
            raise ValueError("handler 必须可调用：{0!r}".format(method))
        if method in self._table:
            # 重复注册一定是装配 bug（两个适配器抢同一个方法名），早失败
            raise ValueError("方法重复注册：{0}".format(method))
        self._table[method] = (fn, tuple(capabilities))
        return fn

    def has(self, method: str) -> bool:
        return method in self._table

    def methods(self) -> List[str]:
        return sorted(self._table)

    def dispatch(self, request: Dict[str, Any], ctx: RequestContext) -> Optional[Dict[str, Any]]:
        """执行一条请求，返回响应 dict；通知（无 id）返回 None。"""
        if not isinstance(request, dict):
            raise JsonRpcError(INVALID_REQUEST, "请求必须是对象")
        method = request.get("method")
        entry = self._table.get(str(method))
        if entry is None:
            raise JsonRpcError(
                METHOD_NOT_FOUND, "未知方法：{0}".format(method), {"method": method}
            )
        fn, caps = entry
        ctx.method = str(method)

        # 先把 params 与 _meta 归一再做能力门控：MCP 2026 把客户端能力声明放在
        # params._meta.capabilities 里，如果先门控再解析 meta，客户端明明声明了
        # tasks 也会被判成"未声明"（-32021），这是个非常隐蔽的顺序 bug。
        params = request.get("params")
        if isinstance(params, list):
            # 位置参数：JSON-RPC 允许，但我们没有方法用位置参数，一律包成 _args
            # 让 handler 拿到统一形状的 dict（省掉每个 handler 判断类型）
            params = {"_args": list(params)}
        if not isinstance(params, dict):
            params = {}
        meta = params.get("_meta")
        ctx.with_meta(meta if isinstance(meta, dict) else None)

        if caps:
            server_view = dict(self.server_caps)
            server_view.update(ctx.server_caps or {})
            # negotiate 内部抛 CapabilityMissing(-32021)；这里不做 except，
            # 让错误往上走到统一的映射层，保证 MCP/A2A 两条路径错误码一致
            negotiate(ctx.client_caps or {}, server_view, list(caps))
            ctx.server_caps = server_view

        result = fn(params, ctx)
        if "id" not in request:
            return None
        # 流式响应（A2A message/stream）不能塞进 JSON-RPC 信封：SSE 是"一条连接
        # 多个事件"，一旦被 ok() 包成 {"result": <stream>} 就只剩序列化失败。
        # 这里用鸭子类型判断，避免 rpc <-> sse 的循环导入。
        if type(result).__name__ == "SSEStream" and hasattr(result, "iterator"):
            return result
        return ok(request.get("id"), result)


def dispatch_batch(
    router: Router, items: Sequence[Any], ctx: RequestContext
) -> List[Dict[str, Any]]:
    """批量分发。

    单条失败只影响自己：JSON-RPC 2.0 规定批量里每条独立处理，
    一条返回 error 不影响其它条的成功——所以这里逐条 try/except。
    """
    from .errors import to_rpc  # 局部导入：errors 依赖 jsonrpc，避免模块级环

    responses: List[Dict[str, Any]] = []
    for item in items:
        if isinstance(item, JsonRpcError):
            responses.append(item.to_response(None))
            continue
        req_id = item.get("id") if isinstance(item, dict) else None
        # 通知（没有 id 成员）永远不回包——**即使它出错**。JSON-RPC 2.0 写的是
        # "The Server MUST NOT reply to a Notification"，包括 error 响应；
        # 回了包会让严格客户端把批量响应长度与请求对不上而整批丢弃。
        is_notification = isinstance(item, dict) and "id" not in item
        try:
            resp = router.dispatch(item, ctx)
        except JsonRpcError as exc:
            if is_notification:
                continue
            resp = exc.to_response(req_id)
        except Exception as exc:  # noqa: BLE001 - 批量里必须隔离故障
            if is_notification:
                continue
            resp = to_rpc(exc, req_id)
        if resp is not None:
            responses.append(resp)
    return responses


# ---------------------------------------------------------------- 运行时桥


# ---------------------------------------------------------------- 任务读取（含兼容修复）

# 物理列名 -> (TaskView 属性, 期望类型)。顺序固定，便于一次性 SELECT。
_JSON_COLUMNS = (
    ("input_json", "input"),
    ("output_json", "output"),
    ("pending_input_json", "pending_input"),
    ("error_json", "error"),
    ("metadata_json", "metadata"),
)


def hydrate_view(db: Any, view: Any) -> Any:
    """把 ``*_json`` 列里的 JSON 补回 TaskView。

    **为什么需要这个补丁：**
    store 层的行里 JSON 列叫 ``input_json``/``output_json``/...，而 contract 的
    ``TaskView.from_row`` 读的是 ``input``/``output``/...；键名对不上时它会
    静默取默认值（``{}`` / ``None``），也就是说"读回来的任务丢了输入和输出"，
    而调用方完全看不出异常——这在联调时表现为"handler 收到的 input 是空的"。

    本模块不改 store（那是另一个子包的职责），只在这里做一次幂等的补读：
    仅当视图上的字段为空时才从库里回填，因此 store 修好后这段代码自动失效（空操作）。
    """
    if db is None or view is None:
        return view
    task_id = getattr(view, "task_id", None)
    if not task_id:
        return view
    try:
        conn = db.connect()
        cols = ", ".join(col for col, _ in _JSON_COLUMNS)
        row = conn.execute(
            "SELECT " + cols + " FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
    except Exception:  # noqa: BLE001 - 补丁失败不能影响主流程
        return view
    if row is None:
        return view
    for column, attr in _JSON_COLUMNS:
        try:
            raw = row[column]
        except (IndexError, KeyError):
            continue
        if raw in (None, ""):
            continue
        current = getattr(view, attr, None)
        if current not in (None, {}, []):
            continue
        try:
            value = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        except (ValueError, TypeError):
            continue
        setattr(view, attr, value)
    return view


def hydrate_views(db: Any, views: Any) -> List[Any]:
    """批量版 ``hydrate_view``：一次 SELECT 补多行，避免列表页 N+1 查询。

    列表页（``task list --json``、``ops export``）动辄几十行，
    逐行回读会让"看一眼"变成几十次磁盘往返；这里把 task_id 拼成一条
    ``IN (?,?,...)`` 语句。占位符数量有上限（SQLite 默认 999），
    所以按 500 一批切分——这不是性能优化，是别撞上限。
    """
    items = [v for v in (views or []) if v is not None]
    if db is None or not items:
        return items
    cols = ", ".join(col for col, _ in _JSON_COLUMNS)
    by_id: Dict[str, Any] = {}
    for start in range(0, len(items), 500):
        chunk = items[start:start + 500]
        ids = [getattr(v, "task_id", None) for v in chunk]
        ids = [str(i) for i in ids if i]
        if not ids:
            continue
        try:
            conn = db.connect()
            sql = (
                "SELECT task_id, " + cols + " FROM tasks WHERE task_id IN ("
                + ",".join("?" * len(ids)) + ")"
            )
            for row in conn.execute(sql, ids).fetchall():
                by_id[str(row["task_id"])] = row
        except Exception:  # noqa: BLE001 - 补丁失败不能影响主流程
            continue
    for view in items:
        row = by_id.get(str(getattr(view, "task_id", "") or ""))
        if row is None:
            continue
        for column, attr in _JSON_COLUMNS:
            try:
                raw = row[column]
            except (IndexError, KeyError):
                continue
            if raw in (None, ""):
                continue
            if getattr(view, attr, None) not in (None, {}, []):
                continue
            try:
                setattr(view, attr, json.loads(raw) if isinstance(raw, (str, bytes)) else raw)
            except (ValueError, TypeError):
                continue
    return items


def load_task(deps: "ServerDeps", task_id: str) -> TaskView:
    """读任务（不存在抛 NotFound），并修复 JSON 列。"""
    if deps.tasks is None:
        raise StoreError("未装配 TaskRepo，无法查询任务")
    view = deps.tasks.get(str(task_id))
    return hydrate_view(deps.db, view)


def try_load_task(deps: "ServerDeps", task_id: str) -> Optional[TaskView]:
    """读任务（不存在返回 None），并修复 JSON 列。"""
    if deps.tasks is None:
        return None
    view = deps.tasks.try_get(str(task_id))
    if view is None:
        return None
    return hydrate_view(deps.db, view)


def _pick(obj: Any, name: str, default: Any = None) -> Any:
    """从 dict 或对象上取属性，两种容器统一处理。"""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _normalize_specs(value: Any) -> List[Tuple[str, Any]]:
    """把各种"规格集合"归一成 ``[(name, spec), ...]``。"""
    out: List[Tuple[str, Any]] = []
    if value is None:
        return out
    if isinstance(value, dict):
        for key, spec in value.items():
            name = _pick(spec, "name", None) or str(key)
            out.append((str(name), spec))
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        for spec in value:
            name = _pick(spec, "name", None) or _pick(spec, "kind", None)
            if name is None and isinstance(spec, str):
                name = spec
                spec = None
            if name is None:
                continue
            out.append((str(name), spec))
        return out
    return out


def iter_specs(registry: Any) -> List[Tuple[str, Any]]:
    """从 Registry 里列出所有 handler 规格。

    候选方法名覆盖了几种常见风格（``specs``/``all``/``handlers``/``items``），
    因为 runtime 与 gateway 是并行开发的，接口名在收敛之前不能假设。
    """
    if registry is None:
        return []
    if isinstance(registry, (dict, list, tuple, set, frozenset)):
        return _normalize_specs(registry)
    for name in ("specs", "all_specs", "handlers", "all", "list", "items", "entries"):
        fn = getattr(registry, name, None)
        if callable(fn):
            try:
                value = fn()
            except TypeError:
                continue
            except Exception:  # noqa: BLE001 - 一个损坏的 spec 不该让 /tools/list 500
                continue
            specs = _normalize_specs(value)
            if specs:
                return specs
    # 最后尝试把 registry 当可迭代对象（可能实现 __iter__ 产出 spec）
    try:
        return _normalize_specs(list(registry))
    except TypeError:
        return []


def find_spec(registry: Any, name: str) -> Any:
    if registry is None or not name:
        return None
    for method_name in ("resolve", "get", "lookup", "find", "get_handler"):
        fn = getattr(registry, method_name, None)
        if callable(fn):
            try:
                found = fn(name)
            except (KeyError, LookupError):
                found = None
            except TypeError:
                continue
            except Exception:  # noqa: BLE001
                found = None
            if found is not None:
                return found
    for spec_name, spec in iter_specs(registry):
        if spec_name == name:
            return spec
    return None


def _is_default_budget(budget: Any) -> bool:
    """预算对象是否"全是默认值"（= 作者没声明过预算）。

    **为什么必须区分：** ``HandlerSpec.budget`` 的默认是 ``Budget()``，
    而 ``Budget().max_seconds`` 是 600 秒。若把"默认 600"当成"作者要求 600 秒"，
    那么所有没写预算的普通工具都会被判定为长任务——没有声明 tasks 能力的
    客户端调任何工具都会收到 -32021。这是把"可选的增强"变成了"强制的门槛"。
    所以这里只认"显式写出的预算"，默认值按未声明处理（同步执行）。
    """
    if budget is None:
        return True
    if isinstance(budget, dict):
        if not budget:
            return True
        return False
    try:
        import dataclasses

        if dataclasses.is_dataclass(budget):
            defaults = {
                f.name: (f.default_factory() if f.default_factory is not dataclasses.MISSING else f.default)
                for f in dataclasses.fields(budget)
                if f.init
            }
            return all(getattr(budget, k, object()) == v for k, v in defaults.items())
    except Exception:  # noqa: BLE001
        return False
    return False


def spec_meta(spec: Any) -> Dict[str, Any]:
    """把 HandlerSpec（或任意等价结构）归一成 dict。

    ``max_seconds`` 为 None 表示"没声明预算"：按"不任务化"处理，
    因为把无预算的工具默认任务化会让每个调用都多一次轮询往返。
    """
    budget = _pick(spec, "budget", None)
    seconds = _pick(budget, "max_seconds", None) if budget is not None else _pick(spec, "max_seconds", None)
    try:
        max_seconds = float(seconds) if seconds is not None else None
    except (TypeError, ValueError):
        max_seconds = None
    if max_seconds is not None and _is_default_budget(budget):
        # 默认预算不代表"作者预期要跑很久"，见 _is_default_budget 的说明
        max_seconds = None
    schema = _pick(spec, "input_schema", None) or _pick(spec, "inputSchema", None)
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}}
    # handler 字段在并行开发期有三种常见命名：handler / fn / func。
    # runtime 的 HandlerSpec 用的是 ``func``，漏掉它会导致"tools/list 有工具，
    # 但 tools/call 说没有执行器"——这个症状很容易被误判成"网关没接上 runtime"。
    handler = (
        _pick(spec, "handler", None)
        or _pick(spec, "fn", None)
        or _pick(spec, "func", None)
        or _pick(spec, "callable", None)
    )
    if handler is None and callable(spec):
        handler = spec
    if not callable(handler):
        handler = None
    return {
        "name": str(_pick(spec, "name", "") or _pick(spec, "kind", "") or ""),
        "description": str(_pick(spec, "description", "") or ""),
        "input_schema": schema,
        "max_seconds": max_seconds,
        "always_task": bool(_pick(spec, "always_task", False)),
        "max_attempts": int(_pick(spec, "max_attempts", 3) or 3),
        "output_modes": list(_pick(spec, "output_modes", None) or ["text/plain", "application/json"]),
        "examples": list(_pick(spec, "examples", None) or []),
        "tags": list(_pick(spec, "tags", None) or []),
        "handler": handler,
        "spec": spec,
    }


def should_task(spec: Any, quick_seconds: float = 5.0) -> bool:
    """是否把本次调用任务化。

    规则（服务端单方面决定，客户端只要声明过一次 tasks 能力即可）：
      * 显式 ``always_task=True`` —— 长任务作者自己最清楚；
      * 或声明了 ``budget.max_seconds > quick_seconds`` —— 有预算说明可能要跑很久。
    注意这里**不看客户端偏好**：MCP 2026-07-28 规定任务化由服务端决定，
    客户端不能通过参数要求"给我同步结果"，否则长任务会被客户端的短超时拖死。
    """
    meta = spec_meta(spec)
    if meta["always_task"]:
        return True
    secs = meta["max_seconds"]
    return secs is not None and secs > float(quick_seconds)


def new_task_view(
    kind: str,
    payload: Dict[str, Any],
    *,
    context_id: Optional[str] = None,
    task_id: Optional[str] = None,
    state: Optional[Any] = None,
    idem_key: Optional[str] = None,
    trace_id: Optional[str] = None,
    max_attempts: int = 3,
    metadata: Optional[Dict[str, Any]] = None,
) -> TaskView:
    """构造新建任务的视图（不落库）。

    默认状态用 WORKING 而不是 SUBMITTED：MCP 没有 submitted 这一档，
    MCP 客户端看到 SUBMITTED 的投影值会以为是"未知状态"。
    A2A 路径会显式传 SUBMITTED 以保留"已入队未开始"的语义。
    """
    ts = now_iso()
    return TaskView(
        task_id=task_id or new_task_id(),
        context_id=context_id or new_context_id(),
        state=state if state is not None else A2aTaskState.TASK_STATE_WORKING,
        result_type="task",
        kind=str(kind or "default"),
        input=dict(payload or {}),
        created_at=ts,
        updated_at=ts,
        trace_id=trace_id or new_trace_id(),
        idem_key=idem_key,
        max_attempts=int(max_attempts or 3),
        metadata=dict(metadata or {}),
    )


def persist_task(deps: ServerDeps, view: TaskView, actor: str = "gateway") -> TaskView:
    """落库 + 记 created 事件，返回库里的权威版本。"""
    if deps.tasks is None:
        raise StoreError("未装配 TaskRepo，无法创建任务")
    deps.tasks.insert(view)
    if deps.events is not None:
        deps.events.append(
            view.task_id,
            "created",
            to_state=getattr(view, "state", None),
            message="created by {0}".format(actor),
            data={"kind": getattr(view, "kind", "")},
            actor=actor,
        )
    return hydrate_view(deps.db, deps.tasks.get(view.task_id))


def submit_task(deps: ServerDeps, view: TaskView) -> bool:
    """把任务交给 supervisor 后台推进，返回是否成功投递。

    为什么要枚举一堆方法名：runtime 的 Supervisor 可能叫 submit / enqueue / wake，
    在并行开发期无法假设。返回 False 不是错误——调用方可以降级成同步执行，
    或者告诉客户端"任务已创建但需要 worker 进程"。
    """
    sup = deps.supervisor
    if sup is None:
        return False
    task_id = str(getattr(view, "task_id", "") or "")
    for name in ("submit", "enqueue", "push", "schedule", "add", "wake", "notify", "trigger"):
        fn = getattr(sup, name, None)
        if not callable(fn):
            continue
        try:
            # 先用 view 试：多数 Supervisor 需要完整视图才能判断 lane / 优先级
            fn(view)
            return True
        except TypeError:
            try:
                fn(task_id)
                return True
            except Exception:  # noqa: BLE001 - 换下一个候选
                continue
        except Exception:  # noqa: BLE001
            continue
    return False


def _build_task_context(deps: ServerDeps, view: TaskView) -> Any:
    """尽力构造 runtime 的 TaskContext。

    TaskContext 的构造签名由 runtime 定义，这里是并行开发期唯一的强耦合点。
    做法：拿到类后按签名挑出自己认识的参数名逐一尝试，全失败就返回 None，
    让上层退化成语义更弱的 ``handler(input)`` 调用方式。
    """
    try:
        from tasklane.runtime import TaskContext  # 延迟导入：runtime 可能还不存在
    except Exception:  # noqa: BLE001
        return None

    candidates: Dict[str, Any] = {
        "task": view,
        "view": view,
        "task_id": getattr(view, "task_id", ""),
        "input": dict(getattr(view, "input", None) or {}),
        "payload": dict(getattr(view, "input", None) or {}),
        "context_id": getattr(view, "context_id", ""),
        "trace_id": getattr(view, "trace_id", ""),
        "deps": deps,
        "server": deps,
        "config": deps.config,
        "sup": deps.supervisor,
        "supervisor": deps.supervisor,
        "registry": deps.registry,
        "kind": getattr(view, "kind", ""),
    }
    try:
        params = inspect.signature(TaskContext).parameters
    except (TypeError, ValueError):
        return None
    kwargs: Dict[str, Any] = {}
    for name, param in params.items():
        if name in ("self", "cls"):
            continue
        if name in candidates:
            kwargs[name] = candidates[name]
        elif param.default is inspect.Parameter.empty and param.kind not in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            # 有未知必填参数：不再猜，直接放弃构造
            return None
    try:
        return TaskContext(**kwargs)
    except Exception:  # noqa: BLE001
        return None


def _call_handler(handler: Callable[..., Any], deps: ServerDeps, view: TaskView) -> Any:
    """按签名把参数喂给 handler。

    优先把 TaskContext 传给名字像"上下文"的参数；纯函数式 handler 则拿到 input dict。
    这是并行开发期对 runtime handler 签名的兼容层，注释留在这里是为了让下一个人
    知道"为什么这里要读签名而不是直接 handler(ctx)"。
    """
    payload = dict(getattr(view, "input", None) or {})
    context_obj = _build_task_context(deps, view)
    try:
        sig = inspect.signature(handler)
    except (TypeError, ValueError):
        return handler(payload)

    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if not positional:
        if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values()):
            return handler(payload)
        return handler()

    ctx_names = {"ctx", "context", "task", "task_ctx", "tc"}
    payload_names = {"payload", "input", "inputs", "data", "args", "body"}

    # 逐参数按名字解析：runtime 的 handler 常见签名是 ``(ctx, payload)``，
    # 只看第一个参数会把第二个必填参数漏掉（TypeError: missing 1 required
    # positional argument: 'payload'）。全部能解析时一次性喂进去，最准确。
    resolved: List[Any] = []
    ambiguous = False
    for param in positional:
        if param.name in ctx_names and context_obj is not None:
            resolved.append(context_obj)
        elif param.name in payload_names:
            resolved.append(payload)
        elif param.default is not inspect.Parameter.empty:
            resolved.append(param.default)
        else:
            ambiguous = True
            break
    if not ambiguous:
        return handler(*resolved)

    # 名字不可解析：按"最可能的顺序"试，签名不匹配（TypeError）才换下一种。
    first = positional[0].name
    if first in ctx_names and context_obj is not None:
        attempts = [(context_obj, payload), (context_obj,)]
    elif first in payload_names:
        attempts = [(payload, context_obj), (payload,)]
    else:
        attempts = [(payload,), (context_obj, payload), (context_obj,)] if context_obj is not None else [(payload,)]
    last_error: Optional[BaseException] = None
    for args in attempts:
        if any(a is None for a in args):
            continue
        try:
            return handler(*args)
        except TypeError as exc:
            last_error = exc
            continue
    if last_error is not None:
        raise last_error
    return handler(payload)


class HandlerInvocationError(TasklaneError):
    """handler 执行失败（网关没有 supervisor 时的同步执行路径用）。"""

    def __init__(self, message: str, detail: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message, detail=detail or {}, code="HANDLER_ERROR", retryable=False)


class _InputRequiredSignal(Exception):
    """网关内部信号：handler 要求挂起等人。

    刻意叫这个名字 + ``payload`` 属性：``mcp._suspend`` 按名字/属性识别控制流，
    不 import runtime 也能认出它（两个子包要能各自独立安装）。
    """

    def __init__(self, payload: Dict[str, Any]) -> None:
        self.payload = dict(payload or {})
        super().__init__(str(self.payload.get("message") or "input required"))


def _runtime_invoke(deps: ServerDeps, view: TaskView, spec: Any) -> Any:
    """用 runtime 的 ``invoke`` 执行 handler，返回 HandlerResult；不可用则 None。

    **为什么不自己调 handler：** runtime 的 ``invoke`` 约定了 handler 签名是
    ``fn(ctx)``，并负责把 InputRequiredError / TaskCanceled / 可重试失败归一成
    HandlerResult。网关若自己按 ``handler(ctx, payload)`` 去调，就会出现
    "网关里能跑、worker 里 TypeError" 的分裂——同一个 handler 两套调用约定，
    是最难排查的一类问题。所以能借用就借用，语义只有一处定义。
    """
    handler = spec_meta(spec)["handler"] if spec is not None else None
    if handler is None:
        return None
    try:
        from tasklane.runtime import invoke as rt_invoke  # type: ignore
    except Exception:  # noqa: BLE001 - runtime 不存在或接口变了
        return None
    ctx_obj = _build_task_context(deps, view)
    if ctx_obj is None:
        return None
    try:
        outcome = rt_invoke(ctx_obj, spec)
    except _InputRequiredSignal:
        raise
    except Exception:  # noqa: BLE001 - 走到这里说明 runtime 的调用约定又不兼容了
        return None
    # 挂起载荷挂在 ctx 上（ctx.pending_input_payload），不在 HandlerResult 里，
    # 所以把 ctx 一起带回去，调用方才知道"用户要看什么问题"。
    return (outcome, ctx_obj)


def _persist_artifacts(deps: ServerDeps, task_id: str, artifacts: Any) -> None:
    """把 HandlerResult 里的产物登记进库（同步路径没人替我们做这一步）。"""
    if not artifacts or deps.artifacts is None or not task_id:
        return
    for item in artifacts:
        try:
            deps.artifacts.put(task_id, item)
        except Exception:  # noqa: BLE001 - 产物登记失败不该把成功的结果判成失败
            continue


def execute_sync(deps: ServerDeps, view: TaskView, spec: Any = None) -> Any:
    """同步执行一个任务，返回 handler 的结果（不负责持久化结果）。

    优先级：supervisor 的同步入口 > dispatcher 直接调 handler > 裸 handler。
    为什么要分三层：不同 runtime 装配方式下可用的能力不同（有的 supervisor 只
    支持后台推进），但网关的 ``tools/call`` 同步分支必须有结果才能回响应。
    """
    sup = deps.supervisor
    task_id = str(getattr(view, "task_id", "") or "")
    if sup is not None:
        for name in ("run_once", "run_now", "execute_now", "run_task", "process_once", "drain_one"):
            fn = getattr(sup, name, None)
            if callable(fn):
                try:
                    return fn(task_id)
                except TypeError:
                    try:
                        return fn(view)
                    except TypeError:
                        continue
        dispatcher = getattr(sup, "dispatcher", None)
        handler = spec_meta(spec)["handler"] if spec is not None else None
        if dispatcher is not None and handler is not None:
            for name in ("invoke", "dispatch", "run_handler", "call"):
                fn = getattr(dispatcher, name, None)
                if callable(fn):
                    try:
                        return fn(handler, view)
                    except TypeError:
                        continue

    # 没有 supervisor（网关单独部署 / 测试）：借用 runtime 的 invoke，保证
    # handler 的调用约定与 worker 完全一致（fn(ctx)，input 在 ctx.task.input）
    outcome_pair = _runtime_invoke(deps, view, spec)
    if outcome_pair is not None:
        outcome, rt_ctx = outcome_pair
        state = getattr(outcome, "state", None)
        state_value = str(getattr(state, "value", state) or "")
        if "INPUT_REQUIRED" in state_value or "AUTH_REQUIRED" in state_value:
            pending = getattr(rt_ctx, "pending_input_payload", None)
            if not isinstance(pending, dict):
                pending = getattr(outcome, "output", None)
            raise _InputRequiredSignal(pending if isinstance(pending, dict) else {})
        error = getattr(outcome, "error", None)
        if isinstance(error, dict) and error.get("message"):
            _persist_artifacts(deps, task_id, getattr(outcome, "artifacts", None))
            raise HandlerInvocationError(
                str(error.get("message")), detail=dict(error)
            )
        _persist_artifacts(deps, task_id, getattr(outcome, "artifacts", None))
        output = getattr(outcome, "output", None)
        # handler 也可能只往 ctx 里写 output（ctx.output）而不 return；
        # runtime 的 worker 会读 ctx.output 收尾，网关同步路径必须一致。
        if not output:
            try:
                output = rt_ctx.output or None
            except Exception:  # noqa: BLE001
                output = None
        return output

    handler = spec_meta(spec)["handler"] if spec is not None else None
    if handler is None:
        raise StoreError("无执行器可用：既没有 supervisor 也没有 handler")
    return _call_handler(handler, deps, view)


def finish_completed(
    deps: "ServerDeps",
    task_id: str,
    result: Any = None,
    actor: str = "gateway",
) -> Optional[TaskView]:
    """把一个"同步跑完"的任务收尾到 COMPLETED，并返回终态视图。

    这里有两个必须按状态机走的细节，漏一个就会让任务卡死在 working：
      1. **SUBMITTED 不能直接到 COMPLETED**：A2A 的状态机只允许
         ``submitted -> working``，所以要先补一次 WORKING 迁移。
         （这不是啰嗦：允许跳过 working 会让"入队即完成"和"真的跑过"无法区分。）
      2. **迁移返回的视图要重新 hydrate**：``transition`` 内部是 repo 直读，
         会丢掉 JSON 列（见 hydrate_view 的说明）。
    """
    submit_state = A2aTaskState.TASK_STATE_SUBMITTED
    working_state = A2aTaskState.TASK_STATE_WORKING
    done_state = A2aTaskState.TASK_STATE_COMPLETED

    view = try_load_task(deps, task_id)
    if view is None or deps.tasks is None:
        return view
    if result is not None and getattr(view, "output", None) is None:
        payload = result if isinstance(result, dict) else {"value": result}
        try:
            deps.tasks.set_result(task_id, payload)
            view = try_load_task(deps, task_id) or view
        except TasklaneError:
            pass
    if getattr(view, "state", None) is submit_state:
        try:
            deps.tasks.transition(task_id, working_state, actor=actor)
            if deps.events is not None:
                # 中间态也要记事件：否则事件链里会出现 SUBMITTED -> COMPLETED 的"跳步"，
                # replay 会把它当成非法迁移（而实际上是我们漏记了一步）
                deps.events.append(
                    task_id,
                    "transitioned",
                    from_state=submit_state,
                    to_state=working_state,
                    message="picked up for sync execution",
                    actor=actor,
                )
        except TasklaneError:
            pass
        view = try_load_task(deps, task_id) or view
    if getattr(view, "state", None) is working_state:
        try:
            deps.tasks.transition(task_id, done_state, actor=actor)
            if deps.events is not None:
                deps.events.append(
                    task_id,
                    "completed",
                    from_state=working_state,
                    to_state=done_state,
                    message="sync execution finished",
                    actor=actor,
                )
        except TasklaneError:
            pass
        view = try_load_task(deps, task_id) or view
    return view


def fingerprint(payload: Any) -> str:
    """请求指纹（幂等用）。与 store.idempotency.make_fingerprint 同构：
    sort_keys + ensure_ascii=False，保证同一份请求在任何 Python 版本下字节一致。"""
    try:
        from tasklane.store import make_fingerprint

        return make_fingerprint(payload)
    except Exception:  # noqa: BLE001 - store 未就绪时用本地等价实现
        import hashlib

        text = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()


__all__ = [
    "RequestContext",
    "ServerDeps",
    "DEFAULT_CONFIG",
    "Router",
    "dispatch_batch",
    "iter_specs",
    "find_spec",
    "spec_meta",
    "should_task",
    "new_task_view",
    "persist_task",
    "submit_task",
    "execute_sync",
    "finish_completed",
    "fingerprint",
    "hydrate_view",
    "load_task",
    "try_load_task",
]
