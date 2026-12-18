# 01. Core Objects, Model Configuration, and `.fya` Authoring

A Flowing application connects two kinds of code. Agent definitions describe roles, capabilities, and local behavior; a Python entry point assembles those definitions into running objects. Understanding the objects, configuring their models, and writing their definitions connects file declarations to execution.

## Definitions, instances, and the runtime environment

| Object | Responsibility |
|---|---|
| Agent definition | A reusable role definition containing prompts, capability bindings, parameters, methods, and initialization logic; written as `.fya` or a Python subclass |
| Agent instance | A running object with its own message queue, worker loop, message history, state, and hooks; the host can call its methods directly |
| Runtime | Hosts a Flowing project's instances and shared capabilities, managing creation, lookup, recovery, resources, and shutdown |
| Tool | An executable operation that multiple Agents can use through different bindings |
| Provider | The execution adapter for a model API, handling requests, responses, streaming output, and protocol mapping |
| Model | The configuration needed to select and call a model, including its Provider entry, API model ID, and call parameters |

For example, one `support.fya` definition can be mounted as `ticket-42` and `ticket-43`. They share the role definition but have separate initialization arguments, histories, persistent state, and hook registries. Assigning an ordinary attribute on one instance does not assign it on the other.

## Provider, Model, and model_tag

Model access has three configuration layers:

```text
Agent.model_tag
    → tag mapping in model-tags.yaml
    → Model entry in models.yaml
    → Provider entry in providers.yaml
    → adapter and remote API
```

The example uses the OpenRouter adapter. `reference-provider` and `reference-model` are application-chosen entry names; replace `<your-api-model-id>` with an actual model ID supported by the service.

`providers.yaml`:

```yaml
reference-provider:
  adapter: openrouter
  api_key: "{{env.OPENROUTER_API_KEY}}"
```

`models.yaml`:

```yaml
reference-model:
  provider: reference-provider
  model: <your-api-model-id>
```

`model-tags.yaml`:

```yaml
tags:
  default: reference-model
```

`adapter` selects the protocol adapter, `provider` selects an access identity, and `model` is the model ID sent to that service. `model_tag: default` is the Agent's logical choice, allowing several roles to share a mapping. A tag maps to one Model entry. An undefined tag falls back to `default`; an unavailable `default` raises an error.

Model entries can also declare temperature, context window size, and adapter-supported extension parameters. The API determines which parameters it accepts. Set framework observation fields such as `context_window` to match the actual model.

## Creating configuration with the CLI

After installing the project dependencies, use `flowing-config` for configuration and `flowing` for framework entry points:

```console
uv sync
uv run flowing-config providers add
uv run flowing-config models add
```

Press Enter at the Provider path prompt to use the default user-level file. Enter `reference-provider` as the entry name and choose the `openrouter` adapter. Because `openrouter` supports both API keys and OAuth sign-in, the tool first asks for the authentication method (press Enter or enter `1` for API key), then enter `env.OPENROUTER_API_KEY` for the API key; the tool saves it as an environment-variable reference. You can accept the adapter's default endpoint or supply your own access endpoint, and press Enter to skip optional fields such as `app_url` or `app_title`. Writing or updating `providers.yaml` through `flowing-config` enforces `0600` permissions automatically, and `flowing-config providers list` masks literal secrets in the middle (for example, `sk-a****wxyz`).

For adapters that support OAuth subscription sign-in (such as `anthropic`, `openai-codex`, `github-copilot`, `kimi-coding`, or `openrouter`), select `2` (OAuth) at the authentication prompt. The entry stores `auth: {type: oauth, slot: <name>}` in `providers.yaml`, while the token payload is stored separately in `$FLOWING_CONFIG_HOME/credentials/<slot>.json` (`0600`). If no credential exists for that slot yet, `providers add` starts the login prompt automatically (leave the access token blank to skip); you can also sign in or out later:

```console
flowing-config providers login [slot]
flowing-config providers logout [slot]
```

When adding the Model, name it `reference-model`, reference `reference-provider`, and supply the actual API model ID. The tool prompts for `context_window` and `max_output_tokens`, then prioritizes provider-recommended parameters (such as `reasoning_effort` or `reasoning.effort`, with `extra_body` last; legacy `thinking_budget` is prompted afterwards only for protocols that consume it). Optional fields can be skipped with Enter, and extension fields can still be entered as required by the service. These commands show the available options:

```console
flowing-config providers --help
flowing-config models --help
```

Save the tag mapping above as `model-tags.yaml` in the user configuration directory. The minimal project uses these three user-level files, so it does not need a second set of identically named files in its project directory.

## Environment variables and configuration sources

The default configuration directory is `~/.flowing`. Each path variable controls its own file:

| Environment variable | Purpose |
|---|---|
| `FLOWING_CONFIG_HOME` | User configuration directory; defaults to `~/.flowing` |
| `FLOWING_PROVIDERS_PATH` | Path to `providers.yaml` |
| `FLOWING_MODELS_PATH` | Path to `models.yaml` |
| `FLOWING_MODEL_TAGS` | Path to `model-tags.yaml` |
| Credential variables such as `OPENROUTER_API_KEY` | Read by configuration references such as `{{env.X}}` |

For example, set these in the shell that starts the application:

```bash
export OPENROUTER_API_KEY='<your key>'
export FLOWING_CONFIG_HOME="$HOME/.flowing"
```

An individual path variable overrides the default path derived from the configuration directory. `FLOWING_MODEL_TAGS` has no `_PATH` suffix. Environment references are substituted recursively when Provider entries load (including nested mappings and lists such as `headers`). A missing variable becomes an empty string with a warning, while other entries continue loading. Calling the entry with missing credentials may then produce an authentication error. OAuth slot tokens are stored under `$FLOWING_CONFIG_HOME/credentials/<slot>.json` (`0600`) rather than inside `providers.yaml`.

The configuration source and its contents have separate roles. Environment variables select files; entries in those files define access identities, models, and tags. Runtime can also select these sources for a project through its {ref}`configuration setters <runtime-model-settings>`.

## An Agent definition with its own method

`root.fya`:

```text
description: "An assistant with a configurable presentation style."
model_tag: default
---
$system_prompt:
You are helping {{name}}.
Use the {{style}} presentation style.
---
$script:
def set_style(self, style: str):
    self.style = style


async def setup(self, name: str):
    self.name = name
    self.style = "concise"
```

A `.fya` file combines configuration mappings, text blocks, and Python scripts. Functions with `self` in `$script` become Agent instance methods. `setup()` receives creation arguments and assembles attributes and behavior on this instance. `set_style()` is an application method supplied by this definition, not a built-in framework API. After retrieving this role's object, the host can call `agent.set_style("detailed")`. Templates read instance attributes during context assembly, so subsequent requests use the updated `style`.

These names have different roles:

| Name | Meaning |
|---|---|
| Definition name inferred from `root.fya` | The Agent type's identity; an optional `name` field asserts consistency |
| `agent_id="assistant"` | One concrete instance's identity in the Runtime |
| An `as` alias for a tool or subagent | The capability name presented to the model by this Agent |
| `model_tag` | A logical label in the model configuration |

### A minimal project entry point and caller

Place `root.fya` and the following two Python files in one directory. `main.py` creates the Runtime and mounts the instance:

```python
from flowing import Runtime


async def main(name: str = "Reader") -> Runtime:
    runtime = Runtime(persist_dir="@/.flowing")
    await runtime.mount("@/root.fya", agent_id="assistant", name=name)
    return runtime
```

In a path, `@/` denotes the current Flowing project directory, as in `@/root.fya`. See {ref}`Flowing projects and project directories <flowing-project-directory>` for how that directory is determined.

`host.py` is a Python program that calls the project:

```python
import asyncio
from pathlib import Path
from flowing import launch


async def run():
    runtime = await launch(str(Path(__file__).resolve().parent), name="Reader")
    try:
        agent = await runtime.get_agent("assistant", strict=True)
        agent.set_style("detailed")
        result = await agent.query("Explain what you can help with.")
        if result.status != "completed":
            raise RuntimeError(f"Agent turn ended with {result.status}")
        print(result.final_text)
    finally:
        await runtime.shutdown()


asyncio.run(run())
```

Set the credential and run `python host.py` to verify model access and this definition. The host can put the same calls inside a service request, editor operation, or background task.

## Sections, body text, and named blocks

A standalone `---` at column zero separates sections. A file can begin with `---`. Multiple YAML mappings are combined in order, and duplicate top-level fields raise an error. Ordinary body text is distinguished from YAML configuration:

```text
description: "A document reviewer."
model_tag: default
---
Read the supplied document and report concrete issues.
---
$script:
async def setup(self):
    self.revision = 0
```

The body without a header becomes the Agent's `system_prompt`. You can instead use an explicit `$system_prompt:` block, as in the earlier definition. Two concrete values cannot declare the same prompt. Named blocks such as `$description:` suit longer text.

A named block starts with `$<field-path>:` immediately after a separator. A bare `$script:` inside body text does not open a script block by itself. Code fences at column zero protect separators and pseudo-headers within text; close the fences fully. Script boundaries follow Python tokenization, preserving separators inside triple-quoted strings, brackets, and continuations.

`_` denotes the pending value `PENDING`, which named blocks or initialization can supply; `null` is an actual `None`. To preserve the literal string `_`, use the Parsable literal form `$"_"`.

## Parameters, fields, and scripts

`args` can declare creation parameters explicitly:

```yaml
args:
  ticket_id: {type: string, description: "Ticket identifier."}
  locale: {type: string, default: en}
```

They can also be inferred from the annotations and defaults of `setup(self, ticket_id: str, locale: str = "en")`. When both are present, `setup()` parameters must have corresponding fields in `args`. Creation arguments are saved in the instance identity record and must be JSON-serializable. Supply application services through resources or dependency injection.

Imports and module-level helpers remain at module scope; methods with `self` belong to the Agent. Assign instance attributes through `self.xxx` in `setup()` or runtime methods. `setup()` runs on initial creation and whenever recovery constructs a new object. Its purpose is object assembly, not a guarantee that business preparation runs only once. Register persistent defaults with `self.state.register()`. For one-time business initialization, explicitly check a recoverable marker or application-owned record. Ordinary assignments suit rebuilding temporary attributes.

Reserved framework fields include `description`, `system_prompt`, `model_tag`, `args`, `tools`, and `subagents`. Applications can declare fields such as `output`, `skills`, and `search_limit`. The consuming code determines their behavior: an output-validation Composable can read `output`, the Skills extension can read `skills`, and a custom rule can read its own fields.

## Selecting a role's capabilities

Lists select existing tools and subagent types:

```yaml
tools:
  - read
  - subagent-invoke
  - ./tools/search.fya
subagents:
  - ./reviewer.fya
```

A normal reference uses the name, parameter declarations, and defaults supplied by the referenced definition. It does not need to repeat parameters. `subagents` selects types; instances appear when they are created or invoked.

A binding can express differences needed by this role. [Extending Capabilities](04-extending-capabilities.md) explains tool definitions, `args` overrides in bindings, and how Composables and Plugins organize shared capabilities.

## Strings, templates, and file references

Within an ordinary string, `{{name}}` or `{{ self.name }}` reads the current Agent when evaluated. A complete expression can return a native value; prompt text must ultimately evaluate to a string. File references use a `$` prefix, such as `system_prompt: $./prompts/support.md`. `./` and `../` resolve from the directory containing the current `.fya` file; `@/` resolves from the Flowing project directory. `$"..."` preserves literal content without further evaluation.

The framework evaluates prompts and capability bindings when consuming them. Application code or extensions determine when to evaluate custom fields. Code holding a Parsable object can call `resolve(agent)` explicitly to obtain its value in the current context.

A usable definition has valid sections, creation arguments consistent with its initialization signature, resolvable references, registered or loadable capabilities, and template attributes available at evaluation time. Keeping capability choices, local methods, and behavioral assembly together makes these relationships explicit.
