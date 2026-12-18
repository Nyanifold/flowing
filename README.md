<p align="center">
  <img src="assets/flowing-title.svg" alt="Flowing" width="600">
</p>

<p align="center">
  <a href="https://flowing-agent.readthedocs.io/en/index.html"><img src="https://img.shields.io/readthedocs/flowing-agent/latest" alt="Documentation"></a>
  <a href="https://pypi.org/project/flowing-agent/"><img src="https://img.shields.io/pypi/v/flowing-agent?cacheSeconds=300" alt="PyPI version"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="License: MIT"></a>
</p>

<p align="center">
  <strong>English</strong> | <a href="README.zh.md"><strong>中文</strong></a>
</p>

<p align="center">
  <a href="#installation">Install</a> ·
  <a href="#example">Example</a> ·
  <a href="#capabilities--extensions">Extensions</a> ·
  <a href="#documentation--llm-guide">Docs</a> ·
  <a href="llms.en.md">LLM Guide</a>
</p>

**Flowing** is a lightweight, extensible Python agent runtime for complex interactions. The core handles only message flow, error classification, hook dispatch, and persistence. Policies like retries, compaction, and approvals are mounted on demand as composables or plugins.

Each agent lives in a single `.fya` file, while an embeddable `Runtime` hosts and organizes multiple agents. Orchestration is written directly in plain Python.

![Flowing architecture and runtime mechanics](assets/flowing-architecture.en.svg)

## Highlights

- **One `.fya` file per agent**: description, model tag, system prompt, tool and subagent bindings, injected dependencies, `setup()`, hooks, and composable calls all live together. You don't have to jump across wiring files to review or change an agent—and registering a tool or subagent never exposes it to the model unless explicitly bound.
- **An embeddable runtime**: `Runtime` is an ordinary Python object that fits inside any host process. It mounts, retrieves by ID, recovers, destroys, and archives agents. Shared resources such as database connections or indexes are provided on the runtime and injected into agents at any depth.
- **State and hooks inside the agent**: agents define their own attributes, persistent state, and methods. Hooks attach to points across the message loop (lifecycle, turns, messages, model calls, tool execution, subagents). Beyond accepting, intercepting, or rewriting objects, they can read and write attributes, update state, log audits, query caches, or call external services.
- **Opt-in policies**: plugins package reusable capabilities across projects; composables are plain functions that attach policy to a single agent and stack freely. Built-in extensions are readable reference implementations—copy them, modify them, or leave them off.
- **Automatic persistence and tree history**: messages and state persist automatically (json/jsonl by default, replaceable backend) and rebuild by replay after a restart. History is a message tree: moving the cursor opens a parallel branch, and you can insert, branch, remove, update, or reparent individual messages.
- **Built-in CLI, HTTP API, and web UI**: run, demo, and test the same project with built-in entry points before building your own frontend.

## Installation

```bash
pip install flowing-agent
```

## Example

This example embeds two player agents in a plain Python program. Each player returns a structured production choice; the host queries both concurrently and calculates payoffs. The game rules stay minimal so the core Flowing patterns stand out.

Create a project directory with `player.fya`, `main.py`, and `model-tags.yaml`.

**`player.fya`**: one reusable agent definition keeping the prompt, output contract, setup logic, instance attributes, hooks, and composables together.

```python
description: "A player in a two-player Production Competition Game."
model_tag: default        # logical tag only; no provider or credentials here
output:                   # structured output contract reused by validation
  quantity:
    type: integer
    enum: [3, 4]
    description: "The quantity to produce."

---
$system_prompt:
You are Player {{player}} in a two-player Production Competition Game.

The selling price is 12 minus the combined production:
price = 12 - (your quantity + the other player's quantity).
Your profit = your quantity * price.

Choose the quantity that maximizes your own profit.
Return only a JSON object such as {"quantity": 3}.

---
$script:
from flowing.composables import use_retry
from flowing.composables.validate import use_validate_turn_result
from flowing.message import MessageKind


async def setup(self, player: str):
    # opt-in policies: backoff retries and steer-based JSON repair
    use_retry(self)
    use_validate_turn_result(self, on_fail="steer", max_retries=2)

    # isolated attributes owned by each mounted instance
    self.player = player
    self.requests = 0

    def log_request(agent, msg):
        if msg.kind is MessageKind.USER:
            agent.requests += 1
            print(
                f"[{agent.node_id}] "
                f"player={agent.player} requests={agent.requests}"
            )
        return msg

    # instance-local hook: runs only when this agent receives a message
    self.hooks.on_enqueue(log_request)
```

**`main.py`**: mount the same definition twice, query both concurrently, and update live instance attributes in plain Python.

```python
import asyncio
import json
from pathlib import Path

from flowing import Runtime, launch


def payoff(q_a: int, q_b: int) -> tuple[int, int]:
    price = 12 - q_a - q_b
    return q_a * price, q_b * price


async def main() -> Runtime:
    runtime = Runtime()
    runtime.set_model_tags("@/model-tags.yaml")
    # mount the same .fya as two independent instances with different args
    await runtime.mount("@/player.fya", agent_id="player-a", player="A")
    await runtime.mount("@/player.fya", agent_id="player-b", player="B")
    return runtime


if __name__ == "__main__":
    async def _run():
        # launch() runs main() and hands the Runtime back to the host
        runtime = await launch(str(Path(__file__).resolve().parent))
        try:
            a = await runtime.get_agent("player-a", strict=True)
            b = await runtime.get_agent("player-b", strict=True)
            # concurrent orchestration in plain Python
            result_a, result_b = await asyncio.gather(
                a.query("Choose your production quantity: 3 or 4."),
                b.query("Choose your production quantity: 3 or 4."),
            )
            q_a = json.loads(result_a.final_text)["quantity"]
            q_b = json.loads(result_b.final_text)["quantity"]
            profit_a, profit_b = payoff(q_a, q_b)

            # host reads and updates live agent attributes directly
            a.last_profit = profit_a
            b.last_profit = profit_b
            print(f"Player A: quantity={q_a}, profit={a.last_profit}")
            print(f"Player B: quantity={q_b}, profit={b.last_profit}")
            print(f"Joint profit: {profit_a + profit_b}")
        finally:
            await runtime.shutdown()

    asyncio.run(_run())
```

<details>
<summary>First-time setup: configure the <code>luna</code> model and credential</summary>

`default` resolves through `model-tags.yaml` → shared `models.yaml` → shared `providers.yaml` (shared config defaults to `~/.flowing`):

```console
export OPENROUTER_API_KEY='<your key>'

# Add a provider entry (use env.OPENROUTER_API_KEY so only a reference is stored)
flowing-config providers add

# Add a model entry named luna (select openrouter and a model ID such as openai/gpt-6-luna)
flowing-config models add
```

See the full walkthrough in [Hello Flowing](examples/hello-flowing/README.md#configure-the-luna-model) or [Guessing Game](examples/guessing-game/README.md#configure-the-luna-model).

</details>

**`model-tags.yaml`**: once `luna` is configured, map the project's logical `default` tag to it—no provider names or credentials needed inside the project.

```yaml
tags:
  default: luna
```

Run from the project directory:

```console
$ export OPENROUTER_API_KEY='<your key>'
$ python main.py
[player-a] player=A requests=1
[player-b] player=B requests=1
Player A: quantity=4, profit=16
Player B: quantity=4, profit=16
Joint profit: 32
```

What this example demonstrates:

- **Self-contained definition**: `player.fya` holds the output schema, prompt, policies (`use_retry`, `use_validate_turn_result`), and hook (`on_enqueue`) in one file.
- **Isolated live instances**: mounting the same definition twice yields independent `player`, `requests`, hooks, and message histories.
- **Plain Python orchestration**: `main()` returns a `Runtime`; the host calls `get_agent()`, runs `asyncio.gather()`, and updates instance attributes directly.

You can also run and inspect the same project directly from the CLI without writing host code:

```console
flowing repl .   # also available: run / cli / repl-debug / serve / web / test / compile
```

> Actual model choices vary between runs. See the [complete walkthrough](examples/product-competition-game/) for step-by-step details.

### More examples

The [examples/](examples/) directory progresses from basics to multi-agent orchestration:

1. [Hello Flowing](examples/hello-flowing/): project assembly, parameter injection, `setup()`, and persistence;
2. [Guessing Game](examples/guessing-game/): plugins, peer messaging, and isolated agent histories;
3. [Production Competition Game](examples/product-competition-game/): reusable definitions and plain Python orchestration.

## Capabilities & Extensions

- **Tools and bindings**: declare built-in tools, MCP servers, shell commands, or HTTP endpoints under `tools:`, or implement custom tools with `ScriptTool`.
- **Multi-agent collaboration**: declare subagent types under `subagents:` for catalog-based delegation, create and run subagents directly in Python, or enable `PeersPlugin` for directed messaging within one Runtime.
- **Host embedding and interception**: hold the `Runtime` returned by `launch()`, send input via `query` / `message` / `steer`, and subscribe to hooks for streaming, completion notices, or approvals.
- **CLI run modes**: `flowing <subcommand> [<path>]` ships eight subcommands—`run`, `repl`, `cli`, `repl-debug`, `serve`, `web`, `test`, and `compile`—to run the same project unchanged.

<details>
<summary>Show built-in plugins and composables</summary>

None of the built-in extensions are enabled by default. Plugins register Runtime-level capabilities via `runtime.install()`. When a plugin provides `use_xxx(self)`, call it inside the target agent's `setup()` and bind required tools explicitly. Standalone composables are plain `use_xxx(agent, ...)` functions that stack on one agent and can be copied and adapted as application code.

| Plugin | Purpose |
| --- | --- |
| `skills` | Load prompt sections by name: declare a catalog under `skills:`, and the model fetches details via `skill-load`. |
| `comm` | In-process communication bus with point-to-point signals (`send` / `request` / `reply`) and pub/sub events (`publish` / `subscribe`). |
| `peers` | Directed messaging between agents in one Runtime via `query-peer` / `message-peer` / `steer-peer`, scoped by `peers:`. |
| `cron` | Per-agent scheduled tasks managed via `schedule-cron` / `manage-cron`, delivered on the `on_cron_trigger` hook. |
| `workflow` | Rule-based orchestration: subclass `Workflow` in Python for branching, loops, and parallel steps; invoke via `run-workflow`. |
| `clipboard` | Cut, copy, and paste file ranges (`clipboard-cut` / `clipboard-copy` / `clipboard-paste`). |

| Composable | Purpose |
| --- | --- |
| `use_retry` | Retry retryable LLM failures with backoff up to a configured limit. |
| `use_compact` | After a request: summarize the conversation when context usage crosses a threshold and start a new chain. |
| `use_auto_compact` | Before a request: keep head and tail messages, compress the middle into one message, and resend. |
| `use_system_reminder` | Inject a persisted system reminder (time, directory, task state) before each logical turn. |
| `use_prompt_until` | Check an assertion at turn end; steer into another turn if it fails. |
| `use_validate_turn_result` | Validate the final reply as JSON against an explicit schema or `output`; steer repairs, warn, or raise. |
| `use_validate_enqueued_message` | Filter inbound messages by kind, source, or predicate and validate against a schema; reject, warn, or raise on failure. |

</details>

## Documentation & LLM Guide

- **New to building agents**: [Beginner tutorial](https://flowing-agent.readthedocs.io/en/beginner-tutorial/)
- **Deep dive into mechanics and ops**: [Detailed tutorial](https://flowing-agent.readthedocs.io/en/tutorial/)
- **Concise day-to-day reference**: [flowing-ref](https://flowing-agent.readthedocs.io/en/flowing-ref/)
- **Modules and signatures**: [API reference](https://flowing-agent.readthedocs.io/en/api.html)
- **Using Flowing from another LLM**: [llms.en.md](llms.en.md) (conventions, online reference index, and docstring inspection commands)

## Project notes

- Breaking changes may occur during the 0.x series. Each breaking release includes a detailed changelog with migration notes in [changelogs/](changelogs/).
- This project was developed with heavy reliance on AI assistance, using models from different providers at different capability levels. Limited by the author's available time, not every line of code has been individually reviewed; if you find any divergence between the implementation and the documentation (docstrings, tutorials), an issue is greatly appreciated.

## License

[MIT](LICENSE) © 2026 Nyanifold

---

<p align="center">
  <img src="assets/oh-wishes.svg" alt="Oh wishes... I beg you coalesce!">
</p>
