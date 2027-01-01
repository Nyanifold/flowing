"""``flowing.persistence._writer`` —— SQL 后端共享的异步批写队列与故障传播器。

统一收敛 ``SqliteMessageStore`` / ``SqliteKvStore`` / ``PostgresMessageStore`` /
``PostgresKvStore`` 重复的 write-behind 队列、poison 传染、``on_poison`` 回调、
``flush()`` 屏障、取消安全 ``close()`` 与 ``purge()`` 前队列排空样板。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import Generic, TypeVar

logger = logging.getLogger(__name__)

_ItemT = TypeVar("_ItemT")


class _AsyncBatchWriter(Generic[_ItemT]):
    """单 Store 句柄的异步顺序批写器。

    - ``enqueue()`` 同步入队（检查 closed / poison / 队列上限），按需拉起后台写任务；
    - 后台写任务按 ``single_item``（``per_record`` 模式）或整批合并调用 ``flush_batch``；
    - 任一批次失败即置 ``poison``、清空队列并触发 ``on_poison`` 回调，所有 ``flush()``
      等待者与后续写入均重抛该首因异常；
    - ``close()`` 通过共享 ``_close_task`` 保证取消安全与幂等。
    """

    def __init__(
        self,
        label: str,
        flush_batch: Callable[[list[_ItemT]], Awaitable[None]],
        *,
        max_queue_size: int = 1024,
        single_item: bool = False,
        on_poison: Callable[[BaseException], None] | None = None,
    ) -> None:
        self._label = label
        self._flush_batch = flush_batch
        self._max_queue_size = max_queue_size
        self._single_item = single_item
        self._on_poison = on_poison

        self._queue: list[_ItemT] = []
        self._writer_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._poison: BaseException | None = None
        self._closed: bool = False

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def poison(self) -> BaseException | None:
        return self._poison

    def set_on_poison(self, callback: Callable[[BaseException], None] | None) -> None:
        self._on_poison = callback

    def check_usable(self) -> None:
        if self._poison is not None:
            raise self._poison
        if self._closed:
            raise RuntimeError(f"{self._label} is closed")

    def _set_poison(self, exc: BaseException) -> None:
        if self._poison is None:
            self._poison = exc
            if self._on_poison is not None:
                try:
                    self._on_poison(exc)
                except Exception:
                    logger.exception("on_poison callback raised for %s", self._label)

    def _ensure_writer(self) -> None:
        if self._writer_task is None or self._writer_task.done():
            self._writer_task = asyncio.get_running_loop().create_task(self._writer_loop())

    def enqueue(self, item: _ItemT) -> None:
        self.check_usable()
        if len(self._queue) >= self._max_queue_size:
            raise RuntimeError(
                f"{self._label} queue overflow (>={self._max_queue_size})"
            )
        self._queue.append(item)
        self._ensure_writer()

    async def _writer_loop(self) -> None:
        try:
            while self._queue:
                if self._single_item:
                    batch = [self._queue.pop(0)]
                else:
                    batch = list(self._queue)
                    self._queue.clear()
                await self._flush_batch(batch)
        except BaseException as exc:
            self._set_poison(exc)
            self._queue.clear()

    async def cancel_pending_for_purge(self) -> None:
        """``purge()`` 前丢弃未出队项并等待当前在途批次结束（仅忽略写者业务失败，不吞取消）。"""
        self._queue.clear()
        task = self._writer_task
        if task is not None and not task.done():
            try:
                await asyncio.shield(task)
            except Exception:
                pass

    async def flush(self) -> None:
        while True:
            if self._poison is not None:
                raise self._poison
            task = self._writer_task
            if task is None or task.done():
                break
            await asyncio.shield(task)
        if self._poison is not None:
            raise self._poison

    async def close(self) -> None:
        if self._close_task is not None:
            await asyncio.shield(self._close_task)
            return
        self._closed = True
        self._close_task = asyncio.create_task(self._do_close())
        await asyncio.shield(self._close_task)

    async def _do_close(self) -> None:
        while True:
            task = self._writer_task
            if task is None or task.done():
                break
            await asyncio.shield(task)
