"""``flowing.plugins.logging`` —— 钩子链路日志扩展子包。

本包承载钩子链路日志扩展的全部公开符号：:class:`LoggingPlugin`（阶段一
插件）、:func:`use_logging`（阶段二启用）、观测契约
（:class:`LogRecord` / :class:`LogSink` / :data:`LogLevel` /
:data:`logging_plugin_key` / :data:`log_sink_key`）以及五种内置输出端
（:class:`FileLogSink` / :class:`DatabaseLogSink` / :class:`ConsoleLogSink` /
:class:`StdlibLogSink` / :class:`CompositeLogSink`）；对外 API 经本
``__init__`` 统一再导出。

.. seealso:: :mod:`flowing.plugins.logging.logging`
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
