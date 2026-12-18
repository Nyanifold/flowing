# 06. Building Complete Agent Applications

Flowing suits integrating Agents with their own logic and continuing work state into Python applications. The application holds Runtime and creates instances for tickets, documents, conversations, or tasks. Models handle reasoning, while methods, tools, hooks, and host code implement the surrounding program behavior.

Consider a support Agent: it searches a knowledge base and drafts replies; code enforces the search budget; successful searches update application progress; the host can disable previews without stopping execution; reopening the ticket continues from saved work state.

(support-project)=
## A runnable project

Companion files are in `docs/en/flowing-ref/examples/support/`:

```text
support/
├── main.py           # Shared services, a search tool, and two ticket instances
├── support.fya       # Parameterized support Agent definition
├── model-tags.yaml   # default → reference-model
├── host.py           # Python host invocation
└── reviewer.fya      # Reviewer role created as needed
```

Provider and Model use shared user-level configuration. Create `reference-provider` and `reference-model` as in Chapter 01 and set the credential environment variable. `model-tags.yaml` contains:

```yaml
tags:
  default: reference-model
```

The project entry point explicitly selects this tag file. Provider and Model still come from shared configuration, avoiding an unused second set of identically named files.

## Assigning responsibilities

| Component | Project responsibility |
|---|---|
| `support.fya` | Ticket identity, role instructions, search binding, output shape, preview method, and budget rule |
| `SearchKnowledge` | Calls the knowledge base with a query and ticket ID |
| `KnowledgeBase` | Supplies policy evidence, using local data in the example |
| `Activity` | Records application search events and preview output |
| Runtime entry point | Creates shared objects, registers tools, provides dependencies, and mounts ticket instances |
| Host code | Selects a ticket, adjusts previews, requests work, consumes results, and closes the runtime environment |

The definition contains local role rules and capability choices. Retrieval and activity records retain their separate service responsibilities. Roles sharing budget behavior can use extracted methods or handlers in a shared Composable, enabled explicitly in each definition.

## Defining the support Agent

Complete `support.fya`:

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

Several data and execution relationships are explicit here.

`ticket_id` is a creation argument. It becomes an ordinary prompt attribute and is provided at the current node for the search binding. The model fills only `query` and cannot choose another ticket ID. One tool implementation can therefore serve multiple instances.

`output` describes the JSON fields expected by the host, while `use_validate_turn_result()` supplies validation and bounded repair. The prompt requests the same output, aligning the schema, instructions, and program check.

`search_count` counts admitted attempts, and `completed_searches` counts successful returns. The former increments before execution, so a later failure still consumes budget. Excess calls are blocked without consuming another attempt. The latter increments only for normal completions and drives application progress. These counts express different domain meanings.

The search tool is an ordinary async function producing one final result per call, so successful completion is handled in `after_tool_call`. Background or segmented tools need an execution point such as `on_tool_yields` selected for their actual output timing.

`setup()` retrieves the stable `Activity` service for both search and preview handlers, reassembling that reference on recovery. `set_live_preview()` is a method the host calls directly. The output hook reads `live_preview` to decide whether to forward text. Disabling previews neither changes the model task nor starts another model call.

## Shared capabilities and two independent instances

Complete `main.py`:

```python
"""Assemble a local knowledge base, application activity service, and two ticket Agents."""

from flowing import Agent, Runtime, ScriptTool


class KnowledgeBase:
    """Example local knowledge base; applications can supply a retrieval service."""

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
    """Application-owned activity records, separate from Agent persistent state."""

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

`KnowledgeBase`, `Activity`, and the tool are registered before instance initialization. `Activity` is an application object obtained through Resource. Its in-memory lists illustrate events and can be replaced by domain logs, a database, or UI notifications.

`SearchKnowledge.execute()` implements only the search operation. A specified argument supplies ticket context, and the framework injects `caller` to obtain resources. The budget belongs to the role's execution rules. Parameter annotations generate the tool declaration and execution validation; the returned dictionary becomes an ordinary tool result.

`ticket-42` and `ticket-43` mount from one definition. They share knowledge and activity services while keeping independent counters, histories, preview flags, and hooks. Shared services manage the concurrency and consistency they require.

Python imports follow normal module and package rules. `@/` resolves Flowing project paths without changing `sys.path` for ordinary imports. The example keeps services and tools in the entry file; larger projects can use normally importable Python packages.

## Driving work from the host

Complete `host.py`:

```python
"""Drive the support Agent from an ordinary Python program."""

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

Run within the repository environment:

```console
uv run python docs/en/flowing-ref/examples/support/host.py
```

Search counts and reply text depend on actual model behavior. The verifiable relationships are that search calls run the budget guard, successful searches create activity events, successful final text passes the configured JSON validation, and a preview-disabled instance does not forward subsequent text to the preview service.

The host checks `result.status` before parsing and using final text. `needs_human` requests intervention; the application decides whether to record a transition, send a notification, or await review. Draft generation and actual delivery are also separate domain steps.

`shutdown()` drains Agent message and state writes. External services requiring explicit closure should be closed within the application's lifecycle.

## Both directions of application interaction

Application changes can affect the Agent:

```python
agent.set_live_preview(False)
runtime.provide("locale", "en")
await agent.steer("The customer supplied the missing purchase date. Check the updated facts.")
```

The first line affects subsequent output forwarding. The second updates a dependency read by the definition's prompt during later assembly. The third supplies guidance the model should process. Use them separately according to need, without notifying the model of every application change.

In the reverse direction, the successful-search handler updates Agent progress and calls `Activity.record_search()`. The application can update progress or invalidate caches in response. An external update and an Agent state write are not a cross-system transaction; applications needing reliable replay must identify and coordinate domain operations explicitly.

## Recovery and continuing work

After normal shutdown, `mount()` uses fixed ticket IDs to mount existing records, creating them only when records are absent. Reconstructing a live object reruns `setup()`. Budget and completed counts load from state first and are retained by repeated `register()` calls. Ordinary assignment resets the preview flag, and the activity service is reconstructed. Application events requiring long-term retention belong in application storage.

`state.register("search_limit", 3)` preserves existing values. Changing the default for new tickets differs from changing an existing ticket's budget. An explicit application method can update persistent values and decide whether to reset consumed attempts.

When a window closes but background work should continue, keep Runtime and the Agent alive and change interface subscriptions. Destroy an instance when it should be released, then recover it by ID as needed. Interface and instance lifetimes can differ; stable identities connect continuing work.

## Coordinating with ordinary Python

Known steps can be functions and conditions. Independent tickets can run concurrently:

```python
import asyncio

first = await runtime.get_agent("ticket-42", strict=True)
second = await runtime.get_agent("ticket-43", strict=True)
results = await asyncio.gather(
    first.query("Draft a reply using the supplied return facts."),
    second.query("Identify the missing information in this ticket."),
)
```

An Agent's turns are serial, while independent worker loops can run concurrently. Handle each result's status when waiting for multiple instances.

The project supplies `reviewer.fya` for replies needing review:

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

The host can mount that role and submit evidence-backed review work under application conditions:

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

The application chooses when to review, what facts to provide, and how to handle outcomes. Complex fixed processes can be organized as Workflows.

## Letting roles choose collaborators

When choosing delegation is part of the model task, bind subagent types and `subagent-invoke`. The type catalog describes creatable roles. Instances appear on creation or invocation, with parent-child ownership governing lifecycle and dependency lookup.

For ongoing communication between independent roles, install Peers and give participants each other's instance IDs, selected tools, and instance catalogs. A ticket Agent sends a draft and evidence to a reviewer, which processes and replies; each retains its history. Sending selected content makes sharing explicit.

| Application relationship | Possible organization |
|---|---|
| Program-determined steps and branches | Ordinary Python functions, conditions, concurrency, or Workflow |
| Model-selected delegation to a kind of expert | Subagent bindings and invocation tools |
| Independent roles exchanging work by instance identity | Peers |
| Agents, UI, and system components handling program signals or topic events | Comm |

These can be combined. Parent-child ownership does not require every message to follow the ownership chain, and registering communication does not expose every service operation as a model tool.

## Verification and debugging

Start by checking definitions through compilation, then verify actual assembly and runtime relationships. Offline tests can make FakeProvider return chosen tool calls and final text, asserting that:

- The ticket ID is absent from the model's parameter schema, while execution receives the current instance's value.
- Searches beyond budget return `blocked` without calling the knowledge base.
- Successful searches update Agent state and application events, leaving the other ticket's counter independent.
- Disabling preview forwarding does not make a model request.
- Invalid JSON diagnostics reach a repair request, and exhausted repair budget ends the task in error.
- Normal shutdown and recovery retain counters while rebuilding temporary flags and services.

Real Provider tests can then check whether a model uses declarations, understands feedback, and completes work. Structure, calls, and state are more suitable assertions of framework behavior than exact random text.

Inspect methods, attributes, state, and snapshots in Python. For temporary interactive observation, run `flowing repl <project_dir>` and use `/messages`, `/status`, or `/snapshot`. One-shot CLI, HTTP, and Web interfaces suit their respective invocation environments; the application chooses its entry point.

A variation is document review: store the last checked revision, reuse an existing result in Python when unchanged, request review after a revision change, update application records on completion, and let users disable intermediate previews. It requires new choices of domain state, capabilities, and execution points while retaining the same definition, instance, and application relationships.
