"""``python -m tasklane`` 入口。

只做一件事：把控制权交给 cli.main，并把返回值变成进程退出码。
``tasklane/__init__.py`` 由项目负责人维护，这里不碰它——
本文件依赖"命名空间包"即可工作（目录下有 __main__.py 就能 ``python -m tasklane``）。
"""

from .cli.main import main

if __name__ == "__main__":
    raise SystemExit(main())
