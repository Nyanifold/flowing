# 05. 内置 Composables 与 Plugins

运行时提供错误通道、上下文、消息、状态和钩子，应用把这些机制组合成需要的行为。内置 Composables 和 Plugins 提供可直接使用的实现，也提供设计和编写扩展的具体样本。

每项内置实现围绕一组需求作出策略选择，例如哪些错误重试、何时压缩、保留哪些消息、怎样投递通知。它们不意味着相应功能的全部需求都已被考虑。应用可以按实际任务采用、组合、扩展或改写这些实现，也可以使用相同机制编写自己的方案。

理解一项实现时，可以依次看它使用的数据、接入的执行时点、注册的能力、状态归属和停止条件。这样既能判断当前实现是否适合应用，也能知道需要调整的部分放在哪里。

## 把行为装配到实例

Composable 是接收 Agent 的普通函数。它可以注册钩子、设置属性、管理状态或建立其他应用关系。定义在 `setup()` 中显式选择所需行为：

```python
from flowing.composables import use_retry, use_validate_turn_result


async def setup(self):
    use_retry(self, max_retries=2)
    use_validate_turn_result(self, max_retries=2)
```

这些函数对当前实例装配。内置函数的代码展示了如何通过明确的参数选择一项实例行为，而不是由框架核心预先规定它。恢复时新实例重新运行 `setup()`，临时处理器随对象建立，持久值按所选状态渠道恢复。同一个实例多次调用一个函数是否安全，要看该函数自己的契约。

Plugin 负责 Runtime 级安装，例如注册共享工具或提供通信总线：

```python
from flowing.plugins.skills import SkillPlugin

runtime.install(SkillPlugin())
```

安装、实例侧启用和模型工具绑定是不同步骤。Skills 需要安装插件、调用 `use_skill()`，并显式绑定加载工具；Cron 的程序化能力可以只调用 `use_cron()`；Workflow 有自己的编排对象。根据实际扩展完成各步骤。

## 请求失败后的重试

`use_retry()` 在 Provider 错误通道上处理可重试异常：

```python
from flowing.composables import use_retry

# 放在目标 Agent 的 setup() 中。
use_retry(self, max_retries=3, base_delay=1.0, backoff="exponential")
```

默认最多重试 3 次，基准等待 1 秒，指数退避；`backoff="fixed"` 使用固定等待。计数按逻辑回合管理，可重试类错误才继续，不可重试和未知错误结束本回合。重试发生在同一回合内，退避等待不调用模型。

它注册 `before_turn` 和 `on_provider_error` 处理器，所有者为 `retry`。这个实现把回合计数和错误决策连接起来；应用可以调整错误分类、等待策略或终止条件，编写适合自己服务限制的版本。这项策略处理 Provider 调用失败，不负责业务工具的重做。其他错误处理器也参与同一链，组合时要核对最终是否继续及模型选择。

## 两种上下文压缩

`use_compact()` 与 `use_auto_compact()` 使用不同触发时点和保留方式：

| 函数 | 触发与结果 |
|---|---|
| `use_compact(self, threshold=0.8)` | 主回合模型响应后检查占用，通过副线生成全量摘要，建立新根并切换当前路径 |
| `use_auto_compact(self, threshold=0.8, ...)` | 主回合请求前检查占用，保留链头和近期原始消息，中段生成摘要，然后重建本次请求 |

占用率依赖模型的 `context_window`，未提供窗口信息时没有可用的百分比判断。摘要会产生额外模型调用。旧分支保留，当前上下文使用压缩后的路径。

请求前保留工作现场的一种配置是：

```python
from flowing.composables import use_auto_compact

use_auto_compact(
    self, threshold=0.8,
    head_tokens=4000, tail_tokens=12000, user_instruction_tokens=2000,
)
```

`head_tokens` 和 `tail_tokens` 控制原始消息保留预算，`user_instruction_tokens` 控制用户指令汇编预算。这些是该策略的取舍，应用可根据任务选择。通常选择一种压缩方案，避免两套在不同执行点分别换链。

`use_compact()` 的摘要提示通过 `compact_prompt` 定制，并提供 `on_compact` 观测与拦截点；`use_auto_compact()` 使用自己的压缩模板与注册面。替换时分别核对对应函数的参数和处理器所有者。

## 把提醒放进回合

`use_system_reminder()` 在回合开始时把内容加入本轮待挂树消息：

```python
from flowing.composables import use_system_reminder

use_system_reminder(
    self,
    contents=["Current ticket: {{ticket_id}}. Use verified policy evidence."],
    clean=True,
)
```

内容可以是字符串模板、Parsable 或 `(agent) -> str | None` 回调。回调返回空值时不贡献提醒。`clean=True` 在收尾清理对应提醒，`message_interval`、`time_interval` 控制注入间隔。默认两个间隔均为零，每回合都检查内容。

这个实现展示了怎样在 `before_turn` 组织待挂树消息，并按所有者和标签管理它们。内容来源、注入频率与清理规则可以由自己的 Composable 改写。提醒沿消息通道进入历史，与系统提示词块是不同的组织方式。持续的角色说明适合提示词，按回合形成的现场提醒可采用这一策略。

## 按条件继续工作

`use_prompt_until()` 在一个回合收尾后检查业务条件，条件未满足时把导向消息交给后续回合。以下片段放在 `setup()` 中，业务操作负责更新 `finished`：

```python
from flowing.composables import use_prompt_until

self.state.register("finished", False)
self.continuations = 0


def complete(agent, turn):
    return agent.state.finished


def next_instruction(agent):
    if agent.continuations >= 2:
        return None
    agent.continuations += 1
    return "Continue the pending work and report what remains."


use_prompt_until(self, complete, next_instruction)
```

`predicate(agent, turn)` 返回真值即停止导向，消息回调返回空值也停止。取消或打断的回合不进入续跑检查，错误或阻断结局仍可能参与判断。应用要让完成条件或导向预算能够结束循环。

`query()` 等待的是与输入关联的回合结果。自动排入的后续工作有自己的回合，应用的“整项工作完成”条件应由自己的状态或观察逻辑表达。

## 校验模型交付的 JSON

`use_validate_turn_result()` 可以消费 Agent 的 `output` 字段：

```text
description: "Return a structured support decision."
model_tag: default
output:
  reply: {type: string}
  needs_human: {type: boolean}
---
$system_prompt:
Return one JSON object with reply (string) and needs_human (boolean).
---
$script:
from flowing.composables import use_validate_turn_result


async def setup(self):
    use_validate_turn_result(self, on_fail="steer", max_retries=2)
```

schema 是字段名到属性 schema 的映射；也可以作为函数参数显式传入。终态文本先按 JSON 解析，再校验结构。它检查没有工具调用的主回合终态响应，不把每段流式文本或普通工具结果当作最终交付。

| `on_fail` | 行为 |
|---|---|
| `steer` | 写入校验诊断，保持本回合继续，让模型修正 |
| `warn` | 告警后放行 |
| `raise` | 抛出输出校验错误，进入回合错误处理 |

默认 `max_retries=None` 表示不限制修正次数；配置有限值时，修正预算耗尽会让回合报错，不能把最后一次非法文本当作成功结果。`template` 或 Agent 的 `validate_output_error` 可定义修正提示。

结构正确仍需要宿主判断业务含义。`needs_human` 是请求人工协助的结果字段，实际通知、交接和记录由应用执行。

## 校验入站消息

`use_validate_enqueued_message()` 在消息入队前检查 JSON：

```python
from flowing.composables import use_validate_enqueued_message
from flowing.message import MessageKind

use_validate_enqueued_message(
    self,
    schema={"request": {"type": "string"}},
    kinds=(MessageKind.USER,), source="api", on_fail="reject",
)
```

`kinds`、`source`、`match` 采用 AND 过滤；命中才校验，其他消息原样通过。schema 缺省读取 Agent 的 `input`。文本块按 JSON 解析，结构块直接校验其数据。

`reject` 抛出 `Intercepted` 拒绝入队，`warn` 告警后放行，`raise` 抛出输入校验错误。入队调用方要处理这条路径。输出修正、后台工具结果和系统导向也可能经过入队钩子，过滤条件应准确表达要检查的消息范围。

## Skills：按需加载指导材料

Runtime 安装 `SkillPlugin()`。Agent 选择材料、绑定加载工具，并在初始化中调用 `use_skill()`：

```text
description: "Handle support requests using maintained procedures."
model_tag: default
tools:
  - skill-load
skills:
  - ./skills/refund.md
---
$system_prompt:
Load the refund Skill when handling return or refund requests.
---
$script:
from flowing.plugins.skills import use_skill


async def setup(self):
    use_skill(self)
```

`skills/refund.md` 可以使用 YAML frontmatter 和 Markdown 正文：

```markdown
---
description: Guidance for checking return requests.
---
Check the purchase date and condition. Cite the policy evidence.
Request human assistance when the required facts are unavailable.
```

目录说明进入系统提示词，正文在加载时提供。实现中的材料注册、实例绑定、目录组织与加载工具，也可以作为设计其他按需内容扩展的参考。指导材料可以独立维护，角色定义保留材料选择、加载工具和采用它的指令。`use_skill()` 消费 `skills`，框架核心不根据这个普通字段自动启用 Skills。

## Peers：定向联系同一 Runtime 的角色

`PeersPlugin()` 注册 `query-peer`、`message-peer` 和 `steer-peer`。Agent 的最小装配包括精确实例 ID 目录、所需工具和 `use_peers()`：

```text
description: "Ask a reviewer for feedback."
model_tag: default
tools: [message-peer]
peers:
  reviewer: "Reviews a reply against supplied evidence."
---
$system_prompt:
Send the draft and relevant evidence to reviewer when review is needed.
---
$script:
from flowing.plugins.peers import use_peers


async def setup(self):
    use_peers(self)
```

`message-peer` 入队即返回消息 ID，不等答复；`steer-peer` 以导向优先级投递；`query-peer` 先返回 pending 收据，在后台等待目标回合并回传事件。目标按池记录可以现场恢复。

目录中的 ID 是运行实例，不是 Agent 类型名。调用时重新检查允许联系的对象。双方各自保留历史，需要共享的内容由消息明确传递。`use_peers()` 只组织目录，工具仍需绑定。

## Comm：程序端点之间的通信

`CommPlugin()` 提供进程内通信总线，`use_comm(self)` 为实例建立端点句柄，并声明 `on_signal`、`on_event`。Agent 和普通应用组件都可以持有端点。

在 `setup()` 中可以注册事件处理：

```python
from flowing.plugins.comm import use_comm

use_comm(self)


def mark_changed(agent, event):
    agent.document_changed = True
    return event


self.hooks.on_event["document.updated"](mark_changed)
self.comm_handler.subscribe("document.updated")
```

`comm_handler.send()` 定向发信号，`request()` 等待回复，`reply()` 回应请求，`publish()` 发布主题事件。`send`、`publish`、订阅和回复是同步操作，等待请求结果的 `request()` 是异步操作。

上面的处理器只更新属性。如果事件需要驱动模型工作，处理器可以明确调用消息入口。通信事件本身与 Agent 消息队列分开。实例销毁时，扩展清理端点、订阅和挂起请求。

## Cron：为实例安排定时消息

`use_cron()` 建立实例的定时能力。程序化 API 可以直接使用；需要模型管理任务时，安装 `CronPlugin()` 并绑定 `schedule-cron`、`manage-cron`。

避免在恢复时重复登记同一个任务，可以检查保存的任务表：

```python
from flowing.plugins.cron import use_cron, jobs, schedule

use_cron(self)
if not any(job.id == "refresh" for job in jobs(self)):
    schedule(
        self, "*/15 * * * *", "Check for pending document work.",
        job_id="refresh", source="refresh", recurring=True,
    )
```

表达式采用系统本地时间、五字段的分钟精度。任务到点投递消息，模型处理按正常队列与回合语义进行。任务记录在 Agent 状态中，恢复时重建定时器并处理到期记录，销毁时取消运行中的定时器。`unschedule()` 取消任务，`jobs()` 返回快照。

`use_cron()` 在一个实例上调用一次；恢复出的新实例重新启用。定时投递、Agent 处理与外部业务操作分别有自己的完成时点，业务重复执行的处理由应用决定。

## Workflow：用 Python 表达编排过程

Workflow 是实现 `run()` 的编排对象，能创建 Agent、调用工具并参与 Provide/Inject。它没有 Agent 的模型工作循环。以下是项目中的 `workflows/review.py`：

```python
from flowing.plugins.workflow import Workflow


class ReviewWorkflow(Workflow):
    async def run(self, prompt: str | None = None, **kwargs) -> dict:
        reviewer = await self.create_agent("@/reviewer.fya")
        result = await reviewer.query(prompt or "Review the supplied draft.")
        return {"status": result.status, "text": result.final_text}
```

安装 `WorkflowPlugin()` 后，宿主可以创建根 Workflow：

```python
workflow = runtime.get_plugin("workflow").launch("@/workflows/review.py")
try:
    result = await workflow.run(prompt="Review this draft and evidence.")
finally:
    await workflow.destroy()
```

需要模型发起时，Agent 绑定 `run-workflow` 工具。也可以直接在 Python 中使用 Workflow 类表达应用流程。它的价值在于承载一段明确的编排与生命周期，而采用哪些循环、判断和重试仍由 `run()` 决定。

## Clipboard：搬运文件内容区段

`ClipboardPlugin()` 注册 `clipboard-cut`、`clipboard-copy`、`clipboard-paste`；`use_clipboard()` 建立实例缓冲状态和容量阈值：

```python
from flowing.plugins.clipboard import use_clipboard

use_clipboard(self, max_lines=500, max_chars=10000)
self.add_tool("clipboard-copy")
self.add_tool("clipboard-paste")
```

工具按文件区段复制、剪切或粘贴。小区段可以放入缓冲，大区段通过文件承载，减少模型在上下文中复述内容。缓冲属于该 Agent 的持久状态，恢复后可继续使用。是否提供剪切能力由角色显式选择。

## 组合顺序与自己的扩展

多个处理器按注册顺序运行，前一个的改写成为后一个的输入。按名称筛选的处理器要匹配当前绑定的实际调用名；修改工具别名时也要核对筛选条件。

内置 Composables 不提供统一的重复调用去重保证。替换一项行为时，应根据它的注册面清单移除所有相关处理器，再装配替代实现；例如重试同时使用回合开始和 Provider 错误两个钩子点。`remove_by_owner()` 在各自的钩子列表上按所有者管理处理器。

一项应用行为可以先写成普通函数：

```python
def use_tool_audit(agent, record):
    async def audit(current, call):
        await record(current.node_id, call.name)
        return call

    agent.hooks.before_tool_call(audit, by="tool-audit")
```

这里的 `record` 是应用提供的异步记录函数。函数参数显式传入依赖，闭包保存临时引用，处理器通过实例接入点参与执行。行为需要共享工具、资源或配置命名空间时，可以再组织成 Plugin，在 Runtime 安装阶段登记，在实例初始化中选择。

重试、校验、通讯和状态恢复可以分别使用。完整应用根据自身需要组合它们，并为处理器顺序、状态归属和停止条件给出一致的解释。需要新的行为时，可以从这些实现使用的机制出发重组，而不必把所有需求都塞进已有参数或改动框架核心。
