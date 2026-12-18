# Flowing (`flowing-agent`) LLM Usage Conventions & Reference Guide

> This document is for LLMs that need to understand, integrate, or build agents and host applications with **Flowing**.
> For the Chinese version, see [llms.zh.md](llms.zh.md).

## Global Outline

- [1. Project Positioning & Core Design Philosophy](#1-project-positioning--core-design-philosophy)
- [2. Key Conventions LLMs Must Follow](#2-key-conventions-llms-must-follow)
  - [2.1 Two-Layer Enablement Model (Runtime Install vs. Instance Assembly)](#21-two-layer-enablement-model-runtime-install-vs-instance-assembly)
  - [2.2 Registration ≠ Visibility & Namespace Lookup](#22-registration--visibility--namespace-lookup)
  - [2.3 `.fya` Authoring, Project Root `@/`, and Configuration](#23-fya-authoring-project-root--and-configuration)
  - [2.4 Execution Model, Message Tree, and Persistent State](#24-execution-model-message-tree-and-persistent-state)
  - [2.5 Instance-Level Hooks & Control Semantics](#25-instance-level-hooks--control-semantics)
  - [2.6 Runtime Ownership Chain, Resources, and Provide/Inject](#26-runtime-ownership-chain-resources-and-provideinject)
  - [2.7 Extension Authoring Conventions (Tool / Composable / Plugin)](#27-extension-authoring-conventions-tool--composable--plugin)
- [3. Reference Map: Online Markdown Documentation (`flowing-ref`)](#3-reference-map-online-markdown-documentation-flowing-ref)
  - [3.1 Complete `flowing-ref` Chapters (GitHub Raw)](#31-complete-flowing-ref-chapters-github-raw)
  - [3.2 Task-Oriented Lookup Guide](#32-task-oriented-lookup-guide)
  - [3.3 Supplementary Documentation](#33-supplementary-documentation)
- [4. Source Code & Docstring Inspection Guide](#4-source-code--docstring-inspection-guide)
  - [4.1 Docstring Contract & Bilingual Layout](#41-docstring-contract--bilingual-layout)
  - [4.2 Python Commands to Print Module & Class Docstrings](#42-python-commands-to-print-module--class-docstrings)
- [5. Quick Checklist Before Writing or Modifying Code](#5-quick-checklist-before-writing-or-modifying-code)

---

## 1. Project Positioning & Core Design Philosophy

**Flowing** is a lightweight, extensible Python agent runtime framework designed for complex interactions (requires Python `>= 3.13`, PyPI package `flowing-agent`, import name `flowing`).

- **Mechanism over Policy**: The core provides mechanisms, not policies. It handles message flow, error classification, hook dispatch, tree-structured history, and state persistence. Policies such as retries, context compaction, turn reminders, structured-output validation, approvals, and scheduled jobs live in `flowing.composables`, `flowing.plugins`, or application code.
- **Async-First**: Core runtime and execution APIs—including `Runtime.mount`, `Runtime.create_agent`, `Agent.send`, `Agent.run`, and `Agent.setup`—are `async`.
- **Two Entry Patterns**:
  - **Project Launch**: Run via `flowing run <path>` or `flowing.launch(path, **kwargs)`, where the project entry `main()` constructs and returns an assembled `Runtime`.
  - **Host Embedding**: Construct `Runtime(project_root=...)` directly inside an existing Python application to host multiple agent instances and connect them to domain services.

---

## 2. Key Conventions LLMs Must Follow

### 2.1 Two-Layer Enablement Model (Runtime Install vs. Instance Assembly)

Flowing uses a **two-layer enablement model** for extensions. Extensions that are not enabled behave as if they do not exist for an agent:

1. **Stage 1 (Runtime-Level Installation)**: Before mounting or creating agents, call `runtime.install(plugin)` to install plugins and register global tools, `provide` services, config namespaces, agent types, or `Resource` objects.
2. **Stage 2 (Instance-Level Assembly)**: Inside the target agent's `setup()` (in a Python subclass or `.fya` `$script:` block), call `use_xxx(self, ...)` to enable composables or per-agent plugin features (e.g., `use_retry(self)`, `use_skill(self)`, `use_peers(self)`).

### 2.2 Registration ≠ Visibility & Namespace Lookup

- **Registration ≠ LLM Visibility**: Registering an item via `runtime.register_tool(...)`, `runtime.register_agent_type(...)`, or a plugin only means the framework knows about it—it does **not** expose it to the LLM.
- **Explicit Declaration Boundary**: An agent's tool or subagent catalog only contains entries explicitly declared in its `.fya` `tools:` / `subagents:` sections (or bound via `add_tool` / `add_agent`). Built-in tools that mutate files or run commands (such as `write`, `bash`, and `edit`) must be explicitly declared before the LLM can see them.
- **Namespace Resolution**: Bare names resolve in `default::` first, then fall back to `builtin::`. Applications or plugins can override built-in entries by registering the same name in `default::`, while the original built-in remains reachable via `builtin::<name>`.

### 2.3 `.fya` Authoring, Project Root `@/`, and Configuration

- **Self-Contained `.fya` Files**: A `.fya` file combines YAML frontmatter (such as `description`, `model_tag`, `tools`, `subagents`, `output`, `params`) with `---`-separated named blocks (such as `$system_prompt:` and `$script:`).
- **Replay Semantics of `setup()`**: `async def setup(self, ...)` (in `.fya` `$script:` or a Python `Agent` subclass) runs not only when an instance is first created, but **again whenever an instance is recovered**. Attach hooks, call composables, and initialize transient members inside `setup()`, and never assume `setup()` runs only once in an instance's lifetime.
- **Project Root `@/`**: The `@/` prefix resolves relative to the `project_root` bound by `launch()` or `Runtime(project_root=...)`. Calling bare `Runtime()` without either a `launch` context or `project_root` raises `RuntimeError`.
- **Models & Credential Hygiene**: Agent definitions specify a logical `model_tag` (mapped to a Provider and model via `model-tags.yaml`, CLI config, or environment variables). Config files store credential references only—never hardcode API keys in `.fya`, YAML, or source code.

### 2.4 Execution Model, Message Tree, and Persistent State

- **Message-Level Tree**: Conversation history is a tree of messages (each `Message` has `id` and `parent_id`, and the agent tracks `current_head_id`). `TurnContext` is an ephemeral in-memory carrier for a single logical turn; it is neither persisted nor placed in the message tree.
- **Fine-Grained History Editing**: Moving `current_head_id` or performing tree edits (insert, branch, remove, update, reparent) is persisted automatically.
- **Dynamic Context Assembly**: Before each model call, the runtime assembles a fresh `Context` view from the system prompt, reminders, active path history, bound tool catalog, and output schema.
- **Persistent State vs. Transient State**:
  - Data that must survive restarts must be registered via `agent.state.register(...)` (or persisted by the application).
  - Closure variables and plain instance attributes (`self.xxx`) are transient and should be reconstructed in `setup()` upon recovery.

### 2.5 Instance-Level Hooks & Control Semantics

- **Instance Isolation**: Each agent instance owns its own `agent.hooks` (`HookRegistry`); there is no global hook table.
- **Two Registration Forms**:
  - Imperatively in `setup()` or at runtime via `self.hooks.<hook_point>(handler, by=..., tags=...)`.
  - Declaratively via the `@on("<hook_point>")` decorator in `.fya` `$script:` or an `Agent` subclass (registered during `__init__`, before `setup()`).
- **Chain Ordering & Replacement**: Handlers on the same hook point run in registration order. Composables stack in call order; to replace a default handler group, remove it by owner via `remove_by_owner()` (using the module's documented `by` identifier) before registering custom handlers.
- **Control Semantics**: Hook handlers may accept, rewrite the passed object, or interrupt/redirect execution via `Intercepted` or control signals (e.g., `steer`).

### 2.6 Runtime Ownership Chain, Resources, and Provide/Inject

- **Ownership & Lifecycle**: Agents form an ownership tree via `_parent_id`. Destroying or archiving a parent agent propagates lifecycle effects to its descendants.
- **Scoped Provide / Inject**: Dependencies provided on `Runtime` or ancestor agents are resolved by `inject`, walking up the `_parent_id` chain to `Runtime`.
- **Resources**: Use `Resource` for shared application objects that require coordinated lifecycle management (including teardown during `Runtime.shutdown()`).

### 2.7 Extension Authoring Conventions (Tool / Composable / Plugin)

- **Three-Layer Tool Model**: Flowing separates the executable implementation, the LLM-visible `ToolDefinition`, and the agent-level binding (`ToolEntry`). In `.fya` bindings, specify only per-agent differences (such as custom descriptions or parameter defaults) rather than duplicating tool definitions. Tools can be written in Python (`@flowing_tool` / `Tool` subclass) or declaratively in `.fya` (script, HTTP, or MCP).
- **Composables (`flowing.composables`)**: Follow the `use_xxx(agent, ...)` naming convention and target a single agent instance. Note that `use_compact` (full compaction & chain replacement after a request) and `use_auto_compact` (head/tail-preserving compaction before a request) are mutually exclusive—choose one, not both.
- **Plugins (`flowing.plugins`)**: Subclass `Plugin`, implement `install(self, runtime)` and optional `shutdown(self)`, and follow these rules:
  - `install()` only registers capabilities—do not run business logic, query other plugins, or mutate unrelated state;
  - Declare dependencies in `dependencies` without manually checking them;
  - Check `hasattr` before binding helper methods onto an agent or runtime so user-defined methods are never overwritten;
  - Prefix `provide` keys with `<plugin_name>:` to prevent key collisions across plugins.

---

## 3. Reference Map: Online Markdown Documentation (`flowing-ref`)

When referencing online documentation, you can fetch the raw Markdown files directly from GitHub. The `flowing-ref` series is the primary reference for application and agent development.

### 3.1 Complete `flowing-ref` Chapters (GitHub Raw)

- **Overview & Project Shapes**:
  [docs/en/flowing-ref/index.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/en/flowing-ref/index.md)
- **01. Core Objects, Model Configuration, and `.fya` Authoring**:
  [docs/en/flowing-ref/01-core-objects-models-and-fya.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/en/flowing-ref/01-core-objects-models-and-fya.md)
- **02. Agent Execution, Context, State, and Hooks**:
  [docs/en/flowing-ref/02-agent-execution-context-state-and-hooks.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/en/flowing-ref/02-agent-execution-context-state-and-hooks.md)
- **03. Runtime: Project Assembly, Agent Management, and Shared Resources**:
  [docs/en/flowing-ref/03-runtime-agent-management-and-resources.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/en/flowing-ref/03-runtime-agent-management-and-resources.md)
- **04. Extending Capabilities (Tools, Subagents, Composables, Plugins)**:
  [docs/en/flowing-ref/04-extending-capabilities.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/en/flowing-ref/04-extending-capabilities.md)
- **05. Built-in Composables and Plugins**:
  [docs/en/flowing-ref/05-built-in-composables-and-plugins.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/en/flowing-ref/05-built-in-composables-and-plugins.md)
- **06. Building Complete Agent Applications**:
  [docs/en/flowing-ref/06-agent-applications-and-collaboration.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/en/flowing-ref/06-agent-applications-and-collaboration.md)

### 3.2 Task-Oriented Lookup Guide

| When you need to understand or implement... | Read this `flowing-ref` chapter first |
|---|---|
| Provider setup, `model_tag`, env vars, or `.fya` syntax, templates, and parameters | `01-core-objects-models-and-fya.md` |
| Message queue scheduling, turns & results, context assembly, message tree edits, state, or hooks | `02-agent-execution-context-state-and-hooks.md` |
| Project layout, `launch()` vs. embedding `Runtime`, creating/recovering/archiving agents, `Resource`, `Provide/Inject` | `03-runtime-agent-management-and-resources.md` |
| Writing Python/script/HTTP/MCP tools, customizing subagents, or authoring Composables and Plugins | `04-extending-capabilities.md` |
| Using `use_retry`, `use_compact`/`use_auto_compact`, `use_system_reminder`, `use_prompt_until`, `use_validate_*`, or `Skills`/`Peers`/`Comm`/`Cron`/`Workflow`/`Clipboard` | `05-built-in-composables-and-plugins.md` |
| Designing a full host application, two-way interaction, instance reuse, multi-agent collaboration, and testing | `06-agent-applications-and-collaboration.md` |

### 3.3 Supplementary Documentation

- **Project README (English)**: [README.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/README.md)
- **System Tutorial Index (`tutorial`)**: [docs/en/tutorial/index.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/en/tutorial/index.md)
- **Beginner Tutorial Index (`beginner-tutorial`)**: [docs/en/beginner-tutorial/index.md](https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/en/beginner-tutorial/index.md)

---

## 4. Source Code & Docstring Inspection Guide

### 4.1 Docstring Contract & Bilingual Layout

- **Authoritative Contract**: In the Flowing codebase, docstrings in `flowing/` are the authoritative behavioral specification (written in Chinese). Whenever you need exact signatures, edge-case rules, error types, or hook-point inventories, inspect the module or class docstrings directly.
- **English API Stubs**: English translations of the API docstrings are maintained in `docs/stubs/en/flowing/*.pyi` (for example, `https://raw.githubusercontent.com/Nyanifold/flowing/main/docs/stubs/en/flowing/runtime.pyi`) and rendered in the English API reference on [ReadTheDocs](https://flowing-agent.readthedocs.io/en/).

### 4.2 Python Commands to Print Module & Class Docstrings

In any Python environment where `flowing-agent` is installed, run the following commands to print the full docstrings (or use `python -m pydoc <target>` for full class/method help):

#### Top-Level Entry & Runtime

```bash
# Top-level exports and package contract
python -c "import inspect, flowing; print(inspect.getdoc(flowing))"

# Runtime assembly, lifecycle, resources, and plugin installation
python -c "import inspect, flowing.runtime; print(inspect.getdoc(flowing.runtime)); print('\n---\n'); print(inspect.getdoc(flowing.Runtime))"
```

#### Agent Execution, Messages, Context & Persistence

```bash
# Agent execution model, TurnContext, and TurnResult
python -c "import inspect, flowing.agent; print(inspect.getdoc(flowing.agent)); print('\n---\n'); print(inspect.getdoc(flowing.Agent))"

# Message model and message tree (Message / MessageChain / MessageQueue)
python -c "import inspect, flowing.message; print(inspect.getdoc(flowing.message)); print('\n---\n'); print(inspect.getdoc(flowing.Message))"

# Dynamic context assembly and prompt layers
python -c "import inspect, flowing.context; print(inspect.getdoc(flowing.context)); print('\n---\n'); print(inspect.getdoc(flowing.Context))"

# Persistent state and message-tree persistence contract
python -c "import inspect, flowing.persistence; print(inspect.getdoc(flowing.persistence))"
```

#### Hooks, Dependency Injection & Errors

```bash
# Instance-level hook registry, core hook points, and @on decorator
python -c "import inspect, flowing.hooks; print(inspect.getdoc(flowing.hooks)); print('\n---\n'); print(inspect.getdoc(flowing.HookRegistry))"

# Scoped Provide / Inject lookup
python -c "import inspect, flowing.provide; print(inspect.getdoc(flowing.provide))"

# Framework error hierarchy and Intercepted control flow
python -c "import inspect, flowing.errors; print(inspect.getdoc(flowing.errors))"
```

#### Tools, Subagents & Built-ins

```bash
# Three-layer tool model, @flowing_tool, and ToolRegistry
python -c "import inspect, flowing.tool; print(inspect.getdoc(flowing.tool))"

# Subagent entry, invocation, and result contracts
python -c "import inspect, flowing.subagents; print(inspect.getdoc(flowing.subagents))"

# Built-in tools and standard subagents in the builtin:: namespace (e.g., ExploreAgent)
python -c "import inspect, flowing.builtins; print(inspect.getdoc(flowing.builtins))"
```

#### Built-in Composables & Plugins

```bash
# Composable overview and conventions
python -c "import inspect, flowing.composables; print(inspect.getdoc(flowing.composables))"

# Inspect a specific composable's registration manifest and behavior (replace module: retry / compact / reminder / prompt_until / validate)
python -c "import inspect, flowing.composables.retry; print(inspect.getdoc(flowing.composables.retry))"

# Plugin base class and global plugin conventions
python -c "import inspect, flowing.plugins; print(inspect.getdoc(flowing.plugins)); print('\n---\n'); print(inspect.getdoc(flowing.Plugin))"

# Inspect a specific built-in plugin (replace subpackage: skills / peers / comm / cron / workflow / clipboard)
python -c "import inspect, flowing.plugins.skills; print(inspect.getdoc(flowing.plugins.skills))"
```

#### Models, Providers & Configuration

```bash
# ModelConfig and model resolution
python -c "import inspect, flowing.model; print(inspect.getdoc(flowing.model))"

# Provider interface and response models
python -c "import inspect, flowing.providers; print(inspect.getdoc(flowing.providers))"

# Configuration sources and namespace management
python -c "import inspect, flowing.configuration; print(inspect.getdoc(flowing.configuration))"
```

To browse a class and all of its methods interactively, run:

```bash
python -m pydoc flowing.agent.Agent
```

---

## 5. Quick Checklist Before Writing or Modifying Code

1. **Verify the Runtime Entry**: Use `flowing.launch()` (or `flowing run`) for standalone projects, or `Runtime(project_root=...)` when embedding into a host app; never call bare `Runtime()` without context.
2. **Verify Two-Layer Enablement**: Install required plugins via `runtime.install(...)` first, then enable instance-level features via `use_xxx(self, ...)` in `setup()`.
3. **Verify LLM Visibility**: Ensure every required tool or subagent is explicitly declared in the agent's `.fya` `tools:` / `subagents:` (or bound programmatically).
4. **Separate Durable State from Transient State**: Register cross-restart data with `agent.state.register(...)`, and keep hook registrations and transient members inside re-entrant `setup()`.
5. **Check the Authoritative Spec**: When unsure about parameters, hook points, or error semantics, consult the corresponding `flowing-ref` document or run the Python docstring commands in Section 4 rather than guessing.
