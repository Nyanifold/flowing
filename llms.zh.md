# Flowing (`flowing-agent`) LLM 使用约定与参考指南

> 本文档面向需要理解、集成或基于 **Flowing** 编写智能体与宿主应用的 LLM。
> 英文版本见 [llms.en.md](llms.en.md)。

## 全局大纲

- [1. 项目定位与核心设计立场](#1-项目定位与核心设计立场)
- [2. 使用 Flowing 时必须遵守的核心约定](#2-使用-flowing-时必须遵守的核心约定)
  - [2.1 双层启用模型（Runtime 安装 vs. 实例装配）](#21-双层启用模型runtime-安装-vs-实例装配)
  - [2.2 注册不等于可见与命名空间查找](#22-注册不等于可见与命名空间查找)
  - [2.3 `.fya` 声明、项目路径 `@/` 与配置约定](#23-fya-声明项目路径--与配置约定)
  - [2.4 执行模型、消息树与持久化状态](#24-执行模型消息树与持久化状态)
  - [2.5 实例级钩子与控制语义](#25-实例级钩子与控制语义)
  - [2.6 Runtime 归属链、Resource 与 Provide/Inject](#26-runtime-归属链resource-与-provideinject)
  - [2.7 能力扩展约定（Tool / Composable / Plugin）](#27-能力扩展约定tool--composable--plugin)
- [3. 参考资料导航：在线 Markdown 文档（`flowing-ref`）](#3-参考资料导航在线-markdown-文档flowing-ref)
  - [3.1 `flowing-ref` 完整篇目（GitHub Raw）](#31-flowing-ref-完整篇目github-raw)
  - [3.2 按任务查阅指南](#32-按任务查阅指南)
  - [3.3 其他补充文档](#33-其他补充文档)
- [4. 源码与 Docstring 查阅指南](#4-源码与-docstring-查阅指南)
  - [4.1 Docstring 契约原则](#41-docstring-契约原则)
  - [4.2 输出模块与类 Docstring 的 Python 指令](#42-输出模块与类-docstring-的-python-指令)
- [5. 编写或修改代码前的快速检查清单](#5-编写或修改代码前的快速检查清单)

---

## 1. 项目定位与核心设计立场

**Flowing** 是一个面向复杂交互的轻量级、可扩展 Python Agent 运行时框架（要求 Python `>= 3.13`，包名 `flowing-agent`，导入名 `flowing`）。

- **机制与策略分离**：「框架只提供机制，不提供策略」。核心层仅负责消息流转、错误分类、钩子分发、消息树与持久状态管理；重试、上下文压缩、提醒注入、结构化输出校验、审批与定时调度等策略，全部放在 `flowing.composables`、`flowing.plugins` 或应用自身代码中按需装配。
- **异步优先**：`Runtime.mount`、`Runtime.create_agent`、`Agent.send`、`Agent.run`、`Agent.setup` 等核心运行接口均为异步（`async`）。
- **两种运行形态**：
  - **项目入口启动**：通过 `flowing run <path>` 或 `flowing.launch(path, **kwargs)` 运行，由入口 `main()` 构造并返回已装配的 `Runtime`。
  - **嵌入宿主应用**：在已有 Python 应用中显式传入 `project_root` 构造 `Runtime(project_root=...)`，直接托管多个 Agent 实例并与业务服务对接。

---

## 2. 使用 Flowing 时必须遵守的核心约定

### 2.1 双层启用模型（Runtime 安装 vs. 实例装配）

Flowing 对扩展能力采用**双层启用模型**，未启用的扩展对 Agent 而言相当于不存在：

1. **阶段一（Runtime 级安装）**：在挂载或创建 Agent 之前，调用 `runtime.install(plugin)` 安装插件，注册全局工具、`provide` 服务、配置命名空间、Agent 类型或 `Resource`。
2. **阶段二（Agent 实例级装配）**：在目标 Agent 的 `setup()`（Python 子类或 `.fya` 的 `$script:` 块）中调用 `use_xxx(self, ...)` 启用 Composable 或插件的实例侧能力（例如 `use_retry(self)`、`use_skill(self)`、`use_peers(self)`）。

### 2.2 注册不等于可见与命名空间查找

- **注册 ≠ LLM 可见**：通过 `runtime.register_tool(...)`、`runtime.register_agent_type(...)` 或插件注册的条目，仅表示“框架认识它”，**不会**自动暴露给 LLM。
- **显式声明边界**：Agent 的工具目录或子智能体目录只包含该 Agent 在 `.fya` 的 `tools:` / `subagents:` 中显式声明（或通过 `add_tool` / `add_agent` 绑定）的条目。例如 `write`、`bash`、`edit` 等内置工具必须由使用者显式声明才会对 LLM 可见。
- **命名空间解析规则**：裸名引用优先查找 `default::`，再回退到 `builtin::`。应用或插件可在 `default::` 中注册同名条目覆盖内置实现；被覆盖的内置条目仍可通过 `builtin::<name>` 全限定名引用。

### 2.3 `.fya` 声明、项目路径 `@/` 与配置约定

- **单文件自包含定义**：`.fya` 文件由顶部的 YAML 前置声明（如 `description`、`model_tag`、`tools`、`subagents`、`output`、`params`）与 `---` 分隔的具名块（如 `$system_prompt:`、`$script:`）组成。
- **`setup()` 的重放语义**：`.fya` `$script:` 或手写 `Agent` 子类中的 `async def setup(self, ...)` 不仅在首次创建实例时运行，在**实例恢复（recover）时也会再次运行**。因此，钩子注册、Composable 装配和临时成员初始化应放在 `setup()` 中，且不要假设 `setup()` 只执行一次。
- **项目根路径 `@/`**：`launch()` 上下文或 `Runtime(project_root=...)` 会绑定 `@/` 所指代的项目根目录。直接调用无参数的裸 `Runtime()`（既无 `launch` 上下文又未传 `project_root`）会抛出 `RuntimeError`。
- **模型与凭证安全**：Agent 定义中只声明逻辑 `model_tag`（由 `model-tags.yaml`、CLI 配置或环境变量解析到具体 Provider 与模型）。配置文件只保存凭证引用，禁止在 `.fya`、YAML 或源码中硬编码 API Key。

### 2.4 执行模型、消息树与持久化状态

- **消息级树结构**：对话历史按消息级树组织（每条 `Message` 拥有 `id` 与 `parent_id`，Agent 维护游标 `current_head_id`）。`TurnContext` 仅是单次逻辑回合（Turn）的内存载体，不落盘、不进入消息树。
- **细粒度历史编辑**：移动 `current_head_id` 或对历史执行插入、分支、删除、更新、重挂父节点（reparent）等操作时，变更会自动持久化。
- **动态上下文装配**：每次模型调用前，框架才根据系统提示词、提醒、当前路径上的消息历史、已绑定工具目录与输出 Schema 临时组装 `Context` 视图。
- **持久状态 vs. 临时状态**：
  - 需要跨重启恢复的数据，必须通过 `agent.state.register(...)` 登记为 Agent 持久状态（或由应用自行持久化）。
  - 闭包变量或普通实例属性（`self.xxx`）属于运行期临时状态，恢复后需由 `setup()` 重建。

### 2.5 实例级钩子与控制语义

- **实例隔离**：每个 Agent 实例持有独立的 `agent.hooks`（`HookRegistry`），不存在全局共享的钩子表。
- **两种注册方式**：
  - 在 `setup()` 或运行期通过 `self.hooks.<hook_point>(handler, by=..., tags=...)` 注册。
  - 在 `.fya` `$script:` 或手写 `Agent` 子类上使用 `@on("<hook_point>")` 装饰器声明式注册（在 `__init__` 阶段生效，早于 `setup()`）。
- **链式顺序与替换**：同一钩子点上的 handler 按注册顺序依次执行。Composable 通常按注册顺序叠加；若需整组替换默认 handler，可通过 `remove_by_owner()` 按 `by` 标识移除后再自注册。
- **控制语义**：钩子函数可放行、改写传入对象，或通过抛出 `Intercepted` / 返回控制信号中断或引导后续流程（如转向 `steer`）。

### 2.6 Runtime 归属链、Resource 与 Provide/Inject

- **归属关系与生命周期**：Agent 之间通过 `_parent_id` 形成树状归属关系。销毁或归档父级 Agent 会连带影响其子树生命周期。
- **Provide / Inject 作用域查找**：依赖通过 `provide` 挂载在 `Runtime` 或祖先 Agent 上；子代调用 `inject` 时沿 `_parent_id` 链逐级向上查找直至 `Runtime`。
- **Resource**：用于托管跨 Agent 共享且需要统一生命周期管理（如初始化与 `Runtime.shutdown()` 清理）的应用对象。

### 2.7 能力扩展约定（Tool / Composable / Plugin）

- **工具（Tool）的三层能力描述**：区分“可执行实现”、“LLM 可见声明（`ToolDefinition`）”与“Agent 级绑定（`ToolEntry`）”。在 `.fya` 中引用工具时，只需在绑定处写明当前 Agent 特有的差异（如描述微调或默认参数），无需复制底层实现。支持 Python `@flowing_tool` / `Tool` 子类，以及声明式的脚本、HTTP 与 MCP `.fya` 工具。
- **Composable（`flowing.composables`）**：遵循 `use_xxx(agent, ...)` 命名约定，是作用于单个 Agent 实例的普通函数。注意 `use_compact`（请求后全量压缩换链）与 `use_auto_compact`（请求前头尾保留压缩）为互斥策略，应二选一使用。
- **Plugin（`flowing.plugins`）**：继承 `Plugin` 基类并实现 `install(self, runtime)` 与可选的 `shutdown(self)`，遵守以下契约：
  - `install()` 只做注册，不做业务逻辑、不查询其他插件、不修改其他全局状态；
  - 依赖只通过 `dependencies` 声明，不自行校验；
  - 向 Agent 或 Runtime 挂载辅助方法前先用 `hasattr` 检查，绝不覆盖开发者已定义的同名方法；
  - `provide` 键名以 `<plugin_name>:` 为前缀，避免跨插件冲突。

---

## 3. 参考资料导航：在线 Markdown 文档（`flowing-ref`）

引用在线文档时，可直接使用 GitHub Raw 地址读取仓库中的原始 Markdown 文件。`flowing-ref` 系列是面向应用与智能体开发的权威中文参考。

### 3.1 `flowing-ref` 完整篇目（GitHub Raw）

- **总览与项目形态**：
  [docs/zh_CN/flowing-ref/index.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/zh_CN/flowing-ref/index.md)
- **01. 核心对象、模型接入与 `.fya` 写作**：
  [docs/zh_CN/flowing-ref/01-core-objects-models-and-fya.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/zh_CN/flowing-ref/01-core-objects-models-and-fya.md)
- **02. Agent 的执行、上下文、状态与钩子**：
  [docs/zh_CN/flowing-ref/02-agent-execution-context-state-and-hooks.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/zh_CN/flowing-ref/02-agent-execution-context-state-and-hooks.md)
- **03. Runtime：项目装配、智能体管理与共享资源**：
  [docs/zh_CN/flowing-ref/03-runtime-agent-management-and-resources.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/zh_CN/flowing-ref/03-runtime-agent-management-and-resources.md)
- **04. 能力扩展（Tool / Subagent / Composable / Plugin）**：
  [docs/zh_CN/flowing-ref/04-extending-capabilities.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/zh_CN/flowing-ref/04-extending-capabilities.md)
- **05. 内置 Composables 与 Plugins**：
  [docs/zh_CN/flowing-ref/05-built-in-composables-and-plugins.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/zh_CN/flowing-ref/05-built-in-composables-and-plugins.md)
- **06. 编写完整的 Agent 应用与多智能体协作**：
  [docs/zh_CN/flowing-ref/06-agent-applications-and-collaboration.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/zh_CN/flowing-ref/06-agent-applications-and-collaboration.md)

### 3.2 按任务查阅指南

| 当你需要了解或实现…… | 优先阅读的 `flowing-ref` 文档 |
|---|---|
| 配置 Provider、`model_tag`、环境变量，或编写 `.fya` 语法、模板与参数 | `01-core-objects-models-and-fya.md` |
| 消息队列调度、Turn 与结果、上下文组装、消息树操作、持久状态与钩子接入 | `02-agent-execution-context-state-and-hooks.md` |
| 目录约定、`launch()` 与 `Runtime` 嵌入、实例创建/恢复/归档、`Resource`、`Provide/Inject` | `03-runtime-agent-management-and-resources.md` |
| 编写 Python/脚本/HTTP/MCP 工具、定制子 Agent 类型、编写 Composable 或 Plugin | `04-extending-capabilities.md` |
| 选用 `use_retry`、`use_compact`/`use_auto_compact`、`use_system_reminder`、`use_prompt_until`、`use_validate_*`，或 `Skills`/`Peers`/`Comm`/`Cron`/`Workflow`/`Clipboard` 插件 | `05-built-in-composables-and-plugins.md` |
| 设计完整宿主应用、双向交互、实例复用、多 Agent 协作与调试验证 | `06-agent-applications-and-collaboration.md` |

### 3.3 其他补充文档

- **项目 README（中文）**：[README.zh.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/README.zh.md)
- **系统教程目录（`tutorial`）**：[docs/zh_CN/tutorial/index.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/zh_CN/tutorial/index.md)
- **入门教程目录（`beginner-tutorial`）**：[docs/zh_CN/beginner-tutorial/index.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/zh_CN/beginner-tutorial/index.md)

---

## 4. 源码与 Docstring 查阅指南

### 4.1 Docstring 契约原则

在 Flowing 仓库中，**`flowing/` 源码中的 docstring 即为框架行为的权威契约**（中文撰写，若代码与 docstring 发生冲突，以 docstring 规约为准）。在需要确认精确的参数签名、边界条件、异常类型或钩子点清单时，应直接查看对应模块或类的 docstring。

### 4.2 输出模块与类 Docstring 的 Python 指令

在已安装 `flowing-agent` 的 Python 环境中，可直接运行以下指令输出对应模块或类的完整 docstring（也可使用 `python -m pydoc <目标路径>` 查看完整接口与方法说明）：

#### 核心入口与 Runtime

```bash
# 顶层导出与总体契约
python -c "import inspect, flowing; print(inspect.getdoc(flowing))"

# Runtime 装配、生命周期、资源与插件安装约定
python -c "import inspect, flowing.runtime; print(inspect.getdoc(flowing.runtime)); print('\n---\n'); print(inspect.getdoc(flowing.Runtime))"
```

#### Agent 执行、消息、上下文与持久状态

```bash
# Agent 核心执行模型、TurnContext 与 TurnResult
python -c "import inspect, flowing.agent; print(inspect.getdoc(flowing.agent)); print('\n---\n'); print(inspect.getdoc(flowing.Agent))"

# 消息模型与消息树（Message / MessageChain / MessageQueue）
python -c "import inspect, flowing.message; print(inspect.getdoc(flowing.message)); print('\n---\n'); print(inspect.getdoc(flowing.Message))"

# 上下文装配与提示词分层
python -c "import inspect, flowing.context; print(inspect.getdoc(flowing.context)); print('\n---\n'); print(inspect.getdoc(flowing.Context))"

# 持久状态与消息树持久化契约
python -c "import inspect, flowing.persistence; print(inspect.getdoc(flowing.persistence))"
```

#### 钩子、依赖注入、错误与参数

```bash
# 实例级钩子系统、全部核心钩子点与 @on 装饰器
python -c "import inspect, flowing.hooks; print(inspect.getdoc(flowing.hooks)); print('\n---\n'); print(inspect.getdoc(flowing.HookRegistry))"

# Provide / Inject 作用域依赖查找
python -c "import inspect, flowing.provide; print(inspect.getdoc(flowing.provide))"

# 框架异常体系与 Intercepted 控制流
python -c "import inspect, flowing.errors; print(inspect.getdoc(flowing.errors))"
```

#### 工具、子智能体与内置能力

```bash
# 工具三层模型、@flowing_tool 与注册表
python -c "import inspect, flowing.tool; print(inspect.getdoc(flowing.tool))"

# 子智能体条目、调用与结果模型
python -c "import inspect, flowing.subagents; print(inspect.getdoc(flowing.subagents))"

# builtin:: 命名空间内置工具与标准子智能体（如 ExploreAgent）
python -c "import inspect, flowing.builtins; print(inspect.getdoc(flowing.builtins))"
```

#### 内置 Composables 与 Plugins

```bash
# Composable 总体约定（含各 use_xxx 说明）
python -c "import inspect, flowing.composables; print(inspect.getdoc(flowing.composables))"

# 查看单个 Composable 的注册面清单与行为规约（按需替换模块名：retry / compact / reminder / prompt_until / validate）
python -c "import inspect, flowing.composables.retry; print(inspect.getdoc(flowing.composables.retry))"

# Plugin 基类与全局约定
python -c "import inspect, flowing.plugins; print(inspect.getdoc(flowing.plugins)); print('\n---\n'); print(inspect.getdoc(flowing.Plugin))"

# 查看单个内置插件契约（按需替换子包名：skills / peers / comm / cron / workflow / clipboard）
python -c "import inspect, flowing.plugins.skills; print(inspect.getdoc(flowing.plugins.skills))"
```

#### 模型、Provider 与配置

```bash
# ModelConfig 与模型配置解析
python -c "import inspect, flowing.model; print(inspect.getdoc(flowing.model))"

# Provider 接口与响应模型
python -c "import inspect, flowing.providers; print(inspect.getdoc(flowing.providers))"

# 配置来源与命名空间管理
python -c "import inspect, flowing.configuration; print(inspect.getdoc(flowing.configuration))"
```

若你希望以交互/分页方式查看某个类及其所有方法的完整帮助，可执行：

```bash
python -m pydoc flowing.agent.Agent
```

---

## 5. 编写或修改代码前的快速检查清单

1. **确认运行入口**：项目脚本使用 `flowing.launch()`（或 `flowing run`），嵌入宿主程序使用 `Runtime(project_root=...)`，避免裸调 `Runtime()`。
2. **确认双层启用**：需要插件能力时，先在宿主/入口调用 `runtime.install(...)`，再在目标 Agent 的 `setup()` 中调用对应的 `use_xxx(self, ...)`。
3. **检查工具与子 Agent 可见性**：确认所需工具或子智能体已在目标 `.fya` 的 `tools:` / `subagents:`（或代码绑定）中显式声明。
4. **区分持久状态与临时状态**：跨重启保留的数据通过 `agent.state.register(...)` 管理；钩子挂载与临时成员放在可重入的 `setup()` 中。
5. **核对最新契约**：遇到不确定的参数、钩子点或异常语义，先查阅对应的 `flowing-ref` 在线文档或运行第 4 节的 Python docstring 指令确认，不要凭猜测调用。
