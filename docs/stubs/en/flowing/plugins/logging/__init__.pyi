"""Hook-chain logging extension subpackage.

This package exports the public symbols of the logging plugin:
:class:`LoggingPlugin`, :func:`use_logging`, the observation contract
(:class:`LogRecord`, :class:`LogSink`, :data:`LogLevel`,
:data:`logging_plugin_key`, :data:`log_sink_key`), and the five built-in sinks
(:class:`FileLogSink`, :class:`DatabaseLogSink`, :class:`ConsoleLogSink`,
:class:`StdlibLogSink`, and :class:`CompositeLogSink`).
"""

from flowing.plugins.logging.logging import (
    CompositeLogSink,
    ConsoleLogSink,
    DatabaseLogSink,
    FileLogSink,
    LogLevel,
    LogRecord,
    LogSink,
    LoggingPlugin,
    StdlibLogSink,
    log_sink_key,
    logging_plugin_key,
    use_logging,
)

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
