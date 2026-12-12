"""tasklane 持久层（store）。

对外只暴露"能直接用"的东西：连接、五个 repo、事务工具、迁移函数。
内部模块（schema 的 DDL、各 repo 的私有 helper）不在这里 re-export，
避免调用方绕过 repo 直接拼 SQL —— 那样所有 CAS 和参数绑定的保证都白费了。

典型用法::

    from tasklane.store import open_store

    db, tasks, events, leases, artifacts, idem = open_store("./data/tasklane.db")
    ...
    db.close()
"""

from typing import Optional, Tuple

from .artifacts import DEFAULT_INLINE_LIMIT, ArtifactRepo
from .db import Database, MemoryDatabase
from .events import EventRepo
from .idempotency import IDEM_CONFLICT, IdemRepo, make_fingerprint
from .leases import LeaseRepo
from .migrations import current_version, migrate, needs_migration
from .schema import SCHEMA_VERSION
from .tasks import TaskRepo
from .tx import atomic, retry_on_conflict

__all__ = [
    "Database",
    "MemoryDatabase",
    "TaskRepo",
    "EventRepo",
    "LeaseRepo",
    "ArtifactRepo",
    "IdemRepo",
    "atomic",
    "retry_on_conflict",
    "migrate",
    "SCHEMA_VERSION",
    # 下面这些不是"核心导出"，但调用方几乎一定会用到，顺手放出来
    "open_store",
    "current_version",
    "needs_migration",
    "make_fingerprint",
    "IDEM_CONFLICT",
    "DEFAULT_INLINE_LIMIT",
]


def open_store(
    path: str = ":memory:",
    blob_dir: Optional[str] = None,
    timeout: float = 5.0,
) -> Tuple[Database, TaskRepo, EventRepo, LeaseRepo, ArtifactRepo, IdemRepo]:
    """一次完成"建连接 + 迁移 + 装配 repo"，返回六元组。

    为什么要提供这个工厂：
      * 调用方漏了 migrate 就会在全表都不存在的库上跑，报错还很难懂
        （"no such table: tasks" 出现在业务代码深处）；
      * repo 需要共享**同一个** Database 实例（同一个连接、同一把锁）。
        如果每个 repo 自己 new 一个 Database，就变成多连接多锁，
        ``transaction()`` 的嵌套语义直接被破坏，CAS 的原子性也随之失效。
        这里一次性装配，从源头杜绝这种误用。

    blob_dir 是外置产物目录；不传则大产物无法落盘（put 会抛 StoreError），
    小产物仍可 inline 存储。
    """
    db = Database(path=path, timeout=timeout)
    db.connect()
    migrate(db)
    return (
        db,
        TaskRepo(db),
        EventRepo(db),
        LeaseRepo(db),
        ArtifactRepo(db, blob_dir=blob_dir),
        IdemRepo(db),
    )
