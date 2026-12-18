# 02. Agent 的执行、上下文、状态与钩子

Agent 是运行中的 Python 对象。它一边通过消息队列接受工作，一边在方法和钩子中执行应用逻辑。理解消息、状态与执行时点的关系，可以决定哪些变化只由程序处理，哪些信息需要交给模型。

## 消息入口与回合

实例创建或恢复完成后，工作循环等待队列中的消息。一次出队批次启动一个逻辑 Turn：处理输入、组装上下文、调用模型、按需执行工具，再继续调用模型，直到回合完成或终止。

宿主根据是否需要结果、信息应何时被消费选择入口：

| 入口 | 调用返回 | 消费方式 |
|---|---|---|
| `await agent.query(content)` | 本次消费对应的 `TurnResult` | 入队并等待相关回合收尾；不要求 Agent 立即空闲 |
| `await agent.message(content)` | 消息 ID | 入队即返回，调用方可以继续其他工作 |
| `await agent.steer(content)` | 消息 ID | 以 STEER 优先级入队；活跃回合在后续模型调用前吸收，不中断正在发出的请求 |

这三个入口连接到 Agent 的消息队列。应用根据是否等待结果、是否补充当前任务来选择，模型请求发生在对应的消息消费和执行过程中。

同一个 Agent 的回合串行执行。在其当前回合的工具或钩子中等待这个 Agent 自己的 `query()`，会形成“当前回合等下一回合、下一回合等当前回合”的死锁。给当前任务补充信息可用 `steer()`。等待另一个 Agent 时，也要确保等待关系不成环。

## 消息队列怎样调度工作

每个 Agent 有自己的消息队列。`query()`、`message()`、`steer()` 把输入包装为消息并入队，工作循环按顺序取得要处理的消息。Agent 正忙时仍可接收新消息；普通输入等待后续回合，其他 Agent 的队列和执行不受这个实例的排队影响。

队列解决“待处理的信息何时被消费”。排序依据是优先级，同一优先级按入队顺序消费：

| 优先级 | 常见含义 | 活跃回合中的行为 |
|---|---|---|
| `INTERRUPT` | 带打断意图的新信息 | 在执行检查点吸收，结束当前回合，信息保留在后续上下文中 |
| `STEER` | 补充当前任务的导向 | 在后续模型调用前吸收，不因这条消息而结束当前回合 |
| `HIGH` | 较紧急的普通工作 | 等待后续消费，优先于普通优先级消息 |
| `NORMAL` | 普通输入 | 按普通调度消费 |
| `LOW` | 较低优先级工作 | 在更高优先级消息之后消费 |

这些优先级决定消息调度，不会强制抢占一段正在执行的 Python 代码。导向和打断在循环的相应检查点处理，不能把消息入队理解为已经改写或终止了正在进行的模型请求。

例如，在三条消息都尚未出队时，依次加入普通消息 A、高优先级消息 B、普通消息 C，消费顺序为 B、A、C。时间戳不参与同优先级的排队排序；连续到达的高优先级工作也可能使低优先级工作继续等待。

### 消费批次与逻辑回合

默认消费会先取队首连续的 `INTERRUPT`、`STEER` 消息，再取其后的第一条非紧急消息；队首本来是普通消息时，通常一次取这一条。一个批次共同进入一个逻辑 Turn，所以消息与回合不是一一对应关系。批次中的 `query()` 等待者随这个回合收尾取得同一个结果。

回合执行期间还有导向吸收路径：已经入队的 STEER 消息可在下一次模型调用前追加到当前历史，使后续请求读到它；普通排队输入则继续等待下一次回合消费。一次回合也可以包含多次模型调用和工具调用。

### 从入队到处理

入队前，`on_enqueue` 可以检查、改写或拒绝消息。出队时，`on_dequeue` 可以检查这次消费；回合开始的 `before_turn` 还可以调整本批 `pending_messages`。通过这些处理后，消息才接到历史中，并参与后续上下文。

`message()` 返回消息 ID 表示已经接纳入队，`query()` 还会等待对应处理的结果。尚未出队的消息可以通过 `cancel_queued(message_id)` 撤回，或用 `set_queued_priority()` 调整优先级；已经执行的业务操作由它自己的结果和状态说明。

队列是运行期结构。尚未挂入历史的排队消息不能当作已经保存的会话记录；正常关闭时排空持久化写入，也不意味着把所有排队工作都执行完。需要可靠任务接纳和重投递的应用，可以用自己的业务任务记录配合消息入口。

## 消息、工具与产出

用户输入、模型响应、工具结果、外部事件和其他 Agent 的来信统一表示为 `Message`。`kind` 标识信息来源，Provider 把它映射成对应 API 的 role；`priority` 独立控制排队顺序。同一种来源的消息也可以采用不同优先级。消息正文可以混合文本、工具调用、结构数据和媒体块。

常规流程中，不同来源通过两种路径进入历史：

| 信息来源 | 进入方式 |
|---|---|
| 用户输入、Peer 来信、外部事件、子 Agent 回执 | 入队，按消费或导向吸收规则处理后挂入历史 |
| 需要保留为历史的系统信息 | 可通过消息入口入队，也可由 `before_turn` 加入当前批次；系统提示词块则直接参与上下文组装 |
| 模型响应 | 在当前回合中形成 PROVIDER 消息，直接挂入历史，不重新排队 |
| 普通工具返回值或后台接纳收据 | 在当前调用链中形成 TOOL 消息，直接接在工具调用之后 |
| 后台工具的后续分段或完成通知 | 以 EVENT 消息入队，按消息优先级与回合时机处理 |

一次普通搜索可以形成这样的过程：

```text
输入入队 → 出队并开始回合 → USER 消息接入历史
    → 组装 Context → 模型产生工具调用 → PROVIDER 消息接入历史
    → 执行工具 → TOOL 消息接入历史
    → 再次组装 Context → 模型形成最终回复 → PROVIDER 消息接入历史
    → 回合收尾，query() 得到 TurnResult
```

这个过程中队列接收待处理输入，消息树累计已经形成的历史，模型请求每次读取当前路径。流式增量先累积到模型响应消息中，不会把每一个文本片段都变成单独的树节点。

模型产生工具调用后，Agent 找到当前绑定，合成实参，运行调用前钩子，再调用工具。工具可以返回普通值，框架把它包装成 `ToolResult`：

| 工具状态 | 含义 |
|---|---|
| `completed` | 已产生正常结果，内容在 `output` 中 |
| `error` | 校验或工具执行失败，诊断作为结果供模型消费 |
| `blocked` | 调用或产出被有意拦截，模型收到阻断原因 |
| `pending` | 后台工作已被接纳，后续产出通过事件交付 |
| `cancelled` | 工具执行以取消结局结束 |

工具中的普通执行异常通常进入工具结果通道；Provider 请求失败则进入 `on_provider_error`。两者需要分别处置。请求重试 Composable 不会自动替模型重试一个失败的业务工具。

后台工具的收据、分段和终值有不同的交付时机。`on_tool_yields` 面向逐份产物，`after_tool_call` 面向一次调用的返回。按“搜索完成次数”计数时，应根据工具的实际形态选择真正完成的产出，避免把接纳收据当成完成。

## 宿主取得什么结果

`query()` 返回 `TurnResult`，它描述这一逻辑回合的执行结局：

```python
result = await agent.query("Draft a reply for this ticket.")
if result.status == "completed":
    print(result.final_text)
else:
    print(f"Turn ended with {result.status}")
```

`status` 为 `completed`、`blocked`、`cancelled` 或 `error`；`final_text` 是回合最后一条模型响应的文本，`token_usage` 是回合内上报用量的聚合，`turn` 提供执行期信息。取消等待者不等于取消已经入队或正在执行的任务。

Agent 的 `last_result` 表示最近一次回合产出：使用 `finish` 工具时可以是其结构化交付值，普通自然结束时通常是文本。`TurnResult` 的状态与产出内容要一起判断。

`TurnContext.finish` 请求结束回合，`finish_output` 可以携带 finish 工具的交付值。结束控制与结果载荷是两个概念。要求模型返回 JSON 时，还需要配置相应的输出校验；一个名为 `output` 的字段本身不会检查响应。

## 上下文是在调用前形成的视图

每次模型调用前，Agent 组装一个 `Context`：

```text
Context
├── system_prompt：求值后的分层提示词
├── tools：当前可见绑定生成的工具声明
└── messages：当前历史路径上的消息
```

提示词中的 `{{style}}`、工具参数中的指定值和其他 Parsable 表达式在各自消费点求值。应用更新属性后，后续读取它的 Python 逻辑可以立即使用新值；模型只有在后续上下文包含相关信息时才会知道它。已经发出的请求不会被属性赋值改写。

需要模型继续处理的信息可以通过消息提供；只影响输出转发等程序行为的标记，可以由方法和钩子直接读写。信息进入模型上下文的路径应当明确。

### 提示词分层

`system_prompt` 是定义中的基础提示词。扩展或应用还可以注册额外的提示词块：

```python
from flowing import Parsable


async def setup(self):
    self.review_mode = "brief"
    self.prompt_blocks.append(
        "review-mode",
        Parsable("Current review mode: {{review_mode}}."),
        cache="dynamic", by="review-mode", tags=["review-mode"],
    )
```

块按注册顺序参与组装，可通过标签或所有者管理。基础提示词由框架建立的引用块连接到 `self.system_prompt`；管理附加内容时应保留需要继续使用的基础块。`cache` 是交给适配器的意图标记，不让本地跳过求值。

`before_provider_gen` 收到组装后的 Context，可以改写本次请求。直接改动其中的消息列表不改变持久历史，下一次组装会重新生成列表；需要保留的消息应通过正常消息路径或消息树操作写入。

## 消息树怎样组织历史

消息树回答“保留了哪些历史，以及当前沿哪一条路径继续”。每条消息是一个节点：`id` 是消息身份，`parent_id` 指向它的亲代消息，`parent_id=None` 表示一个根。普通连续执行通常形成线性路径，需要保留不同方向时可以形成分支。

节点是消息，而不是整个逻辑 Turn。一次带搜索的回合可以包含 USER、携带工具调用的 PROVIDER、TOOL、最终 PROVIDER 等多个节点；`TurnContext` 只承载这次执行的临时信息，不作为树节点保存。

`current_head_id` 指向当前继续工作的位置。上下文从 head 沿亲代链回溯到根，再按根到 head 排列。模型看到的是这条选中路径，而不是把所有分支混在一起。

例如，已有一次搜索和回答，应用从工具结果处选择另一种回答方向：

```text
m1  USER：原始问题
└── m2  PROVIDER：搜索工具调用
    └── m3  TOOL：搜索结果
        ├── m4  PROVIDER：第一次回答
        └── m5  USER：补充另一种呈现要求
            └── m6  PROVIDER：另一份回答  ← current_head_id
```

图中的 `m1` 等是示意 ID。head 在 `m6` 时，消息路径是 `m1 → m2 → m3 → m5 → m6`，`m4` 保留在另一条分支中。这使应用能够保留旧结果，再从选定的历史位置继续。

同一个 Agent 的历史允许有多个根，形成森林。摘要可以作为新根开始新的上下文路径，旧根及其分支仍保留。每次请求仍选择一条根到 head 的路径。

这里的亲代节点是另一条消息。Agent 之间的归属关系连接运行对象，用于生命周期和依赖查找；两种结构有各自的身份与用途。

### 切换位置与修改历史

`await agent.fork(message_id)` 把 head 切到这个实例已有的消息，不创建新消息。接下来产生的消息沿所选位置继续，所选位置也决定后续上下文路径。修改历史通过 `agent.chain` 的操作完成：

| 操作 | 效果 |
|---|---|
| `insert` | 插入消息，并调整原有直接子节点的连接 |
| `branch` | 在指定亲代节点下增加平行分支，`None` 可开启新根 |
| `remove` | 删除单个节点，直接子节点重挂到它的亲代节点 |
| `update` | 修改节点内容 |
| `reparent` | 改变节点的亲代节点，后代随其移动 |

消息树操作维护持久记录；直接修改历史对象的字段不能替代这些操作。底层树操作也不替调用方决定新的 head。使用 `Agent.remove()`、`pop()` 等便捷方法时，按其各自契约维护当前位置。

历史消息还可以携带 `turn_end`（回合结束标记）、`partial`（被中断的流式内容）和 `synthetic`（恢复合成的占位结果）等信息。这些字段说明节点的执行背景，消息身份与亲代链仍由 `id`、`parent_id` 表达。

消息节点 ID 与工具调用 ID 分别使用：PROVIDER 消息的 `ToolCallBlock.id` 标识一次工具调用，对应 TOOL 消息的 `tool_call_id` 指向它；TOOL 消息仍有自己的消息 `id` 和 `parent_id`。一条模型响应可以携带多个调用，每个调用都需要对应结果。

同一分支上的工具调用与工具结果必须成对。编辑历史时要同时考虑两侧，避免留下模型请求无法解释的孤立调用。恢复会为缺失结果的既有调用生成合成占位结果；进行中的逻辑 Turn 不会续跑。

## Agent 自己保存哪些状态

`setup()` 在首次创建实例时执行，在每次恢复出的新实例上也执行；它的作用是搭建当前 Python 对象，包括普通属性、依赖引用、钩子和 Composable。通过 `get_agent()` 取得一个仍存活的对象时，不会再次执行它。

因此，放在 `setup()` 中的代码不能假定“这个 Agent 身份以前没有运行过”。业务上只应完成一次的初始化，需要用持久值或显式判断表达。

下面三个位置承担不同职责：

| 位置 | 用途 | 恢复方式 |
|---|---|---|
| 创建参数 | 确定实例的初始上下文，例如 `ticket_id` | 保存到身份记录，恢复时传入初始化 |
| 普通属性或闭包 | 预览标记、临时缓存、运行期处理器状态 | 由初始化或应用重新建立 |
| `agent.state` | 需要延续的 Agent 工作进度 | 重放持久化状态 |

持久计数的常见写法是：

```python
async def setup(self, ticket_id: str):
    self.ticket_id = ticket_id
    self.live_preview = True
    self.state.register("search_count", 0)
```

`register()` 在键不存在时写入默认值，已有持久值时保留并返回它。恢复流程先装载已持久化的状态，随后 `setup()` 再次调用 `register()` 时使用已有值。这样同一份初始化代码可以在新建和恢复中重复执行。把 `self.state.search_count = 0` 写在 `setup()` 中，则会明确地把恢复值重新设成零。

另一种需求是一组业务准备只执行一次。应用可以提供自己的方法，显式检查标记：

```python
# Agent 定义中的应用方法，按业务需要由宿主调用。
def prepare_documents(self, document_ids: list[str]):
    if self.state.get("documents_prepared", False):
        return
    self.state.pending_documents = list(document_ids)
    self.state.completed_documents = []
    self.state.documents_prepared = True
```

这里的 `prepare_documents()` 是应用定义的方法。标记保存到可恢复的状态中，恢复后的重复调用会跳过已完成的准备；应用也可以使用自己的持久化记录来判断。普通属性和闭包随对象重建，不能据此判断某个业务身份以前是否已经完成初始化。每回合需要重置的临时数据则可以在 `before_turn` 等对应执行点处理。

属性式和字典式赋值都通过状态视图提交写入，值需要可 JSON 序列化。也可以直接赋值创建状态键，`register()` 的作用是表达“只在没有值时初始化”。原地修改嵌套对象后，应把新值重新赋给状态键以触发写入：

```python
items = list(agent.state.get("checked_documents", []))
items.append("document-7")
agent.state.checked_documents = items
```

状态写入采用 write-behind，调用返回表示修改已提交，不代表磁盘写入已完成。正常关闭会排空待写记录。业务文档、订单和数据库事务由对应应用服务管理，Agent 状态适合保存它对这些对象的工作进度。

## 应用定义的方法与属性观察

Agent 定义可以提供自己的实例方法。例如，下面是一个角色在 `$script` 中编写的展示设置方法：

```python
def set_style(self, style: str):
    self.style = style
```

`set_style()` 是这个角色的应用方法，不是 Flowing 内置接口。宿主取得该角色实例后，可以像调用普通 Python 对象一样执行 `agent.set_style("concise")`。方法给当前实例的普通属性 `style` 赋值；后续读取这个属性的程序代码会得到新值。

如果该角色的提示词使用 `{{style}}`，后续上下文组装也会读到新值。方法调用本身不启动模型请求，也不改写已经发出的请求。应用通过它明确连接自身操作和 Agent 的后续行为。

`watch()` 是 Flowing 提供的普通实例属性赋值观察通道，不是阻断执行的钩子。持久状态通过状态视图写入，不触发普通属性 watcher。

## 在执行时点接入应用逻辑

钩子属于实例。普通处理函数接收 `(agent, value)`，返回传给后续处理器的值。下面假设应用已把一个服务对象注册为 `activity`，该对象提供异步业务方法 `record_search(agent_id, count)`；这个方法由应用定义，用于记录进度。在 `setup()` 中取得这个依赖、登记计数并注册处理器：

```python
async def setup(self):
    self.state.register("completed_searches", 0)
    activity = self.get_resource("activity")

    async def record_search(agent, result):
        if result.status == "completed":
            agent.state.completed_searches += 1
            await activity.record_search(
                agent.node_id, agent.state.completed_searches,
            )
        return result

    self.hooks.after_tool_call["search-knowledge"](
        record_search, by="activity",
    )
```

稳定的服务引用在对象装配时取得，由处理器闭包持有；每次恢复重新运行 `setup()` 时，也重新取得当前 Runtime 的服务。依赖不存在会在装配时暴露。这个处理器在执行事件发生时更新 Agent 状态和应用服务，无需让模型另选一次“更新进度”的动作。宿主代码和 Agent 的 `setup()` 都可以注册处理器。

不同注册形式的签名需要对应：在 `setup()` 中定义的闭包使用 `(agent, value)`；把绑定方法直接注册进去时，方法还隐含自己的 `self`；`@on` 声明的实例方法按装饰器契约使用 `(self, value)`。一个 `.fya` 内的声明例子是：

```python
from flowing import on
from flowing.errors import Intercepted


@on("before_tool_call")
def check_budget(self, call):
    if call.name == "search-knowledge" and self.state.search_count >= 3:
        raise Intercepted("Search budget exhausted. Use the evidence already collected.")
    return call
```

应用的检查放在执行前，结果反映放在执行后。调用前阻断意味着操作未执行；结果产生后再阻断，已经发生的外部操作不会因此撤销。普通错误与有意阻断应分别理解。

### 常用接入点

| 时点 | value 与常见作用 |
|---|---|
| `before_turn` | `TurnContext`；调整本轮待挂树消息 `pending_messages` |
| `on_enqueue` | `Message`；校验或拒绝入站消息 |
| `before_provider_gen` | `Context`；调整本次模型请求 |
| `on_provider_delta` | `ProviderDelta`；观察并转发文本等增量 |
| `after_provider_gen` | `ProviderResponse`；检查模型产出、调整继续条件 |
| `before_tool_call` | `ToolCall`；校验、改写、拦截或等待审批 |
| `on_tool_yields` | `ToolResult`；处理具体的工具产物 |
| `after_tool_call` | `ToolResult`；处理一次工具调用的返回 |
| `after_turn` | `TurnContext`；执行各结局共有的收尾观察 |

携带 value 的普通钩子处理器应返回它或替换后的值；意外返回 `None` 会报错。不同钩子点的异常处置由该执行点契约决定，例如收尾观察异常不会使 `query()` 的等待者永远挂起。

## 运行控制与错误处理

`pause()` 与 `resume()` 控制工作循环的协作式检查点。`abort_turn()` 针对当前回合，`cancel()` 向当前执行发出取消请求；执行体需要在检查点响应。应用应根据返回状态和已发生的业务动作处理收尾，而不是把取消当作外部操作的自动回滚。

Provider 异常经过 `on_provider_error`。处理器可以记录问题、调整模型、终止任务，或者设置 `can_continue=True` 允许本回合再次请求。默认没有重试决策。重试、压缩和结果修正的现成实现由内置 Composables 提供，应用选择是否装配。

`estimate_context_tokens()` 提供当前上下文的观测值，`usage_ratio` 依赖模型的 `context_window`。阈值、保留内容和继续条件属于应用所选策略。状态观察、历史结构和执行接入点组合起来，才能让这些策略准确作用于当前实例。
