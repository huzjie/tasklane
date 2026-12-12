"""``tasklane doctor``：体检。

**为什么要一个"体检"命令，而不是让用户自己跑 PRAGMA：**

这套系统的典型故障不是"崩溃"，而是"看起来在跑其实不动"：
租约过期没回收导致任务永远被占、SQLite 停在 rollback journal 导致轮询把写锁死、
schema 停在旧版本导致某列读不出来、时钟漂移导致 ``lease_expires_at < now`` 永远为假。
这些问题的共同点是**没有任何异常抛出**，只在行为上表现为"卡住"。

doctor 把这类"沉默故障"变成一张明确的清单：每一项的输出都必须是
``✓ 通过 / △ 提醒 / ✗ 失败 + 结论``，最后给出总数。判断标准尽量写死成阈值
（例如租约过期数 > 0 就是提醒），避免"看人经验"。

设计纪律：
  * 每一项独立 try/except —— 体检命令本身绝不能因为某项检查出错而中断，
    否则最需要它的时候（库已经半坏）它反而跑不起来；
  * 只读为主 —— 除写权限探测外不改任何数据。
"""

from __future__ import annotations

import os
import socket
import sqlite3
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from tasklane.contract import (
    A2aTaskState,
    TERMINAL_STATES,
    now_iso,
    parse_iso,
)

from . import ui
from .const import EXIT_FAIL, EXIT_OK


class Report:
    """体检结果收集器。"""

    def __init__(self) -> None:
        self.items: List[Tuple[str, str, str]] = []  # (status, name, detail)

    def ok(self, name: str, detail: str = "") -> None:
        self.items.append(("ok", name, detail))

    def warn(self, name: str, detail: str = "") -> None:
        self.items.append(("warn", name, detail))

    def fail(self, name: str, detail: str = "") -> None:
        self.items.append(("fail", name, detail))

    def counts(self) -> Tuple[int, int, int]:
        passed = sum(1 for s, _, _ in self.items if s == "ok")
        warned = sum(1 for s, _, _ in self.items if s == "warn")
        failed = sum(1 for s, _, _ in self.items if s == "fail")
        return passed, warned, failed

    def render(self, as_json: bool = False) -> str:
        passed, warned, failed = self.counts()
        if as_json:
            import json

            return json.dumps(
                {
                    "items": [{"status": s, "name": n, "detail": d} for s, n, d in self.items],
                    "summary": {"total": len(self.items), "passed": passed, "warned": warned, "failed": failed},
                },
                ensure_ascii=False,
                indent=2,
            )
        lines: List[str] = []
        for status, name, detail in self.items:
            if status == "ok":
                mark = ui.color("✓", "green")
            elif status == "warn":
                mark = ui.color("△", "yellow")
            else:
                mark = ui.color("✗", "red")
            line = "{0} {1}".format(mark, name)
            if detail:
                line += "  " + ui.dim(detail)
            lines.append(line)
        lines.append("")
        lines.append(
            "检查 {0} 项：通过 {1}，提醒 {2}，失败 {3}".format(len(self.items), passed, warned, failed)
        )
        return "\n".join(lines)


def _conn(rt: Any) -> Any:
    db = getattr(rt, "db", None)
    if db is None:
        raise RuntimeError("未装配 Database")
    return db.connect()


def _scalar(conn: Any, sql: str, params: Tuple[Any, ...] = ()) -> Any:
    row = conn.execute(sql, params).fetchone()
    if row is None:
        return None
    return row[0]


# ---------------------------------------------------------------- 各项检查


def check_python(report: Report) -> None:
    version = sys.version_info
    text = "{0}.{1}.{2}".format(version[0], version[1], version[2])
    if version[:2] >= (3, 8):
        report.ok("Python 版本", text)
    else:
        report.fail("Python 版本", "{0}（需要 >= 3.8）".format(text))


def check_sqlite(report: Report) -> None:
    text = sqlite3.sqlite_version
    version = sqlite3.sqlite_version_info
    if version >= (3, 35, 0):
        report.ok("SQLite 版本", "{0}（支持 RETURNING，claim_due 走单语句原子抢占）".format(text))
    elif version >= (3, 31, 0):
        report.warn("SQLite 版本", "{0}（无 RETURNING，claim_due 退化为 SELECT+CAS，慢但正确）".format(text))
    else:
        report.fail("SQLite 版本", "{0}（过旧，建议升级到 >= 3.35）".format(text))


def check_journal(rt: Any, report: Report) -> None:
    conn = _conn(rt)
    mode = str(_scalar(conn, "PRAGMA journal_mode") or "").lower()
    if mode == "wal":
        report.ok("journal_mode", "WAL（读不阻塞写，轮询安全）")
    else:
        # 非 WAL 时写事务会阻塞所有读，轮询场景下会表现为"偶发超时"
        report.warn("journal_mode", "{0}（建议 WAL：ALTER 前请先停写）".format(mode or "unknown"))


def check_synchronous(rt: Any, report: Report) -> None:
    conn = _conn(rt)
    value = _scalar(conn, "PRAGMA synchronous")
    # 0=OFF 1=NORMAL 2=FULL 3=EXTRA
    mapping = {0: "OFF", 1: "NORMAL", 2: "FULL", 3: "EXTRA"}
    label = mapping.get(int(value or 0), str(value))
    if label in ("NORMAL", "FULL", "EXTRA"):
        report.ok("synchronous", label)
    else:
        report.warn("synchronous", "{0}（断电可能损坏库，建议 NORMAL 及以上）".format(label))


def check_schema_version(rt: Any, report: Report) -> None:
    from tasklane.store.migrations import current_version
    from tasklane.store.schema import SCHEMA_VERSION

    conn = _conn(rt)
    version = current_version(conn)
    if version == SCHEMA_VERSION:
        report.ok("schema 版本", "v{0}".format(version))
    elif version < SCHEMA_VERSION:
        report.warn("schema 版本", "v{0} < 代码 v{1}，启动时会自动迁移".format(version, SCHEMA_VERSION))
    else:
        report.fail("schema 版本", "库 v{0} > 代码 v{1}（代码版本落后于库，切勿降级运行）".format(version, SCHEMA_VERSION))


def check_integrity(rt: Any, report: Report) -> None:
    """``PRAGMA quick_check``：比 integrity_check 快一个数量级，能抓出绝大多数损坏。"""
    conn = _conn(rt)
    row = conn.execute("PRAGMA quick_check").fetchone()
    result = str(row[0]) if row is not None else "unknown"
    if result.lower() == "ok":
        report.ok("完整性 quick_check", "ok")
    else:
        report.fail("完整性 quick_check", ui.truncate(result, 80))


def check_table_counts(rt: Any, report: Report) -> None:
    db = getattr(rt, "db", None)
    if db is None:
        report.fail("表行数", "未装配 Database")
        return
    counts = db.table_counts()
    detail = ", ".join("{0}={1}".format(k, v) for k, v in counts.items())
    report.ok("表行数", detail)


def check_index_usage(rt: Any, report: Report) -> None:
    """关键查询是否走索引。

    ``EXPLAIN QUERY PLAN`` 里出现 ``SCAN`` 就是全表扫描——事件表在长任务上会到
    十万行级，一次 SCAN 就能让 tasks/get 从 1ms 变成 200ms，再叠加轮询就是雪崩。
    """
    conn = _conn(rt)
    queries = [
        (
            "事件增量拉取",
            "EXPLAIN QUERY PLAN SELECT seq FROM task_events WHERE task_id = ? AND seq > ? ORDER BY seq ASC LIMIT 20",
            ("x", 0),
        ),
        (
            "按状态列任务",
            "EXPLAIN QUERY PLAN SELECT task_id FROM tasks WHERE state = ? ORDER BY updated_at DESC LIMIT 20",
            ("TASK_STATE_WORKING",),
        ),
    ]
    scanned: List[str] = []
    for label, sql, params in queries:
        try:
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            report.warn("索引命中（{0}）".format(label), "EXPLAIN 失败：{0}".format(exc))
            continue
        plan = " ".join(str(tuple(row)[-1]) for row in rows)
        if "SCAN" in plan.upper():
            scanned.append("{0}: {1}".format(label, ui.truncate(plan, 60)))
    if not scanned:
        report.ok("索引命中", "关键查询均使用索引（无 SCAN）")
    else:
        report.warn("索引命中", "；".join(scanned))


def check_expired_leases(rt: Any, report: Report) -> None:
    conn = _conn(rt)
    now = now_iso()
    count = int(_scalar(conn, "SELECT COUNT(*) FROM leases WHERE expires_at < ?", (now,)) or 0)
    if count == 0:
        report.ok("过期租约", "0 条")
    else:
        report.warn("过期租约", "{0} 条（可执行 `tasklane ops gc` 回收）".format(count))


def check_stuck_working(rt: Any, report: Report) -> None:
    conn = _conn(rt)
    tasks = getattr(rt, "tasks", None)
    if tasks is None:
        report.warn("working 超时任务", "未装配 TaskRepo")
        return
    views = tasks.list_tasks(state=A2aTaskState.TASK_STATE_WORKING, limit=2000)
    now = time.time()
    stuck = []
    for view in views:
        stamp = parse_iso(getattr(view, "updated_at", None))
        if stamp is None:
            continue
        age = now - stamp.timestamp()
        if age > 15 * 60:
            stuck.append((view.task_id, age))
    if not stuck:
        report.ok("working 超时任务", "0 个（阈值 15 分钟）")
    else:
        worst = max(stuck, key=lambda item: item[1])
        report.warn(
            "working 超时任务",
            "{0} 个超过 15 分钟未更新（最久 {1}，task={2}）".format(
                len(stuck), ui.human_age(worst[1]), worst[0]
            ),
        )


def check_paused_too_long(rt: Any, report: Report) -> None:
    tasks = getattr(rt, "tasks", None)
    if tasks is None:
        report.warn("长时间挂起任务", "未装配 TaskRepo")
        return
    now = time.time()
    paused = 0
    for state in (A2aTaskState.TASK_STATE_INPUT_REQUIRED, A2aTaskState.TASK_STATE_AUTH_REQUIRED):
        for view in tasks.list_tasks(state=state, limit=1000):
            stamp = parse_iso(getattr(view, "updated_at", None))
            if stamp is not None and (now - stamp.timestamp()) > 24 * 3600:
                paused += 1
    if paused == 0:
        report.ok("长时间挂起任务", "0 个（阈值 24 小时）")
    else:
        report.warn("长时间挂起任务", "{0} 个等待输入超过 24 小时".format(paused))


def check_orphans(rt: Any, report: Report) -> None:
    conn = _conn(rt)
    events = int(
        _scalar(
            conn,
            "SELECT COUNT(*) FROM task_events e WHERE NOT EXISTS "
            "(SELECT 1 FROM tasks t WHERE t.task_id = e.task_id)",
        )
        or 0
    )
    artifacts = int(
        _scalar(
            conn,
            "SELECT COUNT(*) FROM artifacts a WHERE NOT EXISTS "
            "(SELECT 1 FROM tasks t WHERE t.task_id = a.task_id)",
        )
        or 0
    )
    if events == 0 and artifacts == 0:
        report.ok("孤儿数据", "事件 0 / 产物 0")
    else:
        report.warn("孤儿数据", "事件 {0} 条 / 产物 {1} 行（父任务已删）".format(events, artifacts))


def check_idem_bloat(rt: Any, report: Report) -> None:
    conn = _conn(rt)
    idem = int(_scalar(conn, "SELECT COUNT(*) FROM idempotency") or 0)
    tasks = int(_scalar(conn, "SELECT COUNT(*) FROM tasks") or 0)
    if idem == 0:
        report.ok("幂等表", "0 行")
    elif tasks and idem > tasks * 2:
        report.warn("幂等表", "{0} 行 / 任务 {1} 个（膨胀明显，可清理旧幂等键）".format(idem, tasks))
    else:
        report.ok("幂等表", "{0} 行（任务 {1} 个）".format(idem, tasks))


def check_registry(rt: Any, report: Report) -> None:
    from tasklane.gateway.rpc import iter_specs

    registry = getattr(rt, "registry", None)
    if registry is None:
        report.warn("handler 注册", "未装配 registry（doctor 在无 runtime 模式下运行）")
        return
    try:
        specs = iter_specs(registry)
    except Exception as exc:  # noqa: BLE001
        report.warn("handler 注册", "读取失败：{0}".format(exc))
        return
    if specs:
        report.ok("handler 注册", "{0} 个：{1}".format(len(specs), ui.truncate(", ".join(n for n, _ in specs), 60)))
    else:
        report.warn("handler 注册", "0 个（网关能起来，但 tools/list 为空）")


def check_port(rt: Any, report: Report) -> None:
    port = int((getattr(rt, "config", None) or {}).get("port") or 8787)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.2)
    try:
        # connect_ex == 0 表示有人已经在监听：可能正是期望的那个进程
        code = sock.connect_ex(("127.0.0.1", port))
    except OSError:
        code = -1
    finally:
        try:
            sock.close()
        except OSError:
            pass
    if code == 0:
        report.warn("端口 {0}".format(port), "已被占用（已有实例在跑，或需要换 --port）")
    else:
        report.ok("端口 {0}".format(port), "空闲")


def check_writable(rt: Any, report: Report) -> None:
    db = getattr(rt, "db", None)
    path = str(getattr(db, "path", "") or "")
    if not path or path == ":memory:":
        report.ok("库文件写权限", "内存库（无需磁盘写权限）")
        return
    directory = os.path.dirname(os.path.abspath(path)) or "."
    try:
        handle, probe = tempfile.mkstemp(prefix=".tasklane-doctor-", dir=directory)
        os.close(handle)
        os.unlink(probe)
        report.ok("库文件写权限", directory)
    except OSError as exc:
        report.fail("库文件写权限", "{0}：{1}".format(directory, exc))


def check_clock_drift(rt: Any, report: Report) -> None:
    """比对进程时钟与库内最新时间。

    时钟漂移的典型后果：worker 认为租约还没到期，而库里的 expires_at 早已过去，
    于是另一个 worker 也认为可以抢——两个 worker 同时跑同一个任务。
    """
    conn = _conn(rt)
    latest = _scalar(conn, "SELECT MAX(updated_at) FROM tasks")
    if not latest:
        report.ok("时钟漂移", "库内无任务，跳过（now={0}）".format(now_iso()))
        return
    stamp = parse_iso(str(latest))
    if stamp is None:
        report.warn("时钟漂移", "库内时间无法解析：{0}".format(latest))
        return
    drift = time.time() - stamp.timestamp()
    if drift < -60:
        report.warn("时钟漂移", "库内时间比本机快 {0:.0f}s（检查 NTP）".format(-drift))
    elif drift > 7 * 86400:
        report.warn("时钟漂移", "最新更新在 {0} 前（库可能已停用）".format(ui.human_age(drift)))
    else:
        report.ok("时钟漂移", "最新更新于 {0} 前".format(ui.human_age(drift)))


def check_blob_dir(rt: Any, report: Report) -> None:
    artifacts = getattr(rt, "artifacts", None)
    blob_dir = getattr(artifacts, "blob_dir", None) if artifacts is not None else None
    if not blob_dir:
        report.ok("外置产物目录", "未配置（大产物将无法落盘，小产物仍可内联）")
        return
    if os.path.isdir(str(blob_dir)):
        report.ok("外置产物目录", str(blob_dir))
    else:
        report.warn("外置产物目录", "{0} 不存在（创建前 put 大产物会失败）".format(blob_dir))


def check_large_inline(rt: Any, report: Report) -> None:
    conn = _conn(rt)
    try:
        count = int(
            _scalar(conn, "SELECT COUNT(*) FROM artifacts WHERE inline = 1 AND size > ?", (64 * 1024,)) or 0
        )
    except sqlite3.Error as exc:
        report.warn("超大内联产物", "统计失败：{0}".format(exc))
        return
    if count == 0:
        report.ok("超大内联产物", "0 行（>64KiB 的内联会拖慢备份与轮询）")
    else:
        report.warn("超大内联产物", "{0} 行 >64KiB 内联在库里".format(count))


def check_worker_lease_owner(rt: Any, report: Report) -> None:
    conn = _conn(rt)
    owners = int(_scalar(conn, "SELECT COUNT(DISTINCT lease_owner) FROM tasks WHERE lease_owner IS NOT NULL") or 0)
    active = int(_scalar(conn, "SELECT COUNT(*) FROM tasks WHERE lease_owner IS NOT NULL") or 0)
    if active == 0:
        report.ok("活动租约", "0 个（当前没有 worker 持有任务）")
    else:
        report.ok("活动租约", "{0} 个任务被 {1} 个 owner 持有".format(active, owners))


CHECKS: List[Tuple[str, Callable[..., None]]] = [
    ("python", check_python),
    ("sqlite", check_sqlite),
    ("journal", check_journal),
    ("synchronous", check_synchronous),
    ("schema", check_schema_version),
    ("integrity", check_integrity),
    ("tables", check_table_counts),
    ("index", check_index_usage),
    ("leases", check_expired_leases),
    ("stuck", check_stuck_working),
    ("paused", check_paused_too_long),
    ("orphans", check_orphans),
    ("idem", check_idem_bloat),
    ("registry", check_registry),
    ("port", check_port),
    ("writable", check_writable),
    ("clock", check_clock_drift),
    ("blob", check_blob_dir),
    ("inline", check_large_inline),
    ("active_leases", check_worker_lease_owner),
]


def cmd_doctor(args: Any, rt: Any) -> int:
    """``tasklane doctor [--json]``

    至少 20 项检查（``CHECKS`` 列表），任何单项异常都会被转成 ✗ 而不是中断整个体检。
    """
    report = Report()
    takes_rt = {
        "journal",
        "synchronous",
        "schema",
        "integrity",
        "tables",
        "index",
        "leases",
        "stuck",
        "paused",
        "orphans",
        "idem",
        "registry",
        "port",
        "writable",
        "clock",
        "blob",
        "inline",
        "active_leases",
    }
    print(ui.color("tasklane doctor", "bold"), ui.dim("—— 体检开始"))
    for name, fn in CHECKS:
        try:
            if name in takes_rt:
                fn(rt, report)
            else:
                fn(report)
        except Exception as exc:  # noqa: BLE001 - 单项检查失败不能拖垮体检
            report.fail("{0} 检查异常".format(name), ui.truncate(str(exc), 80))

    as_json = bool(getattr(args, "json", False))
    print(report.render(as_json=as_json))
    passed, warned, failed = report.counts()
    return EXIT_OK if failed == 0 else EXIT_FAIL


__all__ = ["Report", "cmd_doctor", "CHECKS"]
