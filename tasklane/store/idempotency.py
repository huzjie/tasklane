"""提交幂等（idempotency）。

**为什么幂等要做在持久层，而不是在接口层判重？**

客户端超时重发、网关重试、用户狂点两次 —— 同一份提交请求到达多次是常态。
如果只在接口层"查一下有没有"再创建，两个并发请求会同时查到"没有"，
然后各建一个任务：副作用（推送、计费、下游调用）发生两次，且两个任务互相打架。
唯一的可靠做法是让**数据库的唯一约束**来裁决谁赢，输的一方拿到已存在的 task_id。

**为什么单独一张表，而不是复用 tasks.idem_key 的唯一索引？**
因为要支持"先占位、后建任务"：请求 A 占住键之后，可能要先做参数校验、
解析附件、算依赖，这些期间键已经被占了，B 请求会立刻得到"已存在"，
而不是陪着一起跑完前面所有步骤再撞车。占位行的 task_id 是**预分配**的 id，
后续真正建任务时就用它，保证两边对得上。
"""

import hashlib
import json
from typing import Any, Dict, Optional

from tasklane.contract import new_task_id, now_iso

from .db import Database
from .tx import _conflict, atomic

IDEM_CONFLICT = "IDEM_CONFLICT"


def make_fingerprint(payload: Any) -> str:
    """请求指纹：``sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False))``。

    三个参数都不是随手写的：
      * ``sort_keys=True``：字典顺序不影响指纹，否则同一份请求换个键序就被当成新请求；
      * ``ensure_ascii=False``：中文按 UTF-8 原样编码，避免 ``\\u4e2d`` 这类转义
        在不同 Python 版本/不同序列化实现之间产生不同字节；
      * 定长的 32 字节 sha256 十六进制，索引友好。

    指纹的意义：同一个 idem_key 配不同指纹 = 客户端"复用了幂等键但改了内容"，
    这是**契约违规**，必须报错而不是返回旧任务——否则用户以为改了参数生效了，
    实际拿到的是上一次的旧结果，这类 bug 极难排查。
    """
    if isinstance(payload, (bytes, bytearray)):
        return hashlib.sha256(bytes(payload)).hexdigest()
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class IdemRepo:
    """idempotency 表仓库：reserve / lookup / release。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    def reserve(
        self, idem_key: str, fingerprint: str, task_id: Optional[str] = None
    ) -> Optional[str]:
        """抢占幂等键。

        返回语义（注意 Optional 表示的是"要不要继续创建任务"）：
          * ``None``  —— **你赢得了提交权**，已在库里写下占位行，
            请用 ``task_id``（或 ``lookup(idem_key)["task_id"]``）作为新任务的 id；
          * ``str``   —— 别人已经用**相同指纹**占过这个键，直接返回它的 task_id，
            调用方应把这个任务原样返回给客户端（幂等重放）；
          * 抛 ``Conflict``（code=``IDEM_CONFLICT``）—— 键已存在但指纹不同。

        为什么用 ``INSERT OR IGNORE`` 而不是先查后插：查和插之间有空隙，
        两个并发请求都会查到"没有"。``INSERT OR IGNORE`` 让唯一约束在写锁内
        裁决，只有一个 rowcount 为 1。
        """
        if not idem_key:
            raise _conflict("idem_key must be non-empty", IDEM_CONFLICT)
        placeholder = task_id or new_task_id()
        now = now_iso()
        with atomic(self.db) as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO idempotency (idem_key, task_id, fingerprint, created_at) "
                "VALUES (?, ?, ?, ?)",
                (idem_key, placeholder, fingerprint, now),
            )
            won = cur.rowcount > 0
            if won:
                return None
            row = conn.execute(
                "SELECT task_id, fingerprint FROM idempotency WHERE idem_key = ?",
                (idem_key,),
            ).fetchone()

        if row is None:  # pragma: no cover - INSERT OR IGNORE 与 SELECT 之间被删，极罕见
            raise _conflict("idem key vanished: %s" % idem_key, IDEM_CONFLICT)

        existing_task, existing_fp = str(row[0]), str(row[1])
        if existing_fp == fingerprint:
            return existing_task
        raise _conflict(
            "idem_key %s reused with different payload (fingerprint mismatch)" % idem_key,
            IDEM_CONFLICT,
        )

    def lookup(self, idem_key: str) -> Optional[Dict[str, Any]]:
        with atomic(self.db) as conn:
            row = conn.execute(
                "SELECT idem_key, task_id, fingerprint, created_at FROM idempotency "
                "WHERE idem_key = ?",
                (idem_key,),
            ).fetchone()
        return dict(row) if row is not None else None

    def release(self, idem_key: str) -> bool:
        """释放占位。用于"占位后创建任务失败"的回滚路径。

        如果不释放，客户端重试会一直被判定为"已存在"而拿到一个根本不存在的
        task_id —— 那是最难查的一类 bug（幂等表有记录、任务表查不到）。
        """
        with atomic(self.db) as conn:
            cur = conn.execute("DELETE FROM idempotency WHERE idem_key = ?", (idem_key,))
            return cur.rowcount > 0

    def rebind(self, idem_key: str, task_id: str) -> bool:
        """把占位 task_id 改成真实 task_id（调用方自己生成了不同 id 时用）。"""
        with atomic(self.db) as conn:
            cur = conn.execute(
                "UPDATE idempotency SET task_id = ? WHERE idem_key = ?", (task_id, idem_key)
            )
            return cur.rowcount > 0

    def count(self) -> int:
        with atomic(self.db) as conn:
            row = conn.execute("SELECT COUNT(*) FROM idempotency").fetchone()
        return int(row[0]) if row is not None else 0


__all__ = ["IdemRepo", "make_fingerprint", "IDEM_CONFLICT"]
