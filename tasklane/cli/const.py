"""CLI 常量：版本号、默认配置、退出码。

**退出码为什么值得单列成常量：**
命令行工具的价值一半在"能被脚本调用"，而脚本判断成败只看退出码。
把 ``0/1/2/3`` 散落在各处 return 里，迟早出现"冲突返回 1、普通失败也返回 1"，
于是 CI 无法区分"要重试"和"要人工改参数"。这里固定四个语义：

  * ``EXIT_OK``      成功；
  * ``EXIT_FAIL``    运行失败（任务失败、库错误），可重试；
  * ``EXIT_USAGE``   调用方式错（参数不合法、id 不存在、状态非法），改参数再来；
  * ``EXIT_CONFLICT`` 并发冲突（乐观锁/幂等/重复提交），退避重试可能成功。
"""

from __future__ import annotations

import os
from typing import Any, Dict

__version__ = "1.0.0"

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_USAGE = 2
EXIT_CONFLICT = 3

# 默认数据库路径：环境变量优先，因为没有比"部署脚本里 DB 路径写死"更常见的配置事故
DEFAULT_DB_PATH = os.environ.get("TASKLANE_DB", "tasklane.db")

DEFAULT_HOST = os.environ.get("TASKLANE_HOST", "127.0.0.1")
DEFAULT_PORT = int(os.environ.get("TASKLANE_PORT", "8787"))
DEFAULT_WORKERS = int(os.environ.get("TASKLANE_WORKERS", "4"))
DEFAULT_LANE = os.environ.get("TASKLANE_LANE", "default")

# 表格/输出的默认分页，避免一次 list 把十万行打到终端
DEFAULT_LIMIT = 20

# CLI 传给网关的默认配置（与 gateway.rpc.DEFAULT_CONFIG 同形，便于直接覆盖）
DEFAULT_CONFIG: Dict[str, Any] = {
    "name": "tasklane",
    "version": __version__,
    "protocol_version": "2026-07-28",
    "quick_tool_seconds": 5.0,
    "sse_poll": 0.3,
    "sse_idle_timeout": 60.0,
    "cors_origin": "*",
    "anonymous_allowed": True,
    "request_state_key": os.environ.get("TASKLANE_STATE_KEY", "tasklane-dev-request-state-key"),
}

# 状态展示用的色名映射（ui.state_badge 用；避免在渲染代码里散落魔法字符串）
STATE_COLORS: Dict[str, str] = {
    "SUBMITTED": "dim",
    "WORKING": "cyan",
    "INPUT_REQUIRED": "yellow",
    "AUTH_REQUIRED": "yellow",
    "COMPLETED": "green",
    "FAILED": "red",
    "CANCELED": "dim",
    "CANCELLED": "dim",
    "REJECTED": "red",
}


def shortcut_state(value: str) -> str:
    """把两种命名（MCP 小写 / A2A 大写）归一成大写的短名。

    库里存的是 A2A 的 ``TASK_STATE_WORKING``，CLI 里用户习惯敲 ``working``；
    两边都要能匹配，否则 ``tasklane list --state working`` 会静默查不到东西。
    """
    if not value:
        return ""
    text = str(value).strip()
    if text.upper().startswith("TASK_STATE_"):
        text = text[len("TASK_STATE_"):]
    return text.upper()
