# 01. 核心对象、模型接入与 `.fya` 写作

一个 Flowing 应用把两类代码连接起来：Agent 定义描述角色、能力和局部行为，Python 入口负责把这些定义装配成运行中的对象。先看这些对象，再为它们配置模型和编写定义，就能把文件里的声明对应到实际执行。

## 定义、实例与运行环境

| 对象 | 职责 |
|---|---|
| Agent 定义 | 可复用的角色定义，包括提示词、能力绑定、参数、方法和初始化逻辑；可以用 `.fya` 或 Python 子类编写 |
| Agent 实例 | 运行中的对象，拥有自己的消息队列、工作循环、消息历史、状态和钩子；宿主可以直接调用它的方法 |
| Runtime | 承载一个 Flowing 项目的实例和共享能力，管理创建、查找、恢复、资源与关闭 |
| Tool | 一项可执行操作；同一操作可以被多个 Agent 以不同的绑定方式使用 |
| Provider | 模型 API 的执行适配器，负责请求、响应、流式输出和协议映射 |
| Model | 一次模型选择所需的配置，包括 Provider 条目、API 模型 ID 和调用参数 |

例如，同一份 `support.fya` 可以挂载成 `ticket-42` 和 `ticket-43`。两者使用相同的角色定义，但有不同的初始化参数、历史、持久状态和钩子注册表。修改其中一个实例的普通属性，不会给另一个实例赋同样的值。

## Provider、Model 与 model_tag

模型接入分为三个配置层：

```text
Agent.model_tag
    → model-tags.yaml 中的标签映射
    → models.yaml 中的模型条目
    → providers.yaml 中的 Provider 条目
    → 适配器与远端 API
```

下面用 OpenRouter 适配器举例。`reference-provider` 和 `reference-model` 是应用自己选择的条目名；`<your-api-model-id>` 要替换成接入服务支持的实际模型 ID。

`providers.yaml`：

```yaml
reference-provider:
  adapter: openrouter
  api_key: "{{env.OPENROUTER_API_KEY}}"
```

`models.yaml`：

```yaml
reference-model:
  provider: reference-provider
  model: <your-api-model-id>
```

`model-tags.yaml`：

```yaml
tags:
  default: reference-model
```

`adapter` 选择实现协议的适配器，`provider` 选择接入身份，`model` 是发给服务端的模型 ID。`model_tag: default` 是 Agent 的逻辑选择，可以让多个角色共用一套映射。标签指向单个模型条目；标签未定义时查找 `default`，没有可用的 `default` 就报错。

模型条目还可以声明温度、上下文窗口或适配器支持的扩展参数。参数是否被远端接受由具体 API 决定；`context_window` 等框架观测信息要按实际模型能力填写。

## 用命令行建立配置

安装项目依赖后，配置工具与框架入口分别是 `flowing-config` 和 `flowing`：

```console
uv sync
uv run flowing-config providers add
uv run flowing-config models add
```

在 Provider 路径提示处回车使用用户级默认文件。条目名填写 `reference-provider`，适配器选择 `openrouter`；由于 `openrouter` 同时支持 API key 与 OAuth 订阅登录，工具会先提示选择认证方式（直接回车或输入 `1` 选择 API key），随后在 API key 提示处输入 `env.OPENROUTER_API_KEY`，工具将它保存为环境变量引用。适配器提供的默认端点可以直接采用，也可以填写自己的接入端点；其余可选字段（如 `app_url`、`app_title`）均可回车跳过。通过 `flowing-config` 写入或更新 `providers.yaml` 时会自动强制 `0600` 权限，`flowing-config providers list` 对明文密钥会进行中间打码展示（如 `sk-a****wxyz`）。

若使用支持 OAuth 订阅登录的适配器（如 `anthropic`、`openai-codex`、`github-copilot`、`kimi-coding`、`openrouter` 等），可在认证方式提示中选择 `2`（OAuth），条目会保存 `auth: {type: oauth, slot: <name>}`，而实际令牌独立存放在 `$FLOWING_CONFIG_HOME/credentials/<slot>.json`（权限 `0600`）。若该槽位尚无凭证，`providers add` 会自动进入登录引导（在 Access token 处直接回车可跳过）；之后也可随时单独登录或登出：

```console
flowing-config providers login [slot]
flowing-config providers logout [slot]
```

添加 Model 时，条目名填写 `reference-model`，引用 `reference-provider`，并填入实际 API 模型 ID。配置工具会先提示 `context_window` / `max_output_tokens`，再按适配器与模型 ID **优先提示厂商推荐参数**（如 `reasoning_effort` / `reasoning.effort` 等，`extra_body` 排在末尾；仅消费 `thinking_budget` 的协议会在之后将其作为旧版选项提示），其余可选字段均可回车跳过，扩展字段仍可按服务要求填写。以下命令可以查看对应操作的参数：

```console
flowing-config providers --help
flowing-config models --help
```

把上面的标签映射写入用户配置目录的 `model-tags.yaml`。本篇最小项目统一使用这三份用户级文件，项目目录中无需再放一套同名配置。

## 环境变量与配置来源

默认配置目录为 `~/.flowing`。各路径变量分别控制自己的文件：

| 环境变量 | 作用 |
|---|---|
| `FLOWING_CONFIG_HOME` | 用户配置目录，默认 `~/.flowing` |
| `FLOWING_PROVIDERS_PATH` | 指定 `providers.yaml` 的路径 |
| `FLOWING_MODELS_PATH` | 指定 `models.yaml` 的路径 |
| `FLOWING_MODEL_TAGS` | 指定 `model-tags.yaml` 的路径 |
| `OPENROUTER_API_KEY` 等凭证变量 | 供配置中的 `{{env.X}}` 引用读取 |

例如，在启动应用的同一个 shell 中设置：

```bash
export OPENROUTER_API_KEY='<your key>'
export FLOWING_CONFIG_HOME="$HOME/.flowing"
```

单个路径变量优先于配置目录推导的默认路径。`FLOWING_MODEL_TAGS` 的名字没有 `_PATH` 后缀。环境变量引用在 Provider 条目加载时递归替换（支持顶层及嵌套在 `headers` 等映射/列表中的 `{{env.VAR}}`）；变量缺失时替换为空串并告警，其他条目的加载继续。缺失凭证的条目在实际调用时可能产生鉴权错误。OAuth 槽位凭证存放在 `$FLOWING_CONFIG_HOME/credentials/<slot>.json`（`0600`），不写入 `providers.yaml`。

配置来源与配置内容是两件事。环境变量用于选择文件，文件中的条目决定接入身份、模型和标签。Runtime 也能通过{ref}`配置设置函数 <runtime-model-settings>`为一个项目选择这些来源。

## 一份包含自身方法的 Agent 定义

`root.fya`：

```text
description: "An assistant with a configurable presentation style."
model_tag: default
---
$system_prompt:
You are helping {{name}}.
Use the {{style}} presentation style.
---
$script:
def set_style(self, style: str):
    self.style = style


async def setup(self, name: str):
    self.name = name
    self.style = "concise"
```

`.fya` 由配置映射、文本块和 Python 脚本组成。`$script` 中带 `self` 的函数成为 Agent 的实例方法；`setup()` 接收创建参数，给这个实例装配属性和行为。`set_style()` 是这份定义提供的应用方法，不是框架内置接口。宿主取得该角色对象后可以调用 `agent.set_style("detailed")`。模板在组装模型上下文时读取实例属性，因此后续请求会使用更新后的 `style`。

这几个名字具有不同的作用：

| 名字 | 含义 |
|---|---|
| `root.fya` 推断出的定义名 | Agent 类型的身份；可选的 `name` 字段用于一致性检查 |
| `agent_id="assistant"` | Runtime 中一个具体实例的身份 |
| 工具或子 Agent 的 `as` 别名 | 当前 Agent 对模型呈现的能力名称 |
| `model_tag` | 模型配置中的逻辑标签 |

### 最小项目入口与调用

把 `root.fya` 和下面两个 Python 文件放在同一目录。`main.py` 创建 Runtime 并挂载实例：

```python
from flowing import Runtime


async def main(name: str = "Reader") -> Runtime:
    runtime = Runtime(persist_dir="@/.flowing")
    await runtime.mount("@/root.fya", agent_id="assistant", name=name)
    return runtime
```

路径中的 `@/` 表示当前 Flowing 项目目录，例如 `@/root.fya`。项目目录如何确定，见 {ref}`Flowing 项目与项目目录 <flowing-project-directory>`。

`host.py` 是调用这个项目的 Python 程序：

```python
import asyncio
from pathlib import Path
from flowing import launch


async def run():
    runtime = await launch(str(Path(__file__).resolve().parent), name="Reader")
    try:
        agent = await runtime.get_agent("assistant", strict=True)
        agent.set_style("detailed")
        result = await agent.query("Explain what you can help with.")
        if result.status != "completed":
            raise RuntimeError(f"Agent turn ended with {result.status}")
        print(result.final_text)
    finally:
        await runtime.shutdown()


asyncio.run(run())
```

设置凭证后运行 `python host.py`，即可验证模型接入与这份定义。宿主也可以把相同的调用放进服务请求、编辑器操作或后台任务中。

## 分节、正文与具名块

顶头、独占一行的 `---` 分隔文件各段。文件可以由 `---` 开头；多个 YAML 映射段按出现顺序合并，重复顶层字段会报错。普通文本需要与 YAML 配置区分：

```text
description: "A document reviewer."
model_tag: default
---
Read the supplied document and report concrete issues.
---
$script:
async def setup(self):
    self.revision = 0
```

这里没有块头的正文成为 Agent 的 `system_prompt`。也可以像前面的文件那样显式写 `$system_prompt:`。同一个提示词不能同时用两个实际值重复声明。`$description:` 等具名块适合较长文本。

具名块由分隔线后紧跟的 `$<字段路径>:` 引出，正文中的裸 `$script:` 不会自行打开脚本块。文本中的顶头代码围栏保护其中的分隔线和伪块头；围栏要完整闭合。脚本按 Python 词法识别边界，三引号字符串、括号和续行中的分隔线保留在脚本中。

`_` 表示待填值 `PENDING`，可由具名块或初始化逻辑兑现；`null` 是实际的 `None`。字段需要保存字面字符串 `_` 时，使用 Parsable 的字面量写法 `$"_"`。

## 参数、字段与脚本的分工

`args` 可以显式声明创建参数：

```yaml
args:
  ticket_id: {type: string, description: "Ticket identifier."}
  locale: {type: string, default: en}
```

也可以从 `setup(self, ticket_id: str, locale: str = "en")` 的标注与默认值推导。两者同时出现时，`setup()` 的参数要在 `args` 声明中有对应字段。创建参数会保存到实例身份记录中，应可 JSON 序列化；应用服务通过资源或依赖注入提供。

脚本中的导入和模块级辅助代码保留在模块作用域，带 `self` 的方法属于 Agent。实例属性在 `setup()` 或运行方法中通过 `self.xxx` 赋值。`setup()` 在首次创建时执行，每次恢复出新对象时也会执行，用于搭建这个对象，而不是保证某项业务准备只运行一次。需要保留的初始值通过 `self.state.register()` 登记；需要一次性业务初始化时，应用显式检查可恢复的标记或自己的存储记录。普通赋值适合重建临时属性。

框架保留字段包括 `description`、`system_prompt`、`model_tag`、`args`、`tools`、`subagents` 等。应用还可以声明自己的字段，例如 `output`、`skills`、`search_limit`。这些数据的作用由消费它们的程序决定：`output` 可以交给输出校验 Composable，`skills` 可以交给 Skills 扩展，自定义规则也可以读取自己的字段。

## 选择角色使用的能力

定义用列表选择已经存在的工具和子 Agent 类型：

```yaml
tools:
  - read
  - subagent-invoke
  - ./tools/search.fya
subagents:
  - ./reviewer.fya
```

普通引用使用工具或子 Agent 定义提供的名称、参数和默认值，无需重复声明参数。`subagents` 选择的是类型，实际实例在创建或唤起时产生。

应用需要为当前角色调整某项能力时，可以在绑定中写差异；工具本身怎样定义、绑定中的 `args` 如何覆写，以及 Composable 和 Plugin 如何组织共享能力，见[能力扩展](04-extending-capabilities.md)。

## 字符串、模板与文件引用

普通字符串中的 `{{name}}` 或 `{{ self.name }}` 在求值时读取当前 Agent。完整表达式可以取得原生值；提示词文本应最终求值为字符串。文件引用使用 `$` 前缀，例如 `system_prompt: $./prompts/support.md`；引用路径中的 `./`、`../` 以当前 `.fya` 文件所在目录为基准，`@/` 以 Flowing 项目目录为基准。`$"..."` 用于保存不继续求值的字面内容。

提示词和能力绑定在框架消费时求值；自定义字段由使用它的应用代码或扩展决定何时求值。持有 Parsable 对象的代码可以显式调用它的 `resolve(agent)`，取得当前上下文中的值。

一份可用定义要同时满足：文件分节合法，创建参数与初始化签名一致，引用能解析，能力已注册或能从路径加载，模板使用的属性在求值时存在。能力选择、局部方法与启用行为放在同一份定义中，可以逐项核对这些关系。
