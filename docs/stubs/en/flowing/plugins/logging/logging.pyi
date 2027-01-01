"""Hook-chain logging plugin and pluggable one-way :class:`LogSink` abstraction.

This plugin records hook-trigger facts through a one-way observation channel
decoupled from Agent persistence storage:

- Exposes :class:`LogRecord`, :class:`LogSink`, :data:`logging_plugin_key`,
  and :data:`log_sink_key`.
- Ships five built-in sinks: :class:`FileLogSink`, :class:`DatabaseLogSink`,
  :class:`ConsoleLogSink`, :class:`StdlibLogSink`, and :class:`CompositeLogSink`.
- :class:`LoggingPlugin` follows the three-stage plugin lifecycle: synchronous
  ``install(runtime)``, asynchronous ``start(runtime)``, and ``shutdown()``.
- :func:`use_logging` resolves the active sink via ``agent.inject(log_sink_key)``
  (allowing per-Agent overrides via ``AgentConfig(provides={log_sink_key: ...})``)
  and works cleanly for ``Memory``, ``Noop``, and ``ephemeral`` Agents.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar, Literal, Protocol, TextIO, runtime_checkable

from flowing.agent import Agent
from flowing.plugins import Plugin
from flowing.runtime import Runtime

logging_plugin_key: str
"""Provide key used to retrieve the :class:`LoggingPlugin` instance."""

log_sink_key: str
"""Provide key used to retrieve the active :class:`LogSink` instance."""

LogLevel = Literal["OFF", "INFO", "DEBUG"]
"""Supported global logging levels."""


@dataclass(frozen=True)
class LogRecord:
    """Immutable structured hook/plugin observation record."""

    ts: str
    agent_id: str
    level: Literal["INFO", "DEBUG"]
    hook: str
    value: Any
    handler_tag: str | None = None
    source: str = "logging"
    extra: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this record to a JSON-compatible dictionary."""
        ...


@runtime_checkable
class LogSink(Protocol):
    """One-way log output sink contract.

    Contract invariants:
    - ``emit()`` is synchronous, non-blocking, and never raises.
    - Sinks provide no read/replay interface (strictly separate from persistence).
    - Sink failures are isolated and never poison core persistence stores.
    - ``start()`` and ``close()`` are idempotent.
    """

    @property
    def name(self) -> str: ...
    def emit(self, record: LogRecord) -> None: ...
    async def start(self) -> None: ...
    async def flush(self) -> None: ...
    async def close(self) -> None: ...


class FileLogSink:
    """JSONL file log sink with lazy directory creation and optional buffering."""

    def __init__(
        self,
        *,
        base_dir: str | Path | None = None,
        path: str | Path | None = None,
        name: str = "file",
        buffered: bool = False,
        max_queue_size: int = 4096,
    ) -> None: ...

    @property
    def name(self) -> str: ...
    @property
    def dropped_count(self) -> int: ...
    def bind_runtime(self, runtime: Runtime) -> None: ...
    def emit(self, record: LogRecord) -> None: ...
    async def start(self) -> None: ...
    async def flush(self) -> None: ...
    async def close(self) -> None: ...


class ConsoleLogSink:
    """Stream/terminal log sink supporting ``text`` and ``jsonl`` formats."""

    def __init__(
        self,
        *,
        stream: TextIO | None = None,
        min_level: Literal["INFO", "DEBUG"] = "INFO",
        fmt: Literal["text", "jsonl"] = "text",
        name: str = "console",
    ) -> None: ...

    @property
    def name(self) -> str: ...
    def emit(self, record: LogRecord) -> None: ...
    async def start(self) -> None: ...
    async def flush(self) -> None: ...
    async def close(self) -> None: ...


class StdlibLogSink:
    """Bridge sink forwarding records to Python's standard ``logging`` module."""

    def __init__(
        self,
        logger_name: str = "flowing.hooks",
        *,
        name: str = "stdlib",
    ) -> None: ...

    @property
    def name(self) -> str: ...
    def emit(self, record: LogRecord) -> None: ...
    async def start(self) -> None: ...
    async def flush(self) -> None: ...
    async def close(self) -> None: ...


class DatabaseLogSink:
    """One-way database log sink writing micro-batched records to a log table.

    Supports three mutually exclusive connection modes:
    - Shared SQLite/PostgreSQL backend pool (``backend="sqlite"`` / ``"pg"``).
    - Standalone WAL SQLite database file (``path="@/.flowing/logs.sqlite"``).
    - Standalone PostgreSQL DSN (``dsn="postgresql://..."``).
    """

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
    ) -> None: ...

    @property
    def name(self) -> str: ...
    @property
    def table_name(self) -> str: ...
    @property
    def dropped_count(self) -> int: ...
    @property
    def degraded(self) -> bool: ...
    def bind_runtime(self, runtime: Runtime) -> None: ...
    def emit(self, record: LogRecord) -> None: ...
    async def start(self) -> None: ...
    async def flush(self) -> None: ...
    async def close(self) -> None: ...


class CompositeLogSink:
    """Fan-out sink forwarding each record to multiple child sinks with fault isolation."""

    def __init__(self, sinks: Sequence[LogSink], *, name: str = "composite") -> None: ...

    @property
    def name(self) -> str: ...
    @property
    def sinks(self) -> tuple[LogSink, ...]: ...
    def add_sink(self, sink: LogSink) -> None: ...
    def emit(self, record: LogRecord) -> None: ...
    async def start(self) -> None: ...
    async def flush(self) -> None: ...
    async def close(self) -> None: ...


class LoggingPlugin(Plugin):
    """Hook-chain logging plugin managing level switches, plugin detection, and sinks."""

    name: ClassVar[str]
    namespace: ClassVar[str]
    dependencies: ClassVar[list[str]]
    detected: frozenset[str]
    max_value_repr: int

    def __init__(
        self,
        level: LogLevel = "INFO",
        *,
        max_value_repr: int = 500,
        sink: LogSink | None = None,
        sinks: Sequence[LogSink] | None = None,
    ) -> None: ...

    @property
    def sink(self) -> LogSink: ...
    def add_sink(self, sink: LogSink) -> None: ...
    @property
    def level(self) -> LogLevel: ...
    @level.setter
    def level(self, value: LogLevel) -> None: ...
    def install(self, runtime: Runtime) -> None: ...
    async def start(self, runtime: Runtime) -> None: ...
    async def shutdown(self) -> None: ...


def use_logging(agent: Agent) -> None:
    """Enable hook-chain observation logging for one Agent during ``setup()``."""
    ...
