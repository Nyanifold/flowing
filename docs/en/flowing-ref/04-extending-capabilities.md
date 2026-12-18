# 04. Extending Capabilities

Extensions have different scopes. Retrieval or file operations can become Tools; instance behavior shared by roles can become a Composable; shared tools, services, configuration, and lifecycle can form a Plugin. Role definitions select these capabilities and express how they use them.

| Form | Main responsibility | Where it is used |
|---|---|---|
| Tool | Defines an operation, its inputs, and its result | Registered in Runtime or loaded from a file, then selected through Agent bindings |
| Composable | Assembles reusable behavior on the supplied instance | Called in `setup()` or explicit instance-assembly code |
| Plugin | Supplies shared Runtime-level capabilities and installation and cleanup logic | Constructed by the application and passed to `runtime.install()` |

For example, a search tool queries records; a role's Composable determines its search budget; a Plugin can supply the query service and register the tool. Budgets and services have separate owners, and each role adopts its combination explicitly.

## Starting with the definition's capabilities

Ordinary tools and subagent references can be listed directly:

```yaml
tools:
  - read
  - bash
  - ./tools/search.fya
  - subagent-invoke
subagents:
  - ./reviewer.fya
```

Names, parameter declarations, and defaults come from the referenced definition without repetition. Tools in the default or builtin namespace can use bare names; other namespaces use qualified names. File paths load definitions. In an Agent `.fya` file's `tools` and `subagents`, `./` and `../` resolve from that Agent `.fya` directory, while `@/` resolves from the project directory. Builtin tools normally use names such as `read` and `bash`. Application definitions can override them under normal name lookup; use a qualified name such as `builtin::read` when explicitly selecting the builtin source.

`tools` selects operations, and `subagents` selects creatable Agent types. Declaring a type does not create an instance. The model receives tool declarations or a subagent catalog formed by current bindings. Programmatic creation and model delegation have separate entry points.

## Defining a tool in Python

`ScriptTool` lets authors implement operations with ordinary Python arguments and returns. First, the example defines an application query service; `search()` is its domain method:

```python
class RecordStore:
    """Example query service owned and managed by RecordsPlugin."""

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

The tool retrieves this service from the caller's Runtime and calls its query method:

```python
from flowing import Agent, ScriptTool


class SearchRecords(ScriptTool):
    name = "search-records"
    description = "Search records in a selected collection."

    async def execute(self, *, query: str, scope: str = "public", caller: Agent) -> dict:
        store = caller.get_resource("records:store")
        return store.search(scope, query)
```

The class inherits `flowing.ScriptTool`, and `caller` has type `flowing.Agent`. The class explicitly declares the name and description. Annotations and defaults in `execute()` generate the parameter model. `scope` defaults to `public`, which an ordinary binding can retain. The framework injects `caller`; the model does not fill it.

For ranges, enumerations, or detailed descriptions, define a Pydantic `BaseModel` and supply it through `args_model`. When annotations express the contract sufficiently, signature inference is enough. Tools return ordinary strings, dictionaries, media, or other supported values; the framework wraps the result. Both synchronous functions and ordinary asynchronous functions are supported.

A tool can obtain application resources through `caller` without knowing the role's budget, approval, or retry rules. Register a shared operation in Runtime, then assemble each role's behavior separately.

### Loading Python tools from files

File loading infers identity from the filename or the directory containing a generic tool filename. `tools/normalize-title.py` can contain one marked function:

```python
from flowing import flowing_tool


@flowing_tool
def normalize_title(*, title: str) -> str:
    """Normalize consecutive whitespace in a title."""
    return " ".join(title.split())
```

Annotations supply parameters, the docstring supplies the description, and the file infers the identity `normalize-title`. An Agent can write `tools: [./tools/normalize-title.py]`. File loading retains source identity; use the same path to retrieve that definition again instead of assuming a bare name in Runtime's default namespace. A file can instead define a `ScriptTool` subclass; its explicit name must match file identity.

An automatically discovered Python tool file should have one identifiable definition. Do not place multiple marked functions in it or mix a marked function with a tool subclass. A tool `.fya` file's `callable` can select an implementation symbol explicitly.

### Referencing Python from a tool .fya

`tools/format-title.fya`:

```yaml
type: script
description: Format a document title.
callable: ./format_impl.py::format_title
```

`tools/format_impl.py`:

```python
def format_title(*, title: str, prefix: str = "") -> str:
    return prefix + " ".join(title.split())
```

There is no need to repeat `args`; the loader derives the contract from the signature. `./` and `../` in `callable` resolve from the directory containing this tool `.fya`; the part after `::` names a function or class. A bare function referenced this way must not also use `@flowing_tool`.

An Agent `.fya` uses `$script` to synthesize Agent methods. A tool `.fya` supplies Python implementations through `callable`. Tool `.fya` files use YAML declarations and do not accept Agent-style anonymous bodies, named blocks, or `$script`; fields are interpreted according to `type`.

## Declaring command, HTTP, and MCP tools

CLI and HTTP declarations have no Python signature to infer, so the tool definition declares input parameters. A check tool can be written as:

```yaml
# tools/check.fya
type: cli
description: Run project checks.
command: python -m pytest {{ path }}
args:
  path: {type: string, default: tests/}
```

Inserted template values are shell-escaped. Exit status, stdout, and stderr form the result. A nonzero exit code is part of the operation's output, from which the application or model determines whether checks passed.

An HTTP tool can be written as:

```yaml
# tools/find-record.fya
type: request
description: Find a business record.
url: https://example.com/records/{{ record_id }}
method: GET
args:
  record_id: str
```

RequestTool maps declared parameters into paths, queries, or request bodies. The application configures real endpoints, authentication, and error handling according to the service contract.

MCP declarations connect existing tool servers, such as an application-supplied local process:

```yaml
# knowledge.fya, beside the Agent definition
type: mcp
command: python
args: [/absolute/path/to/server.py]
```

Replace the absolute path with the application's server implementation. MCP `args` contains process arguments, while tool parameter schemas come from the server. Remote servers use a URL and the corresponding transport under the MCP tool contract.

### Naming and referencing MCP tools

One MCP declaration represents a group of server tools. Flowing constructs each operation's canonical name as:

```text
<MCP declaration name>--<original server tool name>
```

The separator is two hyphens. Declaration identity is inferred from its file or directory: both `knowledge.fya` and `knowledge/TOOL.fya` produce `knowledge`. An optional `name` must match that inferred identity.

Suppose the server supplies `search_docs` and `get_document`:

| Naming location | Value |
|---|---|
| MCP declaration name | `knowledge` |
| Original server tool name | `search_docs` |
| Canonical operation name in Flowing | `knowledge--search_docs` |
| Another operation from that source | `knowledge--get_document` |

Server names are preserved exactly, so underscores here do not become hyphens. `--` combines a declaration with a server tool name; `::` separately denotes a namespace. Avoid `--` inside declaration names so the group prefix remains unambiguous. Different MCP sources within one Runtime should use different declaration names.

With the same-directory layout above, the Agent can reference operations directly:

```yaml
tools:
  - knowledge--search_docs
  - knowledge--get_document
```

During declaration assembly, Flowing finds `knowledge.fya`, connects to obtain and expand server tools, and creates these bindings. `knowledge` denotes the group, not an executable operation. List specific composite names to select operations; `knowledge--*` expands matching operations in the group.

For a shorter model-visible name, write `knowledge--search_docs as find-documents`. The alias changes only this Agent's model-visible name. The server call still uses `search_docs`, and renaming alone does not change the operation's scope.

Inside the MCP declaration, `tools` and `overrides` use original server names. For example, add this to `knowledge.fya` to select a subset and refine a description:

```yaml
tools: [search_docs, get_document]
overrides:
  search_docs:
    description: Search the maintained document collection.
```

That declaration uses `search_docs`, while the Agent binding uses `knowledge--search_docs`. If the Agent adds an alias, pre-call hook name filters must match the binding's actual visible name.

Programmatic `add_tool()` is synchronous. Expand an unresolved MCP composite name asynchronously before using it:

```python
await runtime.tool_registry.expand_mcp(
    "knowledge--search_docs", source_dir=agent.source_dir,
)
agent.add_tool("knowledge--search_docs")
```

This searches for the group declaration relative to the current Agent definition directory. Projects storing groups elsewhere should load their actual paths during assembly and provide a resolvable group source for composite-name lookup.

The same field name has different meanings at different layers:

| Location | Meaning of `args` |
|---|---|
| Python or tool parameter declaration | The operation's input contract, inferred from Python annotations or declared explicitly |
| CLI or HTTP tool `.fya` | The tool input schema |
| MCP process declaration | Arguments used to start the server |
| An Agent's `tools` or `subagents` binding body | Specified values, parameter renaming, or sparse overrides of an existing contract |

## Expressing only binding differences

Suppose `SearchRecords` is registered as `records::search-records`. With no usage changes, reference it directly:

```yaml
tools:
  - records::search-records
```

A role that searches policies and orders can create two distinct views of the same execution object:

```yaml
tools:
  - records::search-records as search-policy:
      args:
        scope: policies
  - records::search-records as search-orders:
      args:
        scope: orders
```

The names correspond to different fixed scopes. The model supplies `query`, not `scope`; other parameters continue to come from the tool definition. The aliases express two uses. When the source name already suits the role, use it directly.

Common parameter forms within bindings are:

| Form | Meaning |
|---|---|
| `scope: policies` | A specified value, hidden from the model and supplied at execution |
| `ticket_id: "{{ self.ticket_id }}"` | A specified value evaluated from the current instance at call time |
| `query: {description: "A focused policy query."}` | Overrides this declaration detail, inheriting the rest of the schema |
| `query as question: {}` | Renames the model-visible parameter, with an empty patch inheriting its declaration |

Specified values take precedence over model arguments, which take precedence over defaults. Specified parameters are absent from the model-fillable schema, while the final arguments still undergo tool-contract validation. A description does not replace numeric constraints or domain checks.

A deep named block can supply a long description. This fragment belongs to an Agent definition and addresses the current binding name:

```text
tools:
  - records::search-records:
      args:
        query: {}
---
$tools.search-records.args.query.description:
Use a focused query that names the policy or record being examined.
```

`query` has an additional description here, justifying the override body. Other parameters retain their default declarations.

## Default subagent types and customization

Subagent parameters come from the role's `args` or `setup()` signature. This reviewer accepts a defaulted `locale`:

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

An ordinary binding uses it directly:

```yaml
subagents:
  - ./reviewer.fya
```

Only a role requiring a fixed review language adds the difference:

```yaml
subagents:
  - ./reviewer.fya:
      args:
        locale: fr
```

Model delegation then uses that language, while other parameters come from the referenced definition. Subagent aliases, description overrides, and parameter customization follow the same organization.

Model delegation requires an explicit `subagent-invoke` binding and selects a type from the catalog. `invoke_subagent()` also resolves bindings and applies these specified values and overrides. Programmatic `create_subagent()` is a direct creation entry point: it bypasses bindings and forwards the type reference and arguments to Runtime unchanged. For example, `await agent.create_subagent("@/reviewer.fya", locale="fr")` specifies the file and arguments explicitly. The host can also drive application-determined sequences. A subagent binding is not a Peer instance catalog; Peers use actual Agent IDs.

## Composables reuse instance behavior

After expressing a role's behavior through methods and hooks, another role may need the same rule. A Composable reuses that assembly process through an ordinary function, retaining explicit dependencies and parameters at the call site.

This function limits calls to one tool binding on the current instance and returns a remaining-budget function:

```python
from flowing import Agent
from flowing.errors import Intercepted


def use_tool_budget(agent: Agent, *, tool_name: str, limit: int = 3):
    """Set a tool budget for this instance and return a remaining-budget function."""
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

It stores consumed attempts in `Agent.state`, checking and counting before execution. The limit is an assembly argument captured by the handler and returned function. Recovery reassembles handlers while the state view retains the count. The application can separately register a persistent limit if that value must also survive.

A definition can adopt it like this:

```python
from app_extensions import use_tool_budget


async def setup(self):
    self.remaining_policy_budget = use_tool_budget(
        self, tool_name="search-policy", limit=3,
    )
```

The host can call `agent.remaining_policy_budget()` to observe the remaining allowance. `app_extensions` is an ordinary project module and must be available through the application's package structure or script import path.

A Composable needs no framework base class or `install()`. It can set attributes, bind methods, use closures, register state and hooks, return objects, or perform other application logic. Its implementation determines its effects. Temporary data can live in closures or ordinary attributes; persistent data can use Agent state or application-owned storage.

This connects shared implementation with each role's adoption: maintain a rule once, and explicitly choose its tool, parameters, and activation in each definition. Ordering, repeated calls, and removal are also part of the function's contract.

## Plugins supply shared Runtime capabilities

A Plugin can be understood as a reusable, fixed extension procedure for Runtime. After the application constructs it, `install(runtime)` performs the agreed assembly steps and `shutdown()` handles cleanup. Constructor arguments can select the concrete resources, tools, and parameters.

That procedure can provide Resource or Provide values, register tool definitions and Agent types, assign ordinary Runtime attributes directly, or supply methods under an explicit convention. It packages those steps into an installable, reusable unit.

When several Agents need a query service and tools, the application can organize them as a Plugin. Place `RecordsPlugin` in the same `app_extensions.py` as `RecordStore` and `SearchRecords`. It creates its service, registers resources and tools at installation, and releases the service at shutdown:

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

The Plugin inherits `flowing.plugins.Plugin` and declares `name` and `dependencies`. It registers tools in the `records` namespace; Agents reference the operation as `records::search-records`. The Plugin owns the query service and disposes of it when closed.

An extension can also assign a directly accessible host attribute in `install()`:

```python
runtime.records_store = self.store
```

`records_store` is an ordinary attribute supplied by this extension, not a predefined Runtime API. Assignment follows Python's attribute rules. The extension must define public names, collisions, and lifecycle. Resource access, tool registration, and ordinary attributes provide separate access paths; the application selects the assembly it needs.

Install the Plugin before creating or recovering Agents:

```python
from app_extensions import RecordsPlugin

runtime.install(RecordsPlugin())
```

The framework calls installation and shutdown lifecycle methods on Plugin instances. A Runtime installs a given Plugin name once; repeating it raises an error. Names are Runtime-local labels. Tools, resources, and dependency keys should also use clear names to avoid extension conflicts.

`dependencies` lists other Plugin registration names. The framework checks the installed dependency graph: missing dependencies warn, and cycles raise an error. Plugins cooperate through explicit dependency values or communication, with installation focused on registering capabilities.

A Plugin can supply tools, Agent types, Provide values, Resources, configuration namespaces, and global state. It packages shared capabilities and lifecycle for distribution. Each instance's definition and assembly still determine which capabilities a role adopts and how it presents them to the model.

## Combining the three forms

In this example, the Plugin supplies a shared service and search operation, the Tool defines inputs and execution, and the Composable budgets one instance's `search-policy` binding. Another instance can share the tool with a different budget or without that rule.

Built-in extensions follow the same scopes. Retry and output validation are instance behavior; Plugins such as Skills and Peers provide shared mechanisms, which instances select. A Plugin does not require every capability to be adopted, and a Composable does not require every application behavior to become a model tool.

A definition should make clear which operations and roles it selects, which parameters retain defaults, which values the application supplies, which behaviors are assembled, and which shared services it needs. Shared implementations can remain ordinary Python modules, connected through bindings, function calls, and installation entry points.

The complete companion definition brings together both search views, the budget function, and a default subagent reference:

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
