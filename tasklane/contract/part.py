"""A2A v1.0 的 Part 契约。

A2A v1.0 相对 v0.3 最关键的破坏性变更：Part 的四种内容成员 text / raw / url / data
**必须互斥**，且删掉了 v0.3 的 `kind` 判别符。为什么互斥很重要——v0.3 允许一个 Part
同时带文本和文件，各实现取值优先级不同，同一份数据在不同 SDK 里会渲染成不同东西；
改成四选一之后，"这个 Part 是什么"从"看实现"变成"看字段名"。

踩坑点：互斥校验只能靠 `validate_part` / `from_dict` 显式调用，不能塞进
`__post_init__`——那样构造非法对象会直接抛异常，反而不利于"先构造再集中校验"
（以及测试里制造坏数据）的用法。
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from .errors import SpecError

PART_CONTRACT = "PART_CONTRACT"

# 四种内容成员：恰好存在一个
CONTENT_MEMBERS = frozenset({"text", "raw", "url", "data"})
# v0.3 遗留判别符，出现即视为契约违规（否则对端会按 v0.3 语义解析 v1.0 报文）
LEGACY_DISCRIMINATOR = "kind"


def b64_encode(data: bytes) -> str:
    """标准 base64（带 padding），`raw` 成员用这个编码。"""
    return base64.b64encode(data).decode("ascii")


def b64_decode(s: str) -> bytes:
    """严格解码：非 base64 字符直接报错，而不是被静默丢弃。

    宽松解码（不校验字符集）会让"看起来像 base64 的普通字符串"被解析成乱码二进制，
    这是数据被悄悄改坏的最常见路径。
    """
    if isinstance(s, str):
        payload: Any = s.encode("ascii", "strict")
    else:
        payload = s
    return base64.b64decode(payload, validate=True)


@dataclass(frozen=True)
class Part:
    """A2A 消息/产物的最小内容单元（不可变，便于跨线程与哈希）。"""

    text: Optional[str] = None
    raw: Optional[str] = None  # base64 字符串，不是 bytes：JSON 传输必须可序列化
    url: Optional[str] = None
    data: Optional[Dict[str, Any]] = None
    media_type: Optional[str] = None
    name: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None

    # ---------- 工厂 ----------

    @classmethod
    def text_part(cls, text: str, media_type: Optional[str] = None, name: Optional[str] = None) -> "Part":
        """纯文本片段。"""
        if not isinstance(text, str):
            raise SpecError("text 必须是 str", detail={"type": type(text).__name__}, code=PART_CONTRACT)
        return cls(text=text, media_type=media_type or "text/plain", name=name)

    @classmethod
    def json_part(cls, obj: Any, name: Optional[str] = None) -> "Part":
        """结构化数据片段（data 成员）。"""
        if not isinstance(obj, dict):
            raise SpecError(
                "data 成员必须是 dict，嵌套结构请包一层",
                detail={"type": type(obj).__name__},
                code=PART_CONTRACT,
            )
        return cls(data=obj, media_type="application/json", name=name)

    @classmethod
    def raw_part(cls, payload: bytes, media_type: str = "application/octet-stream", name: Optional[str] = None) -> "Part":
        """内联二进制（base64 后放进 raw 成员）。"""
        if not isinstance(payload, (bytes, bytearray)):
            raise SpecError("raw_part 只接受 bytes", detail={"type": type(payload).__name__}, code=PART_CONTRACT)
        if not payload:
            raise SpecError("raw 不能为空", code=PART_CONTRACT)
        return cls(raw=b64_encode(bytes(payload)), media_type=media_type, name=name)

    @classmethod
    def url_part(cls, url: str, media_type: Optional[str] = None, name: Optional[str] = None) -> "Part":
        """引用式片段：只给地址，不搬内容（大产物走这条）。"""
        part = cls(url=url, media_type=media_type, name=name)
        validate_part(part)  # 早失败：非法 URL 不该等到对端才炸
        return part

    @property
    def content_member(self) -> Optional[str]:
        """当前生效的内容成员名（None 表示非法 Part）。"""
        found = [m for m in CONTENT_MEMBERS if getattr(self, m) is not None]
        return found[0] if len(found) == 1 else None

    # ---------- 序列化 ----------

    def to_dict(self) -> Dict[str, Any]:
        """只输出已设置的字段：多余的 null 会让对端误判成员个数。"""
        out: Dict[str, Any] = {}
        if self.text is not None:
            out["text"] = self.text
        if self.raw is not None:
            out["raw"] = self.raw
        if self.url is not None:
            out["url"] = self.url
        if self.data is not None:
            out["data"] = self.data
        if self.media_type is not None:
            out["mediaType"] = self.media_type
        if self.name is not None:
            out["name"] = self.name
        if self.metadata is not None:
            out["metadata"] = self.metadata
        return out

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Part":
        """从线上报文反序列化，并做完整契约校验。

        这里必须挡住 `kind`：v0.3 客户端会把 `kind: "file"` 发上来，
        若放行，raw/url 就会按 v0.3 的多成员语义被解读错。
        """
        if not isinstance(d, dict):
            raise SpecError("Part 必须是对象", detail={"type": type(d).__name__}, code=PART_CONTRACT)
        if LEGACY_DISCRIMINATOR in d:
            raise SpecError(
                "A2A v1.0 禁止 kind 判别符，内容成员由字段名决定",
                detail={"kind": d.get(LEGACY_DISCRIMINATOR)},
                code=PART_CONTRACT,
            )
        part = cls(
            text=d.get("text"),
            raw=d.get("raw"),
            url=d.get("url"),
            data=d.get("data"),
            # 线上是 mediaType（camelCase），也容忍 snake_case 以便读本地配置
            media_type=d.get("mediaType", d.get("media_type")),
            name=d.get("name"),
            metadata=d.get("metadata"),
        )
        validate_part(part)
        return part


def validate_part(part: Part) -> None:
    """校验 Part 契约，不合法抛 `SpecError(code=PART_CONTRACT)`。"""
    present: List[str] = [m for m in sorted(CONTENT_MEMBERS) if getattr(part, m) is not None]
    if len(present) != 1:
        raise SpecError(
            "Part 的 text/raw/url/data 必须恰好存在一个，实际 {0} 个：{1}".format(
                len(present), ",".join(present) or "无"
            ),
            detail={"members": present},
            code=PART_CONTRACT,
        )

    if part.text is not None and not isinstance(part.text, str):
        # bytes / int 混进来通常是上游把 text_part 参数写错了
        raise SpecError("text 必须是 str", detail={"type": type(part.text).__name__}, code=PART_CONTRACT)

    if part.url is not None:
        if not isinstance(part.url, str) or not part.url:
            raise SpecError("url 必须是非空字符串", code=PART_CONTRACT)
        parsed = urlparse(part.url)
        # 只允许绝对 http(s)：相对路径、file://、data:// 都是 SSRF 或越权读盘的入口
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise SpecError(
                "url 必须是绝对 http/https 地址",
                detail={"url": part.url, "scheme": parsed.scheme},
                code=PART_CONTRACT,
            )

    if part.raw is not None:
        if not isinstance(part.raw, str) or not part.raw:
            raise SpecError("raw 必须是非空 base64 字符串", code=PART_CONTRACT)
        try:
            # validate=True：字符集不对就报错；b64decode 也接受 str，但先确认是 str 更稳
            b64_decode(part.raw)
        except (binascii.Error, ValueError) as exc:
            raise SpecError(
                "raw 不是合法 base64：{0}".format(exc),
                detail={"error": str(exc)},
                code=PART_CONTRACT,
            )

    if part.data is not None and not isinstance(part.data, dict):
        raise SpecError("data 必须是 dict", detail={"type": type(part.data).__name__}, code=PART_CONTRACT)


def part_size_bytes(part: Part) -> int:
    """估算 Part 的体积（字节），用于决定内联还是引用。

    有意只算「内容」不算结构开销：阈值是启发式的，多算几十字节的 key 名没有意义，
    但 base64 的膨胀比必须还原（按原始字节数算，否则二进制产物会被系统性低估 33%）。
    """
    if part.text is not None:
        return len(part.text.encode("utf-8"))
    if part.raw is not None:
        try:
            return len(b64_decode(part.raw))
        except (binascii.Error, ValueError):
            # 坏 base64 不该让体积统计崩掉，按理论最大长度兜底
            return len(part.raw) * 3 // 4
    if part.url is not None:
        return len(part.url.encode("utf-8"))
    if part.data is not None:
        try:
            return len(json.dumps(part.data, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        except (TypeError, ValueError):
            return 0
    return 0


def part_text(part: Part) -> str:
    """取人可读文本（写日志、拼提示词、做摘要都用它）。"""
    if part.text is not None:
        return part.text
    if part.data is not None:
        try:
            return json.dumps(part.data, ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError):
            return "<unserializable data>"
    if part.raw is not None:
        # 二进制别塞进提示词：既撑爆上下文又是无效 token
        return "<binary {0} bytes>".format(part_size_bytes(part))
    if part.url is not None:
        return part.url
    return ""


__all__ = [
    "Part",
    "CONTENT_MEMBERS",
    "LEGACY_DISCRIMINATOR",
    "PART_CONTRACT",
    "validate_part",
    "part_size_bytes",
    "part_text",
    "b64_encode",
    "b64_decode",
]
