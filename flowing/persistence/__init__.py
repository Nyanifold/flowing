"""``flowing.persistence`` —— 多持久化后端与双平面存储机制包。

统一导出：
- 核心契约与值对象：:class:`MessageStore`、:class:`MessageTreeCommit`、
  :class:`MessageOp`（``AppendMessageOp`` / ``UpdateContentOp`` /
  ``MoveMessageOp`` / ``TombstoneOp``）、:data:`UNSET`、
  :class:`MessageTreeSnapshot`、:class:`KvStore`、:class:`PersistenceBackend`、
  :class:`PersistencePolicy`、:class:`AgentConfig`、:class:`AgentPoolEntry`、
  :class:`AgentStorageSummary`；
- 后端注册表与状态视图：:class:`BackendRegistry`、:class:`StateView`；
- 内置后端实现：:class:`FilePersistenceBackend`（:class:`FileMessageStore` /
  :class:`FileKvStore`）、:class:`SqlitePersistenceBackend`（:class:`SqliteMessageStore` /
  :class:`SqliteKvStore`）、:class:`PostgresPersistenceBackend`（:class:`PostgresMessageStore` /
  :class:`PostgresKvStore`）、:class:`MemoryPersistenceBackend`（:class:`MemoryMessageStore` /
  :class:`MemoryKvStore`）、:class:`NoopPersistenceBackend`（:class:`NoopMessageStore` /
  :class:`NoopKvStore`）。
"""

from flowing.persistence.contracts import (
    UNSET,
    AgentConfig,
    AgentPoolEntry,
    AgentStorageSummary,
    AppendMessageOp,
    FlushMode,
    KvStore,
    MessageOp,
    MessageStore,
    MessageTreeCommit,
    MessageTreeSnapshot,
    MoveMessageOp,
    PersistenceBackend,
    PersistencePolicy,
    PoolEntryStatus,
    TombstoneOp,
    UpdateContentOp,
)
from flowing.persistence.file import (
    FileKvStore,
    FileMessageStore,
    FilePersistenceBackend,
)
from flowing.persistence.memory import (
    MemoryKvStore,
    MemoryMessageStore,
    MemoryPersistenceBackend,
)
from flowing.persistence.noop import (
    NoopKvStore,
    NoopMessageStore,
    NoopPersistenceBackend,
)
from flowing.persistence.postgres import (
    POSTGRES_SCHEMA_VERSION,
    PostgresConnection,
    PostgresKvStore,
    PostgresMessageStore,
    PostgresPersistenceBackend,
    PostgresPool,
)
from flowing.persistence.registry import BackendRegistry
from flowing.persistence.sqlite import (
    SQLITE_SCHEMA_VERSION,
    SqliteKvStore,
    SqliteMessageStore,
    SqlitePersistenceBackend,
)
from flowing.persistence.state_view import StateView
from flowing.persistence.validation import (
    CONTAINER_FORMAT_VERSION,
    PAYLOAD_VERSION,
    POOL_FORMAT_VERSION,
    atomic_replace,
    detect_legacy_layout,
    extract_provider_preview,
    latest_provider_preview,
)

__all__ = [
    "AgentConfig",
    "AgentPoolEntry",
    "AgentStorageSummary",
    "AppendMessageOp",
    "BackendRegistry",
    "CONTAINER_FORMAT_VERSION",
    "FileKvStore",
    "FileMessageStore",
    "FilePersistenceBackend",
    "FlushMode",
    "KvStore",
    "MemoryKvStore",
    "MemoryMessageStore",
    "MemoryPersistenceBackend",
    "MessageOp",
    "MessageStore",
    "MessageTreeCommit",
    "MessageTreeSnapshot",
    "MoveMessageOp",
    "NoopKvStore",
    "NoopMessageStore",
    "NoopPersistenceBackend",
    "PAYLOAD_VERSION",
    "POOL_FORMAT_VERSION",
    "POSTGRES_SCHEMA_VERSION",
    "PersistenceBackend",
    "PersistencePolicy",
    "PoolEntryStatus",
    "PostgresConnection",
    "PostgresKvStore",
    "PostgresMessageStore",
    "PostgresPersistenceBackend",
    "PostgresPool",
    "SQLITE_SCHEMA_VERSION",
    "SqliteKvStore",
    "SqliteMessageStore",
    "SqlitePersistenceBackend",
    "StateView",
    "TombstoneOp",
    "UNSET",
    "UpdateContentOp",
    "atomic_replace",
    "detect_legacy_layout",
    "extract_provider_preview",
    "latest_provider_preview",
]
