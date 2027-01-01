"""测试公共 harness：最小 Runtime / Agent 替身与 FakeProvider 脚本回放助手。

模块边界：

- ``SimpleAgent`` / ``HarnessRuntime`` / ``ToolRegistryPlaceholder``：绕过真
  Runtime 直驱真 ``Agent`` 的最小接口面（``provider_registry`` /
  ``tool_registry`` / ``_nodes`` / ``_agent_pool`` / ProvideNode 协议 /
  ``resolve_path`` / ``env`` / ``config`` / ``get_agent_class`` /
  ``create_agent`` 迷你管线 / ``_model_tags_path`` / ``_models_path``）；
  ``create_agent`` 承担 create 管线的最小步骤（``__new__`` 预绑
  ``node_id`` / ``runtime`` / ``_parent_id`` / ``_session_dir`` →
  ``__init__`` → ``setup()`` → 池/活体表注册 → 工作循环 Task 启动）。
- ``make_runtime``：真 ``Runtime`` 的测试级构造（显式 ``project_root``
  公共参数，嵌入路径），需要真实装载面（模型解析、插件、持久化）时用它。
- ``text_response`` / ``tool_call_response`` / ``script_provider``：注入式
  Provider 契约的响应构造与脚本回放助手。
- ``PluginStub``：不依赖真 Plugin 基类的插件桩。

``tests/conftest.py`` 的 ``runtime`` / ``provider`` / ``agent`` fixtures 与
``tests/`` 下各模块目录的 support 模块都从本模块取助手。
"""

from __future__ import annotations

import asyncio
import secrets
from pathlib import Path
from typing import Any

from flowing.agent import Agent
from flowing.builtins import register_builtins
from flowing.errors import ResourceNotFoundError
from flowing.message import Message, MessageKind, TextBlock, ToolCallBlock
from flowing.model import ModelConfig
from flowing.parsable import Parsable
from flowing.paths import pascal_to_kebab
from flowing.persistence import (
    AgentConfig,
    AgentPoolEntry,
    BackendRegistry,
    FilePersistenceBackend,
    MemoryPersistenceBackend,
    NoopPersistenceBackend,
    PersistencePolicy,
)
from flowing.providers import FakeProvider, ProviderRegistry, ProviderResponse, Usage
from flowing.runtime import Runtime

from fakes import FakeRuntime


class SimpleAgent(Agent):
    """最小测试 Agent：固定 system_prompt，无额外装配。"""

    system_prompt = Parsable("你是测试助手。")

    async def setup(self, **kwargs: Any) -> None:
        for key, value in kwargs.items():
            setattr(self, key, value)


class HarnessRuntime(FakeRuntime):
    """Agent 消费的 runtime 侧最小接口面（绕过真 Runtime 的测试替身）。"""

    def __init__(self, project_root: str | Path, *, config: dict | None = None) -> None:
        super().__init__(project_root, config=config)
        self._persist_dir = self.project_root / "sessions"
        self._persist_dir.mkdir(parents=True, exist_ok=True)
        self._domain_id = "default"
        self._backend_registry = BackendRegistry()
        self._backend_registry.register("file", FilePersistenceBackend(self._persist_dir, name="file"))
        self._backend_registry.register("memory", MemoryPersistenceBackend(name="memory"))
        self._backend_registry.register("noop", NoopPersistenceBackend(name="noop"))
        self._pool_backend_name = "file"
        self.provider_registry = ProviderRegistry({})
        self.tool_registry = ToolRegistryPlaceholder()
        self._agent_pool: dict[str, AgentPoolEntry] = {}
        self._agent_classes: dict[str, type[Agent]] = {}
        self._model_tags_path: Path | None = None
        self._models_path: Path | None = None
        register_builtins(self)   # 内置 finish 工具

    @property
    def persist_dir(self) -> Path:
        return self._persist_dir

    def _get_pool_backend(self) -> Any:
        return self._backend_registry.get(self._pool_backend_name)

    def _has_node_or_pool_entry(self, node_id: str) -> bool:
        return node_id in self._nodes or node_id in self._agent_pool

    async def _teardown_workflow_child(self, child_id: str, child: Any) -> None:
        if self._nodes.get(child_id) is child:
            await child.destroy()
        self._agent_pool.pop(child_id, None)

    @staticmethod
    def _lock_agent(agent_id: str) -> Any:
        import contextlib

        @contextlib.asynccontextmanager
        async def _noop():
            yield

        return _noop()

    async def shutdown(self) -> None:
        for node_id, node in list(self._nodes.items()):
            if node is self:
                continue
            try:
                await node.destroy()
            except Exception:
                pass
        await self._backend_registry.close()

    # -- 注册面 ------------------------------------------------------------
    def register_tool(self, tool: Any, *, name: str | None = None,
                      namespace: str | None = None) -> None:
        self.tool_registry.register(tool, name=name, namespace=namespace)

    def register_agent_type(self, agent: Any, *, name: str | None = None,
                            namespace: str = "default") -> None:
        bare = name if name is not None else pascal_to_kebab(agent.__name__)
        agent.registry_key = f"{namespace}::{bare}"
        self._agent_classes[bare] = agent

    def get_agent_class(self, agent_type: str, *, source_dir: Path | None = None) -> type[Agent]:
        return self._agent_classes[agent_type]   # 裸名只查注册表；KeyError 口径

    def get_resource(self, name: str, type_hint: Any = None) -> Any:
        raise ResourceNotFoundError(name)

    def add_provider(self, name: str, provider: Any) -> None:
        """预置 provider 实例（绕过懒创建，测试直挂 FakeProvider）。"""
        self.provider_registry._instances[name] = provider

    # -- 迷你 create 管线（真 create 管线的测试替身） -----------------------
    async def create_agent(
        self,
        agent_type: str | type[Agent],
        *,
        parent_id: str | None = None,
        agent_config: AgentConfig | None = None,
        session_dir: str | Path | None = None,
        model: ModelConfig | None = None,
        start_loop: bool = True,
        **setup_kwargs: Any,
    ) -> Agent:
        cls = (self.get_agent_class(agent_type)
               if isinstance(agent_type, str) else agent_type)
        agent_id = f"agent-{secrets.token_hex(3)}"
        policy = (
            agent_config.resolved_persistence()
            if agent_config is not None and agent_config.resolved_persistence() is not None
            else PersistencePolicy(messages="file", state="file")
        )
        req_dir = agent_config.session_dir if (agent_config is not None and agent_config.session_dir is not None) else session_dir
        flush_mode = agent_config.flush_mode if (agent_config is not None and agent_config.flush_mode is not None) else "write_behind"
        file_backend = self._backend_registry.get("file")
        assert isinstance(file_backend, FilePersistenceBackend)
        uses_file = any(
            isinstance(self._backend_registry.get(b), FilePersistenceBackend)
            for b in (policy.messages, policy.state, policy.resolved_core())
        )
        location = file_backend.format_location(req_dir, agent_id) if uses_file else {}
        resolved_dir = file_backend.resolve_session_dir(location, agent_id) if uses_file else None
        type_str = (agent_type if isinstance(agent_type, str)
                    else pascal_to_kebab(cls.__name__))

        inst = cls.__new__(cls)
        inst.node_id = agent_id
        inst.runtime = self
        inst._parent_id = parent_id or self.node_id
        inst._agent_type = type_str
        inst._persistence_policy = policy
        inst._flush_mode = flush_mode
        inst._storage_location = dict(location)
        inst._session_dir = resolved_dir
        inst._bound_named_states = {}
        inst.__init__()
        # 仅在新建（未传入既有 tree.jsonl 目录）时初始化；测试传 session_dir 模拟恢复时跳过
        tree_file = resolved_dir / "tree.jsonl" if resolved_dir is not None else None
        is_reopen = tree_file is not None and tree_file.exists()
        if not is_reopen:
            await inst._tree_store.initialize()
        if agent_config is not None and agent_config.provides:
            for k, v in agent_config.provides.items():
                inst.provide(k, v)
        await inst.setup(**setup_kwargs)
        inst.model = model or ModelConfig(
            model="fake-model", provider="fake",
            context_window=100000, max_output_tokens=4096)
        if not policy.ephemeral and not is_reopen:
            entry = AgentPoolEntry(
                agent_id=agent_id,
                agent_type=type_str,
                parent_agent_id=inst._parent_id,
                created_at="2026-01-01T00:00:00+00:00",
                args=dict(setup_kwargs),
                persistence=policy,
                status="active",
                named_states=dict(inst._state_bag_backends),
                backend_identities={},
                location=dict(location),
            )
            pool_backend = self._get_pool_backend()
            try:
                await pool_backend.reserve_agent_entry(entry)
                await pool_backend.publish_agent_entry(agent_id)
                self._agent_pool[agent_id] = entry
            except FileExistsError:
                # HarnessRuntime 测试复用已有 session_dir 时跳过重复占坑
                pass
        self._nodes[agent_id] = inst
        if start_loop:
            inst._loop_task = asyncio.create_task(inst._work_loop())
        return inst

    async def get_agent(self, agent_id: str, *, strict: bool = False) -> Any:
        return self._nodes.get(agent_id)   # “有 key 无 value → 现场恢复”是行为缺口（T93–T94）


class ToolRegistryPlaceholder:
    """最小工具注册表替身：bare-name 视图（default:: 优先于 builtin::）。

    与 ``flowing.tool.ToolRegistry`` 的 bare-name 解析同语义；独立替身是为了
    让测试断言不依赖真身的文件链行为。
    """

    def __init__(self) -> None:
        self._tools: dict[str, Any] = {}

    def register(self, tool: Any, *, name: str | None = None,
                 namespace: str | None = None) -> None:
        ns = namespace or "default"
        bare = name if name is not None else tool.definition.name
        key = f"{ns}::{bare}"
        self._tools[key] = tool
        tool.registry_key = key

    def get(self, name_or_path: str, *, source_dir: Path | None = None) -> Any:
        if "::" in name_or_path:
            return self._tools[name_or_path]
        for ns in ("default", "builtin"):
            if f"{ns}::{name_or_path}" in self._tools:
                return self._tools[f"{ns}::{name_or_path}"]
        from flowing.errors import ToolNotFoundError

        raise ToolNotFoundError(name_or_path)


# ---------------------------------------------------------------------------
# Provider 响应构造助手（注入函数承担 Provider 契约，见 FakeProvider 规约）
# ---------------------------------------------------------------------------


def text_response(text: str, *, usage: Usage | None = None,
                  finish: bool = True, stop_reason: str = "end_turn") -> ProviderResponse:
    """一条纯文本 PROVIDER 响应（finish=True 自然收尾）。"""
    msg = Message(kind=MessageKind.PROVIDER, content=[TextBlock(text=text)],
                  usage=usage)
    return ProviderResponse(message=msg, finish=finish,
                            provider_data={"stop_reason": stop_reason})


def tool_call_response(*calls: tuple[str, dict], text: str = "") -> ProviderResponse:
    """一条携带 tool_call 块的 PROVIDER 响应（finish=False 进工具循环）。

    ``calls`` 元素为 ``(工具别名, args)``；返回 ``(response, [ToolCallBlock])``
    以便测试按 id 断言配对。
    """
    blocks = [TextBlock(text=text)] if text else []
    call_blocks = [
        ToolCallBlock(id=f"call-{i}-{secrets.token_hex(4)}", name=name, args=args)
        for i, (name, args) in enumerate(calls)
    ]
    msg = Message(kind=MessageKind.PROVIDER, content=[*blocks, *call_blocks])
    return ProviderResponse(message=msg, finish=False,
                            provider_data={"stop_reason": "tool_calls"}), call_blocks


def script_provider(provider: FakeProvider, *steps: Any) -> None:
    """把 FakeProvider 绑成脚本回放：逐步弹出 ProviderResponse / 异常 /
    ``async (context, model) -> ProviderResponse`` 回调。"""
    it = iter(steps)

    async def _gen(context: Any, model: Any) -> ProviderResponse:
        step = next(it)
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            return await step(context, model)
        return step

    provider.generate_fn = _gen


def make_runtime(
    project_root: str | Path,
    *,
    persist: bool = True,
    models: bool = True,
    register_default_type: bool = True,
    persist_dir: str | Path | None = None,
) -> Runtime:
    """构造真 ``Runtime``（走公共参数 ``Runtime(project_root=...)``）。

    ``launch`` 本体（import main.py + kwargs 透传 + reset）由 T93/T94 端到端
    覆盖；其余测试只需要一个绑定好项目根的 Runtime，故直接显式传
    ``project_root``（嵌入场景的公共构造路径）。``persist=True`` 时把持久
    化根指到项目内 ``.flowing/``（默认路径是 ``<cwd>/.flowing``，测试不得
    污染工作目录）；``persist_dir`` 显式给出时优先使用（构造参数，测试
    专用通道）。``models=True`` 时写入最小 ``models.yaml`` /
    ``model-tags.yaml`` （provider 名为 ``"fake"`` 的条目）并登记——创建
    管线的模型初始解析（``model_tag`` → ``ModelConfig``，fail fast）依赖
    它们。
    """
    root = Path(project_root).resolve()
    rt = Runtime(
        project_root=root,
        persist_dir=(
            persist_dir if persist_dir is not None
            else (root / ".flowing" if persist else None)),
    )
    if models:
        root.mkdir(parents=True, exist_ok=True)
        (root / "models.yaml").write_text(
            "fake:\n  provider: fake\n  model: fake-model\n"
            "  context_window: 100000\n  max_output_tokens: 4096\n",
            encoding="utf-8")
        (root / "model-tags.yaml").write_text(
            "tags:\n  default: fake\n  fast: fake\n", encoding="utf-8")
        rt.set_models(root / "models.yaml")
        rt.set_model_tags(root / "model-tags.yaml")
    if register_default_type:
        rt.register_agent_type(SimpleAgent, name="test-agent")
    return rt


def add_fake_provider(runtime: Any, name: str = "fake") -> FakeProvider:
    """预置 FakeProvider 实例（绕过懒创建，测试直挂）。"""
    provider = FakeProvider()
    runtime.provider_registry._instances[name] = provider
    return provider


class PluginStub:
    """最小插件桩（以 ``name`` / ``dependencies`` / ``install`` / ``start`` / ``shutdown``
    驱动 Plugin 协议）。"""

    def __init__(self, name: str, dependencies: list[str] | None = None,
                 on_install=None, on_start=None, on_shutdown=None) -> None:
        self.name = name
        self.dependencies = list(dependencies or [])
        self._on_install = on_install
        self._on_start = on_start
        self._on_shutdown = on_shutdown

    def install(self, runtime: Any) -> None:
        if self._on_install is not None:
            self._on_install(runtime)

    async def start(self, runtime: Any) -> None:
        if self._on_start is not None:
            res = self._on_start(runtime)
            if asyncio.iscoroutine(res):
                await res

    async def shutdown(self) -> None:
        if self._on_shutdown is not None:
            res = self._on_shutdown()
            if asyncio.iscoroutine(res):
                await res
