"""标识符生成与校验。

为什么要 base32 + urandom 而不是 uuid4：
- uuid4 带 `-`，在 URL 路径、日志、SQLite 索引里都不如纯字母数字好读；
- base32 只含 `a-z2-7`，天然大小写不敏感、可安全出现在 header / URL 里；
- 16 字节 urandom 有 128 位熵，碰撞概率可以忽略。

为什么必须限制长度：A2A 与 MCP 都对 taskId 有长度上限（Claude Code 2.1.332 把 128 放宽到 1024，
但带签名句柄的服务器常常把 taskId 塞进 header / cookie，40 字符以内最安全）。
"""

from __future__ import annotations

import base64
import binascii
import os
import re

# 默认随机段长度：16 字节 -> base32 的 26 个字符（去掉 `=` padding 后）
_RAND_BYTES = 16
# 硬上限：默认前缀下总长 4 + 1 + 26 = 31，留出余量给 `artifact_` 之类的前缀
_MAX_ID_LEN = 40

_ILLEGAL_IDEM_CHARS = re.compile(r"[^A-Za-z0-9_.:-]")
_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$")


def short_id(n: int = 8) -> str:
    """生成 n 个字符的 base32 短 id（用于日志关联、分片名等非唯一场景）。

    n 小于等于 0 时返回空串，避免负长度导致 randbytes 报错。
    """
    if n <= 0:
        return ""
    nbytes = (n * 5 + 7) // 8  # 每个 base32 字符承载 5 bit
    raw = base64.b32encode(os.urandom(nbytes)).decode("ascii").rstrip("=")
    return raw[:n].lower()


def _new_id(prefix: str) -> str:
    """`prefix_随机段` 形式。

    前缀过长时自动缩短随机段而不是抛错：id 的唯一性来自随机位，
    长度约束来自协议，两者冲突时保长度（否则报文会被对端直接拒绝）。
    """
    nbytes = _RAND_BYTES
    while True:
        body = base64.b32encode(os.urandom(nbytes)).decode("ascii").rstrip("=").lower()
        candidate = "{0}_{1}".format(prefix, body) if prefix else body
        if len(candidate) <= _MAX_ID_LEN:
            return candidate
        if nbytes <= 8:  # 再缩就真的不安全了，此时让长度超一点也比熵不足好
            return candidate
        nbytes -= 4


def new_task_id(prefix: str = "task") -> str:
    """任务 id。默认形如 `task_z3k7...`（31 字符）。"""
    return _new_id(prefix)


def new_context_id(prefix: str = "ctx") -> str:
    """A2A 的 contextId：把同一会话里的多个任务串起来，与 taskId 分离。"""
    return _new_id(prefix)


def new_artifact_id(prefix: str = "art") -> str:
    """产物 id。"""
    return _new_id(prefix)


def new_message_id(prefix: str = "msg") -> str:
    """消息 id（A2A Message.messageId 必填）。"""
    return _new_id(prefix)


def new_trace_id() -> str:
    """全链路追踪 id：16 位十六进制，与常见 tracing 系统兼容。"""
    return "trace_" + binascii.hexlify(os.urandom(8)).decode("ascii")


def normalize_idem_key(key: str) -> str:
    """把用户随手给幂等键规范化成安全形态。

    踩坑点：空白不能简单 `strip` 就完事——`" a"` 与 `"a"` 若能共用一条幂等记录，
    用户就会拿到别人的结果。这里先把首尾空白去掉，中间空白按非法字符统一换成 `-`，
    再做定长截断（库里幂等键通常建唯一索引，长键会撞上索引长度限制）。
    """
    if not isinstance(key, str):
        key = str(key)
    cleaned = _ILLEGAL_IDEM_CHARS.sub("-", key.strip())
    return cleaned[:200]


def id_pattern_ok(value: str, max_len: int = 1024) -> bool:
    """判断外部传入的 id 是否可接受（防注入 / 防超长）。

    允许 `A-Za-z0-9_.:-`，必须以字母数字开头，避免 `..`、`--` 出现在开头被路径解析利用。
    """
    if not isinstance(value, str) or not value:
        return False
    if len(value) > max_len:
        return False
    return bool(_ID_PATTERN.match(value))


__all__ = [
    "new_task_id",
    "new_context_id",
    "new_artifact_id",
    "new_message_id",
    "new_trace_id",
    "short_id",
    "normalize_idem_key",
    "id_pattern_ok",
]
