# Flowing Core Concepts and Application Development

Flowing hosts Agents inside Python applications. The application creates a Runtime, loads reusable Agent definitions, retrieves live instances, and connects them to domain processes through messages, methods, attributes, and hooks. The runtime manages Agent message history and persistent state; application code and extensions assemble policies such as retries, compaction, and interaction protocols.

This reference follows the process of building an application: write definitions, understand execution, assemble the runtime environment, select extensions, and connect the pieces into a complete application.

| Chapter | Main topics |
|---|---|
| [01. Core Objects, Model Configuration, and `.fya` Authoring](01-core-objects-models-and-fya.md) | Provider, Model, CLI and environment configuration; Agent definitions, parameters, methods, templates, and capability bindings |
| [02. Agent Execution, Context, State, and Hooks](02-agent-execution-context-state-and-hooks.md) | Messages and turns, results, context evaluation, persistent state, execution hooks, and control semantics |
| [03. Runtime: Project Assembly, Agent Management, and Shared Resources](03-runtime-agent-management-and-resources.md) | Project directories, type loading, creation and recovery, lifecycle, Resource, Provide/Inject, and configuration APIs |
| [04. Extending Capabilities](04-extending-capabilities.md) | Tool definitions and capability bindings, instance behavior through Composables, and Plugin installation and lifecycle |
| [05. Built-in Composables and Plugins](05-built-in-composables-and-plugins.md) | Behavior, design choices, and extension points in seven built-in Composables and six Plugins |
| [06. Building Complete Agent Applications](06-agent-applications-and-collaboration.md) | A complete support application, two-way application interaction, instance reuse, collaboration, and verification |

## Project designs suited to Flowing

Flowing is particularly suited to projects whose application runs primarily in Python and whose Agents work on identifiable domain objects or ongoing tasks. Such Agents need model reasoning alongside their own methods, working state, and execution rules. The host needs access to a live instance while work proceeds, to connect application services or adjust subsequent behavior in response to domain events.

For example, a document review program can create an Agent for each document, record the revision it has checked, and request another review when that revision changes. A ticket system can reuse one support definition for independent ticket instances. A development tool can connect workspace state, approvals, and interface events to Agent execution. The interface can be a website, editor, background task, or command line; message input is one way to connect it.

A common organization is:

```text
Python application
├── Domain data and services: documents, orders, knowledge, notifications, UI
├── Runtime: definition loading, instance management, shared resources
│   ├── support.fya → ticket-42
│   ├── support.fya → ticket-43
│   └── reviewer.fya → reviewer
└── Application flow: messages, methods, results, sequencing, concurrency
```

A role's instructions, capability choices, local methods, and behavioral assembly live together in its definition. Shared operations belong in Tools, shared behavior can be extracted into Composables, task guidance can live in Skills, and the application manages domain data and external services. The definition shows which capabilities and rules the Agent adopts, while shared implementations have their own maintenance boundaries.

Built-in extensions can be used directly or studied as examples for writing extensions. They make specific policy choices; applications can extend them to cover their own requirements.

Agent ownership governs lifecycle and dependency lookup. Collaboration follows application needs: Python can drive fixed steps, a bound subagent tool can let the model choose delegation, and Peers can connect independent roles. Applications use the parts they need.

## Example projects and code

The {ref}`support project <support-project>` in Chapter 06 supplies complete definitions, tools, application services, and host code. Standalone snippets identify their enclosing object or function. Complete files and implementations are embedded directly in Markdown; companion source files support execution and verification.

Prompts, logs, error messages, explanations, and comments in this English version are in English. Actual model wording varies, so verification focuses on tool calls, state, result structure, and application events. Configuration files contain credential references; the runtime environment supplies credential values.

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
