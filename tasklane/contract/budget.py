"""预算与限流：纯计算，不碰 IO。

为什么把这些阈值集中在一个 dataclass 里：它们是策略而不是常量。
同一条流水线，线上要 600 秒、测试要 5 秒；把阈值散落在 engine 各处，
调一次就会漏掉某条分支，最终表现为"偶发"的超时或截断。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, List, Optional, Sequence

from .part import Part, part_size_bytes
from .task import parse_iso

# 默认内联阈值：32 KiB。低于它的产物直接塞进结果，高于它走引用（存储 + sha256 + 一次性 URL）
DEFAULT_INLINE_LIMIT = 32 * 1024


@dataclass
class Budget:
    """一次任务允许消耗的资源上限。"""

    max_attempts: int = 3
    max_seconds: float = 600.0
    max_artifact_bytes: int = 4 * 1024 * 1024
    max_parts: int = 64
    max_depth: int = 4  # 子任务嵌套层数，防 A 派 B、B 又派 A 的无限递归

    def attempts_left(self, attempts: int) -> int:
        """还能重试几次（负数按 0 处理，避免下游出现 `for _ in range(-1)` 这等怪事）。"""
        return max(0, self.max_attempts - int(attempts or 0))

    def attempts_exhausted(self, attempts: int) -> bool:
        return int(attempts or 0) >= self.max_attempts

    def artifact_within(self, size: int) -> bool:
        return int(size or 0) <= self.max_artifact_bytes

    def parts_within(self, count: int) -> bool:
        return int(count or 0) <= self.max_parts

    def depth_ok(self, depth: int) -> bool:
        """depth 是「当前任务在第几层」，从 0 开始数。"""
        return int(depth or 0) <= self.max_depth


def check_deadline(deadline_at: Optional[Any], now: Optional[datetime] = None) -> bool:
    """是否已超过截止时间（True = 超时）。

    deadline 为空表示没有截止时间，永远返回 False；
    时间戳解析失败同样按「没有截止时间」处理——宁可让任务多跑一会儿，
    也不要因为一行坏数据把所有任务瞬间判死。
    """
    deadline = parse_iso(deadline_at) if not isinstance(deadline_at, datetime) else deadline_at
    if deadline is None:
        return False
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current >= deadline


def estimate_parts_bytes(parts: Iterable[Part]) -> int:
    """一组 Part 的总体积（字节）。"""
    total = 0
    for p in parts or ():
        total += part_size_bytes(p)
    return total


def should_inline_artifact(size: int, inline_limit: int = DEFAULT_INLINE_LIMIT) -> bool:
    """产物该内联进结果，还是走引用（存对象存储 + sha256）。

    这是一个代价不对称的取舍：
    - 内联省掉一次 round-trip（客户端拿到结果就能用），但会撑大上下文窗口、日志和
      审计记录；超长 base64 还会让模型输入变贵、让人工排查变瞎；
    - 引用多一次取数，但主链路的报文尺寸恒定，可缓存、可鉴权、可过期回收。
    所以边界取「小于等于阈值就内联」——阈值本身就是上限，配置值可直接当作允许的内联最大字节数。
    """
    return 0 <= int(size or 0) <= int(inline_limit)


class PartChunk(List[Part]):
    """分片结果。

    继承 list 是为了保持 `List[List[Part]]` 的形状（调用方照样能当普通列表用），
    额外带上 `oversize` 标记：单个 Part 本身就超过 max_bytes 时无法再切，
    只能标出来交给调用方决定（通常转成引用而不是硬塞）。
    """

    def __init__(self, parts: Sequence[Part] = (), oversize: bool = False) -> None:
        super().__init__(parts)
        self.oversize = bool(oversize)

    def __repr__(self) -> str:  # 调试时能看到标记，否则 oversize 信息在日志里消失
        return "PartChunk(len={0}, oversize={1})".format(len(self), self.oversize)


def split_parts(parts: Sequence[Part], max_bytes: int) -> List[PartChunk]:
    """按体积把 Part 切成若干块，保持原有顺序。

    超限的单块不做二次切分：Part 是原子的（把一张图劈成两半，两半都不是合法图片）。
    调用方看到 `chunk.oversize` 后应改为引用方式交付。
    """
    chunks: List[PartChunk] = []
    if not parts:
        return chunks
    limit = max(1, int(max_bytes or 1))  # 0 或负数当 1 处理，否则每块都超限

    current: List[Part] = []
    current_size = 0
    for part in parts:
        size = part_size_bytes(part)
        if size > limit:
            # 先把攒好的块收尾，超大成员单独成块
            if current:
                chunks.append(PartChunk(current))
                current = []
                current_size = 0
            chunks.append(PartChunk([part], oversize=True))
            continue
        if current and current_size + size > limit:
            chunks.append(PartChunk(current))
            current = []
            current_size = 0
        current.append(part)
        current_size += size
    if current:
        chunks.append(PartChunk(current))
    return chunks


__all__ = [
    "Budget",
    "PartChunk",
    "DEFAULT_INLINE_LIMIT",
    "check_deadline",
    "estimate_parts_bytes",
    "should_inline_artifact",
    "split_parts",
]
