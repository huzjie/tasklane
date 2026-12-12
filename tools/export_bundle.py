#!/usr/bin/env python3
"""把任务 + 事件 + 产物导出成可移植 JSON 包（仅标准库）。

用法：
    # 导出全部任务（默认上限 1000）
    python tools/export_bundle.py --db /data/tasklane.db --out bundle.json
    # 只导出一个任务
    python tools/export_bundle.py --db /data/tasklane.db --task <id> --out one.json

包结构（bundle_version 便于将来做兼容校验）：
    {
      "bundle_version": 1,
      "exported_at": "2026-12-12T...Z",
      "source_db": "...",
      "tasks": [
        { ...tasks 行..., "events": [...], "artifacts": [
            { ...artifacts 行(去掉原始字节)..., "content_b64": "..." }
        ]}
      ]
    }

产物内容：inline 的取 body，外置的读 ref_path 文件，统一 base64 塞进 content_b64，
因此产物内容也随包走，不依赖原库/原文件系统。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

# --- 让工具在 `python tools/xxx.py` 直接运行时也能 import 到 tasklane ---
# 直接跑脚本时 sys.path[0] 是 tools/ 而不是项目根，所以 package 导入会失败。
# 这行不能省：少了它，工具会静默退回到「内置清单」模式，看起来在跑、
# 实际没校验任何东西 —— 比报错更糟。
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
# ---------------------------------------------------------------------------

BUNDLE_VERSION = 1


def _connect_ro(path: str) -> sqlite3.Connection:
    uri = "file:%s?mode=ro" % path.replace("\\", "/")
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    return conn


def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def _read_artifact_content(row: sqlite3.Row) -> Optional[str]:
    """取产物原始字节并 base64。inline 取 body，否则读 ref_path。"""
    try:
        if row["inline"] and row["body"] is not None:
            raw = row["body"]
        elif row["ref_path"] and os.path.exists(row["ref_path"]):
            with open(row["ref_path"], "rb") as fh:
                raw = fh.read()
        else:
            return None
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        return base64.b64encode(raw).decode("ascii")
    except (OSError, KeyError, TypeError):
        return None


def export_bundle(db_path: str, limit: int, task_id: Optional[str]) -> Dict[str, Any]:
    conn = _connect_ro(db_path)
    try:
        if task_id:
            task_rows = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchall()
        else:
            task_rows = conn.execute(
                "SELECT * FROM tasks ORDER BY created_at ASC LIMIT ?", (limit,)
            ).fetchall()

        tasks: List[Dict[str, Any]] = []
        for tr in task_rows:
            tid = tr["task_id"]
            events = [
                _row_to_dict(r)
                for r in conn.execute(
                    "SELECT * FROM task_events WHERE task_id = ? ORDER BY seq ASC", (tid,)
                )
            ]
            artifacts = []
            for ar in conn.execute("SELECT * FROM artifacts WHERE task_id = ?", (tid,)):
                a = _row_to_dict(ar)
                a["content_b64"] = _read_artifact_content(ar)
                a.pop("body", None)     # 原始字节不直接进 JSON，统一走 content_b64
                artifacts.append(a)
            t = _row_to_dict(tr)
            t["events"] = events
            t["artifacts"] = artifacts
            tasks.append(t)

        return {
            "bundle_version": BUNDLE_VERSION,
            "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source_db": os.path.basename(db_path),
            "task_count": len(tasks),
            "tasks": tasks,
        }
    finally:
        conn.close()


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="导出 tasklane 任务包（可移植 JSON）")
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", default=None, help="输出文件；缺省打到标准输出")
    ap.add_argument("--limit", type=int, default=1000, help="最多导出多少个任务")
    ap.add_argument("--task", default=None, help="只导出指定任务 id")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print("库文件不存在：", args.db)
        return 2

    bundle = export_bundle(args.db, args.limit, args.task)
    text = json.dumps(bundle, ensure_ascii=False, indent=2, default=str)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
        print("已导出 %d 个任务到 %s（%.1f KB）" % (
            bundle["task_count"], args.out, len(text.encode('utf-8')) / 1024.0))
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
