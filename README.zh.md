<p align="center">
  <img src="assets/flowing-title.svg" alt="Flowing" width="600">
</p>

<p align="center">
  <a href="https://flowing-agent.readthedocs.io/zh_CN/index.html"><img src="https://img.shields.io/readthedocs/flowing-agent/latest" alt="文档"></a>
  <a href="https://pypi.org/project/flowing-agent/"><img src="https://img.shields.io/pypi/v/flowing-agent?cacheSeconds=300" alt="PyPI 版本"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="License: MIT"></a>
</p>

<p align="center">
  <a href="README.md"><strong>English</strong></a> | <strong>中文</strong>
</p>

<p align="center">
  <a href="#安装">安装</a> ·
  <a href="#示例">示例</a> ·
  <a href="#能力与扩展">能力与扩展</a> ·
  <a href="#文档与-llm-指南">文档</a> ·
  <a href="llms.zh.md">LLM 指南</a>
</p>

**Flowing** 是一个面向复杂交互的轻量级 Python Agent 运行时框架。核心只负责消息流转、错误分类、钩子分发与持久化；重试、压缩、审批等策略都以 Composable 或插件形式按需挂载。

它把单个 Agent 的完整定义放在一份 `.fya` 文件里，把多个 Agent 的托管与组织交给可嵌入的 `Runtime`。编排逻辑直接用普通 Python 编写。

![Flowing 系统架构与运行机制](assets/flowing-architecture.svg)

## 核心特性

- **一份 `.fya` 说清一个 Agent**：描述、模型标签、系统提示词、工具与子 Agent 绑定、依赖注入、`setup()`、钩子和 Composable 调用都集中在同一个文件里。审阅或改动时不必在多个文件间来回翻；注册了工具或子 Agent 也不代表模型可见，绑定和可见性逐条写明。
- **可嵌入的 Runtime**：`Runtime` 是普通 Python 对象，可嵌入任意宿主进程，负责挂载、按 ID 取用、恢复、销毁和归档多个 Agent。数据库连接、索引等共享资源挂在 Runtime 上，按作用域注入任意深度的 Agent。
- **业务状态与钩子写在 Agent 内部**：Agent 可以自由定义属性、持久状态和运行逻辑。钩子挂载在消息循环的关键时点（生命周期、回合、消息、模型调用、工具执行、子 Agent），除了放行、拦截或改写对象，还可以读写属性、更新状态、记录审计、查询缓存或调用外部服务。
- **策略按需挂载，不绑死核心**：插件打包跨项目复用的能力；Composable 是作用于单个 Agent 的普通函数，可以带不同参数复用或叠加。内置策略都只是可读的参考实现，你可以照抄、改写，或者直接不用。
- **消息与状态自动持久化**：消息与状态自动落盘（默认 json/jsonl，后端可替换），进程重启后经重放恢复。历史采用消息树结构，移动游标即可开出平行分支，并支持插入、分支、删除、改写、重挂等细粒度编辑。
- **内置运行与调试入口**：自带一次性 CLI、REPL、调试 REPL、HTTP API、Web 前端与冒烟测试命令。即使还没写自己的前端，也能直接运行、演示和排查项目。

## 安装

```bash
pip install flowing-agent
```

## 示例

下面把两个玩家 Agent 嵌入普通 Python 程序：它们各自返回结构化的产量选择，宿主并发查询两者并计算收益。规则刻意保持简单，用来展示 Flowing 的几个核心用法。

新建项目目录，放入 `player.fya`、`main.py` 和 `model-tags.yaml`。

**`player.fya`**：一个可复用的玩家定义，把提示词、输出契约、启动逻辑、实例属性、钩子和 Composable 放在一起。

```python
description: "A player in a two-player Production Competition Game."
model_tag: default        # 只写逻辑标签，不绑定具体 Provider 或凭证
output:                   # 结构化输出契约，供校验 Composable 复用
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
    # 按需挂载策略：可重试错误退避重发、输出不合规时 steer 引导修正
    use_retry(self)
    use_validate_turn_result(self, on_fail="steer", max_retries=2)

    # 每个挂载实例拥有独立的属性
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

    # 实例级钩子：只在当前 Agent 的消息入队时触发
    self.hooks.on_enqueue(log_request)
```

**`main.py`**：把同一份定义挂载两次，在普通 Python 里并发调用并直接读写实例属性。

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
    # 同一份 .fya 挂载为两个独立实例，传入各自的初始化参数
    await runtime.mount("@/player.fya", agent_id="player-a", player="A")
    await runtime.mount("@/player.fya", agent_id="player-b", player="B")
    return runtime


if __name__ == "__main__":
    async def _run():
        # launch() 执行 main() 并返回 Runtime，此后由宿主完全接管
        runtime = await launch(str(Path(__file__).resolve().parent))
        try:
            a = await runtime.get_agent("player-a", strict=True)
            b = await runtime.get_agent("player-b", strict=True)
            # 直接用普通 Python 做并发编排
            result_a, result_b = await asyncio.gather(
                a.query("Choose your production quantity: 3 or 4."),
                b.query("Choose your production quantity: 3 or 4."),
            )
            q_a = json.loads(result_a.final_text)["quantity"]
            q_b = json.loads(result_b.final_text)["quantity"]
            profit_a, profit_b = payoff(q_a, q_b)

            # 宿主可直接读写运行中 Agent 的实例属性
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
<summary>首次运行前：配置 <code>luna</code> Model 与凭证（展开查看）</summary>

`default` 会按 `model-tags.yaml` → 共享 `models.yaml` → 共享 `providers.yaml` 的链路解析（共享配置默认位于 `~/.flowing`）：

```console
export OPENROUTER_API_KEY='<your key>'

# 添加 Provider（api_key 填 env.OPENROUTER_API_KEY，只存引用）
flowing-config providers add

# 添加名为 luna 的 Model 条目（选择 openrouter 与目标模型 ID，如 openai/gpt-6-luna）
flowing-config models add
```

完整交互提示见 [Hello Flowing 配置说明](examples/hello-flowing/README.md#configure-the-luna-model) 或 [Guessing Game 配置说明](examples/guessing-game/README.md#configure-the-luna-model)。

</details>

**`model-tags.yaml`**：配置好 `luna` 后，在项目里只需把逻辑标签 `default` 映射到它（无需写入 Provider 或凭证）。

```yaml
tags:
  default: luna
```

在项目目录运行：

```console
$ export OPENROUTER_API_KEY='<your key>'
$ python main.py
[player-a] player=A requests=1
[player-b] player=B requests=1
Player A: quantity=4, profit=16
Player B: quantity=4, profit=16
Joint profit: 32
```

这个短示例直接对应了 Flowing 的几个核心设计：

- **声明自包含**：`player.fya` 同时定义输出契约、系统提示词、策略挂载（`use_retry`、`use_validate_turn_result`）与实例钩子（`on_enqueue`）。
- **实例隔离**：同一份定义挂载出 `player-a` 与 `player-b`，各自拥有独立的 `player`、`requests`、钩子与消息历史。
- **普通 Python 编排**：`main()` 组装并返回 `Runtime`，宿主直接用 `get_agent()`、`asyncio.gather()` 和常规属性读写驱动协作。

不写宿主代码时，同一个项目也可以直接用 CLI 跑起来调试：

```console
flowing repl .   # 交互式 REPL；也支持 run / cli / repl-debug / serve / web / test / compile
```

> 模型的具体选择会随运行变化。完整分步说明见 [examples/product-competition-game/](examples/product-competition-game/)。

### 更多示例

[examples/](examples/) 按复杂度递增提供三个项目：

1. [Hello Flowing](examples/hello-flowing/)：项目装配、参数注入、`setup()` 与持久化；
2. [Guessing Game](examples/guessing-game/)：插件、Peer 消息与彼此独立的 Agent 历史；
3. [Production Competition Game](examples/product-competition-game/)：可复用声明与普通 Python 多智能体编排。

## 能力与扩展

- **工具与能力绑定**：在 `tools:` 中声明内置工具、MCP 服务，或把 shell 命令与 HTTP 接口声明为工具；自定义逻辑用 `ScriptTool` 实现。
- **多智能体协作**：在 `subagents:` 声明子 Agent 类型后，由模型按自动生成的目录路由委派；也可以用 Python 直接创建并并发执行，或通过 `PeersPlugin` 按 `peers:` 目录做定向消息交互。
- **宿主嵌入与介入**：宿主持有 `launch()` 返回的 `Runtime`，输入走 `query` / `message` / `steer`，输出与审批通过钩子订阅。
- **CLI 运行模式**：`flowing <subcommand> [<path>]` 提供 `run`、`repl`、`cli`、`repl-debug`、`serve`、`web`、`test`、`compile` 八个子命令，同一份项目无需改动即可切换运行形态。

<details>
<summary>展开查看随包内置的插件与 Composable</summary>

所有内置插件与 Composable 默认**均不启用**。插件通过 `runtime.install()` 注册 Runtime 级能力；若提供配套 `use_xxx(self)`，再在目标 Agent 的 `setup()` 中启用并显式绑定所需工具。独立 Composable 直接在 `setup()` 中调用，可叠加，也可复制改写为项目自有策略。

| 插件 | 作用 |
| --- | --- |
| `skills` | 按名加载提示词段：`skills:` 声明目录，模型经 `skill-load` 工具按需加载指南。 |
| `comm` | 进程内通信总线：提供点对点信号（`send` / `request` / `reply`）与发布-订阅事件（`publish` / `subscribe`）。 |
| `peers` | 同一 Runtime 内的定向交互：注册 `query-peer` / `message-peer` / `steer-peer`，受 `peers:` 目录约束。 |
| `cron` | 逐 Agent 定时任务：模型经 `schedule-cron` / `manage-cron` 调度，到点经 `on_cron_trigger` 钩子投递。 |
| `workflow` | 规则性编排：继承 `Workflow` 用 Python 写出分支、循环与并发步骤，经 `run-workflow` 工具按路径启动。 |
| `clipboard` | 文件区段的剪切 / 复制 / 粘贴（`clipboard-cut` / `clipboard-copy` / `clipboard-paste`）。 |

| Composable | 作用 |
| --- | --- |
| `use_retry` | 可重试的 LLM 调用失败时按退避策略重发，直到成功或达到上限。 |
| `use_compact` | 请求后触发：上下文超阈值时生成交接摘要并开新链。 |
| `use_auto_compact` | 请求前触发：保留链头与链尾消息，将中段压缩为一条消息后发请求。 |
| `use_system_reminder` | 每个逻辑回合前注入系统提醒（时间、目录、任务状态等），随批次持久化。 |
| `use_prompt_until` | 回合收尾运行断言；未通过时用 steer 导向下一回合继续。 |
| `use_validate_turn_result` | 按显式 schema 或 `output` 校验最终回复 JSON；支持同回合 steer 修复、告警或抛错。 |
| `use_validate_enqueued_message` | 按 kind、source 或谓词过滤入站消息并校验 schema；不合规时拒绝入队、告警或抛错。 |

</details>

## 文档与 LLM 指南

- **刚接触 Agent 开发**：[入门教程](https://flowing-agent.readthedocs.io/zh_CN/beginner-tutorial/)
- **系统学习机制与运维**：[详细教程](https://flowing-agent.readthedocs.io/zh_CN/tutorial/)
- **开发时快速查阅概念与扩展**：[精简参考（flowing-ref）](https://flowing-agent.readthedocs.io/zh_CN/flowing-ref/)
- **查模块与签名**：[API 参考](https://flowing-agent.readthedocs.io/zh_CN/api.html)
- **让其他 LLM 使用本库**：[llms.zh.md](llms.zh.md)（核心约定、在线参考索引与 docstring 查询指令）

## 项目说明

- 0.x 阶段仍可能有非兼容更新；每次此类更新都会附带详尽的更新日志并说明迁移方式，见 [changelogs/](changelogs/)。
- 本项目在开发过程中高度依赖 AI 辅助生成，使用了来自不同提供商、不同能力强度的模型。受个人精力所限，作者未能逐行检查全部代码；若你发现实现与文档（docstring、教程）之间存在分歧，欢迎提交 issue 指正。

## License

[MIT](LICENSE) © 2026 Nyanifold

---

<p align="center">
  <img src="assets/oh-wishes.svg" alt="Oh wishes... I beg you coalesce!">
</p>
