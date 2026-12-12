"""精细租约（lease）管理。

**为什么 tasks 表上已经有 lease_owner，还要单独一张 leases 表？**

``tasks.lease_owner`` 只回答"谁在跑"，它有个致命缺陷：**没法区分"同一个 worker
的上一次执行"和"它的下一次执行"**。

典型事故（脑裂 split-brain）：
  1. worker A 领走任务，开始跑；
  2. A 卡住（GC / 网络挂起），租约过期；
  3. worker B 领走同一任务，开始跑；
  4. A 复活，跑完，``release()`` 把租约清了 —— **它清掉的是 B 的租约**；
  5. 第三个 worker C 看到无主，也领走，于是 B 和 C 同时跑，产物互相覆盖。

解决办法：每次 acquire 生成一个新的 **token**，释放/续约都必须带上 token。
A 手里是旧 token，matches 失败，释放动作无效 —— 这叫 fencing token。
token 用 ``secrets.token_hex(8)``（CSPRNG，不能用 random，worker 之间要防猜测碰撞）。

注意：本表的租约和 ``TaskRepo.claim_due`` 里写的 ``tasks.lease_owner`` 是
**两层**：claim_due 是粗粒度的"抢占队列"，本表是精细的"运行期所有权"。
真正的互斥以本表 token 为准。
"""

import secrets
from typing import List, Optional

from tasklane.contract import LeaseLost, now_iso

from .db import Database
from .tx import atomic, iso_after


def _lease_lost(message: str):
    """构造 ``LeaseLost``，兼容契约层可能的构造签名差异。"""
    try:
        return LeaseLost(message)
    except TypeError:
        return LeaseLost()


class LeaseRepo:
    """leases 表仓库：acquire / heartbeat / release / sweep。"""

    def __init__(self, db: Database) -> None:
        self.db = db

    # ------------------------------------------------------------------ 获取
    def acquire(self, task_id: str, owner: str, ttl_seconds: float = 60) -> str:
        """尝试拿租约，返回新的 token；拿不到抛 ``LeaseLost``。

        实现用 UPSERT + 条件 DO UPDATE：
          * 行不存在 -> INSERT（首次获取）；
          * 行存在且已过期 -> DO UPDATE 覆盖（抢占僵尸租约）；
          * 行存在且未过期 -> DO UPDATE 的 WHERE 不成立，rowcount 0 -> 失败。

        为什么不用"先 SELECT 判断再 INSERT/UPDATE"：两个 worker 会同时读到
        "已过期"，然后都去覆盖，谁后写谁赢，但两者都以为自己赢了。
        单条 UPSERT 由 SQLite 在写锁内原子完成判断。
        """
        now = now_iso()
        expires_at = iso_after(now, ttl_seconds)
        token = secrets.token_hex(8)
        with atomic(self.db) as conn:
            conn.execute(
                "INSERT INTO leases (task_id, owner, token, acquired_at, expires_at, heartbeat_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(task_id) DO UPDATE SET "
                "  owner = excluded.owner, token = excluded.token, "
                "  acquired_at = excluded.acquired_at, expires_at = excluded.expires_at, "
                "  heartbeat_at = excluded.heartbeat_at "
                "WHERE leases.expires_at < ?",
                (task_id, owner, token, now, expires_at, now, now),
            )
            # rowcount 在 UPSERT 里对"DO UPDATE 被 WHERE 挡住"的行返回 0，
            # 但为了不依赖这个细节，再回读一次 token：只有库里确实是我的 token 才算赢。
            row = conn.execute(
                "SELECT token FROM leases WHERE task_id = ?", (task_id,)
            ).fetchone()
        if row is None or row[0] != token:
            raise _lease_lost("lease for task %s is held by another owner" % task_id)
        return token

    def heartbeat(self, task_id: str, owner: str, token: str, ttl_seconds: float = 60) -> bool:
        """续约。token 不匹配返回 False（说明租约已被别人接管）。

        已经过期的租约**拒绝续约**（也返回 False）：它可能已被别人抢走，
        允许续约等于让两个 worker 同时持有有效租约，等于没有租约。
        """
        now = now_iso()
        expires_at = iso_after(now, ttl_seconds)
        with atomic(self.db) as conn:
            cur = conn.execute(
                "UPDATE leases SET heartbeat_at = ?, expires_at = ? "
                "WHERE task_id = ? AND owner = ? AND token = ? AND expires_at >= ?",
                (now, expires_at, task_id, owner, token, now),
            )
            return cur.rowcount > 0

    def release(self, task_id: str, owner: str, token: str) -> bool:
        """释放租约，**必须带 token 校验**（见模块注释的脑裂场景）。"""
        with atomic(self.db) as conn:
            cur = conn.execute(
                "DELETE FROM leases WHERE task_id = ? AND owner = ? AND token = ?",
                (task_id, owner, token),
            )
            return cur.rowcount > 0

    def force_release(self, task_id: str) -> bool:
        """管理员/回收器强制释放（不需要 token）。只在确认 worker 已死时用。"""
        with atomic(self.db) as conn:
            cur = conn.execute("DELETE FROM leases WHERE task_id = ?", (task_id,))
            return cur.rowcount > 0

    # ------------------------------------------------------------------ 查询
    def is_expired(self, task_id: str, now: Optional[str] = None) -> bool:
        """没有租约也算"已过期"——没人持有就等于可以拿。"""
        now = now or now_iso()
        with atomic(self.db) as conn:
            row = conn.execute(
                "SELECT expires_at FROM leases WHERE task_id = ?", (task_id,)
            ).fetchone()
        if row is None:
            return True
        # 定长 ISO-8601 UTC 字符串可直接字典序比较（见 schema.py 的说明）
        return str(row[0]) < now

    def owner_of(self, task_id: str) -> Optional[str]:
        with atomic(self.db) as conn:
            row = conn.execute(
                "SELECT owner FROM leases WHERE task_id = ?", (task_id,)
            ).fetchone()
        return str(row[0]) if row is not None else None

    def expires_at(self, task_id: str) -> Optional[str]:
        with atomic(self.db) as conn:
            row = conn.execute(
                "SELECT expires_at FROM leases WHERE task_id = ?", (task_id,)
            ).fetchone()
        return str(row[0]) if row is not None else None

    def get(self, task_id: str) -> Optional[dict]:
        with atomic(self.db) as conn:
            row = conn.execute(
                "SELECT task_id, owner, token, acquired_at, expires_at, heartbeat_at "
                "FROM leases WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    # ------------------------------------------------------------------ 回收
    def sweep_expired(self, now: Optional[str] = None) -> List[str]:
        """删除所有已过期租约，返回被清掉的 task_id 列表。

        先 SELECT 再按 id 列表 DELETE：需要返回具体 id 给上层去发 LEASE_LOST 事件，
        ``DELETE ... RETURNING`` 要 3.35+，这里不折腾兼容性，两条语句放在
        同一个事务里同样安全。
        """
        now = now or now_iso()
        with atomic(self.db) as conn:
            rows = conn.execute(
                "SELECT task_id FROM leases WHERE expires_at < ?", (now,)
            ).fetchall()
            gone = [str(r[0]) for r in rows]
            if gone:
                placeholders = ",".join("?" for _ in gone)
                conn.execute(
                    "DELETE FROM leases WHERE task_id IN (%s)" % placeholders,
                    tuple(gone),
                )
        return gone

    def count(self) -> int:
        with atomic(self.db) as conn:
            row = conn.execute("SELECT COUNT(*) FROM leases").fetchone()
        return int(row[0]) if row is not None else 0


__all__ = ["LeaseRepo"]
