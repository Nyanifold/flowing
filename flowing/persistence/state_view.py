"""``flowing.persistence.state_view`` —— 基于 ``KvStore`` 的状态袋视图（StateView）。

提供属性式与字典式访问、值语义快照隔离、``get(..., copy=True)`` 拷贝读
与 ``with state.mutate(key) as val:`` 嵌套容器单次批提交。
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
from collections.abc import Iterator
from typing import Any

from flowing.persistence.contracts import KvStore
from flowing.persistence.validation import clone_json_value, freeze_json


class StateView:
    """状态袋视图——基于 :class:`KvStore` 的写透持久化视图。

    .. rubric:: 读写契约

    - **写侧纯值语义**（不引入 ``state.set(...)`` 方法，避免污染属性命名空间）：
      ``state[k] = v`` / ``state.k = v`` 先校验属主事件循环并冻结 JSON 快照，
      再提交到 ``KvStore.put(k, stored_val)``；仅在入队成功后才更新内存
      ``_persisted[k]``（对 ``dict`` / ``list`` 存独立副本，标量零拷贝），
      彻底切断外部局部变量别名污染与入队失败造成的内存分叉。
    - **读侧**：``state[k]`` / ``state.k`` / ``state.get(k)`` 零拷贝返回当前
      持久值（约定只读不原地改）；``state.get(k, copy=True)`` 返回安全深拷贝快照。
    - **嵌套容器原地修改**：``with state.mutate(key) as val:`` 提供隔离工作副本，
      正常退出时校验 per-key 版本号无并发/重入冲突后单次提交，异常退出直接丢弃副本。
    """

    _store: KvStore
    _persisted: dict[str, Any]
    _key_revisions: dict[str, int]
    _owner_loop: asyncio.AbstractEventLoop | None

    def __init__(self, store: KvStore) -> None:
        object.__setattr__(self, "_store", store)
        object.__setattr__(self, "_persisted", {})
        object.__setattr__(self, "_key_revisions", {})
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        object.__setattr__(self, "_owner_loop", loop)

    def _check_owner_loop(self) -> None:
        """校验写操作在属主事件循环内执行（跨线程/跨事件循环直接 fail-fast）。"""
        owner_loop = object.__getattribute__(self, "_owner_loop")
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None
        if owner_loop is None:
            if current_loop is not None:
                object.__setattr__(self, "_owner_loop", current_loop)
            return
        if current_loop is not None and current_loop is not owner_loop:
            raise RuntimeError(
                "StateView write must run on its owner event loop"
            )

    async def _load(self) -> None:
        """异步从底层 ``KvStore`` 重载全部持久化键值。"""
        store: KvStore = object.__getattribute__(self, "_store")
        data = await store.load_all()
        persisted = object.__getattribute__(self, "_persisted")
        revisions = object.__getattribute__(self, "_key_revisions")
        persisted.clear()
        revisions.clear()
        for k, v in data.items():
            persisted[k] = v
            revisions[k] = 0

    async def _flush(self) -> None:
        """持久化屏障：转调底层 ``KvStore.flush()``。"""
        store: KvStore = object.__getattribute__(self, "_store")
        await store.flush()

    async def _close(self) -> None:
        """随属主收尾：转调底层 ``KvStore.close()``。"""
        store: KvStore = object.__getattribute__(self, "_store")
        await store.close()

    def register(self, key: str, default: Any = None) -> Any:
        """登记一个状态键并返回当前真正存在的值（幂等；缺省即写）。"""
        persisted = object.__getattribute__(self, "_persisted")
        if key in persisted:
            return persisted[key]
        self[key] = default
        return persisted[key]

    @contextlib.contextmanager
    def mutate(self, key: str) -> Iterator[Any]:
        """安全原地修改可变状态值的上下文管理器。

        进入时生成隔离工作副本并记录该键版本号；正常退出时核对版本号未被并发/重入
        修改后一次性写透提交；异常退出时直接丢弃工作副本、内存与存储均不变。
        """
        persisted = object.__getattribute__(self, "_persisted")
        revisions = object.__getattribute__(self, "_key_revisions")
        if key not in persisted:
            raise KeyError(key)
        current = persisted[key]
        if not isinstance(current, (dict, list)):
            raise TypeError(
                f"StateView.mutate() requires a mutable container (dict or list), "
                f"got {type(current).__name__} for key {key!r}"
            )
        start_rev = revisions.get(key, 0)
        working = copy.deepcopy(current)
        yield working
        # 正常退出：per-key revision 冲突守卫（捕获重入 mutate 或中间整键覆盖/删除）
        if key not in persisted or revisions.get(key, 0) != start_rev:
            raise RuntimeError(
                f"concurrent or reentrant modification detected while mutating state key {key!r}"
            )
        self[key] = working

    def __getattr__(self, key: str) -> Any:
        try:
            return self[key]
        except KeyError:
            raise AttributeError(key) from None

    def __setattr__(self, key: str, value: Any) -> None:
        self[key] = value

    def __delattr__(self, key: str) -> None:
        del self[key]

    def __getitem__(self, key: str) -> Any:
        persisted = object.__getattribute__(self, "_persisted")
        if key in persisted:
            return persisted[key]
        raise KeyError(key)

    def __setitem__(self, key: str, value: Any) -> None:
        self._check_owner_loop()
        payload_json = freeze_json(value)  # fail-fast JSON 校验
        isolated = clone_json_value(value, payload_json)
        store: KvStore = object.__getattribute__(self, "_store")
        # 先入队成功，再更新内存（poison/closed/满队时内存不被污染）
        store.put(key, isolated)
        persisted = object.__getattribute__(self, "_persisted")
        revisions = object.__getattribute__(self, "_key_revisions")
        persisted[key] = isolated
        revisions[key] = revisions.get(key, 0) + 1

    def __delitem__(self, key: str) -> None:
        self._check_owner_loop()
        store: KvStore = object.__getattribute__(self, "_store")
        # 先入队成功，再更新内存
        store.delete(key)
        persisted = object.__getattribute__(self, "_persisted")
        revisions = object.__getattribute__(self, "_key_revisions")
        persisted.pop(key, None)
        revisions[key] = revisions.get(key, 0) + 1

    def __contains__(self, key: str) -> bool:
        persisted = object.__getattribute__(self, "_persisted")
        return key in persisted

    def get(self, key: str, default: Any = None, *, copy: bool = False) -> Any:
        """不抛错读出：键不存在返回 ``default``；``copy=True`` 返回独立深拷贝快照。"""
        persisted = object.__getattribute__(self, "_persisted")
        if key not in persisted:
            return default
        val = persisted[key]
        if copy:
            return clone_json_value(val)
        return val
