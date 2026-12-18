# 06. 编写完整的 Agent 应用

Flowing 适合把有自身逻辑和持续工作状态的 Agent 接到 Python 应用中。应用持有 Runtime，围绕工单、文档、会话或工作任务建立实例；模型完成需要推理的部分，方法、工具、钩子和宿主代码共同落实其余程序行为。

以一个工单助理为例：角色检索知识库并生成回复草稿；代码检查搜索预算；每次成功检索更新应用进度；宿主可以关闭预览而保留执行；工单再次打开时继续使用已保存的工作状态。

(support-project)=
## 一个可以直接运行的项目

配套目录为 `docs/zh_CN/flowing-ref/examples/support/`：

```text
support/
├── main.py           # 共享服务、搜索工具和两个工单实例
├── support.fya       # 参数化的工单助理定义
├── model-tags.yaml   # default → reference-model
├── host.py           # Python 宿主调用
└── reviewer.fya      # 可按需创建的评审角色
```

Provider 与 Model 使用用户级共享配置。按第一篇建立 `reference-provider` 和 `reference-model`，设置相应凭证环境变量。`model-tags.yaml` 的内容为：

```yaml
tags:
  default: reference-model
```

项目入口明确选用这个标签文件，Provider 和 Model 继续来自共享配置，因此项目没有另一套被忽略的同名配置文件。

## 先确定各部分的职责

| 部分 | 工程中的职责 |
|---|---|
| `support.fya` | 工单身份、角色指令、搜索绑定、输出结构、预览方法和预算规则 |
| `SearchKnowledge` | 根据查询与工单 ID 调用知识库 |
| `KnowledgeBase` | 提供政策材料，示例使用本地数据 |
| `Activity` | 应用的搜索事件和预览输出记录 |
| Runtime 入口 | 建立共享对象、注册工具、提供依赖、挂载工单实例 |
| 宿主代码 | 选择工单、调整预览、发起工作、消费结果和关闭运行环境 |

角色的局部规则与能力选择放在定义中。知识库检索和应用事件保持独立的服务职责；如果有多个角色共用相同预算行为，可以把相应方法或处理器提炼为共享 Composable，并在各自定义中显式启用。

## 定义工单助理

完整 `support.fya`：

```text
description: "Draft a support reply for one ticket using verified evidence."
model_tag: default
tools:
  - search-knowledge:
      args:
        ticket_id: "{{ self.inject('ticket_id') }}"
output:
  reply: {type: string}
  needs_human: {type: boolean}
  reason: {type: string}
---
$system_prompt:
You handle ticket {{ticket_id}}. Reply in {{ self.inject('locale') }}.
Search the knowledge base when policy evidence is needed.
Use only verified facts. If a search is blocked, use collected evidence
or explain the gap and request human assistance.
Return one JSON object with reply (string), needs_human (boolean),
and reason (string). Do not claim a handoff or delivery has happened.
---
$script:
from flowing.composables import use_retry, use_validate_turn_result
from flowing.errors import Intercepted


def set_live_preview(self, enabled: bool):
    self.live_preview = enabled


def can_search(self) -> bool:
    return self.state.search_count < self.state.search_limit


async def setup(self, ticket_id: str):
    self.ticket_id = ticket_id
    self.live_preview = True
    self.provide("ticket_id", ticket_id)
    activity = self.get_resource("activity")
    self.state.register("search_limit", 3)
    self.state.register("search_count", 0)
    self.state.register("completed_searches", 0)
    use_retry(self, max_retries=2, base_delay=0.1)
    use_validate_turn_result(self, on_fail="steer", max_retries=2)

    def limit_search(agent, call):
        if not agent.can_search():
            raise Intercepted("Search budget exhausted. Use collected evidence or request human help.")
        agent.state.search_count += 1
        return call

    async def reflect_search(agent, result):
        if result.status == "completed":
            agent.state.completed_searches += 1
            await activity.record_search(
                agent.node_id, agent.state.completed_searches,
            )
        return result

    async def publish_preview(agent, delta):
        if agent.live_preview and delta.by == "_turn" and delta.kind == "text":
            await activity.publish_preview(agent.node_id, delta.text)
        return delta

    self.hooks.before_tool_call["search-knowledge"](limit_search, by="support-budget")
    self.hooks.after_tool_call["search-knowledge"](reflect_search, by="support-activity")
    self.hooks.on_provider_delta(publish_preview, by="support-preview")
```

这里有几条明确的数据与执行关系。

`ticket_id` 是创建参数，既作为普通属性供提示词使用，也通过当前节点的 Provide/Inject 提供给搜索绑定。模型只填写 `query`，不能选择另一个工单 ID。相同工具实现因此可以服务于不同实例。

`output` 描述宿主期望的 JSON 字段，`use_validate_turn_result()` 装配校验与有限次数修正。提示词也说明相同的产出要求，结构声明、模型指令和程序检查相互对应。

`search_count` 记录被放行的搜索尝试，`completed_searches` 记录成功返回的搜索。前者在执行前递增，即使随后失败也消耗预算；超额调用被拦截，不消耗新的尝试。后者只在正常完成的结果上递增，用于应用进度。两个计数表达不同业务含义。

这个搜索工具是普通异步函数，一次调用产生一个最终结果，所以成功反映放在 `after_tool_call`。换成后台或分段工具时，需要根据实际产出时机选择 `on_tool_yields` 等接入点。

稳定的 `Activity` 服务在 `setup()` 中取得，由搜索和预览处理器共同持有；每次恢复都重新装配这份引用。`set_live_preview()` 是供宿主直接调用的方法。处理输出的钩子读取 `live_preview` 决定是否转发文本；关闭预览不改变模型任务，也不额外发起一次模型调用。

## 装配共享能力与两个独立实例

完整 `main.py`：

```python
"""装配本地知识库、应用事件服务与两个工单 Agent。"""

from flowing import Agent, Runtime, ScriptTool


class KnowledgeBase:
    """演示用本地知识库；实际应用可替换为检索服务。"""

    def search(self, ticket_id: str, query: str) -> dict:
        return {
            "ticket_id": ticket_id,
            "query": query,
            "sources": [{
                "title": "Return policy",
                "text": "Unopened items may be returned within 30 days with proof of purchase.",
            }],
        }


class Activity:
    """由应用持有的事件记录；它不属于 Agent 的持久状态。"""

    def __init__(self):
        self.searches: list[dict] = []
        self.previews: list[dict] = []

    async def record_search(self, agent_id: str, count: int):
        self.searches.append({"agent_id": agent_id, "count": count})

    async def publish_preview(self, agent_id: str, text: str):
        self.previews.append({"agent_id": agent_id, "text": text})


class SearchKnowledge(ScriptTool):
    name = "search-knowledge"
    description = "Search the knowledge base for the current ticket."

    async def execute(self, *, query: str, ticket_id: str, caller: Agent) -> dict:
        knowledge = caller.get_resource("knowledge")
        return knowledge.search(ticket_id, query)


async def main() -> Runtime:
    runtime = Runtime(persist_dir="@/.flowing")
    runtime.set_model_tags("@/model-tags.yaml")
    runtime.register_resource("knowledge", KnowledgeBase())
    runtime.register_resource("activity", Activity())
    runtime.provide("locale", "en")
    runtime.register_tool(SearchKnowledge())
    for ticket_id in ("42", "43"):
        await runtime.mount(
            "@/support.fya", agent_id=f"ticket-{ticket_id}", ticket_id=ticket_id,
        )
    return runtime
```

`KnowledgeBase`、`Activity` 和工具在实例初始化前注册。`Activity` 是应用对象，Agent 通过 Resource 取得它；其内存列表只用于展示事件，可以替换为业务日志、数据库或界面通知服务。

`SearchKnowledge.execute()` 只实现搜索操作。工单上下文通过指定参数进入，`caller` 由框架注入并用于取得资源。搜索预算属于当前角色，放在 Agent 的执行规则中。框架根据参数标注生成工具声明和执行校验，返回的字典形成普通工具结果。

两个工单从同一份定义挂载，实例 ID 分别为 `ticket-42`、`ticket-43`。它们共享知识库和事件服务，各自持有独立计数、历史、预览标记和钩子。共享服务负责自己需要的并发与业务一致性。

Python 导入仍按 Python 的模块与包规则进行。`@/` 解决 Flowing 的项目路径，不会替普通导入修改 `sys.path`。这个示例把服务和工具放在入口中；较大的项目可以将业务代码组织为正常可导入的 Python 包。

## 宿主驱动一次工作

完整 `host.py`：

```python
"""从普通 Python 程序驱动工单助理。"""

import asyncio
import json
from pathlib import Path

from flowing import launch


async def run():
    runtime = await launch(str(Path(__file__).resolve().parent))
    try:
        agent = await runtime.get_agent("ticket-42", strict=True)
        agent.set_live_preview(False)
        result = await agent.query("Can an unopened item bought 12 days ago be returned?")
        if result.status != "completed":
            raise RuntimeError(f"Ticket processing ended with {result.status}")
        draft = json.loads(result.final_text)
        print(json.dumps(draft, ensure_ascii=False, indent=2))
        print(f"Search attempts: {agent.state.search_count}")
        print(f"Completed searches: {agent.state.completed_searches}")
        print(f"Application events: {runtime.get_resource('activity').searches}")
    finally:
        await runtime.shutdown()


if __name__ == "__main__":
    asyncio.run(run())
```

在仓库环境中运行：

```console
uv run python docs/zh_CN/flowing-ref/examples/support/host.py
```

搜索次数和回复文本由实际模型行为决定。可以检查的关系是：一旦模型调用搜索，调用前预算检查就运行；搜索成功会写入应用事件；返回成功的最终文本要通过配置的 JSON 结构校验；关闭预览的实例不向预览服务转发后续文本。

宿主先判断 `result.status`，再解析与使用最终文本。`needs_human` 表示角色请求人工介入，应用决定是否创建工单流转记录、发送通知或等待审核。回复草稿的生成与实际发送也是分别执行的业务步骤。

结束时 `shutdown()` 排空 Agent 的消息与状态写入。应用若提供需要显式关闭的外部服务，应在自己的生命周期中关闭这些服务。

## 应用与 Agent 的两个方向

应用影响 Agent 的例子：

```python
agent.set_live_preview(False)
runtime.provide("locale", "en")
await agent.steer("The customer supplied the missing purchase date. Check the updated facts.")
```

第一行只影响后续输出转发。第二行更新依赖，定义中的提示词表达式会在后续组装时读取它。第三行把需要模型处理的新信息作为导向消息提供。这三个操作根据实际需要分别使用，不要求每次应用变化都通知模型。

Agent 影响应用则发生在成功检索处理器中：它更新自己的工作状态，再调用 `Activity.record_search()`。应用可以根据事件更新进度或使某个缓存过期。外部业务更新与 Agent 状态写入不构成跨系统事务，需要可靠重放的业务操作应由应用明确识别和协调。

## 恢复与持续工作

正常退出后再次启动，`mount()` 根据固定工单 ID 挂载已有记录；只有没有对应记录时才新建。需要恢复运行对象时再次执行 `setup()`。搜索预算和已完成次数先从状态恢复，重复的 `register()` 保留它们；预览标记通过普通赋值重新取初始化值，事件服务也重新构造。业务需要长期保存的应用事件应由应用自己的存储负责。

`state.register("search_limit", 3)` 保留已有持久值。给新的工单调整默认预算与修改已有工单的预算，是不同的业务操作。应用可以提供明确的方法修改某个工单的持久值，并决定是否重置已消费次数。

当窗口关闭但后台任务仍需继续时，可以保留 Runtime 和 Agent，只改变界面订阅。需要释放实例时可以销毁，再按 ID 恢复。实例生命周期与界面生命周期不必相同，稳定身份把需要延续的工作关联起来。

## 用普通 Python 组织协作

确定的步骤可以直接写成函数和条件分支。两个工单互不依赖时，可以同时发起请求：

```python
import asyncio

first = await runtime.get_agent("ticket-42", strict=True)
second = await runtime.get_agent("ticket-43", strict=True)
results = await asyncio.gather(
    first.query("Draft a reply using the supplied return facts."),
    second.query("Identify the missing information in this ticket."),
)
```

一个 Agent 的回合串行，两个实例的工作循环可以并发。应用在等待多个结果时，应分别处理各自状态。

如果回复需要评审，项目已提供 `reviewer.fya`：

```text
description: "Review whether a support draft is grounded in supplied evidence."
model_tag: default
output:
  approved: {type: boolean}
  notes: {type: string}
---
$system_prompt:
Review the supplied reply and evidence. Do not invent business policy.
Return a JSON object with approved (boolean) and notes (string).
---
$script:
from flowing.composables import use_validate_turn_result


async def setup(self):
    use_validate_turn_result(self, max_retries=2)
```

宿主可以挂载这个角色，按业务条件提交带证据的评审任务：

```python
import json

await runtime.mount("@/reviewer.fya", agent_id="reviewer")
reviewer = await runtime.get_agent("reviewer", strict=True)
review = await reviewer.query(json.dumps({
    "reply": "Unopened items may be returned within 30 days with proof of purchase.",
    "evidence": ["Return policy: unopened, 30 days, proof of purchase."],
}))
if review.status == "completed":
    decision = json.loads(review.final_text)
```

应用选择何时评审、提供哪些事实，以及怎样处理不同结局。复杂的固定流程可以组织成 Workflow。

## 由角色选择协作对象

当委派选择本身属于模型任务时，可以在定义中绑定子 Agent 类型和 `subagent-invoke`。子 Agent 的类型目录描述可创建的角色，实例在实际创建或唤起时出现，亲代与子代的归属关系参与生命周期和依赖查找。

需要长期角色之间交换信息时，可以安装 Peers，为参与者声明彼此的实例 ID、所需工具与实例侧目录。一个工单角色发信给评审者，评审者处理后回信，双方各自保存历史。只发送选定的草稿和证据，就能明确共享内容。

| 应用中的关系 | 可以采用的组织方式 |
|---|---|
| 步骤与分支由程序确定 | 普通 Python 函数、条件、并发或 Workflow |
| 模型需要选择何时委派给某类专家 | 子 Agent 绑定与调用工具 |
| 独立角色按实例身份交换工作消息 | Peers |
| Agent、界面和系统组件处理程序信号或主题事件 | Comm |

这些方式可以组合。建立亲代与子代的归属关系不等于规定所有通信都沿亲代链进行，注册通信能力也不等于把全部服务操作暴露成模型工具。

## 验证与调试

定义可以先通过编译入口检查语法与装配，再验证真实运行关系。有效的离线用例可以让 FakeProvider 返回指定工具调用和最终文本，断言以下结果：

- 绑定中的工单 ID 不出现在模型参数表中，实际工具获得当前实例的值。
- 达到预算后的搜索返回 `blocked`，被阻断操作不调用知识库。
- 成功搜索更新 Agent 状态和应用事件，另一个工单的计数保持独立。
- 关闭预览只改变转发行为，不产生一次模型请求。
- 非法 JSON 诊断进入修正请求，修正预算耗尽时任务以错误结局结束。
- 正常关闭并恢复后保留计数，临时标记和服务按装配逻辑重建。

真实 Provider 测试再验证模型能否使用声明、理解反馈并完成任务。断言结构、调用和状态比断言随机正文更适合判断框架行为。

调试时可以在 Python 中查看方法、属性、状态与快照。临时交互观察也可以运行 `flowing repl <project_dir>`，使用 `/messages`、`/status`、`/snapshot` 等命令检查实例。一次性 CLI、HTTP 与 Web 接口适合各自的调用环境，应用根据入口需要选择。

一个变体练习是文档审阅：保存最近检查的版本，版本未变时由 Python 直接使用已有结果，版本变化时发起审阅；审阅完成后更新应用记录，并允许用户关闭中间预览。它需要重新选择业务状态、能力和执行时点，同时沿用相同的定义、实例和应用连接方式。
