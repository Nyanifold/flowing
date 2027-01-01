"""Transitional re-export for :mod:`flowing.plugins.logging`.

.. deprecated::
    Import from :mod:`flowing.plugins.logging` instead.
"""

from flowing.plugins.logging import (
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
