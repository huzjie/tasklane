#!/usr/bin/env python3
"""schema 版本与漂移检查（仅标准库）。

用法：
    python tools/migrate_check.py --db /data/tasklane.db
    python tools/migrate_check.py --db /data/tasklane.db --expected 1   # 期望版本

它回答两个问题：
  1. **版本对不对**：库里 meta.schema_version 与代码里的 SCHEMA_VERSION 是否一致？
  2. **有没有漂移**：代码 DDL 声明的表/索引，库里是不是都在？库里有没有多出"野表/野索引"？

退出码：0 一致；1 有漂移或版本不符；2 库文件不存在。

实现说明：优先从已安装的 tasklane.store.schema 读取权威 DDL 与版本；
若当前环境没安装本包，则退回一个内置的"期望清单"，仍能给出基本判定。
"""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys
from typing import Dict, List, Optional, Set, Tuple

# --- 让工具在 `python tools/xxx.py` 直接运行时也能 import 到 tasklane ---
# 直接跑脚本时 sys.path[0] 是 tools/ 而不是项目根，所以 package 导入会失败。
# 这行不能省：少了它，工具会静默退回到「内置清单」模式，看起来在跑、
# 实际没校验任何东西 —— 比报错更糟。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
# ---------------------------------------------------------------------------


def _expected_from_package() -> Tuple[Optional[int], Set[str], Set[str], str]:
    """返回 (版本, 期望表集合, 期望索引集合, 来源说明)。"""
    try:
        from tasklane.store import schema as s  # type: ignore

        ddl: List[str] = list(getattr(s, "DDL", []))
        version = int(getattr(s, "SCHEMA_VERSION", -1))
        source = "tasklane.store.schema"
    except Exception:  # 未安装本包：退回内置期望清单
        ddl = []
        version = None
        source = "内置清单（未能导入 tasklane.store.schema）"

    tables: Set[str] = set()
    indexes: Set[str] = set()
    for stmt in ddl:
        m = re.search(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][\w]*)", stmt, re.I)
        if m:
            tables.add(m.group(1))
        m = re.search(r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF\s+NOT\s+EXISTS\s+([A-Za-z_][\w]*)", stmt, re.I)
        if m:
            indexes.add(m.group(1))

    if not tables:
        # 内置兜底：与 0011/schema.py 对齐的七张表
        tables = {"tasks", "task_events", "artifacts", "messages", "idempotency", "meta", "leases"}
    return version, tables, indexes, source


def _live(conn: sqlite3.Connection) -> Tuple[Optional[int], Set[str], Set[str]]:
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        version = int(row[0]) if row else None
    except sqlite3.Error:
        version = None
    tables = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    indexes = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        )
    }
    return version, tables, indexes


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="tasklane schema 版本/漂移检查（只读）")
    ap.add_argument("--db", required=True)
    ap.add_argument("--expected", type=int, default=None, help="期望的 schema 版本（默认取代码常量）")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print("库文件不存在：", args.db)
        return 2

    exp_ver, exp_tables, exp_indexes, source = _expected_from_package()
    if args.expected is not None:
        exp_ver = args.expected

    conn = sqlite3.connect("file:%s?mode=ro" % args.db.replace("\\", "/"), uri=True, timeout=5.0)
    try:
        live_ver, live_tables, live_indexes = _live(conn)
    finally:
        conn.close()

    print("=" * 56)
    print("tasklane schema 检查")
    print("=" * 56)
    print("期望来源     :", source)
    print("期望版本     :", exp_ver)
    print("实际版本     :", live_ver)

    ok = True
    if exp_ver is not None and live_ver != exp_ver:
        ok = False
        print("  ✗ 版本不符：实际 %s != 期望 %s（可能需要迁移，或库由不同版本创建）" % (live_ver, exp_ver))

    missing_tables = sorted(exp_tables - live_tables)
    extra_tables = sorted(live_tables - exp_tables)
    if missing_tables:
        ok = False
        print("  ✗ 缺少表  :", missing_tables, "（迁移未完成？）")
    if extra_tables:
        print("  ⚠ 多出的表:", extra_tables, "（旧版本残留或第三方表，通常可忽略）")

    if exp_indexes:
        missing_idx = sorted(exp_indexes - live_indexes)
        if missing_idx:
            ok = False
            print("  ✗ 缺少索引:", missing_idx, "（性能会退化，建议重跑迁移）")
        else:
            print("  ✓ 索引齐全:", len(exp_indexes), "个")
    else:
        print("  (未提供期望索引清单，跳过索引检查)")

    print("\n结论:", "PASS ✓ 结构与版本一致" if ok else "FAIL ✗ 存在漂移/版本不符")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
