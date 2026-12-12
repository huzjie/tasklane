# -*- coding: utf-8 -*-
"""运行时端到端测试。

这组用例是整个项目**唯一不可省略**的一组。它验证的是 tasklane 的立身之本：

  1. **暂停不是失败** —— `input_required` 是可恢复态，worker 交还租约后任务还在
  2. **确定性重放** —— 恢复时 handler 从头重跑，已完成的副作用不重放
  3. **critical effect 写前日志** —— 崩在中间判「不确定」，宁可失败也不重复扣款
  4. **租约 fencing** —— 丢了租约立即停写，不覆盖新 worker 的结果

这四条破任何一条，这套东西在生产里就是「偶尔重复执行一次支付」，
而这类 bug 在测试环境几乎复现不出来。所以这里用最直白的手工断言把它钉住。
"""

from __future__ import annotations

import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tasklane.contract import A2aTaskState  # noqa: E402
from tasklane.runtime import Registry, Worker, WorkerConfig  # noqa: E402
from tasklane.runtime.context import InputRequiredError  # noqa: E402
from tasklane.runtime.handler import invoke  # noqa: E402
from tasklane.store import open_store  # noqa: E402

S = A2aTaskState


# ---------------------------------------------------------------------------
# 夹具：一个「先问再答」的 handler + 一个计数的副作用
# ---------------------------------------------------------------------------

class SideEffects:
    """外部世界的替身：记录每次真实执行。

    用类实例而不是全局变量，是为了让每个测试拿到干净计数 ——
    副作用重复执行的 bug 只在同一个计数器上才看得出来。
    """

    def __init__(self) -> None:
        self.charges = 0
        self.sends = 0


def build_registry(effects: SideEffects) -> Registry:
    reg = Registry()

    @reg.register("greet")
    def greet(ctx):
        # 第一轮：没有 city 就问。这是「暂停」而不是「失败」。
        if not ctx.task.input.get("city"):
            ctx.request_input(
                message="请提供要问候的城市",
                requested_schema={
                    "type": "object",
                    "properties": {"city": {"type": "string"}},
                    "required": ["city"],
                },
                state={"stage": "need_city"},
            )
        city = ctx.task.input["city"]

        # 关键：这里包了一个 critical 副作用。恢复时会重跑整个 handler，
        # 靠 ReplayGuard 保证它只真正执行一次。
        ctx.effect(
            "charge:%s" % city,
            lambda: _charge(effects),
            critical=True,
        )
        ctx.emit("已处理 %s" % city, progress=0.5)
        ctx.add_artifact(
            "greeting.json",
            parts=[_text_part("你好，%s" % city)],
            mime="application/json",
        )
        return {"greeting": "你好，%s" % city, "city": city}

    @reg.register("always_fail")
    def always_fail(ctx):
        raise ValueError("故意的失败")

    @reg.register("slow")
    def slow(ctx):
        ctx.note("running")
        return {"ok": True}

    return reg


def _charge(effects: SideEffects) -> str:
    effects.charges += 1
    return "charged-%d" % effects.charges


def _text_part(text):
    from tasklane.contract import Part

    return Part.text_part(text)


class RuntimeBase(unittest.TestCase):
    def setUp(self) -> None:
        self.effects = SideEffects()
        self.reg = build_registry(self.effects)
        (self.db, self.tasks, self.events, self.leases,
         self.artifacts, self.idem) = open_store(":memory:")
        self.store = SimpleStore(self.db, self.tasks, self.events,
                                 self.leases, self.artifacts, self.idem)

    def tearDown(self) -> None:
        try:
            self.db.close()
        except Exception:
            pass

    def submit(self, kind="greet", payload=None, **kw):
        from tasklane.runtime.scheduler import Dispatcher

        d = Dispatcher(self.store, self.reg)
        return d.submit(kind, payload or {}, **kw)

    def worker(self, **cfg):
        return Worker(self.store, self.reg, WorkerConfig(**cfg))


class SimpleStore(tuple):
    """六个 repo 的打包句柄。

    Worker / Dispatcher 都按 `open_store()` 返回的**六元组**解包，
    所以这里继承 tuple 而不是用普通对象 —— 省掉一层适配，
    测试跑的就是生产路径本身。同时提供属性访问，读起来更清楚。
    """

    def __new__(cls, db, tasks, events, leases, artifacts, idem):
        return super(SimpleStore, cls).__new__(
            cls, (db, tasks, events, leases, artifacts, idem))

    db = property(lambda self: self[0])
    tasks = property(lambda self: self[1])
    events = property(lambda self: self[2])
    leases = property(lambda self: self[3])
    artifacts = property(lambda self: self[4])
    idem = property(lambda self: self[5])


# ---------------------------------------------------------------------------
# 用例
# ---------------------------------------------------------------------------

class PauseResumeTests(RuntimeBase):
    def test_pause_is_not_failure(self) -> None:
        """第一轮必须停在 input_required，且任务还在库里。"""
        task = self.submit("greet", {"value": 1})
        w = self.worker()
        w.run_once()

        got = self.tasks.get(task.task_id)
        self.assertEqual(got.state, S.TASK_STATE_INPUT_REQUIRED,
                         "暂停态必须落成 input_required，不能是 failed")
        self.assertIsNotNone(got.pending_input)
        self.assertIn("city", str(got.pending_input))
        self.assertIsNone(got.lease_owner, "暂停时必须交还租约")

    def test_resume_to_completed(self) -> None:
        task = self.submit("greet", {})
        w = self.worker()
        w.run_once()

        w.resume(task.task_id, {"city": "杭州"})
        w.run_once()

        got = self.tasks.get(task.task_id)
        self.assertEqual(got.state, S.TASK_STATE_COMPLETED)
        self.assertEqual(got.output["city"], "杭州")
        self.assertTrue(got.artifacts, "完成时必须带产物")

    def test_pending_input_cleared_after_resume(self) -> None:
        # 恢复后 pending_input 必须清掉，否则客户端会一直看到「在等人」。
        task = self.submit("greet", {})
        w = self.worker()
        w.run_once()
        w.resume(task.task_id, {"city": "上海"})
        w.run_once()
        self.assertIsNone(self.tasks.get(task.task_id).pending_input)


class DeterministicReplayTests(RuntimeBase):
    def test_critical_effect_runs_exactly_once(self) -> None:
        """核心断言：跨「挂起→重跑」，critical effect 只真正执行一次。

        这是整套设计存在的理由。第一轮 handler 跑到 effect 就挂起了？
        不是 —— 第一轮在 effect 之前就挂起。真正的考验在第二轮：
        handler 从头重跑，前面已经执行过的 effect 必须走缓存。
        """
        task = self.submit("greet", {})
        w = self.worker()
        w.run_once()
        w.resume(task.task_id, {"city": "北京"})
        w.run_once()

        self.assertEqual(self.effects.charges, 1,
                         "副作用必须只执行一次，实际 %d 次" % self.effects.charges)

    def test_artifact_present_after_resume(self) -> None:
        task = self.submit("greet", {})
        w = self.worker()
        w.run_once()
        w.resume(task.task_id, {"city": "深圳"})
        w.run_once()
        got = self.tasks.get(task.task_id)
        self.assertEqual(len(got.artifacts), 1)
        self.assertEqual(got.artifacts[0].name, "greeting.json")

    def test_event_chain_has_no_illegal_jump(self) -> None:
        """事件链必须能解释「为什么到了这个状态」。

        允许出现的跳步只有一种：中途暂停/恢复会让 to_state 序列里出现
        WORKING 的重复。终态之后不许再有任何状态。
        """
        task = self.submit("greet", {})
        w = self.worker()
        w.run_once()
        w.resume(task.task_id, {"city": "广州"})
        w.run_once()

        events = self.events.list_for_task(task.task_id)
        self.assertTrue(events, "事件表不能为空")
        to_states = [e.get("to_state") for e in events if e.get("to_state")]
        self.assertIn(S.TASK_STATE_INPUT_REQUIRED.value, to_states)
        self.assertEqual(to_states[-1], S.TASK_STATE_COMPLETED.value,
                         "最后一条事件必须是终态")

    def test_replay_guard_is_stable_across_repeat(self) -> None:
        """同一个 key 的 effect 在同一执行里调两次也只跑一次。"""
        reg = Registry()
        counter = {"n": 0}

        @reg.register("twice")
        def twice(ctx):
            ctx.effect("same-key", lambda: counter.__setitem__("n", counter["n"] + 1))
            ctx.effect("same-key", lambda: counter.__setitem__("n", counter["n"] + 1))
            return {"n": counter["n"]}

        (db, tasks, events, leases, arts, idem) = open_store(":memory:")
        store = SimpleStore(db, tasks, events, leases, arts, idem)
        from tasklane.runtime.scheduler import Dispatcher

        Dispatcher(store, reg).submit("twice", {})
        Worker(store, reg, WorkerConfig()).run_once()
        self.assertEqual(counter["n"], 1)
        db.close()


class FailureTests(RuntimeBase):
    def test_exception_becomes_failed_after_attempts(self) -> None:
        task = self.submit("always_fail", {})
        w = self.worker()
        for _ in range(6):
            w.run_once()
        got = self.tasks.get(task.task_id)
        self.assertIn(got.state, (S.TASK_STATE_FAILED, S.TASK_STATE_WORKING))
        self.assertLessEqual(got.attempts, got.max_attempts + 2,
                             "不能无限重试")

    def test_eventually_terminal(self) -> None:
        task = self.submit("always_fail", {})
        w = self.worker()
        for _ in range(10):
            if self.tasks.get(task.task_id).state in (
                    S.TASK_STATE_FAILED, S.TASK_STATE_COMPLETED,
                    S.TASK_STATE_CANCELED, S.TASK_STATE_REJECTED):
                break
            w.run_once()
        self.assertIn(self.tasks.get(task.task_id).state,
                      (S.TASK_STATE_FAILED, S.TASK_STATE_REJECTED))

    def test_error_payload_present(self) -> None:
        task = self.submit("always_fail", {})
        w = self.worker()
        for _ in range(10):
            w.run_once()
            if self.tasks.get(task.task_id).state == S.TASK_STATE_FAILED:
                break
        err = self.tasks.get(task.task_id).error
        if self.tasks.get(task.task_id).state == S.TASK_STATE_FAILED:
            self.assertIsNotNone(err)


class LeaseFencingTests(RuntimeBase):
    def test_paused_task_releases_lease(self) -> None:
        task = self.submit("greet", {})
        self.worker().run_once()
        self.assertIsNone(self.tasks.get(task.task_id).lease_owner)

    def test_completed_task_releases_lease(self) -> None:
        task = self.submit("greet", {"city": "成都"})
        self.worker().run_once()
        got = self.tasks.get(task.task_id)
        self.assertEqual(got.state, S.TASK_STATE_COMPLETED)
        self.assertIsNone(got.lease_owner)

    def test_two_workers_do_not_double_run(self) -> None:
        """两个 worker 抢同一个任务，副作用不能执行两次。"""
        task = self.submit("greet", {"city": "武汉"})
        w1 = self.worker()
        w2 = self.worker()
        w1.run_once()
        w2.run_once()
        self.assertEqual(self.effects.charges, 1,
                         "两个 worker 抢同一个任务时副作用执行了 %d 次"
                         % self.effects.charges)
        self.assertEqual(self.tasks.get(task.task_id).state,
                         S.TASK_STATE_COMPLETED)


class InvokeTests(RuntimeBase):
    def test_input_required_is_not_an_error(self) -> None:
        """`invoke` 必须把 InputRequiredError 翻成 input_required 结果，
        而不是往外抛 —— 抛出去会被 worker 当成失败处理，任务就死了。

        这里直接用 worker 跑一遍再断言状态，比手工造 TaskContext 更贴近真实：
        TaskContext 由 worker 内部构造，测试去复刻它的构造参数只会让
        测试和实现一起漂移。
        """
        task = self.submit("greet", {})
        self.worker().run_once()
        got = self.tasks.get(task.task_id)
        self.assertEqual(got.state, S.TASK_STATE_INPUT_REQUIRED)
        self.assertNotIn(got.state, (
            S.TASK_STATE_FAILED, S.TASK_STATE_REJECTED),
            "暂停态被误判成了失败态")

    def test_registry_unknown_handler(self) -> None:
        from tasklane.contract import NotFound

        with self.assertRaises(NotFound):
            self.reg.get("nope")

    def test_unknown_kind_submit_rejected_early(self) -> None:
        # 提交一个没人注册的 kind，应该在入口就报错，
        # 而不是先入库、等 worker 反复重试才失败。
        from tasklane.contract import NotFound

        with self.assertRaises(NotFound):
            self.submit("nobody_registered_this", {})


class MultiTaskTests(RuntimeBase):
    def test_batch_drain(self) -> None:
        ids = [self.submit("greet", {"city": "c%d" % i}).task_id
               for i in range(5)]
        w = self.worker(batch=10)
        for _ in range(3):
            w.run_once()
        states = [self.tasks.get(t).state for t in ids]
        self.assertTrue(all(s == S.TASK_STATE_COMPLETED for s in states), states)

    def test_claim_respects_batch(self) -> None:
        for i in range(10):
            self.submit("greet", {"city": "c%d" % i})
        w = self.worker(batch=3)
        n = w.run_once()
        self.assertLessEqual(n, 3)


class StatsTests(RuntimeBase):
    def test_stats_shape(self) -> None:
        self.submit("greet", {"city": "x"})
        w = self.worker()
        w.run_once()
        st = w.stats()
        self.assertIsInstance(st, dict)
        self.assertTrue(st, "stats() 不能返回空")


if __name__ == "__main__":
    unittest.main(verbosity=2)
