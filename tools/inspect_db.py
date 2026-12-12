#!/usr/bin/env python3
"""直连 SQLite 的库检查工具（仅标准库）。

用法：
    python tools/inspect_db.py --db /data/tasklane.db              # 总览
    python tools/inspect_db.py --db /data/tasklane.db --table tasks
    python tools/inspect_db.py --db /data/tasklane.db --explain "SELECT * FROM tasks WHERE state=?"

它能回答运维最常问的几件事：
  * 现在库里有哪几张表、各多少行？
  * 某张表有哪些索引？索引是否覆盖了热点查询？
  * 一条关键查询的执行计划是否走了索引（有没有全表扫描）？
  * 是否残留异常大的 WAL / 太多过期租约？

只读打开（mode=ro），不会写库，可以对着生产库跑。
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from typing import List, Optional

# --- 让工具在 `python tools/xxx.py` 直接运行时也能 import 到 tasklane ---
# 直接跑脚本时 sys.path[0] 是 tools/ 而不是项目根，所以 package 导入会失败。
# 这行不能省：少了它，工具会静默退回到「内置清单」模式，看起来在跑、
# 实际没校验任何东西 —— 比报错更糟。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
# ---------------------------------------------------------------------------


def _connect_ro(path: str) -> sqlite3.Connection:
    uri = "file:%s?mode=ro" % path.replace("\\", "/")
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _list_tables(conn: sqlite3.Connection) -> List[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r["name"] for r in rows]


def show_overview(conn: sqlite3.Connection) -> None:
    print("== 表与行数 ==")
    for name in _list_tables(conn):
        try:
            n = conn.execute('SELECT COUNT(*) FROM "%s"' % name).fetchone()[0]
        except sqlite3.Error as exc:
            n = "?? (%s)" % exc
        print("  %-16s %s" % (name, n))

    print("\n== schema 版本 ==")
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        print("  schema_version =", row["value"] if row else "(未设置)")
    except sqlite3.Error:
        print("  meta 表不存在（库可能尚未迁移）")

    print("\n== 任务状态分布 ==")
    try:
        for r in conn.execute(
            "SELECT state, COUNT(*) c FROM tasks GROUP BY state ORDER BY c DESC"
        ):
            print("  %-28s %d" % (r["state"], r["c"]))
    except sqlite3.Error as exc:
        print("  (无法统计:", exc, ")")

    print("\n== 租约健康度 ==")
    try:
        total = conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0]
        expired = conn.execute(
            "SELECT COUNT(*) FROM leases WHERE expires_at < strftime('%Y-%m-%dT%H:%M:%SZ','now')"
        ).fetchone()[0]
        print("  租约总数 =", total, " 已过期 =", expired)
    except sqlite3.Error:
        print("  leases 表不可用或列名不同，跳过")

    print("\n== 索引 ==")
    for r in conn.execute(
        "SELECT tbl_name, name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%' ORDER BY tbl_name, name"
    ):
        print("  %-16s %s" % (r["tbl_name"], r["name"]))


def show_table(conn: sqlite3.Connection, table: str) -> None:
    print("== %s: 结构 ==" % table)
    for r in conn.execute('PRAGMA table_info("%s")' % table):
        pk = " PK" if r["pk"] else ""
        notnull = " NOT NULL" if r["notnull"] else ""
        default = " DEFAULT %s" % r["dflt_value"] if r["dflt_value"] is not None else ""
        print("  %-22s %-10s%s%s%s" % (r["name"], r["type"], notnull, default, pk))

    print("\n== %s: 行数 ==" % table)
    print("  ", conn.execute('SELECT COUNT(*) FROM "%s"' % table).fetchone()[0])

    print("\n== %s: 索引 ==" % table)
    for r in conn.execute('PRAGMA index_list("%s")' % table):
        cols = [c["name"] for c in conn.execute('PRAGMA index_info("%s")' % r["name"])]
        print("  %-30s unique=%s cols=%s" % (r["name"], bool(r["unique"]), cols))


def explain(conn: sqlite3.Connection, sql: str) -> None:
    print("== EXPLAIN QUERY PLAN ==")
    print("  SQL:", sql)
    try:
        for r in conn.execute("EXPLAIN QUERY PLAN " + sql):
            # detail 列在不同 Python 版本的列名一致（id,parent,notused,detail）
            detail = r["detail"] if "detail" in r.keys() else tuple(r)[-1]
            print("   ", detail)
        print("\n  提示：出现 'SCAN' 表示全表扫描；'SEARCH ... USING INDEX' 才是走索引。")
    except sqlite3.Error as exc:
        print("  执行计划获取失败：", exc)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="tasklane SQLite 库检查（只读）")
    ap.add_argument("--db", required=True, help="SQLite 文件路径")
    ap.add_argument("--table", default=None, help="只查看某张表的结构/行数/索引")
    ap.add_argument("--explain", default=None, help="对给定 SQL 打印执行计划（参数用 ? 占位）")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print("库文件不存在：", args.db)
        return 2

    conn = _connect_ro(args.db)
    try:
        if args.explain:
            explain(conn, args.explain)
        elif args.table:
            show_table(conn, args.table)
        else:
            show_overview(conn)
            # 文件层面：WAL 膨胀往往预示 checkpoint 不及时或有长事务
            print("\n== 文件体积 ==")
            for suffix in ("", "-wal", "-shm"):
                p = args.db + suffix
                if os.path.exists(p):
                    print("  %-24s %.1f KB" % (os.path.basename(p), os.path.getsize(p) / 1024.0))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
