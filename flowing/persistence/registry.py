"""``flowing.persistence.registry`` —— 具名持久化后端注册表（BackendRegistry）。

负责在同一 ``Runtime`` 下管理多个具名 :class:`PersistenceBackend` 实例，
并在启动/关闭阶段保证冻结、失败逆序回滚与尽力全量回收。
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from typing import ItemsView

from flowing.errors import BackendNotFoundError
from flowing.persistence.contracts import PersistenceBackend

logger = logging.getLogger(__name__)


class BackendRegistry:
    """具名持久化后端注册表。

    - 启动前允许 ``register()``（支持显式 ``replace=True`` 覆盖默认内置后端）；
    - 调用 ``start()`` 后注册表冻结，拒绝后续修改；
    - ``start()`` 任一后端失败或被取消时，按逆序关闭已启动的后端并重新抛出；
    - ``close()`` 按逆序逐个 ``try/except`` 尽力释放所有已启动后端。
    """

    def __init__(self) -> None:
        self._backends: dict[str, PersistenceBackend] = {}
        self._started_order: list[str] = []
        self._frozen: bool = False
        self._started: bool = False

    @property
    def is_started(self) -> bool:
        return self._started

    @property
    def is_frozen(self) -> bool:
        return self._frozen

    def register(
        self,
        name: str,
        backend: PersistenceBackend,
        *,
        replace: bool = False,
    ) -> None:
        """注册一个具名持久化后端（仅限启动前调用）。"""
        if self._frozen:
            raise RuntimeError(
                f"cannot register persistence backend {name!r} after Runtime has started"
            )
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"backend name must be a non-empty string, got {name!r}")
        if not replace and name in self._backends:
            raise ValueError(f"persistence backend already registered: {name!r}")
        self._backends[name] = backend

    def get(self, name: str) -> PersistenceBackend:
        """按名获取已注册后端；不存在抛 :class:`BackendNotFoundError`。"""
        backend = self._backends.get(name)
        if backend is None:
            raise BackendNotFoundError(name)
        return backend

    def has(self, name: str) -> bool:
        return name in self._backends

    def names(self) -> tuple[str, ...]:
        return tuple(self._backends.keys())

    def items(self) -> ItemsView[str, PersistenceBackend]:
        return self._backends.items()

    def __contains__(self, name: object) -> bool:
        return name in self._backends

    def __iter__(self) -> Iterator[str]:
        return iter(self._backends)

    def __len__(self) -> int:
        return len(self._backends)

    async def start(self, *, skip: frozenset[str] = frozenset()) -> None:
        """冻结注册表并按注册顺序启动全部后端（可跳过未被引用的默认占位后端）；任一失败则逆序回滚。"""
        if self._started:
            return
        self._frozen = True
        started: list[str] = []
        try:
            for name, backend in self._backends.items():
                if name in skip:
                    continue
                await backend.start()
                started.append(name)
        except BaseException:
            # 失败或取消：按逆序关闭已启动的后端，复位状态，绝不留半开连接池
            for name in reversed(started):
                try:
                    await self._backends[name].close()
                except Exception:
                    logger.exception(
                        "failed to roll back persistence backend %r after startup error",
                        name,
                    )
            self._started_order.clear()
            self._started = False
            self._frozen = False
            raise
        self._started_order = started
        self._started = True

    async def close(self) -> list[BaseException]:
        """按启动逆序尽力关闭所有已启动或已惰性占资源的后端，返回过程中捕获的异常列表。"""
        errors: list[BaseException] = []
        ordered = list(reversed(self._started_order))
        seen = set(ordered)
        for name in reversed(list(self._backends.keys())):
            if name not in seen:
                ordered.append(name)
        self._started_order.clear()
        self._started = False
        for name in ordered:
            backend = self._backends.get(name)
            if backend is None:
                continue
            try:
                await backend.close()
            except Exception as exc:
                logger.exception("persistence backend %r raised during close", name)
                errors.append(exc)
        return errors
