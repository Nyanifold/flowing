"""``flowing.runtime`` —— Runtime 对象图根、常规入口 ``launch``、``@`` 上下文与 provide-inject 链终点。

.. rubric:: 功能介绍

本模块是 Flowing 框架的对象图根模块，承载：

- :class:`Runtime`：一个运行中的 flowing 子项目对应一个 Runtime 实例——它持有
  全部 Agent / Workflow 节点、已安装插件、全局工具注册表与
  agent 池，并对外提供扩展注册（``use`` / ``register_tool`` 等）、配置读取
  （``get_config`` 等）、节点管理（``create_agent`` / ``recover_agent`` /
  ``get_agent`` / ``archive_agent``）与观测（``snapshot``）API。
- :func:`launch`：Runtime 的常规创建入口，同时登记 ``@`` 项目根上下文。
- :func:`resolve`：模块级 ``@/`` 路径解析。
- :class:`flowing.provide.ProvideNode` 协议与 :func:`flowing.provide.inject_from`
  的再导出（定义见 :mod:`flowing.provide`；``__all__`` 同时保留本模块出口）。

``launch(path, **kwargs)`` 是项目装配的常规入口：它登记 ``@`` 上下文
（模块级 ``ContextVar``，按 asyncio Task 隔离——一个进程可同时运行多个
Runtime，并发 ``launch`` 互不串扰）、import 子项目入口 ``main.py`` 并
``await main(**kwargs)``。子项目 ``main()`` 在函数体内构造 Runtime（可任意
子类，``@`` 自动绑定）、``use`` 插件、``provide`` 注入、``mount`` 根节点，
并返回它。嵌入场景不经 ``launch``：显式传
``Runtime(project_root=..., persist_dir=...)`` 直接构造（``@/`` 全程锚
实例根，语义一致）。既未显式传 ``project_root`` 又无 ``@`` 上下文时构造
抛 ``RuntimeError``。

``launch`` 只负责把子项目拉起为 Runtime：不解析配置（配置读取经
:meth:`Runtime.get_config` 与宿主启动层（``flowing.interfaces`` 各入口））、不认识插件（插件经
:meth:`Runtime.install` 显式启用）、不决定新建还是恢复（那是子项目 ``main()``
的策略，如 ``main(resume: str | None = None)``）、不启动任何服务端口（暴露
方式由调用方决定，CLI / HTTP / Web / 测试 / 嵌入五种入口共用本函数）。
子项目入口永远是 Python ``main()`` 函数，没有声明式入口文件。

.. rubric:: 全局约定（跨符号、影响使用的约定）

async 方法约定：会触发钩子或触发异步管线的公开方法都是协程，调用时用
``await``——``launch`` / ``mount`` / ``create_agent`` / ``recover_agent`` /
``get_agent`` / ``archive_agent`` / ``archive_orphans`` / ``shutdown``。
不触发钩子的方法保持同步：``use`` / ``get_plugin`` / ``get_node`` /
``provide`` / ``inject`` / ``get_config`` / ``set_config`` / ``register_*`` /
``set_model_tags`` 等。

``@`` 上下文：``launch`` 登记的项目根在 asyncio 中按 Task 隔离——一个进程
可同时运行多个 Runtime，各自 ``@`` 解析与 ``project_root`` 互不串扰；
``launch`` 返回后复位上下文不影响已 spawn 的子 Task（它们已继承正确值）。
``resolve("@/...")`` 在 ``launch`` 登记后即可用（``main()`` 内构造 Runtime
之前也行）。``@`` 指向 flowing 子项目目录；宿主大工程自己的根是应用层
概念，经 ``provide`` 注入，不进 ``@/``。真正的进程级强隔离（多租户、
A/B 测试）用子进程，不靠多 Runtime。

provide-inject 链：Runtime 是链终点。``Runtime.provide(key, value)`` 注册
的值对全树所有节点可见（上溯终点）；同 key 重复 provide 是覆盖更新，
``inject`` 实时沿链查找、更新即刻可见。敏感信息（API key / 凭证）禁止经
``provide`` 传递——注入值沿链对后代节点可见。通用查找算法与节点协议见
:mod:`flowing.provide`。

配置读取：``get_config`` 的读取顺序是——``set_config`` 运行期覆盖层最
优先，其次为构造期浅合并结果（用户级 ``$FLOWING_CONFIG_HOME/config.yaml``
> 项目级 ``@/config.yaml`` > 框架推荐默认值）。环境变量与命令行参数不
直接进入本链：``FLOWING_*`` 环境变量由各自消费点直读，命令行参数经
``set_config`` 表达。浅合并在 ``Runtime()`` 构造时完成——合并完成后
任何时机均可调用 :meth:`Runtime.get_config`；合并前（典型即模块顶层
import 期）调用抛 :class:`flowing.errors.ConfigNotReadyError`。
``get_config`` 不做命名空间访问控制：任何代码可读任何命名空间，注册
只是“谁负责校验”的声明。

插件启用：``Runtime.install(plugin)`` 是插件启用入口（阶段一），按实参顺序
执行各插件的 ``install(runtime)``；插件在 install 中注册全局能力（工具 /
provide 值 / 配置命名空间 / Agent 类型 / Resource / 全局状态命名空间），
各 Agent 再在 ``setup()`` 中经 ``use_xxx(self)`` 做实例级启用（阶段二）。
依赖校验随 ``install()`` 增量执行：已装插件依赖图成环抛
:class:`flowing.errors.DependencyError` （报错现场即引入环的那次 ``install()``）；
依赖缺失只 ``warnings.warn`` 警告、不抛错（``install()`` 可分批）。未启用的
扩展对 Agent 零开销（不是被 skip）。

创建 / 恢复管线：``create_agent`` 与 ``recover_agent`` 是两个独立方法，
共用同一管线结构。两条管线 dispatch 四个生命周期钩子点——
``before_create`` / ``after_create`` （仅创建管线触发）与 ``before_recover`` /
``after_recover`` （仅恢复管线触发）。恢复管线时序：``_restore()`` （重放
session 目录日志）→ ``before_recover`` → ``setup`` → PENDING 检查 →
``_nodes`` 注册 → ``after_recover`` → 常驻工作循环 Task 启动。两条管线在
各自的一个新建实例上执行一次 ``setup()``——装配语义与执行它的实例
无关。钩子点全集与触发时机见 :mod:`flowing.hooks`。

观测：``Runtime.snapshot()`` 返回一致性只读快照（拉取通道；推送通道由
钩子系统承载）——节点表、agent 池、插件清单等一次性只读视图，全部字段
JSON 可序列化；``_provided`` 的值内容（凭证等敏感值）绝不进入快照。
完整字段契约见 :mod:`flowing.snapshot`。

关闭：``shutdown()`` 是“请求关闭”——递归 destroy 全部节点、插件收尾、
关闭全局状态视图、置位退出事件后返回；``await runtime`` 在事件置位后解除
阻塞，此时全部善后已完成。空 Runtime（未 mount）同样可 await / shutdown。
推荐调用顺序见 :func:`launch` 与各方法 docstring。

.. rubric:: 使用示例

.. code-block:: python

    # @/main.py —— 子项目入口（launch 会 import 并调用它）
    from flowing import Runtime

    async def main(resume: str | None = None) -> Runtime:
        runtime = Runtime()                      # @ 自动绑定到实例
        runtime.install(MyPlugin())              # 阶段一：安装插件
        runtime.provide("workspace_root", "/ws")
        if resume is not None:
            await runtime.recover_agent(resume)  # 恢复既有 agent
        else:
            await runtime.mount("@/root.fya")    # 新建根节点
        return runtime

    # 宿主进程 / CLI 内部：拉起并保持存活
    runtime = await launch("/path/to/flowing-project", resume="agent-xxx")
    await runtime                               # 阻塞至 shutdown()

.. seealso::

    :mod:`flowing.agent` —— ``Agent`` 基类与创建 / 恢复管线的另一半
    （``setup`` / 常驻工作循环）。
    :mod:`flowing.provide` —— provide-inject 链的节点协议与查找算法。
    :mod:`flowing.errors` —— 本模块抛出的异常层次。
    :mod:`flowing.plugins` —— ``Plugin`` 基类与扩展层约定。
"""

from __future__ import annotations   # 注解延迟求值，配合 TYPE_CHECKING 破注解级循环边

import asyncio
import contextlib
import json
import logging
import os
import secrets
import warnings

from collections.abc import AsyncIterator, Awaitable, Callable, Generator, Mapping, MutableMapping
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypeVar, overload

from ruamel.yaml import YAML   # 与 flowing.model 同一 yaml 库选型

from flowing.persistence import (
    AgentConfig,
    AgentPoolEntry,
    AgentStorageSummary,
    BackendRegistry,
    FilePersistenceBackend,
    FlushMode,
    MemoryPersistenceBackend,
    NoopPersistenceBackend,
    PersistenceBackend,
    PersistencePolicy,
    StateView,
)
from flowing.persistence.contracts import VALID_FLUSH_MODES
from flowing.persistence.validation import (
    RESERVED_RUNTIME_STATE_NAMES,
    validate_state_name,
)
from flowing.errors import (
    BackendNotFoundError,
    ConfigNamespaceConflictError,
    ConfigNotReadyError,
    DependencyError,
    MissingFieldError,
    MissingProvideError,
    PersistencePolicyError,
    ResourceNameConflictError,
    ResourceNotFoundError,
    UnknownHookPointError,
)
from flowing.params import ConfigKey, InjectionKey
from flowing.paths import resolve_path as _paths_resolve_path
from flowing.paths import to_project_path as _paths_to_project_path
from flowing.provide import ProvideNode, inject_from
from flowing.providers import ProviderRegistry, load_provider_candidates
from flowing.snapshot import AgentInfo, NodeInfo, RuntimeSnapshot
from flowing.builtins import register_builtins
from flowing.tool import Tool, ToolRegistry
from flowing.agent_registry import AGENT_NAMING, AgentRegistry   # AGENT_NAMING 为兼容 re-export（定义已迁 agent_registry；compiler/parser/agent 的局部 import 仍指向本模块）

if TYPE_CHECKING:
    from flowing.agent import Agent
    from flowing.plugins import Plugin

__all__ = [
    "AGENT_NAMING",
    "ProvideNode",
    "Runtime",
    "inject_from",
    "launch",
    "resolve",
]

T = TypeVar("T")

_logger = logging.getLogger("flowing.runtime")

_FRAMEWORK_CONFIG_DEFAULTS: dict[str, Any] = {
    "agent": {"timeout": 60, "max_turns": 20, "max_depth": 10},
    "runtime": {"log_level": "info"},
}
"""框架推荐默认值层（配置优先级链的最底层；已知 key 清单见
:meth:`Runtime.get_config` 的行为要点）。内部 API，不属稳定契约。
"""

_current_project_root: ContextVar[Path | None] = ContextVar(
    "_current_project_root", default=None)
_held_agent_locks: ContextVar[frozenset[tuple[int, str]]] = ContextVar(
    "_held_agent_locks", default=frozenset())
"""``@`` 项目根上下文的载体（内部 API，不属稳定契约）。

``launch`` 用 ``.set(Path(path).resolve())`` 登记、``.reset(token)`` 复位；
模块级 ``resolve()`` 与 ``Runtime.__init__`` 读同一 contextvar，保证两条
通道同源。asyncio 中 per-Task 隔离，是多 Runtime 并发的时序稳定机制。

行为边界：未登记时取值为 ``None``；用户代码不应直接读写本变量。

.. seealso:: :func:`flowing.runtime.launch`、:func:`flowing.runtime.resolve`
"""


async def launch(
    path: str | Path,
    main_file: str | None = None,
    **kwargs: Any,
) -> Runtime:
    """Runtime 的常规创建入口：登记 ``@`` 上下文，import 子项目入口并返回其 Runtime。

    .. rubric:: 功能介绍

    框架核心层函数。把一个 flowing 子项目目录拉起为配置完毕的 Runtime：
    子项目的入口 main 文件（缺省 ``<path>/main.py``；``main_file`` 指定替代
    路径，CLI 上以 ``-f`` 传入，支持绝对路径与 ``@`` 相对路径）必须导出
    ``async def main(**kwargs) -> Runtime``。``main()`` 在函数体内构造
    Runtime（可任意子类，``@`` 自动绑定到实例）、``use`` 插件、``provide``
    注入、``mount`` 根节点，并返回它。CLI / HTTP / Web / 测试 / 嵌入五种
    暴露方式共用此入口——调用方决定如何暴露 Runtime，框架不耦合暴露方式。

    新建 vs 恢复由子项目 ``main()`` 的装配方式决定：``mount()`` 指定固定
    ``agent_id`` 即幂等挂载——id 已在池中则走恢复管线，否则新建。框架不
    特殊处理 ``--resume`` 之类的参数——它们经本函数的 ``**kwargs`` 原样
    透传给 ``main(**kwargs)``。

    .. rubric:: 使用示例

    .. code-block:: python

        # @/main.py —— 子项目入口（launch 会 import 并调用它）
        from flowing import Runtime

        async def main() -> Runtime:
            runtime = Runtime()                      # @ 自动绑定到实例
            # 固定 agent_id → 幂等挂载：第二次启动走恢复，“同一个根回来了”
            await runtime.mount("@/root.fya", agent_id="agent-main")
            return runtime

    .. code-block:: python

        # 宿主进程 / CLI 内部
        runtime = await launch("/path/to/flowing-project")
        await runtime                                # 阻塞至 shutdown()

    .. rubric:: 行为要点

    - 时序：先登记 ``@`` 上下文（``path`` 解析为绝对路径），再 import 子项目
      main 文件并 ``await mod.main(**kwargs)``，``main()`` 返回后复位上下文。
      ``main()`` 内（构造 Runtime 之前）即可调用 ``flowing.resolve("@/...")``。
    - ``@`` 上下文按 asyncio Task 隔离：一个进程可同时 ``launch`` 多个子项目，
      各自 Runtime 的 ``project_root`` 互不串扰；复位发生在 ``main()`` 返回
      之后，已 spawn 的子 Task 不受影响（它们已继承正确值）。
    - ``**kwargs`` 原样透传给 ``main``，本函数不做参数变换（CLI 的
      ``--key value`` 规则由 ``flowing.interfaces.cli`` 负责）。
    - 返回值是 ``main()`` 返回的 Runtime——此时 Agent 已激活、工作循环
      Task 已就绪；若调用方不做 ``await runtime``，进程/任务随即无事可做。
    - 本函数只负责把子项目拉起为 Runtime：不解析配置、不认识插件、不决定
      “新建 vs 恢复”（由 ``main()`` 的装配方式决定）、不启动任何服务端口。

    :param path: flowing 子项目目录（普通文件系统路径，CLI 层不感知 ``@``）。
    :param main_file: 替代的 main 文件路径（可选；缺省 ``<path>/main.py``）。
    :param kwargs: 透传给子项目 ``main(**kwargs)`` 的任意参数。
    :return: 配置完毕的 ``Runtime``。
    :raises FileNotFoundError: 子项目缺少 main 文件时（import 失败的原生
        异常直接上抛，框架不包装——模块无 ``main`` 属性等其它原生异常同理）。

    .. seealso:: :func:`flowing.runtime.resolve`、:class:`flowing.runtime.Runtime`、
        :meth:`flowing.runtime.Runtime.mount`
    """
    import importlib.util

    token = _current_project_root.set(Path(path).resolve())   # 登记 @ 上下文（main() 内 resolve 与 Runtime() 均依赖）
    try:
        # import 子项目入口 main 文件（缺省 @/main.py，main_file 支持绝对路径与
        # @ 相对路径）；原生 import 异常直接上抛，框架不包装
        main_path = resolve(main_file) if main_file is not None else Path(path).resolve() / "main.py"
        spec = importlib.util.spec_from_file_location("flowing_subproject_main", main_path)
        mod = importlib.util.module_from_spec(spec)   # type: ignore[union-attr]
        spec.loader.exec_module(mod)   # type: ignore[union-attr]
        runtime: Runtime = await mod.main(**kwargs)   # **kwargs 原样透传，不做参数变换
        if runtime._lifecycle not in ("CLOSING", "CLOSED"):
            await runtime.start()   # 在复位 @ 上下文前确保两阶段启动已完成
        return runtime
    finally:
        _current_project_root.reset(token)   # main() 返回后复位；已 spawn 的子 Task 已继承正确值

def resolve(path: str) -> Path:
    """模块级 ``@/`` 路径解析：把 ``@/`` 前缀路径解析为当前 Task 项目根下的绝对 ``Path``。

    .. rubric:: 功能介绍

    读 ``launch`` 登记的 ``@`` 项目根上下文，把 ``@/`` 前缀路径解析为绝对
    路径。与 ``Runtime.__init__`` 读同一个上下文——两条通道同源；模块级
    函数形态使 ``main()`` 内加载配置文件等早期代码无需先持有 Runtime。

    .. rubric:: 使用示例

    .. code-block:: python

        import flowing

        async def main() -> Runtime:
            config = load_yaml(flowing.resolve("@/config.yaml"))   # Runtime() 之前也行
            runtime = Runtime()
            ...

    .. rubric:: 行为要点

    - ``path`` 以 ``@/`` 开头：返回 ``project_root / path[2:]``。
    - 非 ``@/`` 路径：不经 ``@`` 上下文处理，按普通 ``Path`` 语义返回
      （相对路径基于当前工作目录）。完整的前缀规则（``./`` / ``../`` /
      裸名）是 :meth:`Runtime.resolve_path` 的职责，本函数只负责 ``@/``。
    - 未经 ``launch`` 登记（上下文为空）时抛 ``RuntimeError``，不留静默回退。

    :param path: 待解析路径字符串。
    :return: 解析后的 ``Path``。
    :raises RuntimeError: 未经 ``flowing.launch`` 登记 ``@`` 上下文时抛出。

    .. seealso:: :func:`flowing.runtime.launch`、
        :meth:`flowing.runtime.Runtime.resolve_path`
    """
    root = _current_project_root.get()
    if root is None:
        raise RuntimeError("@ context not registered via flowing.launch; resolve() unavailable")
    if path.startswith("@/"):
        return root / path[2:]
    return Path(path)   # 非 @/ 路径：普通 Path 语义（完整前缀规则是 Runtime.resolve_path 的职责）


def _gen_node_suffix() -> str:
    """生成 node_id 的随机后缀（6 位 hex；内部 API，不属稳定契约）。

    独立成函数是测试接缝：撞注册表 / 撞目录的重生成路径经 monkeypatch
    本函数注入碰撞序列。唯一性由 create 管线的注册表 + 目录双重检查
    保证（6 位 hex 空间小，不依赖概率唯一）。
    """
    return secrets.token_hex(3)


def _check_pending(instance: "Agent", agent_type: str) -> None:
    """创建 / 恢复管线在 ``setup()`` 之后执行的 PENDING 检查器（内部 API）。

    扫实例 ``__dict__`` 与类 MRO 属性中的 ``PENDING`` 哨兵（含
    ``Parsable`` 包裹形态——``Parsable.source is PENDING``），命中即抛
    :class:`flowing.errors.MissingFieldError` （单字段结构（``field`` /
    ``agent_type``），多字段命中时报首个（定义序），其余待修复后下次
    创建再报）；``instance.hooks._pending_on`` 非空（``@on`` 暂记的钩子
    点在 setup 结束前未被 declare）→ 抛
    :class:`flowing.errors.UnknownHookPointError` （消息列出钩子点名与
    方法名）。
    """
    from flowing.parsable import PENDING, Parsable   # 局部 import：模块头依赖图保持单向

    for mapping in (vars(instance), *(vars(c) for c in type(instance).__mro__)):
        for field, value in mapping.items():
            if field.startswith("__"):
                continue
            if isinstance(value, Parsable):
                value = value.source   # Parsable 包裹形态：哨兵在 source 位
            if value is PENDING:
                raise MissingFieldError(field, agent_type)
    # 同帧结算 @on 暂记：目标钩子点未被 declare 即视为未消费
    if instance.hooks._pending_on:
        unclaimed = [f"{hook_name} (method {getattr(bound, '__name__', bound)})"
                     for bound, hook_name, _, _, _ in instance.hooks._pending_on]
        raise UnknownHookPointError(
            f"@on markers found no owning hook point: {'; '.join(unclaimed)}"
            " — hook point name misspelled, or the corresponding plugin/Composable is not enabled in setup()")


# ``ProvideNode`` 协议与 ``inject_from`` 统一上溯算法的定义在
# ``flowing.provide``；此处为 import + 再导出（``__all__`` 保留），
# ``flowing.runtime.ProvideNode`` / ``flowing.runtime.inject_from`` 同样可用。


class _AutoIdCollision(Exception):
    """内部信号：自动分配的 node_id 撞上既有池条目、归档墓碑或文件目录，需重抽后缀。"""


class Runtime:
    """子项目实例、对象图根与唯一全局容器。

    .. rubric:: 功能介绍

    一个 ``Runtime`` 对应一个运行中的 flowing 子项目：持有全部 Agent /
    Workflow 节点、已安装插件、全局工具
    注册表（``tool_registry``）与 agent 池，并提供扩展 API（``use`` /
    ``register_tool`` / ``provide`` / ``register_config_namespace`` 等）、
    节点管理（``create_agent`` / ``recover_agent`` / ``get_agent`` /
    ``archive_agent``）与观测通道（``snapshot``）。

    常规创建路径是 ``launch(path, **kwargs)`` 内由子项目 ``main()`` 构造（可任意
    子类）；嵌入场景可显式传 ``project_root`` 直接构造，不经 ``launch``。两种
    方式构造时均固化 ``project_root``、注册内置工具与标准子智能体、扫描
    provider 候选清单与 agent 池——均不实例化任何 Provider / Agent（懒加载
    原则）。既未显式传 ``project_root`` 又无 ``@`` 上下文时构造抛
    ``RuntimeError``。

    Runtime 是 provide-inject 链的终点：``Runtime.provide`` 注册的值对全树
    所有节点可见，``Runtime.inject`` 只查根级存储。

    .. rubric:: 行为要点

    - 创建即注册：Agent 诞生必经 ``_nodes`` 注册（结构保证“不可能创建而
      不注册”）。节点的遗忘分三档：

      - destroy（``Agent.destroy()``）：丢实例、从 ``_nodes`` 摘除，池 key
        与名录保留——可经 ``recover_agent`` / ``get_agent`` 现场恢复；
      - archive（``archive_agent``）：``_nodes`` / 池 / ``core`` 名录一并
        移除整棵子树，session 文件留档——运行时完全遗忘（``get_agent``
        返回 ``None``），重新引入需外部运维把 id 加回名录；
      - 删除：物理删除 session 目录 + 名录项，不可逆——框架不提供删除
        功能，应用层需要删除已有归档文件请自行实现（建议先归档再删除，
        避免活引用指向已消失的目录）。
    - ``shutdown()`` 的返回与 ``await runtime`` 解除阻塞表达“已关闭”的
      观测语义——不提供 ``status`` 字段之类的生命周期状态投影。
    - 一个进程可同时运行多个 Runtime（``@`` 上下文按 asyncio Task 隔离），
      互不共享存储。

    .. seealso:: :class:`flowing.agent.Agent`、
        :meth:`flowing.agent.Agent.register_state`
    """

    _nodes: dict[str, ProvideNode]
    """活体表（node_id → 节点实体；Agent / Workflow 均注册在内）。
    内部 API，不属稳定契约。
    """
    _plugins: dict[str, Any]
    """已安装插件表（插件 name → 实例），``get_plugin`` 的查询源。
    内部 API，不属稳定契约。
    """
    node_id: str
    """固定为 ``"runtime-0"`` （共享 ID 空间的 ``runtime-`` 前缀；单 Runtime 的
    共享 ID 空间内唯一——一个 Runtime 下不可能有多个 Runtime）；本 Runtime 是
    inject 链终点与 ``_nodes`` 中所有节点的最终亲节点，``__init__`` 时自注册为
    ``_nodes`` 首条目。参见 :class:`ProvideNode`。
    """
    runtime: "Runtime"
    """:class:`ProvideNode` 协议成员：链终点的 ``runtime`` 自指——Runtime 的
    ``runtime`` 指向自己，以此表达“本节点就是链终点”（``__init__`` 时
    真实赋值）。
    """
    project_root: Path
    """``@`` 上下文的固化值：``__init__`` 时从 ``project_root`` 参数或
    ``_current_project_root`` 读取（显式参数优先，归一化为绝对
    ``Path``）；``resolve_path("@/...")`` 的解析基准。只读语义，构造后
    不改。
    """
    tool_registry: ToolRegistry
    """全局工具注册表（规范名 → ``Tool``）；``register_tool`` 的写入目标；
    读取经 Agent 的 ``tool_call`` 按别名查 ``_tool_entries`` （见 ``flowing.tool``）。
    """
    provider_registry: ProviderRegistry
    """Provider 懒实例化表（providers.yaml 条目名 → ``Provider`` 实例）。
    ``Agent.provider_gen()`` 的 provider 懒获取入口；候选清单在构造期扫描
    完成后就位。adapter 类的进程级注册表是
    ``flowing.providers.provider._provider_adapters``，与本表（条目实例）
    分层。
    """
    _provided: dict[str, Any]
    """根级 provide 存储，inject 链终点；敏感信息（API key / 凭证）禁止进入。
    内部 API，不属稳定契约。
    """
    _config_overrides: dict[str, Any]
    """运行期配置覆盖层（``set_config`` 的写入目标）：``get_config`` 读取时
    优先于优先级链合并结果命中——“下游产品运行期复写框架配置”的通道
    （如 ``set_config("agent.timeout", ...)``）。不持久化（进程级，重启即
    失效；持久覆盖请改配置文件）。内部 API，不属稳定契约。
    """
    _config_namespaces: dict[str, Any]
    """配置命名空间注册表（命名空间 → 扩展声明的 schema）；注册只是“谁负责校验”
    的声明，不构成访问控制。内部 API，不属稳定契约。
    """
    _resources: dict[str, Any]
    """Resource 注册存储（name → 任意实例）；生命周期跨 Agent，独立于 provide 链。
    内部 API，不属稳定契约。
    """
    _agent_pool: dict[str, AgentPoolEntry]
    """agent 池注册表：``agent_id → AgentPoolEntry``（唯一权威来源为 ``pool_backend``）。内部 API。"""
    agent_registry: AgentRegistry
    """子 Agent 类型注册表（``ns::注册名`` → Agent 类；裸名视图 =
    ``default::`` / ``builtin::``，见 :class:`flowing.agent_registry.AgentRegistry`）；
    ``register_agent_type`` 的写入目标，``get_agent_class`` 的查找源。
    每个 Runtime 持有一个实例。
    """
    _states: dict[str, StateView]
    """全局持久化状态命名空间表（命名空间 → ``StateView``）；``start()`` 后包含 ``core`` 与 ``default``。内部 API。"""
    _state_backends: dict[str, str]
    """已打开的 Runtime 全局状态命名空间所绑定的后端名。内部 API。"""
    _persist_dir: Path
    """默认本地文件后端的持久化根目录（启动前可通过 ``set_persist_dir`` 修改，进入 ``STARTING_CORE`` 后冻结）。内部 API。"""
    _domain_id: str
    """项目/持久化域稳定标识（默认 ``"default"``，进入 ``STARTING_CORE`` 后冻结）。内部 API。"""
    _backend_registry: BackendRegistry
    """具名持久化后端注册表（默认预注册 ``"file"`` / ``"memory"`` / ``"noop"``）。内部 API。"""
    _pool_backend_name: str
    """托管 ``_agent_pool`` 的后端名（必须 ``supports_pool=True``）。内部 API。"""
    _default_agent_config: AgentConfig
    """Runtime 级默认 Agent 配置（4 级配置继承最底层）。内部 API。"""
    _agent_routes: dict[str, AgentConfig]
    """按 ``agent_type`` 路由的 Agent 配置覆盖表（4 级配置继承第 2 级）。内部 API。"""
    _runtime_state_routes: dict[str, str]
    """Runtime 全局状态命名空间路由表（namespace → backend_name）。内部 API。"""
    _lifecycle: str
    """两阶段启停状态机：``NEW → STARTING_CORE → STARTING_PLUGINS → RUNNING → CLOSING → CLOSED``。内部 API。"""
    _start_task: asyncio.Task[None] | None
    """单次共享启动任务句柄。内部 API。"""
    _shutdown_task: asyncio.Task[None] | None
    """单次共享关闭任务句柄。内部 API。"""
    _started_plugins: list[Any]
    """已成功完成 ``plugin.start()`` 的插件列表（用于失败逆序回滚）。内部 API。"""
    _agent_locks: dict[str, list[Any]]
    """进程内 per-``agent_id`` 生命周期互斥锁表（带引用计数清理）。内部 API。"""
    _agent_display_names: dict[str, str | None]
    """运行期界面展示名映射（供 serve ``PATCH /agents/{id}``，不篡改持久池）。内部 API。"""
    _model_tags_path: Path | None
    """模型标签文件路径（默认 ``~/.flowing/model-tags.yaml``，``FLOWING_MODEL_TAGS``
    环境变量优先；``set_model_tags`` 可编程覆盖）。模型标签是模型解析的
    常规通道，无默认文件时按“未定义标签回退 default、default 也缺报错”
    处理（见 ``flowing.model``）。内部 API，不属稳定契约。
    """
    _models_path: Path | None
    """models.yaml 来源路径（``set_models`` 赋值；构造期解析为
    ``FLOWING_MODELS_PATH`` / ``$FLOWING_CONFIG_HOME/models.yaml`` 的有效
    默认路径——``Agent._resolve_model_tag`` 要求两路径均非 ``None``，
    “未设定 → 默认路径”的现场求值由构造期的就地换算承担）。
    内部 API，不属稳定契约。
    """
    _providers_path: Path | None
    """providers.yaml 来源路径（``set_providers`` 赋值；默认 ``None`` =
    构造期解析的 ``FLOWING_PROVIDERS_PATH`` / 默认路径）。内部 API，不属
    稳定契约。
    """
    _shutdown_event: asyncio.Event
    """退出事件；``__await__`` 等待它，``shutdown()`` 末尾置位。
    内部 API，不属稳定契约。
    """
    _config_ready: bool
    """配置就绪闸：优先级链浅合并在 ``__init__`` 尾部同步完成前为
    ``False``，``get_config`` 未就绪即抛 ``ConfigNotReadyError``。
    内部 API，不属稳定契约。
    """
    _merged_config: dict[str, Any]
    """优先级链浅合并产物（点分扁平 key → 值）；``get_config`` 的第二读源
    （第一是 ``_config_overrides``）。内部 API，不属稳定契约。
    """
    env: MappingProxyType
    """``os.environ`` 只读视图——Parsable 渲染上下文的 ``env`` 入口
    （``{{ env.X }}`` 经 Jinja 的 attr→item 回退命中，env 直接以可点号
    引用对象进渲染上下文）。构造期建立，是 ``os.environ`` 的活视图。
    """

    def __init__(
        self,
        *,
        project_root: str | Path | None = None,
        persist_dir: str | Path | None = None,
        domain_id: str = "default",
        persistence_backends: Mapping[str, PersistenceBackend] | None = None,
        default_agent_config: AgentConfig | None = None,
        agent_routes: Mapping[str, AgentConfig] | None = None,
        pool_backend: str = "file",
    ) -> None:
        """构造 Runtime（同步、零持久化 IO）。"""
        if not isinstance(domain_id, str) or not domain_id.strip():
            raise ValueError(f"domain_id must be a non-empty string, got {domain_id!r}")
        if project_root is not None:
            self.project_root = Path(project_root).resolve()
        else:
            root = _current_project_root.get()
            if root is None:
                raise RuntimeError("Runtime() requires an explicit project_root when no @ context is registered via flowing.launch")
            self.project_root = root
        self.node_id = "runtime-0"
        self.runtime = self
        self._nodes = {self.node_id: self}
        self._plugins = {}
        self.tool_registry = ToolRegistry(project_root=self.project_root)
        self.agent_registry = AgentRegistry(project_root=self.project_root)
        register_builtins(self)
        self._provided = {}
        self._config_overrides = {}
        self._config_namespaces = {}
        self._resources = {}
        self._agent_pool = {}
        self._states = {}
        self._state_backends = {}
        self._agent_display_names = {}

        self._domain_id = domain_id
        if persist_dir is not None:
            self._persist_dir = self.resolve_path(str(persist_dir))
            self._persist_dir_explicit = True
        else:
            self._persist_dir = Path.cwd() / ".flowing"
            self._persist_dir_explicit = False

        # 注册内置三后端（零持久化 IO，真正初始化推迟到 start()）
        self._backend_registry = BackendRegistry()
        self._backend_registry.register(
            "file",
            FilePersistenceBackend(
                self._persist_dir,
                name="file",
                create_root_on_start=self._persist_dir_explicit,
            ),
        )
        self._backend_registry.register("memory", MemoryPersistenceBackend(name="memory"))
        self._backend_registry.register("noop", NoopPersistenceBackend(name="noop"))
        self._file_backend_explicit = bool(
            persist_dir is not None or (persistence_backends and "file" in persistence_backends)
        )
        if persistence_backends:
            for bname, backend in persistence_backends.items():
                self._backend_registry.register(bname, backend, replace=True)
                bind_root = getattr(backend, "set_project_root", None)
                if callable(bind_root):
                    bind_root(self.project_root)

        self._pool_backend_name = pool_backend
        # 提前校验构造期传入的 pool_backend 能力（fail-fast）
        pool_obj = self._backend_registry.get(pool_backend)
        if not pool_obj.supports_pool:
            raise PersistencePolicyError(
                f"pool_backend {pool_backend!r} does not support agent pool operations"
            )

        self._default_agent_config = (
            default_agent_config
            if default_agent_config is not None
            else AgentConfig(
                persistence=PersistencePolicy(messages="file", state="file"),
                flush_mode="write_behind",
            )
        )
        self._agent_routes = dict(agent_routes or {})
        self._runtime_state_routes = {}

        self._lifecycle = "NEW"
        self._start_task = None
        self._shutdown_task = None
        self._started_plugins = []
        self._agent_locks = {}
        self._creating_pool_entries: dict[str, AgentPoolEntry] = {}
        self._state_open_locks: dict[str, asyncio.Lock] = {}
        self._inflight_ops: int = 0
        self._inflight_idle: asyncio.Event = asyncio.Event()
        self._inflight_idle.set()

        config_home = Path(os.environ.get(
            "FLOWING_CONFIG_HOME", os.path.expanduser("~/.flowing")))
        self._model_tags_path = Path(os.environ.get(
            "FLOWING_MODEL_TAGS",
            str(config_home / "model-tags.yaml")))
        self._models_path = Path(os.environ.get(
            "FLOWING_MODELS_PATH",
            str(config_home / "models.yaml")))
        self._shutdown_event = asyncio.Event()
        self._providers_path = Path(os.environ.get(
            "FLOWING_PROVIDERS_PATH",
            str(config_home / "providers.yaml")))
        self.provider_registry = ProviderRegistry(load_provider_candidates(self._providers_path))
        self._config_ready = False
        self._merged_config = self._merge_config_layers()
        self._config_ready = True
        self.env = MappingProxyType(os.environ)

    @property
    def persist_dir(self) -> Path:
        """默认本地文件后端持久化根目录。"""
        return self._persist_dir

    @property
    def domain_id(self) -> str:
        """项目/持久化域稳定标识。"""
        return self._domain_id

    @property
    def backend_registry(self) -> BackendRegistry:
        """具名持久化后端注册表。"""
        return self._backend_registry

    def _require_pre_start(self, op_name: str) -> None:
        if self._lifecycle != "NEW":
            raise RuntimeError(
                f"{op_name}() can only be called before Runtime.start() (current state: {self._lifecycle})"
            )

    def set_domain_id(self, domain_id: str) -> None:
        """启动前设置持久化域标识（进入 ``STARTING_CORE`` 后冻结）。"""
        self._require_pre_start("set_domain_id")
        if not isinstance(domain_id, str) or not domain_id.strip():
            raise ValueError(f"domain_id must be a non-empty string, got {domain_id!r}")
        self._domain_id = domain_id

    def set_persist_dir(self, persist_dir: str | Path) -> None:
        """启动前设置默认文件后端根目录（进入 ``STARTING_CORE`` 后冻结）。"""
        self._require_pre_start("set_persist_dir")
        resolved = self.resolve_path(str(persist_dir))
        self._persist_dir = resolved
        self._persist_dir_explicit = True
        self._file_backend_explicit = True
        if self._backend_registry.has("file"):
            fb = self._backend_registry.get("file")
            if isinstance(fb, FilePersistenceBackend):
                fb.set_root(resolved, create_on_start=True)

    def register_persistence_backend(
        self,
        name: str,
        backend: PersistenceBackend,
        *,
        replace: bool = True,
    ) -> None:
        """启动前注册一个具名持久化后端。"""
        self._require_pre_start("register_persistence_backend")
        bind_root = getattr(backend, "set_project_root", None)
        if callable(bind_root):
            bind_root(self.project_root)
        if name == "file":
            self._file_backend_explicit = True
        self._backend_registry.register(name, backend, replace=replace)

    def get_persistence_backend(self, name: str) -> PersistenceBackend:
        """按名获取已注册持久化后端；不存在抛 :class:`BackendNotFoundError`。"""
        return self._backend_registry.get(name)

    def set_pool_backend(self, name: str) -> None:
        """启动前设置 Agent 池托管后端（必须已注册且 ``supports_pool=True``）。"""
        self._require_pre_start("set_pool_backend")
        backend = self._backend_registry.get(name)
        if not backend.supports_pool:
            raise PersistencePolicyError(
                f"pool_backend {name!r} does not support agent pool operations"
            )
        self._pool_backend_name = name

    def set_default_agent_config(self, config: AgentConfig) -> None:
        """设置 Runtime 级默认 Agent 配置（4 级配置继承最底层）。"""
        self._require_pre_start("set_default_agent_config")
        self._default_agent_config = config

    def set_agent_route(self, agent_type: str, config: AgentConfig) -> None:
        """为指定 ``agent_type`` 设置路由级 :class:`AgentConfig`（4 级配置继承第 2 级）。"""
        self._agent_routes[agent_type] = config

    def set_runtime_state_backend(self, namespace: str, backend: str) -> None:
        """启动前声明某个 Runtime 全局状态命名空间的持久化后端。"""
        self._require_pre_start("set_runtime_state_backend")
        validate_state_name(namespace, reserved=RESERVED_RUNTIME_STATE_NAMES)
        self._backend_registry.get(backend)
        self._runtime_state_routes[namespace] = backend

    def _get_pool_backend(self) -> PersistenceBackend:
        return self._backend_registry.get(self._pool_backend_name)

    def _has_node_or_pool_entry(self, node_id: str) -> bool:
        return node_id in self._nodes or node_id in self._agent_pool

    async def __aenter__(self) -> "Runtime":
        await self.start()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.shutdown()

    @contextlib.asynccontextmanager
    async def _admit_op(self) -> AsyncIterator[None]:
        """准入控制：在 CLOSING/CLOSED 阶段同步拒绝新生命周期操作，并在退出前通知 shutdown 排空。"""
        if self._lifecycle in ("CLOSING", "CLOSED"):
            raise RuntimeError(
                f"Runtime is {self._lifecycle.lower()}; cannot perform operation"
            )
        self._inflight_ops += 1
        self._inflight_idle.clear()
        try:
            yield
        finally:
            self._inflight_ops -= 1
            if self._inflight_ops <= 0:
                self._inflight_ops = 0
                self._inflight_idle.set()

    @contextlib.asynccontextmanager
    async def _lock_agent(self, agent_id: str) -> AsyncIterator[None]:
        """进程内 per-``agent_id`` 生命周期互斥锁（支持同 Task 嵌套重入防死锁 + 引用计数清理）。"""
        token_key = (id(self), agent_id)
        held = _held_agent_locks.get()
        if token_key in held:
            yield
            return
        entry = self._agent_locks.get(agent_id)
        if entry is None:
            entry = [asyncio.Lock(), 0]
            self._agent_locks[agent_id] = entry
        entry[1] += 1
        lock: asyncio.Lock = entry[0]
        try:
            async with lock:
                cv_token = _held_agent_locks.set(held | {token_key})
                try:
                    yield
                finally:
                    _held_agent_locks.reset(cv_token)
        finally:
            entry[1] -= 1
            if entry[1] <= 0 and self._agent_locks.get(agent_id) is entry:
                del self._agent_locks[agent_id]

    async def start(self) -> None:
        """显式执行两阶段单次共享启动（幂等；启动失败自动逆序回滚）。"""
        await self._ensure_started(allow_plugin_reentry=False)

    async def _ensure_started(self, *, allow_plugin_reentry: bool = False) -> None:
        if self._lifecycle in ("CLOSING", "CLOSED"):
            raise RuntimeError(
                f"Runtime is {self._lifecycle.lower()}; cannot perform operation"
            )
        if self._lifecycle == "RUNNING":
            return
        if self._start_task is not None:
            if asyncio.current_task() is self._start_task:
                if allow_plugin_reentry and self._lifecycle == "STARTING_PLUGINS":
                    return
                raise RuntimeError(
                    "re-entrant Runtime.start() / mount / create_agent / recover_agent "
                    "is forbidden during plugin.start()"
                )
            await asyncio.shield(self._start_task)
            if self._lifecycle != "RUNNING":
                raise RuntimeError(
                    f"Runtime failed to reach RUNNING state (current: {self._lifecycle})"
                )
            return

        self._start_task = asyncio.create_task(self._do_start())
        try:
            await self._start_task
        finally:
            if self._lifecycle != "RUNNING":
                self._start_task = None

    async def _do_start(self) -> None:
        self._lifecycle = "STARTING_CORE"
        try:
            # 1. 向未显式指定 domain_id / project_root 的后端传播运行时上下文
            for _, backend in self._backend_registry.items():
                bind_root = getattr(backend, "set_project_root", None)
                if callable(bind_root):
                    bind_root(self.project_root)
                setter = getattr(backend, "set_domain_id", None)
                if callable(setter):
                    setter(self._domain_id)

            # 2. 校验 pool_backend 能力并启动后端（未显式配置且未被任何路由引用的默认 file 后端跳过预启动）
            pool_backend = self._backend_registry.get(self._pool_backend_name)
            if not pool_backend.supports_pool:
                raise PersistencePolicyError(
                    f"pool_backend {self._pool_backend_name!r} does not support agent pool operations"
                )
            skip_backends: set[str] = set()
            if not self._file_backend_explicit and not self._is_backend_referenced("file"):
                skip_backends.add("file")
            await self._backend_registry.start(skip=frozenset(skip_backends))

            # 3. 经底层私有入口加载核心/默认 Runtime 状态袋（避免自等待）
            await self._open_runtime_state("core")
            await self._open_runtime_state("default")

            # 4. 扫描池表并清理前次崩溃遗留的 unfinished creating 条目
            active_entries, unfinished_creating = await pool_backend.list_agent_pool()
            self._agent_pool = dict(active_entries)
            for stale in unfinished_creating:
                _logger.warning(
                    "cleaning up unfinished creating pool entry from previous run: %s",
                    stale.agent_id,
                )
                await self._purge_stale_creating_entry(stale)
                await pool_backend.abort_creating_entry(stale.agent_id)

            # 5. 阶段二：按 install() 顺序异步启动各插件
            self._lifecycle = "STARTING_PLUGINS"
            self._started_plugins = []
            for plugin in list(self._plugins.values()):
                start_fn = getattr(plugin, "start", None)
                if callable(start_fn):
                    await start_fn(self)
                self._started_plugins.append(plugin)

            self._lifecycle = "RUNNING"
        except BaseException:
            # 失败/取消完整逆序回滚：已启动插件 → 已开全局袋 → 已启后端 → 复位状态
            for plugin in reversed(self._started_plugins):
                try:
                    await plugin.shutdown()
                except Exception:
                    _logger.exception(
                        "plugin %s raised during start rollback",
                        getattr(plugin, "name", "?"),
                    )
            self._started_plugins.clear()
            for view in list(self._states.values()):
                with contextlib.suppress(Exception):
                    await view._close()
            self._states.clear()
            self._state_backends.clear()
            self._agent_pool.clear()
            await self._backend_registry.close()
            self._lifecycle = "NEW"
            self._start_task = None
            raise

    def _is_backend_referenced(self, name: str) -> bool:
        """判断具名后端是否已被池、默认配置、路由表或 Runtime 状态路由引用。"""
        if self._pool_backend_name == name:
            return True
        if name in self._runtime_state_routes.values():
            return True
        for cfg in (self._default_agent_config, *self._agent_routes.values()):
            pol = cfg.resolved_persistence()
            if pol is not None and name in (pol.messages, pol.state, pol.resolved_core()):
                return True
        return False

    async def _purge_stale_creating_entry(self, entry: AgentPoolEntry) -> None:
        """启动扫池时仅在校验后端存储身份指纹匹配后清理未发布 creating 条目残留。"""
        policy = entry.persistence
        expected_ids = entry.backend_identities

        def _identity_verified(bname: str, backend_obj: PersistenceBackend) -> bool:
            expected = expected_ids.get(bname)
            if not expected:
                return False
            return backend_obj.storage_identity() == expected

        try:
            if self._backend_registry.has(policy.messages):
                mb = self._backend_registry.get(policy.messages)
                if _identity_verified(policy.messages, mb):
                    ms = mb.open_message_store(entry.agent_id, location=entry.location)
                    await ms.purge()
                else:
                    _logger.warning(
                        "skipping stale message purge for %s: backend %r identity mismatch",
                        entry.agent_id,
                        policy.messages,
                    )
        except Exception:
            _logger.exception("failed to purge stale message store for %s", entry.agent_id)
        for ns, bname in (
            ("core", policy.resolved_core()),
            ("state", policy.state),
            *entry.named_states.items(),
        ):
            try:
                if self._backend_registry.has(bname):
                    kb = self._backend_registry.get(bname)
                    if _identity_verified(bname, kb):
                        ks = kb.open_kv_store("agent", entry.agent_id, ns, location=entry.location)
                        await ks.purge()
                    else:
                        _logger.warning(
                            "skipping stale kv purge for %s/%s: backend %r identity mismatch",
                            entry.agent_id,
                            ns,
                            bname,
                        )
            except Exception:
                _logger.exception("failed to purge stale kv store %s/%s", entry.agent_id, ns)

    async def _open_runtime_state(
        self,
        namespace: str,
        *,
        backend: str | None = None,
    ) -> StateView:
        validate_state_name(namespace, reserved=RESERVED_RUNTIME_STATE_NAMES)
        ns_lock = self._state_open_locks.setdefault(namespace, asyncio.Lock())
        async with ns_lock:
            existing = self._states.get(namespace)
            if existing is not None:
                bound = self._state_backends.get(namespace)
                if backend is not None and bound is not None and backend != bound:
                    raise PersistencePolicyError(
                        f"runtime state {namespace!r} is already bound to backend {bound!r}, "
                        f"cannot rebind to {backend!r}"
                    )
                return existing
            route_default = self._runtime_state_routes.get(namespace, self._pool_backend_name)
            target_backend_name = backend if backend is not None else route_default
            backend_obj = self._backend_registry.get(target_backend_name)
            kv_store = backend_obj.open_kv_store("runtime", "runtime", namespace)
            view = StateView(kv_store)
            try:
                await view._load()
            except BaseException:
                with contextlib.suppress(Exception):
                    await view._close()
                raise
            self._states[namespace] = view
            self._state_backends[namespace] = target_backend_name
            return view

    def install(self, *plugins: Plugin) -> None:
        """安装插件（阶段一启用）：按实参顺序执行各插件的 ``install(runtime)``。

        .. rubric:: 功能介绍

        框架核心层方法，双层启用的第一层。插件在 ``install`` 中注册全局能力
        （工具 / provide 值 / 配置命名空间 / Agent 类型 / Resource / 全局
        状态命名空间），随后 Agent 在 ``setup()`` 中经 ``use_xxx(self)`` 做
        实例级启用（阶段二）；未启用的扩展对 Agent 零开销。插件声明式依赖
        （``dependencies``）的校验随本方法增量执行：已装插件依赖图成环抛
        :class:`flowing.errors.DependencyError` （报错现场即引入环的那次
        ``install()``）；依赖缺失只 ``warnings.warn`` 警告、不抛错（“声明了
        依赖但实际用不上”是合法形态，``install()`` 可分批）。

        .. rubric:: 使用示例

        .. code-block:: python

            runtime.install(SkillPlugin())
            runtime.install(CommPlugin(), GuardrailPlugin())   # 分批合法

        .. rubric:: 行为要点

        - 必须在 ``Runtime.start()`` 之前完成全部 ``install()``（包含首次
          ``mount()`` / ``create_agent()`` / ``recover_agent()`` 触发的隐式启动）；
          Runtime 进入启动后冻结插件安装表，再调 ``install()`` 抛 ``RuntimeError``。
        - 同名 provide key 重复注册是覆盖更新（由 ``provide`` 的覆盖语义
          承载，后者生效，inject 实时可见）。
        - 每次安装后对当前已装集合做依赖增量校验（成环抛错、缺失警告）；
          不实例化 Provider / Agent——``install`` 里调用
          ``await runtime.create_agent(...)`` 属违规用法，框架不阻止但行为
          不受支持。
        - 重复安装同名插件 → 后安装者报 ``ValueError`` （插件表 key 冲突，
          一个 Runtime 同时只装一个同名插件）。

        :param plugins: 待安装插件实例，按顺序 install。
        :raises RuntimeError: ``Runtime.start()`` 开始或完成之后再调用时。
        :raises flowing.errors.ConfigNamespaceConflictError: 插件注册了已被
            占用的配置命名空间时（经 ``register_config_namespace`` 抛出）。
        :raises flowing.errors.DependencyError: 安装后已装插件依赖图成环时。
        :raises ValueError: 重复安装同名插件时。

        .. seealso:: :meth:`flowing.runtime.Runtime.mount`、
            :class:`flowing.plugins.Plugin`
        """
        self._require_pre_start("install")
        for plugin in plugins:   # 按实参顺序执行 install；可分批调用
            if plugin.name in self._plugins:
                raise ValueError(
                    f"plugin installed twice: {plugin.name} — a plugin with the same name is already installed"
                    " (the later installer errors; the spec names no exception type — a programming error, so the builtin ValueError is used)")
            plugin.install(self)
            self._plugins[plugin.name] = plugin
        self._check_dependencies()   # 增量校验已装子图：成环抛 DependencyError；缺失 warnings.warn 不抛

    def get_plugin(self, name: str, *, strict: bool = True) -> Any | None:
        """按名查询已安装插件实例；``strict`` 标志兼容“直接用”与“探测”两种写法。

        .. rubric:: 功能介绍

        返回 ``install()`` 安装过的插件实例（查询源：``_plugins``，key 为
        ``plugin.name``）。未安装时的行为由 ``strict`` 决定：

        - ``strict=True`` （默认）：抛 ``KeyError``——直接用写法
          （``runtime.get_plugin("cron").plugin_dir``），未安装时立即以
          清晰异常失败，而非延迟到 ``None.plugin_dir`` 的
          ``AttributeError``；
        - ``strict=False``：返回 ``None``——探测写法
          （``if runtime.get_plugin("skill", strict=False) is not None: ...``）。

        默认取 ``True``：探测是有意主动触发的存在性检查，显式写
        ``strict=False`` 是意图的自我声明；“直接用”是更常见的形态，
        应享受更短的写法与更响亮的失败。

        .. rubric:: 使用示例

        .. code-block:: python

            # 直接用（默认形态）
            plugin_dir = runtime.get_plugin("cron").plugin_dir

            # 探测（显式关闭严格）
            if runtime.get_plugin("skill", strict=False) is not None:
                ...

        .. rubric:: 行为要点

        - 同步、只读查询，无副作用；不实例化插件（实例化只发生在
          ``install()``）、不触发 ``install``、不做依赖解析。
        - 同名插件重复安装已被 ``install()`` 拦截，本方法读到的必然是唯一实例。

        :param name: 插件的 ``name`` 类属性值（如 ``"cron"``）。
        :param strict: 未安装时是否抛 ``KeyError`` （默认 ``True``；传 ``False``
            则返回 ``None``，用于有意探测）。
        :returns: 插件实例，或未安装且 ``strict=False`` 时的 ``None``。
        :raises KeyError: ``strict=True`` （默认）且插件未安装。

        .. seealso:: :meth:`flowing.runtime.Runtime.install`、
            :class:`flowing.plugins.Plugin`、
            :meth:`flowing.runtime.Runtime.snapshot`
        """
        if strict:
            return self._plugins[name]   # 未安装 → KeyError（直接用写法的快速失败）
        return self._plugins.get(name)   # 未安装 → None（探测写法，须显式 strict=False）

    def _resolve_agent_config(
        self,
        agent_type: str,
        agent_class: type[Agent],
        caller_config: AgentConfig | None,
        parent_agent: Any,
    ) -> tuple[PersistencePolicy, str | Path | None, FlushMode, dict[Any, Any]]:
        """执行 4 级 AgentConfig 合并与合法性/亲子约束校验。

        合并优先级（低 → 高）：
        1. ``self._default_agent_config``
        2. ``self._agent_routes.get(agent_type)``
        3. ``getattr(agent_class, "default_agent_config", None)``
        4. ``caller_config``

        其中 ``persistence`` 采用整份 ``PersistencePolicy`` 替换；``provides`` 按键浅合并。
        """
        levels: list[AgentConfig | None] = [
            self._default_agent_config,
            self._agent_routes.get(agent_type),
            getattr(agent_class, "default_agent_config", None),
            caller_config,
        ]
        policy: PersistencePolicy = PersistencePolicy()
        session_dir: str | Path | None = None
        flush_mode: FlushMode = "write_behind"
        provides: dict[Any, Any] = {}
        explicit_policy_set = False

        for cfg in levels:
            if cfg is None:
                continue
            rp = cfg.resolved_persistence()
            if rp is not None:
                policy = rp
                if cfg is caller_config:
                    explicit_policy_set = True
            if cfg.session_dir is not None:
                session_dir = cfg.session_dir
            if cfg.flush_mode is not None:
                flush_mode = cfg.flush_mode
            if cfg.provides:
                provides.update(cfg.provides)

        # 亲子/祖先 ephemeral 约束（沿亲链上溯穿透中间 Workflow 节点）：
        # 任意祖先 Agent 为 ephemeral=True 时子默认继承；显式传 ephemeral=False 报错
        ancestor_ephemeral = False
        cur_anc = parent_agent
        visited_anc: set[str] = set()
        while cur_anc is not None and cur_anc is not self:
            cid = getattr(cur_anc, "node_id", None)
            if cid in visited_anc:
                break
            if cid is not None:
                visited_anc.add(cid)
            anc_policy: PersistencePolicy | None = getattr(
                cur_anc, "_persistence_policy", None
            )
            if anc_policy is not None and anc_policy.ephemeral:
                ancestor_ephemeral = True
                break
            next_pid = getattr(cur_anc, "_parent_id", None)
            cur_anc = self._nodes.get(next_pid) if next_pid else None

        if ancestor_ephemeral:
            if explicit_policy_set and not policy.ephemeral:
                raise PersistencePolicyError(
                    "cannot create a non-ephemeral child agent under an ephemeral parent/ancestor"
                )
            if not policy.ephemeral:
                msg_b = policy.messages
                state_b = policy.state
                core_b = policy.core
                if self._backend_registry.has(msg_b) and self._backend_registry.get(msg_b).is_persistent:
                    msg_b = "memory"
                if self._backend_registry.has(state_b) and self._backend_registry.get(state_b).is_persistent:
                    state_b = "memory"
                if core_b is not None and self._backend_registry.has(core_b) and self._backend_registry.get(core_b).is_persistent:
                    core_b = "memory"
                policy = PersistencePolicy(
                    messages=msg_b,
                    state=state_b,
                    core=core_b,
                    ephemeral=True,
                )

        if flush_mode not in VALID_FLUSH_MODES:
            raise ValueError(
                f"invalid flush_mode: {flush_mode!r} (valid: {', '.join(VALID_FLUSH_MODES)})"
            )

        # 校验所有引用到的后端均已注册，且 ephemeral=True 禁止绑定任何持久后端
        for role_name, bname in (
            ("messages", policy.messages),
            ("state", policy.state),
            ("core", policy.resolved_core()),
        ):
            backend_obj = self._backend_registry.get(bname)
            if policy.ephemeral and backend_obj.is_persistent:
                raise PersistencePolicyError(
                    f"ephemeral=True cannot bind {role_name} to persistent backend {bname!r}"
                )

        return policy, session_dir, flush_mode, provides

    def _compute_location_and_session_dir(
        self,
        policy: PersistencePolicy,
        session_dir: str | Path | None,
        node_id: str,
    ) -> tuple[dict[str, Any], Path | None]:
        """仅当策略绑定了 ``FilePersistenceBackend`` 时计算 ``location`` 与 ``_session_dir``。"""
        file_backend: FilePersistenceBackend | None = None
        for bname in (policy.messages, policy.state, policy.resolved_core()):
            b = self._backend_registry.get(bname)
            if isinstance(b, FilePersistenceBackend):
                file_backend = b
                break
        if file_backend is None:
            return {}, None
        location = file_backend.format_location(session_dir, node_id)
        resolved_dir = file_backend.resolve_session_dir(location, node_id)
        return location, resolved_dir

    def _collect_backend_identities(
        self,
        policy: PersistencePolicy,
        named_states: Mapping[str, str] = (),
    ) -> dict[str, str]:
        names = {policy.messages, policy.state, policy.resolved_core()}
        if isinstance(named_states, Mapping):
            names.update(named_states.values())
        return {
            bname: self._backend_registry.get(bname).storage_identity()
            for bname in sorted(names)
        }

    def _validate_live_mount_config(
        self,
        live_agent: Any,
        agent_config: AgentConfig | None,
    ) -> None:
        """校验二次 ``mount(agent_id=...)`` 命中已存活实例（含 ephemeral）时的固化字段冲突。"""
        if agent_config is None:
            return
        req_policy = agent_config.resolved_persistence()
        if req_policy is not None and req_policy != live_agent._persistence_policy:
            raise PersistencePolicyError(
                f"mount({live_agent.node_id!r}): persistence policy {req_policy!r} conflicts with "
                f"existing active agent policy {live_agent._persistence_policy!r}"
            )
        if agent_config.session_dir is not None:
            req_loc, _ = self._compute_location_and_session_dir(
                live_agent._persistence_policy,
                agent_config.session_dir,
                live_agent.node_id,
            )
            if req_loc != live_agent._storage_location:
                raise PersistencePolicyError(
                    f"mount({live_agent.node_id!r}): session_dir {agent_config.session_dir!r} conflicts "
                    f"with existing location {live_agent._storage_location!r}"
                )

    async def mount(
        self,
        node: str,
        *,
        agent_id: str | None = None,
        agent_config: AgentConfig | None = None,
        **kwargs: Any,
    ) -> ProvideNode:
        """挂载根节点（文件 → 根）：创建或恢复 ``parent_id=None`` 的 Agent 根。"""
        async with self._admit_op():
            await self._ensure_started()
            resolved = self.resolve_path(node)
            if not resolved.exists():
                raise FileNotFoundError(f"mount path does not exist: {resolved}")
            if resolved.is_file() and resolved.suffix != ".fya":
                raise ValueError(
                    f"mount only accepts .fya agent roots (file or directory): {node} — "
                    ".py agent roots go through create_agent; Workflow roots go through WorkflowPlugin.launch"
                )
            if agent_id is not None:
                async with self._lock_agent(agent_id):
                    live = self._nodes.get(agent_id)
                    if live is not None:
                        self._validate_live_mount_config(live, agent_config)
                        return live
                    if agent_id in self._agent_pool:
                        return await self._recover_agent_locked(
                            agent_id,
                            agent_config=agent_config,
                            **kwargs,
                        )
                    return await self._create_agent_locked(
                        node,
                        parent_id=None,
                        agent_id=agent_id,
                        agent_config=agent_config,
                        **kwargs,
                    )
            return await self.create_agent(
                node,
                parent_id=None,
                agent_id=None,
                agent_config=agent_config,
                **kwargs,
            )

    async def create_agent(
        self,
        agent_type: str,
        *,
        parent_id: str | None = None,
        agent_id: str | None = None,
        agent_config: AgentConfig | None = None,
        **kwargs: Any,
    ) -> Agent:
        """创建新 Agent（纯新建路径）：统一经 ``agent_config`` 传入框架配置，与 ``setup(**kwargs)`` 隔离。"""
        async with self._admit_op():
            await self._ensure_started()
            if agent_id is not None:
                async with self._lock_agent(agent_id):
                    return await self._create_agent_locked(
                        agent_type,
                        parent_id=parent_id,
                        agent_id=agent_id,
                        agent_config=agent_config,
                        **kwargs,
                    )

            agent_class = self.get_agent_class(agent_type)
            for _ in range(128):
                candidate = f"{agent_class._id_prefix}-{_gen_node_suffix()}"
                if candidate in self._agent_pool or candidate in self._nodes:
                    continue
                async with self._lock_agent(candidate):
                    if candidate in self._agent_pool or candidate in self._nodes:
                        continue
                    try:
                        return await self._create_agent_locked(
                            agent_type,
                            parent_id=parent_id,
                            agent_id=candidate,
                            agent_config=agent_config,
                            _explicit_id=False,
                            **kwargs,
                        )
                    except _AutoIdCollision:
                        continue
            raise RuntimeError(f"failed to allocate unique agent_id for {agent_type!r} after 128 attempts")

    async def _create_agent_locked(
        self,
        agent_type: str,
        *,
        parent_id: str | None,
        agent_id: str,
        agent_config: AgentConfig | None,
        _explicit_id: bool = True,
        **kwargs: Any,
    ) -> Agent:
        """已持 ``_lock_agent(agent_id)`` 后的创建主流程（单步原子发布 + 所有权证明回滚）。"""
        agent_class = self.get_agent_class(agent_type)
        resolved_parent_id = parent_id if parent_id is not None else self.node_id
        parent_node = self._nodes.get(resolved_parent_id)
        policy, req_session_dir, flush_mode, provides = self._resolve_agent_config(
            agent_type, agent_class, agent_config, parent_node
        )

        if agent_id in self._agent_pool or agent_id in self._nodes:
            if not _explicit_id:
                raise _AutoIdCollision()
            raise ValueError(
                f"agent_id already exists: {agent_id} — duplicate creation is not allowed "
                "(create requires the id to be absent; use recover_agent to restore)"
            )

        location, resolved_session_dir = self._compute_location_and_session_dir(
            policy, req_session_dir, agent_id
        )

        if resolved_session_dir is not None and resolved_session_dir.exists():
            if not _explicit_id and req_session_dir is None:
                raise _AutoIdCollision()
            raise FileExistsError(
                f"session directory already exists: {resolved_session_dir} — possibly an archived "
                "record (archive_agent) or a wrong session_dir / agent_id"
            )

        created_at = datetime.now(timezone.utc).isoformat()
        try:
            json.dumps(kwargs)
            persisted_args: dict[str, Any] = dict(kwargs)
        except TypeError:
            _logger.warning(
                "agent %s: args are not JSON-serializable; persisting pool entry with empty args",
                agent_id,
            )
            persisted_args = {}

        backend_identities = self._collect_backend_identities(policy)
        pool_entry = AgentPoolEntry(
            agent_id=agent_id,
            agent_type=agent_type,
            parent_agent_id=resolved_parent_id,
            created_at=created_at,
            args=persisted_args,
            persistence=policy,
            status="creating",
            named_states={},
            backend_identities=backend_identities,
            location=location,
        )

        pool_backend = self._get_pool_backend()
        reserved = False
        if not policy.ephemeral:
            res_task = asyncio.create_task(pool_backend.reserve_agent_entry(pool_entry))
            try:
                await asyncio.shield(res_task)
                reserved = True
            except ValueError:
                if not _explicit_id:
                    raise _AutoIdCollision() from None
                raise
            except FileExistsError:
                if not _explicit_id and req_session_dir is None:
                    raise _AutoIdCollision() from None
                raise
            except asyncio.CancelledError:
                # 若底层 shielded reserve 实际成功，必须立即撤回占坑防永久锁死 ID
                try:
                    await asyncio.shield(res_task)
                except BaseException:
                    pass
                else:
                    with contextlib.suppress(Exception):
                        await pool_backend.abort_creating_entry(agent_id)
                raise

        if reserved:
            self._creating_pool_entries[agent_id] = pool_entry

        instance: Agent = agent_class.__new__(agent_class)
        instance.node_id = agent_id
        instance.runtime = self
        instance._parent_id = resolved_parent_id
        instance._agent_type = agent_type
        instance._persistence_policy = policy
        instance._flush_mode = flush_mode
        instance._storage_location = dict(location)
        instance._session_dir = resolved_session_dir
        instance._bound_named_states = {}

        initialized_tree = False
        setup_started = False
        published = False
        init_task: asyncio.Task[None] | None = None
        pub_task: asyncio.Task[None] | None = None
        try:
            instance.__init__()
            init_task = asyncio.create_task(instance._tree_store.initialize())
            await asyncio.shield(init_task)
            initialized_tree = True
            setup_started = True
            for k, v in provides.items():
                instance.provide(k, v)
            kwargs = await instance.hooks.before_create.dispatch(instance, kwargs)
            await instance.setup(**kwargs)
            _check_pending(instance, agent_type)
            if "model" not in instance.__dict__:
                instance.model = instance._resolve_model_tag(instance.model_tag)

            # 发布前再检 Runtime 未停机，且若创建时指定了活体亲代节点则亲代节点仍存活
            if self._lifecycle in ("CLOSING", "CLOSED"):
                raise RuntimeError(
                    f"Runtime entered {self._lifecycle} before agent {agent_id!r} could publish"
                )
            if parent_node is not None and self._nodes.get(resolved_parent_id) is not parent_node:
                raise RuntimeError(
                    f"parent node {resolved_parent_id!r} is no longer active; aborting create of {agent_id!r}"
                )

            # 初始写入屏障：确保 setup() 内的初始状态/消息落盘后再单步发布为 active
            await instance._flush_all_stores()

            if not policy.ephemeral:
                try:
                    json.dumps(kwargs)
                    final_args: dict[str, Any] = dict(kwargs)
                except TypeError:
                    final_args = persisted_args
                final_named = dict(instance._state_bag_backends)
                final_identities = self._collect_backend_identities(policy, final_named)
                final_location = dict(instance._storage_location)
                published_entry = AgentPoolEntry(
                    agent_id=agent_id,
                    agent_type=agent_type,
                    parent_agent_id=resolved_parent_id,
                    created_at=created_at,
                    args=final_args,
                    persistence=policy,
                    status="active",
                    named_states=final_named,
                    backend_identities=final_identities,
                    location=final_location,
                )
                # 单步原子发布完整终态条目（无 publish/update 中间窗口；防取消半提交）
                pub_task = asyncio.create_task(
                    pool_backend.publish_agent_entry(agent_id, published_entry)
                )
                await asyncio.shield(pub_task)
                published = True
                self._creating_pool_entries.pop(agent_id, None)
                self._agent_pool[agent_id] = published_entry

            self._nodes[agent_id] = instance
            await instance.hooks.after_create.dispatch(instance)
            instance._loop_task = asyncio.create_task(instance._work_loop())
            return instance
        except BaseException:
            # 若在 initialize() 或 publish_agent_entry() 期间被取消，先等底层原子操作落定
            # 以获知真实提交状态，避免误删已发布的 active 数据或遗留孤立 tree 根
            if init_task is not None and not initialized_tree:
                try:
                    await asyncio.shield(init_task)
                except BaseException:
                    pass
                else:
                    initialized_tree = True
            if pub_task is not None and not published:
                try:
                    await asyncio.shield(pub_task)
                except BaseException:
                    pass
                else:
                    published = True

            self._creating_pool_entries.pop(agent_id, None)
            self._nodes.pop(agent_id, None)
            self._agent_pool.pop(agent_id, None)
            loop_task = instance.__dict__.get("_loop_task")
            if loop_task is not None and not loop_task.done():
                loop_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await loop_task
            await instance._close_all_stores_best_effort()
            if published:
                # 已发布的条目在取消或 after_create 失败时转为 archived 墓碑（不删盘、不留悬空 active）
                with contextlib.suppress(Exception):
                    await pool_backend.archive_agent_entry(agent_id)
            else:
                # 仅清理已证明归属本次创建的存储，绝不误删胜出者的既有文件
                await instance._purge_all_stores_best_effort(
                    tree_initialized=initialized_tree,
                    kv_created=setup_started,
                )
                if reserved:
                    with contextlib.suppress(Exception):
                        await pool_backend.abort_creating_entry(agent_id)
            raise

    async def recover_agent(
        self,
        agent_id: str,
        *,
        agent_config: AgentConfig | None = None,
        **override_args: Any,
    ) -> Agent:
        """按已有 ``agent_id`` 恢复 Agent（严格亲→子锁序、固化字段与存储指纹校验）。"""
        async with self._admit_op():
            await self._ensure_started()
            entry = self._agent_pool.get(agent_id)
            if entry is None:
                raise KeyError(agent_id)

            parent_id = entry.parent_agent_id
            if parent_id != self.node_id and parent_id not in self._nodes:
                if parent_id in self._agent_pool:
                    await self.recover_agent(parent_id)
                else:
                    warnings.warn(
                        f"recover_agent: parent node {parent_id} of {agent_id} is dangling "
                        "(not in _nodes nor in the pool) — continuing to restore this node as an orphan; "
                        "inject lookup will end with MissingProvideError at the break; clean up via "
                        "archive_orphans()"
                    )

            async with self._lock_agent(agent_id):
                return await self._recover_agent_locked(
                agent_id,
                agent_config=agent_config,
                **override_args,
            )

    async def _recover_agent_locked(
        self,
        agent_id: str,
        *,
        agent_config: AgentConfig | None = None,
        **override_args: Any,
    ) -> Agent:
        """已持 ``_lock_agent(agent_id)`` 后的恢复主流程。"""
        # Double-check：并发恢复已被先到者完成时直接返回活实例（先校固化字段）
        existing_live = self._nodes.get(agent_id)
        if existing_live is not None:
            self._validate_live_mount_config(existing_live, agent_config)
            return existing_live  # type: ignore[return-value]

        entry = self._agent_pool.get(agent_id)
        if entry is None:
            raise KeyError(agent_id)

        # 1. 校验显式传入 agent_config 的固化字段与池记录一致性
        if agent_config is not None:
            req_policy = agent_config.resolved_persistence()
            if req_policy is not None and req_policy != entry.persistence:
                raise PersistencePolicyError(
                    f"recover_agent({agent_id!r}): explicit persistence policy {req_policy!r} "
                    f"conflicts with pooled policy {entry.persistence!r}"
                )
            if agent_config.session_dir is not None:
                req_loc, _ = self._compute_location_and_session_dir(
                    entry.persistence, agent_config.session_dir, agent_id
                )
                if req_loc != entry.location:
                    raise PersistencePolicyError(
                        f"recover_agent({agent_id!r}): explicit session_dir {agent_config.session_dir!r} "
                        f"conflicts with pooled location {entry.location!r}"
                    )

        # 2. 校验后端身份指纹（防同名别名换库静默读空）
        for bname, expected_identity in entry.backend_identities.items():
            backend_obj = self._backend_registry.get(bname)
            actual_identity = backend_obj.storage_identity()
            if actual_identity != expected_identity:
                raise PersistencePolicyError(
                    f"recover_agent({agent_id!r}): backend {bname!r} storage identity changed "
                    f"(expected {expected_identity!r}, got {actual_identity!r})"
                )

        agent_class = self.get_agent_class(entry.agent_type)
        parent_node = self._nodes.get(entry.parent_agent_id)
        # 仅合并运行期字段（flush_mode / provides）
        _, _, flush_mode, provides = self._resolve_agent_config(
            entry.agent_type,
            agent_class,
            AgentConfig(
                flush_mode=agent_config.flush_mode if agent_config else None,
                provides=agent_config.provides if agent_config else {},
            ),
            parent_node,
        )

        # 回绑 file session_dir（若有）
        resolved_session_dir: Path | None = None
        for bname in (
            entry.persistence.messages,
            entry.persistence.state,
            entry.persistence.resolved_core(),
            *entry.named_states.values(),
        ):
            b = self._backend_registry.get(bname)
            if isinstance(b, FilePersistenceBackend):
                resolved_session_dir = b.resolve_session_dir(entry.location, agent_id)
                break

        args: dict[str, Any] = dict(entry.args)
        args.update(override_args)

        instance: Agent = agent_class.__new__(agent_class)
        instance.node_id = agent_id
        instance.runtime = self
        instance._parent_id = entry.parent_agent_id
        instance._agent_type = entry.agent_type
        instance._persistence_policy = entry.persistence
        instance._flush_mode = flush_mode
        instance._storage_location = dict(entry.location)
        instance._session_dir = resolved_session_dir
        instance._bound_named_states = dict(entry.named_states)

        try:
            instance.__init__()
            for k, v in provides.items():
                instance.provide(k, v)
            await instance._restore()
            args = await instance.hooks.before_recover.dispatch(instance, args)
            await instance.setup(**args)
            _check_pending(instance, entry.agent_type)
            if "model" not in instance.__dict__:
                instance.model = instance._resolve_model_tag(instance.model_tag)
            if self._lifecycle in ("CLOSING", "CLOSED"):
                raise RuntimeError(
                    f"Runtime entered {self._lifecycle} before agent {agent_id!r} could recover"
                )
            self._nodes[agent_id] = instance
            await instance.hooks.after_recover.dispatch(instance)
            instance._loop_task = asyncio.create_task(instance._work_loop())
            return instance
        except BaseException:
            self._nodes.pop(agent_id, None)
            loop_task = instance.__dict__.get("_loop_task")
            if loop_task is not None and not loop_task.done():
                loop_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await loop_task
            await instance._close_all_stores_best_effort()
            raise

    def get_node(self, node_id: str, *, strict: bool = True) -> ProvideNode | None:
        """按 ID 从 ``_nodes`` 取节点（共享 ID 空间单点查表）。

        .. rubric:: 功能介绍

        框架核心层方法，``inject_from`` 上溯与销毁子树定位的查表入口。
        节点 ID 带类型前缀（``runtime-`` / ``workflow-`` / ``agent-``），
        看 ID 即知类型，单个查表即可覆盖全部节点。

        .. rubric:: 使用示例

        .. code-block:: python

            parent = runtime.get_node(
                runtime.snapshot(keys={"nodes"}).nodes[agent.node_id].parent_id)

        .. rubric:: 行为要点

        - 只查活实例注册表；已 ``destroy()`` 的节点不在其中
          （其池记录 / session 仍保留，属 ``get_agent`` 的现场恢复语义）。
        - 不触发任何恢复逻辑。
        - ``strict`` （与 :meth:`get_plugin` 同构）：``True`` （默认）未命中
          抛 ``KeyError``——直接用写法（``inject_from`` 上溯依赖此形态）；
          ``False`` 未命中返回 ``None``——探测写法。

        :param node_id: 节点 ID（带前缀）。
        :param strict: 未命中时是否抛 ``KeyError`` （默认 ``True``；传
            ``False`` 返回 ``None``，用于有意探测）。
        :return: 节点实例；``strict=False`` 且未注册时为 ``None``。
        :raises KeyError: ``strict=True`` （默认）且 ``node_id`` 未注册时。

        .. seealso:: :meth:`flowing.runtime.Runtime.get_agent`、
            :func:`flowing.runtime.inject_from`
        """
        if strict:
            return self._nodes[node_id]   # 未注册即 KeyError（直接用写法的快速失败）
        return self._nodes.get(node_id)   # strict=False：探测写法，未注册 -> None

    async def get_agent(self, agent_id: str, *, strict: bool = False) -> Agent | None:
        """按 ``agent_id`` 查 agent 池；池记录存在但实例不存在时现场恢复。

        .. rubric:: 功能介绍

        框架核心层方法，统一语义“有 key 无 value → 现场恢复”的入口：
        池中有活实例直接返回；池记录存在但实例不存在（主 agent 恢复后
        未实例化的子 agent、或已 ``destroy()`` 但 session 保留的子 agent）
        时，内部走 ``recover_agent(agent_id)`` 现场重建后返回。调用方无需
        区分“从未实例化”与“已销毁”——恢复后上下文延续（“同一个子
        agent”有记忆）；恢复代价与树大小无关（主 agent 恢复不递归子
        agent）。

        .. rubric:: 使用示例

        .. code-block:: python

            agent = await runtime.get_agent(child_id)
            result = await agent.query(...)         # 恢复后继续调用

        .. rubric:: 行为要点

        - 现场恢复流程：查池 → 见 key 无 value → 按池元数据
          ``agent_type`` 重建实例并重放该 agent session 目录（消息级树 /
          状态）→ 返回实例（细节见 :meth:`recover_agent`）。
        - 因可能触发异步恢复管线，本方法是协程。
        - 不递归恢复子 agent 的子 agent（逐层惰性）；不做模糊匹配。
        - ``strict`` （与 :meth:`get_plugin` 同构）：``False`` （默认）完全
          不在池中返回 ``None``——探测写法；``True`` 完全不在池中抛
          ``KeyError``——直接用写法。strict 只作用于“完全不在池”；在池
          的活体 / 现场恢复路径不受其影响。

        :param agent_id: 池注册表中的 agent id。
        :param strict: 完全不在池中时的行为（默认 ``False`` 返回 ``None``；
            传 ``True`` 抛 ``KeyError``）。
        :return: 活 Agent 实例（原有的或现场恢复的）；``strict=False`` 且
            完全不在池中时为 ``None``。
        :raises KeyError: ``strict=True`` 且 ``agent_id`` 完全不在池中时。

        .. seealso:: :meth:`flowing.runtime.Runtime.recover_agent`、
            :meth:`flowing.agent.Agent.destroy`
        """
        async with self._admit_op():
            await self._ensure_started()
            # 若目标不在活体表但在池中，先于取子锁前经 recover_agent 按亲→子锁序恢复
            if agent_id not in self._nodes and agent_id in self._agent_pool:
                return await self.recover_agent(agent_id)
            async with self._lock_agent(agent_id):
                live = self._nodes.get(agent_id)
                if live is not None:
                    return live
                if agent_id in self._agent_pool:
                    return await self.recover_agent(agent_id)
            if strict:
                raise KeyError(agent_id)
            return None

    async def stat_agent(self, agent_id: str) -> AgentStorageSummary:
        """查询单个 Agent 的轻量存储摘要（唯一摘要来源：``MessageStore.stat()``）。"""
        await self._ensure_started()
        live = self._nodes.get(agent_id)
        if live is not None and hasattr(live, "_tree_store"):
            return await live._tree_store.stat()  # type: ignore[attr-defined]
        entry = self._agent_pool.get(agent_id)
        if entry is None:
            raise KeyError(agent_id)
        backend = self._backend_registry.get(entry.persistence.messages)
        store = backend.open_message_store(agent_id, location=entry.location)
        try:
            return await store.stat()
        finally:
            await store.close()

    async def _teardown_workflow_child(self, child_id: str, child: Any) -> None:
        """Workflow.destroy 级联清理子 Agent 的内部通道（允许在 CLOSING 期且复用已持锁）。"""
        policy = getattr(child, "_persistence_policy", None)
        if policy is not None and policy.ephemeral:
            if self._nodes.get(child_id) is child:
                await child.destroy()
            return
        if child_id in self._nodes or child_id in self._agent_pool:
            await self._archive_agent_internal(child_id, allow_closing=True)

    async def archive_agent(self, node_id: str) -> list[str]:
        """从运行时完全归档一个节点及其整棵子树（递归清除，保留文件）。"""
        async with self._admit_op():
            await self._ensure_started()
            return await self._archive_agent_internal(node_id, allow_closing=False)

    async def _archive_agent_internal(
        self,
        node_id: str,
        *,
        allow_closing: bool,
    ) -> list[str]:
        if not allow_closing and self._lifecycle in ("CLOSING", "CLOSED"):
            raise RuntimeError(f"Runtime is {self._lifecycle.lower()}; cannot archive_agent")
        if node_id not in self._nodes and node_id not in self._agent_pool:
            raise KeyError(node_id)

        def _collect_subtree(roots: list[str]) -> list[str]:
            ordered: list[str] = []
            q = list(roots)
            while q:
                cur = q.pop(0)
                if cur in ordered:
                    continue
                ordered.append(cur)
                for pid, entry in list(self._agent_pool.items()):
                    if pid not in ordered and entry.parent_agent_id == cur:
                        q.append(pid)
                for nid, node in list(self._nodes.items()):
                    if nid not in ordered and getattr(node, "_parent_id", None) == cur:
                        q.append(nid)
            return ordered

        async with contextlib.AsyncExitStack() as stack:
            locked_ids: list[str] = []
            locked_set: set[str] = set()
            # 按亲→子序逐层加锁并重扫，直至收敛为不动点（防止并发新发布子节点逃逸归档）
            while True:
                discovered = _collect_subtree([node_id])
                new_ids = [aid for aid in discovered if aid not in locked_set]
                if not new_ids:
                    break
                for aid in new_ids:
                    await stack.enter_async_context(self._lock_agent(aid))
                    locked_ids.append(aid)
                    locked_set.add(aid)

            to_archive = locked_ids
            pool_backend = self._get_pool_backend()

            # 1. 清理亲代侧 child_ids（仅针对活 Agent 亲节点）
            for aid in to_archive:
                entry = self._agent_pool.get(aid)
                parent_id: str | None = (
                    entry.parent_agent_id
                    if entry is not None
                    else getattr(self._nodes.get(aid), "_parent_id", None)
                )
                parent = self._nodes.get(parent_id) if parent_id else None
                if parent is not None and parent is not self and hasattr(parent, "_core_state"):
                    ids = dict(parent._core_state.get("child_ids", {}))
                    changed = False
                    for name, cid in list(ids.items()):
                        if cid == aid:
                            del ids[name]
                            changed = True
                    if changed:
                        parent._core_state["child_ids"] = ids
                    eph_ids = getattr(parent, "_ephemeral_child_ids", None)
                    if eph_ids:
                        for name, cid in list(eph_ids.items()):
                            if cid == aid:
                                del eph_ids[name]

            # 2. 预先移除并归档全部目标池条目（防止 Workflow.destroy 遇到休眠子节点反向重入死锁）
            for aid in to_archive:
                if aid in self._agent_pool:
                    self._agent_pool.pop(aid, None)
                    await pool_backend.archive_agent_entry(aid)
                self._agent_display_names.pop(aid, None)

            # 3. 销毁所有存活节点（自底向上；复用 _held_agent_locks 绝不死锁）
            for aid in reversed(to_archive):
                node = self._nodes.get(aid)
                if node is not None:
                    await node.destroy()

        return to_archive

    async def archive_orphans(self) -> list[str]:
        """归档全部 parent 悬空的池条目（孤儿），逐个递归连同各自子树。

        .. rubric:: 功能介绍

        框架核心层方法。枚举 ``_agent_pool`` 中 ``parent_agent_id`` 悬空
        的 Agent 条目（亲节点 id 既不在 ``_nodes`` 也不在 ``_agent_pool``），
        对每个经 :meth:`archive_agent` 递归归档（孤儿自身可能还有子树，
        一并清除）。返回全部被归档的 ``node_id`` 列表。

        孤儿从何而来：亲节点可能不持久化（如 Workflow 运行状态不落盘、
        崩溃后节点消失），而子 Agent 走标准创建管线持久化入池——崩溃重启
        后子条目 ``parent_agent_id`` 悬空。正常关闭路径由亲节点自身的
        ``destroy()`` 级联处理；崩溃路径无法执行级联，由本方法在恢复后
        运维清理。

        .. rubric:: 行为要点

        - 悬空判定：``parent_agent_id`` 非空，且不在 ``self._nodes`` 也
          不在 ``self._agent_pool``。根节点（亲节点为 ``runtime-0``，在
          ``_nodes`` 中）、活 Workflow 子代（亲节点在 ``_nodes``）、亲节点在池的
          条目均不判定为孤儿。
        - 每个孤儿经 :meth:`archive_agent` 递归归档（含其子树）；孤儿之间
          无亲子重叠（子条目因亲节点在池而不入选），归档安全。
        - 无孤儿 → 返回空列表（可随时调用）。
        - 不校验“parent 悬空”是否确由崩溃造成（也可能是亲节点被归档后的
          残留——归档亲节点本就递归含子，正常路径不产生，但本方法不区分来源，
          一律清理）。
        - 与 ``recover_agent`` 的关系：恢复遇孤儿亲节点只 ``warnings.warn``
          警告、继续恢复本节点，不自动归档——归档是显式运维动作，由本
          方法承载。

        :return: 全部被归档的 ``node_id`` 列表；无孤儿时为 ``[]``。

        .. seealso:: :meth:`flowing.runtime.Runtime.archive_agent`、
            :meth:`flowing.plugins.workflow.Workflow.destroy`
        """
        await self._ensure_started()
        orphans = [
            aid for aid, entry in self._agent_pool.items()
            if entry.parent_agent_id
            and entry.parent_agent_id not in self._nodes
            and entry.parent_agent_id not in self._agent_pool
        ]
        archived: list[str] = []
        for aid in orphans:
            if aid in self._agent_pool or aid in self._nodes:
                archived.extend(await self.archive_agent(aid))   # 递归归档含各自子树
        return archived

    def provide(self, key: str | InjectionKey[Any], value: Any) -> None:
        """根级 provide 注册（inject 链终点的供方）。

        .. rubric:: 功能介绍

        ``ProvideNode`` 协议实现。注册的值对全树所有节点可见（上溯终点）。
        应用层概念（宿主工程根、locale、trace adapter 等）经 provide 注入
        而非进 ``@/`` 路径体系。``InjectionKey[T]`` 仅作编译期类型标注；
        注入存储的 key 始终是字符串（``str(key)`` 归一），类型信息不跨
        节点传递。

        .. rubric:: 使用示例

        .. code-block:: python

            runtime.provide("locale", "zh")
            runtime.provide("workspace_root", workspace_root)

        .. rubric:: 行为要点

        - 影响 Agent 装配期（setup / 装配钩子）读取的 provide 值应在
          ``mount()`` / ``create_agent()`` 之前注册——装配期 inject 未命中
          即 ``MissingProvideError``；运行期 provide / 覆盖合法（inject
          实时查找即刻可见），是运行时变更的正规通道（如运行时切换
          locale）。
        - 同 key 重复 provide 是覆盖更新（后者生效）；``inject`` 每次实时
          沿链查找、不缓存，更新即刻对后续 inject 可见。防止插件间静默
          覆盖靠 ``InjectionKey`` / key 名的前缀约定（如 ``"comm:..."``），
          机制本身不拦截。
        - value 不做序列化、不进持久化；API key / 凭证等敏感信息禁止经
          provide 传递（注入值沿链对后代节点可见的安全边界）。

        :param key: provide key（字符串，或 ``InjectionKey`` 标注）。
        :param value: 任意对象。

        .. seealso:: :class:`flowing.runtime.ProvideNode`、
            :func:`flowing.runtime.inject_from`、
            :class:`flowing.params.InjectionKey`
        """
        k = str(key)   # InjectionKey[T] 仅编译期类型标注；注入存储的 key 始终是 str
        # 同 key 重复 provide = 覆盖更新（inject 实时查找即刻可见）
        self._provided[k] = value   # 敏感信息（API key / 凭证）禁止进入

    def inject(self, key: str | InjectionKey[T]) -> T:
        """根级 inject：在链终点（本 Runtime 的注入存储）查找，未命中抛错。

        .. rubric:: 功能介绍

        ``ProvideNode`` 协议实现，等价于 ``inject_from(self, self, key)``
        ——Runtime 没有亲节点，查找即终点，只查根级注入存储。

        .. rubric:: 使用示例

        .. code-block:: python

            locale = runtime.inject("locale")

        .. rubric:: 行为要点

        - 只查根级注入存储，无上溯（已是终点）。
        - 不查 ``_config_overrides`` / ``_resources`` （三个存储语义独立：
          provide 跟随节点生命周期，Resource 跨 Agent 树外直引，config
          覆盖层是运行期配置复写）。

        :param key: provide key。
        :return: 命中值。
        :raises flowing.errors.MissingProvideError: 未命中时，携带 ``key``。

        .. seealso:: :func:`flowing.runtime.inject_from`、
            :exc:`flowing.errors.MissingProvideError`
        """
        result: T = inject_from(self, self, key)   # 链终点查找（Runtime 无亲节点）
        return result

    def get_config(self, key: str | ConfigKey[T], default: T | None = None) -> T | None:
        """配置读取：返回运行期覆盖层或构造期浅合并后的最终值（实例方法）。

        .. rubric:: 功能介绍

        框架核心层方法。读取顺序：``set_config`` 运行期覆盖层最优先，其次
        为构造期浅合并结果（用户级 ``$FLOWING_CONFIG_HOME/config.yaml`` >
        项目级 ``@/config.yaml`` > 框架推荐默认值）。环境变量与命令行参数
        不直接进入本链——``FLOWING_*`` 由各自消费点直读，命令行参数经
        ``set_config`` 表达。``ConfigKey[T]`` 约束 ``default`` 的类型与
        泛型参数一致（mypy / pyright 可检查）。读取全部是实例方法，不存在
        “隐式拿到某个 Runtime”的旁路——调用方须持有 Runtime 实例。无
        命名空间访问控制：注册只是“谁负责校验”的声明，未注册命名空间
        静默保留、可自由读取。

        .. rubric:: 使用示例

        .. code-block:: python

            timeout = self.get_config("agent.timeout", default=60)   # Agent.setup 内
            lang = runtime.get_config("i18n.default_lang")           # 未注册命名空间也可读

        .. rubric:: 行为要点

        - 就绪时点：浅合并完成（``Runtime()`` 构造尾部）之前，典型即模块
          顶层 import 期，调用抛
          :class:`flowing.errors.ConfigNotReadyError`；合并完成后任何时机
          可调用（``setup()``、钩子回调、工具 callable、``main()`` 后续
          代码、插件运行期方法等），读取为现场求值（每次读取都重新计算，
          不缓存结果）。
        - 浅合并语义：同名 key 高优先级覆盖；未覆盖的 key 沿用低优先级值；
          列表值整列表覆盖（不合并）。
        - 读取顺序：``set_config`` 运行期覆盖层命中优先，其次为浅合并
          结果。
        - 不校验 key 属于哪个命名空间；不写回配置文件（写入走
          ``set_config``，不持久化）。
        - 已知核心 key 与默认值：``agent.timeout`` （60）、
          ``agent.max_turns`` （20）、``agent.max_depth`` （10）、
          ``runtime.log_level`` （``"info"``）。

        :param key: 配置 key（点分字符串或 ``ConfigKey[T]``）。
        :param default: key 不存在时的默认值；类型须与 ``ConfigKey[T]`` 一致。
        :return: 配置值或 ``default``。
        :raises flowing.errors.ConfigNotReadyError: 配置未就绪（合并完成前
            调用）时。

        .. seealso:: :meth:`flowing.runtime.Runtime.register_config_namespace`、
            :meth:`flowing.runtime.Runtime.set_config`、
            :class:`flowing.params.ConfigKey`
        """
        # 调用时机约束：优先级链合并完成（__init__ 尾部）之前——典型即模块
        # 顶层 import 期——调用抛 ConfigNotReadyError；就绪判定 = _config_ready
        # 闸（__dict__ 读取兼管子类 super().__init__() 之前的过早调用）
        if not self.__dict__.get("_config_ready", False):
            raise ConfigNotReadyError()   # 无字段叶子（固定英文提示消息）
        k = str(key)
        if k in self._config_overrides:
            return self._config_overrides[k]   # set_config 运行期覆盖层优先
        return self._merged_config.get(k, default)   # 浅合并产物（点分扁平 key）；未注册命名空间静默保留、可自由读取；ConfigKey[T] 约束 default 类型

    def set_config(self, key: str, value: Any) -> None:
        """运行期配置覆盖（写入覆盖层，``get_config`` 读取时最优先）。

        功能与动机：下游产品运行期复写框架配置的通道——``main()`` 内读
        产品自己的配置文件，命中则 ``runtime.set_config("agent.timeout",
        ...)`` 覆盖框架配置链的取值。

        .. rubric:: 使用示例

        .. code-block:: python

            product_cfg = load_yaml("config.local.yaml")   # 产品自己的文件
            if "agent.timeout" in product_cfg:
                runtime.set_config("agent.timeout", product_cfg["agent.timeout"])

        .. rubric:: 行为要点

        - 同 key 覆盖写（后写胜出）；不持久化（进程级，重启即失效——持久
          覆盖请改配置文件 / 环境变量）。
        - 即时生效语义以各读取方为准（``get_config`` 现场求值），框架不
          广播变更（无响应式系统）。

        :param key: 配置 key（点分字符串；可覆盖 ``agent.timeout`` /
            ``agent.max_turns`` / ``agent.max_depth`` /
            ``runtime.log_level`` 等已知 key，及扩展注册的命名空间 key）。
        :param value: 覆盖值。

        .. seealso:: :meth:`flowing.runtime.Runtime.get_config`
        """
        self._config_overrides[key] = value   # 同 key 覆盖写（后写胜出；不持久化）

    @property
    def config(self) -> dict[str, Any]:
        """项目配置合并视图（Parsable 渲染上下文的 ``config`` 入口）。

        优先级链浅合并产物的嵌套形态——模板里 ``{{ config.agent.timeout }}``
        逐级取值（Jinja attr→item 回退）；``get_config`` 消费的是点分扁平
        形态。现场反摊平，只读语义——改写返回的 dict 不回写框架。不含
        ``set_config`` 的运行期覆盖层（渲染上下文契约是“配置合并视图”，
        覆盖层只服务 ``get_config``）。
        """
        nested: dict[str, Any] = {}
        for dotted, value in self.__dict__.get("_merged_config", {}).items():
            parts = dotted.split(".")
            cursor = nested
            for part in parts[:-1]:
                nxt = cursor.setdefault(part, {})
                if not isinstance(nxt, dict):
                    break   # 叶子与命名空间撞名：保留先到者（配置组织异味，不报错）
                cursor = nxt
            else:
                cursor[parts[-1]] = value
        return nested

    @overload
    def get_resource(self, name: str) -> Any: ...
    @overload
    def get_resource(self, name: str, type_hint: type[T]) -> T: ...
    def get_resource(self, name: str, type_hint: type[T] | None = None) -> Any:
        """共享 Resource 读取；``type_hint`` 仅 IDE 推断，运行时不做 isinstance 校验。

        .. rubric:: 功能介绍

        框架核心层方法。Resource 是跨任务、跨 Agent 树共享的实例存储
        （知识库、连接池等），生命周期由 Runtime 管理、独立于任何 Agent——
        因此不走 inject 链（provide / inject 的值跟随 Agent 生命周期，
        Resource 在树外直引）。读写通道对称：``register_resource`` /
        ``get_resource`` 都是实例方法。Agent 便捷方法 ``Agent.get_resource()``
        委托 ``self.runtime``；工具 callable 经 ``caller.get_resource(...)``
        统一入口。

        .. rubric:: 使用示例

        .. code-block:: python

            # main.py
            runtime.register_resource("kb", KnowledgeBase("./index/docs"))

            # 工具 callable 内（框架自动注入 caller）
            async def search_kb(query: str, caller: Agent = None) -> list[str]:
                kb = caller.get_resource("kb", KnowledgeBase)
                return await kb.search(query)

        .. rubric:: 行为要点

        - name 未注册 → ``ResourceNotFoundError``。
        - ``type_hint`` 不做运行时校验（纯类型标注通道）。
        - 不惰性创建（Resource 在 ``mount()`` 前由 ``register_resource``
          显式注册完毕）；不经 provide 链查找。

        :param name: Resource 注册名。
        :param type_hint: 期望类型（仅类型检查器与 IDE 使用）。
        :return: 注册实例。
        :raises flowing.errors.ResourceNotFoundError: name 未注册时。

        .. seealso:: :meth:`flowing.runtime.Runtime.register_resource`、
            :meth:`flowing.agent.Agent.get_resource`
        """
        if name not in self._resources:
            raise ResourceNotFoundError(name)
        return self._resources[name]   # type_hint 仅 IDE 推断，运行时不做 isinstance 校验

    def register_tool(self, tool: Tool | str, *, namespace: str | None = None) -> None:
        """注册全局工具（``ns::规范名`` → ``Tool``，写入 ``tool_registry``）。

        .. rubric:: 功能介绍

        插件三类资源注册之一（插件 ``install`` 中的注册通道）。全局注册表
        存“可执行对象 + 默认 LLM 可见声明”，Agent 级差异由 ``ToolEntry``
        绑定层覆写，不改全局注册表。两种入参形态：

        - 已构造的 ``Tool`` 实例——直接注册；
        - 文件路径字符串（``.fya`` / ``.py``，支持 ``@/`` ``./`` 等前缀
          规则）——先经 ``ToolRegistry.get`` 的文件解析链构造出 Tool 再
          注册（插件随身携带的文件形态工具即在 ``install()`` 中经此通道
          解析注册；基准目录显式给出，不经 Agent 的 ``source_dir`` 链）。

        .. rubric:: 行为要点

        - ``ns::name`` 完整键（含命名空间）冲突时后注册者报错；注册只在 ``install`` 发生
          （运行时不增删全局注册状态）；Agent 侧按别名查 ``_tool_entries``
          （见 ``flowing.tool``）。
        - 命名空间：``namespace`` 显式指定时与文件路径无关（覆盖目录
          派生）；缺省时——实例形态落入 ``default::`` （裸名视图优先层——
          往 ``default::`` 注册与核心同名的工具即覆盖原生行为，被覆盖者
          仍可用 ``builtin::name`` 显式引用），文件形态从所在目录派生
          命名空间；自定义命名空间的资源只能以 ``ns::name`` 全限定名
          引用（命名空间规则见 :meth:`get_agent_class`）。

        :param tool: 已构造的 ``Tool`` 实例，或工具定义文件路径字符串
            （``.fya`` / ``.py``）。
        :param namespace: 命名空间；``None`` → 实例形态 ``"default"`` /
            文件形态按目录派生；显式指定时与文件路径无关。

        .. seealso:: :class:`flowing.tool.Tool`、:class:`flowing.tool.ToolEntry`、
            :attr:`flowing.runtime.Runtime.tool_registry`
        """
        if isinstance(tool, str):
            # 文件形态：经 ToolRegistry.get 的文件解析链构造并注册
            # （基准目录显式——插件包目录等，不经 Agent source_dir 链）；
            # get 内部已按目录派生注册命名空间，显式 namespace 时覆盖之
            tool = self.tool_registry.get(tool)   # 文件 → Tool（惰性解析链）
            if namespace is None:
                return   # get 已按目录派生注册，不再二次注册
        self.tool_registry.register(tool, namespace=namespace)   # ns::name 完整键（含命名空间）冲突时后注册者报错（由 ToolRegistry.register 承载）

    def register_agent_type(self, agent: type[Agent] | str, *,
                            name: str | None = None,
                            namespace: str | None = None) -> None:
        """注册子 Agent 类型（``ns::注册名`` → Agent 类），使任何 Agent 可以引用。

        .. rubric:: 功能介绍

        插件三类资源注册之一（插件 ``install`` 中的注册通道）；薄委托
        :meth:`flowing.agent_registry.AgentRegistry.register` / ``get``。
        注册表条目惰性——``get_agent_class`` 在 invoke / 创建时才解析类。
        注册表 key 为 ``ns::注册名``。两种入参形态（与 ``register_tool``
        同律）：

        - Agent 子类——直接注册；``name`` 缺省时从类名推断
          （``__name__``，PascalCase → kebab-case）；
        - 文件路径字符串（``.fya`` / ``.py``，``@/`` 前缀锚项目根）——
          先经 ``AgentRegistry.get`` 的文件解析链加载出类并按目录派生键
          注册；``name`` / ``namespace`` 显式给出时再按显式键追加注册
          （覆盖目录派生，与 ``register_tool`` 的显式 ``namespace`` 同义；
          ``./`` / ``../`` 形态无基准目录可用，会报错，插件随身文件请用
          ``@/`` 或绝对路径）。

        .. rubric:: 使用示例

        .. code-block:: python

            class MyPlugin(Plugin):
                def install(self, runtime: Runtime) -> None:
                    runtime.register_agent_type(PaymentAgent)   # name 缺省 → 类名推断 payment-agent
                    runtime.register_agent_type(PaymentAgent, name="payment-agent",
                                                namespace="myplugin")
                    # 引用方需写 myplugin::payment-agent

        .. rubric:: 行为要点

        - ``ns::name`` 完整键（含命名空间）冲突时后注册者抛
          ``AgentTypeConflictError``；注册只在 ``install`` 发生。
        - 类体写了 ``name`` 仅作一致性断言——与注册名（显式参数或类名
          推断值）不符抛 ``NameMismatchError``。
        - 命名空间：缺省落入 ``default::`` （裸名视图优先层，同名即覆盖
          核心内置类型）；建议（非强制）插件用自身注册名作命名空间
          （``myplugin::xxx``）；自定义命名空间的类型只能以全限定名引用
          （命名空间规则见 :meth:`get_agent_class`）。

        :param agent: Agent 子类，或 Agent 定义文件路径字符串
            （``.fya`` / ``.py``）。
        :param name: 注册名覆写；``None`` → 类形态从类名推断 /
            文件形态按文件身份。
        :param namespace: 命名空间（缺省 ``"default"``；文件形态缺省时
            按目录派生）。

        .. seealso:: :meth:`flowing.runtime.Runtime.get_agent_class`、
            :class:`flowing.agent_registry.AgentRegistry`、
            :class:`flowing.agent.Agent`
        """
        if isinstance(agent, str):
            # 文件形态：经 AgentRegistry.get 的文件解析链加载并注册
            # （@/ 锚项目根，不经 Agent source_dir 链）；get 内部已按目录
            # 派生键注册，name/namespace 全缺省时不再二次注册
            cls = self.agent_registry.get(agent)   # 文件 → Agent 类（惰性解析链）
            if name is None and namespace is None:
                return   # get 已按目录派生注册
            self.agent_registry.register(cls, name=name, namespace=namespace)   # 显式键追加注册（覆盖目录派生）
            return
        self.agent_registry.register(agent, name=name, namespace=namespace)   # ns::name 完整键冲突 → AgentTypeConflictError（由 AgentRegistry.register 承载）

    def register_config_namespace(self, name: str, schema: Any) -> None:
        """声明扩展的配置命名空间（“谁负责校验”的声明，非访问控制）。

        .. rubric:: 功能介绍

        框架只解析核心命名空间（``agent`` / ``runtime``），其余 key 透传给
        经本方法声明的扩展；扩展对已声明命名空间有完全控制权（校验、默认
        值、类型转换——经 ``schema`` 表达，具体形态由扩展自定）。未注册
        命名空间静默保留，``get_config()`` 可自由读取。

        .. rubric:: 使用示例

        .. code-block:: python

            runtime.register_config_namespace("i18n", I18nSchema)

        .. rubric:: 行为要点

        - 多扩展注册同一命名空间 → ``ConfigNamespaceConflictError``；
          注册只在 ``install`` 发生。

        :param name: 配置命名空间名（点分 key 的第一段）。
        :param schema: 扩展自定的校验 / 默认值 / 类型转换声明。

        .. seealso:: :meth:`flowing.runtime.Runtime.get_config`、
            :exc:`flowing.errors.ConfigNamespaceConflictError`
        """
        if name in self._config_namespaces:
            raise ConfigNamespaceConflictError(name)   # 多扩展注册同一命名空间
        self._config_namespaces[name] = schema   # 注册只是“谁负责校验”的声明，非访问控制

    def register_resource(self, name: str, instance: Any) -> None:
        """注册共享 Resource（name → 任意实例，不要求继承基类）。

        .. rubric:: 功能介绍

        与 ``get_resource`` 读写对称；Resource 生命周期跨 Agent（GB 级索引、
        连接池等加载一次全局共享）。与 provide / inject 的区分原则：值跟随
        Agent 生命周期 → provide / inject；跨 Agent 跨任务 → Resource。

        .. rubric:: 使用示例

        .. code-block:: python

            runtime.register_resource("kb", KnowledgeBase("./index/product-docs"))
            runtime.register_resource("order_db", DatabasePool(dsn))

        .. rubric:: 行为要点

        - name 在 Runtime 内全局唯一，重复注册 →
          ``ResourceNameConflictError``。
        - 必须在启动根 Agent（``mount()``）前完成。
        - 框架不代管 instance 的析构。

        :param name: Resource 注册名。
        :param instance: 任意实例。

        .. seealso:: :meth:`flowing.runtime.Runtime.get_resource`、
            :exc:`flowing.errors.ResourceNameConflictError`
        """
        if name in self._resources:
            raise ResourceNameConflictError(name)   # name 在 Runtime 内全局唯一
        self._resources[name] = instance   # 须在 mount() 前完成；框架不代管析构


    def snapshot(self, *, keys: set[str] | None = None) -> RuntimeSnapshot:
        """一致性只读快照：Runtime 全局状态的观测入口（拉取通道）。

        .. rubric:: 功能介绍

        返回 :class:`flowing.snapshot.RuntimeSnapshot`——节点表、插件清单、
        agent 池、provider 候选名、配置覆盖层、资源的一次性只读视图。
        供测试断言、repl ``/snapshot``、serve ``GET /snapshot`` 使用。
        插件状态不在快照中（框架不为插件提供快照命名空间挂载机制），经
        :meth:`get_plugin` 拿插件自己的只读 API 观测。

        .. rubric:: 使用示例

        .. code-block:: python

            snap = runtime.snapshot()
            assert snap.agents["agent-xxx"].loaded is True

        .. rubric:: 行为要点

        - 只读：修改返回对象不影响 Runtime；字段为拷贝或 Info 视图。
        - 一致性：单次调用内各字段取同一时刻的读值。
        - ``keys``：``None`` （默认）收集全部切面；指定时只收集指定字段
          （其余为 ``None``）。需要多切面同一时刻一致 → 同一次调用传入
          全部所需 key。
        - 可序列化：全部字段 JSON 可序列化（``GET /snapshot`` 直接序列化
          即消费点）。
        - 不暴露项：``_provided`` 的值内容（凭证等敏感值绝不进入快照）、
          控制信号对象。
        - 完整字段契约见 :mod:`flowing.snapshot` 模块级 docstring。

        :param keys: 要收集的切面名集合（``nodes`` / ``agents`` /
            ``plugins`` / ``providers`` / ``config_overrides`` /
            ``resources``）；``None`` 收集全部。
        :return: ``RuntimeSnapshot`` 只读视图。

        .. seealso:: :meth:`flowing.agent.Agent.snapshot`、
            :class:`flowing.snapshot.RuntimeSnapshot`
        """
        def _want(name: str) -> bool:
            return keys is None or name in keys   # None 收集全部切面；指定时只收集指定字段（其余为 None）

        # nodes：_nodes 的 NodeInfo 只读投影（类型取共享 ID 空间前缀——
        # runtime-/agent-/workflow-；parent_id 对 Runtime 自身为 None——链终点无亲节点）
        nodes: dict[str, NodeInfo] | None = None
        if _want("nodes"):
            nodes = {
                node_id: NodeInfo(
                    type=node_id.split("-", 1)[0],
                    parent_id=getattr(node, "_parent_id", None))
                for node_id, node in self._nodes.items()
            }
        # agents：池注册表的 AgentInfo 投影（含 loaded 标记；created_at 存储形
        # 式为 ISO 字符串——state.jsonl 须 JSON 可序列化——此处还原 datetime）
        agents: dict[str, AgentInfo] | None = None
        if _want("agents"):
            agents = {}
            for agent_id, entry in self._agent_pool.items():
                raw_created = entry.created_at or ""
                try:
                    created = datetime.fromisoformat(str(raw_created))
                except ValueError:
                    created = datetime.fromtimestamp(0, timezone.utc)
                agents[agent_id] = AgentInfo(
                    agent_type=entry.agent_type,
                    parent_agent_id=entry.parent_agent_id,
                    created_at=created,
                    loaded=agent_id in self._nodes,
                )
        return RuntimeSnapshot(
            nodes=nodes,
            plugins=([p.name for p in self._plugins.values()] if _want("plugins") else None),
            agents=agents,
            providers=(list(self.provider_registry._candidates) if _want("providers") else None),   # 仅候选名——实例化与否不进快照
            config_overrides=(dict(self._config_overrides) if _want("config_overrides") else None),   # 只读副本（set_config 覆盖层）
            resources=(list(self._resources) if _want("resources") else None),
        )   # _provided 的值内容绝不进入快照（凭证边界）

    def set_model_tags(self, path: str | Path) -> None:
        """指定模型标签映射文件的来源（可选初始化步骤，``mount()`` 之前调用）。

        .. rubric:: 功能介绍

        把 ``path`` 登记为模型标签映射文件（``model-tags.yaml``）的来源，
        覆盖默认路径。模型标签是单值映射（标签 → 单个模型条目名，无候选
        列表、无回退链——标签未定义即报错；“换模型”只能动态改
        ``self.model`` 或 ``model_tag``）。标签来源的优先级从高到低：本方法
        登记的路径（代码级）> ``FLOWING_MODEL_TAGS`` 环境变量指向的文件 >
        默认 ``$FLOWING_CONFIG_HOME/model-tags.yaml``——本方法只登记单个
        文件路径，不存在多文件合并。

        .. rubric:: 使用示例

        .. code-block:: python

            runtime.set_model_tags("@/model-tags.yaml")

        .. rubric:: 行为要点

        - 仅登记映射来源，解析发生在 ``self.model`` 求值时（现场求值，
          无缓存；文件解析经 :func:`flowing.model.load_model_tags`）。
        - 路径支持 ``@/`` 前缀规则。
        - 标签无映射 → 模型调用时直接报错（无回退链：未定义标签回退
          ``default``，``default`` 也未定义 → 报错，见 ``flowing.model``）。

        :param path: 模型标签映射文件路径。

        .. seealso:: :class:`flowing.model.ModelConfig`、
            :meth:`flowing.runtime.Runtime.resolve_path`
        """
        resolved = self.resolve_path(str(path))   # 路径支持 @/ 前缀规则
        # 仅登记映射来源（存储字段 = 类注解 _model_tags_path）；解析现场求值于
        # self.model（flowing.model.load_model_tags 消费），无缓存；
        # 标签无映射 → 模型调用时直接报错（无回退链，见 flowing.model）
        self._model_tags_path = resolved

    def set_models(self, path: str | Path) -> None:
        """指定 models.yaml 来源路径（可选初始化步骤，``mount()`` 之前调用）。

        .. rubric:: 功能介绍

        与 :meth:`set_model_tags` 对称的 models 侧通道——默认
        ``$FLOWING_CONFIG_HOME/models.yaml`` （``FLOWING_MODELS_PATH`` 环境
        变量重定向），本方法以编程方式覆盖来源。

        .. rubric:: 使用示例

        .. code-block:: python

            runtime.set_models("@/models.yaml")

        .. rubric:: 行为要点

        - 仅登记来源，解析发生在 ``self.model`` 求值时
          （:func:`flowing.model.load_models`，现场求值、无缓存）。
        - 路径支持 ``@/`` 前缀规则。

        :param path: models.yaml 文件路径。

        .. seealso:: :meth:`flowing.runtime.Runtime.set_model_tags`、
            :meth:`flowing.runtime.Runtime.resolve_path`
        """
        resolved = self.resolve_path(str(path))   # 路径支持 @/ 前缀规则
        # 仅登记来源（存储字段 = 类注解 _models_path）；models 读取现场求值于
        # self.model 解析链（flowing.model.load_models 消费，优先本路径，
        # 缺省默认/环境变量），无缓存
        self._models_path = resolved

    def set_providers(self, path: str | Path) -> None:
        """指定 providers.yaml 来源路径（可选初始化步骤，``mount()`` 之前调用）。

        .. rubric:: 功能介绍

        与 :meth:`set_model_tags` 对称的 providers 侧通道——默认
        ``$FLOWING_CONFIG_HOME/providers.yaml`` （``FLOWING_PROVIDERS_PATH``
        环境变量重定向），本方法以编程方式覆盖来源并立即重建候选清单。

        .. rubric:: 使用示例

        .. code-block:: python

            runtime.set_providers("@/providers.yaml")

        .. rubric:: 行为要点

        - 登记来源并立即重建 ``provider_registry`` （候选清单是构造期产物，
          ``mount()`` 前调用可覆盖；构造期无 provider 实例化，重建不丢
          任何已实例化条目——安全）。
        - 路径支持 ``@/`` 前缀规则；凭证（api_key 等）随文件，安全边界见
          ``flowing.providers`` 包 docstring。

        :param path: providers.yaml 文件路径。

        .. seealso:: :meth:`flowing.runtime.Runtime.set_models`、
            :meth:`flowing.runtime.Runtime.set_model_tags`、
            :func:`flowing.providers.load_provider_candidates`
        """
        resolved = self.resolve_path(str(path))   # 路径支持 @/ 前缀规则
        self._providers_path = resolved   # 登记来源
        # 重建候选清单（ProviderRegistry = 候选清单 + 懒实例化表；构造期无
        # provider 实例化，重建不丢任何已实例化条目——安全）
        self.provider_registry = ProviderRegistry(load_provider_candidates(resolved))

    async def register_state(
        self,
        namespace: str,
        *,
        backend: str | None = None,
    ) -> StateView:
        """异步开启 / 注册一个全局持久化状态命名空间（Runtime / 插件级）。

        允许在 ``Plugin.start(runtime)`` 内部调用（不触发自等待死锁）；
        同命名空间重复声明若后端一致幂等返回同一视图，后端冲突抛 :class:`PersistencePolicyError`。
        """
        await self._ensure_started(allow_plugin_reentry=True)
        return await self._open_runtime_state(namespace, backend=backend)

    @property
    def states(self) -> Mapping[str, StateView]:
        """全局命名空间注册表：只读 Mapping 视图——``["ns"]`` / ``in`` /
        ``.get()`` 均可用（读写语义继承
        :class:`flowing.persistence.StateView` 的类级契约）。

        .. seealso:: :meth:`register_state`、:attr:`state`
        """
        return MappingProxyType(self._states)

    @property
    def state(self) -> StateView:
        """Runtime 默认袋：``states["default"]``——与 ``agent.state`` 对称
        （runtime 自身生命周期状态 + 小插件键的落点）。"""
        view = self._states.get("default")
        if view is None:
            raise RuntimeError(
                "Runtime.state is unavailable before Runtime.start() has loaded core states"
            )
        return view

    # ------------------------------------------------------------------
    # 配置合并与持久化引导（内部 API）
    # ------------------------------------------------------------------

    @staticmethod
    def _read_config_file(path: Path) -> dict[str, Any]:
        """读一层配置文件（缺失按空层处理；内部 API）。"""
        if not path.exists():
            return {}
        data = YAML(typ="rt").load(path.read_text(encoding="utf-8"))
        return dict(data) if data else {}

    @staticmethod
    def _flatten_config(data: dict[str, Any], *, _prefix: str = "") -> dict[str, Any]:
        """嵌套 dict 摊平为点分 key（浅合并的落实粒度：叶子字段级覆盖——
        “同名 key 高优先级覆盖、未覆盖 key 沿用低优先级”；列表不递归，
        整列表覆盖。内部 API）。"""
        flat: dict[str, Any] = {}
        for key, value in data.items():
            dotted = f"{_prefix}{key}"
            if isinstance(value, dict):
                flat.update(Runtime._flatten_config(value, _prefix=f"{dotted}."))
            else:
                flat[dotted] = value   # 列表值不递归——整列表覆盖
        return flat

    def _merge_config_layers(self) -> dict[str, Any]:
        """优先级链浅合并（内部 API）。

        低 → 高：框架推荐默认值（``_FRAMEWORK_CONFIG_DEFAULTS``）< 项目级
        （``@/config.yaml``）< 用户级（``$FLOWING_CONFIG_HOME/config.yaml``，
        默认 ``~/.flowing/``）。逐层摊平为点分 key 后 ``dict.update`` 叠加。
        env 层暂无 key 映射规约（``FLOWING_*`` 均为路径 / 开关类，由各自
        消费点直读，不进合并链）；命令行层不进链——由调用方经 ``set_config``
        落覆盖层表达（读取时最优先）。
        """
        config_home = Path(os.environ.get(
            "FLOWING_CONFIG_HOME", os.path.expanduser("~/.flowing")))
        merged: dict[str, Any] = {}
        for layer in (
            _FRAMEWORK_CONFIG_DEFAULTS,
            self._read_config_file(self.project_root / "config.yaml"),
            self._read_config_file(config_home / "config.yaml"),
        ):
            merged.update(self._flatten_config(layer))
        return merged

    def resolve_path(self, path: str, *, source_dir: Path | None = None) -> Path:
        """路径前缀规则的执行器：``@/`` ``./`` ``../`` 绝对路径 → ``Path``。

        .. rubric:: 功能介绍

        框架核心层方法，所有文件路径引用的解析入口。前缀语义：``@/`` →
        ``project_root``；``./`` → ``source_dir``；``../`` →
        ``source_dir.parent``，多级 ``../../`` 逐级向上；绝对路径接受；
        裸名不走本方法（名称查找，仅指向框架内注册表的内置 Agent /
        工具 / 技能）。适用面：``$`` 引用、``{% include %}``、
        ``subagents:`` / ``tools:`` / ``skills:`` 等所有文件路径引用。

        根内相对不变量：解析结果越出 ``project_root`` 合法（绝对路径或
        ``../`` 逃逸均可），但对象（消息 / 快照 / 日志 / 错误的对外文本）
        中的路径表示分两种：根内一律根相对形式（``@/a/b``）；根外保留
        绝对路径（如 ``/etc/x``——跨机共享语义本就只对项目内容成立，
        宿主环境路径如实呈现）。

        .. rubric:: 使用示例

        .. code-block:: python

            runtime.resolve_path("@/tools/search.py")
            runtime.resolve_path("./subagents/*", source_dir=agent_dir)

        .. rubric:: 行为要点

        - ``./`` / ``../`` 前缀且未提供 ``source_dir`` → 报错（调用方应传
          ``agent.source_file`` 所在目录，见 ``flowing.agent``）。
        - 仅用于 flowing 项目资源引用；不涉及 flowing 自身的配置读取——
          框架配置（``providers.yaml`` / ``config.yaml`` / 用户级配置）由
          宿主启动层（``flowing.interfaces`` 各入口）直接读取，其值经
          config / provide 注入系统，路径本身
          不进入任何对象。
        - 输入语法：``@/`` / ``./`` / ``../`` / 绝对路径（``is_absolute``
          判定，POSIX 前导 ``/`` 与 Windows 盘符 / UNC 均算），以及含 ``/``
          或反斜杠字符且不含 ``::`` 的普通相对路径（以 ``source_dir`` 为
          基准）；前缀判定中 ``\\`` 与 ``/`` 等价（``.\\`` / ``..\\`` 视同
          ``./`` / ``../``）；``~`` / ``~/...`` 永远按绝对路径触发——经
          ``os.path.expanduser`` 展开为家目录后按绝对路径规则处理（词法
          细节的唯一来源是 :func:`flowing.paths.resolve_path`）。
        - 边缘情况：``@/`` 不带后续路径段时表示根目录本身（通用规则的自
          然结果，无需特判）；裸 ``@`` 不带斜杠不命中任何形态，按裸名 /
          普通相对路径处理（几乎必为笔误）。
        - 不做存在性检查（解析不等于打开）；不做 glob 展开（展开由调用方）。

        :param path: 带前缀路径字符串。
        :param source_dir: 相对前缀的基准目录。
        :return: 解析后的 ``Path``。
        :raises ValueError: 相对路径（``./`` / ``../`` 或含 ``/`` / 反斜杠
            字符）缺少 ``source_dir`` 时。

        .. seealso:: :meth:`flowing.runtime.Runtime.to_project_path`、
            :func:`flowing.runtime.resolve`
        """
        return _paths_resolve_path(
            path, project_root=self.project_root, source_dir=source_dir)   # 纯函数委托(词法唯一来源在 flowing.paths)

    def to_project_path(self, absolute: Path) -> str:
        """反向表示：绝对路径 → ``@/`` 前缀字符串（用于日志与错误提示）。

        .. rubric:: 功能介绍

        与 ``resolve_path`` 互逆的显示层工具：项目内路径用 ``@/`` 表示更短
        更可移植。

        .. rubric:: 行为要点

        - 根内路径 → ``@/`` 前缀字符串；根外路径原样返回绝对路径字符串
          （不报错——跨机共享语义只对项目内容成立，宿主环境路径如实
          呈现）。
        - 纯字符串运算，不触碰文件系统。

        :param absolute: 绝对路径。
        :return: ``@/`` 前缀字符串或原样绝对路径字符串。

        .. seealso:: :meth:`flowing.runtime.Runtime.resolve_path`
        """
        return _paths_to_project_path(absolute, project_root=self.project_root)   # 纯函数委托

    async def shutdown(self) -> None:
        """单次共享优雅关闭：同步关闭准入、排空在途操作并按序尽力释放全部资源。"""
        if self._lifecycle == "CLOSED":
            return
        if self._shutdown_task is None:
            # 同步置 CLOSING 立即关闭新操作准入，并 shield 共享关闭任务防首个调用方取消打断收尾
            self._lifecycle = "CLOSING"
            self._shutdown_task = asyncio.create_task(self._do_shutdown())
        await asyncio.shield(self._shutdown_task)

    async def _do_shutdown(self) -> None:
        self._lifecycle = "CLOSING"
        # 1. 若启动尚在进行中，等待启动收敛或回滚
        if self._start_task is not None and not self._start_task.done():
            with contextlib.suppress(BaseException):
                await self._start_task

        # 2. 等待所有已准入的在途 create/recover/mount/archive 操作自然完成或回滚
        await self._inflight_idle.wait()

        try:
            # 3. 递归 destroy 所有存活节点（循环直至除 self 外无残留，覆盖级联注册）
            while True:
                remaining = [n for n in list(self._nodes.values()) if n is not self]
                if not remaining:
                    break
                progressed = False
                for node in remaining:
                    before = len(self._nodes)
                    try:
                        await node.destroy()
                    except Exception:
                        _logger.exception(
                            "node %s raised during shutdown; continuing cleanup",
                            getattr(node, "node_id", "?"),
                        )
                        self._nodes.pop(getattr(node, "node_id", ""), None)
                    if len(self._nodes) < before:
                        progressed = True
                if not progressed:
                    for node in remaining:
                        self._nodes.pop(getattr(node, "node_id", ""), None)
                    break

            # 4. 插件收尾（按 install 顺序逐个 await plugin.shutdown()）
            for plugin in self._plugins.values():
                try:
                    await plugin.shutdown()
                except Exception:
                    _logger.exception(
                        "plugin %s raised during shutdown; continuing with remaining shutdown",
                        getattr(plugin, "name", "?"),
                    )

            # 5. 释放已懒创建的 Provider 异步资源
            if getattr(self, "provider_registry", None) is not None:
                try:
                    await self.provider_registry.aclose()
                except Exception:
                    _logger.exception(
                        "provider_registry.aclose() raised during shutdown; continuing"
                    )

            # 6. 关闭全部全局状态视图
            for ns, view in list(self._states.items()):
                try:
                    await view._close()
                except Exception:
                    _logger.exception(
                        "runtime state %r raised during close; continuing", ns
                    )

            # 7. 关闭全部持久化后端（连接池 / 域锁）
            await self._backend_registry.close()
        finally:
            self._lifecycle = "CLOSED"
            self._shutdown_event.set()

    def __await__(self) -> Generator[Any, None, None]:
        """使 ``await runtime`` 阻塞至 shutdown（进程存活语义）。

        .. rubric:: 功能介绍

        等价于 ``yield from self._shutdown_event.wait().__await__()``。与有无
        Agent 无关——空 Runtime（未 mount）同样有效，只等退出事件。“保持
        进程存活”与“关闭信号”解耦：CLI / 嵌入方统一 ``await runtime``；
        若 ``main()`` 返回后不做此 await，进程立即退出（mount 返回不等于
        有活干）。

        .. rubric:: 使用示例

        .. code-block:: python

            runtime = await flowing.launch(path)
            await runtime                          # 阻塞直到 shutdown()

        .. rubric:: 行为要点

        - 解除阻塞时点：``_shutdown_event.set()`` 之后——此时 destroy /
          插件收尾 / 全局状态视图关闭已全部完成。
        - 不消费消息、不做周期任务（Runtime 自身无事件循环职责）。

        .. seealso:: :meth:`flowing.runtime.Runtime.shutdown`
        """
        yield from self._shutdown_event.wait().__await__()   # 阻塞至 shutdown() 末尾置位；空 Runtime 同样有效

    def get_agent_class(self, agent_type: str, *,
                        source_dir: Path | None = None) -> type[Agent]:
        """类型名字符串 → Agent 类（惰性解析）——Agent 类型的唯一解析公开入口。

        .. rubric:: 功能介绍

        创建 / 恢复管线的第一步；也是插件 / 用户代码取类对象的公开入口。
        薄委托 :meth:`flowing.agent_registry.AgentRegistry.get`——解析本体
        （三形态分流、文件查找链、目录派生键注册）在注册表类中，与
        ``ToolRegistry.get`` / ``SkillRegistry.get`` 同构。三种引用形态：

        - 限定名（含 ``::``，如 ``myplugin::payment-agent``）：只查注册表
          精确键，不走文件查找链；
        - 裸名（如 ``payment``）：``source_dir`` 提供时先走文件查找链
          （相对 ``source_dir``——文件覆盖注册表）；``source_dir`` 缺省时
          跳过文件链。之后查注册表裸名视图——``default::`` 优先于
          ``builtin::`` （插件覆盖原生行为的通道）。需要文件上下文的调用
          走 :meth:`flowing.agent.Agent.get_agent_class` （自动携带
          ``source_dir``）；
        - 路径形态（``./`` / ``@/`` / 绝对路径 / ``文件::类名``）经
          ``resolve_path`` 定位 ``.fya`` 或手写 ``.py`` 后编译 / 加载
          （``@/`` 锚 ``project_root`` 无需 ``source_dir``；``./`` / ``../``
          缺省 ``source_dir`` 报错）。不做 glob 展开（``subagents:`` 条目
          的 glob 在装配层 ``_expand_glob_entries`` 展开后逐条进解析）。

        候选链与消歧细则（目录形态 ``AGENT.fya`` > ``agent.fya`` >
        ``<name>.agent.fya`` > ``<name>.fya``；裸名目录外
        ``<name>.agent.fya`` > ``<name>.fya`` > ``<name_snake>.py``；手写
        ``.py`` 恰好一个子类、``路径::ClassName`` 消歧等）见
        :meth:`flowing.agent_registry.AgentRegistry.get`。

        .. rubric:: 行为要点

        - 解析失败抛 :class:`flowing.errors.AgentTypeNotFoundError`。
        - 身份名一律推断（路径文件名 / 目录名、注册名、类名 ``__name__``）；
          ``.fya`` 或手写子类中写了 ``name`` 仅作一致性断言——与推断值
          不符抛 :class:`flowing.errors.NameMismatchError`；``class_name``
          推断规则见 :class:`flowing.agent.Agent`。

        :param agent_type: 类型名字符串（限定名 / 裸名 / 路径形态）。
        :param source_dir: 裸名与 ``./`` / ``../`` 路径形态的基准目录。
        :return: Agent 类。
        :raises flowing.errors.AgentTypeNotFoundError: 注册表与文件链均无法
            解析时。
        :raises flowing.errors.FormatError: 手写 ``.py`` 模块内 Agent 子类
            数量不为恰好一个、且未用 ``路径::ClassName`` 消歧时。
        :raises flowing.errors.NameMismatchError: 声明 ``name`` 与推断身份
            名不符时。

        .. seealso:: :meth:`flowing.runtime.Runtime.register_agent_type`、
            :meth:`flowing.runtime.Runtime.create_agent`、
            :class:`flowing.agent_registry.AgentRegistry` —— 解析本体、
            :meth:`flowing.tool.ToolRegistry.get` —— 同构的 Tool 解析入口
        """
        return self.agent_registry.get(agent_type, source_dir=source_dir)   # 薄委托：解析本体在 AgentRegistry

    # ------------------------------------------------------------------
    # 内部方法（`_` 前缀）：以下签名承载关键时序，但不属于稳定契约。
    # ------------------------------------------------------------------

    def _check_dependencies(self) -> None:
        """插件依赖图增量校验（成环抛错、缺失警告）。内部 API，不属稳定契约。

        每次 ``install()`` 安装后对当前已装集合校验：

        - 成环 → 抛 :class:`flowing.errors.DependencyError` （报错现场即
          引入环的那次 ``install()``；``install()`` 可分批——缺依赖不报错，只有
          真成环才报）；
        - 依赖缺失 → ``warnings.warn`` 警告不抛（“声明了依赖但实际用
          不上”是合法形态；要严格化可用 ``-W error`` 升级）。运行时真
          用到缺失依赖时由 ``MissingProvideError`` （inject 失败）兜底。

        .. seealso:: :meth:`flowing.runtime.Runtime.install`、
            :exc:`flowing.errors.DependencyError`
        """
        for plugin in self._plugins.values():
            for dep in plugin.dependencies:   # 插件只声明 dependencies: list[str]
                if dep not in self._plugins:
                    warnings.warn(f"missing plugin dependency: {plugin.name} depends on the uninstalled {dep}")   # 警告不抛
        # DAG 无环校验（DFS 三色标记；只走已装集合内的边——缺依赖已在上方警告，
        # 不成环）：已装子图成环 → DependencyError（报错现场 = 引入环的那次 install()）
        color = dict.fromkeys(self._plugins, 0)   # 0=未访问 1=在栈 2=完成

        def _visit(name: str, stack: tuple[str, ...]) -> None:
            color[name] = 1
            for dep in getattr(self._plugins[name], "dependencies", []):
                if dep not in self._plugins:
                    continue
                if color[dep] == 1:
                    # 成环：复用 DependencyError 的结构化字段表达——plugin 为
                    # 环闭合点所在插件，missing 列出构成环回边的依赖
                    raise DependencyError(name, [dep])
                if color[dep] == 0:
                    _visit(dep, (*stack, name))
            color[name] = 2

        for name in self._plugins:
            if color[name] == 0:
                _visit(name, ())
