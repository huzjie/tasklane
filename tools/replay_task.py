#!/usr/bin/env python3
"""按事件表重放一个任务并对比输出（纯 SQL + JSON，不依赖 runtime）。

用法：
    python tools/replay_task.py --db /data/tasklane.db --task <task-id>
    python tools/replay_task.py --db /data/tasklane.db --task <task-id> --verbose

它做什么：
  1. 从 tasks 读出当前落库的 state / output_json / artifacts 数。
  2. 从 task_events 按 seq 顺序读整条事件链，重建状态迁移时间线。
  3. 从事件里尽力重建"最终输出"（取带 output/result 字段的最后一条事件），
     与 tasks.output_json 比对，给出 一致 / 不一致 的结论。
  4. 打印每一次状态迁移与 actor，帮助你回答"这个任务为什么变成现在这样"。

为什么不用 runtime：
  排障时最怕"复现工具自己也依赖那套可能出问题的 runtime"。本脚本只读 SQLite、
  只做 JSON 比对，逻辑小到一眼能审完，适合对着生产库只读跑。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from typing import Any, Dict, List, Optional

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


def _load_json(text: Optional[str]) -> Any:
    if not text:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return text


def _pick_output_from_events(events: List[sqlite3.Row]) -> Any:
    """从事件流里尽力重建最终输出。

    约定：携带最终结果的事件在 data_json 里有 output / result 字段。
    取"最后一个带该字段"的事件作为重建值；找不到返回 None。
    """
    candidate: Any = None
    for ev in events:
        data = _load_json(ev["data_json"])
        if isinstance(data, dict):
            if "output" in data:
                candidate = data["output"]
            elif "result" in data:
                candidate = data["result"]
    return candidate


def replay(db_path: str, task_id: str, verbose: bool,
           json_mode: bool = False) -> int:
    conn = _connect_ro(db_path)
    try:
        task = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if task is None:
            print("找不到任务：", task_id)
            return 2

        events = conn.execute(
            "SELECT * FROM task_events WHERE task_id = ? ORDER BY seq ASC", (task_id,)
        ).fetchall()

        art_count = conn.execute(
            "SELECT COUNT(*) FROM artifacts WHERE task_id = ?", (task_id,)
        ).fetchone()[0]

        # --json 模式下不打人类可读的横幅。
        # 这不是洁癖：混了横幅的 stdout 没法 `| jq`，
        # 自动化里还得先剥前 8 行 —— 而"剥前几行"是最脏的那种适配。
        if not json_mode:
            print("=" * 60)
            print("任务重放报告:", task_id)
            print("=" * 60)
            print("当前状态     :", task["state"])
            print("kind         :", task["kind"])
            print("attempts     :", task["attempts"], "/", task["max_attempts"])
            print("事件条数     :", len(events))
            print("产物条数     :", art_count)
            print("创建/更新    :", task["created_at"], "/", task["updated_at"])
            if task["error_json"]:
                print("error        :", task["error_json"])

        if json_mode:
            # JSON 模式：一次性给出结构化结果，给 CI / 自动化消费。
            # 人类可读的时间线在自动化里没人看，反而会污染 stdout，
            # 让 `| jq` 这类管道全部失败。
            print(json.dumps({
                "taskId": task_id,
                "kind": task["kind"],
                "state": task["state"],
                "attempts": task["attempts"],
                "maxAttempts": task["max_attempts"],
                "eventCount": len(events),
                "artifactCount": art_count,
                "events": [
                    {
                        "seq": ev["seq"],
                        "type": ev["event_type"],
                        "from": ev["from_state"],
                        "to": ev["to_state"],
                        "at": ev["at"],
                        "actor": ev["actor"],
                    }
                    for ev in events
                ],
                "storedOutput": _load_json(task["output_json"]),
                "rebuiltOutput": _pick_output_from_events(events),
                "error": _load_json(task["error_json"]) if task["error_json"] else None,
            }, ensure_ascii=False, indent=2, default=str))
            return 0

        print("\n-- 状态迁移时间线 --")
        if not events:
            print("  (无事件)")
        for ev in events:
            trans = "%s -> %s" % (ev["from_state"] or "-", ev["to_state"] or "-")
            line = "  seq=%-6s %-12s %-28s %s" % (ev["seq"], ev["event_type"], trans, ev["at"])
            if ev["actor"]:
                line += " by %s" % ev["actor"]
            print(line)
            if verbose and ev["message"]:
                print("      msg:", ev["message"])
            if verbose and ev["data_json"]:
                print("      data:", ev["data_json"][:200])

        stored_output = _load_json(task["output_json"])
        rebuilt_output = _pick_output_from_events(events)

        print("\n-- 输出比对 --")
        if stored_output is None and rebuilt_output is None:
            print("  落库输出与事件重建均为空：一致（任务可能尚未产出结果）")
            return 0

        same = json.dumps(stored_output, sort_keys=True, ensure_ascii=False, default=str) == json.dumps(
            rebuilt_output, sort_keys=True, ensure_ascii=False, default=str
        )
        if same:
            print("  一致 ✓  （事件流重建的输出 == 落库的 output_json）")
            return 0

        print("  不一致 ✗")
        print("  落库 output_json :", json.dumps(stored_output, ensure_ascii=False, default=str)[:300])
        print("  事件重建 output  :", json.dumps(rebuilt_output, ensure_ascii=False, default=str)[:300])
        print("  可能原因：事件未完整记录输出 / 输出被后续逻辑改写 / 比对口径不同（best-effort 重建）。")
        return 1
    finally:
        conn.close()


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="按事件表重放任务并对比输出（只读）")
    ap.add_argument("--db", required=True, help="SQLite 文件路径")
    ap.add_argument("--task", required=True, help="任务 id")
    ap.add_argument("--verbose", action="store_true", help="打印每条事件的 message/data")
    ap.add_argument("--json", action="store_true",
                    help="以 JSON 输出（供自动化消费）")
    args = ap.parse_args(argv)

    if not os.path.exists(args.db):
        print("库文件不存在：", args.db)
        return 2
    return replay(args.db, args.task, args.verbose, json_mode=getattr(args, "json", False))


if __name__ == "__main__":
    raise SystemExit(main())
