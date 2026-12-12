"""A2A v1.0 Agent Card 的生成与签名。

Agent Card 是 A2A 的"服务发现契约"：客户端在 ``/.well-known/agent-card.json``
拿到它之后，才知道这个代理支持流式吗、能不能推通知、有哪些 skill、该怎么鉴权。
所以它的字段不是随便取的——**每一个字段都在回答客户端的一个决策问题**：

  * ``protocolVersion``：客户端据此决定用哪套序列化（v0.3 与 v1.0 混用直接失败）；
  * ``capabilities.streaming``：false 时客户端不该走 message/stream（会 415）；
  * ``capabilities.pushNotifications``：false 时 pushNotificationConfig/set 应报错；
  * ``skills[]``：决定客户端会把哪些请求路由到这个代理；
  * ``securitySchemes``：客户端据此决定带哪种凭据。

**签名的现实取舍：**
真实 A2A 用 JWS(RS256)——私钥签名、公钥验签，能证明"这张卡是这个域名签的"。
标准库没有 RSA 实现，引入 cryptography 就违背"零依赖"。所以这里用 HMAC-SHA256：
它做不到"防伪造"（谁都能算出签名，因为验签密钥就是签名密钥），但能做到
**防篡改**（中间人改了 name/url 就验不过）。对"内网多代理互信、只防链路上被改"
这个场景足够了。若真要抗伪造，请在前置网关做 TLS + 证书绑定，那比自签字段更可靠。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any, Dict, List, Optional, Sequence

from .rpc import find_spec, iter_specs, spec_meta

AGENT_CARD_PATH = "/.well-known/agent-card.json"
A2A_PROTOCOL_VERSION = "1.0"


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _canonical(obj: Any) -> bytes:
    """规范化 JSON：同一份 card 必须永远算出同一串字节，否则签名无法复现。

    sort_keys + 无空格分隔符 是跨语言得到同一串字节的唯一稳定做法；
    ensure_ascii=False 保证中文 description 不会被转义成 \\uXXXX（那样不同
    JSON 实现之间就会产生两种字节序列）。
    """
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _key_bytes(key: Any) -> bytes:
    if isinstance(key, (bytes, bytearray)):
        return bytes(key)
    return str(key).encode("utf-8")


def build_card(
    name: str,
    description: str,
    url: str,
    version: str = "1.0.0",
    skills: Optional[Sequence[Dict[str, Any]]] = None,
    capabilities: Optional[Dict[str, Any]] = None,
    security: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """生成符合 A2A v1.0 的 Agent Card。

    capabilities 的默认值全开，是因为本项目确实实现了这三样；如果部署时
    禁用了 SSE（例如前置代理不支持长连接），调用方必须显式传
    ``{"streaming": False}`` —— 让客户端拿到 false 去降级，比让它撞 415 更好。
    """
    caps: Dict[str, Any] = {
        "streaming": True,
        "pushNotifications": True,
        "stateTransitionHistory": True,
    }
    caps.update(capabilities or {})

    card: Dict[str, Any] = {
        "protocolVersion": A2A_PROTOCOL_VERSION,
        "name": str(name),
        "description": str(description),
        "url": str(url).rstrip("/"),
        "version": str(version),
        # 明确声明传输类型：v1.0 允许 JSONRPC / GRPC / HTTP+JSON 三种，
        # 不写的话客户端不知道该往 /a2a 发 JSON-RPC 还是发 REST
        "preferredTransport": "JSONRPC",
        "capabilities": caps,
        "defaultInputModes": ["text/plain", "application/json"],
        "defaultOutputModes": ["text/plain", "application/json"],
        "skills": [dict(s) for s in (skills or [])],
        "securitySchemes": dict(security or {}),
        # 空数组而不是缺字段：客户端把"没有 signatures"和"字段不存在"当成两件事
        "signatures": [],
    }
    if not card["securitySchemes"]:
        # 无鉴权时给一个显式空方案，比留空对象更容易被严格 schema 接受
        card["security"] = []
    return card


def _sign_target(card: Dict[str, Any]) -> Dict[str, Any]:
    """签名覆盖面 = card 去掉 signatures 自身（否则签自己会陷入递归）。"""
    return {k: v for k, v in card.items() if k != "signatures"}


def sign_card(card: Dict[str, Any], key: str) -> Dict[str, Any]:
    """给 card 加 ``signatures``。

    返回新 dict（不改入参）：签名后的 card 一旦发出就不该再被就地修改，
    否则"我发出去的"和"我验过的"可能不是同一份对象。
    """
    protected = _b64u(_canonical({"alg": "HS256", "typ": "JWT"}))
    payload = _b64u(_canonical(_sign_target(card)))
    mac = hmac.new(
        _key_bytes(key), (protected + "." + payload).encode("ascii"), hashlib.sha256
    ).digest()
    out = dict(card)
    out["signatures"] = [{"protected": protected, "signature": _b64u(mac)}]
    return out


def verify_card(card: Dict[str, Any], key: str) -> bool:
    """验签。

    用 ``hmac.compare_digest`` 而不是 ``==``：字符串比较是短路的，
    攻击者能通过响应耗时逐字节猜出正确签名。这条规则在"防篡改"场景同样适用
    （虽然这里伪造成本低，但没有理由留一个免费的侧信道）。
    """
    if not isinstance(card, dict):
        return False
    sigs = card.get("signatures") or []
    if not sigs or not isinstance(sigs, list):
        return False
    entry = sigs[0] if isinstance(sigs[0], dict) else {}
    protected = str(entry.get("protected") or "")
    signature = str(entry.get("signature") or "")
    if not protected or not signature:
        return False
    payload = _b64u(_canonical(_sign_target(card)))
    expected = _b64u(
        hmac.new(
            _key_bytes(key), (protected + "." + payload).encode("ascii"), hashlib.sha256
        ).digest()
    )
    return hmac.compare_digest(signature, expected)


def _skill_id(name: str) -> str:
    """skill id 只允许 [a-z0-9-]，与 A2A 示例保持一致（客户端常拿它做路由键）。"""
    out = []
    for ch in str(name).lower():
        if ch.isalnum():
            out.append(ch)
        elif out and out[-1] != "-":
            out.append("-")
    text = "".join(out).strip("-")
    return text or "skill"


def card_from_registry(registry: Any) -> List[Dict[str, Any]]:
    """把 Registry 里的 handler 转成 A2A skills 列表。

    为什么一个 handler 就是一个 skill：skill 是"这个代理会做的一类事"，
    与本项目"一个 handler 处理一种任务 kind"是同一个粒度。转出来客户端就能
    按 skill 路由，而不必知道 tasklane 的内部 kind 命名。
    """
    skills: List[Dict[str, Any]] = []
    seen = set()
    for name, spec in iter_specs(registry):
        meta = spec_meta(spec)
        skill_id = _skill_id(meta["name"] or name)
        if skill_id in seen:  # 归一后撞名：保留先到的，避免客户端路由歧义
            continue
        seen.add(skill_id)
        skill: Dict[str, Any] = {
            "id": skill_id,
            "name": meta["name"] or name,
            "description": meta["description"] or "tasklane handler: {0}".format(name),
            "examples": list(meta["examples"]),
            "tags": list(meta["tags"]) or [str(name)],
            "inputModes": ["application/json", "text/plain"],
            "outputModes": list(meta["output_modes"]),
        }
        skills.append(skill)
    return skills


def card_for(deps: Any, key: Optional[str] = None) -> Dict[str, Any]:
    """按网关配置生成 card（可选签名）。

    这是 http 层真正调用的入口：把"配置 -> card"的映射收在一处，
    免得每个入口各自拼一遍 name/url，出现 healthz 说是 A、card 说是 B 的情况。
    """
    cfg = getattr(deps, "config", {}) or {}
    base_url = str(cfg.get("public_url") or "").rstrip("/")
    card = build_card(
        name=str(cfg.get("name") or "tasklane"),
        description=str(
            cfg.get("description")
            or "tasklane 长任务编排层：提交 → 后台推进 → 挂起等人 → 恢复 → 交付产物"
        ),
        url=base_url,
        version=str(cfg.get("version") or "1.0.0"),
        skills=card_from_registry(getattr(deps, "registry", None)),
        capabilities={
            "streaming": bool(cfg.get("streaming", True)),
            "pushNotifications": bool(cfg.get("push_notifications", True)),
            "stateTransitionHistory": True,
        },
        security=cfg.get("security_schemes") or {},
    )
    if key:
        card = sign_card(card, key)
    return card


__all__ = [
    "AGENT_CARD_PATH",
    "A2A_PROTOCOL_VERSION",
    "build_card",
    "sign_card",
    "verify_card",
    "card_from_registry",
    "card_for",
]
