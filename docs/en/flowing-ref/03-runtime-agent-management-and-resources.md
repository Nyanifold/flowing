# 03. Runtime: Project Assembly, Agent Management, and Shared Resources

A Python application uses Runtime to assemble definitions, manage instances, and provide shared capabilities. Model configuration, tool implementations, and domain services are established in the runtime environment; Agent initialization selects the capabilities and dependencies each instance needs. One role definition can therefore serve different projects.

(flowing-project-directory)=
## Flowing projects and project directories

A Flowing project has an assembly entry point, usually `main.py`. `launch(project_dir, **kwargs)` registers the directory as the current project context, imports the entry file, awaits its `async main(**kwargs)`, and returns the resulting Runtime to the host.

The project directory anchors `@/`:

```text
agent-project/
├── main.py
├── root.fya
├── model-tags.yaml
├── tools/
└── prompts/
```

Here, `@/root.fya` always refers to the definition under the project root, and `@/tools/search.fya` to its tool. The shell's working directory can be elsewhere.

In `.fya` declarations and file references, both `./` and `../` resolve from the directory containing the current `.fya` file. `./` stays at that level, `../` moves up one, and `../../` moves up two. For example:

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

Inside `agents/support/agent.fya`:

| Reference | Resolved location |
|---|---|
| `./prompts/support.md` | `agents/support/prompts/support.md` |
| `../reviewer.fya` | `agents/reviewer.fya` |
| `../../tools/search.fya` | `tools/search.fya` |
| `@/tools/search.fya` | `tools/search.fya` under the project root |

In `$./prompts/support.md`, `$` requests file loading and the remaining path still resolves from the current `.fya` directory. These references do not start from `main.py` or the process working directory. Ordinary Python `open()`, imports, and similar operations in `$script` follow Python's own rules.

A `Runtime()` constructed within `launch()` retains the project directory. An existing Python program can also construct `Runtime(project_root=project_dir)` explicitly, then use its assembly APIs. A bare `Runtime()` without an explicit directory or project context cannot determine the project root.

Project root and persistence directory are configured separately. By default, `Runtime()` stores persistence under `.flowing` in the current working directory. The examples explicitly use `persist_dir="@/.flowing"`, anchoring records to the project even when the host starts elsewhere. Applications can also choose separate storage for users or sessions.

Project context is isolated per asyncio Task, and Runtime path methods use that Runtime's project directory. After `launch()` returns, the host can resolve paths with `runtime.resolve_path("@/...")`. `main_file` selects an alternative entry file; its location and the project root are separate concepts.

## Returning an assembled Runtime

The project entry point selects configuration, resources, extensions, and root instances:

```python
from flowing import Runtime


async def main(name: str = "Reader") -> Runtime:
    runtime = Runtime(persist_dir="@/.flowing")
    runtime.set_model_tags("@/model-tags.yaml")
    await runtime.mount("@/root.fya", agent_id="assistant", name=name)
    return runtime
```

Here, `root.fya` is the Chapter 01 definition accepting `name`, and the project tag file uses the same `default: reference-model` mapping. The {ref}`complete support project <support-project>` demonstrates tool and service assembly. The host holds the returned object and closes it when finished:

```python
runtime = await launch(project_dir, name="Reader")
try:
    agent = await runtime.get_agent("assistant", strict=True)
    result = await agent.query("Explain the supplied document.")
finally:
    await runtime.shutdown()
```

`await runtime` lets the caller wait for shutdown. `launch()` itself does not open an HTTP port or select an application interface.

## Type loading and instance creation

Type definitions, live instances, and persistent identities have different responsibilities:

| API | Input and result |
|---|---|
| `register_agent_type()` | Registers a type or definition reference for lookup by name |
| `get_agent_class()` | Resolves a type reference and returns an Agent class, without starting a new instance |
| `create_agent()` | Creates and initializes a new instance from a type reference |
| `mount()` | Mounts a root Agent; with `agent_id`, creates it if no record exists or mounts that identity if it does; without an ID, creates a new identity |
| `get_agent()` | Retrieves a live instance by existing ID, or recovers it from its pool record |
| `recover_agent()` | Recovers an instance from an existing identity and persisted records |

The application can register a handwritten subclass or load a `.fya` path. Loading synthesizes an Agent class with parameters, methods, and hooks in the same class model. Definition edits affect loading and subsequent instantiation; saving a source file does not automatically hot-reload live objects.

Tools have their own registry. `register_tool()` accepts an application-constructed instance or a definition reference; [Extending Capabilities](04-extending-capabilities.md) explains tool authoring. Registration enables lookup. An Agent's `tools` or `add_tool()` selects its model-visible bindings. Distinguish Runtime namespaces, definition names, instance IDs, and model-visible aliases.

## Creating identities and mounting

Instance creation ultimately goes through `create_agent()`. Construction binds identity, initializes the object, resolves the model, and starts its worker loop. Applications use Runtime or subagent management APIs instead of calling `Agent()` directly.

`mount()` attaches an Agent beneath Runtime as a root instance. A `.fya` file or directory containing `agent.fya` supplies the definition reference. With `agent_id`, the record for that ID determines mounting behavior:

- If no record exists, the definition creates the Agent with this ID.
- If a record exists, that identity is mounted directly with its persisted records, without creating another identity.

Omitting `agent_id` creates a new identity each time. Mounting an existing identity can reconstruct its live object through recovery, which still executes `setup()`.

These calls use one definition with different fixed IDs. Each ticket is created when its record is absent and mounted from its record when present:

```python
await runtime.mount("@/support.fya", agent_id="ticket-42", ticket_id="42")
await runtime.mount("@/support.fya", agent_id="ticket-43", ticket_id="43")
```

Creation arguments are saved in the identity record and supplied to `setup()` on recovery. They must be JSON-serializable. Provide services, connections, and runtime callbacks through Resource or dependency injection; creation arguments can hold identifiers used to locate domain objects.

## Retrieving instances and recovering work

`get_agent(id)` first returns a live instance. If only its persistent identity exists, it recovers from the record. Unknown IDs return `None` by default or raise `KeyError` with `strict=True`. The method does not guess a type and create a role for an unknown ID.

Recovery constructs a new Python object, loads messages and state, and then runs its `setup()`. Every recovery of the same identity therefore executes this assembly code. It rebuilds temporary attributes, hooks, and application dependencies. Use `state.register()` to preserve existing initial values; check a completion marker or application record for one-time business preparation. The recovered parent chain follows ownership, and subagents can be retrieved as needed.

`recover_agent(id, **override_args)` supports argument overrides under its contract. Before changing an identity's working context, check whether its retained history and state remain appropriate. Different domain objects normally use distinct instance identities.

Recovering messages and state does not repeat unfinished tools or resume an in-progress Turn. The host determines subsequent work from persisted progress and actual domain-service records.

## Ownership and lifecycle

Runtime is the ownership graph's root. An Agent can belong to Runtime or another parent node. Ownership governs dependency lookup, child management, and recursive destruction; communication and collaboration can be organized separately.

| Operation | Live objects and records |
|---|---|
| `await agent.destroy()` | Stops execution and releases the instance while retaining identity and session records for recovery |
| `await runtime.archive_agent(id)` | Removes the subtree's identities from runtime management, retaining files as archives; ordinary lookup no longer recovers them |
| `await runtime.shutdown()` | Closes running nodes, drains persistence writes, and performs Plugin cleanup |

Do not keep using a destroyed object; retrieve a recovered instance through Runtime. Archiving differs from physical deletion. Applications managing archived files must account for live references and domain retention requirements. `archive_orphans()` can clean up orphaned relationships recognized by the runtime.

Pause and cancellation affect execution, while destruction and archiving affect instances and recoverable identities. Whether closing a view should destroy its Agent depends on the application's continuity requirements.

## Resource: shared application objects

Domain services can be ordinary Python objects:

```python
class Activity:
    async def record_search(self, agent_id: str, count: int):
        print(f"Search completed: {agent_id} count={count}")


runtime.register_resource("activity", Activity())
```

An Agent retrieves the same object in `setup()` for its methods and hooks. For example, a definition can provide this assembly function and domain method:

```python
async def setup(self):
    self.state.register("completed_searches", 0)
    self.activity = self.get_resource("activity")


async def report_search_count(self):
    await self.activity.record_search(
        self.node_id, self.state.completed_searches,
    )
```

Creation and recovery call `setup()`. `report_search_count()` is role-specific application code, while `get_resource()` is the framework resource API. Retain the reference in an ordinary attribute, as here, or in a handler closure created during initialization. Recovery reassembles references; the service object is not written to the state view.

Resources are registered by Runtime-level name and shared across Agents, without layered overrides along the parent chain. They suit database connections, execution environments, domain API clients, and shared knowledge bases. Register them before initializing instances that need them.

Registration does not serialize these live objects or expose them automatically as model tools. The application owns their construction and disposal. Plugin-owned resources can be managed in that Plugin's cleanup. Runtime shutdown does not replace the domain cleanup required by arbitrary external objects.

## Provide/Inject: dependencies with scope

Provide/Inject passes runtime dependencies or configuration through Agent ownership:

```python
runtime.provide("locale", "en")
# Inside an Agent setup or runtime method:
self.provide("workspace", workspace_path)
locale = self.inject("locale")
```

Lookup starts at the current node and follows the parent chain to Runtime; the nearest value for a key wins. A node can update its value with `provide()`, and subsequent `inject()` reads the current result. An absent key raises `MissingProvideError`.

Specified tool arguments can use the caller's injected values:

```yaml
tools:
  - search-knowledge:
      args:
        ticket_id: "{{ self.inject('ticket_id') }}"
```

Each Agent provides its own `ticket_id` during initialization, allowing one tool to operate on different objects for different instances. Specified arguments do not appear in the model-fillable parameter schema.

Provided values do not automatically enter history, model context, or persistent state. Explicitly rendering them into a prompt, returning them as tool output, or saving them to state follows that data path's rules. Dependency scope and information exposure should both be considered.

| Data requirement | Common location |
|---|---|
| Serializable initial arguments associated with identity | Creation arguments |
| Temporary working data for one instance | Ordinary attributes or closures |
| Instance progress that must survive recovery | `agent.state` |
| Runtime dependencies shared within an ownership subtree with local overrides | Provide/Inject |
| Live services or heavy resources shared within Runtime | Resource |
| Application-level progress that Runtime must persist | Runtime state views |

`runtime.state` is the default Runtime state view. `await runtime.register_state(namespace, backend=...)` provides independent namespaces routed to any registered persistence backend (plugins register them inside `async def start(self, runtime)`). State views support value-semantic writes, `get(key, copy=True)` snapshots, and `with state.mutate(key) as val:` for nested containers.

(runtime-model-settings)=
## Selecting configuration sources for a Runtime

User-level model configuration lets projects share access identities. Select project-specific files before creating or recovering Agents:

```python
runtime.set_providers("@/providers.yaml")
runtime.set_models("@/models.yaml")
runtime.set_model_tags("@/model-tags.yaml")
```

Each method selects its own file without changing the three configuration roles. Code-selected sources override their path environment variables, which override defaults derived from the configuration directory.

`set_models()` and `set_model_tags()` select sources for subsequent model resolution. `set_providers()` immediately rebuilds the Runtime's Provider registry, while instantiation remains lazy. These calls suit assembly. Existing Agents hold resolved `model` values; changing files or sources does not automatically reset every live instance. Use an instance's model-selection API explicitly when needed, accounting for existing requests and resources.

## General configuration and observation

General configuration is separate from Provider, Model, and tag files. `get_config()` reads framework defaults, project `config.yaml`, user `config.yaml`, and runtime overrides:

```python
runtime.set_config("support.preview_enabled", False)
enabled = runtime.get_config("support.preview_enabled", True)
```

Project and user configuration merge under their defined precedence, with runtime settings taking priority. Configuration namespaces can supply validation. Selecting file paths through environment variables does not merge all environment variables into this configuration table.

`runtime.snapshot()` and `agent.snapshot()` provide read-only observation; hooks provide execution-time push notifications. The host can connect these to logs, monitoring, or interfaces, or inspect live objects through a Python debugger.

A complete assembly sequence commonly creates Runtime, selects configuration, installs extensions, provides dependencies and resources, registers shared capabilities, mounts root Agents, and returns Runtime to the host. Each step precedes initialization of the instances consuming it, making runtime dependencies explicit.
