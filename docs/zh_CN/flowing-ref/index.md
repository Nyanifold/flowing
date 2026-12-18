# Flowing 核心与应用编写

Flowing 为 Python 应用承载 Agent：应用创建 Runtime，加载可复用的 Agent 定义，取得运行中的实例，再通过消息、方法、属性和钩子把它们接入业务过程。Agent 的消息历史与持久状态由运行时管理；重试、压缩和交互协议等行为通过应用代码与扩展装配。

这套参考围绕一条应用开发过程展开：写出定义，理解执行，装配运行环境，选择扩展，再把这些部分连接成完整应用。

| 篇目 | 主要内容 |
|---|---|
| [01. 核心对象、模型接入与 `.fya` 写作](01-core-objects-models-and-fya.md) | Provider、Model、命令行与环境变量配置；Agent 定义、参数、方法、模板和能力绑定 |
| [02. Agent 的执行、上下文、状态与钩子](02-agent-execution-context-state-and-hooks.md) | 消息与回合、结果、上下文求值、持久状态、执行接入点和控制语义 |
| [03. Runtime：项目装配、智能体管理与共享资源](03-runtime-agent-management-and-resources.md) | 项目目录、类型加载、创建与恢复、生命周期、Resource、Provide/Inject 和配置接口 |
| [04. 能力扩展](04-extending-capabilities.md) | 工具定义与能力绑定、Composable 的实例行为组织、Plugin 的安装与生命周期 |
| [05. 内置 Composables 与 Plugins](05-built-in-composables-and-plugins.md) | 七个内置 Composable 与六个 Plugin 的行为、设计取舍与可扩展方式 |
| [06. 编写完整的 Agent 应用](06-agent-applications-and-collaboration.md) | 完整工单助理工程、应用双向交互、实例复用、多 Agent 协作和验证 |

## 适合 Flowing 的项目形态

Flowing 尤其适合这样的项目：应用主要在 Python 中运行，一个 Agent 围绕明确的业务对象或持续任务工作，既需要模型推理，也需要自身的方法、工作状态和执行规则。宿主需要在运行过程中取得这个实例，连接应用服务，或者根据业务事件调整它的后续行为。

例如，文档审阅程序可以按文档建立 Agent，保存已经检查的版本，在文档变化时发起新的审阅；工单系统可以复用同一份客服定义，为不同工单建立独立实例；开发工具可以把工作区状态、审批与界面事件接到 Agent 的执行过程。交互界面可以是网页、编辑器、后台任务或命令行，消息输入只是其中一种连接方式。

一种常用组织方式是：

```text
Python 应用
├── 业务数据与服务：文档、订单、知识库、通知、界面
├── Runtime：定义加载、实例管理、共享资源
│   ├── support.fya → ticket-42
│   ├── support.fya → ticket-43
│   └── reviewer.fya → reviewer
└── 应用流程：消息投递、方法调用、结果处理、顺序与并发
```

同一角色的指令、能力选择、局部方法和行为装配集中在定义中。共享操作放在 Tool 中，共享行为提炼为 Composable，任务指导材料放在 Skill 中，业务数据和外部服务由应用管理。这样，一个 Agent 的定义能说明它采用什么能力和规则，共享实现也有明确的维护位置。

内置扩展既可直接采用，也可作为自写扩展的设计样本。它们采用具体的策略取舍，应用可以自由拓展，以覆盖自己的功能需求。

Agent 的归属关系控制生命周期和依赖查找；协作方式按应用需要选择。固定步骤可以由 Python 驱动，需要模型选择委派对象时可以绑定子 Agent 调用工具，需要独立角色交换信息时可以启用 Peers。应用可以只使用其中需要的部分。

## 配套工程与代码阅读

第六篇的{ref}`工单助理工程 <support-project>`提供完整的定义、工具、应用服务和宿主调用代码。正文中的独立片段会说明它所在的对象或函数；完整文件和需要阅读的实现直接嵌入 Markdown，配套源码用于运行与验证。

代码中的提示词、日志和异常消息使用英文，解释与注释使用中文。真实模型的措辞会变化，示例的验证围绕工具调用、状态、结果结构和应用事件进行。配置文件只保存凭证引用，凭证值由运行环境提供。

```{toctree}
:hidden:
:maxdepth: 1

01-core-objects-models-and-fya
02-agent-execution-context-state-and-hooks
03-runtime-agent-management-and-resources
04-extending-capabilities
05-built-in-composables-and-plugins
06-agent-applications-and-collaboration
```
