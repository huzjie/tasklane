"""纯文本 UI 工具。

命令行工具没有前端，用户对"好不好用"的全部感受就来自这几行输出：
列对齐、状态一眼可辨、进度看得见。所以这里只做三件事并把它们做对：

1. **宽度估算**（``_display_width``）—— 中文/emoji 占两个终端列宽，日文假名、
   全角标点也是。不处理的话，只要有一行含中文，整张表的列就会歪。
   这是终端工具最常见的视觉 bug，也是唯一必须自己实现的"算法"（标准库
   没有 wcwidth，而为了它引依赖不值当）。
2. **颜色**（``color``）—— 但只在 tty 下开。CI 日志里带 ANSI 转义码会让
   ``grep``/``jq``/日志检索全部失效，而且 ``NO_COLOR`` 已经是行业约定。
3. **状态徽章**（``state_badge``）—— 状态是任务平台最重要的一个字，
   用颜色把它变成 0.2 秒可读的信息，而不是让人去比对长字符串。
"""

from __future__ import annotations

import json
import os
import re
import sys
import unicodedata
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

# ANSI 转义序列没有显示宽度，但会占字节。表格里既有"已上色的徽章"又有普通文本，
# 不做剥离的话，带颜色的单元格会被算成宽 10+，整列直接歪掉。
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

_CODE = {
    "red": "31",
    "green": "32",
    "yellow": "33",
    "cyan": "36",
    "bold": "1",
    "dim": "2",
}


def _color_enabled() -> bool:
    """是否输出颜色。

    三个条件缺一不可：
      * 标准输出是 tty（重定向到文件/管道时不该有转义码）；
      * 没有设置 ``NO_COLOR``（约定：只要变量存在就关色，值是什么都算）；
      * 没有显式 ``TASKLANE_NO_COLOR``（给"我就要纯文本"的用户一个开关）。
    每次调用都重新判断（而不是模块级缓存），因为测试里会替换 sys.stdout。
    """
    if os.environ.get("NO_COLOR") is not None:
        return False
    if os.environ.get("TASKLANE_NO_COLOR"):
        return False
    try:
        return bool(sys.stdout.isatty())
    except Exception:  # noqa: BLE001 - 某些嵌入式 stdout 没有 isatty
        return False


def color(text: Any, name: str) -> str:
    """给文本上色；不支持的颜色名原样返回（不抛错，展示层不该打断命令）。"""
    body = str(text)
    code = _CODE.get(str(name))
    if not code or not _color_enabled():
        return body
    return "\x1b[{0}m{1}\x1b[0m".format(code, body)


def _char_width(ch: str) -> int:
    """单字符终端宽度。

    规则与 wcwidth 的粗粒度版本一致：
      * 组合字符（重音、变音符号）宽度 0，它们叠加在前一个字符上；
      * East Asian Width 为 W(ide)/F(ullwidth) 的算 2（中文、日文假名、全角标点）；
      * 其余算 1。
    这套规则在绝大多数终端里足够准确；真正的边界情况（emoji 序列、
    零宽连接符）在本项目的输出里不会出现，没必要为它引入完整 wcwidth 表。
    """
    if not ch:
        return 0
    if unicodedata.combining(ch):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def _display_width(text: Any) -> int:
    """字符串在终端里占几列（先剥 ANSI 转义码）。"""
    plain = _ANSI_RE.sub("", str(text))
    return sum(_char_width(ch) for ch in plain)


def _pad(text: Any, width: int, align: str = "<") -> str:
    """按**显示宽度**补齐（不是按 len 补）。"""
    body = str(text)
    gap = max(0, int(width) - _display_width(body))
    if align == ">":
        return " " * gap + body
    if align == "^":
        left = gap // 2
        return " " * left + body + " " * (gap - left)
    return body + " " * gap


def truncate(text: Any, n: int) -> str:
    """按显示宽度截断，超出部分用 ``…`` 替换。

    注意截断判断也必须用显示宽度：``"中文中文"[:5]`` 得到 4 个中文（宽 8），
    放进宽 5 的列里照样溢出。
    """
    body = _ANSI_RE.sub("", str(text if text is not None else ""))
    limit = int(n)
    if limit <= 0:
        return ""
    if _display_width(body) <= limit:
        return body
    if limit == 1:
        return "…"
    out: List[str] = []
    used = 0
    for ch in body:
        w = _char_width(ch)
        if used + w > limit - 1:  # 留一列给省略号
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def table(
    headers: Sequence[Any],
    rows: Iterable[Sequence[Any]],
    align: Optional[Sequence[str]] = None,
) -> str:
    """等宽表格（中文对齐正确）。

    ``align`` 每个元素是 ``<`` / ``>`` / ``^``；缺省全部左对齐。
    数字列建议传 ``>``——右对齐的数字列才能让量级一眼可比。
    """
    header_cells = [str(h) for h in headers]
    columns = len(header_cells)
    data: List[List[str]] = []
    for row in rows:
        cells = list(row or [])
        line = []
        for index in range(columns):
            value = cells[index] if index < len(cells) else ""
            line.append("" if value is None else str(value))
        data.append(line)

    widths = [_display_width(cell) for cell in header_cells]
    for line in data:
        for index, cell in enumerate(line):
            width = _display_width(cell)
            if width > widths[index]:
                widths[index] = width

    aligns = list(align or [])
    while len(aligns) < columns:
        aligns.append("<")

    def render(cells: Sequence[str]) -> str:
        padded = [_pad(cells[i], widths[i], aligns[i]) for i in range(columns)]
        # rstrip：行尾空格在有些终端里会造成换行，也让 diff 变脏
        return "  ".join(padded).rstrip()

    lines = [render(header_cells), "  ".join("-" * w for w in widths).rstrip()]
    for line in data:
        lines.append(render(line))
    return "\n".join(lines)


def bar(fraction: float, width: int = 24) -> str:
    """进度条。fraction 会被夹到 [0,1]，避免外部传 1.4 时画出一个超长条。"""
    try:
        value = float(fraction)
    except (TypeError, ValueError):
        value = 0.0
    value = max(0.0, min(1.0, value))
    width = max(4, int(width))
    filled = int(round(value * width))
    body = "█" * filled + "░" * (width - filled)
    return "[{0}] {1:3.0f}%".format(body, value * 100)


def kv(pairs: Iterable[Tuple[Any, Any]], indent: int = 0) -> str:
    """``key: value`` 对齐输出。键宽按最长键算（含中文）。"""
    items = [(str(k), "" if v is None else str(v)) for k, v in pairs]
    if not items:
        return ""
    width = max(_display_width(k) for k, _ in items)
    pad = " " * max(0, int(indent))
    return "\n".join(
        "{0}{1}: {2}".format(pad, _pad(k, width), v) for k, v in items
    )


# 状态 -> (符号, 颜色)。符号让色盲用户也能靠形状区分，颜色只是冗余信息。
_BADGES: Dict[str, Tuple[str, str]] = {
    "SUBMITTED": ("…", "dim"),
    "WORKING": ("●", "cyan"),
    "INPUT_REQUIRED": ("◐", "yellow"),
    "AUTH_REQUIRED": ("⚿", "yellow"),
    "COMPLETED": ("✔", "green"),
    "FAILED": ("✘", "red"),
    "CANCELED": ("⊘", "dim"),
    "CANCELLED": ("⊘", "dim"),
    "REJECTED": ("✘", "red"),
    "UNSPECIFIED": ("?", "dim"),
}


def state_badge(state: Any) -> str:
    """状态徽章：``● working``（带色）。

    同时接受 A2A（``TASK_STATE_WORKING``）与 MCP（``working``）两种写法，
    CLI 里到处都要展示状态，调用方不该关心当前数据来自哪套协议。
    """
    raw = str(getattr(state, "value", state) or "")
    if raw.upper().startswith("TASK_STATE_"):
        raw = raw[len("TASK_STATE_"):]
    key = raw.upper()
    symbol, tone = _BADGES.get(key, ("·", "dim"))
    label = raw.lower() or "unknown"
    return "{0} {1}".format(color(symbol, tone), color(label, tone))


def print_json(obj: Any) -> None:
    """格式化 JSON（中文不转义，方便人直接读）。"""
    print(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=False, default=str))


def print_table(headers, rows, align=None) -> None:
    print(table(headers, rows, align))


def ok_line(text: str) -> str:
    return "{0} {1}".format(color("✔", "green"), text)


def warn_line(text: str) -> str:
    return "{0} {1}".format(color("△", "yellow"), text)


def err_line(text: str) -> str:
    return "{0} {1}".format(color("✘", "red"), text)


def dim(text: str) -> str:
    return color(text, "dim")


def human_bytes(size: Any) -> str:
    """字节数转人话（产物大小展示用）。"""
    try:
        value = float(size or 0)
    except (TypeError, ValueError):
        return "0 B"
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    idx = 0
    while value >= 1024 and idx < len(units) - 1:
        value /= 1024.0
        idx += 1
    if idx == 0:
        return "{0:.0f} {1}".format(value, units[idx])
    return "{0:.1f} {1}".format(value, units[idx])


def human_age(seconds: Any) -> str:
    """秒数转"3m12s"这种紧凑形式（事件流里看时间差用）。"""
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return "-"
    if total < 0:
        total = 0
    if total < 60:
        return "{0}s".format(total)
    if total < 3600:
        return "{0}m{1:02d}s".format(total // 60, total % 60)
    if total < 86400:
        return "{0}h{1:02d}m".format(total // 3600, (total % 3600) // 60)
    return "{0}d{1:02d}h".format(total // 86400, (total % 86400) // 3600)


__all__ = [
    "color",
    "table",
    "bar",
    "truncate",
    "kv",
    "state_badge",
    "print_json",
    "print_table",
    "ok_line",
    "warn_line",
    "err_line",
    "dim",
    "_display_width",
    "human_bytes",
    "human_age",
]
