"""任务事件流。

为什么要事件表，而不是只留一个 ``tasks.state``？
因为"任务现在是什么状态"回答不了"它为什么变成这样、卡了多久、谁改的"。
排障时真正有用的信息全在事件流里（第 3 次重试、10:02 挂起等用户输入、
10:40 租约丢失被回收）。而且事件是**只追加**的，天然适合做审计和增量订阅
（``since_seq`` 拉增量）。

**为什么事件可以裁剪，任务不能删？**
事件是"过程证据"，量会随时间线性甚至指数增长（一个任务跑轮询就是几十条），
但对"当前该做什么"没有影响——所以 ``prune(keep=N)`` 保留最近 N 条，
历史细节丢了就丢了，容量可控。
任务行则相反：它是**当前事实**，引擎、前端、幂等表都指向它，
删掉就等于丢状态，所以任务只能迁移到终态，不能随手 delete
（``TaskRepo.delete`` 只在测试/人工清理时用）。
"""

import json
from typing import Any, Dict, List, Optional

from tasklane.contract import now_iso

from .db import Database
from .tasks import state_value
from .tx import atomic

# 事件类型常量：集中定义，避免各处手写字符串拼错（拼错的事件在查询时静默消失）
EVENT_CREATED = "created"
EVENT_CLAIMED = "claimed"
EVENT_TRANSITIONED = "transitioned"
EVENT_INPUT_REQUESTED = "input_requested"
EVENT_INPUT_RECEIVED = "input_received"
EVENT_ARTIFACT_ADDED = "artifact_added"
EVENT_COMPLETED = "completed"
EVENT_FAILED = "failed"
EVENT_CANCELED = "canceled"
EVENT_RETRIED = "retried"
EVENT_LEASE_LOST = "lease_lost"

_COLUMNS = "seq, task_id, event_type, from_state, to_state, message, data_json, at, actor"


class EventRepo:
    """task_events 表仓库。只追加，不更新。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def append(
        self,
        task_id: str,
        event_type: str,
        *,
        from_state: Optional[Any] = None,
        to_state: Optional[Any] = None,
        message: str = "",
        data: Optional[Dict[str, Any]] = None,
        actor: str = "engine",
    ) -> int:
        """追加一条事件，返回它的 seq（单调递增，可用作增量拉取的游标）。"""
        at = now_iso()
        payload = (
            None if data is None else json.dumps(data, ensure_ascii=False, sort_keys=True)
        )
        with atomic(self.db) as conn:
            cur = conn.execute(
                "INSERT INTO task_events "
                "(task_id, event_type, from_state, to_state, message, data_json, at, actor) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    event_type,
                    None if from_state is None else state_value(from_state),
                    None if to_state is None else state_value(to_state),
                    message,
                    payload,
                    at,
                    actor,
                ),
            )
            seq = cur.lastrowid
        return int(seq or 0)

    def list_for_task(
        self, task_id: str, since_seq: int = 0, limit: int = 500
    ) -> List[Dict[str, Any]]:
        """按 seq 升序取事件。``since_seq`` 走索引 ``idx_events_task(task_id, seq)``。"""
        with atomic(self.db) as conn:
            rows = conn.execute(
                "SELECT " + _COLUMNS + " FROM task_events "
                "WHERE task_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
                (task_id, int(since_seq), int(limit)),
            ).fetchall()
        out: List[Dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["data"] = _load_json(item.pop("data_json", None))
            out.append(item)
        return out

    def latest_seq(self, task_id: str) -> int:
        with atomic(self.db) as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM task_events WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def count(self, task_id: str) -> int:
        with atomic(self.db) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM task_events WHERE task_id = ?", (task_id,)
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def prune(self, task_id: str, keep: int = 200) -> int:
        """只保留最近 ``keep`` 条，返回删除条数。

        用 NOT IN (子查询取最近 N 条 seq) 而不是"按 seq <= 阈值删"：
        阈值方式需要先算出第 N 条的 seq，两次查询之间可能有新事件插入，
        导致多删或少删。一次性 SQL 里做，快照一致。

        keep <= 0 视为"清空"，但要显式处理边界，否则 LIMIT 0 的子查询
        会让 NOT IN (...) 变成"删除全部"——那正是 keep=0 的语义，所以直接放行。
        """
        keep = int(keep)
        with atomic(self.db) as conn:
            if keep <= 0:
                cur = conn.execute("DELETE FROM task_events WHERE task_id = ?", (task_id,))
                return cur.rowcount
            cur = conn.execute(
                "DELETE FROM task_events WHERE task_id = ? AND seq NOT IN ("
                "  SELECT seq FROM task_events WHERE task_id = ? ORDER BY seq DESC LIMIT ?"
                ")",
                (task_id, task_id, keep),
            )
            return cur.rowcount


def _load_json(text: Optional[str]) -> Any:
    if not text:
        return None
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None
