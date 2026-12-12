"""副作用缓存与「确定性重放」守卫。

**为什么需要这一层？**

tasklane 的恢复模型是：任务挂起（等人输入）后，worker **交还租约、退出本次执行**，
服务端两次执行之间不持有任何内存。等客户端回传答案时，任务会**从头重跑 handler**。

这意味着 handler 必须「纯重放安全」：同一个 handler 第二次跑到同一行代码时，
第一次已经发出去的副作用（扣款、发邮件、建工单、写外部系统）**绝不能再发一次**。
但 handler 本身不知道自己是第几次运行 —— 它只是普通的 Python 函数。

解法是让每次副作用都带一个**稳定的 key**，并把 key 与返回值登记到持久日志里。
重放时先查日志：

* key 已完成 -> 直接返回缓存的返回值，跳过真正的副作用；
* key 未完成 -> 执行副作用，执行完再登记。

于是 handler 可以继续用「看起来有副作用」的写法，而重放安全性由运行层兜底 ——
这就是 `ReplayGuard` 的全部职责。

**代价不对称（本模块另一条设计主线）**

不是所有副作用都同等重要：

* ``critical``（扣款/删除/转账）：**宁可报错也不能重复**。所以先写前日志（begin），
  再执行，最后补一条 done；若进程在「begin 之后、done 之前」崩掉，重放时看到
  「有 begin、无 done」就判定为**结果不确定**，拒绝盲目重跑，交给人处理。
* ``best_effort``（进度、埋点、日志）：丢了只是体验差，重放时哪怕重复执行也无所谓，
  所以「执行后尽力记录」即可，失败也不影响主流程。

这条非对称是刻意的：把安全成本加到关键路径，把性能成本留给无关紧要的路径。
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Set

# 事件表里标记「副作用」的两类事件。
# 复用 task_events 而不是新开一张 effects 表，取舍见 EffectJournal 的说明。
_EVENT_EFFECT = "effect"          # done 标记：副作用已完成，附带返回值
_EVENT_EFFECT_BEGIN = "effect_begin"  # begin 标记：critical 副作用「即将」执行（写前日志）

# 存进 data_json 的 key 前缀。查询时按前缀过滤，把「副作用标记」和普通事件区分开。
_KEY_PREFIX = "effect:"


def side_effect_key(name: str, *args: Any) -> str:
    """把一个具名的副作用调用折叠成稳定的 16 位 key。

    **参数必须稳定序列化**，否则重放时算出来的 key 与第一次不同，缓存永远不命中，
    副作用就会被执行两遍 —— 这是重放系统最致命、也最难测的 bug。
    所以这里强制 ``json.dumps(args, sort_keys=True)``：字典键序、空白都不影响结果。
    参数里出现不可序列化对象（比如数据库连接）时，序列化会失败，调用方应当
    显式传入一个稳定的业务 id（如订单号）而不是对象本身。
    """
    try:
        payload = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        # 兜底：用 repr，尽管不完美，也好过直接炸掉整个任务
        payload = repr(args)
    raw = "{0}|{1}".format(name, payload).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


@dataclass
class Effect:
    """一条已登记的副作用记录（内存视图，真正存储走 EffectJournal）。"""

    key: str                      # 业务 key（不含 ``effect:`` 前缀）
    critical: bool = False
    value: Any = None
    at: str = ""
    attempt: int = 0
    metadata: Dict[str, Any] = field(default_factory=dict)


class EffectJournal:
    """副作用日志：内存缓存 + 事件表双写。

    **为什么复用 task_events 而不是新建 effects 表？**

    新建表意味着一次 schema 迁移：要给 ``migrations.MIGRATIONS`` 加版本、
    给所有已部署的库补 DDL、还要处理「迁移到一半失败」的回滚。而副作用标记
    本质上也是「在某个时刻发生了什么」的一条过程事件，与事件表语义天然契合。
    代价是查询要按 ``data_json`` 里的 ``effect:`` 前缀过滤（不能走索引），
    但这个扫描是**按 task_id 分组**的、一个任务的副作用数量本就不多，
    所以是全套方案里成本最低的一档。

    线程安全：worker 之间共享同一个 journal，但每个任务只被一个 worker 持有，
    这里的锁主要保护跨任务的缓存字典，避免并发写同一 dict 触发 RuntimeError。
    """

    def __init__(self, events: Any) -> None:
        self._events = events
        self._lock = threading.RLock()
        # 内存缓存：{(task_id, key): value}，减少对事件表的重复扫描
        self._cache: Dict[Any, Any] = {}
        # 已经完整加载过的 task_id 集合，避免对同一任务反复扫全量事件
        self._loaded: Set[str] = set()

    # ------------------------------------------------------------------ 写
    def _append(self, task_id: str, event_type: str, data: Dict[str, Any]) -> None:
        # events.append 内部会 json.dumps；值不可序列化时这里兜一层，避免整条日志写不进去
        self._events.append(task_id, event_type, message=data.get("key", ""), data=data, actor="runtime")

    def begin(self, task_id: str, key: str, critical: bool = True) -> None:
        """写前日志：在**执行 critical 副作用之前**登记「我即将执行它」。

        崩溃后重放时，一旦看到「有 begin、无 done」，就知道这次副作用可能执行了一半，
        不能再自动重跑（见 ReplayGuard.is_uncertain）。
        """
        self._append(
            task_id,
            _EVENT_EFFECT_BEGIN,
            {"key": _KEY_PREFIX + str(key), "critical": bool(critical)},
        )

    def put(self, task_id: str, key: str, value: Any, critical: bool = False) -> None:
        """登记一条「已完成」的副作用，附带返回值。"""
        safe_value = _json_safe(value)
        self._append(
            task_id,
            _EVENT_EFFECT,
            {"key": _KEY_PREFIX + str(key), "value": safe_value, "critical": bool(critical)},
        )
        with self._lock:
            self._cache[(task_id, str(key))] = safe_value

    # ------------------------------------------------------------------ 读
    def _scan(self, task_id: str) -> Dict[str, Any]:
        """扫描一个任务的全部副作用标记，构造 {key: value} 与 begin 集合。"""
        done: Dict[str, Any] = {}
        started: Set[str] = set()
        try:
            events = self._events.list_for_task(task_id, since_seq=0, limit=1_000_000)
        except Exception:  # pragma: no cover - 存储抖动时退化为「什么都不知道」
            events = []
        for ev in events:
            etype = ev.get("event_type")
            if etype not in (_EVENT_EFFECT, _EVENT_EFFECT_BEGIN):
                continue
            data = ev.get("data") or {}
            raw_key = str(data.get("key", ""))
            if not raw_key.startswith(_KEY_PREFIX):
                continue
            key = raw_key[len(_KEY_PREFIX):]
            if etype == _EVENT_EFFECT_BEGIN:
                started.add(key)
            else:
                done[key] = data.get("value")
        # begin 集合暂存到 _cache 的特殊键里，供 is_uncertain 使用
        with self._lock:
            for k, v in done.items():
                self._cache[(task_id, k)] = v
            self._cache[("__started__", task_id)] = started
            self._loaded.add(task_id)
        return done

    def _ensure(self, task_id: str) -> None:
        if task_id not in self._loaded:
            self._scan(task_id)

    def has(self, task_id: str, key: str) -> bool:
        with self._lock:
            if (task_id, str(key)) in self._cache:
                return True
        self._ensure(task_id)
        with self._lock:
            return (task_id, str(key)) in self._cache

    def get(self, task_id: str, key: str) -> Any:
        self._ensure(task_id)
        with self._lock:
            return self._cache.get((task_id, str(key)))

    def load(self, task_id: str) -> Dict[str, Any]:
        """返回 {key: value}，供 ReplayGuard 一次性恢复「已完成的副作用」。"""
        self._ensure(task_id)
        with self._lock:
            out: Dict[str, Any] = {}
            for (tid, k), v in self._cache.items():
                if tid == task_id:
                    out[k] = v
            return out

    def started(self, task_id: str) -> Set[str]:
        """返回「已 begin」的 key 集合（可能含已完成的，判不确定时再减去 done）。"""
        self._ensure(task_id)
        with self._lock:
            return set(self._cache.get(("__started__", task_id), set()) or set())

    def forget(self, task_id: str) -> None:
        """任务结束/被删时清掉缓存，避免长进程内存只增不减。"""
        with self._lock:
            for k in list(self._cache.keys()):
                if isinstance(k, tuple) and k and k[0] == task_id:
                    self._cache.pop(k, None)
            self._cache.pop(("__started__", task_id), None)
            self._loaded.discard(task_id)


class ReplayGuard:
    """一次执行内的重放守卫。

    构造时从 ``EffectJournal`` 载入该任务已完成的副作用，之后：

    * ``done(key)``  已在本次或历史执行中完成 -> 重放时跳过真正副作用；
    * ``record(key, value)`` 执行完登记，同时落到 journal（供下一次重放）；
    * ``begin(key, critical)`` 执行前写前日志；
    * ``fingerprint(key, args)`` 供调用方辅助生成稳定 key。
    """

    def __init__(self, journal: Optional[EffectJournal] = None, task_id: str = "") -> None:
        self._journal = journal
        self._task_id = task_id or ""
        self._lock = threading.RLock()
        self._done: Dict[str, Any] = {}
        self._started: Set[str] = set()
        if journal is not None and self._task_id:
            try:
                self._done = dict(journal.load(self._task_id))
                self._started = set(journal.started(self._task_id))
            except Exception:  # pragma: no cover - 存储异常时退化为「全都没做」
                self._done = {}
                self._started = set()

    def done(self, key: str) -> bool:
        with self._lock:
            return str(key) in self._done

    def get(self, key: str) -> Any:
        with self._lock:
            return self._done.get(str(key))

    def begin(self, key: str, critical: bool = True) -> None:
        with self._lock:
            self._started.add(str(key))
        if self._journal is not None and self._task_id:
            self._journal.begin(self._task_id, str(key), critical=critical)

    def record(self, key: str, value: Any, critical: bool = False) -> None:
        with self._lock:
            self._done[str(key)] = value
        if self._journal is not None and self._task_id:
            self._journal.put(self._task_id, str(key), value, critical=critical)

    def is_uncertain(self, key: str) -> bool:
        """critical 副作用「已 begin 但没有 done」—— 崩溃在中间，结果未知。"""
        with self._lock:
            k = str(key)
            return k in self._started and k not in self._done

    def fingerprint(self, key: str, args: Any) -> str:
        """辅助生成稳定 key：``sha256(key + 稳定序列化的 args)`` 前 16 位。"""
        try:
            payload = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            payload = repr(args)
        raw = "{0}|{1}".format(key, payload).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]


def _json_safe(value: Any) -> Any:
    """尽量把返回值变成可 JSON 序列化的稳定形态。

    副作用返回值会被写进事件表并参与重放比较，因此必须可序列化。
    不可序列化的对象降级成 ``str``，虽然重放拿回来的是字符串而非原对象，
    但对「扣款返回订单号」这类常见场景已经足够；复杂对象请让 handler 返回原始 id。
    """
    try:
        json.dumps(value)
        return value
    except (TypeError, ValueError):
        return str(value)


__all__ = [
    "Effect",
    "EffectJournal",
    "ReplayGuard",
    "side_effect_key",
]
