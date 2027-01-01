"""``flowing.persistence.contracts`` —— 持久化双平面核心契约与配置值对象。

定义 ``MessageStore`` / ``KvStore`` / ``PersistenceBackend`` 三大协议，
以及 ``PersistencePolicy`` / ``AgentConfig`` / ``AgentPoolEntry`` /
``MessageTreeCommit`` / ``MessageTreeSnapshot`` / ``AgentStorageSummary`` 等
介质无关的数据契约。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from flowing.message import ContentBlock, Message

FlushMode = Literal["write_behind", "per_turn", "per_record"]
"""落盘屏障策略：``write_behind``（默认异步排队）/ ``per_turn``（回合末屏障）/ ``per_record``（逐提交落盘）。"""

PoolEntryStatus = Literal["creating", "active", "archived"]
"""Agent 池条目生命周期状态：``creating``（占坑未发布）→ ``active``（已发布可恢复）→ ``archived``（归档墓碑）。"""

VALID_FLUSH_MODES: tuple[str, ...] = ("write_behind", "per_turn", "per_record")
VALID_POOL_STATUSES: tuple[str, ...] = ("creating", "active", "archived")


class _UnsetType:
    """哨兵：区分“本次提交不改 head”与“显式将 head 切为 None”。"""

    __slots__ = ()

    def __repr__(self) -> str:
        return "UNSET"


UNSET: _UnsetType = _UnsetType()


@dataclass(frozen=True)
class PersistencePolicy:
    """单个 Agent 实例的持久化路由策略（纯值对象，可 JSON 序列化）。

    注意：不包含 ``flush_mode``（``flush_mode`` 是运行期行为，唯一归属 :class:`AgentConfig`）。
    在 4 级配置继承中，非 ``None`` 的 ``persistence`` 整份覆盖下层策略，不做模糊的逐字段合并。
    """

    messages: str = "file"
    """``MessageStore`` 后端名（同域托管消息树 + ``current_head_id`` + ``message_seq``）。"""
    state: str = "file"
    """默认 ``StateView`` 的 ``KvStore`` 后端名。"""
    core: str | None = None
    """框架私有状态袋（``_core_state``，承载 ``child_ids`` 等）后端名；``None`` 时跟随 ``state``。"""
    ephemeral: bool = False
    """``True`` 时不入持久池、重启不恢复；Phase 1 禁止绑定任何 ``is_persistent=True`` 后端。"""

    def resolved_core(self) -> str:
        """返回 ``_core_state`` 实际生效的后端名。"""
        return self.state if self.core is None else self.core

    def to_dict(self) -> dict[str, Any]:
        return {
            "messages": self.messages,
            "state": self.state,
            "core": self.core,
            "ephemeral": self.ephemeral,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PersistencePolicy":
        return cls(
            messages=str(data.get("messages", "file")),
            state=str(data.get("state", "file")),
            core=None if data.get("core") is None else str(data["core"]),
            ephemeral=bool(data.get("ephemeral", False)),
        )


@dataclass(frozen=True)
class AgentConfig:
    """框架核心级 Agent 配置对象（经 ``agent_config`` 参数传入，与 ``setup(**kwargs)`` 隔离）。

    核心只感知自身持久化与运行机制，绝不硬编码任何插件字段。
    所有字段默认 ``None`` 表示继承下层配置（合并优先级：
    Runtime 默认 < ``agent_routes[agent_type]`` < ``Agent.default_agent_config`` < 调用点 ``agent_config``）。
    其中 ``persistence`` 整份替换；``provides`` 按键浅合并（上层覆盖下层同名键）。
    """

    # ① 创建期固化字段（写入 AgentPoolEntry；recover/二次 mount 若冲突则 fail-fast 报错）
    persistence: PersistencePolicy | str | None = None
    session_dir: str | Path | None = None

    # ② 核心运行期可覆写字段（每次拉起均可覆盖，不写入池；flush_mode 的唯一配置入口）
    flush_mode: FlushMode | None = None

    # ③ 通用插件/环境依赖注入槽（运行期生效、不落盘；在 setup 前逐项 instance.provide(k, v)）
    provides: Mapping[Any, Any] = field(default_factory=dict)

    def resolved_persistence(self) -> PersistencePolicy | None:
        """将简写字符串（如 ``"sqlite"``）展开为 :class:`PersistencePolicy`。"""
        if self.persistence is None:
            return None
        if isinstance(self.persistence, str):
            return PersistencePolicy(messages=self.persistence, state=self.persistence)
        return self.persistence


@dataclass(frozen=True)
class AgentPoolEntry:
    """Runtime 持久池注册表（``_agent_pool[agent_id]``）的单条权威记录（纯 JSON 可序列化）。

    彻底取代分散在 ``core["agents"]`` + ``core["session_dirs"]`` + 各目录 ``meta.json`` 的旧结构。
    """

    # 身份四键
    agent_id: str
    agent_type: str
    parent_agent_id: str
    created_at: str
    args: dict[str, Any]

    # 持久化路由、定位与发布状态
    persistence: PersistencePolicy
    status: PoolEntryStatus = "active"
    named_states: dict[str, str] = field(default_factory=dict)
    backend_identities: dict[str, str] = field(default_factory=dict)
    location: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "agent_type": self.agent_type,
            "parent_agent_id": self.parent_agent_id,
            "created_at": self.created_at,
            "args": dict(self.args),
            "persistence": self.persistence.to_dict(),
            "status": self.status,
            "named_states": dict(self.named_states),
            "backend_identities": dict(self.backend_identities),
            "location": dict(self.location),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AgentPoolEntry":
        status = str(data.get("status", "active"))
        if status not in VALID_POOL_STATUSES:
            raise ValueError(f"invalid pool entry status: {status!r}")
        raw_args = data.get("args", {})
        if not isinstance(raw_args, Mapping):
            raise ValueError("pool entry 'args' must be a mapping")
        raw_persistence = data.get("persistence", {})
        if not isinstance(raw_persistence, Mapping):
            raise ValueError("pool entry 'persistence' must be a mapping")
        raw_named = data.get("named_states", {})
        raw_identities = data.get("backend_identities", {})
        raw_location = data.get("location", {})
        return cls(
            agent_id=str(data["agent_id"]),
            agent_type=str(data["agent_type"]),
            parent_agent_id=str(data["parent_agent_id"]),
            created_at=str(data["created_at"]),
            args=dict(raw_args),
            persistence=PersistencePolicy.from_dict(raw_persistence),
            status=status,  # type: ignore[arg-type]
            named_states={str(k): str(v) for k, v in dict(raw_named).items()},
            backend_identities={str(k): str(v) for k, v in dict(raw_identities).items()},
            location=dict(raw_location),
        )


@dataclass(frozen=True)
class AppendMessageOp:
    """向消息树追加一条新消息。"""

    message: Message


@dataclass(frozen=True)
class UpdateContentOp:
    """替换既有消息的 ``content`` 块列表。"""

    msg_id: str
    content: tuple[ContentBlock, ...]


@dataclass(frozen=True)
class MoveMessageOp:
    """修改既有消息的 ``parent_id``（重挂子树）。"""

    msg_id: str
    parent_id: str | None


@dataclass(frozen=True)
class TombstoneOp:
    """标记删除一条既有消息。"""

    msg_id: str


MessageOp = AppendMessageOp | UpdateContentOp | MoveMessageOp | TombstoneOp


@dataclass(frozen=True)
class MessageTreeCommit:
    """消息树单次逻辑修改的原子提交单元。

    - ``insert`` / ``remove``：包含多条 ``ops``（追加/重挂/墓碑），``head`` 可为 ``UNSET`` 或新游标；
    - ``push``：包含 ``(AppendMessageOp(...),)`` + ``head=msg.id`` + ``message_seq=新序号``；
    - ``fork`` / 重置：``ops=()``，仅更新 ``head``（可显式为 ``None``）。
    """

    ops: tuple[MessageOp, ...] = ()
    head: str | None | _UnsetType = UNSET
    message_seq: int | None = None


@dataclass(frozen=True)
class MessageTreeSnapshot:
    """``MessageStore.load_tree()`` 返回的一致性恢复快照。"""

    messages: list[Message]
    current_head_id: str | None
    message_seq: int


@dataclass(frozen=True)
class AgentStorageSummary:
    """轻量会话观测摘要（供 interfaces / WebUI 列表，无需重放完整日志）。"""

    agent_id: str
    last_reply: str = ""
    mtime: float | None = None
    event_count: int | None = None
    revision: str | None = None


@runtime_checkable
class MessageStore(Protocol):
    """消息树持久化契约（服务 ``Agent._tree_store``，同域管理消息拓扑、``head`` 与 ``message_seq``）。"""

    def commit(self, commit: MessageTreeCommit) -> None:
        """同步入队单次原子逻辑提交（write-behind；poison 态同步重抛）。"""
        ...

    async def initialize(self) -> None:
        """首次创建时排他写入会话初始化标记（恢复路径绝不调用）。"""
        ...

    async def purge(self) -> None:
        """best-effort 清理未发布创建留下的残留数据（用于 ``creating`` 失败回滚/启动清理）。"""
        ...

    async def load_tree(self) -> MessageTreeSnapshot:
        """异步加载全部存活消息、``current_head_id`` 与 ``message_seq``。"""
        ...

    async def list_messages(
        self,
        *,
        offset: int = 0,
        limit: int | None = None,
        include_deleted: bool = False,
        after_msg_id: str | None = None,
    ) -> list[Message]:
        """分页读取消息列表（按稳定插入顺序，支持 ``offset`` 与 ``after_msg_id`` 游标分页）。

        注：``include_deleted=True`` 仅返回尚未被物理压缩回收的已删除记录
        （例如 File 后端在触发墓碑压缩后会物理清除历史墓碑）。
        """
        ...

    async def stat(self) -> AgentStorageSummary:
        """轻量观测摘要（唯一摘要来源；``last_reply`` 取已提交的最新存活 ``PROVIDER`` 消息）。"""
        ...

    async def flush(self) -> None:
        """持久化屏障：返回时此前提交的全部批次已落盘/提交事务；若已 poison 则重抛首因。"""
        ...

    async def close(self) -> None:
        """排空并释放本句柄资源（等待在途 IO 真实结束后返回）；幂等。"""
        ...


@runtime_checkable
class KvStore(Protocol):
    """键值对状态存储契约（服务 ``StateView``：``core`` / ``state`` / 命名袋 / ``Runtime.states``）。"""

    def put(self, key: str, value: Any) -> None:
        """同步提交按键覆盖写（先校验冻结并入队，poison 态同步重抛）。"""
        ...

    def delete(self, key: str) -> None:
        """同步提交按键删除（幂等；poison 态同步重抛）。"""
        ...

    async def load_all(self) -> dict[str, Any]:
        """异步加载全量当前键值快照（返回独立对象）。"""
        ...

    async def purge(self) -> None:
        """best-effort 清理未发布创建留下的 KV 残留。"""
        ...

    async def flush(self) -> None:
        """持久化屏障；若已 poison 则重抛首因。"""
        ...

    async def close(self) -> None:
        """排空并释放本句柄资源；幂等。"""
        ...


@runtime_checkable
class PersistenceBackend(Protocol):
    """具名持久化后端契约（由 :class:`BackendRegistry` 管理）。"""

    @property
    def name(self) -> str: ...

    @property
    def is_persistent(self) -> bool: ...

    @property
    def supports_pool(self) -> bool: ...

    def storage_identity(self) -> str:
        """返回底层实际存储目标的稳定指纹（含生效 ``domain_id``），用于恢复时防同名别名换库。"""
        ...

    async def start(self) -> None:
        """初始化连接池 / 建表 / schema 迁移 / 旧目录布局检测与域锁；幂等。"""
        ...

    async def close(self) -> None:
        """等待在途 IO 结束并释放连接池与后台资源；幂等。"""
        ...

    def open_message_store(
        self,
        agent_id: str,
        *,
        location: Mapping[str, Any] = ...,
        flush_mode: FlushMode = "write_behind",
    ) -> MessageStore: ...

    def open_kv_store(
        self,
        scope: Literal["agent", "runtime"],
        scope_id: str,
        namespace: str,
        *,
        location: Mapping[str, Any] = ...,
    ) -> KvStore: ...

    async def reserve_agent_entry(self, entry: AgentPoolEntry) -> None: ...
    async def publish_agent_entry(
        self,
        agent_id: str,
        entry: AgentPoolEntry | None = None,
    ) -> None: ...
    async def abort_creating_entry(self, agent_id: str) -> None: ...
    async def update_agent_entry(self, entry: AgentPoolEntry) -> None: ...
    async def archive_agent_entry(self, agent_id: str) -> None: ...
    async def list_agent_pool(self) -> tuple[dict[str, AgentPoolEntry], list[AgentPoolEntry]]: ...
