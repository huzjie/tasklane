"""任务表的读写。

设计要点（都是踩过坑换来的）：

1. **状态变更一律用 CAS（compare-and-swap）单条 UPDATE**，绝不在 Python 里
   "先读出来、判断、再写回去"。读后写在并发下必丢更新：两个 worker 同时读到
   WORKING，都判断"可以改成 COMPLETED"，后写的就把前者的结果覆盖掉。
   ``UPDATE ... WHERE state = <读到的状态>`` 语义是"只有状态还是我以为的那样才写"，
   ``rowcount == 0`` 就说明有人抢跑了。

2. **过滤全部下推成 WHERE**。本文件里没有一行"把全表捞进内存再过滤"的代码。
   原因不只是性能：全表捞取在数据量上来后会让内存爆掉，而且过滤逻辑一旦重复
   两处（SQL 一处、Python 一处）就必然不同步。

3. **禁止 f-string / % / + 拼 SQL 值**（本文件所有值都用 ``?`` 绑定）。
   唯一允许拼接的是标识符和占位符个数（如 ``?,?,?``），且来源必须是代码常量。
"""

import hashlib
import json
import sqlite3
from typing import Any, Dict, List, Optional

from tasklane.contract import (
    TERMINAL_STATES,
    A2aTaskState,
    NotFound,
    StoreError,
    TaskView,
    new_task_id,
    now_iso,
)
from tasklane.contract.state import assert_legal_transition, is_terminal

from .db import Database
from .tx import _conflict, atomic, iso_after, state_value

# 读取任务时统一使用的列顺序。集中一处，避免某个方法漏列导致 TaskView 字段缺失。
_COLUMNS = (
    "task_id, context_id, kind, state, result_type, input_json, output_json, "
    "pending_input_json, request_state, request_state_hash, attempts, max_attempts, "
    "error_json, lease_owner, lease_expires_at, deadline_at, created_at, updated_at, "
    "trace_id, idem_key, parent_task_id, artifacts_json, metadata_json"
)

# 允许排序的列白名单。ORDER BY 后面的东西不能参数绑定（它是标识符/表达式），
# 所以必须用白名单挡住注入——这是本文件唯一"拼接"的地方。
_ORDERABLE = {
    "created_at",
    "updated_at",
    "state",
    "kind",
    "attempts",
    "deadline_at",
    "task_id",
}

# 可以被 claim 的状态：只有"待跑"和"正在跑（但租约丢了）"。
_RUNNABLE_STATES = ["TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"]


# ---------------------------------------------------------------------------
# JSON 列编解码
# ---------------------------------------------------------------------------
def _dumps(value: Any) -> str:
    # ensure_ascii=False：中文原文入库，方便运维直接 sqlite3 手查；
    # sort_keys=True：同样内容得到同样字符串，方便做指纹/去重比较。
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _loads(text: Optional[str], default: Any) -> Any:
    if text is None or text == "":
        return default
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        # 库里存了脏数据时不要让整个读路径崩掉——返回默认值，让上层继续跑，
        # 而不是让一次坏写入毒死所有列表查询。
        return default


def _err_to_json(error: Any) -> Optional[str]:
    """``TaskView.error`` 可能是 None / str / dict，统一存成 JSON 对象。"""
    if error is None:
        return None
    if isinstance(error, dict):
        return _dumps(error)
    return _dumps({"message": str(error)})


def _err_from_json(text: Optional[str]) -> Any:
    return _loads(text, None)


def _row_to_view(row: Any) -> Optional[TaskView]:
    """sqlite3.Row / dict -> TaskView。

    优先用契约层的 ``TaskView.from_row``（它在那边维护列名映射）。
    但如果契约层对某些列的处理和我们这里不一致（并行开发中很常见），
    就回退到自己逐字段构造，保证 store 不会因为契约层的小改动整段不可用。
    """
    if row is None:
        return None
    data = dict(row)
    from_row = getattr(TaskView, "from_row", None)
    if callable(from_row):
        try:
            view = from_row(data)
            if view is not None:
                return view
        except Exception:
            pass
    return _fallback_view(data)


def _fallback_view(data: Dict[str, Any]) -> TaskView:
    import dataclasses  # 局部导入：只有兜底路径需要它

    decoded = dict(data)
    decoded["input"] = _loads(data.get("input_json"), {})
    decoded["output"] = _loads(data.get("output_json"), None)
    decoded["pending_input"] = _loads(data.get("pending_input_json"), None)
    decoded["error"] = _err_from_json(data.get("error_json"))
    decoded["metadata"] = _loads(data.get("metadata_json"), {})
    state_text = data.get("state")
    if state_text is not None:
        try:
            decoded["state"] = A2aTaskState(state_text)
        except ValueError:
            decoded["state"] = state_text
    try:
        names = {f.name for f in dataclasses.fields(TaskView)}
    except TypeError:
        names = set()
    kwargs = {k: v for k, v in decoded.items() if k in names}
    return TaskView(**kwargs)


def _dumps_artifacts(arts):
    """序列化产物清单。

    空值统一成 ``'[]'`` 而不是 NULL：列声明是 ``NOT NULL DEFAULT '[]'``，
    写入 NULL 会直接撞约束；而且客户端拿到的应该是「空数组」而不是「没有这个字段」。
    """
    if not arts:
        return "[]"
    out = []
    for a in arts:
        if hasattr(a, "to_dict"):
            out.append(a.to_dict())
        elif isinstance(a, dict):
            out.append(a)
        else:  # 未知形态：宁可丢掉这一条，也不要让整行写不进去
            continue
    return _dumps(out)


def _placeholders(n: int) -> str:
    """生成 ``?,?,?``。只拼占位符，不拼值。"""
    return ",".join("?" for _ in range(max(0, int(n))))


class TaskRepo:
    """tasks 表的仓库。"""

    def __init__(self, db: Database) -> None:
        self.db = db
        self._supports_returning = sqlite3.sqlite_version_info >= (3, 35, 0)

    # ------------------------------------------------------------------ 读
    def get(self, task_id: str) -> TaskView:
        view = self.try_get(task_id)
        if view is None:
            raise NotFound("task not found: %s" % task_id)
        return view

    def try_get(self, task_id: str) -> Optional[TaskView]:
        with atomic(self.db) as conn:
            row = conn.execute(
                "SELECT " + _COLUMNS + " FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return _row_to_view(row)

    def find_by_idem(self, idem_key: str) -> Optional[TaskView]:
        if not idem_key:
            return None
        with atomic(self.db) as conn:
            row = conn.execute(
                "SELECT " + _COLUMNS + " FROM tasks WHERE idem_key = ? LIMIT 1",
                (idem_key,),
            ).fetchone()
        return _row_to_view(row)

    def list_tasks(
        self,
        *,
        state: Optional[Any] = None,
        states: Optional[List[Any]] = None,
        kind: Optional[str] = None,
        context_id: Optional[str] = None,
        lease_owner: Optional[str] = None,
        parent_task_id: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "updated_at DESC",
    ) -> List[TaskView]:
        """按条件分页列任务。每个条件都变成 WHERE 子句（下推到 SQL）。"""
        where: List[str] = []
        params: List[Any] = []

        if state is not None:
            where.append("state = ?")
            params.append(state_value(state))
        if states:
            values = [state_value(s) for s in states]
            where.append("state IN (%s)" % _placeholders(len(values)))
            params.extend(values)
        if kind is not None:
            where.append("kind = ?")
            params.append(kind)
        if context_id is not None:
            where.append("context_id = ?")
            params.append(context_id)
        if lease_owner is not None:
            where.append("lease_owner = ?")
            params.append(lease_owner)
        if parent_task_id is not None:
            where.append("parent_task_id = ?")
            params.append(parent_task_id)

        sql = "SELECT " + _COLUMNS + " FROM tasks"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY " + self._safe_order(order)
        sql += " LIMIT ? OFFSET ?"
        params.append(int(limit))
        params.append(int(offset))

        with atomic(self.db) as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [v for v in (_row_to_view(r) for r in rows) if v is not None]

    @staticmethod
    def _safe_order(order: str) -> str:
        """校验 ORDER BY 片段。非法输入直接丢弃，退回默认排序而不是抛错。"""
        parts = str(order or "").strip().split()
        if not parts:
            return "updated_at DESC"
        column = parts[0].lower()
        direction = "DESC"
        if len(parts) > 1:
            direction = parts[1].upper()
        if column not in _ORDERABLE or direction not in ("ASC", "DESC"):
            return "updated_at DESC"
        return "%s %s" % (column, direction)

    # ------------------------------------------------------------------ 写
    def insert(self, view: TaskView) -> None:
        now = now_iso()
        state_text = state_value(getattr(view, "state", None))
        payload = (
            getattr(view, "task_id", None) or new_task_id(),
            getattr(view, "context_id", None) or "",
            getattr(view, "kind", None) or "default",
            state_text,
            state_value(getattr(view, "result_type", None)) or "text",
            _dumps(getattr(view, "input", None) or {}),
            None
            if getattr(view, "output", None) is None
            else _dumps(getattr(view, "output", None)),
            None
            if getattr(view, "pending_input", None) is None
            else _dumps(getattr(view, "pending_input", None)),
            getattr(view, "request_state", None),
            getattr(view, "request_state_hash", None) or "",
            int(getattr(view, "attempts", 0) or 0),
            int(getattr(view, "max_attempts", 3) or 3),
            _err_to_json(getattr(view, "error", None)),
            getattr(view, "lease_owner", None),
            getattr(view, "lease_expires_at", None),
            getattr(view, "deadline_at", None),
            getattr(view, "created_at", None) or now,
            getattr(view, "updated_at", None) or now,
            getattr(view, "trace_id", None) or "",
            getattr(view, "idem_key", None),
            getattr(view, "parent_task_id", None),
            # 产物清单必须跟着任务一起落库：产物正文在 artifacts 表，
            # 但「这个任务交付了哪几件」是任务自身的属性。
            _dumps_artifacts(getattr(view, "artifacts", None)),
            _dumps(getattr(view, "metadata", None) or {}),
        )
        sql = (
            "INSERT INTO tasks (" + _COLUMNS + ") VALUES (" + _placeholders(23) + ")"
        )
        with atomic(self.db) as conn:
            try:
                conn.execute(sql, payload)
            except sqlite3.IntegrityError as exc:
                # 主键冲突（重复提交同一 task_id）或 idem_key 唯一索引冲突。
                # 两者都是"冲突"而不是"存储错误"：调用方拿到已存在的那份即可。
                if view.idem_key and "idem" in str(exc).lower():
                    alias = self.find_by_idem(view.idem_key)
                    if alias is not None:
                        raise _conflict(
                            "idem_key already used by task %s" % alias.task_id
                        ) from exc
                raise _conflict("task already exists: %s" % payload[0]) from exc

    def update(self, view: TaskView, expect_state: Optional[Any] = None) -> None:
        """整行更新（``created_at`` 不可变，不参与 SET）。

        ``expect_state`` 给定时变成 WHERE 条件，实现乐观锁。
        ``rowcount == 0`` 需要区分两种情况，否则调用方无法决定"重试"还是"放弃"：
          * 任务根本不存在 -> ``NotFound``
          * 任务存在但状态已变 -> ``Conflict``（retryable）
        """
        params: List[Any] = [
            getattr(view, "context_id", None) or "",
            getattr(view, "kind", None) or "default",
            state_value(getattr(view, "state", None)),
            state_value(getattr(view, "result_type", None)) or "text",
            _dumps(getattr(view, "input", None) or {}),
            None
            if getattr(view, "output", None) is None
            else _dumps(getattr(view, "output", None)),
            None
            if getattr(view, "pending_input", None) is None
            else _dumps(getattr(view, "pending_input", None)),
            getattr(view, "request_state", None),
            getattr(view, "request_state_hash", None) or "",
            int(getattr(view, "attempts", 0) or 0),
            int(getattr(view, "max_attempts", 3) or 3),
            _err_to_json(getattr(view, "error", None)),
            getattr(view, "lease_owner", None),
            getattr(view, "lease_expires_at", None),
            getattr(view, "deadline_at", None),
            getattr(view, "updated_at", None) or now_iso(),
            getattr(view, "trace_id", None) or "",
            getattr(view, "idem_key", None),
            getattr(view, "parent_task_id", None),
            _dumps_artifacts(getattr(view, "artifacts", None)),
            _dumps(getattr(view, "metadata", None) or {}),
        ]
        sql = (
            "UPDATE tasks SET context_id = ?, kind = ?, state = ?, result_type = ?, "
            "input_json = ?, output_json = ?, pending_input_json = ?, request_state = ?, "
            "request_state_hash = ?, attempts = ?, max_attempts = ?, error_json = ?, "
            "lease_owner = ?, lease_expires_at = ?, deadline_at = ?, updated_at = ?, "
            "trace_id = ?, idem_key = ?, parent_task_id = ?, artifacts_json = ?, "
            "metadata_json = ? "
            "WHERE task_id = ?"
        )
        params.append(view.task_id)
        if expect_state is not None:
            sql += " AND state = ?"
            params.append(state_value(expect_state))

        with atomic(self.db) as conn:
            cur = conn.execute(sql, tuple(params))
            changed = cur.rowcount
        if changed == 0:
            self._explain_miss(view.task_id, expect_state)

    def transition(
        self,
        task_id: str,
        to_state: Any,
        *,
        expect_from: Optional[Any] = None,
        message: str = "",
        actor: str = "engine",
        data: Optional[Dict[str, Any]] = None,
    ) -> TaskView:
        """状态迁移：先校验合法性，再用**单条 CAS UPDATE** 落地。

        为什么还要先 ``get``？因为 ``assert_legal_transition`` 需要知道
        "从哪来"。这次读**只用于校验**，真正的写入仍然是 CAS——
        读和写之间状态若被别人改掉，UPDATE 的 rowcount 会是 0，我们抛 Conflict，
        不会产生错误迁移。

        ``message`` / ``actor`` / ``data`` 在这里只为 API 完整而存在：
        事件记录是 EventRepo 的职责（事务边界更好控制），本方法不写事件表，
        避免"改了状态但事件写失败"时两边状态不一致。
        """
        current = self.get(task_id)
        from_state = getattr(current, "state", None)
        assert_legal_transition(from_state, to_state)
        if expect_from is not None and state_value(expect_from) != state_value(from_state):
            raise _conflict(
                "task %s state changed: expected %s, found %s"
                % (task_id, state_value(expect_from), state_value(from_state))
            )

        now = now_iso()
        with atomic(self.db) as conn:
            cur = conn.execute(
                "UPDATE tasks SET state = ?, updated_at = ? WHERE task_id = ? AND state = ?",
                (state_value(to_state), now, task_id, state_value(from_state)),
            )
            if cur.rowcount == 0:
                # 读完之后有人改过状态（或删了任务），fail fast 让上层重试。
                raise _conflict(
                    "lost race transitioning task %s from %s"
                    % (task_id, state_value(from_state))
                )
        return self.get(task_id)

    def _explain_miss(self, task_id: str, expect_state: Optional[Any]) -> None:
        row = self.try_get(task_id)
        if row is None:
            raise NotFound("task not found: %s" % task_id)
        raise _conflict(
            "task %s state changed (expected %s, now %s)"
            % (task_id, state_value(expect_state), state_value(row.state))
        )

    # ------------------------------------------------------------------ 调度
    def claim_due(
        self,
        now: str,
        lease_owner: str,
        lease_seconds: float,
        limit: int = 10,
        kinds: Optional[List[str]] = None,
    ) -> List[str]:
        """抢占"该跑"的任务：无主或租约过期的 SUBMITTED/WORKING 任务。

        这是 worker 的心脏，正确性要求：
          * **必须原子**：SELECT 出候选再 UPDATE 会有窗口期，两个 worker 会抢到同一个任务。
            所以用 ``UPDATE ... WHERE task_id IN (SELECT ...) RETURNING task_id``
            一条语句完成"选中 + 打标"。
          * **必须过滤 deadline**：已过期的任务不该被领走（上层会把它判失败）。
          * ``lease_expires_at IS NULL`` 也要算"可抢占"：历史数据可能只有 owner 没有到期时间。

        ``RETURNING`` 是 SQLite 3.35+ 才有的，为了兼容老内置 SQLite（很多发行版
        自带 3.31）保留 fallback：先 SELECT 候选，再逐条 CAS UPDATE，
        用 rowcount 判是否抢到——语义相同，只是多几次往返。
        """
        expires_at = iso_after(now, lease_seconds)
        kind_clause = ""
        kind_params: List[Any] = []
        if kinds:
            kind_clause = " AND kind IN (%s)" % _placeholders(len(kinds))
            kind_params = list(kinds)

        where_sql = (
            "state IN (?, ?) "
            "AND (lease_owner IS NULL OR lease_expires_at IS NULL OR lease_expires_at < ?) "
            "AND (deadline_at IS NULL OR deadline_at > ?)"
            + kind_clause
        )
        # 参数顺序必须与 where_sql 里 ? 的出现顺序完全一致：
        # state(2 个) -> lease_expires_at < ? -> deadline_at > ? -> kinds
        where_params = list(_RUNNABLE_STATES) + [now, now] + kind_params

        if self._supports_returning:
            sql = (
                "UPDATE tasks SET lease_owner = ?, lease_expires_at = ?, updated_at = ? "
                "WHERE task_id IN (SELECT task_id FROM tasks WHERE " + where_sql + " "
                "ORDER BY updated_at ASC LIMIT ?) "
                "RETURNING task_id"
            )
            params = [lease_owner, expires_at, now] + where_params + [int(limit)]
            try:
                with atomic(self.db) as conn:
                    rows = conn.execute(sql, tuple(params)).fetchall()
                return [r[0] for r in rows]
            except sqlite3.OperationalError as exc:
                # 编译期没有 RETURNING（老版本）时 SQLite 报语法错，退化到 fallback。
                if "returning" not in str(exc).lower() and "syntax" not in str(exc).lower():
                    raise
                self._supports_returning = False

        # ---- fallback: SELECT + 逐条 CAS ----
        select_sql = (
            "SELECT task_id FROM tasks WHERE " + where_sql + " ORDER BY updated_at ASC LIMIT ?"
        )
        with atomic(self.db) as conn:
            candidates = [
                r[0] for r in conn.execute(select_sql, tuple(where_params + [int(limit)])).fetchall()
            ]
        claimed: List[str] = []
        cas_sql = (
            "UPDATE tasks SET lease_owner = ?, lease_expires_at = ?, updated_at = ? "
            "WHERE task_id = ? AND state IN (?, ?) "
            "AND (lease_owner IS NULL OR lease_expires_at IS NULL OR lease_expires_at < ?)"
        )
        with atomic(self.db) as conn:
            for task_id in candidates:
                cur = conn.execute(
                    cas_sql,
                    (
                        lease_owner,
                        expires_at,
                        now,
                        task_id,
                        _RUNNABLE_STATES[0],
                        _RUNNABLE_STATES[1],
                        now,
                    ),
                )
                if cur.rowcount > 0:
                    claimed.append(task_id)
        return claimed

    def requeue_expired(self, now: str) -> int:
        """租约过期且非终态的任务清空租约标记，让它们能被重新 claim。"""
        terminal = [state_value(s) for s in TERMINAL_STATES]
        sql = (
            "UPDATE tasks SET lease_owner = NULL, lease_expires_at = NULL, updated_at = ? "
            "WHERE lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL "
            "AND lease_expires_at < ? AND state NOT IN (%s)" % _placeholders(len(terminal))
        )
        params = [now, now] + terminal
        with atomic(self.db) as conn:
            cur = conn.execute(sql, tuple(params))
            return cur.rowcount

    def count_by_state(self) -> Dict[str, int]:
        """各状态任务数。GROUP BY 下推到 SQL，不要在 Python 里数。"""
        with atomic(self.db) as conn:
            rows = conn.execute(
                "SELECT state, COUNT(*) FROM tasks GROUP BY state"
            ).fetchall()
        return {str(r[0]): int(r[1]) for r in rows}

    def stats_age(self, now: str) -> Dict[str, float]:
        """各状态任务的平均滞留秒数（now - updated_at）。

        用 SQL 的 julianday 算：julianday 返回"儒略日"浮点数，
        两数相减就是天数，乘 86400 得秒。这比把全表捞出来在 Python 里
        逐个 parse 时间快得多，也不用担心时区。

        jdate() 里把 'T'/'Z' 换成空格再比较：SQLite 的 julianday 虽然能吃
        ISO-8601，但历史版本对结尾 'Z' 的处理有差异，统一成
        "YYYY-MM-DD HH:MM:SS" 是最稳的写法。
        """
        sql = (
            "SELECT state, COUNT(*), "
            "AVG((julianday(replace(replace(?, 'T', ' '), 'Z', '')) "
            "   - julianday(replace(replace(updated_at, 'T', ' '), 'Z', ''))) * 86400.0) "
            "FROM tasks GROUP BY state"
        )
        with atomic(self.db) as conn:
            rows = conn.execute(sql, (now,)).fetchall()
        out: Dict[str, float] = {}
        for row in rows:
            avg = row[2]
            out[str(row[0])] = float(avg) if avg is not None else 0.0
        return out

    def delete(self, task_id: str) -> bool:
        """删除任务及其附属行（事件、产物、租约）。

        为什么要连带删：schema 里没有建 FOREIGN KEY（任务的历史数据要能脱离
        父行独立审计），所以级联必须显式做，否则会留下永远不会被访问的孤儿行，
        既占空间又让 table_counts 对不上。
        """
        with atomic(self.db) as conn:
            cur = conn.execute("DELETE FROM tasks WHERE task_id = ?", (task_id,))
            existed = cur.rowcount > 0
            if existed:
                for table in ("task_events", "artifacts", "leases"):
                    conn.execute(
                        "DELETE FROM " + table + " WHERE task_id = ?", (task_id,)
                    )
        return existed

    # ------------------------------------------------------------------ 字段级更新
    def set_result(self, task_id: str, output: Any, result_type: Any = None) -> None:
        sets = ["output_json = ?", "updated_at = ?"]
        params: List[Any] = [_dumps(output), now_iso()]
        if result_type is not None:
            sets.append("result_type = ?")
            params.append(state_value(result_type))
        params.append(task_id)
        with atomic(self.db) as conn:
            cur = conn.execute(
                "UPDATE tasks SET " + ", ".join(sets) + " WHERE task_id = ?", tuple(params)
            )
            if cur.rowcount == 0:
                raise NotFound("task not found: %s" % task_id)

    def set_error(
        self,
        task_id: str,
        code: str,
        message: str,
        retryable: bool = False,
        detail: Optional[Any] = None,
    ) -> None:
        payload: Dict[str, Any] = {
            "code": code,
            "message": message,
            "retryable": bool(retryable),
        }
        if detail is not None:
            payload["detail"] = detail
        with atomic(self.db) as conn:
            cur = conn.execute(
                "UPDATE tasks SET error_json = ?, updated_at = ? WHERE task_id = ?",
                (_dumps(payload), now_iso(), task_id),
            )
            if cur.rowcount == 0:
                raise NotFound("task not found: %s" % task_id)

    def set_pending_input(
        self, task_id: str, payload: Any, request_state: str
    ) -> None:
        """记录"我在等用户输入"。

        同时写 ``request_state_hash``：用挂起请求本身做指纹。
        worker 恢复时比对指纹，就能判断用户这次给的是不是同一轮的答案，
        防止"问题 A 的答案被塞进问题 B"这类串台。
        """
        digest = hashlib.sha256(_dumps(payload).encode("utf-8")).hexdigest()
        with atomic(self.db) as conn:
            cur = conn.execute(
                "UPDATE tasks SET pending_input_json = ?, request_state = ?, "
                "request_state_hash = ?, updated_at = ? WHERE task_id = ?",
                (_dumps(payload), request_state, digest, now_iso(), task_id),
            )
            if cur.rowcount == 0:
                raise NotFound("task not found: %s" % task_id)

    def clear_pending_input(self, task_id: str) -> None:
        with atomic(self.db) as conn:
            cur = conn.execute(
                "UPDATE tasks SET pending_input_json = NULL, request_state = NULL, "
                "request_state_hash = '', updated_at = ? WHERE task_id = ?",
                (now_iso(), task_id),
            )
            if cur.rowcount == 0:
                raise NotFound("task not found: %s" % task_id)

    def bump_attempts(self, task_id: str) -> int:
        """attempts += 1，返回新值。

        用 ``attempts = attempts + 1`` 在 SQL 里自增，而不是"读出来 +1 再写回"：
        后者并发下两个 worker 各自读到 1，都写 2，实际跑了两轮却只记了一次，
        重试上限就形同虚设。
        """
        with atomic(self.db) as conn:
            if self._supports_returning:
                cur = conn.execute(
                    "UPDATE tasks SET attempts = attempts + 1, updated_at = ? "
                    "WHERE task_id = ? RETURNING attempts",
                    (now_iso(), task_id),
                )
                row = cur.fetchone()
                if row is None:
                    raise NotFound("task not found: %s" % task_id)
                return int(row[0])
            # fallback：老 SQLite 没有 RETURNING，同事务内补一次 SELECT
            cur = conn.execute(
                "UPDATE tasks SET attempts = attempts + 1, updated_at = ? WHERE task_id = ?",
                (now_iso(), task_id),
            )
            if cur.rowcount == 0:
                raise NotFound("task not found: %s" % task_id)
            row = conn.execute(
                "SELECT attempts FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        if row is None:  # pragma: no cover - 理论上不可达
            raise StoreError("attempts vanished for %s" % task_id)
        return int(row[0])

    # ------------------------------------------------------------------ 便捷
    def is_terminal_state(self, task_id: str) -> bool:
        view = self.try_get(task_id)
        return bool(view is not None and is_terminal(getattr(view, "state", None)))
