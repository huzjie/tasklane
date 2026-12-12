"""schema 迁移。

**为什么不用 Alembic / sqlalchemy-migrate 之类的工具？**
本项目的卖点是**零依赖、单文件 SQLite**：``pip install tasklane`` 之后
任何能跑 Python 3.8 的机器（包括只有系统 Python 的容器、离线内网机器）
都能直接起。引入迁移框架意味着引入 ORM 依赖树（Alembic 依赖 SQLAlchemy），
为了几十行 DDL 背上几 MB 依赖不值当。
自己写迁移还有个好处：迁移逻辑是普通的 Python 函数，可以用 ``if`` 判断、
可以读环境变量、可以在迁移里做数据修补，比模板化的迁移脚本灵活。

**为什么迁移必须 idempotent？**
1. 进程重启：启动即 migrate 是最简单可靠的做法，重启一次就 migrate 一次；
2. 并发启动：多个 worker 同时启动，都会调 migrate（我们靠 ``BEGIN IMMEDIATE``
   串行化，但后进来的那个必须能安全地"再跑一遍"而不是报错）；
3. 失败重试：迁移中途崩了，下次还得能接着跑；
4. 演练与回滚：生产库拷一份出来先跑一遍，跑完再跑一遍验证幂等性。
所以 DDL 一律 ``IF NOT EXISTS``，版本号写 meta 用 ``INSERT OR REPLACE``，
每一步都可以重复执行。
"""

import contextlib
import sqlite3
from typing import Callable, Dict, Optional

from .schema import DDL, SCHEMA_VERSION

SCHEMA_VERSION_KEY = "schema_version"
INSTANCE_ID_KEY = "instance_id"


def _v0_to_v1(conn: sqlite3.Connection) -> None:
    """v0（空库）-> v1：建全部表与索引。

    逐条 ``execute`` 而不是 ``executescript``：``executescript`` 会先隐式 COMMIT
    当前事务，那样子句中途失败就无法整体回滚，会留下半套表。
    """
    for stmt in DDL:
        conn.execute(stmt)


# 版本号 -> 迁移函数。键是"目标版本"，函数负责把库从 键-1 迁到 键。
MIGRATIONS: Dict[int, Callable[[sqlite3.Connection], None]] = {
    1: _v0_to_v1,
}


def _as_connection(target) -> sqlite3.Connection:
    """接受 Database 或原始 sqlite3.Connection。"""
    connect = getattr(target, "connect", None)
    if callable(connect):
        return connect()
    return target


def _in_tx(conn: sqlite3.Connection):
    """最小事务包装：已是 autocommit 且不在事务中时显式 BEGIN IMMEDIATE。

    不用 ``Database.transaction()`` 是因为本模块也接受裸连接；
    迁移必须在事务里跑，否则"建到一半失败"会留下不可用的库
    （比如 tasks 建好了、索引没建，性能直接塌掉且没人知道）。
    """
    @contextlib.contextmanager
    def _ctx():
        started = False
        try:
            already = conn.in_transaction
        except sqlite3.Error:  # pragma: no cover
            already = False
        if not already:
            conn.execute("BEGIN IMMEDIATE")
            started = True
        try:
            yield conn
        except BaseException:
            if started:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        else:
            if started:
                conn.execute("COMMIT")

    return _ctx()


def current_version(conn) -> int:
    """读 meta.schema_version。表不存在（全新库）时返回 0。"""
    conn = _as_connection(conn)
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = ?", (SCHEMA_VERSION_KEY,)
        ).fetchone()
    except sqlite3.OperationalError:
        # meta 表都还没有 => 空库 => 版本 0
        return 0
    if row is None:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return 0


def _instance_id() -> str:
    import hashlib
    import os

    return hashlib.sha256(os.urandom(16)).hexdigest()[:16]


def migrate(conn, target_version: Optional[int] = None) -> int:
    """把库迁到 ``target_version``（默认最新），返回迁移后的版本号。"""
    conn = _as_connection(conn)
    target = int(target_version or SCHEMA_VERSION)
    version = current_version(conn)
    if version >= target:
        # 幂等：已是最新就直接返回，重复调用零成本
        return version

    with _in_tx(conn):
        for v in sorted(MIGRATIONS):
            if v <= version or v > target:
                continue
            MIGRATIONS[v](conn)
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                (SCHEMA_VERSION_KEY, str(v)),
            )
            version = v
        # 实例 id 只在首次写入，用于区分"同一个库文件被复制成两份"的排障场景
        row = conn.execute(
            "SELECT value FROM meta WHERE key = ?", (INSTANCE_ID_KEY,)
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                (INSTANCE_ID_KEY, _instance_id()),
            )
    return version


def needs_migration(db) -> bool:
    """库版本落后于代码版本时需要迁移。接受 Database 或连接。"""
    return current_version(db) < SCHEMA_VERSION


__all__ = [
    "MIGRATIONS",
    "migrate",
    "current_version",
    "needs_migration",
    "SCHEMA_VERSION",
]
