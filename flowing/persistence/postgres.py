"""``flowing.persistence.postgres`` —— PostgreSQL 持久化后端与权威表存储实现。

面向生产多并发场景，支持通过可选依赖 ``flowing-agent[postgres]``（``asyncpg``）
连接 PostgreSQL，也可注入自定义异步连接池适配器（满足 :class:`PostgresPool` 协议）。

表结构沿用设计文档 §5.4 的 4 张核心权威表（``JSONB`` + ``TIMESTAMPTZ`` +
``domain_id`` 首列隔离），并支持 ``table_prefix``、可选 ``flowing_message_events``
审计表、``FOR UPDATE`` 行锁、``REPEATABLE READ`` 快照读与 ``after_msg_id`` 游标分页。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timezone
import json
import re
from typing import Any, Literal, Protocol, TypeVar, runtime_checkable
from urllib.parse import quote, urlsplit, urlunsplit
import weakref

from flowing.errors import CorruptionError, FormatVersionError, StorageMissingError
from flowing.message import Message, MessageKind, TextBlock, from_record
from flowing.persistence._writer import _AsyncBatchWriter
from flowing.persistence.contracts import (
    AgentPoolEntry,
    AgentStorageSummary,
    FlushMode,
    KvStore,
    MessageStore,
    MessageTreeCommit,
    MessageTreeSnapshot,
    PersistencePolicy,
    VALID_POOL_STATUSES,
)
from flowing.persistence.validation import (
    extract_provider_preview,
    freeze_commit_json,
    freeze_json,
    validate_tree_snapshot,
)

POSTGRES_SCHEMA_VERSION: int = 1
"""当前 PostgreSQL 权威表 Schema 版本号。"""

_PREFIX_RE = re.compile(r"^[a-z_][a-z0-9_]{0,18}$")
_T = TypeVar("_T")


@runtime_checkable
class PostgresConnection(Protocol):
    """PostgreSQL 异步连接最小协议（与 ``asyncpg.Connection`` 原生兼容）。"""

    async def execute(self, sql: str, *args: Any) -> str: ...
    async def fetch(self, sql: str, *args: Any) -> list[Any]: ...
    async def fetchrow(self, sql: str, *args: Any) -> Any | None: ...
    async def fetchval(self, sql: str, *args: Any) -> Any: ...
    async def executemany(self, sql: str, args: Sequence[Sequence[Any]]) -> None: ...
    def transaction(self) -> AbstractAsyncContextManager[Any]: ...


@runtime_checkable
class PostgresPool(Protocol):
    """PostgreSQL 异步连接池最小协议（与 ``asyncpg.Pool`` 原生兼容）。"""

    def acquire(self) -> AbstractAsyncContextManager[PostgresConnection]: ...
    async def close(self) -> None: ...


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso_dt(val: Any) -> datetime:
    """将 ISO 字符串或 datetime 归一为带时区的 UTC ``datetime``（满足 ``asyncpg`` ``TIMESTAMPTZ`` 编解码契约）。"""
    if isinstance(val, datetime):
        return val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str) and val:
        norm = val[:-1] + "+00:00" if val.endswith("Z") else val
        dt = datetime.fromisoformat(norm)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return _utc_now()


def _ts_to_epoch(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return (val.replace(tzinfo=timezone.utc) if val.tzinfo is None else val).timestamp()
    if isinstance(val, str) and val:
        try:
            return datetime.fromisoformat(val[:-1] + "+00:00" if val.endswith("Z") else val).timestamp()
        except ValueError:
            return None
    return None


def _validate_table_prefix(prefix: str) -> str:
    if not isinstance(prefix, str):
        raise ValueError(f"table_prefix must be a string, got {type(prefix).__name__}")
    if prefix == "":
        return ""
    if not _PREFIX_RE.match(prefix):
        raise ValueError(
            f"invalid table_prefix {prefix!r}: must match ^[a-z_][a-z0-9_]{{0,18}}$"
        )
    return prefix


def _sanitize_dsn(dsn: str) -> str:
    try:
        parts = urlsplit(dsn)
    except ValueError:
        return "postgres://redacted"
    if not parts.scheme:
        return "postgres://redacted"
    netloc = parts.hostname or ""
    if parts.port is not None:
        netloc = f"{netloc}:{parts.port}"
    if parts.username:
        netloc = f"{parts.username}@{netloc}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _is_unique_violation(exc: BaseException) -> bool:
    return getattr(exc, "sqlstate", None) == "23505" or type(exc).__name__ in (
        "UniqueViolationError",
        "UniqueViolation",
        "IntegrityError",
    )


def _parse_affected_rows(status: Any) -> int:
    if isinstance(status, int):
        return status
    if isinstance(status, str):
        parts = status.strip().split()
        if parts and parts[-1].isdigit():
            return int(parts[-1])
    return 0


def _decode_json_col(raw: Any, *, field_name: str, source: str) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, (str, bytes, bytearray)):
        try:
            return json.loads(raw)
        except Exception as exc:
            raise CorruptionError(source, 0, detail=f"corrupted json in {field_name}: {exc}") from None
    raise CorruptionError(source, 0, detail=f"unexpected type {type(raw).__name__} for {field_name}")


def _require_nonneg_int(val: Any, *, field_name: str, source: str) -> int:
    if type(val) is not int or val < 0:
        raise CorruptionError(
            source,
            0,
            detail=f"corrupted {field_name}: expected non-negative int, got {val!r} ({type(val).__name__})",
        )
    return val


def _extract_text_preview(msg: Message, *, limit: int = 40) -> str:
    text = "".join(b.text for b in msg.content if isinstance(b, TextBlock))
    folded = " ".join(text.split())
    return folded[:limit] + ("…" if len(folded) > limit else "")


def _repeatable_read_tx(conn: PostgresConnection) -> AbstractAsyncContextManager[Any]:
    try:
        return conn.transaction(isolation="repeatable_read")  # type: ignore[call-arg]
    except TypeError:
        return conn.transaction()


class PostgresMessageStore:
    """基于 PostgreSQL 单事务权威表的 :class:`MessageStore` 实现。"""

    def __init__(
        self,
        backend: "PostgresPersistenceBackend",
        agent_id: str,
        *,
        flush_mode: FlushMode = "write_behind",
        max_queue_size: int = 1024,
        on_poison: Callable[[BaseException], None] | None = None,
    ) -> None:
        self._backend = backend
        self._agent_id = agent_id
        self._source = f"postgres:{backend.dsn_display}/{backend.domain_id}/{agent_id}"
        self._writer: _AsyncBatchWriter[tuple[dict[str, Any], str]] = _AsyncBatchWriter(
            f"PostgresMessageStore({agent_id!r})",
            self._flush_batch,
            max_queue_size=max_queue_size,
            single_item=(flush_mode == "per_record"),
            on_poison=on_poison,
        )

    def set_on_poison(self, callback: Callable[[BaseException], None] | None) -> None:
        self._writer.set_on_poison(callback)

    def commit(self, commit: MessageTreeCommit) -> None:
        self._writer.check_usable()
        self._writer.enqueue(freeze_commit_json(commit))

    async def _flush_batch(self, batch: list[tuple[dict[str, Any], str]]) -> None:
        await self._backend._run_pg(self._apply_commits_tx, batch)

    async def _apply_commits_tx(
        self,
        conn: PostgresConnection,
        batch: list[tuple[dict[str, Any], str]],
    ) -> None:
        t = self._backend._tables
        domain_id = self._backend.domain_id
        agent_id = self._agent_id
        now_dt = _utc_now()

        async with conn.transaction():
            row = await conn.fetchrow(
                f"SELECT current_head_id, message_seq, event_count, last_reply_preview, revision "
                f"FROM {t['message_sessions']} WHERE domain_id = $1 AND agent_id = $2 FOR UPDATE",
                domain_id,
                agent_id,
            )
            if row is None:
                raise StorageMissingError(
                    f"message session {agent_id!r} not initialized in postgres domain {domain_id!r}"
                )
            head: str | None = row[0]
            seq = _require_nonneg_int(row[1], field_name="message_seq", source=self._source)
            event_count = _require_nonneg_int(row[2], field_name="event_count", source=self._source)
            preview: str = str(row[3] or "")
            revision = _require_nonneg_int(row[4], field_name="revision", source=self._source)

            max_seq = await conn.fetchval(
                f"SELECT COALESCE(MAX(insert_seq), 0) FROM {t['messages']} "
                f"WHERE domain_id = $1 AND agent_id = $2",
                domain_id,
                agent_id,
            )
            next_insert_seq = int(max_seq) if max_seq is not None else 0
            need_recompute_preview = False

            for frozen, payload_json in batch:
                for op in frozen.get("ops", []):
                    op_kind = op.get("op")
                    if op_kind == "append":
                        raw_msg = op["message"]
                        msg = from_record(dict(raw_msg))
                        next_insert_seq += 1
                        text_preview = _extract_text_preview(msg)
                        record_json = json.dumps(raw_msg, ensure_ascii=False)
                        created_dt = _parse_iso_dt(msg.timestamp) if msg.timestamp else now_dt
                        try:
                            await conn.execute(
                                f"INSERT INTO {t['messages']} ("
                                f"domain_id, agent_id, msg_id, insert_seq, parent_id, kind, "
                                f"tool_call_id, tool_status, synthetic, turn_end, partial, "
                                f"text_preview, created_at, updated_at, deleted_at, record_json"
                                f") VALUES ("
                                f"$1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, "
                                f"$12, $13, $14, NULL, $15::jsonb)",
                                domain_id,
                                agent_id,
                                msg.id,
                                next_insert_seq,
                                msg.parent_id,
                                msg.kind.value,
                                msg.tool_call_id,
                                msg.tool_status,
                                bool(msg.synthetic),
                                bool(msg.turn_end),
                                bool(msg.partial),
                                text_preview,
                                created_dt,
                                now_dt,
                                record_json,
                            )
                        except Exception as exc:
                            if _is_unique_violation(exc):
                                raise CorruptionError(
                                    self._source, 0, detail=f"duplicate msg_id {msg.id!r}: {exc}"
                                ) from None
                            raise
                        if msg.kind is MessageKind.PROVIDER:
                            preview = extract_provider_preview(msg)
                            need_recompute_preview = False

                    elif op_kind == "update":
                        msg_id = str(op["msg_id"])
                        target = await conn.fetchrow(
                            f"SELECT record_json, kind, deleted_at FROM {t['messages']} "
                            f"WHERE domain_id = $1 AND agent_id = $2 AND msg_id = $3",
                            domain_id,
                            agent_id,
                            msg_id,
                        )
                        if target is not None and target[2] is None:
                            rec = dict(_decode_json_col(target[0], field_name="record_json", source=self._source))
                            rec["content"] = op["content"]
                            updated_msg = from_record(rec)
                            await conn.execute(
                                f"UPDATE {t['messages']} "
                                f"SET record_json = $1::jsonb, text_preview = $2, updated_at = $3 "
                                f"WHERE domain_id = $4 AND agent_id = $5 AND msg_id = $6",
                                json.dumps(rec, ensure_ascii=False),
                                _extract_text_preview(updated_msg),
                                now_dt,
                                domain_id,
                                agent_id,
                                msg_id,
                            )
                            if target[1] == MessageKind.PROVIDER.value:
                                need_recompute_preview = True

                    elif op_kind == "move":
                        msg_id = str(op["msg_id"])
                        new_parent = op.get("parent_id")
                        target = await conn.fetchrow(
                            f"SELECT record_json, deleted_at FROM {t['messages']} "
                            f"WHERE domain_id = $1 AND agent_id = $2 AND msg_id = $3",
                            domain_id,
                            agent_id,
                            msg_id,
                        )
                        if target is not None and target[1] is None:
                            rec = dict(_decode_json_col(target[0], field_name="record_json", source=self._source))
                            rec["parent_id"] = new_parent
                            await conn.execute(
                                f"UPDATE {t['messages']} "
                                f"SET parent_id = $1, record_json = $2::jsonb, updated_at = $3 "
                                f"WHERE domain_id = $4 AND agent_id = $5 AND msg_id = $6",
                                new_parent,
                                json.dumps(rec, ensure_ascii=False),
                                now_dt,
                                domain_id,
                                agent_id,
                                msg_id,
                            )

                    elif op_kind == "tombstone":
                        msg_id = str(op["msg_id"])
                        target = await conn.fetchrow(
                            f"SELECT kind, deleted_at FROM {t['messages']} "
                            f"WHERE domain_id = $1 AND agent_id = $2 AND msg_id = $3",
                            domain_id,
                            agent_id,
                            msg_id,
                        )
                        if target is not None and target[1] is None:
                            await conn.execute(
                                f"UPDATE {t['messages']} SET deleted_at = $1, updated_at = $2 "
                                f"WHERE domain_id = $3 AND agent_id = $4 AND msg_id = $5",
                                now_dt,
                                now_dt,
                                domain_id,
                                agent_id,
                                msg_id,
                            )
                            if target[0] == MessageKind.PROVIDER.value:
                                need_recompute_preview = True
                    else:
                        raise CorruptionError(
                            self._source, 0, detail=f"unknown commit op {op_kind!r}"
                        )

                if "head" in frozen:
                    head = frozen["head"]
                if "message_seq" in frozen and frozen["message_seq"] is not None:
                    seq = max(
                        seq,
                        _require_nonneg_int(
                            frozen["message_seq"], field_name="message_seq", source=self._source
                        ),
                    )
                event_count += 1
                if self._backend.audit_events:
                    await conn.execute(
                        f"INSERT INTO {t['message_events']} ("
                        f"domain_id, agent_id, event_seq, payload_json, created_at"
                        f") VALUES ($1, $2, $3, $4::jsonb, $5)",
                        domain_id,
                        agent_id,
                        event_count,
                        payload_json,
                        now_dt,
                    )

            revision += 1

            if need_recompute_preview:
                latest_row = await conn.fetchrow(
                    f"SELECT text_preview FROM {t['messages']} "
                    f"WHERE domain_id = $1 AND agent_id = $2 AND kind = 'provider' AND deleted_at IS NULL "
                    f"ORDER BY insert_seq DESC, msg_id DESC LIMIT 1",
                    domain_id,
                    agent_id,
                )
                preview = str(latest_row[0]) if latest_row is not None else ""

            await conn.execute(
                f"UPDATE {t['message_sessions']} "
                f"SET current_head_id = $1, message_seq = $2, event_count = $3, "
                f"last_reply_preview = $4, revision = $5, updated_at = $6 "
                f"WHERE domain_id = $7 AND agent_id = $8",
                head,
                seq,
                event_count,
                preview,
                revision,
                now_dt,
                domain_id,
                agent_id,
            )

    def _decode_message_row(
        self, *, idx: int, msg_id: Any, parent_id: Any, record_json: Any
    ) -> Message:
        rec = _decode_json_col(record_json, field_name="record_json", source=self._source)
        try:
            msg = from_record(dict(rec))
        except Exception as exc:
            raise CorruptionError(
                self._source, idx, detail=f"corrupted message {msg_id!r}: {exc}"
            ) from None
        if msg.id != str(msg_id):
            raise CorruptionError(
                self._source,
                idx,
                detail=f"message id mismatch: SQL key {msg_id!r} != record_json id {msg.id!r}",
            )
        if parent_id is not None and not isinstance(parent_id, str):
            raise CorruptionError(
                self._source, idx, detail=f"corrupted parent_id {parent_id!r} for message {msg_id!r}"
            )
        msg.parent_id = parent_id
        return msg

    async def initialize(self) -> None:
        self._writer.check_usable()
        now_dt = _utc_now()

        async def _op(conn: PostgresConnection) -> None:
            try:
                async with conn.transaction():
                    await conn.execute(
                        f"INSERT INTO {self._backend._tables['message_sessions']} ("
                        f"domain_id, agent_id, current_head_id, message_seq, "
                        f"event_count, last_reply_preview, revision, updated_at"
                        f") VALUES ($1, $2, NULL, 0, 0, '', 0, $3)",
                        self._backend.domain_id,
                        self._agent_id,
                        now_dt,
                    )
            except Exception as exc:
                if _is_unique_violation(exc):
                    raise FileExistsError(
                        f"postgres message session already exists for agent {self._agent_id!r}"
                    ) from None
                raise

        await self._backend._run_pg(_op)

    async def purge(self) -> None:
        await self._writer.cancel_pending_for_purge()

        async def _op(conn: PostgresConnection) -> None:
            t = self._backend._tables
            domain_id = self._backend.domain_id
            async with conn.transaction():
                await conn.fetchrow(
                    f"SELECT 1 FROM {t['message_sessions']} "
                    f"WHERE domain_id = $1 AND agent_id = $2 FOR UPDATE",
                    domain_id,
                    self._agent_id,
                )
                await conn.execute(
                    f"DELETE FROM {t['messages']} WHERE domain_id = $1 AND agent_id = $2",
                    domain_id,
                    self._agent_id,
                )
                has_events = await conn.fetchrow(
                    "SELECT 1 FROM information_schema.tables "
                    "WHERE table_schema = current_schema() AND table_name = $1",
                    t["message_events"],
                )
                if has_events is not None:
                    await conn.execute(
                        f"DELETE FROM {t['message_events']} WHERE domain_id = $1 AND agent_id = $2",
                        domain_id,
                        self._agent_id,
                    )
                await conn.execute(
                    f"DELETE FROM {t['message_sessions']} WHERE domain_id = $1 AND agent_id = $2",
                    domain_id,
                    self._agent_id,
                )

        await self._backend._run_pg(_op)

    async def load_tree(self) -> MessageTreeSnapshot:
        await self.flush()

        async def _op(conn: PostgresConnection) -> MessageTreeSnapshot:
            t = self._backend._tables
            domain_id = self._backend.domain_id
            async with _repeatable_read_tx(conn):
                sess = await conn.fetchrow(
                    f"SELECT current_head_id, message_seq FROM {t['message_sessions']} "
                    f"WHERE domain_id = $1 AND agent_id = $2",
                    domain_id,
                    self._agent_id,
                )
                if sess is None:
                    raise StorageMissingError(
                        f"message session {self._agent_id!r} not found in postgres domain {domain_id!r}"
                    )
                head = sess[0]
                if head is not None and not isinstance(head, str):
                    raise CorruptionError(
                        self._source, 0, detail=f"corrupted current_head_id {head!r}"
                    )
                seq = _require_nonneg_int(sess[1], field_name="message_seq", source=self._source)

                rows = await conn.fetch(
                    f"SELECT msg_id, parent_id, record_json FROM {t['messages']} "
                    f"WHERE domain_id = $1 AND agent_id = $2 AND deleted_at IS NULL "
                    f"ORDER BY insert_seq ASC, msg_id ASC",
                    domain_id,
                    self._agent_id,
                )

            messages: dict[str, Message] = {}
            for idx, r in enumerate(rows, start=1):
                msg = self._decode_message_row(
                    idx=idx, msg_id=r[0], parent_id=r[1], record_json=r[2]
                )
                messages[msg.id] = msg
            return validate_tree_snapshot(self._source, messages, head, seq)

        return await self._backend._run_pg(_op)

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
        await self.flush()

        async def _op(conn: PostgresConnection) -> list[Message]:
            t = self._backend._tables
            domain_id = self._backend.domain_id
            async with _repeatable_read_tx(conn):
                sess = await conn.fetchrow(
                    f"SELECT 1 FROM {t['message_sessions']} WHERE domain_id = $1 AND agent_id = $2",
                    domain_id,
                    self._agent_id,
                )
                if sess is None:
                    raise StorageMissingError(
                        f"message session {self._agent_id!r} not found in postgres domain {domain_id!r}"
                    )
                params: list[Any] = [domain_id, self._agent_id]
                clauses = ["domain_id = $1", "agent_id = $2"]
                if not include_deleted:
                    clauses.append("deleted_at IS NULL")
                if after_msg_id is not None:
                    cursor_seq = await conn.fetchval(
                        f"SELECT insert_seq FROM {t['messages']} "
                        f"WHERE domain_id = $1 AND agent_id = $2 AND msg_id = $3",
                        domain_id,
                        self._agent_id,
                        after_msg_id,
                    )
                    if cursor_seq is None:
                        raise KeyError(f"cursor message {after_msg_id!r} not found in {self._agent_id!r}")
                    params.append(int(cursor_seq))
                    clauses.append(f"insert_seq > ${len(params)}")
                if limit == 0:
                    return []

                sql = (
                    f"SELECT msg_id, parent_id, record_json FROM {t['messages']} "
                    f"WHERE {' AND '.join(clauses)} "
                    f"ORDER BY insert_seq ASC, msg_id ASC"
                )
                if limit is not None:
                    params.append(limit)
                    sql += f" LIMIT ${len(params)}"
                if offset > 0:
                    params.append(offset)
                    sql += f" OFFSET ${len(params)}"
                rows = await conn.fetch(sql, *params)

            return [
                self._decode_message_row(idx=idx, msg_id=r[0], parent_id=r[1], record_json=r[2])
                for idx, r in enumerate(rows, start=1)
            ]

        return await self._backend._run_pg(_op)

    async def stat(self) -> AgentStorageSummary:
        if not self._writer.closed:
            await self.flush()

        async def _op(conn: PostgresConnection) -> AgentStorageSummary:
            row = await conn.fetchrow(
                f"SELECT last_reply_preview, updated_at, event_count, revision "
                f"FROM {self._backend._tables['message_sessions']} WHERE domain_id = $1 AND agent_id = $2",
                self._backend.domain_id,
                self._agent_id,
            )
            if row is None:
                raise StorageMissingError(
                    f"message session {self._agent_id!r} not found in postgres domain {self._backend.domain_id!r}"
                )
            event_count = _require_nonneg_int(row[2], field_name="event_count", source=self._source)
            revision = _require_nonneg_int(row[3], field_name="revision", source=self._source)
            return AgentStorageSummary(
                agent_id=self._agent_id,
                last_reply=str(row[0] or ""),
                mtime=_ts_to_epoch(row[1]),
                event_count=event_count,
                revision=str(revision),
            )

        return await self._backend._run_pg(_op)

    async def flush(self) -> None:
        await self._writer.flush()

    async def close(self) -> None:
        await self._writer.close()


class PostgresKvStore:
    """基于 PostgreSQL ``flowing_kv_state`` 表的 :class:`KvStore` 实现。"""

    def __init__(
        self,
        backend: "PostgresPersistenceBackend",
        scope: Literal["agent", "runtime"],
        scope_id: str,
        namespace: str,
        *,
        max_queue_size: int = 1024,
        on_poison: Callable[[BaseException], None] | None = None,
    ) -> None:
        self._backend = backend
        self._scope: Literal["agent", "runtime"] = scope
        self._scope_id = scope_id
        self._namespace = namespace
        self._source = f"postgres:{backend.dsn_display}/{backend.domain_id}/{scope}:{scope_id}/{namespace}"
        self._writer: _AsyncBatchWriter[tuple[Literal["put", "delete"], str, str | None]] = (
            _AsyncBatchWriter(
                f"PostgresKvStore({scope}:{scope_id}/{namespace})",
                self._flush_batch,
                max_queue_size=max_queue_size,
                on_poison=on_poison,
            )
        )

    def set_on_poison(self, callback: Callable[[BaseException], None] | None) -> None:
        self._writer.set_on_poison(callback)

    def put(self, key: str, value: Any) -> None:
        self._writer.check_usable()
        if not isinstance(key, str) or not key:
            raise ValueError(f"kv key must be a non-empty string, got {key!r}")
        self._writer.enqueue(("put", key, freeze_json(value)))

    def delete(self, key: str) -> None:
        self._writer.check_usable()
        if not isinstance(key, str) or not key:
            raise ValueError(f"kv key must be a non-empty string, got {key!r}")
        self._writer.enqueue(("delete", key, None))

    async def _flush_batch(
        self, batch: list[tuple[Literal["put", "delete"], str, str | None]]
    ) -> None:
        await self._backend._run_pg(self._apply_kv_batch_tx, batch)

    async def _apply_kv_batch_tx(
        self,
        conn: PostgresConnection,
        batch: list[tuple[Literal["put", "delete"], str, str | None]],
    ) -> None:
        t = self._backend._tables
        domain_id = self._backend.domain_id
        now_dt = _utc_now()
        async with conn.transaction():
            for op, key, payload_json in batch:
                if op == "put":
                    await conn.execute(
                        f"INSERT INTO {t['kv_state']} ("
                        f"domain_id, scope_type, scope_id, namespace, key, value_json, updated_at"
                        f") VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7) "
                        f"ON CONFLICT (domain_id, scope_type, scope_id, namespace, key) "
                        f"DO UPDATE SET value_json = EXCLUDED.value_json, updated_at = EXCLUDED.updated_at",
                        domain_id,
                        self._scope,
                        self._scope_id,
                        self._namespace,
                        key,
                        payload_json,
                        now_dt,
                    )
                else:
                    await conn.execute(
                        f"DELETE FROM {t['kv_state']} "
                        f"WHERE domain_id = $1 AND scope_type = $2 AND scope_id = $3 "
                        f"AND namespace = $4 AND key = $5",
                        domain_id,
                        self._scope,
                        self._scope_id,
                        self._namespace,
                        key,
                    )

    async def load_all(self) -> dict[str, Any]:
        await self.flush()

        async def _op(conn: PostgresConnection) -> dict[str, Any]:
            rows = await conn.fetch(
                f"SELECT key, value_json FROM {self._backend._tables['kv_state']} "
                f"WHERE domain_id = $1 AND scope_type = $2 AND scope_id = $3 AND namespace = $4",
                self._backend.domain_id,
                self._scope,
                self._scope_id,
                self._namespace,
            )
            return {
                str(r[0]): _decode_json_col(r[1], field_name=f"kv[{r[0]!r}]", source=self._source)
                for r in rows
            }

        return await self._backend._run_pg(_op)

    async def purge(self) -> None:
        await self._writer.cancel_pending_for_purge()

        async def _op(conn: PostgresConnection) -> None:
            async with conn.transaction():
                await conn.execute(
                    f"DELETE FROM {self._backend._tables['kv_state']} "
                    f"WHERE domain_id = $1 AND scope_type = $2 AND scope_id = $3 AND namespace = $4",
                    self._backend.domain_id,
                    self._scope,
                    self._scope_id,
                    self._namespace,
                )

        await self._backend._run_pg(_op)

    async def flush(self) -> None:
        await self._writer.flush()

    async def close(self) -> None:
        await self._writer.close()


class PostgresPersistenceBackend:
    """PostgreSQL 持久化后端（支持 ``asyncpg`` 或自定义 :class:`PostgresPool` 适配器）。"""

    def __init__(
        self,
        dsn: str,
        *,
        name: str = "postgres",
        domain_id: str | None = None,
        table_prefix: str = "",
        audit_events: bool = False,
        min_pool_size: int = 1,
        max_pool_size: int = 10,
        pool: PostgresPool | None = None,
        pool_factory: Callable[[str], Awaitable[PostgresPool]] | None = None,
    ) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("dsn must be a non-empty PostgreSQL connection string")
        self._dsn = dsn
        self._dsn_display = _sanitize_dsn(dsn)
        self._name = name
        self._explicit_domain_id = domain_id is not None
        self._domain_id = domain_id if domain_id is not None else "default"
        self._table_prefix = _validate_table_prefix(table_prefix)
        self._audit_events = bool(audit_events)
        self._min_pool_size = int(min_pool_size)
        self._max_pool_size = int(max_pool_size)
        self._injected_pool = pool
        self._pool_factory = pool_factory

        self._tables = {
            "migrations": f"{self._table_prefix}flowing_schema_migrations",
            "sessions": f"{self._table_prefix}flowing_sessions",
            "message_sessions": f"{self._table_prefix}flowing_message_sessions",
            "messages": f"{self._table_prefix}flowing_messages",
            "kv_state": f"{self._table_prefix}flowing_kv_state",
            "message_events": f"{self._table_prefix}flowing_message_events",
        }

        self._pool: PostgresPool | None = None
        self._owns_pool = False
        self._started = False
        self._closing = False
        self._start_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._inflight: set[asyncio.Task[Any]] = set()
        self._open_handles: weakref.WeakSet[Any] = weakref.WeakSet()

    @property
    def name(self) -> str:
        return self._name

    @property
    def is_persistent(self) -> bool:
        return True

    @property
    def supports_pool(self) -> bool:
        return True

    @property
    def domain_id(self) -> str:
        return self._domain_id

    @property
    def table_prefix(self) -> str:
        return self._table_prefix

    @property
    def audit_events(self) -> bool:
        return self._audit_events

    @property
    def dsn_display(self) -> str:
        return self._dsn_display

    def set_domain_id(self, domain_id: str) -> None:
        if self._started or self._start_task is not None:
            raise RuntimeError("cannot change domain_id after PostgresPersistenceBackend has started")
        if not isinstance(domain_id, str) or not domain_id.strip():
            raise ValueError(f"domain_id must be a non-empty string, got {domain_id!r}")
        if not self._explicit_domain_id:
            self._domain_id = domain_id

    def storage_identity(self) -> str:
        return (
            f"postgres:{quote(self._dsn_display, safe=':/@')}"
            f"#domain={quote(self._domain_id, safe='')}"
            f"#prefix={quote(self._table_prefix, safe='')}"
        )

    async def _run_pg(self, fn: Callable[..., Awaitable[_T]], *args: Any) -> _T:
        if not self._started or self._closing or self._pool is None:
            raise RuntimeError(f"PostgresPersistenceBackend {self._name!r} is not started")
        pool = self._pool

        async def _guarded() -> _T:
            async with pool.acquire() as conn:
                return await fn(conn, *args)

        task = asyncio.create_task(_guarded())
        self._inflight.add(task)

        def _cleanup(t: asyncio.Task[Any]) -> None:
            self._inflight.discard(t)
            if not t.cancelled():
                t.exception()

        task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    async def execute_custom_write(
        self, fn: Callable[[PostgresConnection], Awaitable[_T]]
    ) -> _T:
        """供同库观测组件（如 ``DatabaseLogSink``）复用同一 PostgreSQL 连接池写独立日志表。"""
        return await self._run_pg(fn)

    async def _create_pool(self) -> tuple[PostgresPool, bool]:
        if self._injected_pool is not None:
            return self._injected_pool, False
        if self._pool_factory is not None:
            return await self._pool_factory(self._dsn), True
        try:
            import asyncpg  # type: ignore[import-not-found]
        except ImportError as exc:
            raise ImportError(
                "PostgresPersistenceBackend requires 'asyncpg'; install with: "
                "pip install 'flowing-agent[postgres]'"
            ) from exc
        pool = await asyncpg.create_pool(
            dsn=self._dsn,
            min_size=self._min_pool_size,
            max_size=self._max_pool_size,
        )
        return pool, True

    async def _migrate(self, conn: PostgresConnection) -> None:
        t = self._tables
        p = self._table_prefix
        async with conn.transaction():
            await conn.execute(
                f"CREATE TABLE IF NOT EXISTS {t['migrations']} ("
                f"version INTEGER PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL)"
            )
            ver = await conn.fetchval(f"SELECT MAX(version) FROM {t['migrations']}")
            current_ver = int(ver) if ver is not None else 0
            if current_ver > POSTGRES_SCHEMA_VERSION:
                raise FormatVersionError(
                    self._dsn_display,
                    current_ver,
                    POSTGRES_SCHEMA_VERSION,
                    detail=f"unsupported postgres schema version {current_ver} (max supported {POSTGRES_SCHEMA_VERSION})",
                )

            await conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {t['sessions']} (
                    domain_id           TEXT NOT NULL,
                    agent_id            TEXT NOT NULL,
                    agent_type          TEXT NOT NULL,
                    parent_agent_id     TEXT NOT NULL,
                    created_at          TIMESTAMPTZ NOT NULL,
                    args_json           JSONB NOT NULL,
                    persistence_json    JSONB NOT NULL,
                    status              TEXT NOT NULL,
                    updated_at          TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (domain_id, agent_id)
                )
                """
            )
            await conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {t['message_sessions']} (
                    domain_id           TEXT NOT NULL,
                    agent_id            TEXT NOT NULL,
                    current_head_id     TEXT,
                    message_seq         BIGINT NOT NULL DEFAULT 0,
                    event_count         BIGINT NOT NULL DEFAULT 0,
                    last_reply_preview  TEXT NOT NULL DEFAULT '',
                    revision            BIGINT NOT NULL DEFAULT 0,
                    updated_at          TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (domain_id, agent_id)
                )
                """
            )
            await conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {t['messages']} (
                    domain_id     TEXT NOT NULL,
                    agent_id      TEXT NOT NULL,
                    msg_id        TEXT NOT NULL,
                    insert_seq    BIGINT NOT NULL,
                    parent_id     TEXT,
                    kind          TEXT NOT NULL,
                    tool_call_id  TEXT,
                    tool_status   TEXT,
                    synthetic     BOOLEAN NOT NULL DEFAULT FALSE,
                    turn_end      BOOLEAN NOT NULL DEFAULT FALSE,
                    partial       BOOLEAN NOT NULL DEFAULT FALSE,
                    text_preview  TEXT NOT NULL DEFAULT '',
                    created_at    TIMESTAMPTZ NOT NULL,
                    updated_at    TIMESTAMPTZ NOT NULL,
                    deleted_at    TIMESTAMPTZ,
                    record_json   JSONB NOT NULL,
                    PRIMARY KEY (domain_id, agent_id, msg_id),
                    UNIQUE (domain_id, agent_id, insert_seq)
                )
                """
            )
            await conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {t['kv_state']} (
                    domain_id     TEXT NOT NULL,
                    scope_type    TEXT NOT NULL,
                    scope_id      TEXT NOT NULL,
                    namespace     TEXT NOT NULL,
                    key           TEXT NOT NULL,
                    value_json    JSONB NOT NULL,
                    updated_at    TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (domain_id, scope_type, scope_id, namespace, key)
                )
                """
            )
            if self._audit_events:
                await conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t['message_events']} (
                        domain_id     TEXT NOT NULL,
                        agent_id      TEXT NOT NULL,
                        event_seq     BIGINT NOT NULL,
                        payload_json  JSONB NOT NULL,
                        created_at    TIMESTAMPTZ NOT NULL,
                        PRIMARY KEY (domain_id, agent_id, event_seq)
                    )
                    """
                )

            for idx_sql in (
                f"CREATE INDEX IF NOT EXISTS idx_{p}flowing_sessions_parent ON {t['sessions']} (domain_id, parent_agent_id, status)",
                f"CREATE INDEX IF NOT EXISTS idx_{p}flowing_sessions_status ON {t['sessions']} (domain_id, status, updated_at DESC)",
                f"CREATE INDEX IF NOT EXISTS idx_{p}flowing_messages_parent ON {t['messages']} (domain_id, agent_id, parent_id)",
                f"CREATE INDEX IF NOT EXISTS idx_{p}flowing_messages_alive ON {t['messages']} (domain_id, agent_id, deleted_at, insert_seq)",
                f"CREATE INDEX IF NOT EXISTS idx_{p}flowing_messages_kind ON {t['messages']} (domain_id, agent_id, kind, deleted_at, insert_seq DESC)",
                f"CREATE INDEX IF NOT EXISTS idx_{p}flowing_messages_tool ON {t['messages']} (domain_id, agent_id, tool_call_id)",
            ):
                await conn.execute(idx_sql)

            if current_ver < POSTGRES_SCHEMA_VERSION:
                await conn.execute(
                    f"INSERT INTO {t['migrations']} (version, applied_at) "
                    f"VALUES ($1, $2) ON CONFLICT (version) DO NOTHING",
                    POSTGRES_SCHEMA_VERSION,
                    _utc_now(),
                )

    async def start(self) -> None:
        if self._closing:
            raise RuntimeError(f"PostgresPersistenceBackend {self._name!r} is closing")
        if self._started:
            return
        if self._start_task is not None:
            await asyncio.shield(self._start_task)
            return

        async def _do_start() -> None:
            pool, owns = await self._create_pool()
            try:
                async with pool.acquire() as conn:
                    await self._migrate(conn)
            except BaseException:
                if owns:
                    await pool.close()
                raise
            self._pool = pool
            self._owns_pool = owns
            self._started = True

        self._start_task = asyncio.create_task(_do_start())
        try:
            await asyncio.shield(self._start_task)
        finally:
            if self._start_task is not None and self._start_task.done() and not self._started:
                self._start_task = None

    async def close(self) -> None:
        if self._close_task is not None:
            await asyncio.shield(self._close_task)
            return
        if not self._started and self._start_task is None:
            return
        self._close_task = asyncio.create_task(self._do_close())
        try:
            await asyncio.shield(self._close_task)
        finally:
            if self._close_task is not None and self._close_task.done():
                self._close_task = None

    async def _do_close(self) -> None:
        start_task = self._start_task
        if start_task is not None and not start_task.done():
            try:
                await asyncio.shield(start_task)
            except BaseException:
                pass
        if not self._started:
            self._start_task = None
            return

        handles = list(self._open_handles)
        if handles:
            await asyncio.gather(*(h.close() for h in handles), return_exceptions=True)

        self._closing = True
        while self._inflight:
            await asyncio.gather(*list(self._inflight), return_exceptions=True)

        pool, owns = self._pool, self._owns_pool
        self._pool = None
        self._owns_pool = False
        self._started = False
        self._closing = False
        self._start_task = None
        if pool is not None and owns:
            await pool.close()

    def open_message_store(
        self,
        agent_id: str,
        *,
        location: Mapping[str, Any] = {},
        flush_mode: FlushMode = "write_behind",
    ) -> MessageStore:
        del location
        store = PostgresMessageStore(self, agent_id, flush_mode=flush_mode)
        self._open_handles.add(store)
        return store

    def open_kv_store(
        self,
        scope: Literal["agent", "runtime"],
        scope_id: str,
        namespace: str,
        *,
        location: Mapping[str, Any] = {},
    ) -> KvStore:
        del location
        store = PostgresKvStore(self, scope, "runtime" if scope == "runtime" else scope_id, namespace)
        self._open_handles.add(store)
        return store

    @staticmethod
    def _encode_persistence_blob(entry: AgentPoolEntry) -> str:
        return json.dumps(
            {
                "persistence": entry.persistence.to_dict(),
                "named_states": dict(entry.named_states),
                "backend_identities": dict(entry.backend_identities),
                "location": dict(entry.location),
            },
            ensure_ascii=False,
        )

    @staticmethod
    def _row_to_pool_entry(row: Any, source: str) -> AgentPoolEntry:
        agent_id, agent_type, parent_agent_id, created_at, args_raw, pblob_raw, status = (
            row[0], row[1], row[2], row[3], row[4], row[5], row[6]
        )
        if status not in VALID_POOL_STATUSES:
            raise CorruptionError(source, 0, detail=f"invalid pool status {status!r} for {agent_id!r}")
        args = _decode_json_col(args_raw, field_name="args_json", source=source)
        pblob = _decode_json_col(pblob_raw, field_name="persistence_json", source=source)
        if not isinstance(args, dict) or not isinstance(pblob, dict):
            raise CorruptionError(source, 0, detail=f"session json columns must be objects for {agent_id!r}")
        try:
            return AgentPoolEntry(
                agent_id=str(agent_id),
                agent_type=str(agent_type),
                parent_agent_id=str(parent_agent_id),
                created_at=created_at.isoformat() if isinstance(created_at, datetime) else str(created_at),
                args=args,
                persistence=PersistencePolicy.from_dict(pblob.get("persistence", {})),
                status=status,
                named_states={str(k): str(v) for k, v in dict(pblob.get("named_states", {})).items()},
                backend_identities={str(k): str(v) for k, v in dict(pblob.get("backend_identities", {})).items()},
                location=dict(pblob.get("location", {})),
            )
        except Exception as exc:
            raise CorruptionError(source, 0, detail=f"corrupted session row for {agent_id!r}: {exc}") from None

    async def reserve_agent_entry(self, entry: AgentPoolEntry) -> None:
        args_json, pblob = freeze_json(entry.args), self._encode_persistence_blob(entry)
        created_dt, now_dt = _parse_iso_dt(entry.created_at), _utc_now()

        async def _op(conn: PostgresConnection) -> None:
            try:
                async with conn.transaction():
                    await conn.execute(
                        f"INSERT INTO {self._tables['sessions']} ("
                        f"domain_id, agent_id, agent_type, parent_agent_id, created_at, "
                        f"args_json, persistence_json, status, updated_at"
                        f") VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7::jsonb, 'creating', $8)",
                        self._domain_id, entry.agent_id, entry.agent_type, entry.parent_agent_id,
                        created_dt, args_json, pblob, now_dt,
                    )
            except Exception as exc:
                if _is_unique_violation(exc):
                    raise ValueError(f"agent_id {entry.agent_id!r} already exists (or was archived) in pool") from None
                raise

        await self._run_pg(_op)

    async def update_creating_entry(self, entry: AgentPoolEntry) -> None:
        args_json, pblob, now_dt = freeze_json(entry.args), self._encode_persistence_blob(entry), _utc_now()

        async def _op(conn: PostgresConnection) -> None:
            async with conn.transaction():
                status = await conn.execute(
                    f"UPDATE {self._tables['sessions']} SET args_json = $1::jsonb, persistence_json = $2::jsonb, updated_at = $3 "
                    f"WHERE domain_id = $4 AND agent_id = $5 AND status = 'creating'",
                    args_json, pblob, now_dt, self._domain_id, entry.agent_id,
                )
                if _parse_affected_rows(status) != 1:
                    raise KeyError(f"cannot update creating agent {entry.agent_id!r}: not found in 'creating' state")

        await self._run_pg(_op)

    async def publish_agent_entry(self, agent_id: str, entry: AgentPoolEntry | None = None) -> None:
        now_dt = _utc_now()
        created_dt = _parse_iso_dt(entry.created_at) if entry is not None else None
        args_json = freeze_json(entry.args) if entry is not None else None
        pblob = self._encode_persistence_blob(entry) if entry is not None else None

        async def _op(conn: PostgresConnection) -> None:
            async with conn.transaction():
                if entry is not None:
                    status = await conn.execute(
                        f"UPDATE {self._tables['sessions']} "
                        f"SET agent_type = $1, parent_agent_id = $2, created_at = $3, "
                        f"args_json = $4::jsonb, persistence_json = $5::jsonb, status = 'active', updated_at = $6 "
                        f"WHERE domain_id = $7 AND agent_id = $8 AND status = 'creating'",
                        entry.agent_type, entry.parent_agent_id, created_dt,
                        args_json, pblob, now_dt, self._domain_id, agent_id,
                    )
                else:
                    status = await conn.execute(
                        f"UPDATE {self._tables['sessions']} SET status = 'active', updated_at = $1 "
                        f"WHERE domain_id = $2 AND agent_id = $3 AND status = 'creating'",
                        now_dt, self._domain_id, agent_id,
                    )
                if _parse_affected_rows(status) != 1:
                    raise KeyError(f"cannot publish agent {agent_id!r}: not found in 'creating' state")

        await self._run_pg(_op)

    async def abort_creating_entry(self, agent_id: str) -> None:
        async def _op(conn: PostgresConnection) -> None:
            async with conn.transaction():
                await conn.execute(
                    f"DELETE FROM {self._tables['sessions']} "
                    f"WHERE domain_id = $1 AND agent_id = $2 AND status = 'creating'",
                    self._domain_id, agent_id,
                )

        await self._run_pg(_op)

    async def update_agent_entry(self, entry: AgentPoolEntry) -> None:
        args_json, pblob, now_dt = freeze_json(entry.args), self._encode_persistence_blob(entry), _utc_now()

        async def _op(conn: PostgresConnection) -> None:
            async with conn.transaction():
                status = await conn.execute(
                    f"UPDATE {self._tables['sessions']} "
                    f"SET agent_type = $1, parent_agent_id = $2, args_json = $3::jsonb, "
                    f"persistence_json = $4::jsonb, updated_at = $5 "
                    f"WHERE domain_id = $6 AND agent_id = $7 AND status = 'active'",
                    entry.agent_type, entry.parent_agent_id, args_json, pblob, now_dt,
                    self._domain_id, entry.agent_id,
                )
                if _parse_affected_rows(status) != 1:
                    raise KeyError(f"cannot update agent {entry.agent_id!r}: not found in 'active' state")

        await self._run_pg(_op)

    async def archive_agent_entry(self, agent_id: str) -> None:
        now_dt = _utc_now()

        async def _op(conn: PostgresConnection) -> None:
            async with conn.transaction():
                await conn.execute(
                    f"UPDATE {self._tables['sessions']} SET status = 'archived', updated_at = $1 "
                    f"WHERE domain_id = $2 AND agent_id = $3",
                    now_dt, self._domain_id, agent_id,
                )

        await self._run_pg(_op)

    async def list_agent_pool(self) -> tuple[dict[str, AgentPoolEntry], list[AgentPoolEntry]]:
        source = self.storage_identity()

        async def _op(conn: PostgresConnection) -> tuple[dict[str, AgentPoolEntry], list[AgentPoolEntry]]:
            rows = await conn.fetch(
                f"SELECT agent_id, agent_type, parent_agent_id, created_at, args_json, persistence_json, status "
                f"FROM {self._tables['sessions']} WHERE domain_id = $1 AND status != 'archived' "
                f"ORDER BY created_at ASC, agent_id ASC",
                self._domain_id,
            )
            active: dict[str, AgentPoolEntry] = {}
            creating: list[AgentPoolEntry] = []
            for row in rows:
                entry = self._row_to_pool_entry(row, source)
                if entry.status == "active":
                    active[entry.agent_id] = entry
                else:
                    creating.append(entry)
            return active, creating

        return await self._run_pg(_op)
