"""``flowing._unstable.logging`` —— 已毕业至 :mod:`flowing.plugins.logging` 的过渡再导出。

本模块仅作为下一 minor 版本的兼容过渡层保留；新代码请直接从
:mod:`flowing.plugins.logging` 导入。
"""

from __future__ import annotations

import warnings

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

warnings.warn(
    "flowing._unstable.logging has graduated to flowing.plugins.logging; "
    "please update your imports to 'from flowing.plugins.logging import ...'.",
    DeprecationWarning,
    stacklevel=2,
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
