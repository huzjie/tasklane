# -*- coding: utf-8 -*-
"""副作用重放与信封密封测试。

这两个子系统是「确定性重放」的两根支柱：
  · ReplayGuard 保证已完成的副作用不被重跑
  · requestState 密封保证客户端不能伪造恢复现场

它们的共同特点是**失效时静默**：ReplayGuard 失效只会让副作用多跑一次，
不会报错；requestState 没密封也只是「能跑」，只是不安全。所以必须靠
显式测试钉住，否则这类 bug 只会在生产里以「同一笔订单被扣两次」的形式出现。
"""

from __future__ import annotations

import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from tasklane.contract import SpecError  # noqa: E402
from tasklane.contract.envelope import (  # noqa: E402
    open_request_state,
    seal_request_state,
)
from tasklane.runtime.effects import (  # noqa: E402
    EffectJournal,
    ReplayGuard,
    side_effect_key,
)
from tasklane.store import open_store  # noqa: E402
from tests.helpers import assert_raises_code, make_task  # noqa: E402

KEY = "test-seal-key-0123456789abcdef"


class _JournalCtx:
    """临时库 + 一个已入库的任务，返回 (journal, task_id)。

    要点：**同一个 with 内只有一个库实例**。早期版本每次进入都新建
    一个 :memory: 库，于是「同一 with 里的两次操作打在不同的库上」——
    测试看起来在验证跨实例恢复，实际是在空库上查东西，两个用例假失败。
    这种夹具 bug 比被测代码的 bug 更难发现，因为它在测试内部。
    """

    def __enter__(self):
        db, tasks, events, leases, arts, idem = open_store(":memory:")
        v = make_task()
        tasks.insert(v)
        self._db = db
        self._events = events
        self.tid = v.task_id
        return EffectJournal(events), self.tid

    def __exit__(self, *exc):
        try:
            self._db.close()
        except Exception:
            pass
        return False

    def reopen(self):
        """新的 journal 实例，打**同一个库** —— 这才是「进程重启」的正确模拟。"""
        return EffectJournal(self._events)


def _journal():
    return _JournalCtx()


# ---------------------------------------------------------------------------
# requestState 密封
# ---------------------------------------------------------------------------

class SealRoundTripTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        payload = {"taskId": "task_1", "stage": "need_city"}
        token = seal_request_state(payload, KEY)
        self.assertIsInstance(token, str)
        back = open_request_state(token, KEY, ttl_seconds=60)
        self.assertEqual(back["taskId"], "task_1")
        self.assertEqual(back["stage"], "need_city")

    def test_tampered_body_rejected(self) -> None:
        """改内容必须报错。

        这是整条链上最重要的一条：requestState 由客户端保管，
        不验签就等于让客户端自己决定「我在等什么」。
        把 {"stage":"need_city"} 改成 {"stage":"skip_approval"}，
        审批就被跳过了。
        """
        token = seal_request_state({"stage": "need_city"}, KEY)
        body, ts, sig = token.split(".")
        flipped = body[:-1] + ("A" if body[-1] != "A" else "B")
        with assert_raises_code(SpecError, "REQUEST_STATE"):
            open_request_state(flipped + "." + ts + "." + sig, KEY, ttl_seconds=60)

    def test_tampered_timestamp_rejected(self) -> None:
        """改时间戳必须报错 —— 否则可以绕过 TTL 让令牌永不过期。"""
        token = seal_request_state({"a": 1}, KEY)
        body, ts, sig = token.split(".")
        flipped = ts[:-1] + ("A" if ts[-1] != "A" else "B")
        with assert_raises_code(SpecError, "REQUEST_STATE"):
            open_request_state(body + "." + flipped + "." + sig, KEY, ttl_seconds=60)

    def test_wrong_key_rejected(self) -> None:
        token = seal_request_state({"a": 1}, KEY)
        with assert_raises_code(SpecError, "REQUEST_STATE"):
            open_request_state(token, "another-key-completely-different", 60)

    def test_negative_ttl_is_rejected(self) -> None:
        """负 TTL 必须报错，不能当作「不校验」。

        这是踩过的坑：早期实现写的是
        `if ttl_seconds and ttl_seconds > 0 and age > ttl:`，
        传 -1 会走进「跳过校验」分支 —— 一个本该更严格的参数
        反而把保护关掉了。安全相关的参数，非法值一律报错。
        """
        token = seal_request_state({"a": 1}, KEY)
        with assert_raises_code(SpecError, "REQUEST_STATE"):
            open_request_state(token, KEY, ttl_seconds=-1)

    def test_zero_ttl_means_same_second_only(self) -> None:
        """TTL=0 的语义是「只接受同一秒内签发的」。

        边界要说清：age 是整数秒，签发与校验在同一秒内 age == 0，
        此时 `age > 0` 不成立，所以放行。这不是漏洞 —— 同一秒内的
        往返本来就不存在「陈旧现场」的问题；跨秒即拒，语义仍然严格。

        这条测试存在的意义是**把边界钉死**：以后有人把条件改成
        `age >= ttl`，会立刻红。
        """
        token = seal_request_state({"a": 1}, KEY)
        back = open_request_state(token, KEY, ttl_seconds=0)
        self.assertEqual(back["a"], 1)

    def test_default_ttl_is_generous_enough_for_humans(self) -> None:
        """默认 TTL 必须够人隔一天再回答。

        第一版是 900 秒（15 分钟），理由是「限制重放窗口」。
        但它保护的对象是「等人回答一个问题的现场」，而人会在会上、
        在通勤、在睡觉。实测最常见的失败就是第二天点开消息、令牌已过期，
        任务永久卡在 input_required。重放防护靠 HMAC，不靠 TTL。
        """
        from tasklane.contract.envelope import REQUEST_STATE_TTL

        self.assertGreaterEqual(REQUEST_STATE_TTL, 3600,
                                "TTL 小于 1 小时会让人来不及回答")

    def test_malformed_tokens_rejected(self) -> None:
        for bad in ("", "abc", "a.b", "a.b.c.d"):
            with assert_raises_code(SpecError, "REQUEST_STATE"):
                open_request_state(bad, KEY, ttl_seconds=60)

    def test_chinese_content_stable(self) -> None:
        """中文原样往返。

        签名时若用了 ensure_ascii=True，中文被转成 \\uXXXX，
        同一 payload 的两个签名不同 —— 缓存与重放全部失效。
        """
        payload = {"message": "请填写收货地址", "城市": "杭州"}
        token = seal_request_state(payload, KEY)
        back = open_request_state(token, KEY, ttl_seconds=60)
        self.assertEqual(back["message"], "请填写收货地址")
        self.assertEqual(back["城市"], "杭州")

    def test_deterministic_body(self) -> None:
        a = seal_request_state({"x": 1}, KEY).split(".")[0]
        b = seal_request_state({"x": 1}, KEY).split(".")[0]
        self.assertEqual(a, b)


# ---------------------------------------------------------------------------
# ReplayGuard
# ---------------------------------------------------------------------------

class ReplayGuardTests(unittest.TestCase):
    def test_first_time_not_done(self) -> None:
        with _journal() as (j, tid):
            self.assertFalse(ReplayGuard(j, tid).done("charge"))

    def test_after_record_is_done(self) -> None:
        with _journal() as (j, tid):
            guard = ReplayGuard(j, tid)
            guard.record("charge", "receipt-1")
            self.assertTrue(guard.done("charge"))
            self.assertEqual(guard.get("charge"), "receipt-1")

    def test_value_must_survive(self) -> None:
        """必须存值，不能只存"做过了"。

        重放时 handler 还要用这个值（比如 receipt 要写进产物），
        只记标记不记结果是没用的。
        """
        with _journal() as (j, tid):
            guard = ReplayGuard(j, tid)
            guard.record("pay", {"id": "r-9", "amount": 100})
            self.assertEqual(guard.get("pay")["amount"], 100)

    def test_survives_new_instance(self) -> None:
        """换一个 guard 实例（模拟进程重启）仍能读到记录。

        这是「服务端无内存状态」的核心：记录在库里，不在对象里。
        """
        ctx = _JournalCtx()
        with ctx as (j, tid):
            ReplayGuard(j, tid).record("charge", "receipt-x")
            fresh = ReplayGuard(ctx.reopen(), tid)
            self.assertTrue(fresh.done("charge"))
            self.assertEqual(fresh.get("charge"), "receipt-x")


# ---------------------------------------------------------------------------
# side_effect_key
# ---------------------------------------------------------------------------

class SideEffectKeyTests(unittest.TestCase):
    def test_same_args_same_key(self) -> None:
        self.assertEqual(side_effect_key("charge", "order-1", 100),
                         side_effect_key("charge", "order-1", 100))

    def test_different_args_different_key(self) -> None:
        self.assertNotEqual(side_effect_key("charge", "order-1"),
                            side_effect_key("charge", "order-2"))

    def test_dict_order_independent(self) -> None:
        """字典顺序不同必须是同一个 key。

        否则 ctx.effect("charge", {"a":1,"b":2}) 与 {"b":2,"a":1}
        会算出两个 key，缓存永不命中。
        """
        self.assertEqual(side_effect_key("x", {"a": 1, "b": 2}),
                         side_effect_key("x", {"b": 2, "a": 1}))

    def test_chinese_arg(self) -> None:
        self.assertEqual(side_effect_key("x", "杭州"),
                         side_effect_key("x", "杭州"))
        self.assertNotEqual(side_effect_key("x", "杭州"),
                            side_effect_key("x", "上海"))


# ---------------------------------------------------------------------------
# uncertain（崩在 critical effect 中间）
# ---------------------------------------------------------------------------

class UncertainEffectTests(unittest.TestCase):
    def test_begin_without_done_is_uncertain(self) -> None:
        """begin 有、done 无 = 崩在中间。

        这时必须能识别出来，从而拒绝重跑。识别不出来，
        重放时就会把扣款做第二遍。
        """
        with _journal() as (j, tid):
            guard = ReplayGuard(j, tid)
            guard.begin("charge", critical=True)
            self.assertFalse(guard.done("charge"))
            self.assertTrue(guard.is_uncertain("charge"))

    def test_begin_then_record_is_not_uncertain(self) -> None:
        with _journal() as (j, tid):
            guard = ReplayGuard(j, tid)
            guard.begin("charge", critical=True)
            guard.record("charge", "r1", critical=True)
            self.assertTrue(guard.done("charge"))
            self.assertFalse(guard.is_uncertain("charge"))

    def test_uncertain_survives_new_instance(self) -> None:
        """跨进程也能识别不确定状态 —— 这是它有用的前提。

        如果只在内存里记 begin，进程一崩就什么都没了，
        「宁可失败也不重复」这条规则根本没法执行。
        """
        ctx = _JournalCtx()
        with ctx as (j, tid):
            ReplayGuard(j, tid).begin("charge", critical=True)
            # reopen() = 新的 journal 对象 + 同一个库，正确的「进程重启」模拟
            fresh = ReplayGuard(ctx.reopen(), tid)
            self.assertTrue(fresh.is_uncertain("charge"))

    def test_non_critical_never_uncertain_after_record(self) -> None:
        with _journal() as (j, tid):
            guard = ReplayGuard(j, tid)
            guard.record("metric", 1, critical=False)
            self.assertFalse(guard.is_uncertain("metric"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
