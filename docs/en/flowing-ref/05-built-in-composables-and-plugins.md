# 05. Built-in Composables and Plugins

The runtime provides error channels, context, messages, state, and hooks. Application code combines them into behavior. Built-in Composables and Plugins are usable implementations and concrete examples of extension design and authoring.

Each implementation makes policy choices for particular requirements: which errors to retry, when to compact, which messages to retain, and how to deliver notifications. It does not imply that every requirement for that feature has been considered. Applications can adopt, combine, extend, or rewrite these implementations, or build alternatives from the same mechanisms.

To understand an implementation, examine its data, execution points, registered capabilities, state ownership, and stopping conditions. These explain both whether it suits the application and where changes belong.

## Assembling behavior on an instance

A Composable is an ordinary function accepting an Agent. It can register hooks, set attributes, manage state, or establish application relationships. A definition selects behavior explicitly in `setup()`:

```python
from flowing.composables import use_retry, use_validate_turn_result


async def setup(self):
    use_retry(self, max_retries=2)
    use_validate_turn_result(self, max_retries=2)
```

These functions assemble the current instance. Their code shows how explicit parameters select behavior without prescribing it in the framework core. Recovery reruns `setup()` on a new object, rebuilding temporary handlers and restoring persistent values through the selected state channel. Whether repeated calls on one instance are safe depends on the function's contract.

A Plugin handles Runtime-level installation, such as registering shared tools or supplying a communication bus:

```python
from flowing.plugins.skills import SkillPlugin

runtime.install(SkillPlugin())
```

Installation, instance enablement, and model-tool binding are separate steps. Skills requires the Plugin, `use_skill()`, and an explicit loading-tool binding. Programmatic Cron can use `use_cron()` alone. Workflow has its own orchestration object. Follow each extension's actual requirements.

## Retrying failed requests

`use_retry()` handles retryable exceptions in the Provider error channel:

```python
from flowing.composables import use_retry

# Place this in the target Agent setup().
use_retry(self, max_retries=3, base_delay=1.0, backoff="exponential")
```

Defaults are at most three retries, a one-second base delay, and exponential backoff. `backoff="fixed"` uses a fixed delay. Counts are managed per logical turn. Retryable error classes permit continuation; non-retryable and unknown errors end the turn. Retries stay in the same turn, and backoff waiting does not call the model.

It registers `before_turn` and `on_provider_error` handlers owned by `retry`, connecting turn counters with error decisions. Applications can change classification, waiting policy, or termination conditions to suit service limits. This handles Provider failures, not repetition of domain tools. Other handlers participate in the same chain, so composition must account for the final continuation decision and model selection.

## Two context-compaction strategies

`use_compact()` and `use_auto_compact()` differ in timing and retention:

| Function | Trigger and result |
|---|---|
| `use_compact(self, threshold=0.8)` | Checks usage after a main-turn model response, generates a full summary through a side query, creates a new root, and switches the current path |
| `use_auto_compact(self, threshold=0.8, ...)` | Checks before a main-turn request, retains the beginning and recent raw messages, summarizes the middle, and rebuilds this request |

Usage ratio depends on `context_window`; without window information there is no usable percentage comparison. Summarization makes additional model calls. Earlier branches remain, while current context uses the compacted path.

One configuration retaining the working context before requests is:

```python
from flowing.composables import use_auto_compact

use_auto_compact(
    self, threshold=0.8,
    head_tokens=4000, tail_tokens=12000, user_instruction_tokens=2000,
)
```

`head_tokens` and `tail_tokens` budget retained raw messages. `user_instruction_tokens` budgets the user-instruction compilation. These are policy choices for the task. Normally choose one compaction strategy, avoiding separate path switches at different execution points.

`use_compact()` customizes its summary prompt through `compact_prompt` and supplies `on_compact` for observation and interception. `use_auto_compact()` has its own template and registration surface. When replacing either, inspect its parameters and handler ownership separately.

## Adding turn reminders

`use_system_reminder()` adds content to the messages pending insertion at turn start:

```python
from flowing.composables import use_system_reminder

use_system_reminder(
    self,
    contents=["Current ticket: {{ticket_id}}. Use verified policy evidence."],
    clean=True,
)
```

Content can be a template string, Parsable, or `(agent) -> str | None` callback. An empty callback result contributes no reminder. `clean=True` removes the reminders during cleanup. `message_interval` and `time_interval` control injection intervals; both default to zero, checking content every turn.

The implementation shows how to organize pending messages in `before_turn` and manage them by owner and tags. A custom Composable can change content sources, injection frequency, and cleanup. Reminders enter history through messages, separately from system prompt blocks. Stable role instructions suit prompts; this strategy can supply turn-specific information.

## Continuing until a condition is met

`use_prompt_until()` checks a domain condition after a turn. If it is unmet, guidance is queued for a subsequent turn. Place this fragment in `setup()`; domain operations update `finished`:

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

A truthy `predicate(agent, turn)` stops guidance, as does an empty result from the message callback. Cancelled or interrupted turns skip continuation checks, while errors or blocked outcomes may still be checked. The application must ensure a completion condition or guidance budget can end the loop.

`query()` waits for the turn associated with its input. Automatically queued follow-up work has its own turns, so application state or observation logic must express completion of the entire task.

## Validating JSON delivered by the model

`use_validate_turn_result()` can consume the Agent's `output` field:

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

The schema maps field names to property schemas and can also be passed explicitly. Final text is first parsed as JSON, then structurally validated. Validation applies to main-turn terminal responses without tool calls, not every streaming fragment or ordinary tool result.

| `on_fail` | Behavior |
|---|---|
| `steer` | Supplies diagnostics and keeps the same turn running for correction |
| `warn` | Warns and allows the response |
| `raise` | Raises an output-validation error through turn error handling |

The default `max_retries=None` leaves repair attempts unlimited. With a finite value, exhausted repair budget ends the turn in error rather than accepting the last invalid text. `template` or the Agent's `validate_output_error` customizes repair guidance.

The host still judges business meaning after structural validation. `needs_human` requests assistance; the application performs notification, handoff, and recording.

## Validating incoming messages

`use_validate_enqueued_message()` checks JSON before enqueueing:

```python
from flowing.composables import use_validate_enqueued_message
from flowing.message import MessageKind

use_validate_enqueued_message(
    self,
    schema={"request": {"type": "string"}},
    kinds=(MessageKind.USER,), source="api", on_fail="reject",
)
```

`kinds`, `source`, and `match` form an AND filter. Matching messages are validated; others pass unchanged. The schema defaults to the Agent's `input`. Text blocks are parsed as JSON, while structured blocks validate their data directly.

`reject` raises `Intercepted` to refuse enqueueing, `warn` warns and allows it, and `raise` raises an input-validation error. The enqueueing caller handles this path. Output repair, background tool results, and system guidance can also pass through enqueue hooks, so filters must accurately identify the intended messages.

## Skills: loading guidance on demand

Runtime installs `SkillPlugin()`. The Agent selects documents, binds the loading tool, and calls `use_skill()` during initialization:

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

`skills/refund.md` can use YAML frontmatter and Markdown body text:

```markdown
---
description: Guidance for checking return requests.
---
Check the purchase date and condition. Cite the policy evidence.
Request human assistance when the required facts are unavailable.
```

Catalog descriptions enter the system prompt, and body content is provided on load. Document registration, instance binding, catalog assembly, and the loading tool also illustrate how to design other on-demand content extensions. Maintain guidance separately while keeping document selection, tool binding, and adoption instructions in the role definition. `use_skill()` consumes `skills`; the framework core does not automatically enable Skills from that ordinary field.

## Peers: contacting roles in the same Runtime

`PeersPlugin()` registers `query-peer`, `message-peer`, and `steer-peer`. Minimal instance assembly includes exact Agent IDs, selected tools, and `use_peers()`:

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

`message-peer` returns a message ID after enqueueing without waiting for a reply. `steer-peer` delivers at steering priority. `query-peer` returns a pending receipt, waits for the target turn in the background, and sends an event back. Targets can be recovered from pool records when needed.

Catalog IDs identify running instances, not Agent types. Calls recheck permitted targets. Each side retains its own history, and messages explicitly carry shared content. `use_peers()` assembles the catalog; tools still need bindings.

## Comm: communication between program endpoints

`CommPlugin()` supplies an in-process communication bus. `use_comm(self)` creates an instance endpoint handle and declares `on_signal` and `on_event`. Agents and ordinary application components can hold endpoints.

Register an event handler in `setup()`:

```python
from flowing.plugins.comm import use_comm

use_comm(self)


def mark_changed(agent, event):
    agent.document_changed = True
    return event


self.hooks.on_event["document.updated"](mark_changed)
self.comm_handler.subscribe("document.updated")
```

`comm_handler.send()` sends a targeted signal, `request()` waits for a response, `reply()` answers a request, and `publish()` emits a topic event. Sending, publishing, subscribing, and replying are synchronous. `request()` is asynchronous because it waits for the result.

This handler only updates an attribute. To make an event drive model work, it can explicitly use a message entry point. Communication events are separate from the Agent message queue. Destruction cleans up the endpoint, subscriptions, and pending requests.

## Cron: scheduling instance messages

`use_cron()` enables scheduling on an instance. Programmatic APIs work directly; model-controlled scheduling also needs `CronPlugin()` and bindings for `schedule-cron` and `manage-cron`.

Check the saved job list to avoid registering the same job again during recovery:

```python
from flowing.plugins.cron import use_cron, jobs, schedule

use_cron(self)
if not any(job.id == "refresh" for job in jobs(self)):
    schedule(
        self, "*/15 * * * *", "Check for pending document work.",
        job_id="refresh", source="refresh", recurring=True,
    )
```

Expressions use system-local time and five fields with minute precision. A due job delivers a message; model processing follows ordinary queue and turn semantics. Job records live in Agent state. Recovery rebuilds timers and handles due records, while destruction cancels active timers. `unschedule()` cancels a job, and `jobs()` returns a snapshot.

Call `use_cron()` once per instance; a recovered instance enables it anew. Scheduled delivery, Agent processing, and external domain actions have different completion points. The application determines how to handle repeated domain execution.

## Workflow: orchestration in Python

A Workflow implements `run()`. It can create Agents, call tools, and participate in Provide/Inject, without an Agent's model worker loop. A project's `workflows/review.py` can contain:

```python
from flowing.plugins.workflow import Workflow


class ReviewWorkflow(Workflow):
    async def run(self, prompt: str | None = None, **kwargs) -> dict:
        reviewer = await self.create_agent("@/reviewer.fya")
        result = await reviewer.query(prompt or "Review the supplied draft.")
        return {"status": result.status, "text": result.final_text}
```

After installing `WorkflowPlugin()`, the host can create a root Workflow:

```python
workflow = runtime.get_plugin("workflow").launch("@/workflows/review.py")
try:
    result = await workflow.run(prompt="Review this draft and evidence.")
finally:
    await workflow.destroy()
```

For model initiation, bind `run-workflow` on the Agent. Applications can also use Workflow classes directly in Python. A Workflow supplies an explicit orchestration and lifecycle boundary; `run()` chooses loops, conditions, and retries.

## Clipboard: moving file sections

`ClipboardPlugin()` registers `clipboard-cut`, `clipboard-copy`, and `clipboard-paste`. `use_clipboard()` establishes instance buffer state and limits:

```python
from flowing.plugins.clipboard import use_clipboard

use_clipboard(self, max_lines=500, max_chars=10000)
self.add_tool("clipboard-copy")
self.add_tool("clipboard-paste")
```

Tools copy, cut, or paste file sections. Small sections can use the buffer, while large ones use files to reduce repeated content in model context. The buffer belongs to Agent persistent state and remains available after recovery. Each role explicitly chooses whether to expose cutting.

## Ordering and custom extensions

Handlers run in registration order, passing each rewrite to the next. Name-filtered handlers must match the current binding's actual call name. Check those filters when changing aliases.

Built-in Composables have no uniform repeated-call deduplication guarantee. When replacing behavior, inspect its registration surface, remove all relevant handlers, and assemble the replacement. For example, retries use both turn-start and Provider-error hooks. `remove_by_owner()` manages handlers on each hook list separately.

Application behavior can begin as an ordinary function:

```python
def use_tool_audit(agent, record):
    async def audit(current, call):
        await record(current.node_id, call.name)
        return call

    agent.hooks.before_tool_call(audit, by="tool-audit")
```

`record` is an application-supplied asynchronous function. Parameters pass dependencies explicitly, closures retain temporary references, and handlers connect behavior to instance execution points. Shared tools, resources, or configuration namespaces can be packaged as a Plugin, registered at Runtime installation, and selected during instance initialization.

Retry, validation, communication, and recovery can be used independently. Complete applications combine them with consistent ordering, state ownership, and stopping conditions. New behavior can reuse their underlying mechanisms instead of forcing every requirement into existing parameters or changing the framework core.
