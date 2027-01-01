"""``flowing.persistence.file`` —— 本地文件持久化后端（FilePersistenceBackend）。

核心机制：
- ``FileMessageStore``：单条可校验完整性的 JSONL ``commit`` 原子记录、重开截断撕裂尾、
  保序 ``dict`` O(1) 墓碑重放、跨句柄共享 ``(st_ino, st_mtime_ns, st_size)`` 摘要缓存、
  ``asyncio.to_thread`` 异步边界与取消安全的共享 ``close()``；
  （注：墓碑压缩触发后会物理回收历史墓碑，此后 ``list_messages(include_deleted=True)``
  仅包含压缩后新产生的已删除消息。）
- ``FileKvStore``：按键写透 JSONL、预冻结 ``payload_json`` 切断外部别名、
  单写通道内基于已提交终态自动原子压缩（带 Windows ``PermissionError`` 有界重试与可选
  POSIX 上级目录 fsync）；
- ``FilePersistenceBackend``：``agents.jsonl`` 单一串行写通道（取消安全持锁直至工作线程
  真实退出，落盘成功后再更新内存索引）、单域绑定校验（拒绝跨 ``domain_id`` 混读）、
  域锁文件拒绝双进程并发打开、显式识别旧 v1 布局（``meta.json`` / 旧 ``core.jsonl``）
  并抛 :class:`FormatVersionError`。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
from collections import deque
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal

from flowing.errors import (
    CorruptionError,
    FormatVersionError,
    PersistencePolicyError,
    StorageMissingError,
)
from flowing.message import Message, to_record
from flowing.persistence.contracts import (
    AgentPoolEntry,
    AgentStorageSummary,
    FlushMode,
    KvStore,
    MessageStore,
    MessageTreeCommit,
    MessageTreeSnapshot,
)
from flowing.persistence.validation import (
    CONTAINER_FORMAT_VERSION,
    PAYLOAD_VERSION,
    POOL_FORMAT_VERSION,
    apply_commit_record,
    atomic_replace,
    detect_legacy_layout,
    freeze_commit_json,
    freeze_json,
    latest_provider_preview,
    validate_tree_snapshot,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 内部跨平台域锁（单进程独占提示）与安全文件辅助
# ---------------------------------------------------------------------------


class _DomainFileLock:
    """进程级非阻塞排他文件锁，拒绝第二个进程同时打开同一文件持久化域。"""

    def __init__(self, lock_path: Path) -> None:
        self._path = lock_path
        self._fd: int | None = None

    @property
    def locked(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self._path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise RuntimeError(
                f"file persistence domain is already locked by another active owner: {self._path}"
            ) from exc
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        fd = self._fd
        self._fd = None
        try:
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                with contextlib.suppress(OSError):
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                with contextlib.suppress(OSError):
                    fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)


def _fsync_parent_dir_sync(path: Path) -> None:
    """在 POSIX 平台同步上级目录项，确保新建/原子替换在掉电后目录项可见。"""
    if sys.platform == "win32" or not hasattr(os, "O_DIRECTORY"):
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(str(path.parent), flags)
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            os.fsync(dir_fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(dir_fd)


def _truncate_torn_tail_sync(path: Path) -> None:
    """若文件末尾存在未以 ``\\n`` 结束的撕裂残行，追加前先截断之，防止演变为中段损坏。"""
    if not path.is_file():
        return
    size = path.stat().st_size
    if size == 0:
        return
    with open(path, "r+b") as f:
        f.seek(size - 1)
        if f.read(1) == b"\n":
            return
        f.seek(0)
        raw = f.read()
        last_nl = raw.rfind(b"\n")
        truncate_to = 0 if last_nl < 0 else last_nl + 1
        f.seek(truncate_to)
        f.truncate()
        f.flush()


def _write_atomic_lines_sync(path: Path, lines: list[bytes], *, durable_fsync: bool = True) -> None:
    """将完整字节行列表经同目录 ``.tmp`` → fsync → ``atomic_replace`` → 可选目录 fsync 原子落盘。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(f"{path}.tmp")
    with open(tmp, "wb") as f:
        for line in lines:
            f.write(line)
        f.flush()
        if durable_fsync:
            os.fsync(f.fileno())
    atomic_replace(tmp, path)
    if durable_fsync:
        _fsync_parent_dir_sync(path)


def _cleanup_orphan_tmp_sync(path: Path) -> None:
    tmp = Path(f"{path}.tmp")
    if tmp.exists():
        with contextlib.suppress(OSError):
            tmp.unlink()


# ---------------------------------------------------------------------------
# FileMessageStore
# ---------------------------------------------------------------------------


class FileMessageStore:
    """``MessageStore`` 的本地文件后端实现（单行 JSONL 原子 ``commit`` 协议）。"""

    def __init__(
        self,
        path: Path,
        agent_id: str,
        *,
        flush_mode: FlushMode = "write_behind",
        durable_fsync: bool = False,
        tombstone_threshold: int = 256,
        max_queue_size: int = 8192,
        on_before_write: Any = None,
        on_poison: Callable[[BaseException], None] | None = None,
        shared_stat_cache: dict[Path, tuple[tuple[int, int, int], AgentStorageSummary]] | None = None,
    ) -> None:
        self._path = Path(path)
        self._agent_id = agent_id
        self._flush_mode: FlushMode = flush_mode
        self._durable_fsync = durable_fsync
        self._tombstone_threshold = tombstone_threshold
        self._max_queue_size = max_queue_size
        self._on_before_write = on_before_write
        self._on_poison = on_poison
        self._shared_stat_cache = shared_stat_cache

        self._queue: deque[tuple[str, Any]] = deque()
        self._drain_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._wakeup: asyncio.Event | None = None
        self._inflight_io: asyncio.Future[Any] | None = None
        self._closed = False
        self._poisoned: BaseException | None = None
        self._tail_checked = False
        self._tombstone_count = 0
        self._owned_initialized = False
        self._local_stat_cache: tuple[tuple[int, int, int], AgentStorageSummary] | None = None
        try:
            self._owner_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            self._owner_loop = None

    @property
    def path(self) -> Path:
        return self._path

    def set_poison_callback(self, callback: Callable[[BaseException], None] | None) -> None:
        """绑定后台写入毒化回调（供属主 Agent 感知故障并停循环）。"""
        self._on_poison = callback

    def _get_cached_stat(self, cache_key: tuple[int, int, int]) -> AgentStorageSummary | None:
        if self._shared_stat_cache is not None:
            hit = self._shared_stat_cache.get(self._path)
            if hit is not None and hit[0] == cache_key:
                return hit[1]
            return None
        if self._local_stat_cache is not None and self._local_stat_cache[0] == cache_key:
            return self._local_stat_cache[1]
        return None

    def _set_cached_stat(self, cache_key: tuple[int, int, int], summary: AgentStorageSummary) -> None:
        if self._shared_stat_cache is not None:
            self._shared_stat_cache[self._path] = (cache_key, summary)
        else:
            self._local_stat_cache = (cache_key, summary)

    def _invalidate_stat_cache(self) -> None:
        if self._shared_stat_cache is not None:
            self._shared_stat_cache.pop(self._path, None)
        self._local_stat_cache = None

    def _mark_poisoned(self, exc: BaseException) -> None:
        if self._poisoned is None:
            self._poisoned = exc
            if self._on_poison is not None:
                with contextlib.suppress(Exception):
                    self._on_poison(exc)

    def _header_line(self) -> bytes:
        return (
            json.dumps(
                {
                    "type": "meta",
                    "container_version": CONTAINER_FORMAT_VERSION,
                    "payload_version": PAYLOAD_VERSION,
                    "agent_id": self._agent_id,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            + b"\n"
        )

    def _check_owner_loop(self) -> None:
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if self._owner_loop is None:
            if current is not None:
                self._owner_loop = current
        elif current is not None and current is not self._owner_loop:
            raise RuntimeError("FileMessageStore write must run on its owner event loop")

    def _ensure_drain_task(self) -> None:
        if self._drain_task is None:
            self._wakeup = asyncio.Event()
            self._drain_task = asyncio.get_running_loop().create_task(self._drain_loop())

    async def _run_io(self, fn: Any, *args: Any) -> Any:
        """在独立线程中执行阻塞 IO，并记录在途 Future 供取消/close 等待真实结束。"""
        fut = asyncio.ensure_future(asyncio.to_thread(fn, *args))
        self._inflight_io = fut
        try:
            return await asyncio.shield(fut)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await fut
            raise
        finally:
            if self._inflight_io is fut:
                self._inflight_io = None

    def commit(self, commit: MessageTreeCommit) -> None:
        self._check_owner_loop()
        if self._closed:
            raise RuntimeError(f"file message store already closed: {self._path}")
        if self._poisoned is not None:
            raise self._poisoned
        if len(self._queue) >= self._max_queue_size:
            raise RuntimeError(f"file message store queue capacity exceeded: {self._path}")
        frozen_dict, payload_json = freeze_commit_json(commit)
        line_bytes = payload_json.encode("utf-8") + b"\n"
        tombstone_delta = sum(
            1 for op in frozen_dict["ops"] if op.get("op") == "tombstone"
        )
        self._queue.append(("commit", (line_bytes, tombstone_delta)))
        self._ensure_drain_task()
        assert self._wakeup is not None
        self._wakeup.set()

    async def initialize(self) -> None:
        """首次创建排他写入容器头（已存在则抛 ``FileExistsError``）。"""
        if self._on_before_write is not None:
            self._on_before_write()

        def _init_sync() -> None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            _cleanup_orphan_tmp_sync(self._path)
            with open(self._path, "xb") as f:
                f.write(self._header_line())
                f.flush()
                if self._durable_fsync:
                    os.fsync(f.fileno())
            if self._durable_fsync:
                _fsync_parent_dir_sync(self._path)

        await self._run_io(_init_sync)
        self._owned_initialized = True
        self._tail_checked = True
        self._invalidate_stat_cache()

    async def purge(self) -> None:
        """best-effort 清理未发布创建留下的文件与空目录。"""
        await self.close()

        def _purge_sync() -> None:
            _cleanup_orphan_tmp_sync(self._path)
            if self._path.exists():
                with contextlib.suppress(OSError):
                    self._path.unlink()
            parent = self._path.parent
            if parent.is_dir():
                with contextlib.suppress(OSError):
                    if not any(parent.iterdir()):
                        parent.rmdir()

        await asyncio.to_thread(_purge_sync)
        self._invalidate_stat_cache()

    def _read_replay_sync(
        self,
        *,
        include_deleted: bool = False,
    ) -> tuple[dict[str, Message], dict[str, Message] | None, str | None, int, int, int]:
        if not self._path.is_file():
            raise StorageMissingError(self._path, "tree.jsonl does not exist")
        raw = self._path.read_bytes()
        if not raw:
            raise StorageMissingError(self._path, "tree.jsonl is empty without header")
        segments = raw.split(b"\n")
        segments.pop()  # 丢弃未以 \n 结束的撕裂末行
        if not segments:
            raise StorageMissingError(self._path, "tree.jsonl has no complete header line")

        try:
            first = json.loads(segments[0])
        except json.JSONDecodeError:
            logger.error("corrupted header line at %s:1", self._path)
            raise CorruptionError(self._path, 1, detail="invalid JSON in header") from None
        if not isinstance(first, dict) or first.get("type") != "meta":
            logger.error("missing meta header at %s:1", self._path)
            raise CorruptionError(self._path, 1, detail="missing meta container header")

        if "container_version" not in first:
            old_v = first.get("format_version", 1)
            old_v_int = old_v if isinstance(old_v, int) else 1
            raise FormatVersionError(
                self._path,
                old_v_int,
                CONTAINER_FORMAT_VERSION,
                detail="legacy v1 tree.jsonl format detected",
            )
        container_v = first.get("container_version")
        if not isinstance(container_v, int) or isinstance(container_v, bool):
            raise CorruptionError(self._path, 1, detail="invalid container_version type")
        if container_v != CONTAINER_FORMAT_VERSION:
            raise FormatVersionError(self._path, container_v, CONTAINER_FORMAT_VERSION)

        messages: dict[str, Message] = {}
        all_messages: dict[str, Message] | None = {} if include_deleted else None
        current_head_id: str | None = None
        message_seq = 0
        event_count = 0
        tombstone_count = 0

        for lineno, seg in enumerate(segments[1:], start=2):
            if not seg:
                continue
            try:
                rec = json.loads(seg)
            except json.JSONDecodeError:
                logger.error("corrupted record line at %s:%d", self._path, lineno)
                raise CorruptionError(self._path, lineno, detail="invalid JSON") from None
            if not isinstance(rec, dict):
                logger.error("corrupted non-object line at %s:%d", self._path, lineno)
                raise CorruptionError(self._path, lineno, detail="record must be JSON object")
            current_head_id, message_seq = apply_commit_record(
                rec,
                messages,
                source=self._path,
                lineno=lineno,
                current_head_id=current_head_id,
                message_seq=message_seq,
                all_messages=all_messages,
            )
            event_count += 1
            tombstone_count += sum(
                1 for op in rec.get("ops", []) if isinstance(op, dict) and op.get("op") == "tombstone"
            )
        return messages, all_messages, current_head_id, message_seq, event_count, tombstone_count

    async def load_tree(self) -> MessageTreeSnapshot:
        def _load_sync() -> tuple[MessageTreeSnapshot, int, AgentStorageSummary, tuple[int, int, int]]:
            _cleanup_orphan_tmp_sync(self._path)
            st = self._path.stat() if self._path.is_file() else None
            messages, _, head, seq, event_count, tombstones = self._read_replay_sync()
            snapshot = validate_tree_snapshot(self._path, messages, head, seq)
            assert st is not None
            cache_key = (st.st_ino, st.st_mtime_ns, st.st_size)
            summary = AgentStorageSummary(
                agent_id=self._agent_id,
                last_reply=latest_provider_preview(snapshot.messages),
                mtime=st.st_mtime,
                event_count=event_count,
                revision=f"{st.st_ino}:{st.st_mtime_ns}:{st.st_size}",
            )
            return snapshot, tombstones, summary, cache_key

        snapshot, tombstones, summary, cache_key = await self._run_io(_load_sync)
        self._tombstone_count = tombstones
        self._set_cached_stat(cache_key, summary)
        return snapshot

    async def list_messages(
        self,
        *,
        offset: int = 0,
        limit: int | None = None,
        include_deleted: bool = False,
        after_msg_id: str | None = None,
    ) -> list[Message]:
        if offset < 0:
            raise ValueError(f"offset must be >= 0, got {offset}")
        if limit is not None and limit < 0:
            raise ValueError(f"limit must be >= 0, got {limit}")

        def _list_sync() -> list[Message]:
            messages, all_messages, _, _, _, _ = self._read_replay_sync(
                include_deleted=True
            )
            full_list = list((all_messages or messages).values())
            visible_ids = set(messages.keys())
            if after_msg_id is not None:
                found_idx: int | None = None
                for idx, m in enumerate(full_list):
                    if m.id == after_msg_id:
                        found_idx = idx
                        break
                if found_idx is None:
                    raise KeyError(f"cursor message {after_msg_id!r} not found in {self._agent_id!r}")
                tail_items = full_list[found_idx + 1 :]
                items = tail_items if include_deleted else [m for m in tail_items if m.id in visible_ids]
            else:
                items = full_list if include_deleted else list(messages.values())
            if limit == 0:
                return []
            if limit is None:
                return items[offset:]
            return items[offset : offset + limit]

        return await self._run_io(_list_sync)

    async def stat(self) -> AgentStorageSummary:
        def _stat_sync() -> AgentStorageSummary:
            if not self._path.is_file():
                raise StorageMissingError(self._path, "tree.jsonl does not exist")
            st = self._path.stat()
            cache_key = (st.st_ino, st.st_mtime_ns, st.st_size)
            cached = self._get_cached_stat(cache_key)
            if cached is not None:
                return cached
            messages, _, head, seq, event_count, _ = self._read_replay_sync()
            # 同样校验树拓扑与游标不变量，避免悬空 head 会话在列表中伪装健康
            snapshot = validate_tree_snapshot(self._path, messages, head, seq)
            summary = AgentStorageSummary(
                agent_id=self._agent_id,
                last_reply=latest_provider_preview(snapshot.messages),
                mtime=st.st_mtime,
                event_count=event_count,
                revision=f"{st.st_ino}:{st.st_mtime_ns}:{st.st_size}",
            )
            self._set_cached_stat(cache_key, summary)
            return summary

        return await self._run_io(_stat_sync)

    async def flush(self) -> None:
        if self._poisoned is not None:
            raise self._poisoned
        if self._drain_task is None and not self._queue:
            return
        self._ensure_drain_task()
        assert self._drain_task is not None
        if self._drain_task.done():
            if self._poisoned is not None:
                raise self._poisoned
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._queue.append(("barrier", fut))
        assert self._wakeup is not None
        self._wakeup.set()
        await fut

    async def close(self) -> None:
        """取消安全的单次共享关闭：确保排空并彻底停止后台写任务与在途线程 IO。"""
        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(self._do_close())
        await asyncio.shield(self._close_task)

    async def _do_close(self) -> None:
        if self._drain_task is not None:
            try:
                await self.flush()
            except Exception as exc:
                if exc is not self._poisoned:
                    logger.exception("file message store flush failed during close (%s)", self._path)
            self._drain_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._drain_task
        if self._inflight_io is not None and not self._inflight_io.done():
            with contextlib.suppress(Exception):
                await self._inflight_io

    def _append_batch_sync(self, chunks: list[bytes]) -> None:
        if self._on_before_write is not None:
            self._on_before_write()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        need_header = not self._path.exists() or self._path.stat().st_size == 0
        if not need_header and not self._tail_checked:
            _truncate_torn_tail_sync(self._path)
            self._tail_checked = True
            need_header = self._path.stat().st_size == 0
        with open(self._path, "ab") as f:
            if need_header:
                f.write(self._header_line())
                self._tail_checked = True
            for chunk in chunks:
                f.write(chunk)
            f.flush()
            if self._durable_fsync:
                os.fsync(f.fileno())
        if need_header and self._durable_fsync:
            _fsync_parent_dir_sync(self._path)
        self._invalidate_stat_cache()

    def _compact_tombstones_sync(self) -> None:
        if self._tombstone_count < self._tombstone_threshold:
            return
        if not self._path.is_file():
            self._tombstone_count = 0
            return
        messages, _, head, seq, _, _ = self._read_replay_sync()
        snapshot_commit = {
            "type": "commit",
            "v": PAYLOAD_VERSION,
            "ops": [{"op": "append", "message": to_record(m)} for m in messages.values()],
            "head": head,
            "message_seq": seq,
        }
        lines = [
            self._header_line(),
            json.dumps(snapshot_commit, ensure_ascii=False).encode("utf-8") + b"\n",
        ]
        _write_atomic_lines_sync(self._path, lines, durable_fsync=True)
        self._tombstone_count = 0
        self._tail_checked = True
        self._invalidate_stat_cache()

    async def _drain_loop(self) -> None:
        try:
            while True:
                if not self._queue:
                    if self._tombstone_count >= self._tombstone_threshold:
                        await self._run_io(self._compact_tombstones_sync)
                    assert self._wakeup is not None
                    self._wakeup.clear()
                    if not self._queue:
                        await self._wakeup.wait()
                    continue

                kind, payload = self._queue.popleft()
                if kind == "commit":
                    chunks: list[bytes] = [payload[0]]
                    tomb_delta = payload[1]
                    if self._flush_mode != "per_record":
                        while self._queue and self._queue[0][0] == "commit":
                            _, next_payload = self._queue.popleft()
                            chunks.append(next_payload[0])
                            tomb_delta += next_payload[1]
                    await self._run_io(self._append_batch_sync, chunks)
                    self._tombstone_count += tomb_delta
                else:  # barrier Future
                    try:
                        if self._tombstone_count >= self._tombstone_threshold:
                            await self._run_io(self._compact_tombstones_sync)
                    except Exception as exc:
                        self._mark_poisoned(exc)
                        if not payload.done():
                            payload.set_exception(exc)
                        raise
                    if not payload.done():
                        payload.set_result(None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._mark_poisoned(exc)
            logger.error("file message store poisoned (%s): %s", self._path, exc)
            for item_kind, item_payload in self._queue:
                if item_kind == "barrier" and not item_payload.done():
                    item_payload.set_exception(exc)
            self._queue.clear()


# ---------------------------------------------------------------------------
# FileKvStore
# ---------------------------------------------------------------------------


class FileKvStore:
    """``KvStore`` 的本地文件后端实现（write-behind + 单通道自动原子压缩）。"""

    def __init__(
        self,
        path: Path,
        *,
        durable_fsync: bool = False,
        compact_threshold: int = 256,
        max_queue_size: int = 8192,
        on_before_write: Any = None,
        on_poison: Callable[[BaseException], None] | None = None,
    ) -> None:
        self._path = Path(path)
        self._durable_fsync = durable_fsync
        self._compact_threshold = compact_threshold
        self._max_queue_size = max_queue_size
        self._on_before_write = on_before_write
        self._on_poison = on_poison

        self._queue: deque[tuple[str, Any]] = deque()
        self._drain_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._wakeup: asyncio.Event | None = None
        self._inflight_io: asyncio.Future[Any] | None = None
        self._closed = False
        self._poisoned: BaseException | None = None
        self._tail_checked = False
        self._lines_written = 0
        self._committed_state: dict[str, str] = {}
        self._committed_loaded = False
        try:
            self._owner_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            self._owner_loop = None

    @property
    def path(self) -> Path:
        return self._path

    def set_poison_callback(self, callback: Callable[[BaseException], None] | None) -> None:
        self._on_poison = callback

    def _mark_poisoned(self, exc: BaseException) -> None:
        if self._poisoned is None:
            self._poisoned = exc
            if self._on_poison is not None:
                with contextlib.suppress(Exception):
                    self._on_poison(exc)

    def _header_line(self) -> bytes:
        return (
            json.dumps(
                {
                    "type": "meta",
                    "container_version": CONTAINER_FORMAT_VERSION,
                    "payload_version": PAYLOAD_VERSION,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            + b"\n"
        )

    def _check_owner_loop(self) -> None:
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if self._owner_loop is None:
            if current is not None:
                self._owner_loop = current
        elif current is not None and current is not self._owner_loop:
            raise RuntimeError("FileKvStore write must run on its owner event loop")

    def _ensure_drain_task(self) -> None:
        if self._drain_task is None:
            self._wakeup = asyncio.Event()
            self._drain_task = asyncio.get_running_loop().create_task(self._drain_loop())

    async def _run_io(self, fn: Any, *args: Any) -> Any:
        fut = asyncio.ensure_future(asyncio.to_thread(fn, *args))
        self._inflight_io = fut
        try:
            return await asyncio.shield(fut)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await fut
            raise
        finally:
            if self._inflight_io is fut:
                self._inflight_io = None

    def put(self, key: str, value: Any) -> None:
        self._check_owner_loop()
        if self._closed:
            raise RuntimeError(f"file kv store already closed: {self._path}")
        if self._poisoned is not None:
            raise self._poisoned
        if len(self._queue) >= self._max_queue_size:
            raise RuntimeError(f"file kv store queue capacity exceeded: {self._path}")
        value_json = freeze_json(value)
        line = (
            json.dumps({"op": "set", "key": key, "value": json.loads(value_json)}, ensure_ascii=False).encode("utf-8")
            + b"\n"
        )
        self._queue.append(("set", (key, value_json, line)))
        self._ensure_drain_task()
        assert self._wakeup is not None
        self._wakeup.set()

    def delete(self, key: str) -> None:
        self._check_owner_loop()
        if self._closed:
            raise RuntimeError(f"file kv store already closed: {self._path}")
        if self._poisoned is not None:
            raise self._poisoned
        if len(self._queue) >= self._max_queue_size:
            raise RuntimeError(f"file kv store queue capacity exceeded: {self._path}")
        line = (
            json.dumps({"op": "delete", "key": key}, ensure_ascii=False).encode("utf-8")
            + b"\n"
        )
        self._queue.append(("delete", (key, line)))
        self._ensure_drain_task()
        assert self._wakeup is not None
        self._wakeup.set()

    def _read_all_sync(self) -> tuple[dict[str, Any], int]:
        _cleanup_orphan_tmp_sync(self._path)
        if not self._path.is_file():
            return {}, 0
        raw = self._path.read_bytes()
        if not raw:
            return {}, 0
        segments = raw.split(b"\n")
        segments.pop()
        if not segments:
            return {}, 0

        try:
            first = json.loads(segments[0])
        except json.JSONDecodeError:
            logger.error("corrupted kv header at %s:1", self._path)
            raise CorruptionError(self._path, 1, detail="invalid JSON in header") from None

        if isinstance(first, dict) and first.get("type") == "meta":
            if "container_version" not in first:
                old_v = first.get("format_version", 1)
                old_v_int = old_v if isinstance(old_v, int) else 1
                raise FormatVersionError(
                    self._path,
                    old_v_int,
                    CONTAINER_FORMAT_VERSION,
                    detail="legacy v1 kv jsonl format detected",
                )
            cv = first.get("container_version")
            if not isinstance(cv, int) or isinstance(cv, bool):
                raise CorruptionError(self._path, 1, detail="invalid container_version")
            if cv != CONTAINER_FORMAT_VERSION:
                raise FormatVersionError(self._path, cv, CONTAINER_FORMAT_VERSION)
            data_segments = segments[1:]
            start_lineno = 2
        else:
            raise FormatVersionError(
                self._path,
                0,
                CONTAINER_FORMAT_VERSION,
                detail="missing v2 meta header in kv file",
            )

        state: dict[str, Any] = {}
        line_count = 0
        for lineno, seg in enumerate(data_segments, start=start_lineno):
            if not seg:
                continue
            try:
                rec = json.loads(seg)
            except json.JSONDecodeError:
                logger.error("corrupted kv line at %s:%d", self._path, lineno)
                raise CorruptionError(self._path, lineno, detail="invalid JSON") from None
            if not isinstance(rec, dict):
                raise CorruptionError(self._path, lineno, detail="kv record must be JSON object")
            op = rec.get("op")
            key = rec.get("key")
            if not isinstance(key, str):
                raise CorruptionError(self._path, lineno, detail="kv record missing string key")
            if op == "set":
                state[key] = rec.get("value")
            elif op == "delete":
                state.pop(key, None)
            else:
                raise CorruptionError(self._path, lineno, detail=f"unknown kv op {op!r}")
            line_count += 1
        return state, line_count

    async def load_all(self) -> dict[str, Any]:
        state, line_count = await self._run_io(self._read_all_sync)
        self._committed_state = {k: freeze_json(v) for k, v in state.items()}
        self._committed_loaded = True
        self._lines_written = line_count
        return state

    async def purge(self) -> None:
        await self.close()

        def _purge_sync() -> None:
            _cleanup_orphan_tmp_sync(self._path)
            if self._path.exists():
                with contextlib.suppress(OSError):
                    self._path.unlink()
            parent = self._path.parent
            if parent.is_dir():
                with contextlib.suppress(OSError):
                    if not any(parent.iterdir()):
                        parent.rmdir()

        await asyncio.to_thread(_purge_sync)
        self._committed_state.clear()
        self._lines_written = 0

    async def flush(self) -> None:
        if self._poisoned is not None:
            raise self._poisoned
        if self._drain_task is None and not self._queue:
            return
        self._ensure_drain_task()
        assert self._drain_task is not None
        if self._drain_task.done():
            if self._poisoned is not None:
                raise self._poisoned
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._queue.append(("barrier", fut))
        assert self._wakeup is not None
        self._wakeup.set()
        await fut

    async def close(self) -> None:
        """取消安全的单次共享关闭。"""
        if self._close_task is None:
            self._closed = True
            self._close_task = asyncio.create_task(self._do_close())
        await asyncio.shield(self._close_task)

    async def _do_close(self) -> None:
        if self._drain_task is not None:
            try:
                await self.flush()
            except Exception as exc:
                if exc is not self._poisoned:
                    logger.exception("file kv store flush failed during close (%s)", self._path)
            self._drain_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._drain_task
        if self._inflight_io is not None and not self._inflight_io.done():
            with contextlib.suppress(Exception):
                await self._inflight_io

    def _ensure_committed_loaded_sync(self) -> None:
        if self._committed_loaded:
            return
        state, line_count = self._read_all_sync()
        self._committed_state = {k: freeze_json(v) for k, v in state.items()}
        self._lines_written = line_count
        self._committed_loaded = True

    def _append_kv_ops_sync(self, ops: list[tuple[str, Any]]) -> None:
        if self._on_before_write is not None:
            self._on_before_write()
        self._ensure_committed_loaded_sync()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        need_header = not self._path.exists() or self._path.stat().st_size == 0
        if not need_header and not self._tail_checked:
            _truncate_torn_tail_sync(self._path)
            self._tail_checked = True
            need_header = self._path.stat().st_size == 0

        staged_state = dict(self._committed_state)
        staged_lines = self._lines_written
        lines_to_write: list[bytes] = []
        for kind, payload in ops:
            if kind == "set":
                key, val_json, line = payload
                staged_state[key] = val_json
                lines_to_write.append(line)
            else:
                key, line = payload
                staged_state.pop(key, None)
                lines_to_write.append(line)
            staged_lines += 1

        if staged_lines >= self._compact_threshold:
            self._compact_state_sync(staged_state)
            self._committed_state = staged_state
            self._lines_written = len(staged_state)
            return

        with open(self._path, "ab") as f:
            if need_header:
                f.write(self._header_line())
                self._tail_checked = True
            for line in lines_to_write:
                f.write(line)
            f.flush()
            if self._durable_fsync:
                os.fsync(f.fileno())
        if need_header and self._durable_fsync:
            _fsync_parent_dir_sync(self._path)
        self._committed_state = staged_state
        self._lines_written = staged_lines

    def _compact_state_sync(self, state_map: dict[str, str]) -> None:
        lines: list[bytes] = [self._header_line()]
        for key, val_json in state_map.items():
            rec = {"op": "set", "key": key, "value": json.loads(val_json)}
            lines.append(json.dumps(rec, ensure_ascii=False).encode("utf-8") + b"\n")
        _write_atomic_lines_sync(self._path, lines, durable_fsync=True)
        self._tail_checked = True

    async def _drain_loop(self) -> None:
        try:
            while True:
                if not self._queue:
                    assert self._wakeup is not None
                    self._wakeup.clear()
                    if not self._queue:
                        await self._wakeup.wait()
                    continue
                kind, payload = self._queue.popleft()
                if kind in ("set", "delete"):
                    batch: list[tuple[str, Any]] = [(kind, payload)]
                    while self._queue and self._queue[0][0] in ("set", "delete"):
                        batch.append(self._queue.popleft())
                    await self._run_io(self._append_kv_ops_sync, batch)
                else:
                    if not payload.done():
                        payload.set_result(None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._mark_poisoned(exc)
            logger.error("file kv store poisoned (%s): %s", self._path, exc)
            for item_kind, item_payload in self._queue:
                if item_kind == "barrier" and not item_payload.done():
                    item_payload.set_exception(exc)
            self._queue.clear()


# ---------------------------------------------------------------------------
# FilePersistenceBackend
# ---------------------------------------------------------------------------


class FilePersistenceBackend:
    """本地文件持久化后端（``is_persistent=True, supports_pool=True``）。

    一个文件持久化根目录严格绑定单一 ``domain_id``（记录于 ``.flowing-domain`` 与
    ``agents.jsonl`` 头部），拒绝以不匹配的 ``domain_id`` 跨域混读。
    """

    def __init__(
        self,
        root: str | Path,
        *,
        name: str = "file",
        domain_id: str | None = None,
        durable_fsync: bool = False,
        compact_threshold: int = 256,
        tombstone_threshold: int = 256,
        pool_compact_threshold: int = 256,
        create_root_on_start: bool = False,
    ) -> None:
        self._root = Path(root)
        self._name = name
        self._domain_id_explicit = domain_id is not None
        self._domain_id = domain_id or "default"
        self._durable_fsync = durable_fsync
        self._compact_threshold = compact_threshold
        self._tombstone_threshold = tombstone_threshold
        self._pool_compact_threshold = pool_compact_threshold
        self._create_root_on_start = create_root_on_start

        self._started = False
        self._domain_lock: _DomainFileLock | None = None
        self._domain_bound = False
        self._pool_lock = asyncio.Lock()
        self._pool_loaded = False
        self._pool_lines_written = 0
        self._active_pool: dict[str, AgentPoolEntry] = {}
        self._creating_pool: dict[str, AgentPoolEntry] = {}
        self._archived_ids: set[str] = set()
        self._stat_cache: dict[Path, tuple[tuple[int, int, int], AgentStorageSummary]] = {}

    @property
    def name(self) -> str:
        return self._name

    @property
    def root(self) -> Path:
        return self._root

    @property
    def is_persistent(self) -> bool:
        return True

    @property
    def supports_pool(self) -> bool:
        return True

    @property
    def domain_id(self) -> str:
        return self._domain_id

    def set_domain_id(self, domain_id: str) -> None:
        if not self._domain_id_explicit:
            self._domain_id = domain_id

    def set_root(self, root: str | Path, *, create_on_start: bool | None = None) -> None:
        if self._started:
            raise RuntimeError("cannot change FilePersistenceBackend root after start()")
        self._root = Path(root)
        if create_on_start is not None:
            self._create_root_on_start = create_on_start

    def storage_identity(self) -> str:
        return f"file:{self._root.resolve()}:{self._domain_id}"

    @property
    def _pool_path(self) -> Path:
        return self._root / "agents.jsonl"

    @property
    def _domain_marker_path(self) -> Path:
        return self._root / ".flowing-domain"

    def _verify_or_bind_domain_sync(self, *, create_if_missing: bool) -> None:
        """校验根目录所属 ``domain_id``；禁止以不同 ``domain_id`` 跨域读写同一目录。"""
        marker = self._domain_marker_path
        if marker.is_file():
            try:
                data = json.loads(marker.read_text(encoding="utf-8"))
                bound = data.get("domain_id") if isinstance(data, dict) else None
            except Exception as exc:
                raise CorruptionError(marker, 1, detail=f"invalid domain marker: {exc}") from None
            if bound != self._domain_id:
                raise PersistencePolicyError(
                    f"file persistence root {self._root} belongs to domain_id={bound!r}, "
                    f"cannot open with domain_id={self._domain_id!r}"
                )
            self._domain_bound = True
            return
        # 若目录内已有 agents.jsonl，先校验其头部的 domain_id
        if self._pool_path.is_file():
            raw = self._pool_path.read_bytes()
            lines = raw.split(b"\n")[:-1]
            if lines:
                try:
                    header = json.loads(lines[0])
                except json.JSONDecodeError:
                    header = None
                if isinstance(header, dict) and header.get("type") == "meta":
                    pool_dom = header.get("domain_id")
                    if isinstance(pool_dom, str) and pool_dom != self._domain_id:
                        raise PersistencePolicyError(
                            f"file pool {self._pool_path} belongs to domain_id={pool_dom!r}, "
                            f"cannot open with domain_id={self._domain_id!r}"
                        )
        if create_if_missing and not self._domain_bound:
            self._root.mkdir(parents=True, exist_ok=True)
            payload = (json.dumps({"domain_id": self._domain_id}, ensure_ascii=False) + "\n").encode("utf-8")
            _write_atomic_lines_sync(marker, [payload], durable_fsync=self._durable_fsync)
            self._domain_bound = True

    def _ensure_domain_lock_sync(self) -> None:
        if not self._started and self._root.exists():
            detect_legacy_layout(self._root)
        if self._domain_lock is None:
            self._domain_lock = _DomainFileLock(self._root / ".flowing.lock")
        if not self._domain_lock.locked:
            self._domain_lock.acquire()
        self._verify_or_bind_domain_sync(create_if_missing=True)

    async def start(self) -> None:
        if self._started:
            return

        def _start_sync() -> None:
            detect_legacy_layout(self._root)
            if self._root.exists():
                # 已有目录时先校验 domain 绑定，再拿域锁
                self._verify_or_bind_domain_sync(create_if_missing=False)
                self._ensure_domain_lock_sync()
            elif self._create_root_on_start:
                self._root.mkdir(parents=True, exist_ok=True)
                self._ensure_domain_lock_sync()

        await asyncio.to_thread(_start_sync)
        self._started = True

    async def close(self) -> None:
        self._started = False
        self._stat_cache.clear()
        lock = self._domain_lock
        self._domain_lock = None
        if lock is not None:
            await asyncio.to_thread(lock.release)

    # --- session_dir 定位辅助 ---

    def resolve_session_dir(
        self,
        location: Mapping[str, Any] | None,
        agent_id: str,
    ) -> Path:
        stored = location.get("session_dir") if location else None
        if not stored:
            return self._root / agent_id
        p = Path(str(stored))
        return p if p.is_absolute() else self._root / p

    def format_location(self, session_dir: str | Path | None, agent_id: str) -> dict[str, str]:
        if session_dir is None:
            resolved = self._root / agent_id
        else:
            p = Path(session_dir)
            resolved = p if p.is_absolute() else self._root / p
        try:
            rel = os.path.relpath(resolved, self._root)
        except ValueError:
            return {"session_dir": str(resolved)}
        stored = rel if rel != "." and not rel.startswith("..") else str(resolved)
        return {"session_dir": stored}

    # --- Store 工厂（同步返回轻量句柄，零阻塞 IO） ---

    def open_message_store(
        self,
        agent_id: str,
        *,
        location: Mapping[str, Any] = {},
        flush_mode: FlushMode = "write_behind",
    ) -> MessageStore:
        session_dir = self.resolve_session_dir(location, agent_id)
        return FileMessageStore(
            session_dir / "tree.jsonl",
            agent_id,
            flush_mode=flush_mode,
            durable_fsync=self._durable_fsync,
            tombstone_threshold=self._tombstone_threshold,
            on_before_write=self._ensure_domain_lock_sync,
            shared_stat_cache=self._stat_cache,
        )

    def open_kv_store(
        self,
        scope: Literal["agent", "runtime"],
        scope_id: str,
        namespace: str,
        *,
        location: Mapping[str, Any] = {},
    ) -> KvStore:
        if scope == "runtime":
            path = self._root / f"{namespace}.jsonl"
        else:
            session_dir = self.resolve_session_dir(location, scope_id)
            path = session_dir / f"{namespace}.jsonl"
        return FileKvStore(
            path,
            durable_fsync=self._durable_fsync,
            compact_threshold=self._compact_threshold,
            on_before_write=self._ensure_domain_lock_sync,
        )

    # --- Agent 池单通道持久化（agents.jsonl，取消安全持锁直至线程真实退出） ---

    async def _run_pool_io(self, fn: Callable[[], Any]) -> Any:
        """在 ``_pool_lock`` 保护下运行池 IO，即使调用方取消也必等工作线程退出后才放锁。"""
        async with self._pool_lock:
            fut = asyncio.ensure_future(asyncio.to_thread(fn))
            try:
                return await asyncio.shield(fut)
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    await fut
                raise

    def _pool_header_line(self) -> bytes:
        return (
            json.dumps(
                {
                    "type": "meta",
                    "pool_version": POOL_FORMAT_VERSION,
                    "domain_id": self._domain_id,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            + b"\n"
        )

    def _load_pool_sync(self) -> None:
        _cleanup_orphan_tmp_sync(self._pool_path)
        active: dict[str, AgentPoolEntry] = {}
        creating: dict[str, AgentPoolEntry] = {}
        archived: set[str] = set()
        lines_written = 0

        if not self._pool_path.is_file():
            self._active_pool = active
            self._creating_pool = creating
            self._archived_ids = archived
            self._pool_lines_written = 0
            self._pool_loaded = True
            return

        raw = self._pool_path.read_bytes()
        if not raw:
            self._active_pool = active
            self._creating_pool = creating
            self._archived_ids = archived
            self._pool_lines_written = 0
            self._pool_loaded = True
            return

        segments = raw.split(b"\n")
        segments.pop()
        if not segments:
            self._active_pool = active
            self._creating_pool = creating
            self._archived_ids = archived
            self._pool_lines_written = 0
            self._pool_loaded = True
            return

        try:
            first = json.loads(segments[0])
        except json.JSONDecodeError:
            raise CorruptionError(self._pool_path, 1, detail="invalid JSON in pool header") from None

        if not isinstance(first, dict) or first.get("type") != "meta" or "pool_version" not in first:
            raise FormatVersionError(
                self._pool_path, 0, POOL_FORMAT_VERSION, detail="missing pool meta header"
            )
        pv = first.get("pool_version")
        if not isinstance(pv, int) or isinstance(pv, bool):
            raise CorruptionError(self._pool_path, 1, detail="invalid pool_version")
        if pv != POOL_FORMAT_VERSION:
            raise FormatVersionError(self._pool_path, pv, POOL_FORMAT_VERSION)
        pool_dom = first.get("domain_id")
        if isinstance(pool_dom, str) and pool_dom != self._domain_id:
            raise PersistencePolicyError(
                f"file pool {self._pool_path} belongs to domain_id={pool_dom!r}, "
                f"cannot open with domain_id={self._domain_id!r}"
            )

        for lineno, seg in enumerate(segments[1:], start=2):
            if not seg:
                continue
            try:
                rec = json.loads(seg)
            except json.JSONDecodeError:
                raise CorruptionError(self._pool_path, lineno, detail="invalid JSON in agents.jsonl") from None
            if not isinstance(rec, dict):
                raise CorruptionError(self._pool_path, lineno, detail="pool record must be JSON object")
            op = rec.get("op")
            if op == "reserve":
                entry = AgentPoolEntry.from_dict({**rec["entry"], "status": "creating"})
                creating[entry.agent_id] = entry
            elif op == "publish":
                aid = str(rec["agent_id"])
                if "entry" in rec and isinstance(rec["entry"], dict):
                    creating.pop(aid, None)
                    active[aid] = AgentPoolEntry.from_dict({**rec["entry"], "agent_id": aid, "status": "active"})
                else:
                    c_entry = creating.pop(aid, None)
                    if c_entry is not None:
                        active[aid] = AgentPoolEntry.from_dict({**c_entry.to_dict(), "status": "active"})
            elif op == "abort":
                aid = str(rec["agent_id"])
                creating.pop(aid, None)
            elif op == "update":
                entry = AgentPoolEntry.from_dict({**rec["entry"], "status": "active"})
                active[entry.agent_id] = entry
            elif op == "archive":
                aid = str(rec["agent_id"])
                active.pop(aid, None)
                creating.pop(aid, None)
                archived.add(aid)
            elif op == "snapshot_archived":
                aid = str(rec["agent_id"])
                archived.add(aid)
            else:
                raise CorruptionError(self._pool_path, lineno, detail=f"unknown pool op {op!r}")
            lines_written += 1

        self._active_pool = active
        self._creating_pool = creating
        self._archived_ids = archived
        self._pool_lines_written = lines_written
        self._pool_loaded = True

    def _persist_pool_transition_sync(
        self,
        rec: dict[str, Any],
        next_active: dict[str, AgentPoolEntry],
        next_creating: dict[str, AgentPoolEntry],
        next_archived: set[str],
    ) -> None:
        """先完成落盘，成功后才提交内存索引；若 IO 失败则标 ``_pool_loaded=False`` 强制下次重载。"""
        self._root.mkdir(parents=True, exist_ok=True)
        self._ensure_domain_lock_sync()
        next_lines = self._pool_lines_written + 1
        try:
            if next_lines >= self._pool_compact_threshold:
                lines: list[bytes] = [self._pool_header_line()]
                for entry in next_active.values():
                    lines.append(
                        json.dumps({"op": "update", "entry": entry.to_dict()}, ensure_ascii=False).encode("utf-8")
                        + b"\n"
                    )
                for entry in next_creating.values():
                    lines.append(
                        json.dumps({"op": "reserve", "entry": entry.to_dict()}, ensure_ascii=False).encode("utf-8")
                        + b"\n"
                    )
                for aid in sorted(next_archived):
                    lines.append(
                        json.dumps({"op": "snapshot_archived", "agent_id": aid}, ensure_ascii=False).encode("utf-8")
                        + b"\n"
                    )
                _write_atomic_lines_sync(self._pool_path, lines, durable_fsync=True)
                next_lines = len(lines) - 1
            else:
                need_header = not self._pool_path.exists() or self._pool_path.stat().st_size == 0
                if not need_header:
                    _truncate_torn_tail_sync(self._pool_path)
                    need_header = self._pool_path.stat().st_size == 0
                line = json.dumps(rec, ensure_ascii=False).encode("utf-8") + b"\n"
                with open(self._pool_path, "ab") as f:
                    if need_header:
                        f.write(self._pool_header_line())
                    f.write(line)
                    f.flush()
                    if self._durable_fsync:
                        os.fsync(f.fileno())
                if need_header and self._durable_fsync:
                    _fsync_parent_dir_sync(self._pool_path)
        except Exception:
            self._pool_loaded = False
            raise

        self._active_pool = next_active
        self._creating_pool = next_creating
        self._archived_ids = next_archived
        self._pool_lines_written = next_lines

    def _claimed_session_dirs(self) -> set[Path]:
        claimed: set[Path] = set()
        for entry in (*self._active_pool.values(), *self._creating_pool.values()):
            if entry.location and entry.location.get("session_dir"):
                claimed.add(self.resolve_session_dir(entry.location, entry.agent_id).resolve())
        return claimed

    async def reserve_agent_entry(self, entry: AgentPoolEntry) -> None:
        def _op() -> None:
            if not self._pool_loaded:
                self._load_pool_sync()
            aid = entry.agent_id
            if (
                aid in self._active_pool
                or aid in self._creating_pool
                or aid in self._archived_ids
            ):
                raise ValueError(
                    f"agent_id already exists in file pool (active/creating/archived): {aid!r}"
                )
            # 排他校验规范 session_dir 不与任何活跃或占坑条目冲突（杜绝双创建撞同一目录）
            if entry.location and entry.location.get("session_dir"):
                target_dir = self.resolve_session_dir(entry.location, aid).resolve()
                if target_dir in self._claimed_session_dirs():
                    raise FileExistsError(
                        f"session directory is already claimed by another agent: {target_dir}"
                    )
            creating = AgentPoolEntry.from_dict({
                **entry.to_dict(),
                "status": "creating",
            })
            next_creating = {**self._creating_pool, aid: creating}
            self._persist_pool_transition_sync(
                {"op": "reserve", "entry": creating.to_dict()},
                dict(self._active_pool),
                next_creating,
                set(self._archived_ids),
            )

        await self._run_pool_io(_op)

    async def update_creating_entry(self, entry: AgentPoolEntry) -> None:
        def _op() -> None:
            if not self._pool_loaded:
                self._load_pool_sync()
            aid = entry.agent_id
            if aid not in self._creating_pool:
                raise KeyError(f"no creating entry found to update: {aid!r}")
            creating = AgentPoolEntry.from_dict({
                **entry.to_dict(),
                "status": "creating",
            })
            next_creating = {**self._creating_pool, aid: creating}
            self._persist_pool_transition_sync(
                {"op": "reserve", "entry": creating.to_dict()},
                dict(self._active_pool),
                next_creating,
                set(self._archived_ids),
            )

        await self._run_pool_io(_op)

    async def publish_agent_entry(
        self,
        agent_id: str,
        entry: AgentPoolEntry | None = None,
    ) -> None:
        def _op() -> None:
            if not self._pool_loaded:
                self._load_pool_sync()
            creating = self._creating_pool.get(agent_id)
            if creating is None:
                raise KeyError(f"no creating entry found to publish: {agent_id!r}")
            source = entry if entry is not None else creating
            active = AgentPoolEntry.from_dict({
                **source.to_dict(),
                "agent_id": agent_id,
                "status": "active",
            })
            next_creating = {k: v for k, v in self._creating_pool.items() if k != agent_id}
            next_active = {**self._active_pool, agent_id: active}
            self._persist_pool_transition_sync(
                {"op": "publish", "agent_id": agent_id, "entry": active.to_dict()},
                next_active,
                next_creating,
                set(self._archived_ids),
            )

        await self._run_pool_io(_op)

    async def abort_creating_entry(self, agent_id: str) -> None:
        def _op() -> None:
            if not self._pool_loaded:
                self._load_pool_sync()
            if agent_id not in self._creating_pool:
                return
            next_creating = {k: v for k, v in self._creating_pool.items() if k != agent_id}
            self._persist_pool_transition_sync(
                {"op": "abort", "agent_id": agent_id},
                dict(self._active_pool),
                next_creating,
                set(self._archived_ids),
            )

        await self._run_pool_io(_op)

    async def update_agent_entry(self, entry: AgentPoolEntry) -> None:
        def _op() -> None:
            if not self._pool_loaded:
                self._load_pool_sync()
            if entry.agent_id not in self._active_pool:
                raise KeyError(f"cannot update non-active pool entry: {entry.agent_id!r}")
            active = AgentPoolEntry.from_dict({
                **entry.to_dict(),
                "status": "active",
            })
            next_active = {**self._active_pool, entry.agent_id: active}
            self._persist_pool_transition_sync(
                {"op": "update", "entry": active.to_dict()},
                next_active,
                dict(self._creating_pool),
                set(self._archived_ids),
            )

        await self._run_pool_io(_op)

    async def archive_agent_entry(self, agent_id: str) -> None:
        def _op() -> None:
            if not self._pool_loaded:
                self._load_pool_sync()
            next_active = {k: v for k, v in self._active_pool.items() if k != agent_id}
            next_creating = {k: v for k, v in self._creating_pool.items() if k != agent_id}
            next_archived = set(self._archived_ids) | {agent_id}
            self._persist_pool_transition_sync(
                {"op": "archive", "agent_id": agent_id},
                next_active,
                next_creating,
                next_archived,
            )

        await self._run_pool_io(_op)

    async def list_agent_pool(self) -> tuple[dict[str, AgentPoolEntry], list[AgentPoolEntry]]:
        def _op() -> tuple[dict[str, AgentPoolEntry], list[AgentPoolEntry]]:
            self._load_pool_sync()
            active = {
                aid: AgentPoolEntry.from_dict(entry.to_dict())
                for aid, entry in self._active_pool.items()
            }
            creating = [
                AgentPoolEntry.from_dict(entry.to_dict())
                for entry in self._creating_pool.values()
            ]
            return active, creating

        return await self._run_pool_io(_op)
