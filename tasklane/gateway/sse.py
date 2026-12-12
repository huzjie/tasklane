"""SSE（Server-Sent Events）推送。

为什么用 SSE 而不是 WebSocket：
  * 任务状态是**单向**的（服务端 -> 客户端），SSE 正好只做单向；
  * SSE 是纯 HTTP 长连接，过代理/网关不用升级协议，Nginx 只需要 ``proxy_buffering off``；
  * 客户端用原生 ``EventSource`` 就能接，不用引入库；
  * 断线重连是协议内置的（``Last-Event-ID`` + ``retry:`` 字段），
    而 WebSocket 的重连要客户端自己写——而"任务状态推送"最需要的恰恰是可靠重连。

**必须处理的坑：客户端断开。**
浏览器关标签页、网络切换、curl 被 Ctrl-C，都会让服务端的 ``wfile.write`` 抛
``BrokenPipeError``（Windows 上有时是 ``ConnectionAbortedError``/``ConnectionResetError``）。
不处理的话，一个 60 秒的空转循环会往 stderr 刷几十屏堆栈，日志里真正的错误全被淹没，
而且每次断线都留一个"以为自己还在推"的僵尸线程。
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Generator, Optional

from tasklane.contract import is_terminal

# 客户端断开时可能抛的异常集合（Windows 与 POSIX 不同，全部收下）
_DISCONNECT_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError)


def format_event(event: str, data: Any, id_: Optional[str] = None) -> bytes:
    """按 SSE 规范拼一个事件块。

    规范要求多行 data 每行都要 ``data: `` 前缀；这里用 JSON 单行输出，
    天然规避了多行问题（JSON 的 \\n 是转义过的，不是真换行）。
    """
    if not isinstance(data, str):
        data = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    lines = []
    if id_ is not None:
        lines.append("id: {0}".format(id_))
    lines.append("event: {0}".format(event))
    for line in data.splitlines() or [""]:
        lines.append("data: {0}".format(line))
    lines.append("")
    lines.append("")
    return "\n".join(lines).encode("utf-8")


class SSEWriter:
    """往一个 raw 文件对象（``handler.wfile``）写 SSE。

    设计成"只管写、不管路由"：http 层负责 set 好响应头，本类只负责把事件
    按规范序列化并立刻 flush —— SSE 的实时性完全依赖 flush，
    少一次 flush 就意味着客户端要多等一个缓冲区填满。
    """

    def __init__(self, wfile: Any, extra_headers: Optional[Dict[str, str]] = None) -> None:
        self.wfile = wfile
        self.extra_headers = dict(extra_headers or {})
        self.closed = False
        self.sent = 0

    def _write(self, chunk: bytes) -> bool:
        if self.closed:
            return False
        try:
            self.wfile.write(chunk)
            flush = getattr(self.wfile, "flush", None)
            if callable(flush):
                flush()
            return True
        except _DISCONNECT_ERRORS:
            # 客户端走了：安静地把连接标死，让上层循环自然退出。
            # 这里**不能**抛异常给调用栈——那会变成满屏堆栈（见模块注释）。
            self.closed = True
            return False

    def send_retry(self, ms: int = 3000) -> bool:
        """告诉客户端断线后多久重连。断线重连太快会打爆服务端，太慢客户端等得烦。"""
        return self._write("retry: {0}\n\n".format(int(ms)).encode("ascii"))

    def send_event(self, event: str, data: Any, id_: Optional[str] = None) -> bool:
        ok = self._write(format_event(event, data, id_))
        if ok:
            self.sent += 1
        return ok

    def comment(self, text: str = "keepalive") -> bool:
        """注释行（``: keepalive``）。用于中间代理 60s 空闲超时前保活。"""
        return self._write(": {0}\n\n".format(text).encode("utf-8"))

    def close(self) -> None:
        self.closed = True


def _terminal_state_str(value: Any) -> bool:
    if not value:
        return False
    try:
        return is_terminal(value)
    except Exception:  # noqa: BLE001 - 未知状态名不该打断流
        return False


def stream_task_events(
    repo: Any,
    task_id: str,
    since_seq: int = 0,
    poll: float = 0.3,
    idle_timeout: float = 60.0,
    task_repo: Any = None,
) -> Generator[Dict[str, Any], None, None]:
    """按 seq 增量产出事件，任务到终态后自动结束。

    终止条件有三个，缺一个就会出问题：
      1. **终态**：已经没有任何后续事件会产生，继续等就是空转；
      2. **空闲超时**：任务卡在 working 但 worker 已死，客户端不该被无限挂着
         （由调用方决定超时后是重连还是报错）；
      3. **调用方停止迭代**：生成器被 close() 时会抛 GeneratorExit，
         上层的 try/finally 负责关连接。

    注意 ``since_seq`` 是**排他**的（``seq > since_seq``）：客户端传
    ``Last-Event-ID`` 时应传"最后一次收到的 seq"，重放会重复推同一条事件，
    对幂等客户端无害，但对"追加文本"型客户端会重复追加。
    """
    cursor = int(since_seq or 0)
    last_seen_state: Any = None
    deadline = time.monotonic() + max(1.0, float(idle_timeout))
    first = True
    poll = max(0.02, float(poll or 0.3))

    while True:
        rows = []
        if repo is not None:
            try:
                rows = repo.list_for_task(task_id, cursor) or []
            except Exception:  # noqa: BLE001 - 库暂时不可用：等下一轮，不要断流
                rows = []

        if rows:
            for row in rows:
                seq = int(row.get("seq") or 0)
                if seq:
                    cursor = seq
                state = row.get("to_state") or last_seen_state
                if state:
                    last_seen_state = state
                yield row
                if _terminal_state_str(state):
                    # 终态：再捞一次新事件的机会都不给，直接收尾。
                    # 状态迁移是终态后唯一的写入口，此时不会再有后续事件。
                    return
            deadline = time.monotonic() + max(1.0, float(idle_timeout))
            first = False
            continue

        # 没有新事件：先看看任务本身是不是已经终态（可能事件被 prune 掉了）
        if task_repo is not None:
            try:
                view = task_repo.try_get(task_id)
            except Exception:  # noqa: BLE001
                view = None
            if view is None:
                if first:
                    # 首轮就查不到任务：让上层回 404 更合适，这里直接结束
                    return
                return
            state = getattr(view, "state", None)
            if _terminal_state_str(state):
                # 事件表可能被 gc 裁掉了终态事件，但任务状态仍是权威事实
                yield {
                    "seq": cursor,
                    "task_id": task_id,
                    "event_type": "terminal",
                    "from_state": None,
                    "to_state": getattr(state, "value", state),
                    "message": "",
                    "data": None,
                    "at": getattr(view, "updated_at", ""),
                    "actor": "gateway",
                }
                return

        first = False
        if time.monotonic() >= deadline:
            # 空闲超时：不是错误，调用方（http 层）会发一个 end 事件并关连接
            return
        time.sleep(poll)


class SSEStream:
    """HTTP handler 与 SSE 之间的"延迟响应"标记。

    router 的 handler 统一返回 JSON，但 SSE 无法"先返回再写"。
    所以 handler 返回这个对象，由 http 层识别后接管 wfile 开始推流。
    这比让 handler 直接拿 wfile 干净：handler 不需要知道 HTTP 的任何细节。
    """

    def __init__(
        self,
        events: Any,
        headers: Optional[Dict[str, str]] = None,
        status: int = 200,
    ) -> None:
        # events 可以是生成器函数（每次调用产生新生成器）或可迭代对象
        self._events = events
        self.headers = dict(headers or {})
        self.status = int(status)

    def iterator(self) -> Generator[Dict[str, Any], None, None]:
        factory = self._events
        if callable(factory):
            return factory()
        return iter(factory)


__all__ = [
    "format_event",
    "SSEWriter",
    "SSEStream",
    "stream_task_events",
]
