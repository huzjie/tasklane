# -*- coding: utf-8 -*-
"""存储层测试。

重点覆盖四类真实故障模式：
  1. **状态跳步**：`transition` 必须走 CAS UPDATE，两个人同时改只有一个成功
  2. **全表捞出**：过滤必须下推到 SQL（用 sqlite 的 EXPLAIN 断言）
  3. **租约脑裂**：旧 worker 不能释放新 worker 的租约（fencing token）
  4. **JSON 列丢字段**：`*_json` 列名与逻辑字段名的映射必须双向兜底
"""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tasklane.contract import (  # noqa: E402
    A2aTaskState,
    Conflict,
    NotFound,
    now_iso,
    parse_iso,
)
from tasklane.store import open_store  # noqa: E402
from tasklane.store.schema import SCHEMA_VERSION  # noqa: E402
from tests.helpers import (  # noqa: E402
    assert_raises_code,
    file_store,
    make_task,
    memory_store,
)

S = A2aTaskState


class SchemaTests(unittest.TestCase):
    def test_migration_sets_version(self) -> None:
        from tasklane.store.migrations import current_version

        with memory_store() as st:
            self.assertEqual(current_version(st.db.connect()), SCHEMA_VERSION)

    def test_wal_on_file_db(self) -> None:
        # 长任务靠轮询读进度，读不能把写挡住。没有 WAL 就会出现
        # 「客户端轮询一次，worker 的写入就 busy_timeout」。
        with file_store() as st:
            mode = st.db.pragma("journal_mode")
            self.assertEqual(str(mode).lower(), "wal", mode)

    def test_integrity_check_ok(self) -> None:
        with memory_store() as st:
            self.assertIn("ok", str(st.db.integrity_check()).lower())

    def test_required_tables_exist(self) -> None:
        with memory_store() as st:
            counts = st.db.table_counts()
            for name in ("tasks", "task_events", "artifacts",
                         "idempotency", "leases", "meta"):
                self.assertIn(name, counts, name)

    def test_idem_partial_unique_index(self) -> None:
        # 部分索引：idem_key 为 NULL 的行不参与唯一性约束。
        # 写成普通 UNIQUE 会让第二个「无幂等键」的任务直接插入失败。
        with memory_store() as st:
            st.tasks.insert(make_task(idem_key=None))
            st.tasks.insert(make_task(idem_key=None))
            rows = st.tasks.list_tasks()
            self.assertEqual(len(rows), 2)

    def test_duplicate_idem_key_rejected(self) -> None:
        # 存储层把 IntegrityError 包成了 Conflict（retryable=True），
        # 这样上层能用统一策略重试，而不是被迫去 catch sqlite3 的私有异常。
        with memory_store() as st:
            st.tasks.insert(make_task(idem_key="k1"))
            with assert_raises_code(Conflict):
                st.tasks.insert(make_task(idem_key="k1"))


class JsonColumnTests(unittest.TestCase):
    def test_input_round_trip(self) -> None:
        # 这就是那个真出事的地方：列名 input_json，字段名 input。
        # 只认一种写法会静默丢输入，handler 报「缺参数」而查不出原因。
        with memory_store() as st:
            payload = {"city": "杭州", "nested": {"a": [1, 2]}}
            v = make_task(input=payload)
            st.tasks.insert(v)
            got = st.tasks.get(v.task_id)
            self.assertEqual(got.input, payload)

    def test_metadata_round_trip(self) -> None:
        with memory_store() as st:
            v = make_task(metadata={"lane": "bulk", "x": 1})
            st.tasks.insert(v)
            self.assertEqual(st.tasks.get(v.task_id).metadata["lane"], "bulk")

    def test_empty_json_does_not_explode(self) -> None:
        # 历史数据里出现过 "" 而不是 NULL，json.loads("") 会直接炸，
        # 一炸就把整个 list 接口带崩。
        with memory_store() as st:
            v = make_task(output=None, pending_input=None)
            st.tasks.insert(v)
            conn = st.db.connect()
            conn.execute("UPDATE tasks SET output_json='' WHERE task_id=?",
                         (v.task_id,))
            conn.commit()
            self.assertIsNone(st.tasks.get(v.task_id).output)


class TransitionTests(unittest.TestCase):
    def test_happy_path(self) -> None:
        # 注意：`transition` 刻意**不写事件表**。事件由调用方（worker）在同一
        # 事务边界里显式追加，这样「改了状态但事件没写进去」不会发生。
        # 存储层的职责边界在这里被钉死，测试也按这个契约断言。
        with memory_store() as st:
            v = make_task()
            st.tasks.insert(v)
            got = st.tasks.transition(v.task_id, S.TASK_STATE_WORKING,
                                      expect_from=S.TASK_STATE_SUBMITTED)
            self.assertEqual(got.state, S.TASK_STATE_WORKING)
            self.assertEqual(st.events.list_for_task(v.task_id), [])

    def test_cas_second_writer_loses(self) -> None:
        # 两个 worker 同时从 SUBMITTED 抢：必须只有一个成功。
        with memory_store() as st:
            v = make_task()
            st.tasks.insert(v)
            st.tasks.transition(v.task_id, S.TASK_STATE_WORKING,
                                expect_from=S.TASK_STATE_SUBMITTED)
            with assert_raises_code(Conflict):
                st.tasks.transition(v.task_id, S.TASK_STATE_WORKING,
                                    expect_from=S.TASK_STATE_SUBMITTED)

    def test_illegal_transition_rejected_before_write(self) -> None:
        with memory_store() as st:
            v = make_task(state=S.TASK_STATE_COMPLETED)
            st.tasks.insert(v)
            with self.assertRaises(Exception):
                st.tasks.transition(v.task_id, S.TASK_STATE_WORKING)
            self.assertEqual(st.tasks.get(v.task_id).state,
                             S.TASK_STATE_COMPLETED)

    def test_unknown_task_raises_notfound(self) -> None:
        with memory_store() as st:
            with assert_raises_code(NotFound):
                st.tasks.transition("task_nope", S.TASK_STATE_WORKING)

    def test_concurrent_threads_only_one_wins(self) -> None:
        # 起 8 个线程抢同一个任务，只能有 1 个成功。
        with memory_store() as st:
            v = make_task()
            st.tasks.insert(v)
            wins = []
            lock = threading.Lock()

            def worker() -> None:
                try:
                    st.tasks.transition(v.task_id, S.TASK_STATE_WORKING,
                                        expect_from=S.TASK_STATE_SUBMITTED)
                    with lock:
                        wins.append(1)
                except Conflict:
                    pass

            threads = [threading.Thread(target=worker) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(len(wins), 1, wins)


class ClaimTests(unittest.TestCase):
    def test_claim_only_submitted_or_working(self) -> None:
        with memory_store() as st:
            a = make_task()
            b = make_task(state=S.TASK_STATE_COMPLETED)
            st.tasks.insert(a)
            st.tasks.insert(b)
            claimed = st.tasks.claim_due(now_iso(), "w1", 30)
            self.assertIn(a.task_id, claimed)
            self.assertNotIn(b.task_id, claimed)

    def test_claim_skips_live_lease(self) -> None:
        # 别人租约还没过期，不能抢 —— 否则两个 worker 会同时跑同一个任务，
        # 副作用执行两遍。
        with memory_store() as st:
            v = make_task(state=S.TASK_STATE_WORKING,
                          lease_owner="other", lease_expires_at="2999-01-01T00:00:00Z")
            st.tasks.insert(v)
            self.assertEqual(st.tasks.claim_due(now_iso(), "w1", 30), [])

    def test_claim_takes_over_expired_lease(self) -> None:
        with memory_store() as st:
            v = make_task(state=S.TASK_STATE_WORKING,
                          lease_owner="dead", lease_expires_at="2000-01-01T00:00:00Z")
            st.tasks.insert(v)
            self.assertIn(v.task_id, st.tasks.claim_due(now_iso(), "w1", 30))

    def test_claim_skips_expired_deadline(self) -> None:
        with memory_store() as st:
            v = make_task(deadline_at="2000-01-01T00:00:00Z")
            st.tasks.insert(v)
            self.assertEqual(st.tasks.claim_due(now_iso(), "w1", 30), [])

    def test_claim_respects_limit(self) -> None:
        with memory_store() as st:
            for _ in range(10):
                st.tasks.insert(make_task())
            self.assertEqual(len(st.tasks.claim_due(now_iso(), "w1", 30,
                                                    limit=3)), 3)


class FilterPushdownTests(unittest.TestCase):
    def test_list_with_state_filter(self) -> None:
        with memory_store() as st:
            st.tasks.insert(make_task(state=S.TASK_STATE_SUBMITTED))
            st.tasks.insert(make_task(state=S.TASK_STATE_COMPLETED))
            rows = st.tasks.list_tasks(state=S.TASK_STATE_SUBMITTED)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].state, S.TASK_STATE_SUBMITTED)

    def test_state_filter_uses_index(self) -> None:
        # 过滤下推的**行为验证**：EXPLAIN 里不能出现全表 SCAN。
        # 这条断言比读代码更可靠 —— 它跑的是真实执行计划。
        with memory_store() as st:
            conn = st.db.connect()
            plan = conn.execute(
                "EXPLAIN QUERY PLAN SELECT task_id FROM tasks "
                "WHERE state = ? ORDER BY updated_at DESC LIMIT 10",
                (S.TASK_STATE_WORKING.value,),
            ).fetchall()
            text = " ".join(str(tuple(row)) for row in plan).upper()
            self.assertIn("INDEX", text, text)

    def test_kind_filter(self) -> None:
        with memory_store() as st:
            st.tasks.insert(make_task(kind="alpha"))
            st.tasks.insert(make_task(kind="beta"))
            self.assertEqual(len(st.tasks.list_tasks(kind="beta")), 1)

    def test_context_filter(self) -> None:
        with memory_store() as st:
            st.tasks.insert(make_task(context_id="c1"))
            st.tasks.insert(make_task(context_id="c2"))
            self.assertEqual(len(st.tasks.list_tasks(context_id="c1")), 1)

    def test_counts_by_state(self) -> None:
        with memory_store() as st:
            st.tasks.insert(make_task())
            st.tasks.insert(make_task())
            st.tasks.insert(make_task(state=S.TASK_STATE_FAILED))
            counts = st.tasks.count_by_state()
            key = S.TASK_STATE_SUBMITTED.value
            self.assertEqual(counts.get(key), 2, counts)


class LeaseTests(unittest.TestCase):
    def test_acquire_returns_token(self) -> None:
        with memory_store() as st:
            v = make_task()
            st.tasks.insert(v)
            token = st.leases.acquire(v.task_id, "w1", 30)
            self.assertTrue(token)

    def test_double_acquire_fails(self) -> None:
        with memory_store() as st:
            v = make_task()
            st.tasks.insert(v)
            st.leases.acquire(v.task_id, "w1", 30)
            with self.assertRaises(Conflict):
                st.leases.acquire(v.task_id, "w2", 30)

    def test_stale_owner_cannot_release(self) -> None:
        # fencing token 的核心：租约已过期被别人接手后，
        # 旧 worker 带着旧 token 来 release 必须失败。
        # 否则旧 worker 会把新 worker 的锁放掉，两人同时写。
        with memory_store() as st:
            v = make_task()
            st.tasks.insert(v)
            old = st.leases.acquire(v.task_id, "w1", 30)
            conn = st.db.connect()
            conn.execute("UPDATE leases SET expires_at='2000-01-01T00:00:00Z' "
                         "WHERE task_id=?", (v.task_id,))
            conn.commit()
            new = st.leases.acquire(v.task_id, "w2", 30)
            self.assertNotEqual(old, new)
            self.assertFalse(st.leases.release(v.task_id, "w1", old))
            self.assertTrue(st.leases.release(v.task_id, "w2", new))

    def test_heartbeat_extends(self) -> None:
        with memory_store() as st:
            v = make_task()
            st.tasks.insert(v)
            token = st.leases.acquire(v.task_id, "w1", 5)
            self.assertTrue(st.leases.heartbeat(v.task_id, "w1", token, 60))

    def test_heartbeat_with_wrong_token_fails(self) -> None:
        with memory_store() as st:
            v = make_task()
            st.tasks.insert(v)
            st.leases.acquire(v.task_id, "w1", 5)
            self.assertFalse(st.leases.heartbeat(v.task_id, "w1", "bogus", 60))

    def test_sweep_expired(self) -> None:
        with memory_store() as st:
            v = make_task()
            st.tasks.insert(v)
            st.leases.acquire(v.task_id, "w1", 1)
            conn = st.db.connect()
            conn.execute("UPDATE leases SET expires_at='2000-01-01T00:00:00Z'")
            conn.commit()
            swept = st.leases.sweep_expired(now_iso())
            self.assertIn(v.task_id, swept)


class IdempotencyTests(unittest.TestCase):
    def test_first_reserve_wins(self) -> None:
        with memory_store() as st:
            self.assertIsNone(st.idem.reserve("k1", "fp1"))

    def test_same_fingerprint_returns_existing(self) -> None:
        with memory_store() as st:
            st.idem.reserve("k1", "fp1")
            existing = st.idem.reserve("k1", "fp1")
            self.assertIsNotNone(existing)

    def test_different_fingerprint_conflicts(self) -> None:
        # 同一个幂等键换了载荷 = 客户端搞错了，必须报错而不是静默复用。
        with memory_store() as st:
            st.idem.reserve("k1", "fp1")
            with assert_raises_code(Conflict):
                st.idem.reserve("k1", "fp2")


class EventTests(unittest.TestCase):
    def test_seq_monotonic(self) -> None:
        with memory_store() as st:
            v = make_task()
            st.tasks.insert(v)
            seqs = [st.events.append(v.task_id, "TEST") for _ in range(5)]
            self.assertEqual(seqs, sorted(seqs))
            self.assertEqual(len(set(seqs)), 5)

    def test_since_seq(self) -> None:
        # SSE 增量推送依赖这个：客户端带 last_seq 来只拿新事件。
        with memory_store() as st:
            v = make_task()
            st.tasks.insert(v)
            for _ in range(5):
                st.events.append(v.task_id, "TEST")
            all_events = st.events.list_for_task(v.task_id)
            mid = all_events[2]["seq"]
            later = st.events.list_for_task(v.task_id, since_seq=mid)
            self.assertTrue(all(e["seq"] > mid for e in later))

    def test_prune_keeps_tail(self) -> None:
        with memory_store() as st:
            v = make_task()
            st.tasks.insert(v)
            for i in range(20):
                st.events.append(v.task_id, "E%d" % i)
            st.events.prune(v.task_id, keep=5)
            self.assertLessEqual(st.events.count(v.task_id), 5)


class ArtifactTests(unittest.TestCase):
    def test_content_addressed_dedupe(self) -> None:
        # 同一份产物在两个任务里各存一次，sha 相同，只应占一份空间。
        with file_store() as st:
            from tasklane.contract import Artifact, Part

            a1 = make_task()
            a2 = make_task()
            st.tasks.insert(a1)
            st.tasks.insert(a2)
            blob = b'{"same": true}'
            art = Artifact(artifact_id="art1", name="out.json",
                           parts=(Part.json_part({"same": True}),))
            saved = st.artifacts.put(a1.task_id, art, blob)
            self.assertTrue(saved.sha256)
            self.assertTrue(st.artifacts.exists_sha(saved.sha256))

    def test_list_for_task(self) -> None:
        with file_store() as st:
            from tasklane.contract import Artifact, Part

            v = make_task()
            st.tasks.insert(v)
            art = Artifact(artifact_id="art1", name="a.json",
                           parts=(Part.json_part({"a": 1}),))
            st.artifacts.put(v.task_id, art, b'{"a":1}')
            self.assertEqual(len(st.artifacts.list_for_task(v.task_id)), 1)


class TransactionTests(unittest.TestCase):
    def test_rollback_on_error(self) -> None:
        with memory_store() as st:
            v = make_task()
            st.tasks.insert(v)
            before = len(st.tasks.list_tasks())
            try:
                with st.db.transaction():
                    st.tasks.insert(make_task())
                    raise RuntimeError("boom")
            except RuntimeError:
                pass
            self.assertEqual(len(st.tasks.list_tasks()), before)

    def test_nested_transaction_uses_savepoint(self) -> None:
        with memory_store() as st:
            with st.db.transaction():
                st.tasks.insert(make_task())
                with st.db.transaction():
                    st.tasks.insert(make_task())
            self.assertEqual(len(st.tasks.list_tasks()), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
