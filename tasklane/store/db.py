"""SQLite 连接与事务管理。

**为什么是"单连接 + RLock"而不是 thread-local 每线程一个连接？**

两种做法的取舍：

1. thread-local 连接池：每线程一条 ``sqlite3.Connection``，读并发好。
   代价是——连接数随线程数增长，每个连接都有页缓存和文件描述符；
   更重要的是 SQLite 的写锁是**全库级**的，多连接并不能提升写并发，
   反而更容易撞上 ``SQLITE_BUSY``（一个线程持写锁时其余线程全在等）。

2. 单连接 + ``threading.RLock`` 串行化：所有线程共享一条连接，
   靠一把可重入锁把访问排成队。

本项目选 2。理由是：
  * 单机单进程编排层的瓶颈在任务本身的执行，不在 SQLite 的吞吐；
  * 只有一个连接就只有一个事务状态机，``transaction()`` 的嵌套 SAVEPOINT
    逻辑简单可靠；多连接时"嵌套"会退化成两个独立事务，semantics 完全不同；
  * 省 fd 和内存，容器里 ulimit 紧张时不会莫名其妙 EMFILE；
  * 少了 ``SQLITE_BUSY`` 的一大半来源。

代价说清楚：并发度受限（写请求被串行化），跨进程访问仍要靠 ``busy_timeout``
和 WAL 兜底。如果将来真遇到"读写必须并行"的压力，正确的做法不是拆连接，
而是把读请求走单独的只读连接（WAL 下可行），而不是把写也拆开。

**安全约定**：本子包所有 SQL 的**值**一律走 ``?`` 参数绑定，
禁止 f-string 拼 SQL、禁止 ``%`` / ``+`` 拼接用户输入。
唯一允许拼接的是标识符（表名、列名、占位符个数），且来源必须是代码常量白名单
（见 ``table_counts`` 与 ``TaskRepo._safe_order``）。
"""

import contextlib
import os
import sqlite3
import threading
from typing import Any, Dict, Iterator, List, Optional

from .schema import DDL, PRAGMAS

# 需要统计行数的表（固定白名单，用于 table_counts；表名不能来自外部输入）
_TABLES: List[str] = [
    "tasks",
    "task_events",
    "artifacts",
    "messages",
    "idempotency",
    "meta",
    "leases",
]


class Database:
    """一个 SQLite 库的句柄：连接、PRAGMA、事务。

    用法::

        db = Database("/tmp/tasklane.db")
        with db.transaction() as conn:
            conn.execute("INSERT INTO tasks ... VALUES (?, ?)", (a, b))

    注意：``isolation_level=None`` 让 sqlite3 模块**不做隐式事务管理**，
    一切 BEGIN/COMMIT 都由本类的 ``transaction()`` 显式发起。这是必须的——
    否则 ``sqlite3`` 会在每条 DML 前偷偷 BEGIN，我们的 ``BEGIN IMMEDIATE``
    就会报 "cannot start a transaction within a transaction"，
    而且"读后写"会在没有写锁的情况下发生，失去 CAS 的意义。
    """

    def __init__(self, path: str = ":memory:", timeout: float = 5.0) -> None:
        self.path = path
        self.timeout = timeout
        # RLock 而非 Lock：transaction() 内部会调用 connect()/execute()，
        # 这些方法也要拿锁，同一线程重入必须放行。
        self._lock = threading.RLock()
        # 事务嵌套深度必须**按线程**记，它是执行栈的属性，不是库的属性。
        self._local = threading.local()
        self._conn: Optional[sqlite3.Connection] = None

    # ------------------------------------------------------------------ 连接
    def _ensure_parent_dir(self) -> None:
        """文件库自动建父目录。

        踩坑：``sqlite3.connect("./data/x.db")`` 在父目录不存在时只会抛
        "unable to open database file"，既不说是哪个目录、也不说缺什么，
        排查一次浪费半小时。
        """
        if self.path in (":memory:", "") or self.path.startswith("file:"):
            return
        parent = os.path.dirname(os.path.abspath(self.path))
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)

    def connect(self) -> sqlite3.Connection:
        """返回共享连接（惰性创建），并已应用全部 PRAGMA。"""
        with self._lock:
            if self._conn is None:
                self._ensure_parent_dir()
                conn = sqlite3.connect(
                    self.path,
                    timeout=self.timeout,
                    check_same_thread=False,  # 跨线程共享 + RLock 串行化，见模块注释
                    isolation_level=None,  # 手动事务，见类注释
                )
                conn.row_factory = sqlite3.Row
                for pragma in PRAGMAS:
                    conn.execute(pragma)
                self._conn = conn
            return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    # 有未提交事务时直接 close 会静默丢弃，先尽力回滚
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                self._conn.close()
                self._conn = None

    # ------------------------------------------------------------------ 事务
    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """事务上下文管理器：最外层 ``BEGIN IMMEDIATE``，嵌套降级为 SAVEPOINT。

        为什么是 ``BEGIN IMMEDIATE`` 而不是默认的 ``BEGIN``（deferred）？
        deferred 事务在第一条**写**语句才拿写锁。于是"先 SELECT 判断、再 UPDATE"
        的代码在并发下会看到同一份旧快照，两个事务都以为自己可以写，
        最终后写的覆盖先写的（丢更新）。``IMMEDIATE`` 在 BEGIN 时就拿写锁，
        把冲突提前到事务开始，配合 CAS 语句才能保证正确性。

        嵌套为什么降级成 SAVEPOINT？
        SQLite 不支持嵌套事务，第二条 ``BEGIN`` 直接报错。但 repo 方法之间
        天然会互相调用（例如 transition 内部可能想复用 update），
        上层想"把这些包成一个原子操作"，下层方法又想自己保证原子性。
        SAVEPOINT 让内层出错只回滚内层，外层可以选择继续或整体回滚，
        这正是嵌套事务该有的语义。注意 SAVEPOINT 名带深度，保证同名不互相覆盖。
        """
        conn = self.connect()
        with self._lock:
            depth = getattr(self._local, "depth", 0)
            sp_name = "tasklane_sp_%d" % depth
            if depth == 0:
                conn.execute("BEGIN IMMEDIATE")
            else:
                conn.execute("SAVEPOINT %s" % sp_name)  # 标识符由代码生成，非用户输入
            self._local.depth = depth + 1
            try:
                yield conn
            except BaseException:
                self._local.depth = depth
                try:
                    if depth == 0:
                        conn.execute("ROLLBACK")
                    else:
                        conn.execute("ROLLBACK TO %s" % sp_name)
                        conn.execute("RELEASE %s" % sp_name)
                except sqlite3.Error:
                    # 事务可能已被 SQLite 自己中止（如约束冲突后的自动回滚），
                    # 此时再 ROLLBACK 会报 "no transaction is active"，忽略即可。
                    pass
                raise
            else:
                self._local.depth = depth
                try:
                    if depth == 0:
                        conn.execute("COMMIT")
                    else:
                        conn.execute("RELEASE %s" % sp_name)
                except sqlite3.Error:
                    # COMMIT 失败（典型：SQLITE_BUSY 在 checkpoint 时）必须回滚，
                    # 否则连接停在半开事务里，后续所有写都怪异地失败。
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise

    def in_transaction(self) -> bool:
        return (getattr(self._local, "depth", 0) > 0) or self.connect().in_transaction

    # ------------------------------------------------------------------ 维护
    def executescript_ddl(self) -> None:
        """执行 schema.DDL 全部建表语句（幂等，全是 IF NOT EXISTS）。

        仅用于"新建库"或测试里快速搭骨架；正式升级路径走 ``migrations.migrate``，
        因为迁移要能写 meta.schema_version 并逐版本追加。
        """
        with self._lock:
            conn = self.connect()
            for stmt in DDL:
                conn.execute(stmt)

    def table_counts(self) -> Dict[str, int]:
        """各表行数。表名来自固定白名单，不是用户输入。"""
        out: Dict[str, int] = {}
        with self._lock:
            conn = self.connect()
            for table in _TABLES:
                row = conn.execute('SELECT COUNT(*) FROM "%s"' % table).fetchone()
                out[table] = int(row[0]) if row is not None else 0
        return out

    def vacuum(self) -> None:
        """整理碎片。VACUUM 不能在事务里跑，且会长时间持锁。"""
        with self._lock:
            if self.in_transaction():
                raise sqlite3.OperationalError("cannot VACUUM from within a transaction")
            self.connect().execute("VACUUM")

    def pragma(self, name: str) -> Any:
        """读一个 PRAGMA 的第一列。

        name 是**标识符**（如 "journal_mode"），不是值；
        SQL 参数绑定只能绑值、不能绑标识符，所以这里只能拼接。
        调用方只允许传代码里的常量，禁止把外部输入传进来。
        """
        with self._lock:
            cur = self.connect().execute("PRAGMA " + name)
            row = cur.fetchone()
            if row is None:
                return None
            return tuple(row) if len(row) > 1 else row[0]

    def integrity_check(self) -> str:
        with self._lock:
            row = self.connect().execute("PRAGMA integrity_check").fetchone()
            return str(row[0]) if row is not None else "unknown"

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return "<Database path=%r open=%s>" % (self.path, self._conn is not None)

    def __enter__(self) -> "Database":
        self.connect()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


class MemoryDatabase(Database):
    """纯内存库，测试和本地 dry-run 用。进程退出即消失。"""

    def __init__(self, timeout: float = 5.0) -> None:
        super().__init__(path=":memory:", timeout=timeout)
