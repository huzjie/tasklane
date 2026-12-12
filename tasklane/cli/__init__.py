"""tasklane 命令行层（cli）。

一个纯标准库的 argparse CLI，把 gateway + store 的能力包成可脚本化的命令：

  * ``tasklane task  list|show|submit|cancel|resume|events|artifacts``
  * ``tasklane run   worker|serve|replay``（``tasklane worker`` / ``serve`` 为快捷方式）
  * ``tasklane ops   gc|vacuum|export|import|bench``
  * ``tasklane doctor`` / ``tasklane version``

设计约束：
  * **输出对人友好、对脚本可用**：默认渲染表格/徽章，``--json`` 时输出纯 JSON；
  * **退出码有语义**：0 成功 / 1 失败 / 2 用法错 / 3 冲突（见 const.py）；
  * **不要在 CLI 里写业务判断**：校验一律走 contract，读写一律走 store 的 repo。
"""

from __future__ import annotations

from . import cmd_doctor, cmd_ops, cmd_run, cmd_task, ui
from .const import (
    EXIT_CONFLICT,
    EXIT_FAIL,
    EXIT_OK,
    EXIT_USAGE,
    __version__,
)
from .main import RuntimeHandle, build_parser, main, make_runtime

__all__ = [
    "__version__",
    "EXIT_OK",
    "EXIT_FAIL",
    "EXIT_USAGE",
    "EXIT_CONFLICT",
    "main",
    "build_parser",
    "make_runtime",
    "RuntimeHandle",
    "ui",
    "cmd_task",
    "cmd_run",
    "cmd_ops",
    "cmd_doctor",
]
