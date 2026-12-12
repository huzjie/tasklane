"""认证与限流。

**为什么认证要放在网关层，而不是每个 handler 里自己判断？**

MCP 的 ``tools/call`` 与 A2A 的 ``message/send`` 最终都落到同一个执行器上。
如果权限判断写在 handler 内部，就要写两遍、并且两边一定会分叉（一边加了审计、
一边忘了加）。放在网关入口统一做，handler 假设"请求已经被验过"，既少代码
也不会漏——漏一个入口就是一次越权。

**范围（scope）而不是角色（role）**：角色是组织结构的映射，加一个新角色就要改代码；
scope 是"能做什么"的字符串，新增能力只是新的字符串，配置就能表达。
本项目所有鉴权判断都是 ``require_scope(principal, "tasks:write")`` 这种形式。

**限流为什么是单进程内存：**
令牌桶状态放在进程内存里，多副本部署时每个副本各算各的，实际放行量是
``N × rate``。这是明确的边界，不是 bug：本项目定位是单机编排层，
真要集群限流必须换 Redis 之类的共享存储。生产多副本部署时请把限流前移到
网关 LB 或 API Gateway上，而不是指望这个类。
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

from tasklane.contract import SpecError


class Principal:
    """一次请求的身份。

    ``anonymous`` 是显式属性而不是 ``subject == "anonymous"`` 判断：
    后者只要有人把 subject 取名叫 anonymous 就能冒充，显式标记无法被伪造。
    """

    __slots__ = ("subject", "scopes", "tenant", "anonymous", "claims")

    def __init__(
        self,
        subject: str = "anonymous",
        scopes: Tuple[str, ...] = (),
        tenant: str = "default",
        anonymous: bool = False,
        claims: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.subject = str(subject)
        self.scopes = tuple(str(s) for s in (scopes or ()))
        self.tenant = str(tenant)
        self.anonymous = bool(anonymous)
        self.claims = dict(claims or {})

    def has_scope(self, scope: str) -> bool:
        if scope in self.scopes:
            return True
        # "tasks:*" 这种前缀通配：比正则简单，也不会写出 "tasks:read*" 的歧义
        for owned in self.scopes:
            if owned.endswith("*") and scope.startswith(owned[:-1]):
                return True
        return False

    def __repr__(self) -> str:  # 日志里不要打印 claims（可能含租户密钥）
        return "Principal(subject={0!r}, scopes={1!r}, tenant={2!r})".format(
            self.subject, self.scopes, self.tenant
        )


def parse_bearer(headers: Mapping[str, Any]) -> Optional[str]:
    """从 header 里取 Bearer token。

    header 名大小写不敏感（HTTP 规范），而 ``email.message.Message`` 的 get 本身
    不区分大小写，但我们这里接受普通 dict，所以两种写法都试一次。
    """
    raw = None
    for key in ("Authorization", "authorization"):
        try:
            raw = headers.get(key) if hasattr(headers, "get") else None
        except Exception:  # pragma: no cover - 畸形 header 容器
            raw = None
        if raw:
            break
    if not raw:
        return None
    text = str(raw).strip()
    parts = text.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        # Basic / 裸 token 一律拒绝：混着支持会让 token 泄漏面变大（会进日志/URL）
        return None
    token = parts[1].strip()
    return token or None


class TokenVerifier:
    """静态 token 表。

    生产环境请注入 ``{token: Principal(...)}``；token 用 ``secrets.token_urlsafe(32)``
    生成，不要用可预测的字符串。这里不做过期时间——短期 token 应由外部 IdP 签发，
    网关只做"这张表里有没有"的比对（校验 JWT 签名需要 RSA，标准库没有）。
    """

    def __init__(self, tokens: Optional[Dict[str, Principal]] = None) -> None:
        self._tokens: Dict[str, Principal] = {}
        for token, principal in (tokens or {}).items():
            if not isinstance(principal, Principal):
                raise SpecError(
                    "token 表的值必须是 Principal 实例",
                    detail={"token_prefix": str(token)[:4]},
                    code="AUTH",
                )
            self._tokens[str(token)] = principal

    def register(self, token: str, principal: Principal) -> None:
        self._tokens[str(token)] = principal

    def verify(self, token: Optional[str]) -> Principal:
        """校验 token，失败抛 ``SpecError(code="UNAUTHORIZED")``（HTTP 401）。

        错误信息里**不回显 token**：日志、监控、错误上报系统都会留档，
        把凭据写进错误消息等于把它永久泄漏给了所有能看日志的人。
        """
        if not token:
            raise SpecError("缺少 Bearer token", code="UNAUTHORIZED")
        principal = self._tokens.get(str(token))
        if principal is None:
            raise SpecError("token 无效或已吊销", code="UNAUTHORIZED")
        return principal

    def __len__(self) -> int:
        return len(self._tokens)


ANONYMOUS = Principal(subject="anonymous", scopes=(), tenant="default", anonymous=True)


def require_scope(principal: Optional[Principal], scope: str) -> None:
    """缺权限抛 ``SpecError(code="FORBIDDEN")``（HTTP 403）。

    403 而不是 401：401 的语义是"你没证明你是谁"，403 是"我知道你是谁但不让你做"。
    混用会让客户端在"补 token"和"找管理员要权限"之间瞎猜，白白多出两轮工单。
    """
    if principal is None:
        raise SpecError("缺少身份信息", detail={"scope": scope}, code="UNAUTHORIZED")
    if principal.has_scope(scope):
        return
    raise SpecError(
        "缺少权限：{0}".format(scope),
        detail={"scope": scope, "subject": principal.subject},
        code="FORBIDDEN",
    )


class RateLimiter:
    """令牌桶限流（线程安全）。

    为什么用令牌桶而不是固定窗口计数：
    固定窗口在窗口边界会放过 2 倍流量（59.9 秒和 60.1 秒各打满一次），
    而任务编排的突发特征恰恰是"每隔几十秒来一波轮询"，边界效应会被稳定复现。
    令牌桶按"平均速率 + 允许突发"控制，边界处不会出现双倍放行。
    """

    def __init__(self, rate: float = 20.0, burst: int = 40, clock=time.monotonic) -> None:
        self.rate = max(0.001, float(rate))
        self.burst = max(1, int(burst))
        self._clock = clock
        self._lock = threading.Lock()
        # key -> (tokens, last_refill_ts)
        self._buckets: Dict[str, Tuple[float, float]] = {}

    def allow(self, key: str, cost: float = 1.0) -> bool:
        """取走 ``cost`` 个令牌，取不到返回 False（调用方回 429）。"""
        cost = float(cost)
        now = self._clock()
        with self._lock:
            tokens, last = self._buckets.get(str(key), (float(self.burst), now))
            # 惰性补充：只在有人访问时算增量，省掉一个后台线程
            tokens = min(float(self.burst), tokens + (now - last) * self.rate)
            if tokens < cost:
                # 记回补充后的令牌数：否则被拒绝的请求会反复用旧值算，永远还不回来
                self._buckets[str(key)] = (tokens, now)
                return False
            self._buckets[str(key)] = (tokens - cost, now)
            return True

    def retry_after(self, key: str, cost: float = 1.0) -> float:
        """还差多少秒才能取到 ``cost`` 个令牌（用于 Retry-After 头）。"""
        with self._lock:
            tokens, _last = self._buckets.get(str(key), (float(self.burst), self._clock()))
        deficit = float(cost) - tokens
        if deficit <= 0:
            return 0.0
        return deficit / self.rate

    def reset(self, key: Optional[str] = None) -> None:
        with self._lock:
            if key is None:
                self._buckets.clear()
            else:
                self._buckets.pop(str(key), None)


def build_verifier(tokens: Optional[Mapping[str, Any]] = None) -> TokenVerifier:
    """从配置构造校验器。

    配置里既可以写 ``{"tok": {"scopes": ["tasks:*"], "tenant": "acme"}}``
    也可以直接写 Principal 实例；两种都收，免得配置加载层要考虑类型。
    """
    table: Dict[str, Principal] = {}
    for token, value in (tokens or {}).items():
        if isinstance(value, Principal):
            table[str(token)] = value
        elif isinstance(value, Mapping):
            table[str(token)] = Principal(
                subject=str(value.get("subject", "token-" + str(token)[:4])),
                scopes=tuple(value.get("scopes") or ()),
                tenant=str(value.get("tenant", "default")),
                claims=dict(value.get("claims") or {}),
            )
    return TokenVerifier(table)


def all_scopes(principal: Principal) -> Iterable[str]:
    """打印/展示用：把 principal 的权限展开成可读列表。"""
    return tuple(principal.scopes) if principal.scopes else ("(none)",)


__all__ = [
    "Principal",
    "ANONYMOUS",
    "parse_bearer",
    "TokenVerifier",
    "build_verifier",
    "require_scope",
    "RateLimiter",
    "all_scopes",
]
