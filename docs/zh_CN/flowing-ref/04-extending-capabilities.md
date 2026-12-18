# 04. 能力扩展

应用需要扩展的内容有不同的作用范围。一项检索或文件操作可以成为 Tool；多个角色共用的实例行为可以成为 Composable；共享工具、服务、配置和生命周期可以组织成 Plugin。角色定义再选择这些能力，并表达自己需要的用法。

| 组织方式 | 主要职责 | 使用位置 |
|---|---|---|
| Tool | 定义可调用的操作、输入和结果 | Runtime 注册或按文件加载，Agent 选择绑定 |
| Composable | 为传入实例装配一项可复用行为 | 在 `setup()` 或明确的实例装配代码中调用 |
| Plugin | 提供一组 Runtime 级共享能力与安装、收尾逻辑 | 应用构造插件并调用 `runtime.install()` |

例如，搜索工具负责查询记录；某个角色的搜索预算由它的 Composable 决定；Plugin 可以统一提供查询服务并注册搜索工具。预算和服务分别有自己的归属，角色采用的组合保持显式。

## 先使用定义提供的能力

普通工具与子 Agent 引用可以直接列出来：

```yaml
tools:
  - read
  - bash
  - ./tools/search.fya
  - subagent-invoke
subagents:
  - ./reviewer.fya
```

名称、参数声明和默认值来自被引用的定义，无需在这里重复写。默认或内置命名空间中的工具可按裸名引用，其他命名空间用限定名；文件路径用于加载相应定义。在 Agent `.fya` 的 `tools`、`subagents` 中，`./`、`../` 从当前 Agent `.fya` 所在目录解析；`@/` 从项目目录解析。内置工具直接使用 `read`、`bash` 等名称，应用同名定义可以按默认名称查找规则覆盖它们；需要显式选择内置来源时才写 `builtin::read` 这样的限定名。

`tools` 选择操作，`subagents` 选择可以创建的 Agent 类型。声明一个类型不等于创建一个实例。模型看到的是当前绑定形成的工具声明或子 Agent 目录；程序化创建和模型委派分别使用自己的调用入口。

## 用 Python 定义一个工具

`ScriptTool` 让作者以普通 Python 参数和返回值实现操作。示例先定义一个应用自己的查询服务，`search()` 是它的业务方法：

```python
class RecordStore:
    """演示用查询服务，由 RecordsPlugin 创建并管理生命周期。"""

    def __init__(self):
        self.closed = False
        self.queries: list[dict] = []

    def search(self, scope: str, query: str) -> dict:
        if self.closed:
            raise RuntimeError("Record store is closed")
        result = {"scope": scope, "query": query, "matches": []}
        self.queries.append(result)
        return result

    async def close(self):
        self.closed = True
```

工具从调用方 Runtime 取得这个服务，并调用它的查询方法：

```python
from flowing import Agent, ScriptTool


class SearchRecords(ScriptTool):
    name = "search-records"
    description = "Search records in a selected collection."

    async def execute(self, *, query: str, scope: str = "public", caller: Agent) -> dict:
        store = caller.get_resource("records:store")
        return store.search(scope, query)
```

这个类继承 `flowing.ScriptTool`，`caller` 的类型为 `flowing.Agent`。类体显式声明工具名和说明，`execute()` 的类型标注与默认值生成参数模型。`scope` 默认是 `public`；普通绑定可以沿用这个契约。`caller` 由框架注入，不是模型需要填写的参数。

需要数值范围、枚举或更细的说明时，可以定义 Pydantic `BaseModel` 并通过 `args_model` 提供。标注足以表达契约时，直接从函数签名推导即可。工具返回普通字符串、字典、媒体或其他受支持值，框架负责包装结果；同步函数和普通异步函数都可以使用。

工具可以从 `caller` 获取应用资源，但不需要知道当前角色采用什么预算、审批或重试规则。把一个共享操作注册到 Runtime 后，各个角色再装配自身的行为。

### 按文件加载 Python 工具

文件通道从文件名或通用文件所在目录推断工具身份。一个 `tools/normalize-title.py` 可以包含一项打标函数：

```python
from flowing import flowing_tool


@flowing_tool
def normalize_title(*, title: str) -> str:
    """归并标题中的连续空白。"""
    return " ".join(title.split())
```

函数标注提供参数，docstring 提供说明，工具身份由文件推断为 `normalize-title`。Agent 可直接写 `tools: [./tools/normalize-title.py]`。文件加载会保留来源身份；需要再次取得该文件定义时，可以继续使用同一路径，不把它假定成 Runtime 默认命名空间中的裸名。文件中也可以定义一个 `ScriptTool` 子类；按文件加载时，显式名称要与文件身份一致。

一份自动发现的 Python 工具文件应有唯一可识别的定义，不同时放多个打标函数或混用打标函数与工具子类。需要指定某个实现符号时，可以通过工具 `.fya` 的 `callable` 引用它。

### 用工具 .fya 引用 Python 实现

`tools/format-title.fya`：

```yaml
type: script
description: Format a document title.
callable: ./format_impl.py::format_title
```

`tools/format_impl.py`：

```python
def format_title(*, title: str, prefix: str = "") -> str:
    return prefix + " ".join(title.split())
```

这里不需要再写 `args`，加载器从 Python 签名取得契约。`callable` 中的 `./`、`../` 相对这份工具 `.fya` 文件所在目录，`::` 后面是函数或类名。指针指向裸函数时，不再为该函数同时加 `@flowing_tool`。

Agent `.fya` 的 `$script` 用来合成 Agent 方法；工具 `.fya` 的 Python 实现通过 `callable` 提供。工具 `.fya` 使用 YAML 声明，不接收 Agent 的匿名正文、具名块或 `$script`；字段依据具体 `type` 解释。

## 用声明连接命令、HTTP 与 MCP

CLI 和 HTTP 声明没有可供推导的 Python 参数签名，所以工具定义要声明输入参数。一个运行检查的工具文件可以写为：

```yaml
# tools/check.fya
type: cli
description: Run project checks.
command: python -m pytest {{ path }}
args:
  path: {type: string, default: tests/}
```

模板插入值按 shell 参数转义，进程退出码、标准输出和标准错误作为结果提供。非零退出码是操作结果的一部分，应用或模型根据它判断检查是否通过。

一个 HTTP 工具文件可以写为：

```yaml
# tools/find-record.fya
type: request
description: Find a business record.
url: https://example.com/records/{{ record_id }}
method: GET
args:
  record_id: str
```

声明中的参数按 RequestTool 规则进入路径、查询或请求体。真实端点、鉴权和错误处置由应用按服务契约配置。

MCP 声明连接已有工具服务器，例如应用提供的本地进程：

```yaml
# knowledge.fya，与 Agent 定义放在同一目录
type: mcp
command: python
args: [/absolute/path/to/server.py]
```

这里的绝对路径替换为应用自己的服务器实现。MCP 的 `args` 是进程参数列表，工具的参数 schema 从服务器取得。远程服务器可以按 MCP 工具契约使用 URL 与对应传输方式配置。

### MCP 工具的命名与引用

一个 MCP 声明对应一组服务器工具。Flowing 给每个实际操作组合出规范名：

```text
<MCP 声明名>--<服务器原始工具名>
```

中间是两个连字符。声明名按工具文件或目录推断，例如 `knowledge.fya`、`knowledge/TOOL.fya` 都得到 `knowledge`；选填的 `name` 字段应与推断名一致。

假设服务器提供 `search_docs` 和 `get_document`：

| 名称所在位置 | 写法 |
|---|---|
| MCP 声明名 | `knowledge` |
| 服务器原始工具名 | `search_docs` |
| Flowing 中该操作的规范名 | `knowledge--search_docs` |
| 同一来源的另一个操作 | `knowledge--get_document` |

服务器工具名按原样保留，例如这里的下划线不转换成连字符。`--` 是声明名与服务器工具名的组合分隔符，与 `::` 命名空间分隔符分别使用。给声明取名时避免包含 `--`，使组前缀能够明确识别；同一 Runtime 中的不同 MCP 来源应使用不同声明名。

在上述同目录布局中，Agent 可以直接引用具体操作：

```yaml
tools:
  - knowledge--search_docs
  - knowledge--get_document
```

声明装配时会找到 `knowledge.fya`，连接服务器取得工具信息并展开，再建立这些绑定。`knowledge` 本身表示工具组，不能把它当成一项可执行操作。需要选择部分操作时，显式列出相应合成名即可；`knowledge--*` 可以按组展开匹配到的操作。

如果希望模型使用较短的名称，可以把条目写成 `knowledge--search_docs as find-documents`。别名只改变当前 Agent 的模型可见名称，服务器调用仍使用原始的 `search_docs`，操作范围也不会仅因改名而变化。

MCP 声明文件中的 `tools` 和 `overrides` 作用于服务器原始名称。例如，需要选择服务器子集并补充说明时，可以在 `knowledge.fya` 中增加：

```yaml
tools: [search_docs, get_document]
overrides:
  search_docs:
    description: Search the maintained document collection.
```

这里写 `search_docs`，Agent 的绑定中则写 `knowledge--search_docs`；已经设置 Agent 别名时，调用前钩子的名称筛选还要与该绑定的实际可见名称对应。

程序化 `add_tool()` 是同步装配入口，使用尚未展开的 MCP 合成名前，应先明确完成异步展开：

```python
await runtime.tool_registry.expand_mcp(
    "knowledge--search_docs", source_dir=agent.source_dir,
)
agent.add_tool("knowledge--search_docs")
```

这段代码以当前 Agent 定义目录查找组声明。项目把组集中到其他目录时，应在装配阶段按实际文件路径加载，并为合成名查找提供可解析的组来源。


同名字段出现在不同层时具有不同含义：

| 所在位置 | `args` 的含义 |
|---|---|
| Python 或工具定义的参数声明 | 操作本身的输入契约；可从 Python 标注推导，也可显式声明 |
| CLI、HTTP 工具 `.fya` | 工具输入 schema |
| MCP 进程声明 | 启动服务器的命令参数列表 |
| Agent 的 `tools`、`subagents` 绑定体 | 这个 Agent 对已有参数契约的指定值、改名或稀疏覆写 |

## 只在绑定中写需要的差异

假设 `SearchRecords` 已注册为 `records::search-records`。不需要改变用法时：

```yaml
tools:
  - records::search-records
```

如果一个角色分别搜索政策和订单，可以为同一个执行对象建立两种确实不同的视图：

```yaml
tools:
  - records::search-records as search-policy:
      args:
        scope: policies
  - records::search-records as search-orders:
      args:
        scope: orders
```

两个名字对应不同的固定查询范围；模型只提供 `query`，不填写 `scope`。其他参数继续来自工具定义，无需复制。这里的别名表达两种用途；来源名称已经合适时直接引用。

绑定中的参数有以下常用写法：

| 写法 | 含义 |
|---|---|
| `scope: policies` | 指定值，对模型不可见，执行时由绑定提供 |
| `ticket_id: "{{ self.ticket_id }}"` | 调用时根据当前实例提供指定值 |
| `query: {description: "A focused policy query."}` | 只覆写这一项声明，其余 schema 信息从原定义继承 |
| `query as question: {}` | 改变模型可见参数名，空补丁继承原声明 |

指定值优先于模型实参，模型实参优先于默认值。指定参数不在模型可填写的 schema 中；框架仍按工具契约检查最终实参。声明层的描述也不代替实际数值约束或业务校验。

长描述可以用深层具名块写入。以下片段位于 Agent 定义中，按当前绑定名定位：

```text
tools:
  - records::search-records:
      args:
        query: {}
---
$tools.search-records.args.query.description:
Use a focused query that names the policy or record being examined.
```

这里的 `query` 确实有一个额外的描述，因此存在覆写体。其余参数仍保持默认声明。

## 子 Agent 类型的默认用法与定制

子 Agent 的参数来自角色定义的 `args` 或 `setup()` 签名。例如以下评审者接受带默认值的 `locale`：

```text
description: "Review the supplied document."
model_tag: default
---
$system_prompt:
Review the supplied document. Reply in {{locale}}.
---
$script:
async def setup(self, locale: str = "en"):
    self.locale = locale
```

普通绑定直接使用：

```yaml
subagents:
  - ./reviewer.fya
```

角色确实要固定评审语言时，才在绑定中写差异：

```yaml
subagents:
  - ./reviewer.fya:
      args:
        locale: fr
```

这使模型委派时使用固定语言，其他参数仍来自被引用的定义。别名、描述覆写与参数定制在子 Agent 绑定中采用相同的组织原则。

模型委派需要显式绑定 `subagent-invoke`，并从目录选择类型。`invoke_subagent()` 也按绑定名解析参数，使用上述指定值和覆写。普通 Python 的 `create_subagent()` 是直接创建入口，不经过绑定层，类型引用与实参原样传给 Runtime；例如 `await agent.create_subagent("@/reviewer.fya", locale="fr")` 明确指定文件和参数。应用确定的协作顺序也可以由宿主直接驱动。子 Agent 绑定不是 Peer 实例目录，Peer 使用的是实际 Agent ID。

## Composable 的作用是复用实例行为

把某个角色的行为写成方法和几个钩子后，另一个角色可能需要同样的规则。Composable 用普通函数把装配过程复用起来，调用处保留它的依赖和参数。

下面的函数按工具绑定名限制当前实例的调用次数，并返回一个预算查询函数：

```python
from flowing import Agent
from flowing.errors import Intercepted


def use_tool_budget(agent: Agent, *, tool_name: str, limit: int = 3):
    """为当前实例的指定工具设置调用预算，返回剩余预算查询函数。"""
    if limit < 0:
        raise ValueError("Tool budget must be non-negative")
    key = f"tool_budget:{tool_name}"
    agent.state.register(key, 0)

    def remaining():
        return max(0, limit - agent.state[key])

    def guard(current, call):
        if remaining() == 0:
            raise Intercepted("Tool budget exhausted. Use the available results.")
        current.state[key] += 1
        return call

    agent.hooks.before_tool_call[tool_name](guard, by=f"tool-budget:{tool_name}")
    return remaining
```

这个函数使用 `Agent.state` 保存已消费次数，在调用前检查并计数。预算上限是本次装配参数，处理器和返回函数捕获它。恢复出的实例重新装配处理器，计数通过状态视图继续；预算上限本身是否需要持久化，可以由应用选择另一项状态登记。

在定义中可以这样采用它：

```python
from app_extensions import use_tool_budget


async def setup(self):
    self.remaining_policy_budget = use_tool_budget(
        self, tool_name="search-policy", limit=3,
    )
```

宿主可以调用 `agent.remaining_policy_budget()` 观察剩余额度。`app_extensions` 是项目的普通 Python 模块，应按应用的包结构或脚本导入路径提供。

Composable 不需要继承框架类，也没有 `install()`。函数可以设置属性、绑定方法、使用闭包、登记状态、注册钩子、返回对象或执行其他应用逻辑。影响范围由实现决定。临时数据可以放闭包或普通属性，持久数据可以使用 Agent 状态或应用自己的存储。

这种组织方式把共享实现与每个角色的采用方式连接起来：共享规则维护一份，角色定义明确写出是否启用、作用于哪个工具、使用什么参数。调用顺序、重复调用和拆除方式也属于函数的契约。

## Plugin 提供 Runtime 级的共享能力

Plugin 可以理解为一套可复用的、针对 Runtime 的固定扩展流程。应用构造插件后，`install(runtime)` 执行约定的装配步骤，`shutdown()` 承担相应收尾；具体资源、工具和参数可以由插件的构造参数决定。

这个流程既可以向 Runtime 注入 Resource 或 Provide 值、注册工具定义和 Agent 类型，也可以直接为 Runtime 赋值普通属性，或按约定提供方法。它把这组扩展步骤集中到一个可安装、可复用的单元中。

多个 Agent 需要同一个查询服务和一组工具时，应用可以把它们组织为 Plugin。`RecordsPlugin` 与上面的 `RecordStore`、`SearchRecords` 放在同一个 `app_extensions.py` 中。它创建自己的服务，安装时注册资源和工具，关闭时释放服务：

```python
from flowing import Runtime
from flowing.plugins import Plugin


class RecordsPlugin(Plugin):
    name = "records"
    dependencies = []
    namespace = "records"

    def __init__(self):
        self.store = RecordStore()

    def install(self, runtime: Runtime) -> None:
        runtime.register_resource("records:store", self.store)
        runtime.register_tool(SearchRecords(), namespace=self.namespace)

    async def shutdown(self) -> None:
        await self.store.close()
```

插件继承 `flowing.plugins.Plugin`，声明 `name` 和 `dependencies`。这里使用 `records` 命名空间注册工具；Agent 以 `records::search-records` 引用这个安装单元提供的操作。查询服务由这个插件创建，并在插件关闭时释放。


如果扩展需要给宿主提供直接访问的属性，也可以在 `install()` 中明确赋值：

```python
runtime.records_store = self.store
```

这里的 `records_store` 是这个扩展自行提供的普通属性，不是 Runtime 预置接口。直接赋值按 Python 的属性规则生效；扩展要明确公开成员的名称、同名处理和生命周期。Resource、工具注册和普通属性分别提供不同的访问方式，由应用选择实际需要的装配。

应用在创建或恢复 Agent 前安装插件：

```python
from app_extensions import RecordsPlugin

runtime.install(RecordsPlugin())
```

框架对插件实例回调安装和关闭两个生命周期方法。每个 Runtime 对同名插件安装一次，重复安装报错。插件名是 Runtime 内的标签；相应工具、资源和依赖键也应采用清楚的名称，避免与其他扩展冲突。

`dependencies` 声明其他插件注册名，框架检查已安装依赖图：缺失依赖告警，循环依赖报错。插件间协作通过明确的依赖值或通信进行，安装代码以注册能力为主。

Plugin 可以提供工具、Agent 类型、Provide 值、Resource、配置命名空间和全局状态。它把共享能力和生命周期整理成可以分发的安装单元。具体角色采用哪些能力、如何呈现给模型，仍由该实例的定义与装配决定。

## 三种扩展怎样组合

在这个例子中，Plugin 提供共享服务和搜索操作，Tool 定义输入及执行，Composable 为某个实例的 `search-policy` 绑定设置预算。另一个实例可以使用相同工具但采用不同预算，或者不启用这项规则。

内置扩展也按这种作用范围组织：重试和输出校验是实例行为；Skills、Peers 等插件提供需要共享安装的机制，再由实例选择。Plugin 不要求所有能力都同时采用，Composable 也不要求每个应用行为都经由模型工具。

一个定义应能明确表达：它选择了哪些操作和角色，哪些参数使用默认值，哪些参数由应用指定，哪些行为被装配，以及它依赖哪些共享服务。共享实现可以继续拆分成正常的 Python 模块，通过绑定、函数调用和安装入口连接到应用。

配套的完整角色定义把两种搜索视图、预算函数和默认子 Agent 引用放在一起：

```text
description: "Choose a policy or order search according to the task."
model_tag: default
tools:
  - records::search-records as search-policy:
      args:
        scope: policies
  - records::search-records as search-orders:
      args:
        scope: orders
subagents:
  - ./reviewer.fya
---
$system_prompt:
Use the appropriate search operation for the task. Respect blocked results.
---
$script:
from app_extensions import use_tool_budget


async def setup(self):
    self.remaining_policy_budget = use_tool_budget(
        self, tool_name="search-policy", limit=2,
    )
```
