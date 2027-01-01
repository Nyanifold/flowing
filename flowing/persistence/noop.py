"""``flowing.persistence.noop`` —— 空操作占位持久化后端（NoopPersistenceBackend）。

写即丢、读恒空、零后台队列、``is_persistent=False, supports_pool=False``。
用于明确放弃某路持久化的组合（如 ``PersistencePolicy(messages="noop", state="file")``）。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from flowing.errors import PersistencePolicyError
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


class NoopMessageStore:
    """``MessageStore`` 的空操作实现：写即丢、读恒空、永不抛 ``StorageMissingError``。"""

    def __init__(self, agent_id: str) -> None:
        self._agent_id = agent_id
        self._closed = False

    def commit(self, commit: MessageTreeCommit) -> None:
        if self._closed:
            raise RuntimeError(f"noop message store already closed: {self._agent_id}")
        # 丢弃，不建后台队列

    async def initialize(self) -> None:
        return None

    async def purge(self) -> None:
        return None

    async def load_tree(self) -> MessageTreeSnapshot:
        return MessageTreeSnapshot(messages=[], current_head_id=None, message_seq=0)

    async def list_messages(
        self,
        *,
        offset: int = 0,
        limit: int | None = None,
        include_deleted: bool = False,
        after_msg_id: str | None = None,
    ) -> list[Message]:
        del offset, limit, include_deleted, after_msg_id
        return []

    async def stat(self) -> AgentStorageSummary:
        return AgentStorageSummary(
            agent_id=self._agent_id,
            last_reply="",
            mtime=None,
            event_count=0,
            revision="noop",
        )

    async def flush(self) -> None:
        return None

    async def close(self) -> None:
        self._closed = True


class NoopKvStore:
    """``KvStore`` 的空操作实现：写即丢、读恒空。"""

    def __init__(self, label: str) -> None:
        self._label = label
        self._closed = False

    def put(self, key: str, value: Any) -> None:
        if self._closed:
            raise RuntimeError(f"noop kv store already closed: {self._label}")

    def delete(self, key: str) -> None:
        if self._closed:
            raise RuntimeError(f"noop kv store already closed: {self._label}")

    async def load_all(self) -> dict[str, Any]:
        return {}

    async def purge(self) -> None:
        return None

    async def flush(self) -> None:
        return None

    async def close(self) -> None:
        self._closed = True


class NoopPersistenceBackend:
    """空操作占位后端（``is_persistent=False, supports_pool=False``）。

    不可设为 ``pool_backend``；任意池方法直接抛出 :class:`PersistencePolicyError`。
    """

    def __init__(
        self,
        *,
        name: str = "noop",
        domain_id: str | None = None,
    ) -> None:
        self._name = name
        self._domain_id_explicit = domain_id is not None
        self._domain_id = domain_id or "default"

    @property
    def name(self) -> str:
        return self._name

    @property
    def is_persistent(self) -> bool:
        return False

    @property
    def supports_pool(self) -> bool:
        return False

    @property
    def domain_id(self) -> str:
        return self._domain_id

    def set_domain_id(self, domain_id: str) -> None:
        if not self._domain_id_explicit:
            self._domain_id = domain_id

    def storage_identity(self) -> str:
        return f"noop:{self._domain_id}"

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    def open_message_store(
        self,
        agent_id: str,
        *,
        location: Mapping[str, Any] = {},
        flush_mode: FlushMode = "write_behind",
    ) -> MessageStore:
        return NoopMessageStore(agent_id)

    def open_kv_store(
        self,
        scope: Literal["agent", "runtime"],
        scope_id: str,
        namespace: str,
        *,
        location: Mapping[str, Any] = {},
    ) -> KvStore:
        return NoopKvStore(f"{scope}/{scope_id}/{namespace}")

    def _reject_pool(self) -> None:
        raise PersistencePolicyError(
            f"backend {self._name!r} (NoopPersistenceBackend) does not support agent pool operations"
        )

    async def reserve_agent_entry(self, entry: AgentPoolEntry) -> None:
        self._reject_pool()

    async def publish_agent_entry(
        self,
        agent_id: str,
        entry: AgentPoolEntry | None = None,
    ) -> None:
        self._reject_pool()

    async def abort_creating_entry(self, agent_id: str) -> None:
        self._reject_pool()

    async def update_agent_entry(self, entry: AgentPoolEntry) -> None:
        self._reject_pool()

    async def archive_agent_entry(self, agent_id: str) -> None:
        self._reject_pool()

    async def list_agent_pool(self) -> tuple[dict[str, AgentPoolEntry], list[AgentPoolEntry]]:
        self._reject_pool()
        return {}, []
