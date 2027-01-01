"""``flowing.persistence.memory`` —— 进程内内存持久化后端（MemoryPersistenceBackend）。

按 ``(domain_id, agent_id)`` 保留独立对象快照，零磁盘 / 零 DB 副作用，
支持同进程 ``destroy() → recover_agent()`` 完整恢复与 ``archived`` 身份墓碑拦截。
"""

from __future__ import annotations

import asyncio
import copy
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from flowing.errors import CorruptionError, StorageMissingError
from flowing.message import Message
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
    apply_commit_record,
    clone_json_value,
    freeze_commit_json,
    freeze_json,
    latest_provider_preview,
    validate_tree_snapshot,
)


@dataclass
class _MemoryMessageSlot:
    """单个 Agent 在内存后端中的消息会话权威状态。"""

    initialized: bool = False
    messages: dict[str, Message] = field(default_factory=dict)
    all_messages: dict[str, Message] = field(default_factory=dict)
    current_head_id: str | None = None
    message_seq: int = 0
    event_count: int = 0
    revision: int = 0
    mtime: float | None = None


class MemoryMessageStore:
    """``MessageStore`` 的内存后端实现。"""

    def __init__(
        self,
        backend: "MemoryPersistenceBackend",
        agent_id: str,
        *,
        flush_mode: FlushMode = "write_behind",
    ) -> None:
        self._backend = backend
        self._agent_id = agent_id
        self._flush_mode = flush_mode
        self._closed = False
        self._poisoned: BaseException | None = None
        try:
            self._owner_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            self._owner_loop = None

    def _slot_key(self) -> tuple[str, str]:
        return (self._backend._domain_id, self._agent_id)

    def _check_writable(self) -> None:
        if self._closed:
            raise RuntimeError(f"memory message store already closed: {self._agent_id}")
        if self._poisoned is not None:
            raise self._poisoned
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if self._owner_loop is None:
            if current is not None:
                self._owner_loop = current
        elif current is not None and current is not self._owner_loop:
            raise RuntimeError("MemoryMessageStore write must run on its owner event loop")

    def commit(self, commit: MessageTreeCommit) -> None:
        self._check_writable()
        frozen_dict, _ = freeze_commit_json(commit)
        key = self._slot_key()
        existing = self._backend._message_slots.get(key)
        slot = existing if existing is not None else _MemoryMessageSlot(initialized=True)
        # 在隔离暂存副本上应用整批变更，全批成功后才原子提交回槽位（杜绝半批污染）
        staged_messages = {mid: copy.deepcopy(m) for mid, m in slot.messages.items()}
        staged_all = {mid: copy.deepcopy(m) for mid, m in slot.all_messages.items()}
        try:
            head, seq = apply_commit_record(
                frozen_dict,
                staged_messages,
                source=f"memory:{self._backend._domain_id}/{self._agent_id}",
                lineno=slot.event_count + 1,
                current_head_id=slot.current_head_id,
                message_seq=slot.message_seq,
                all_messages=staged_all,
            )
        except Exception as exc:
            self._poisoned = exc
            raise
        if existing is None:
            self._backend._message_slots[key] = slot
        slot.messages = staged_messages
        slot.all_messages = staged_all
        slot.current_head_id = head
        slot.message_seq = seq
        slot.event_count += 1
        slot.revision += 1
        slot.mtime = time.time()

    async def initialize(self) -> None:
        key = self._slot_key()
        existing = self._backend._message_slots.get(key)
        if existing is not None and existing.initialized:
            raise FileExistsError(
                f"memory message session already initialized: {self._backend._domain_id}/{self._agent_id}"
            )
        self._backend._message_slots[key] = _MemoryMessageSlot(
            initialized=True,
            mtime=time.time(),
        )

    async def purge(self) -> None:
        self._backend._message_slots.pop(self._slot_key(), None)

    async def load_tree(self) -> MessageTreeSnapshot:
        slot = self._backend._message_slots.get(self._slot_key())
        if slot is None or not slot.initialized:
            # Memory 后端属于易失后端：未初始化时若从未存在，抛 StorageMissingError
            # 以便统一区分“从未初始化”与“已初始化空会话”？
            # 设计矩阵 §5.3(4)：“同进程 destroy -> recover 完整读回独立快照；进程重启后内存为空，按易失语义返回空快照”
            return MessageTreeSnapshot(messages=[], current_head_id=None, message_seq=0)
        # 返回深拷贝快照，防止外部修改污染内存槽
        cloned = {mid: copy.deepcopy(msg) for mid, msg in slot.messages.items()}
        return validate_tree_snapshot(
            f"memory:{self._backend._domain_id}/{self._agent_id}",
            cloned,
            slot.current_head_id,
            slot.message_seq,
        )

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
        slot = self._backend._message_slots.get(self._slot_key())
        if slot is None or not slot.initialized:
            return []
        full_list = list(slot.all_messages.values())
        visible_ids = set(slot.messages.keys())
        if after_msg_id is not None:
            found_idx: int | None = None
            for idx, m in enumerate(full_list):
                if m.id == after_msg_id:
                    found_idx = idx
                    break
            if found_idx is None:
                raise KeyError(f"cursor message {after_msg_id!r} not found in {self._agent_id!r}")
            tail_items = full_list[found_idx + 1 :]
            raw_items = tail_items if include_deleted else [m for m in tail_items if m.id in visible_ids]
        else:
            raw_items = full_list if include_deleted else list(slot.messages.values())
        if limit == 0:
            return []
        sliced = raw_items[offset:] if limit is None else raw_items[offset : offset + limit]
        return [copy.deepcopy(m) for m in sliced]

    async def stat(self) -> AgentStorageSummary:
        slot = self._backend._message_slots.get(self._slot_key())
        if slot is None or not slot.initialized:
            return AgentStorageSummary(
                agent_id=self._agent_id,
                last_reply="",
                mtime=None,
                event_count=0,
                revision="0",
            )
        return AgentStorageSummary(
            agent_id=self._agent_id,
            last_reply=latest_provider_preview(slot.messages.values()),
            mtime=slot.mtime,
            event_count=slot.event_count,
            revision=str(slot.revision),
        )

    async def flush(self) -> None:
        if self._poisoned is not None:
            raise self._poisoned

    async def close(self) -> None:
        self._closed = True


class MemoryKvStore:
    """``KvStore`` 的内存后端实现。"""

    def __init__(
        self,
        backend: "MemoryPersistenceBackend",
        scope: Literal["agent", "runtime"],
        scope_id: str,
        namespace: str,
    ) -> None:
        self._backend = backend
        self._scope = scope
        self._scope_id = scope_id
        self._namespace = namespace
        self._closed = False
        self._poisoned: BaseException | None = None

    def _slot_key(self) -> tuple[str, str, str, str]:
        return (self._backend._domain_id, self._scope, self._scope_id, self._namespace)

    def _check_writable(self) -> None:
        if self._closed:
            raise RuntimeError(
                f"memory kv store already closed: {self._scope}/{self._scope_id}/{self._namespace}"
            )
        if self._poisoned is not None:
            raise self._poisoned

    def put(self, key: str, value: Any) -> None:
        self._check_writable()
        payload_json = freeze_json(value)
        isolated = clone_json_value(value, payload_json)
        bucket = self._backend._kv_slots.setdefault(self._slot_key(), {})
        bucket[key] = isolated

    def delete(self, key: str) -> None:
        self._check_writable()
        bucket = self._backend._kv_slots.get(self._slot_key())
        if bucket is not None:
            bucket.pop(key, None)

    async def load_all(self) -> dict[str, Any]:
        bucket = self._backend._kv_slots.get(self._slot_key(), {})
        return {k: clone_json_value(v) for k, v in bucket.items()}

    async def purge(self) -> None:
        self._backend._kv_slots.pop(self._slot_key(), None)

    async def flush(self) -> None:
        if self._poisoned is not None:
            raise self._poisoned

    async def close(self) -> None:
        self._closed = True


class MemoryPersistenceBackend:
    """进程内纯内存持久化后端（``is_persistent=False, supports_pool=True``）。"""

    def __init__(
        self,
        *,
        name: str = "memory",
        domain_id: str | None = None,
    ) -> None:
        self._name = name
        self._domain_id_explicit = domain_id is not None
        self._domain_id = domain_id or "default"
        self._started = False
        self._message_slots: dict[tuple[str, str], _MemoryMessageSlot] = {}
        self._kv_slots: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        # 池注册表：按 domain_id 隔离
        self._active_pool: dict[tuple[str, str], AgentPoolEntry] = {}
        self._creating_pool: dict[tuple[str, str], AgentPoolEntry] = {}
        self._archived_ids: set[tuple[str, str]] = set()
        self._pool_lock = asyncio.Lock()

    @property
    def name(self) -> str:
        return self._name

    @property
    def is_persistent(self) -> bool:
        return False

    @property
    def supports_pool(self) -> bool:
        return True

    @property
    def domain_id(self) -> str:
        return self._domain_id

    def set_domain_id(self, domain_id: str) -> None:
        """Runtime 启动前注入默认 ``domain_id``（若构造时未显式指定）。"""
        if not self._domain_id_explicit:
            self._domain_id = domain_id

    def storage_identity(self) -> str:
        return f"memory:{id(self)}:{self._domain_id}"

    async def start(self) -> None:
        self._started = True

    async def close(self) -> None:
        self._started = False

    def open_message_store(
        self,
        agent_id: str,
        *,
        location: Mapping[str, Any] = {},
        flush_mode: FlushMode = "write_behind",
    ) -> MessageStore:
        return MemoryMessageStore(self, agent_id, flush_mode=flush_mode)

    def open_kv_store(
        self,
        scope: Literal["agent", "runtime"],
        scope_id: str,
        namespace: str,
        *,
        location: Mapping[str, Any] = {},
    ) -> KvStore:
        return MemoryKvStore(self, scope, scope_id, namespace)

    async def reserve_agent_entry(self, entry: AgentPoolEntry) -> None:
        async with self._pool_lock:
            key = (self._domain_id, entry.agent_id)
            if (
                key in self._active_pool
                or key in self._creating_pool
                or key in self._archived_ids
            ):
                raise ValueError(
                    f"agent_id already exists in memory pool (active/creating/archived): {entry.agent_id!r}"
                )
            self._creating_pool[key] = AgentPoolEntry.from_dict({
                **entry.to_dict(),
                "status": "creating",
            })

    async def update_creating_entry(self, entry: AgentPoolEntry) -> None:
        async with self._pool_lock:
            key = (self._domain_id, entry.agent_id)
            if key not in self._creating_pool:
                raise KeyError(f"no creating entry found to update: {entry.agent_id!r}")
            self._creating_pool[key] = AgentPoolEntry.from_dict({
                **entry.to_dict(),
                "status": "creating",
            })

    async def publish_agent_entry(
        self,
        agent_id: str,
        entry: AgentPoolEntry | None = None,
    ) -> None:
        async with self._pool_lock:
            key = (self._domain_id, agent_id)
            creating = self._creating_pool.pop(key, None)
            if creating is None:
                raise KeyError(f"no creating entry found to publish: {agent_id!r}")
            source = entry if entry is not None else creating
            self._active_pool[key] = AgentPoolEntry.from_dict({
                **source.to_dict(),
                "agent_id": agent_id,
                "status": "active",
            })

    async def abort_creating_entry(self, agent_id: str) -> None:
        async with self._pool_lock:
            self._creating_pool.pop((self._domain_id, agent_id), None)

    async def update_agent_entry(self, entry: AgentPoolEntry) -> None:
        async with self._pool_lock:
            key = (self._domain_id, entry.agent_id)
            if key not in self._active_pool:
                raise KeyError(f"cannot update non-active pool entry: {entry.agent_id!r}")
            self._active_pool[key] = AgentPoolEntry.from_dict({
                **entry.to_dict(),
                "status": "active",
            })

    async def archive_agent_entry(self, agent_id: str) -> None:
        async with self._pool_lock:
            key = (self._domain_id, agent_id)
            self._active_pool.pop(key, None)
            self._creating_pool.pop(key, None)
            self._archived_ids.add(key)

    async def list_agent_pool(self) -> tuple[dict[str, AgentPoolEntry], list[AgentPoolEntry]]:
        async with self._pool_lock:
            active = {
                aid: AgentPoolEntry.from_dict(entry.to_dict())
                for (dom, aid), entry in self._active_pool.items()
                if dom == self._domain_id
            }
            creating = [
                AgentPoolEntry.from_dict(entry.to_dict())
                for (dom, _), entry in self._creating_pool.items()
                if dom == self._domain_id
            ]
            return active, creating
