"""``flowing.plugins.logging`` —— 钩子链路日志插件与单向 ``LogSink`` 抽象。

.. rubric:: 功能介绍

本插件通过单向观测通道记录 Agent 钩子链路事实，与持久化存储完全解耦：

- 公开 :class:`LogRecord`、:class:`LogSink` 协议与 :data:`log_sink_key`；
- 内置 :class:`FileLogSink`、:class:`DatabaseLogSink`、:class:`ConsoleLogSink`、
  :class:`StdlibLogSink`、:class:`CompositeLogSink`；
- :class:`LoggingPlugin` 遵守三段生命周期：``install(runtime)`` 同步注册、
  ``start(runtime)`` 异步启动 sink、``shutdown()`` 排空并关闭 sink；
- :func:`use_logging` 通过 ``agent.inject(log_sink_key)`` 取得当前活跃 sink
  （支持经 ``AgentConfig(provides={log_sink_key: ...})`` 逐 Agent 覆写），
  ``Memory`` / ``Noop`` / ``ephemeral`` Agent 启用日志零崩溃。
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import logging as stdlib_logging
import re
import sqlite3
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, ClassVar, Literal, Protocol, TextIO, runtime_checkable

from flowing.agent import Agent
from flowing.errors import FlowingError
from flowing.plugins import Plugin
from flowing.runtime import Runtime

logging_plugin_key: str = "logging:plugin"
"""provide key：``use_logging`` 经 ``inject`` 取回 :class:`LoggingPlugin` 实例的键。"""

log_sink_key: str = "logging:sink"
"""provide key：默认或逐 Agent 覆写的 :class:`LogSink` 注入键。"""

LogLevel = Literal["OFF", "INFO", "DEBUG"]
"""全局等级字面量：``"OFF"`` / ``"INFO"`` / ``"DEBUG"``。"""

_LEVELS: tuple[str, ...] = ("OFF", "INFO", "DEBUG")
_LEVEL_RANK: dict[str, int] = {"OFF": 0, "INFO": 1, "DEBUG": 2}

_INFO_HOOK_POINTS: tuple[str, ...] = (
    "before_create", "after_create",
    "before_recover", "after_recover",
    "before_destroy", "after_destroy",
    "before_turn", "after_turn",
    "on_enqueue", "on_dequeue",
    "before_provider_gen", "after_provider_gen", "on_provider_error",
    "before_tool_call", "after_tool_call",
    "on_subagent_invoke", "on_subagent_returns",
    "before_cancel", "after_cancel",
    "on_fork",
)

_EXTENSION_HOOK_POINTS: dict[str, tuple[str, ...]] = {
    "skill": ("before_skill_load", "after_skill_load"),
    "comm": ("on_signal", "on_event"),
    "cron": ("on_cron_trigger",),
    "workflow": (),
}


def _utc_ts() -> str:
    """ISO 8601 UTC 毫秒精度时间戳。"""
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


@dataclass(frozen=True)
class LogRecord:
    """单条结构化钩子/插件观测日志记录（纯值对象，可无损 JSON 序列化）。"""

    ts: str
    agent_id: str
    level: Literal["INFO", "DEBUG"]
    hook: str
    value: Any
    handler_tag: str | None = None
    source: str = "logging"
    extra: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "ts": self.ts,
            "agent_id": self.agent_id,
            "level": self.level,
            "hook": self.hook,
            "value": self.value,
            "handler_tag": self.handler_tag,
        }
        if self.source != "logging":
            data["source"] = self.source
        if self.extra:
            data["extra"] = dict(self.extra)
        return data


@runtime_checkable
class LogSink(Protocol):
    """单向日志输出端契约（公开 Protocol，支持内置与第三方插件自由实现）。

    契约不变量：
    1. ``emit()`` 必须同步、非阻塞、永不抛异常（内部自行捕获并降级）；
    2. 不提供任何读/重放接口（与 ``MessageStore`` / ``KvStore`` 划清界限）；
    3. 失败域与核心持久化完全隔离，绝不触发业务 store 的 poison 态；
    4. ``start()`` / ``close()`` 必须幂等。
    """

    @property
    def name(self) -> str: ...

    def emit(self, record: LogRecord) -> None: ...

    async def start(self) -> None: ...

    async def flush(self) -> None: ...

    async def close(self) -> None: ...


class FileLogSink:
    """文件日志输出端：按需惰性创建目录，写入 ``<dir>/logging.jsonl``。

    不要求 ``Agent._session_dir`` 存在：
    - 若构造时指定了固定 ``path`` / ``base_dir``，使用指定位置；
    - 否则若 Agent 存在 ``_session_dir``（如 ``file`` 后端），写入 ``<session_dir>/logging.jsonl``；
    - 否则回退到 ``<runtime.persist_dir>/logs/<agent_id>/logging.jsonl``（惰性建目录），
      确保 ``Memory`` / ``Noop`` / ``ephemeral`` Agent 零崩溃。
    """

    def __init__(
        self,
        *,
        base_dir: str | Path | None = None,
        path: str | Path | None = None,
        name: str = "file",
        buffered: bool = False,
        max_queue_size: int = 4096,
    ) -> None:
        self._name = name
        self._base_dir = Path(base_dir) if base_dir is not None else None
        self._fixed_path = Path(path) if path is not None else None
        self._buffered = buffered
        self._max_queue_size = max_queue_size
        self._runtime: Runtime | None = None
        self._failed_paths: set[Path] = set()
        self._agent_session_dirs: dict[str, Path] = {}
        self._started = False
        self._queue: list[tuple[Path, str]] = []
        self._wakeup: Any = None
        self._write_lock: asyncio.Lock | None = None
        self._worker_task: Any = None
        self._dropped_count = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def dropped_count(self) -> int:
        return self._dropped_count

    def bind_runtime(self, runtime: Runtime) -> None:
        self._runtime = runtime

    def _resolve_path(self, record: LogRecord) -> Path:
        # 显式目标优先：fixed_path > base_dir > File 后端 session 目录 > persist_dir/logs/<agent_id>
        if self._fixed_path is not None:
            return self._fixed_path
        if self._base_dir is not None:
            return self._base_dir / record.agent_id / "logging.jsonl"
        if self._runtime is not None:
            live = self._runtime.get_node(record.agent_id, strict=False)
            session_dir = getattr(live, "_session_dir", None) if live is not None else None
            if session_dir is not None:
                p = Path(session_dir)
                self._agent_session_dirs[record.agent_id] = p
                return p / "logging.jsonl"
            cached = self._agent_session_dirs.get(record.agent_id)
            if cached is not None:
                return cached / "logging.jsonl"
            return self._runtime.persist_dir / "logs" / record.agent_id / "logging.jsonl"
        return Path.cwd() / ".flowing" / "logs" / record.agent_id / "logging.jsonl"

    def _write_line_sync(self, target: Path, line: str, agent_id: str) -> None:
        if target in self._failed_paths:
            return
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError as exc:
            if target not in self._failed_paths:
                self._failed_paths.add(target)
                print(
                    f"[flowing.plugins.logging] agent {agent_id} "
                    f"failed to write log, will not retry {target}: {exc!r}",
                    file=sys.stderr,
                )

    def emit(self, record: LogRecord) -> None:
        try:
            target = self._resolve_path(record)
            if target in self._failed_paths:
                return
            payload = record.to_dict()
            line = json.dumps(payload, ensure_ascii=False, default=repr)
            if self._buffered:
                if len(self._queue) >= self._max_queue_size:
                    self._dropped_count += 1
                    return
                self._queue.append((target, line))
                if self._wakeup is not None:
                    self._wakeup.set()
                return
            self._write_line_sync(target, line, record.agent_id)
        except Exception as exc:
            print(
                f"[flowing.plugins.logging] FileLogSink error (swallowed): {exc!r}",
                file=sys.stderr,
            )

    async def _drain_buffered(self) -> None:
        if self._write_lock is None:
            self._write_lock = asyncio.Lock()
        while True:
            if not self._queue:
                if not self._started:
                    break
                self._wakeup.clear()
                await self._wakeup.wait()
                continue
            async with self._write_lock:
                if not self._queue:
                    continue
                batch = self._queue[:100]
                del self._queue[:100]
                await asyncio.to_thread(self._flush_batch_sync, batch)

    def _flush_batch_sync(self, batch: list[tuple[Path, str]]) -> None:
        for target, line in batch:
            self._write_line_sync(target, line, "buffered")

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        if self._buffered and self._worker_task is None:
            self._wakeup = asyncio.Event()
            self._write_lock = asyncio.Lock()
            self._worker_task = asyncio.get_running_loop().create_task(self._drain_buffered())

    async def flush(self) -> None:
        if not self._buffered:
            return
        if self._write_lock is None:
            self._write_lock = asyncio.Lock()
        while True:
            async with self._write_lock:
                if not self._queue:
                    return
                batch = list(self._queue)
                self._queue.clear()
                await asyncio.to_thread(self._flush_batch_sync, batch)

    async def close(self) -> None:
        self._started = False
        if self._wakeup is not None:
            self._wakeup.set()
        if self._worker_task is not None:
            try:
                await asyncio.shield(self._worker_task)
            except (asyncio.CancelledError, Exception):
                pass
            self._worker_task = None
        await self.flush()


class ConsoleLogSink:
    """终端/流日志输出端（默认输出到 ``sys.stderr``，支持 text / jsonl 格式与等级过滤）。"""

    def __init__(
        self,
        *,
        stream: TextIO | None = None,
        min_level: Literal["INFO", "DEBUG"] = "INFO",
        fmt: Literal["text", "jsonl"] = "text",
        name: str = "console",
    ) -> None:
        self._name = name
        self._stream = stream
        self._min_level = min_level
        self._fmt = fmt
        self._failed = False

    @property
    def name(self) -> str:
        return self._name

    def _accepts(self, level: Literal["INFO", "DEBUG"]) -> bool:
        if self._min_level == "DEBUG":
            return True
        return level == "INFO"

    def emit(self, record: LogRecord) -> None:
        if self._failed or not self._accepts(record.level):
            return
        try:
            out = self._stream if self._stream is not None else sys.stderr
            if self._fmt == "jsonl":
                payload = record.to_dict()
                if "extra" in payload and "_session_dir" in payload["extra"]:
                    cleaned = {k: v for k, v in payload["extra"].items() if k != "_session_dir"}
                    if cleaned:
                        payload["extra"] = cleaned
                    else:
                        del payload["extra"]
                line = json.dumps(payload, ensure_ascii=False, default=repr)
            else:
                line = f"[{record.ts}] [{record.level}] [{record.agent_id}] {record.hook}: {record.value}"
            out.write(line + "\n")
            out.flush()
        except Exception:
            self._failed = True

    async def start(self) -> None:
        return None

    async def flush(self) -> None:
        try:
            out = self._stream if self._stream is not None else sys.stderr
            out.flush()
        except Exception:
            pass

    async def close(self) -> None:
        await self.flush()


class StdlibLogSink:
    """桥接到 Python 标准库 ``logging.Logger`` 的输出端。"""

    def __init__(
        self,
        logger_name: str = "flowing.hooks",
        *,
        name: str = "stdlib",
    ) -> None:
        self._name = name
        self._logger = stdlib_logging.getLogger(logger_name)

    @property
    def name(self) -> str:
        return self._name

    def emit(self, record: LogRecord) -> None:
        try:
            py_level = stdlib_logging.DEBUG if record.level == "DEBUG" else stdlib_logging.INFO
            self._logger.log(
                py_level,
                "[%s] %s: %s",
                record.agent_id,
                record.hook,
                record.value,
            )
        except Exception:
            pass

    async def start(self) -> None:
        return None

    async def flush(self) -> None:
        return None

    async def close(self) -> None:
        return None


class DatabaseLogSink:
    """将结构化钩子观测日志写入独立 ``flowing_hook_logs`` 表的单向 :class:`LogSink`。

    支持三种运行模式：
    1. **共享主库连接池**（``DatabaseLogSink(backend="sqlite")`` / ``backend="pg"``）：
       在 ``LoggingPlugin.start(runtime)`` 阶段按名获取 Runtime 已启动的
       ``SqlitePersistenceBackend`` 或 ``PostgresPersistenceBackend``，复用其连接池；
    2. **独立 SQLite 文件**（``DatabaseLogSink(path="@/.flowing/logs.sqlite")``）：
       独占独立 WAL SQLite 连接与单线程执行器，适合高频 ``DEBUG`` 场景避开主库写锁，
       且便于按时间轮转清理旧库文件；
    3. **独立 PostgreSQL 连接**（``DatabaseLogSink(dsn="postgresql://...")``）：
       独占独立 PostgreSQL 连接池（可选注入 ``pool_factory``）。

    契约保证：
    - ``emit()`` 同步非阻塞、永不抛异常；有界队列（默认 4096）满时丢弃并计 ``dropped_count``；
    - 微批落库（每 ``batch_size=100`` 条或 ``flush_interval=0.2s`` 一次批量写入），带写超时保护；
    - 故障域与核心持久化完全隔离：建表或写入失败仅置本 sink 降级并节流告警，绝不触发
      业务 store poison 或导致 Turn 报错。
    """

    _TABLE_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]{0,48}$")
    _RESERVED_SQL_WORDS = frozenset({
        "select", "table", "user", "order", "group", "index", "values",
        "where", "from", "create", "drop", "insert", "update", "delete",
        "alter", "into", "join", "union", "limit", "offset", "primary",
    })

    def __init__(
        self,
        backend: str | None = None,
        *,
        path: str | Path | None = None,
        dsn: str | None = None,
        pool_factory: Any = None,
        table_name: str = "flowing_hook_logs",
        max_queue_size: int = 4096,
        batch_size: int = 100,
        flush_interval: float = 0.2,
        write_timeout: float = 5.0,
        name: str = "database",
    ) -> None:
        specified = sum(x is not None for x in (backend, path, dsn))
        if specified != 1:
            raise ValueError("DatabaseLogSink requires exactly one of 'backend', 'path', or 'dsn'")
        if not isinstance(table_name, str) or not self._TABLE_NAME_RE.match(table_name):
            raise ValueError(
                f"invalid table_name {table_name!r}: must match ^[a-z_][a-z0-9_]{{0,48}}$ "
                "(lowercase ASCII/digits/underscore)"
            )
        if table_name in self._RESERVED_SQL_WORDS:
            raise ValueError(f"table_name {table_name!r} is a reserved SQL keyword")
        if max_queue_size <= 0 or batch_size <= 0 or flush_interval <= 0 or write_timeout <= 0:
            raise ValueError("max_queue_size, batch_size, flush_interval, and write_timeout must be > 0")

        self._backend_name = backend
        self._raw_path = path
        self._dsn = dsn
        self._pool_factory = pool_factory
        self._table_name = table_name
        self._max_queue_size = int(max_queue_size)
        self._batch_size = int(batch_size)
        self._flush_interval = float(flush_interval)
        self._write_timeout = float(write_timeout)
        self._name = name

        self._runtime: Runtime | None = None
        self._shared_backend: Any = None
        self._mode: Literal[
            "none", "sqlite_shared", "postgres_shared", "sqlite_standalone", "postgres_standalone"
        ] = "none"
        self._standalone_executor: ThreadPoolExecutor | None = None
        self._standalone_conn: sqlite3.Connection | None = None
        self._standalone_pg_pool: Any = None

        self._queue: list[tuple[str, str, str, str, str, str | None, str | None, str]] = []
        self._wakeup: asyncio.Event | None = None
        self._write_lock: asyncio.Lock | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._start_task: asyncio.Task[None] | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._started = False
        self._closed = False
        self._degraded = False
        self._dropped_count = 0
        self._last_warn_ts = 0.0

    @property
    def name(self) -> str:
        return self._name

    @property
    def table_name(self) -> str:
        return self._table_name

    @property
    def dropped_count(self) -> int:
        return self._dropped_count

    @property
    def degraded(self) -> bool:
        return self._degraded

    def bind_runtime(self, runtime: Runtime) -> None:
        self._runtime = runtime

    def _warn_throttled(self, message: str, *, force: bool = False) -> None:
        now = time.monotonic()
        if force or (now - self._last_warn_ts) >= 5.0:
            self._last_warn_ts = now
            print(f"[flowing.plugins.logging] DatabaseLogSink({self._name}): {message}", file=sys.stderr)

    def _degrade(self, reason: str) -> None:
        if not self._degraded:
            self._degraded = True
            if self._queue:
                self._dropped_count += len(self._queue)
                self._queue.clear()
            self._warn_throttled(f"degraded (further logs dropped): {reason}", force=True)

    def emit(self, record: LogRecord) -> None:
        try:
            if self._degraded or self._closed:
                self._dropped_count += 1
                return
            if len(self._queue) >= self._max_queue_size:
                self._dropped_count += 1
                self._warn_throttled(
                    f"queue full ({self._max_queue_size}), dropped_count={self._dropped_count}"
                )
                return
            value_text = None if record.value is None else (
                record.value if isinstance(record.value, str) else repr(record.value)
            )
            extra_json = json.dumps(dict(record.extra), ensure_ascii=False, default=repr) if record.extra else "{}"
            self._queue.append((
                record.ts,
                record.agent_id,
                record.source,
                record.level,
                record.hook,
                value_text,
                record.handler_tag,
                extra_json,
            ))
            if self._wakeup is not None and len(self._queue) >= self._batch_size:
                self._wakeup.set()
        except Exception as exc:
            self._dropped_count += 1
            self._warn_throttled(f"emit failed (swallowed): {exc!r}")

    def _create_sqlite_table_sync(self, conn: sqlite3.Connection) -> None:
        tbl = self._table_name
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {tbl} (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts          TEXT NOT NULL,
                    agent_id    TEXT NOT NULL,
                    source      TEXT NOT NULL DEFAULT 'logging',
                    level       TEXT NOT NULL,
                    hook        TEXT NOT NULL,
                    value_text  TEXT,
                    handler_tag TEXT,
                    extra_json  TEXT NOT NULL DEFAULT '{{}}'
                )
                """
            )
            conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{tbl}_agent_ts ON {tbl} (agent_id, ts)"
            )
            conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{tbl}_ts ON {tbl} (ts)"
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    def _insert_sqlite_batch_sync(
        self,
        conn: sqlite3.Connection,
        batch: list[tuple[str, str, str, str, str, str | None, str | None, str]],
    ) -> None:
        tbl = self._table_name
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.executemany(
                f"INSERT INTO {tbl} ("
                f"ts, agent_id, source, level, hook, value_text, handler_tag, extra_json"
                f") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                batch,
            )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    async def _create_postgres_table(self, conn: Any) -> None:
        tbl = self._table_name
        async with conn.transaction():
            await conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {tbl} (
                    id          BIGSERIAL PRIMARY KEY,
                    ts          TIMESTAMPTZ NOT NULL,
                    agent_id    TEXT NOT NULL,
                    source      TEXT NOT NULL DEFAULT 'logging',
                    level       TEXT NOT NULL,
                    hook        TEXT NOT NULL,
                    value_text  TEXT,
                    handler_tag TEXT,
                    extra_json  JSONB NOT NULL DEFAULT '{{}}'::jsonb
                )
                """
            )
            await conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{tbl}_agent_ts ON {tbl} (agent_id, ts)"
            )
            await conn.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{tbl}_ts ON {tbl} (ts)"
            )

    async def _insert_postgres_batch(
        self,
        conn: Any,
        batch: list[tuple[str, str, str, str, str, str | None, str | None, str]],
    ) -> None:
        from flowing.persistence.postgres import _parse_iso_dt

        tbl = self._table_name
        # asyncpg 的 TIMESTAMPTZ 编解码要求带时区的 datetime 实例（而非 ISO 字符串）
        pg_rows = [
            (_parse_iso_dt(ts), agent_id, source, level, hook, val_text, htag, extra_json)
            for (ts, agent_id, source, level, hook, val_text, htag, extra_json) in batch
        ]
        async with conn.transaction():
            await conn.executemany(
                f"INSERT INTO {tbl} ("
                f"ts, agent_id, source, level, hook, value_text, handler_tag, extra_json"
                f") VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)",
                pg_rows,
            )

    async def _write_batch_locked(
        self,
        batch: list[tuple[str, str, str, str, str, str | None, str | None, str]],
    ) -> None:
        """须已持有 ``_write_lock`` 调用。"""
        if not batch or self._degraded:
            return
        try:
            if self._mode == "sqlite_shared":
                await asyncio.wait_for(
                    self._shared_backend.execute_custom_write(
                        lambda conn: self._insert_sqlite_batch_sync(conn, batch)
                    ),
                    timeout=self._write_timeout,
                )
            elif self._mode == "postgres_shared":
                await asyncio.wait_for(
                    self._shared_backend.execute_custom_write(
                        lambda conn: self._insert_postgres_batch(conn, batch)
                    ),
                    timeout=self._write_timeout,
                )
            elif self._mode == "postgres_standalone":
                if self._standalone_pg_pool is None:
                    raise RuntimeError("standalone postgres pool is not open")

                async def _run_pg_standalone() -> None:
                    async with self._standalone_pg_pool.acquire() as conn:
                        await self._insert_postgres_batch(conn, batch)

                await asyncio.wait_for(_run_pg_standalone(), timeout=self._write_timeout)
            elif self._mode == "sqlite_standalone":
                if self._standalone_executor is None or self._standalone_conn is None:
                    raise RuntimeError("standalone sqlite connection is not open")
                loop = asyncio.get_running_loop()
                fut = loop.run_in_executor(
                    self._standalone_executor,
                    self._insert_sqlite_batch_sync,
                    self._standalone_conn,
                    batch,
                )
                await asyncio.wait_for(asyncio.shield(fut), timeout=self._write_timeout)
        except Exception as exc:
            self._dropped_count += len(batch)
            self._degrade(f"batch write failed: {exc!r}")

    async def _worker_loop(self) -> None:
        assert self._wakeup is not None
        if self._write_lock is None:
            self._write_lock = asyncio.Lock()
        while not self._degraded:
            if not self._closed and len(self._queue) < self._batch_size:
                self._wakeup.clear()
                try:
                    await asyncio.wait_for(self._wakeup.wait(), timeout=self._flush_interval)
                except asyncio.TimeoutError:
                    pass
            async with self._write_lock:
                if self._queue:
                    batch = self._queue[: self._batch_size]
                    del self._queue[: self._batch_size]
                    await self._write_batch_locked(batch)
                    continue
                if self._closed:
                    break

    async def start(self) -> None:
        if self._closed or self._started:
            return
        if self._start_task is not None:
            await asyncio.shield(self._start_task)
            return
        self._start_task = asyncio.create_task(self._do_start())
        await asyncio.shield(self._start_task)

    async def _do_start(self) -> None:
        if self._closed or self._started:
            return
        self._write_lock = asyncio.Lock()
        try:
            if self._backend_name is not None:
                if self._runtime is None:
                    raise RuntimeError(
                        f"DatabaseLogSink(backend={self._backend_name!r}) is not bound to a Runtime"
                    )
                backend = self._runtime.get_persistence_backend(self._backend_name)
                from flowing.persistence.postgres import PostgresPersistenceBackend
                from flowing.persistence.sqlite import SqlitePersistenceBackend

                self._shared_backend = backend
                if isinstance(backend, SqlitePersistenceBackend):
                    self._mode = "sqlite_shared"
                    await asyncio.wait_for(
                        backend.execute_custom_write(self._create_sqlite_table_sync),
                        timeout=self._write_timeout,
                    )
                elif isinstance(backend, PostgresPersistenceBackend):
                    self._mode = "postgres_shared"
                    await asyncio.wait_for(
                        backend.execute_custom_write(self._create_postgres_table),
                        timeout=self._write_timeout,
                    )
                else:
                    raise TypeError(
                        f"backend {self._backend_name!r} ({type(backend).__name__}) "
                        "does not support DatabaseLogSink"
                    )
            elif self._dsn is not None:
                if self._pool_factory is not None:
                    pool = await self._pool_factory(self._dsn)
                else:
                    import asyncpg  # type: ignore[import-not-found]

                    pool = await asyncpg.create_pool(dsn=self._dsn, min_size=1, max_size=4)
                try:
                    async with pool.acquire() as conn:
                        await asyncio.wait_for(
                            self._create_postgres_table(conn),
                            timeout=self._write_timeout,
                        )
                except BaseException:
                    await pool.close()
                    raise
                self._standalone_pg_pool = pool
                self._mode = "postgres_standalone"
            else:
                assert self._raw_path is not None
                from flowing.persistence.sqlite import _normalize_db_path

                proj_root = self._runtime.project_root if self._runtime is not None else None
                db_str, file_path = _normalize_db_path(self._raw_path, project_root=proj_root)
                executor = ThreadPoolExecutor(
                    max_workers=1,
                    thread_name_prefix=f"flowing-logsink-{self._name}",
                )

                def _open_standalone() -> sqlite3.Connection:
                    if file_path is not None:
                        file_path.parent.mkdir(parents=True, exist_ok=True)
                    conn = sqlite3.connect(db_str, isolation_level=None, timeout=5.0)
                    try:
                        conn.execute("PRAGMA busy_timeout = 5000")
                        if db_str != ":memory:":
                            conn.execute("PRAGMA journal_mode = WAL")
                        conn.execute("PRAGMA synchronous = NORMAL")
                        self._create_sqlite_table_sync(conn)
                        return conn
                    except BaseException:
                        conn.close()
                        raise

                loop = asyncio.get_running_loop()
                try:
                    conn = await loop.run_in_executor(executor, _open_standalone)
                except BaseException:
                    executor.shutdown(wait=True)
                    raise
                self._standalone_executor = executor
                self._standalone_conn = conn
                self._mode = "sqlite_standalone"

            self._started = True
            if not self._closed:
                self._wakeup = asyncio.Event()
                self._worker_task = asyncio.get_running_loop().create_task(self._worker_loop())
        except Exception as exc:
            self._degrade(f"start failed: {exc!r}")

    async def flush(self) -> None:
        if self._start_task is not None and not self._start_task.done():
            try:
                await asyncio.shield(self._start_task)
            except Exception:
                pass
        if self._degraded:
            self._queue.clear()
            return
        if self._write_lock is None:
            self._write_lock = asyncio.Lock()
        # 在 _write_lock 内循环直到队列清空，确保已出队的在途批次也已写完后才返回
        while True:
            async with self._write_lock:
                if self._degraded or not self._queue:
                    return
                batch = self._queue[: self._batch_size]
                del self._queue[: self._batch_size]
                await self._write_batch_locked(batch)

    async def close(self) -> None:
        if self._close_task is not None:
            await asyncio.shield(self._close_task)
            return
        self._closed = True
        self._close_task = asyncio.create_task(self._do_close())
        await asyncio.shield(self._close_task)

    async def _do_close(self) -> None:
        # 1. 先等待在途 start() 落定，防 close/start 竞态泄漏独立连接与执行器
        if self._start_task is not None and not self._start_task.done():
            try:
                await asyncio.shield(self._start_task)
            except (asyncio.CancelledError, Exception):
                pass
        if self._wakeup is not None:
            self._wakeup.set()
        if self._worker_task is not None and not self._worker_task.done():
            try:
                await asyncio.shield(self._worker_task)
            except (asyncio.CancelledError, Exception):
                pass
        self._worker_task = None
        # 2. 尽力排空剩余队列
        try:
            await self.flush()
        except Exception:
            pass
        # 3. 仅释放自建的独立连接（绝不关闭共享的 Runtime 后端）
        pg_pool = self._standalone_pg_pool
        self._standalone_pg_pool = None
        if pg_pool is not None:
            try:
                await pg_pool.close()
            except Exception:
                pass
        conn = self._standalone_conn
        executor = self._standalone_executor
        self._standalone_conn = None
        self._standalone_executor = None
        if conn is not None and executor is not None:
            try:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(executor, conn.close)
            except Exception:
                pass
            finally:
                executor.shutdown(wait=True)
        elif executor is not None:
            executor.shutdown(wait=True)


class CompositeLogSink:
    """将多个 ``LogSink`` 组合为多路扇出输出端，单 sink 异常互不影响。"""

    def __init__(self, sinks: Sequence[LogSink], *, name: str = "composite") -> None:
        self._name = name
        self._sinks: list[LogSink] = list(sinks)

    @property
    def name(self) -> str:
        return self._name

    @property
    def sinks(self) -> tuple[LogSink, ...]:
        return tuple(self._sinks)

    def add_sink(self, sink: LogSink) -> None:
        self._sinks.append(sink)

    def emit(self, record: LogRecord) -> None:
        for sink in self._sinks:
            try:
                sink.emit(record)
            except Exception as exc:
                print(
                    f"[flowing.plugins.logging] sink {getattr(sink, 'name', '?')!r} "
                    f"raised during emit (swallowed): {exc!r}",
                    file=sys.stderr,
                )

    async def start(self) -> None:
        for sink in self._sinks:
            try:
                await sink.start()
            except Exception as exc:
                print(
                    f"[flowing.plugins.logging] sink {getattr(sink, 'name', '?')!r} "
                    f"raised during start (swallowed): {exc!r}",
                    file=sys.stderr,
                )

    async def flush(self) -> None:
        for sink in self._sinks:
            try:
                await sink.flush()
            except Exception:
                pass

    async def close(self) -> None:
        for sink in self._sinks:
            try:
                await sink.close()
            except Exception:
                pass


class LoggingPlugin(Plugin):
    """钩子链路日志插件：等级开关 + 插件探测 + 可插拔 ``LogSink`` 生命周期管理。"""

    name: ClassVar[str] = "logging"
    namespace: ClassVar[str] = "logging"
    dependencies: ClassVar[list[str]] = []

    detected: frozenset[str]
    max_value_repr: int

    def __init__(
        self,
        level: LogLevel = "INFO",
        *,
        max_value_repr: int = 500,
        sink: LogSink | None = None,
        sinks: Sequence[LogSink] | None = None,
    ) -> None:
        self.level = level
        self.max_value_repr = max_value_repr
        if sink is not None and sinks is not None:
            raise ValueError("specify at most one of 'sink' or 'sinks'")
        if sinks is not None:
            self._sink: LogSink = (
                sinks[0] if len(sinks) == 1 else CompositeLogSink(sinks)
            )
        elif sink is not None:
            self._sink = sink
        else:
            self._sink = FileLogSink()
        self.detected = frozenset()
        self._runtime: Runtime | None = None
        self._started: bool = False

    @property
    def sink(self) -> LogSink:
        return self._sink

    def add_sink(self, sink: LogSink) -> None:
        """动态追加一个输出端（自动升级为 :class:`CompositeLogSink`；若插件已启动则自动异步启动新 sink）。"""
        if isinstance(self._sink, CompositeLogSink):
            self._sink.add_sink(sink)
        else:
            self._sink = CompositeLogSink([self._sink, sink])
        if self._runtime is not None:
            self._bind_runtime_to_sink(self._sink, self._runtime)
            self._runtime.provide(log_sink_key, self._sink)
        if self._started:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(sink.start())
            except RuntimeError:
                pass

    def _bind_runtime_to_sink(self, sink: LogSink, runtime: Runtime) -> None:
        bind_fn = getattr(sink, "bind_runtime", None)
        if callable(bind_fn):
            bind_fn(runtime)
        if isinstance(sink, CompositeLogSink):
            for child in sink.sinks:
                self._bind_runtime_to_sink(child, runtime)

    @property
    def level(self) -> LogLevel:
        return self._level

    @level.setter
    def level(self, value: LogLevel) -> None:
        if value not in _LEVELS:
            raise FlowingError(
                f"invalid log level: {value!r} (valid values: {', '.join(_LEVELS)})"
            )
        self._level = value

    def install(self, runtime: Runtime) -> None:
        self._runtime = runtime
        self._bind_runtime_to_sink(self._sink, runtime)
        runtime.provide(logging_plugin_key, self)
        runtime.provide(log_sink_key, self._sink)
        self.detected = frozenset(
            name
            for name in _EXTENSION_HOOK_POINTS
            if runtime.get_plugin(name, strict=False) is not None
        )

    async def start(self, runtime: Runtime) -> None:
        self._runtime = runtime
        self._started = True
        self._bind_runtime_to_sink(self._sink, runtime)
        await self._sink.start()

    async def shutdown(self) -> None:
        self._started = False
        await self._sink.close()


def use_logging(agent: Agent) -> None:
    """阶段二启用：在 ``setup()`` 中调用，按插件当前等级为本 Agent 挂钩。"""
    plugin: LoggingPlugin = agent.inject(logging_plugin_key)
    attached: set[str] = set()

    def _summarize(value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, (str, int, float, bool)):
            return value
        parts: list[str] = []
        for field_name in ("id", "name", "kind", "type", "topic", "source", "reason"):
            field_value = getattr(value, field_name, None)
            if field_value is None:
                continue
            if isinstance(field_value, Enum):
                field_value = field_value.value
            parts.append(f"{field_name}={field_value!r}")
        error = getattr(value, "error", None)
        if isinstance(error, BaseException):
            parts.append(f"error={type(error).__name__}")
        if not parts:
            return type(value).__name__
        return f"{type(value).__name__}({', '.join(parts)})"

    def _make_observer(hook_name: str):
        async def _observe(host: Agent, value: Any = None) -> Any:
            try:
                level = plugin.level
                if level == "OFF":
                    return value
                rendered = (
                    repr(value)[: plugin.max_value_repr]
                    if level == "DEBUG"
                    else _summarize(value)
                )
                record = LogRecord(
                    ts=_utc_ts(),
                    agent_id=host.node_id,
                    level=level,
                    hook=hook_name,
                    value=rendered,
                    handler_tag=None,
                    source="logging",
                )
                try:
                    sink: LogSink = host.inject(log_sink_key)
                except Exception:
                    sink = plugin.sink
                sink.emit(record)
            except Exception as exc:
                print(
                    f"[flowing.plugins.logging] agent {host.node_id} "
                    f"observer handler raised (hook={hook_name}, swallowed): {exc!r}",
                    file=sys.stderr,
                )
            return value

        return _observe

    def _attach(hook_name: str) -> None:
        if hook_name in attached:
            return
        attached.add(hook_name)
        agent.hooks._hook_points[hook_name](_make_observer(hook_name), by="logging")

    for _name in _INFO_HOOK_POINTS:
        _attach(_name)

    async def _attach_debug(host: Agent, _value: Any = None) -> None:
        level = plugin.level
        if level == "OFF":
            return
        if level == "DEBUG":
            for name in agent.hooks._hook_points:
                _attach(name)
            return
        for ext_name in plugin.detected:
            for name in _EXTENSION_HOOK_POINTS[ext_name]:
                if name in agent.hooks._hook_points:
                    _attach(name)

    agent.hooks.after_create(_attach_debug, by="logging")
    agent.hooks.after_recover(_attach_debug, by="logging")


__all__ = [
    "CompositeLogSink",
    "ConsoleLogSink",
    "DatabaseLogSink",
    "FileLogSink",
    "LogLevel",
    "LogRecord",
    "LogSink",
    "LoggingPlugin",
    "StdlibLogSink",
    "log_sink_key",
    "logging_plugin_key",
    "use_logging",
]
