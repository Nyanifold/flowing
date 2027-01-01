# 03. Runtime：项目装配、智能体管理与共享资源

Python 应用通过 Runtime 装配定义、管理实例并提供共享能力。模型配置、工具实现和业务服务在运行环境中就位，Agent 的初始化再选择自己需要的能力和依赖。这使同一份角色定义可以在不同项目中使用。

(flowing-project-directory)=
## Flowing 项目与项目目录

一个 Flowing 项目有自己的装配入口，通常是 `main.py`。`launch(project_dir, **kwargs)` 把目录登记为当前项目上下文，导入入口文件，等待其中的 `async main(**kwargs)` 返回 Runtime，再把 Runtime 返回给宿主。

项目目录决定 `@/` 的基准：

```text
agent-project/
├── main.py
├── root.fya
├── model-tags.yaml
├── tools/
└── prompts/
```

这里的 `@/root.fya` 总是指向项目根下的定义，`@/tools/search.fya` 指向项目根的工具。当前 shell 的工作目录可以是别处。

在 `.fya` 的声明引用与文件引用中，`./` 和 `../` 都以当前 `.fya` 文件所在目录为基准：`./` 留在同级目录，`../` 向上一级，连续的 `../../` 向上两级。例如：

```text
agent-project/
├── main.py
├── tools/search.fya
└── agents/
    ├── reviewer.fya
    └── support/
        ├── agent.fya
        └── prompts/support.md
```

在 `agents/support/agent.fya` 中：

| 引用 | 解析到的位置 |
|---|---|
| `./prompts/support.md` | `agents/support/prompts/support.md` |
| `../reviewer.fya` | `agents/reviewer.fya` |
| `../../tools/search.fya` | `tools/search.fya` |
| `@/tools/search.fya` | 项目根下的 `tools/search.fya` |

提示词文件引用写成 `$./prompts/support.md` 时，`$` 表示读取文件，后面的相对路径仍按当前 `.fya` 所在目录解析。这些相对引用不以 `main.py` 所在目录或进程工作目录为起点。`$script` 中普通 Python 的 `open()`、导入等操作仍按 Python 自身规则执行。

`launch()` 内构造的 `Runtime()` 会固化项目目录。嵌入现有 Python 程序时，也可以显式构造 `Runtime(project_root=project_dir)`，再调用它的装配接口。缺少显式目录、也不在项目上下文中的裸 `Runtime()` 无法确定项目根。

项目根与持久化目录分别设置。`Runtime()` 默认把持久化放在当前工作目录的 `.flowing`；示例显式指定 `persist_dir="@/.flowing"`，使它固定在项目目录下，宿主从不同目录启动时仍使用同一套记录。应用也可以为不同用户或会话选择独立存储目录。

项目上下文按 asyncio Task 隔离，Runtime 的路径方法锚定自己的项目目录。`launch()` 返回后，宿主使用 `runtime.resolve_path("@/...")` 解析路径。入口文件可以用 `main_file` 参数另选；文件所在位置与项目根是两个参数概念。

## 从入口返回已装配的 Runtime

项目入口负责选择实际运行的配置、资源、扩展和根实例：

```python
from flowing import Runtime


async def main(name: str = "Reader") -> Runtime:
    runtime = Runtime(persist_dir="@/.flowing")
    runtime.set_model_tags("@/model-tags.yaml")
    await runtime.mount("@/root.fya", agent_id="assistant", name=name)
    return runtime
```

这里的 `root.fya` 使用第一篇接受 `name` 参数的定义，项目标签文件使用相同的 `default: reference-model` 映射。带工具和服务的装配见 {ref}`完整工单工程 <support-project>`。宿主持有返回对象并在结束时关闭：

```python
runtime = await launch(project_dir, name="Reader")
try:
    agent = await runtime.get_agent("assistant", strict=True)
    result = await agent.query("Explain the supplied document.")
finally:
    await runtime.shutdown()
```

`await runtime` 可以让调用方等待 Runtime 关闭；`launch()` 本身不会为应用打开 HTTP 端口或选定用户界面。

## 类型加载与实例创建

类型定义、运行实例和持久化身份分别承担不同职责：

| 接口 | 输入与结果 |
|---|---|
| `register_agent_type()` | 注册类型或定义引用，使其可按名称查找 |
| `get_agent_class()` | 解析类型引用，返回 Agent 类；不启动一个新的 Agent 实例 |
| `create_agent()` | 根据类型引用创建新实例，并执行初始化 |
| `mount()` | 挂载根 Agent；指定 `agent_id` 时，无对应记录则新建，有记录则挂载该身份；未指定 ID 时创建新身份 |
| `get_agent()` | 根据已有 Agent ID 取得活实例，或按池记录恢复 |
| `recover_agent()` | 根据已有身份与持久化记录恢复实例 |

应用可以注册一个手写子类，也可以让 Runtime 按 `.fya` 路径加载。`.fya` 在加载时合成为 Agent 类，参数、方法和钩子进入同一类模型。定义修改影响相应的加载与后续实例化，已经运行的对象不会因为源文件保存而自动热更新。

工具也有自己的注册表，`register_tool()` 可以接受应用构造的工具实例或定义引用。工具的具体写法见[能力扩展](04-extending-capabilities.md)。注册使操作可被查找；Agent 通过 `tools` 或 `add_tool()` 决定当前模型可见的绑定。Runtime 中的名称空间、Agent 定义名、实例 ID 和模型可见别名应分别使用。

## 创建身份与挂载

新建实例的入口最终汇合到 `create_agent()`。Agent 的构造包含身份绑定、初始化、模型解析与工作循环启动，应用经 Runtime 或子 Agent 管理入口使用它，不直接调用 `Agent()`。

`mount()` 把 Agent 挂到 Runtime 下作为根实例。`.fya` 文件或含 `agent.fya` 的目录是传入定义的形式。指定 `agent_id` 后，挂载按这个 ID 的记录决定：

- 没有对应记录：根据定义创建这个 ID 的 Agent。
- 已有对应记录：直接挂载这个身份，继续使用它的持久化记录，不创建另一个身份。

未指定 `agent_id` 时，每次创建一个新身份。已有身份的挂载可以通过恢复流程重新搭建运行对象；这种对象重建仍会执行 `setup()`。

下面两次挂载使用同一份定义和不同的固定 ID：首次各自没有记录时创建，已有记录时分别挂载对应工单：

```python
await runtime.mount("@/support.fya", agent_id="ticket-42", ticket_id="42")
await runtime.mount("@/support.fya", agent_id="ticket-43", ticket_id="43")
```

创建参数会保存在身份记录中，恢复时交给 `setup()`。它们要可 JSON 序列化。服务对象、连接和运行期回调通过 Resource 或依赖注入提供，初始化参数中保存用于找到业务对象的标识。

## 取得实例与恢复工作

`get_agent(id)` 先返回当前活实例；只有持久化身份而没有运行对象时，按记录恢复。未知身份默认返回 `None`，`strict=True` 则抛 `KeyError`。这个方法不会为一个未知 ID 猜测类型并创建角色。

恢复会建立新的 Python 对象，先加载消息与状态，再执行新实例的 `setup()`。这意味着同一 Agent 身份每次恢复都会运行这段装配代码。临时属性、钩子和应用依赖由它重建；业务初始值使用 `state.register()` 保留已有值，一次性业务准备则检查已完成标记或应用记录。恢复的亲代链按归属关系就位，子 Agent 可以按需取得。

`recover_agent(id, **override_args)` 允许按契约覆盖恢复参数；改变某个已有身份的工作上下文前，应核对它保留的历史与状态是否仍适合新上下文。不同业务对象通常使用不同实例身份。

恢复消息和状态不等于重新执行未完成的工具或续跑进行中的 Turn。宿主根据持久进度和业务服务的实际记录决定后续工作。

## 归属关系与生命周期

Runtime 是归属图的根，Agent 可以属于 Runtime 或某个亲代节点。归属决定依赖查找、子节点管理和递归销毁；通信与协作可以另外组织。

| 操作 | 实例与记录的关系 |
|---|---|
| `await agent.destroy()` | 退出运行并释放实例，身份与会话记录保留，可再次恢复 |
| `await runtime.archive_agent(id)` | 运行时遗忘目标子树的身份，记录文件留档，普通查找不再恢复它 |
| `await runtime.shutdown()` | 关闭运行节点、排空持久化写入并执行插件收尾 |

销毁后不继续调用旧对象，应重新通过 Runtime 取得恢复出的实例。归档与物理删除不同；应用管理留档文件时，要考虑仍然存活的引用与业务保留规则。`archive_orphans()` 可用于清理运行时已识别的孤儿关系。

暂停与取消作用于执行，销毁与归档作用于实例及其可恢复身份。用户暂时关闭一个页面是否要销毁 Agent，由应用的工作连续性需求决定。

## Resource：共享应用对象

业务服务可以是普通 Python 对象：

```python
class Activity:
    async def record_search(self, agent_id: str, count: int):
        print(f"Search completed: {agent_id} count={count}")


runtime.register_resource("activity", Activity())
```

Agent 在 `setup()` 中取得同一个对象，再供自己的方法和钩子使用。例如，Agent 定义可以提供以下装配函数和业务方法：

```python
async def setup(self):
    self.state.register("completed_searches", 0)
    self.activity = self.get_resource("activity")


async def report_search_count(self):
    await self.activity.record_search(
        self.node_id, self.state.completed_searches,
    )
```

`setup()` 由创建与恢复流程调用，`report_search_count()` 是角色自定义的业务方法，`get_resource()` 是框架提供的资源接口。服务引用可以像这里一样放在普通属性，也可以由初始化中定义的处理器闭包持有。恢复后重新装配引用，资源对象本身不写入状态视图。

Resource 按 Runtime 中的名称注册，跨 Agent 共享，不沿亲代链逐层覆盖。它适合数据库连接、操作环境、业务 API 客户端或共享知识库。注册应在需要它的实例初始化前完成。

这些活对象不会因为注册而被序列化或自动暴露为模型工具。资源的创建与释放由应用管理；如果资源属于某个 Plugin，也可以在该插件的收尾中管理。Runtime 的关闭不能代替任意外部对象所需的业务清理。

## Provide/Inject：按作用域提供依赖

Provide/Inject 适合沿 Agent 归属关系传递运行期依赖或配置：

```python
runtime.provide("locale", "en")
# 在某个 Agent 的 setup 或运行方法中：
self.provide("workspace", workspace_path)
locale = self.inject("locale")
```

查找从当前节点开始，沿亲代链到 Runtime，最近的同名值优先。节点可以用 `provide()` 更新自己的值；后续 `inject()` 读取当前结果。找不到键时抛 `MissingProvideError`。

工具的指定参数也可以通过调用方注入：

```yaml
tools:
  - search-knowledge:
      args:
        ticket_id: "{{ self.inject('ticket_id') }}"
```

Agent 在初始化中提供自己的 `ticket_id`，同一个工具就能为不同实例操作不同对象。指定参数不进入模型可填写的参数表。

Provide 的值不会自动进入消息历史、模型上下文或持久化状态；显式把它渲染进提示词、作为工具输出或保存到状态时，则由那条数据路径决定后续呈现。它是依赖传递机制，作用域与信息暴露应一并核对。

| 数据需求 | 常用位置 |
|---|---|
| 身份相关的可序列化初始参数 | 创建参数 |
| 某个实例的临时工作数据 | 普通属性或闭包 |
| 某个实例需要恢复的进度 | `agent.state` |
| 归属子树内共享并允许局部覆盖的运行期依赖 | Provide/Inject |
| Runtime 内共享的活服务或重资源 | Resource |
| Runtime 需要持久化的应用级进度 | Runtime 状态视图 |

Runtime 的默认状态视图为 `runtime.state`，也可以通过 `await runtime.register_state(namespace, backend=...)` 使用独立命名空间（支持按命名空间路由到不同持久化后端；插件在 `async def start(self, runtime)` 阶段注册）。状态视图支持值语义写透、`get(key, copy=True)` 副本读与 `with state.mutate(key) as val:` 嵌套容器修改。

(runtime-model-settings)=
## 为一个 Runtime 选择配置来源

用户级模型配置便于项目共享接入身份。项目需要自己的配置文件时，在创建或恢复 Agent 前指定：

```python
runtime.set_providers("@/providers.yaml")
runtime.set_models("@/models.yaml")
runtime.set_model_tags("@/model-tags.yaml")
```

三个接口分别选择自己的文件，不改变三种配置的职责。代码指定的来源优先于相应路径环境变量，环境变量优先于配置目录推导的默认路径。

`set_models()` 与 `set_model_tags()` 登记后续模型解析使用的来源；`set_providers()` 立即重建 Runtime 的 Provider 注册表，实例化仍按需进行。因此这些调用适合放在装配阶段。已经存在的 Agent 持有已解析的 `model`，修改文件或来源不会自动重设每个活实例；需要更新时，通过该实例的模型选择接口明确操作，并考虑现有请求和资源。

## 通用配置与观察

通用配置与 Provider、Model、标签文件分别管理。`get_config()` 按框架默认值、项目 `config.yaml`、用户级 `config.yaml` 和运行期覆盖读取：

```python
runtime.set_config("support.preview_enabled", False)
enabled = runtime.get_config("support.preview_enabled", True)
```

项目与用户配置按既定优先级合并，运行期设置优先；配置命名空间可以提供相应校验。环境变量中的文件路径选择不等于把所有环境变量合并进这张配置表。

`runtime.snapshot()` 与 `agent.snapshot()` 提供只读观察，钩子负责执行过程中的推送。宿主可以把这些数据接到自己的日志、监控或界面，也可以在 Python 调试器中检查活对象。

一个完整的装配顺序通常是：创建 Runtime，选择配置，安装扩展，提供依赖与资源，注册共享能力，挂载根 Agent，然后把 Runtime 交给宿主。每一步都在需要消费它的实例初始化之前完成，运行中的依赖关系因此有明确的来源。
