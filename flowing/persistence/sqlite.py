"""``flowing.persistence.sqlite`` —— SQLite 持久化后端与权威表存储实现。

基于 Python 标准库 ``sqlite3``（零第三方依赖），通过每后端独占单线程执行器
（``ThreadPoolExecutor(max_workers=1)``）串行化连接访问并开启 WAL 模式，兼顾
事件循环零阻塞、进程内无写锁竞争与取消安全的关闭语义。

实现设计文档 §5.4 的 4 张核心权威表（均以 ``domain_id`` 作为主键第一列，天然支持
多项目共享同一数据库文件零撞键），并支持可选 ``table_prefix`` 与 ``audit_events``
审计事件表：

- ``<prefix>flowing_schema_migrations``：数据库 Schema 版本记录表
- ``<prefix>flowing_sessions``：Agent 池身份与路由表（``creating`` / ``active`` / ``archived``）
- ``<prefix>flowing_message_sessions``：消息会话根表（``current_head_id`` / ``message_seq`` / ``last_reply_preview`` / ``revision``）
- ``<prefix>flowing_messages``：聊天记录当前态权威表（含索引列 + 完整 ``record_json`` + ``insert_seq`` 稳定序）
- ``<prefix>flowing_kv_state``：KV 状态表（``domain_id`` / ``scope_type`` / ``scope_id`` / ``namespace`` / ``key``）
- ``<prefix>flowing_message_events``（仅当 ``audit_events=True`` 时创建）：不可变提交审计日志表
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, Literal, TypeVar
from urllib.parse import quote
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

SQLITE_SCHEMA_VERSION: int = 1
"""当前 SQLite 权威表 Schema 版本号（独立于文件容器版本与记录载荷版本）。"""

_PREFIX_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_T = TypeVar("_T")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _iso_to_epoch(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        normalized = ts[:-1] + "+00:00" if ts.endswith("Z") else ts
        return datetime.fromisoformat(normalized).timestamp()
    except ValueError:
        return None


def _validate_table_prefix(prefix: str) -> str:
    if not isinstance(prefix, str):
        raise ValueError(f"table_prefix must be a string, got {type(prefix).__name__}")
    if prefix == "":
        return ""
    if not _PREFIX_RE.match(prefix):
        raise ValueError(
            f"invalid table_prefix {prefix!r}: must match ^[A-Za-z_][A-Za-z0-9_]*$"
        )
    return prefix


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


def _normalize_db_path(
    path: str | Path,
    *,
    project_root: Path | None = None,
) -> tuple[str, Path | None]:
    """解析数据库路径：支持 ``':memory:'``、普通文件路径及 ``@/`` 项目相对前缀。"""
    raw = str(path)
    if raw == ":memory:":
        return ":memory:", None
    if raw.startswith("@/"):
        from flowing.paths import resolve_path

        root = project_root
        if root is None:
            from flowing.runtime import _current_project_root

            root = _current_project_root.get()
        if root is None:
            raise ValueError(
                f"cannot resolve '@/' sqlite path {raw!r} without project_root "
                "(pass project_root=... or register backend on a Runtime)"
            )
        resolved = resolve_path(raw, project_root=root).resolve()
        return str(resolved), resolved
    resolved = Path(path).expanduser().resolve()
    return str(resolved), resolved


class SqliteMessageStore:
    """基于 SQLite 单事务权威表的 :class:`MessageStore` 实现。"""

    def __init__(
        self,
        backend: "SqlitePersistenceBackend",
        agent_id: str,
        *,
        flush_mode: FlushMode = "write_behind",
        max_queue_size: int = 1024,
        on_poison: Callable[[BaseException], None] | None = None,
    ) -> None:
        self._backend = backend
        self._agent_id = agent_id
        self._source = f"sqlite:{backend.db_display}/{backend.domain_id}/{agent_id}"
        self._writer: _AsyncBatchWriter[tuple[dict[str, Any], str]] = _AsyncBatchWriter(
            f"SqliteMessageStore({agent_id!r})",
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
        await self._backend._run_db(self._apply_commits_sync, self._agent_id, batch)

    def _apply_commits_sync(
        self,
        conn: sqlite3.Connection,
        agent_id: str,
        batch: list[tuple[dict[str, Any], str]],
    ) -> None:
        t = self._backend._tables
        domain_id = self._backend.domain_id
        now = _utc_now_iso()
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                f"SELECT current_head_id, message_seq, event_count, last_reply_preview, revision "
                f"FROM {t['message_sessions']} WHERE domain_id = ? AND agent_id = ?",
                (domain_id, agent_id),
            ).fetchone()
            if row is None:
                raise StorageMissingError(
                    f"message session {agent_id!r} not initialized in sqlite domain {domain_id!r}"
                )
            head: str | None = row[0]
            seq = _require_nonneg_int(row[1], field_name="message_seq", source=self._source)
            event_count = _require_nonneg_int(row[2], field_name="event_count", source=self._source)
            preview: str = str(row[3])
            revision = _require_nonneg_int(row[4], field_name="revision", source=self._source)

            max_seq_row = conn.execute(
                f"SELECT COALESCE(MAX(insert_seq), 0) FROM {t['messages']} "
                f"WHERE domain_id = ? AND agent_id = ?",
                (domain_id, agent_id),
            ).fetchone()
            next_insert_seq = int(max_seq_row[0]) if max_seq_row is not None else 0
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
                        created_ts = (
                            msg.timestamp.isoformat()
                            if isinstance(msg.timestamp, datetime)
                            else (str(msg.timestamp) if msg.timestamp else now)
                        )
                        try:
                            conn.execute(
                                f"INSERT INTO {t['messages']} ("
                                f"domain_id, agent_id, msg_id, insert_seq, parent_id, kind, "
                                f"tool_call_id, tool_status, synthetic, turn_end, partial, "
                                f"text_preview, created_at, updated_at, deleted_at, record_json"
                                f") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)",
                                (
                                    domain_id,
                                    agent_id,
                                    msg.id,
                                    next_insert_seq,
                                    msg.parent_id,
                                    msg.kind.value,
                                    msg.tool_call_id,
                                    msg.tool_status,
                                    1 if msg.synthetic else 0,
                                    1 if msg.turn_end else 0,
                                    1 if msg.partial else 0,
                                    text_preview,
                                    created_ts,
                                    now,
                                    record_json,
                                ),
                            )
                        except sqlite3.IntegrityError as exc:
                            raise CorruptionError(
                                self._source,
                                0,
                                detail=f"duplicate msg_id {msg.id!r}: {exc}",
                            ) from None
                        if msg.kind is MessageKind.PROVIDER:
                            preview = extract_provider_preview(msg)
                            need_recompute_preview = False

                    elif op_kind == "update":
                        msg_id = str(op["msg_id"])
                        target = conn.execute(
                            f"SELECT record_json, kind, deleted_at FROM {t['messages']} "
                            f"WHERE domain_id = ? AND agent_id = ? AND msg_id = ?",
                            (domain_id, agent_id, msg_id),
                        ).fetchone()
                        if target is not None and target[2] is None:
                            rec = json.loads(target[0])
                            rec["content"] = op["content"]
                            updated_msg = from_record(rec)
                            conn.execute(
                                f"UPDATE {t['messages']} SET record_json = ?, text_preview = ?, updated_at = ? "
                                f"WHERE domain_id = ? AND agent_id = ? AND msg_id = ?",
                                (
                                    json.dumps(rec, ensure_ascii=False),
                                    _extract_text_preview(updated_msg),
                                    now,
                                    domain_id,
                                    agent_id,
                                    msg_id,
                                ),
                            )
                            if target[1] == MessageKind.PROVIDER.value:
                                need_recompute_preview = True

                    elif op_kind == "move":
                        msg_id = str(op["msg_id"])
                        new_parent = op.get("parent_id")
                        target = conn.execute(
                            f"SELECT record_json, deleted_at FROM {t['messages']} "
                            f"WHERE domain_id = ? AND agent_id = ? AND msg_id = ?",
                            (domain_id, agent_id, msg_id),
                        ).fetchone()
                        if target is not None and target[1] is None:
                            rec = json.loads(target[0])
                            rec["parent_id"] = new_parent
                            conn.execute(
                                f"UPDATE {t['messages']} SET parent_id = ?, record_json = ?, updated_at = ? "
                                f"WHERE domain_id = ? AND agent_id = ? AND msg_id = ?",
                                (
                                    new_parent,
                                    json.dumps(rec, ensure_ascii=False),
                                    now,
                                    domain_id,
                                    agent_id,
                                    msg_id,
                                ),
                            )

                    elif op_kind == "tombstone":
                        msg_id = str(op["msg_id"])
                        target = conn.execute(
                            f"SELECT kind, deleted_at FROM {t['messages']} "
                            f"WHERE domain_id = ? AND agent_id = ? AND msg_id = ?",
                            (domain_id, agent_id, msg_id),
                        ).fetchone()
                        if target is not None and target[1] is None:
                            conn.execute(
                                f"UPDATE {t['messages']} SET deleted_at = ?, updated_at = ? "
                                f"WHERE domain_id = ? AND agent_id = ? AND msg_id = ?",
                                (now, now, domain_id, agent_id, msg_id),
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
                    conn.execute(
                        f"INSERT INTO {t['message_events']} ("
                        f"domain_id, agent_id, event_seq, payload_json, created_at"
                        f") VALUES (?, ?, ?, ?, ?)",
                        (domain_id, agent_id, event_count, payload_json, now),
                    )

            revision += 1

            if need_recompute_preview:
                latest_row = conn.execute(
                    f"SELECT text_preview FROM {t['messages']} "
                    f"WHERE domain_id = ? AND agent_id = ? AND kind = 'provider' AND deleted_at IS NULL "
                    f"ORDER BY insert_seq DESC, msg_id DESC LIMIT 1",
                    (domain_id, agent_id),
                ).fetchone()
                preview = str(latest_row[0]) if latest_row is not None else ""

            conn.execute(
                f"UPDATE {t['message_sessions']} "
                f"SET current_head_id = ?, message_seq = ?, event_count = ?, "
                f"last_reply_preview = ?, revision = ?, updated_at = ? "
                f"WHERE domain_id = ? AND agent_id = ?",
                (head, seq, event_count, preview, revision, now, domain_id, agent_id),
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    async def initialize(self) -> None:
        self._writer.check_usable()

        def _op(conn: sqlite3.Connection) -> None:
            t = self._backend._tables
            now = _utc_now_iso()
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    f"INSERT INTO {t['message_sessions']} ("
                    f"domain_id, agent_id, current_head_id, message_seq, "
                    f"event_count, last_reply_preview, revision, updated_at"
                    f") VALUES (?, ?, NULL, 0, 0, '', 0, ?)",
                    (self._backend.domain_id, self._agent_id, now),
                )
                conn.execute("COMMIT")
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK")
                raise FileExistsError(
                    f"sqlite message session already exists for agent {self._agent_id!r}"
                ) from None
            except BaseException:
                conn.execute("ROLLBACK")
                raise

        await self._backend._run_db(_op)

    async def purge(self) -> None:
        await self._writer.cancel_pending_for_purge()

        def _op(conn: sqlite3.Connection) -> None:
            t = self._backend._tables
            domain_id = self._backend.domain_id
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    f"DELETE FROM {t['messages']} WHERE domain_id = ? AND agent_id = ?",
                    (domain_id, self._agent_id),
                )
                has_events = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                    (t["message_events"],),
                ).fetchone()
                if has_events is not None:
                    conn.execute(
                        f"DELETE FROM {t['message_events']} WHERE domain_id = ? AND agent_id = ?",
                        (domain_id, self._agent_id),
                    )
                conn.execute(
                    f"DELETE FROM {t['message_sessions']} WHERE domain_id = ? AND agent_id = ?",
                    (domain_id, self._agent_id),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

        await self._backend._run_db(_op)

    def _decode_message_row(
        self, *, idx: int, msg_id: Any, parent_id: Any, record_json: Any
    ) -> Message:
        try:
            rec = json.loads(record_json)
            msg = from_record(rec)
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

    async def load_tree(self) -> MessageTreeSnapshot:
        await self.flush()

        def _op(conn: sqlite3.Connection) -> MessageTreeSnapshot:
            t = self._backend._tables
            domain_id = self._backend.domain_id
            conn.execute("BEGIN DEFERRED")
            try:
                sess = conn.execute(
                    f"SELECT current_head_id, message_seq FROM {t['message_sessions']} "
                    f"WHERE domain_id = ? AND agent_id = ?",
                    (domain_id, self._agent_id),
                ).fetchone()
                if sess is None:
                    raise StorageMissingError(
                        f"message session {self._agent_id!r} not found in sqlite domain {domain_id!r}"
                    )
                head = sess[0]
                if head is not None and not isinstance(head, str):
                    raise CorruptionError(
                        self._source, 0, detail=f"corrupted current_head_id {head!r}"
                    )
                seq = _require_nonneg_int(sess[1], field_name="message_seq", source=self._source)

                rows = conn.execute(
                    f"SELECT msg_id, parent_id, record_json FROM {t['messages']} "
                    f"WHERE domain_id = ? AND agent_id = ? AND deleted_at IS NULL "
                    f"ORDER BY insert_seq ASC, msg_id ASC",
                    (domain_id, self._agent_id),
                ).fetchall()
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

            messages: dict[str, Message] = {}
            for idx, (msg_id, parent_id, record_json) in enumerate(rows, start=1):
                msg = self._decode_message_row(
                    idx=idx, msg_id=msg_id, parent_id=parent_id, record_json=record_json
                )
                messages[msg.id] = msg
            return validate_tree_snapshot(self._source, messages, head, seq)

        return await self._backend._run_db(_op)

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

        def _op(conn: sqlite3.Connection) -> list[Message]:
            t = self._backend._tables
            domain_id = self._backend.domain_id
            conn.execute("BEGIN DEFERRED")
            try:
                sess = conn.execute(
                    f"SELECT 1 FROM {t['message_sessions']} WHERE domain_id = ? AND agent_id = ?",
                    (domain_id, self._agent_id),
                ).fetchone()
                if sess is None:
                    raise StorageMissingError(
                        f"message session {self._agent_id!r} not found in sqlite domain {domain_id!r}"
                    )
                clauses = ["domain_id = ?", "agent_id = ?"]
                params: list[Any] = [domain_id, self._agent_id]
                if not include_deleted:
                    clauses.append("deleted_at IS NULL")
                if after_msg_id is not None:
                    cur_row = conn.execute(
                        f"SELECT insert_seq FROM {t['messages']} "
                        f"WHERE domain_id = ? AND agent_id = ? AND msg_id = ?",
                        (domain_id, self._agent_id, after_msg_id),
                    ).fetchone()
                    if cur_row is None:
                        raise KeyError(f"cursor message {after_msg_id!r} not found in {self._agent_id!r}")
                    clauses.append("insert_seq > ?")
                    params.append(int(cur_row[0]))
                if limit == 0:
                    conn.execute("COMMIT")
                    return []
                sql = (
                    f"SELECT msg_id, parent_id, record_json FROM {t['messages']} "
                    f"WHERE {' AND '.join(clauses)} "
                    f"ORDER BY insert_seq ASC, msg_id ASC "
                )
                if limit is not None:
                    sql += "LIMIT ? OFFSET ?"
                    params.extend([limit, offset])
                elif offset > 0:
                    sql += "LIMIT -1 OFFSET ?"
                    params.append(offset)
                rows = conn.execute(sql, params).fetchall()
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

            return [
                self._decode_message_row(
                    idx=idx, msg_id=msg_id, parent_id=parent_id, record_json=record_json
                )
                for idx, (msg_id, parent_id, record_json) in enumerate(rows, start=1)
            ]

        return await self._backend._run_db(_op)

    async def stat(self) -> AgentStorageSummary:
        if not self._writer.closed:
            await self.flush()

        def _op(conn: sqlite3.Connection) -> AgentStorageSummary:
            t = self._backend._tables
            domain_id = self._backend.domain_id
            row = conn.execute(
                f"SELECT last_reply_preview, updated_at, event_count, revision "
                f"FROM {t['message_sessions']} WHERE domain_id = ? AND agent_id = ?",
                (domain_id, self._agent_id),
            ).fetchone()
            if row is None:
                raise StorageMissingError(
                    f"message session {self._agent_id!r} not found in sqlite domain {domain_id!r}"
                )
            event_count = _require_nonneg_int(row[2], field_name="event_count", source=self._source)
            revision = _require_nonneg_int(row[3], field_name="revision", source=self._source)
            return AgentStorageSummary(
                agent_id=self._agent_id,
                last_reply=str(row[0] or ""),
                mtime=_iso_to_epoch(row[1]),
                event_count=event_count,
                revision=str(revision),
            )

        return await self._backend._run_db(_op)

    async def flush(self) -> None:
        await self._writer.flush()

    async def close(self) -> None:
        await self._writer.close()


class SqliteKvStore:
    """基于 SQLite ``flowing_kv_state`` 表的 :class:`KvStore` 实现。"""

    def __init__(
        self,
        backend: "SqlitePersistenceBackend",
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
        self._source = f"sqlite:{backend.db_display}/{backend.domain_id}/{scope}:{scope_id}/{namespace}"
        self._writer: _AsyncBatchWriter[tuple[Literal["put", "delete"], str, str | None]] = (
            _AsyncBatchWriter(
                f"SqliteKvStore({scope}:{scope_id}/{namespace})",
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
        await self._backend._run_db(self._apply_kv_batch_sync, batch)

    def _apply_kv_batch_sync(
        self,
        conn: sqlite3.Connection,
        batch: list[tuple[Literal["put", "delete"], str, str | None]],
    ) -> None:
        t = self._backend._tables
        domain_id = self._backend.domain_id
        now = _utc_now_iso()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for op, key, payload_json in batch:
                if op == "put":
                    conn.execute(
                        f"INSERT INTO {t['kv_state']} ("
                        f"domain_id, scope_type, scope_id, namespace, key, value_json, updated_at"
                        f") VALUES (?, ?, ?, ?, ?, ?, ?) "
                        f"ON CONFLICT(domain_id, scope_type, scope_id, namespace, key) "
                        f"DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
                        (domain_id, self._scope, self._scope_id, self._namespace, key, payload_json, now),
                    )
                else:
                    conn.execute(
                        f"DELETE FROM {t['kv_state']} "
                        f"WHERE domain_id = ? AND scope_type = ? AND scope_id = ? "
                        f"AND namespace = ? AND key = ?",
                        (domain_id, self._scope, self._scope_id, self._namespace, key),
                    )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    async def load_all(self) -> dict[str, Any]:
        await self.flush()

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            t = self._backend._tables
            rows = conn.execute(
                f"SELECT key, value_json FROM {t['kv_state']} "
                f"WHERE domain_id = ? AND scope_type = ? AND scope_id = ? AND namespace = ?",
                (self._backend.domain_id, self._scope, self._scope_id, self._namespace),
            ).fetchall()
            out: dict[str, Any] = {}
            for idx, (k, raw) in enumerate(rows, start=1):
                try:
                    out[str(k)] = json.loads(raw)
                except Exception as exc:
                    raise CorruptionError(
                        self._source, idx, detail=f"corrupted kv value for {k!r}: {exc}"
                    ) from None
            return out

        return await self._backend._run_db(_op)

    async def purge(self) -> None:
        await self._writer.cancel_pending_for_purge()

        def _op(conn: sqlite3.Connection) -> None:
            t = self._backend._tables
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    f"DELETE FROM {t['kv_state']} "
                    f"WHERE domain_id = ? AND scope_type = ? AND scope_id = ? AND namespace = ?",
                    (self._backend.domain_id, self._scope, self._scope_id, self._namespace),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

        await self._backend._run_db(_op)

    async def flush(self) -> None:
        await self._writer.flush()

    async def close(self) -> None:
        await self._writer.close()


class SqlitePersistenceBackend:
    """SQLite 持久化后端（支持消息树、KV 状态与 Agent 池注册表，多 ``domain_id`` 共库隔离）。"""

    def __init__(
        self,
        path: str | Path,
        *,
        name: str = "sqlite",
        domain_id: str | None = None,
        project_root: Path | None = None,
        table_prefix: str = "",
        busy_timeout_ms: int = 5000,
        durable_fsync: bool = False,
        audit_events: bool = False,
    ) -> None:
        self._raw_path = path
        self._name = name
        self._explicit_domain_id = domain_id is not None
        self._domain_id = domain_id if domain_id is not None else "default"
        self._project_root: Path | None = Path(project_root).resolve() if project_root is not None else None
        self._table_prefix = _validate_table_prefix(table_prefix)
        self._busy_timeout_ms = int(busy_timeout_ms)
        self._durable_fsync = bool(durable_fsync)
        self._audit_events = bool(audit_events)

        self._tables = {
            "migrations": f"{self._table_prefix}flowing_schema_migrations",
            "sessions": f"{self._table_prefix}flowing_sessions",
            "message_sessions": f"{self._table_prefix}flowing_message_sessions",
            "messages": f"{self._table_prefix}flowing_messages",
            "kv_state": f"{self._table_prefix}flowing_kv_state",
            "message_events": f"{self._table_prefix}flowing_message_events",
        }

        self._db_path_str: str | None = None
        self._db_file_path: Path | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._conn: sqlite3.Connection | None = None
        self._started = False
        self._closing = False
        self._start_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._io_lock: asyncio.Lock | None = None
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
    def db_display(self) -> str:
        return self._db_path_str if self._db_path_str is not None else str(self._raw_path)

    def set_domain_id(self, domain_id: str) -> None:
        if self._started or self._start_task is not None:
            raise RuntimeError("cannot change domain_id after SqlitePersistenceBackend has started")
        if not isinstance(domain_id, str) or not domain_id.strip():
            raise ValueError(f"domain_id must be a non-empty string, got {domain_id!r}")
        if not self._explicit_domain_id:
            self._domain_id = domain_id

    def set_project_root(self, project_root: Path) -> None:
        if self._project_root is None and not self._started:
            self._project_root = Path(project_root).resolve()

    def storage_identity(self) -> str:
        db_str = (
            self._db_path_str
            if self._db_path_str is not None
            else _normalize_db_path(self._raw_path, project_root=self._project_root)[0]
        )
        base = f"sqlite::memory:{id(self)}" if db_str == ":memory:" else f"sqlite:{quote(db_str, safe='/')}"
        return f"{base}#domain={quote(self._domain_id, safe='')}#prefix={quote(self._table_prefix, safe='')}"

    def _ensure_lock(self) -> asyncio.Lock:
        if self._io_lock is None:
            self._io_lock = asyncio.Lock()
        return self._io_lock

    async def _run_db(self, fn: Callable[..., _T], *args: Any) -> _T:
        if not self._started or self._closing or self._executor is None or self._conn is None:
            raise RuntimeError(f"SqlitePersistenceBackend {self._name!r} is not started")
        lock = self._ensure_lock()
        loop = asyncio.get_running_loop()

        async def _guarded() -> _T:
            async with lock:
                if not self._started or self._executor is None or self._conn is None:
                    raise RuntimeError(f"SqlitePersistenceBackend {self._name!r} is closed")
                fut = loop.run_in_executor(self._executor, fn, self._conn, *args)
                return await asyncio.shield(fut)

        task = asyncio.create_task(_guarded())
        self._inflight.add(task)

        def _cleanup(t: asyncio.Task[Any]) -> None:
            self._inflight.discard(t)
            if not t.cancelled():
                t.exception()

        task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    async def execute_custom_write(self, fn: Callable[[sqlite3.Connection], _T]) -> _T:
        """供同库观测组件（如 ``DatabaseLogSink``）复用同一串行连接执行独立表写入。"""
        return await self._run_db(fn)

    async def start(self) -> None:
        if self._closing:
            raise RuntimeError(f"SqlitePersistenceBackend {self._name!r} is closing")
        if self._started:
            return
        if self._start_task is not None:
            await asyncio.shield(self._start_task)
            return

        async def _do_start() -> None:
            db_str, file_path = _normalize_db_path(self._raw_path, project_root=self._project_root)
            self._db_path_str = db_str
            self._db_file_path = file_path
            executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"flowing-sqlite-{self._name}")
            try:
                conn = await asyncio.get_running_loop().run_in_executor(
                    executor, self._open_and_migrate_sync, db_str, file_path
                )
            except BaseException:
                executor.shutdown(wait=True)
                raise
            self._executor = executor
            self._conn = conn
            self._started = True

        self._start_task = asyncio.create_task(_do_start())
        try:
            await asyncio.shield(self._start_task)
        finally:
            if self._start_task is not None and self._start_task.done() and not self._started:
                self._start_task = None

    def _open_and_migrate_sync(self, db_str: str, file_path: Path | None) -> sqlite3.Connection:
        if file_path is not None:
            file_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(db_str, isolation_level=None, timeout=self._busy_timeout_ms / 1000.0)
        try:
            conn.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
            if db_str != ":memory:":
                conn.execute("PRAGMA journal_mode = WAL")
            conn.execute(f"PRAGMA synchronous = {'FULL' if self._durable_fsync else 'NORMAL'}")
            conn.execute("PRAGMA foreign_keys = ON")

            t = self._tables
            p = self._table_prefix
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    f"CREATE TABLE IF NOT EXISTS {t['migrations']} ("
                    f"version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
                )
                ver_row = conn.execute(f"SELECT MAX(version) FROM {t['migrations']}").fetchone()
                current_ver = int(ver_row[0]) if (ver_row is not None and ver_row[0] is not None) else 0
                if current_ver > SQLITE_SCHEMA_VERSION:
                    raise FormatVersionError(
                        db_str,
                        current_ver,
                        SQLITE_SCHEMA_VERSION,
                        detail=f"unsupported sqlite schema version {current_ver} (max supported {SQLITE_SCHEMA_VERSION})",
                    )

                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t['sessions']} (
                        domain_id           TEXT NOT NULL,
                        agent_id            TEXT NOT NULL,
                        agent_type          TEXT NOT NULL,
                        parent_agent_id     TEXT NOT NULL,
                        created_at          TEXT NOT NULL,
                        args_json           TEXT NOT NULL,
                        persistence_json    TEXT NOT NULL,
                        status              TEXT NOT NULL,
                        updated_at          TEXT NOT NULL,
                        PRIMARY KEY (domain_id, agent_id)
                    )
                    """
                )
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t['message_sessions']} (
                        domain_id           TEXT NOT NULL,
                        agent_id            TEXT NOT NULL,
                        current_head_id     TEXT,
                        message_seq         INTEGER NOT NULL DEFAULT 0,
                        event_count         INTEGER NOT NULL DEFAULT 0,
                        last_reply_preview  TEXT NOT NULL DEFAULT '',
                        revision            INTEGER NOT NULL DEFAULT 0,
                        updated_at          TEXT NOT NULL,
                        PRIMARY KEY (domain_id, agent_id)
                    )
                    """
                )
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t['messages']} (
                        domain_id     TEXT NOT NULL,
                        agent_id      TEXT NOT NULL,
                        msg_id        TEXT NOT NULL,
                        insert_seq    INTEGER NOT NULL,
                        parent_id     TEXT,
                        kind          TEXT NOT NULL,
                        tool_call_id  TEXT,
                        tool_status   TEXT,
                        synthetic     INTEGER NOT NULL DEFAULT 0,
                        turn_end      INTEGER NOT NULL DEFAULT 0,
                        partial       INTEGER NOT NULL DEFAULT 0,
                        text_preview  TEXT NOT NULL DEFAULT '',
                        created_at    TEXT NOT NULL,
                        updated_at    TEXT NOT NULL,
                        deleted_at    TEXT,
                        record_json   TEXT NOT NULL,
                        PRIMARY KEY (domain_id, agent_id, msg_id),
                        UNIQUE (domain_id, agent_id, insert_seq)
                    )
                    """
                )
                conn.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {t['kv_state']} (
                        domain_id     TEXT NOT NULL,
                        scope_type    TEXT NOT NULL,
                        scope_id      TEXT NOT NULL,
                        namespace     TEXT NOT NULL,
                        key           TEXT NOT NULL,
                        value_json    TEXT NOT NULL,
                        updated_at    TEXT NOT NULL,
                        PRIMARY KEY (domain_id, scope_type, scope_id, namespace, key)
                    )
                    """
                )
                if self._audit_events:
                    conn.execute(
                        f"""
                        CREATE TABLE IF NOT EXISTS {t['message_events']} (
                            domain_id     TEXT NOT NULL,
                            agent_id      TEXT NOT NULL,
                            event_seq     INTEGER NOT NULL,
                            payload_json  TEXT NOT NULL,
                            created_at    TEXT NOT NULL,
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
                    conn.execute(idx_sql)

                if current_ver < SQLITE_SCHEMA_VERSION:
                    conn.execute(
                        f"INSERT OR IGNORE INTO {t['migrations']} (version, applied_at) VALUES (?, ?)",
                        (SQLITE_SCHEMA_VERSION, _utc_now_iso()),
                    )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            return conn
        except BaseException:
            conn.close()
            raise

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

        async with self._ensure_lock():
            self._started = False
            self._closing = False
            self._start_task = None
            conn, executor = self._conn, self._executor
            self._conn = None
            self._executor = None
            if conn is not None and executor is not None:
                try:
                    await asyncio.get_running_loop().run_in_executor(executor, conn.close)
                finally:
                    executor.shutdown(wait=True)
            elif executor is not None:
                executor.shutdown(wait=True)

    def open_message_store(
        self,
        agent_id: str,
        *,
        location: Mapping[str, Any] = {},
        flush_mode: FlushMode = "write_behind",
    ) -> MessageStore:
        del location
        store = SqliteMessageStore(self, agent_id, flush_mode=flush_mode)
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
        store = SqliteKvStore(self, scope, "runtime" if scope == "runtime" else scope_id, namespace)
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
    def _row_to_pool_entry(row: tuple[Any, ...], source: str) -> AgentPoolEntry:
        agent_id, agent_type, parent_agent_id, created_at, args_json, persistence_json, status = row
        if status not in VALID_POOL_STATUSES:
            raise CorruptionError(source, 0, detail=f"invalid pool status {status!r} for {agent_id!r}")
        try:
            args = json.loads(args_json)
            pblob = json.loads(persistence_json)
            if not isinstance(args, dict) or not isinstance(pblob, dict):
                raise ValueError("args_json and persistence_json must be JSON objects")
            return AgentPoolEntry(
                agent_id=str(agent_id),
                agent_type=str(agent_type),
                parent_agent_id=str(parent_agent_id),
                created_at=str(created_at),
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
        args_json, pblob, now = freeze_json(entry.args), self._encode_persistence_blob(entry), _utc_now_iso()

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    f"INSERT INTO {self._tables['sessions']} ("
                    f"domain_id, agent_id, agent_type, parent_agent_id, created_at, "
                    f"args_json, persistence_json, status, updated_at"
                    f") VALUES (?, ?, ?, ?, ?, ?, ?, 'creating', ?)",
                    (self._domain_id, entry.agent_id, entry.agent_type, entry.parent_agent_id,
                     entry.created_at, args_json, pblob, now),
                )
                conn.execute("COMMIT")
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK")
                raise ValueError(f"agent_id {entry.agent_id!r} already exists (or was archived) in pool") from None
            except BaseException:
                conn.execute("ROLLBACK")
                raise

        await self._run_db(_op)

    async def update_creating_entry(self, entry: AgentPoolEntry) -> None:
        args_json, pblob, now = freeze_json(entry.args), self._encode_persistence_blob(entry), _utc_now_iso()

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    f"UPDATE {self._tables['sessions']} SET args_json = ?, persistence_json = ?, updated_at = ? "
                    f"WHERE domain_id = ? AND agent_id = ? AND status = 'creating'",
                    (args_json, pblob, now, self._domain_id, entry.agent_id),
                )
                if cur.rowcount != 1:
                    raise KeyError(f"cannot update creating agent {entry.agent_id!r}: not found in 'creating' state")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

        await self._run_db(_op)

    async def publish_agent_entry(self, agent_id: str, entry: AgentPoolEntry | None = None) -> None:
        now = _utc_now_iso()
        args_json = freeze_json(entry.args) if entry is not None else None
        pblob = self._encode_persistence_blob(entry) if entry is not None else None

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("BEGIN IMMEDIATE")
            try:
                if entry is not None:
                    cur = conn.execute(
                        f"UPDATE {self._tables['sessions']} "
                        f"SET agent_type = ?, parent_agent_id = ?, created_at = ?, "
                        f"args_json = ?, persistence_json = ?, status = 'active', updated_at = ? "
                        f"WHERE domain_id = ? AND agent_id = ? AND status = 'creating'",
                        (entry.agent_type, entry.parent_agent_id, entry.created_at,
                         args_json, pblob, now, self._domain_id, agent_id),
                    )
                else:
                    cur = conn.execute(
                        f"UPDATE {self._tables['sessions']} SET status = 'active', updated_at = ? "
                        f"WHERE domain_id = ? AND agent_id = ? AND status = 'creating'",
                        (now, self._domain_id, agent_id),
                    )
                if cur.rowcount != 1:
                    raise KeyError(f"cannot publish agent {agent_id!r}: not found in 'creating' state")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

        await self._run_db(_op)

    async def abort_creating_entry(self, agent_id: str) -> None:
        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    f"DELETE FROM {self._tables['sessions']} "
                    f"WHERE domain_id = ? AND agent_id = ? AND status = 'creating'",
                    (self._domain_id, agent_id),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

        await self._run_db(_op)

    async def update_agent_entry(self, entry: AgentPoolEntry) -> None:
        args_json, pblob, now = freeze_json(entry.args), self._encode_persistence_blob(entry), _utc_now_iso()

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    f"UPDATE {self._tables['sessions']} "
                    f"SET agent_type = ?, parent_agent_id = ?, args_json = ?, persistence_json = ?, updated_at = ? "
                    f"WHERE domain_id = ? AND agent_id = ? AND status = 'active'",
                    (entry.agent_type, entry.parent_agent_id, args_json, pblob, now, self._domain_id, entry.agent_id),
                )
                if cur.rowcount != 1:
                    raise KeyError(f"cannot update agent {entry.agent_id!r}: not found in 'active' state")
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

        await self._run_db(_op)

    async def archive_agent_entry(self, agent_id: str) -> None:
        now = _utc_now_iso()

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    f"UPDATE {self._tables['sessions']} SET status = 'archived', updated_at = ? "
                    f"WHERE domain_id = ? AND agent_id = ?",
                    (now, self._domain_id, agent_id),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

        await self._run_db(_op)

    async def list_agent_pool(self) -> tuple[dict[str, AgentPoolEntry], list[AgentPoolEntry]]:
        source = self.storage_identity()

        def _op(conn: sqlite3.Connection) -> tuple[dict[str, AgentPoolEntry], list[AgentPoolEntry]]:
            rows = conn.execute(
                f"SELECT agent_id, agent_type, parent_agent_id, created_at, args_json, persistence_json, status "
                f"FROM {self._tables['sessions']} WHERE domain_id = ? AND status != 'archived' "
                f"ORDER BY created_at ASC, agent_id ASC",
                (self._domain_id,),
            ).fetchall()
            active: dict[str, AgentPoolEntry] = {}
            creating: list[AgentPoolEntry] = []
            for row in rows:
                entry = self._row_to_pool_entry(row, source)
                if entry.status == "active":
                    active[entry.agent_id] = entry
                else:
                    creating.append(entry)
            return active, creating

        return await self._run_db(_op)
