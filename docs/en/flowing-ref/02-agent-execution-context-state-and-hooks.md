# 02. Agent Execution, Context, State, and Hooks

An Agent is a live Python object. It accepts work through a message queue and executes application logic through methods and hooks. The relationship between messages, state, and execution timing determines which changes ordinary code handles and which information the model needs.

## Message entry points and turns

After creation or recovery, the worker loop waits for queued messages. Each dequeued batch starts a logical Turn: process input, assemble context, call the model, execute tools as needed, and continue calling the model until the turn completes or terminates.

The host chooses an entry point according to whether it needs a result and when the information should be consumed:

| Entry point | Return value | Consumption |
|---|---|---|
| `await agent.query(content)` | The `TurnResult` for this consumption | Enqueues and waits for the associated turn to conclude; the Agent need not be idle immediately |
| `await agent.message(content)` | A message ID | Returns after enqueueing, allowing the caller to continue other work |
| `await agent.steer(content)` | A message ID | Enqueues at STEER priority; an active turn absorbs it before a subsequent model call without interrupting an in-flight request |

All three connect to the Agent's message queue. The application chooses whether to wait for a result or supplement current work. Model requests occur as part of the corresponding message consumption and execution.

An Agent executes its turns serially. A tool or hook in its current turn must not await that same Agent's `query()`: the current turn would wait for the next turn, while the next waits for the current one to finish. Use `steer()` to supplement the current task. Cross-Agent waits must also avoid cycles.

## How the message queue schedules work

Each Agent has its own queue. `query()`, `message()`, and `steer()` wrap input as messages and enqueue them; the worker loop retrieves messages for processing. A busy Agent can still receive input. Ordinary input waits for a subsequent turn, while other Agents have independent queues and execution.

The queue determines when pending information is consumed. Priority determines the order, with FIFO ordering within the same priority:

| Priority | Common meaning | Behavior during an active turn |
|---|---|---|
| `INTERRUPT` | New information with interruption intent | Absorbed at an execution checkpoint, ending the current turn while preserving the information in subsequent context |
| `STEER` | Guidance supplementing the current task | Absorbed before a subsequent model call without ending the current turn because of that message |
| `HIGH` | More urgent ordinary work | Waits for subsequent consumption ahead of normal-priority messages |
| `NORMAL` | Ordinary input | Consumed through ordinary scheduling |
| `LOW` | Lower-priority work | Consumed after higher-priority messages |

These priorities schedule messages; they do not forcibly preempt running Python code. Steering and interruption are handled at the loop's checkpoints. Enqueueing a message does not mean an in-flight model request has been rewritten or terminated.

For example, suppose all three messages remain queued when normal message A, high-priority message B, and normal message C arrive in that order. They are consumed as B, A, C. Timestamps do not order messages of equal priority. A continuing stream of higher-priority work can keep lower-priority work waiting.

### Consumption batches and logical turns

Default consumption takes the consecutive `INTERRUPT` and `STEER` messages at the queue head, then the first following non-urgent message. When an ordinary message is already at the head, the batch normally consists of that message. A batch enters one logical Turn, so messages and turns do not have a one-to-one relationship. The batch's `query()` waiters receive the same result when that turn concludes.

An active turn can also absorb guidance: queued STEER messages are appended to current history before another model call, making them visible to subsequent requests. Ordinary queued input continues waiting for a later turn. A turn can contain multiple model and tool calls.

### From enqueueing to processing

Before enqueueing, `on_enqueue` can inspect, rewrite, or reject a message. `on_dequeue` can inspect its consumption, and `before_turn` can adjust the batch's `pending_messages`. After this processing, messages are attached to history and participate in subsequent context.

The message ID returned by `message()` indicates acceptance into the queue; `query()` also waits for the associated processing result. Use `cancel_queued(message_id)` to withdraw a message that has not been dequeued, or `set_queued_priority()` to change its priority. Results and domain state describe operations that have already executed.

The queue is a runtime structure. Pending messages that have not entered history are not saved conversation records. Draining persistence writes at normal shutdown also does not mean all queued work has been executed. Applications needing reliable task acceptance and redelivery can combine their own domain task records with the message entry points.

## Messages, tools, and outputs

User input, model responses, tool results, external events, and messages from other Agents use the same `Message` representation. `kind` identifies the source, which the Provider maps to the API's role; `priority` independently controls queue order. Messages from the same source can have different priorities. Content can mix text, tool calls, structured data, and media blocks.

In the normal flow, information reaches history through two routes:

| Information source | Route |
|---|---|
| User input, Peer messages, external events, and subagent returns | Enqueued, then attached to history through normal consumption or guidance absorption |
| System information that should be retained in history | Enqueued through a message entry point or added to the current batch by `before_turn`; system prompt blocks participate directly in context assembly |
| Model responses | Become PROVIDER messages within the current turn and enter history directly, without requeueing |
| Ordinary tool returns or background acceptance receipts | Become TOOL messages in the current call chain, directly after the tool call |
| Subsequent segments or completion notifications from background tools | Enqueued as EVENT messages and processed according to priority and turn timing |

An ordinary search can proceed as follows:

```text
Input is enqueued → dequeued to start a turn → USER message enters history
    → Assemble Context → model produces a tool call → PROVIDER message enters history
    → Execute tool → TOOL message enters history
    → Reassemble Context → model produces a final reply → PROVIDER message enters history
    → Turn concludes; query() receives TurnResult
```

The queue accepts pending input, the message tree accumulates produced history, and each model request reads the current path. Streaming deltas accumulate into a model response message; each text fragment does not become a separate tree node.

When the model produces a tool call, the Agent finds its binding, combines arguments, runs pre-call hooks, and executes the tool. Tools can return ordinary values, which the framework wraps as `ToolResult`:

| Tool status | Meaning |
|---|---|
| `completed` | A normal result is available in `output` |
| `error` | Validation or tool execution failed, with diagnostics supplied to the model as a result |
| `blocked` | A call or output was deliberately intercepted, and the model receives the reason |
| `pending` | Background work was accepted; subsequent outputs arrive through events |
| `cancelled` | Tool execution ended through cancellation |

Ordinary tool execution exceptions normally enter the tool-result channel. Provider request failures enter `on_provider_error`. These require separate handling: a request-retry Composable does not automatically repeat a failed domain tool on the model's behalf.

Background receipts, segments, and final outputs arrive at different times. `on_tool_yields` handles individual outputs; `after_tool_call` handles a call's return. To count completed searches, choose the actual completion output for the tool's execution form instead of treating acceptance as completion.

## What the host receives

`query()` returns a `TurnResult` describing the logical turn's outcome:

```python
result = await agent.query("Draft a reply for this ticket.")
if result.status == "completed":
    print(result.final_text)
else:
    print(f"Turn ended with {result.status}")
```

`status` is `completed`, `blocked`, `cancelled`, or `error`. `final_text` contains the turn's last model response text, `token_usage` aggregates reported usage within the turn, and `turn` provides execution information. Cancelling a waiter does not cancel work already queued or executing.

The Agent's `last_result` holds its most recent turn output. It can be a structured delivery value from the `finish` tool, or usually text after an ordinary natural completion. Consider output content together with `TurnResult` status.

`TurnContext.finish` requests turn completion, while `finish_output` can carry the finish tool's delivery value. Completion control and result payload are separate concepts. Requiring JSON also needs an output validator; a field named `output` alone does not check responses.

## Context is assembled before each call

Before calling the model, the Agent assembles a `Context`:

```text
Context
├── system_prompt: evaluated prompt segments
├── tools: declarations generated from currently visible bindings
└── messages: messages on the current history path
```

Expressions such as prompt `{{style}}`, specified tool arguments, and other Parsable expressions are evaluated at their consumption points. After an application updates an attribute, subsequent Python code reading it can use the new value immediately. The model knows about it only when subsequent context includes that information. An attribute assignment does not rewrite an in-flight request.

Information the model must process can be supplied through messages. Methods and hooks can directly read flags that affect program behavior such as output forwarding. The path by which information enters model context should be explicit.

### Layered prompts

`system_prompt` is the definition's base prompt. Extensions and application code can register additional prompt blocks:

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

Blocks participate in assembly in registration order and can be managed by tag or owner. A framework-created reference block connects the base prompt to `self.system_prompt`; preserve that block when the base prompt should remain active. `cache` expresses intent to the adapter and does not skip local evaluation.

`before_provider_gen` receives the assembled Context and can rewrite this request. Editing its message list directly does not modify persistent history; the next assembly builds a new list. Information that must persist should enter through normal message paths or message-tree operations.

## How the message tree organizes history

The message tree records retained history and the path along which work continues. Each message is a node: `id` identifies it, `parent_id` points to its parent message, and `parent_id=None` marks a root. Ordinary sequential execution usually produces a linear path; branches preserve alternative directions.

A node represents a message, not an entire logical Turn. A search turn can contain USER, PROVIDER with a tool call, TOOL, and final PROVIDER nodes. `TurnContext` holds temporary execution information and is not stored as a tree node.

`current_head_id` selects where execution continues. Context assembly follows the parent chain from head to root, then orders the messages from root to head. The model receives that selected path, without combining all branches.

For example, after a search and answer, the application can choose another direction starting at the tool result:

```text
m1  USER: original question
└── m2  PROVIDER: search tool call
    └── m3  TOOL: search result
        ├── m4  PROVIDER: first answer
        └── m5  USER: request a different presentation
            └── m6  PROVIDER: alternative answer  ← current_head_id
```

`m1` and similar labels are illustrative IDs. With head at `m6`, the path is `m1 → m2 → m3 → m5 → m6`; `m4` remains on another branch. The application preserves the earlier result while continuing from a chosen historical position.

An Agent's history can have multiple roots, forming a forest. A summary can become a new root and begin a new context path, while earlier roots and branches remain. Each request still selects one root-to-head path.

A parent here is another message. Agent ownership connects running objects for lifecycle management and dependency lookup; the two structures have separate identities and purposes.

### Switching position and editing history

`await agent.fork(message_id)` moves head to an existing message in this instance without creating a node. Subsequent messages continue from that position, which also determines subsequent context. Edit history through `agent.chain`:

| Operation | Effect |
|---|---|
| `insert` | Inserts a message and adjusts existing direct-child links |
| `branch` | Adds a parallel branch below a parent; `None` starts a new root |
| `remove` | Removes one node and reparents its direct children to its parent |
| `update` | Changes node content |
| `reparent` | Changes a node's parent, moving its descendants with it |

Message-tree operations maintain persistent records. Directly assigning fields on historical objects does not replace these operations. Low-level tree operations also do not choose a new head for the caller. Convenience methods such as `Agent.remove()` and `pop()` maintain position according to their own contracts.

Historical messages can also carry `turn_end` for turn completion, `partial` for interrupted streaming content, and `synthetic` for recovery-generated placeholders. These describe execution context; `id` and `parent_id` still define node identity and parent links.

Message node IDs and tool-call IDs are separate. A PROVIDER message's `ToolCallBlock.id` identifies a call, and the corresponding TOOL message's `tool_call_id` references it. The TOOL message retains its own message `id` and `parent_id`. One model response can contain several calls, each requiring a result.

Tool calls and results must be paired on a branch. History edits must account for both sides to avoid isolated calls that a model request cannot interpret. Recovery synthesizes placeholder results for existing calls whose results are missing. It does not resume an in-progress logical Turn.

## State owned by the Agent

`setup()` runs when an instance is first created and whenever recovery constructs a new instance. It assembles the current Python object: ordinary attributes, dependency references, hooks, and Composables. Retrieving an already-live object through `get_agent()` does not run it again.

Code in `setup()` therefore cannot assume that the Agent identity has never run before. Business preparation that should occur only once needs persistent values or an explicit check.

These locations serve different purposes:

| Location | Purpose | Recovery |
|---|---|---|
| Creation arguments | Establish instance context, such as `ticket_id` | Saved in the identity record and passed to initialization |
| Ordinary attributes or closures | Preview flags, temporary caches, and handler state | Rebuilt by initialization or the application |
| `agent.state` | Agent-owned progress that must continue | Replayed from persistent state |

A persistent counter commonly uses:

```python
async def setup(self, ticket_id: str):
    self.ticket_id = ticket_id
    self.live_preview = True
    self.state.register("search_count", 0)
```

`register()` writes the default when a key is absent, or preserves and returns the existing persistent value. Recovery loads persisted state before `setup()`; a repeated `register()` then uses that value. The same initialization code can run during creation and recovery. Assigning `self.state.search_count = 0` in `setup()` would explicitly reset the recovered value.

When several preparation steps should run only once, an application method can check a marker:

```python
# An application method in the Agent definition, called by the host as needed.
def prepare_documents(self, document_ids: list[str]):
    if self.state.get("documents_prepared", False):
        return
    self.state.pending_documents = list(document_ids)
    self.state.completed_documents = []
    self.state.documents_prepared = True
```

`prepare_documents()` is application-defined. Its recoverable marker makes repeated calls skip completed preparation. The application can instead check its own persistent records. Ordinary attributes and closures are rebuilt with the object and cannot establish whether the domain identity completed initialization previously. Temporary data that must reset every turn can be handled at an appropriate point such as `before_turn`.

Attribute and dictionary assignments submit writes through the state view, and values must be JSON-serializable. Direct assignment can create a key; `register()` expresses initialization only when absent. After modifying a nested value, assign the new value to its state key to trigger a write:

```python
items = list(agent.state.get("checked_documents", []))
items.append("document-7")
agent.state.checked_documents = items
```

State storage uses write-behind: returning from an assignment means the update was submitted, not that disk I/O has completed. Normal shutdown drains pending writes. Domain documents, orders, and database transactions belong to their application services; Agent state suits recording progress in work on those objects.

## Application methods and attribute observation

An Agent definition can supply its own instance methods. For example, a role can define this presentation-setting method in `$script`:

```python
def set_style(self, style: str):
    self.style = style
```

`set_style()` is an application method, not a built-in Flowing API. After retrieving that role's instance, the host can call `agent.set_style("concise")` as on any Python object. The method assigns the ordinary `style` attribute, and subsequent Python code reading it receives the new value.

If the role's prompt uses `{{style}}`, subsequent context assembly also reads the update. The method call itself neither starts a model request nor rewrites one in flight. It explicitly connects an application operation with later Agent behavior.

`watch()` is Flowing's observation channel for ordinary instance-attribute assignments, not an execution-blocking hook. Writes through the persistent state view do not trigger ordinary attribute watchers.

## Connecting application logic at execution points

Hooks belong to an instance. A normal handler receives `(agent, value)` and returns the value for the next handler. Suppose the application registers an `activity` service with an asynchronous domain method `record_search(agent_id, count)` for progress records. Retrieve that dependency, register the counter, and attach the handler in `setup()`:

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

Object assembly retrieves the stable service reference, which the handler closure retains. Each recovery runs `setup()` again and retrieves the current Runtime's service. A missing dependency is detected during assembly. The handler updates Agent state and the application service when execution produces the event, without requiring a separate model-selected action to update progress. Both host code and Agent `setup()` can register handlers.

Handler signatures depend on registration form. A closure in `setup()` takes `(agent, value)`. A directly registered bound method also has its implicit `self`. An instance method declared with `@on` uses `(self, value)` under the decorator's contract. For example, within a `.fya` definition:

```python
from flowing import on
from flowing.errors import Intercepted


@on("before_tool_call")
def check_budget(self, call):
    if call.name == "search-knowledge" and self.state.search_count >= 3:
        raise Intercepted("Search budget exhausted. Use the evidence already collected.")
    return call
```

Checks run before execution, and result handling runs afterward. Blocking before a call means the operation has not executed. Blocking an already-produced result does not undo external operations. Ordinary failures and deliberate interception have distinct meanings.

### Common execution points

| Point | Value and common use |
|---|---|
| `before_turn` | `TurnContext`; adjust `pending_messages` before they enter history |
| `on_enqueue` | `Message`; validate or reject incoming information |
| `before_provider_gen` | `Context`; adjust this model request |
| `on_provider_delta` | `ProviderDelta`; observe and forward text or other deltas |
| `after_provider_gen` | `ProviderResponse`; inspect output and continuation conditions |
| `before_tool_call` | `ToolCall`; validate, rewrite, block, or await approval |
| `on_tool_yields` | `ToolResult`; handle an individual tool output |
| `after_tool_call` | `ToolResult`; handle a tool call's return |
| `after_turn` | `TurnContext`; observe cleanup shared by all outcomes |

A normal handler receiving a value should return it or a replacement. An accidental `None` raises an error. Exception handling depends on the execution point's contract; for example, an observation failure during turn cleanup does not leave `query()` waiters hanging forever.

## Execution control and error handling

`pause()` and `resume()` control cooperative checkpoints in the worker loop. `abort_turn()` targets the current turn; `cancel()` requests cancellation of current execution, which must respond at its checkpoints. The application handles returned status and domain actions that already occurred; cancellation does not roll back external operations automatically.

Provider exceptions pass through `on_provider_error`. Handlers can record a problem, change the model, end the task, or set `can_continue=True` to allow another request in this turn. There is no default retry decision. Built-in Composables supply retry, compaction, and output-repair implementations for the application to select.

`estimate_context_tokens()` observes current context size, and `usage_ratio` depends on the model's `context_window`. Thresholds, retained content, and continuation conditions belong to the selected policy. State observation, history structure, and execution hooks let these policies act on the intended instance.
