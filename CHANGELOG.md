# Changelog / 更新日志

本项目的全部重要变更记录于此。每个条目同步提供中英文内容。
All notable changes to this project are documented here. Each entry is bilingual (Chinese + English).

格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/)，版本号遵循 0.x 语义化约定：
修订号 = 兼容修复与内部完善；次版本号 = 新增能力或可能非兼容的修改。
各版本的逐项说明见 [`changelogs/`](changelogs/)；本文保留版本总览。
Change-by-change details for each version are in [`changelogs/`](changelogs/); this file remains the release overview.
每个发布版本使用一个 `changelogs/vX.Y.Z.md` 文件；改动逐项成章并同步中英文，每项写明用法。只有存在不兼容性时才补充迁移方法。
Each release has one `changelogs/vX.Y.Z.md` file. Give every change its own bilingual section and describe how to use it; include migration guidance only when a change is incompatible.

## [0.2.0] - 2027-01-01

### 中文

重构双平面多持久化后端架构（File v2 / SQLite WAL / PostgreSQL / Memory / Noop）并支持按 Agent 与状态袋异构路由及 `domain_id` 多域隔离；引入零持久化 IO 的 `Runtime` 构造、两阶段启停与 `Plugin.start()` 异步生命周期；统一 `AgentConfig` / `PersistencePolicy` 与异步命名状态袋；将 `LoggingPlugin` 正式毕业至 `flowing.plugins.logging` 并提供可插拔 `LogSink`（含 `DatabaseLogSink`）。

#### 新增

- 多持久化后端与异构策略：新增 `flowing.persistence` 子包，提供 `MessageStore` / `KvStore` / `PersistenceBackend` / `BackendRegistry` 契约，内置 `FilePersistenceBackend`、`SqlitePersistenceBackend`（零外部依赖 WAL 权威表）、`PostgresPersistenceBackend`（可选依赖 `flowing-agent[postgres]`，支持 `JSONB` / `TIMESTAMPTZ` / `table_prefix` / 可选 `flowing_message_events` 审计表）、`MemoryPersistenceBackend` 与 `NoopPersistenceBackend`；支持同一 `Runtime` 内按 Agent 与状态袋混配后端、多项目按 `domain_id` 共享数据库及 `list_messages(..., after_msg_id=...)` 游标分页。
- `AgentConfig` 与 `PersistencePolicy`：提供框架级配置值对象，统一 `mount` / `create_agent` / `recover_agent` / `create_subagent` / `Workflow.create_agent` 的持久化路由、`flush_mode` 与 `provides` 入口，支持 4 级配置继承与 `ephemeral=True` 临时智能体。
- `StateView` 隔离读与原位变异：`StateView.get(..., copy=True)` 返回隔离副本；`with state.mutate(key) as val:` 在单次提交内修改可变容器并在异常或并发冲突时丢弃。
- `Plugin.start(runtime)` 异步启动钩子与日志插件转正（可插拔 `LogSink`）：`Plugin` 新增与 `shutdown()` 对称的 `async def start(runtime)`；日志插件由 `flowing._unstable.logging` 毕业迁入 `flowing.plugins.logging`（原路径保留过渡再导出并触发 `DeprecationWarning`），公开 `LogRecord` / `LogSink` / `log_sink_key` 及 `FileLogSink` / `DatabaseLogSink` / `ConsoleLogSink` / `StdlibLogSink` / `CompositeLogSink`。

#### 变更

- 持久化包与底层契约重构（不兼容）：`flowing.persistence` 由单文件拆分为子包，移除 `RecordStore` / `FileRecordStore`、`meta.json` 及 `core["agents"]`/`session_dirs`；消息树、活动头指针与序号统一由 `MessageStore.commit(MessageTreeCommit)` 原子托管；File 后端启动时显式识别旧 v1 目录布局并抛出 `FormatVersionError`。
- `Runtime` 零持久化 IO 构造与两阶段启停（不兼容）：`Runtime.__init__` 不再执行持久化 IO，新增 `domain_id`、`await runtime.start()` / `async with Runtime(...)`、`set_domain_id` / `register_persistence_backend` / `set_pool_backend` 等启动前配置方法以及进程内 per-`agent_id` 生命周期互斥锁；`Runtime.install()` 须在 `start()` 之前调用（启动后调用抛 `RuntimeError`）；`launch()` 在复位 `@` 上下文前确保完成启动。
- 命名状态袋异步注册与配置收口（不兼容）：`Agent.register_state` 与 `Runtime.register_state` 改为 `async def` 并支持按袋指定 `backend`；`create_agent` 移除顶层 `session_dir` 参数，改为通过 `agent_config=AgentConfig(session_dir=...)` 传入；`Agent._session_dir` 类型变为 `Path | None`。
- 控制面与 `LoggingPlugin` 脱钩目录假设：`interfaces` 会话列表异步化并统一路由至 `MessageStore.stat()`；`LoggingPlugin` 经 `LogSink` 输出，不再要求 `agent._session_dir` 存在。

#### 修复

- `ProviderRegistry.aclose()` 改为逐实例隔离异常并尽力释放全部 Provider；File 后端原子替换增加 Windows `PermissionError` 有界退避重试；修复 `ephemeral` Agent 调用 `Agent.snapshot()` 因不在持久池中抛出 `KeyError` 的问题。

#### 文档

- 同步更新双语教程（`1-9` / `4-2` / `6-3`）、参考手册（`03-runtime-agent-management-and-resources`）、API 索引与 `docs/stubs/en/flowing/` 英文类型桩。

详细变更和用法见 [v0.2.0 详情](changelogs/v0.2.0.md)。

### English

Overhaul persistence into a dual-plane multi-backend architecture (File v2, SQLite WAL, PostgreSQL, Memory, and Noop) with per-agent and per-state-bag heterogeneous routing and `domain_id` multi-domain isolation; introduce zero-persistence-IO `Runtime.__init__`, two-stage lifecycle startup, and async `Plugin.start()`; unify `AgentConfig` / `PersistencePolicy` and async state bag registration; graduate `LoggingPlugin` into `flowing.plugins.logging` with pluggable `LogSink` targets including `DatabaseLogSink`.

#### Added

- Multi-backend & heterogeneous persistence: split `flowing.persistence` into a package with `MessageStore`, `KvStore`, `PersistenceBackend`, and `BackendRegistry`, shipping `FilePersistenceBackend`, `SqlitePersistenceBackend` (zero-dependency WAL authoritative tables), `PostgresPersistenceBackend` (optional `flowing-agent[postgres]` extra with `JSONB`, `TIMESTAMPTZ`, `table_prefix`, and optional `flowing_message_events` audit table), `MemoryPersistenceBackend`, and `NoopPersistenceBackend`; supports per-agent and per-state-bag backend routing, multi-project `domain_id` isolation on shared databases, and `list_messages(..., after_msg_id=...)` cursor pagination.
- `AgentConfig` and `PersistencePolicy`: unified framework-level configuration across `mount`, `create_agent`, `recover_agent`, `create_subagent`, and `Workflow.create_agent` with 4-level inheritance, `flush_mode`, `provides`, and `ephemeral=True` agents.
- `StateView` isolated reads and in-place mutation: added `StateView.get(..., copy=True)` and `with state.mutate(key) as val:` with per-key revision conflict detection and rollback on exception.
- `Plugin.start(runtime)` lifecycle hook and graduated `flowing.plugins.logging` with pluggable `LogSink`: added async `Plugin.start(runtime)` symmetric with `shutdown()`; graduated `LoggingPlugin` from `flowing._unstable.logging` to `flowing.plugins.logging` (keeping a deprecated transitional re-export), exposing `LogRecord`, `LogSink`, `log_sink_key`, and built-in `FileLogSink`, `DatabaseLogSink`, `ConsoleLogSink`, `StdlibLogSink`, and `CompositeLogSink`.

#### Changed

- Dual-plane persistence refactor (breaking): replaced `RecordStore` / `FileRecordStore`, per-directory `meta.json`, and `core["agents"]`/`session_dirs` with `MessageStore.commit(MessageTreeCommit)` (co-owning message tree, `current_head_id`, and `message_seq`) and `KvStore`; `FilePersistenceBackend` detects legacy v1 layouts on startup with `FormatVersionError`.
- Zero-persistence-IO `Runtime.__init__` and two-stage startup (breaking): `Runtime.__init__` performs no persistence I/O; added `domain_id`, `await runtime.start()` / `async with Runtime(...)`, pre-start backend configuration setters, and per-`agent_id` lifecycle locks; `Runtime.install()` must now be called before `start()` (raises `RuntimeError` after startup); `launch()` ensures `await runtime.start()` completes before resetting `@`.
- Async state bag registration and unified `agent_config` (breaking): converted `Agent.register_state` and `Runtime.register_state` to `async def` with per-bag `backend`; removed top-level `session_dir` from `create_agent` in favor of `agent_config=AgentConfig(session_dir=...)`; narrowed `Agent._session_dir` to `Path | None`.
- Decoupled interfaces and `LoggingPlugin` from `session_dir`: made interface agent listing asynchronous via `MessageStore.stat()` and routed `LoggingPlugin` through `LogSink` so non-file and ephemeral agents log cleanly.

#### Fixed

- Isolated per-provider failures in `ProviderRegistry.aclose()`; added bounded `PermissionError` retries to File backend atomic replacement on Windows; fixed `Agent.snapshot()` raising `KeyError` for ephemeral agents absent from the persistent pool.

#### Documentation

- Updated bilingual tutorials (`1-9`, `4-2`, `6-3`), runtime reference (`03-runtime-agent-management-and-resources`), Sphinx API index, and English stubs under `docs/stubs/en/flowing/`.

See [v0.2.0 details](changelogs/v0.2.0.md) for the detailed changes and usage.

## [0.1.4] - 2026-12-19

### 中文

大幅重构 `.fya` 解析与字段装配内核，支持多段 YAML 与匿名正文块；全面扩展 Provider 生态、原生协议与 OAuth 认证体系；增强 HTTP 服务安全基线、调试端点与 Web 前端 Inspector/DebugBar；重构双语 `flowing-ref`、`README` 并新增 `llms.*.md` 指南。

#### 新增

- 多段 YAML 配置：`.fya` 支持开头的 `---` 以及分布在文本、脚本前后的多个 YAML 映射段；按顺序汇总字段，重复顶层字段报错。
- 声明式字段装配内核：`flowing.parser.FieldSpec` 与 `flowing.parser.assemble_fields` 支持按声明策略把字段直接合成到调用方的装配对象；Agent、Tool 与 Skill 的文件加载后端共用该机制。
- `.fya` 匿名正文块：顶层 YAML 后的 `---` 可直接引出 Markdown 原文，Agent 映射为 `system_prompt`、Skill 映射为 `content`；支持代码围栏内原样保留分隔线与伪块头，并保持旧式具名块语法兼容。
- Provider 生态与原生线协议扩展：内置适配器扩至 54 个（实现参考 `pi-ai` commit `356d346e4`），新增纯 `httpx` 原生 `GoogleGenAIProvider`（`google` / `google-vertex`）与 `BedrockConverseProvider`（`bedrock-converse`，纯 Python SigV4 与 EventStream 二进制解码），补齐 `openai` / `openai-responses` / `openai-codex` / `azure-openai*` / `github-copilot*` / `mistral` / `openrouter-anthropic` 及主流 Coding-Plan、云网关与厂商适配器。
- 订阅 OAuth 认证体系与交互式配置：新增 `flowing.providers._oauth` 与异步 `Provider.resolve_auth()`，采用 `providers.yaml` 引用 + 独立 `0600` 凭证槽位（跨进程文件锁、双重检查刷新、防轮转丢失、禁止静默回退），内置 8 个 OAuth 流程；`flowing-config` 新增 OAuth 交互注册、`providers login [slot]` / `logout [slot]`（支持按槽位直接写入/清理 `0600` 凭证）与按厂商首选参数（`reasoning_effort` / `reasoning.effort`）排序的模型配置提示。
- OpenRouter 与通用模型元数据增强：新增 `Usage.cost`（含 OpenRouter BYOK 计费）、`ProviderDelta.model`、`ThinkingBlock.redacted`、`ToolCallBlock.thought_signature`、OpenRouter `provider_routing` / 归因头 / `x-session-id` / `anthropic/*` 缓存断点 / `native_finish_reason` 静默空停检测。
- HTTP 安全基线与调试/命令端点：新增 `flowing.interfaces._http_security`（Host 校验、Origin/Fetch-Metadata CSRF 围栏、可选 `FLOWING_SERVE_TOKEN` Bearer/Cookie 鉴权与默认安全响应头 / CSP）；新增 `GET /commands`（共享 `COMMAND_SPECS` 单一真源）、`GET/PATCH /agents/<id>/debug` 与 `POST /agents/<id>/debug/eval`（复用 `repl-debug` 双上下文求值）；`POST /agents/<id>/message` 新增可选 `request_id` 幂等与 `?wait=false` 异步受理（`202`）；`GET /agents/<id>/messages` 支持 `?limit=&before=` 分页。
- Web 前端 Inspector 与 Debug 调试栏：新增右侧 Inspector 抽屉（Controls / Tasks / Context / Snapshot）、可停靠底/右侧的 `DebugBar`（State、Attrs、`_private` 开关、Watch & Eval 与实时刷新）、`TreeView` Turns 目录分支视图、Light/Dark/System 主题切换（首帧防闪烁）、`/` 命令自动补全与按 Agent 草稿持久化。

#### 变更

- `flowing-config models add` 不再对所有模型无差别置顶提示 `thinking_budget`，改为优先提示各厂商首选参数、`extra_body` 置尾，仅对消费预算参数的协议在后置位提供旧版 `thinking_budget`；Azure / Vertex / Cloudflare 的 `base_url` 改为可选。
- 重构 `webui/` 为模块化组件并重建单文件产物；SSE `/stream` 增加首帧 `ready`、`status`、`tool_delta` 与附带 `aborted`/`head`/`usage` 的 `turn_end`；错误响应附加 `X-Error-Code` 头；`GET /agents/<id>/tree` 补齐 `parent_id` / `active` / `turn_end` / `tool_status` / `tool_calls` / `timestamp`。

#### 修复

- 文本代码围栏须顶头，信息串不含反引号且允许 `c++` 等符号；闭围栏只去右侧空白，避免行内代码吞掉后继脚本或缩进伪围栏提前关闭文本块。
- `$script` 按 Python token 识别边界并用 AST 校验，字符串、括号和续行内的分隔线保留在脚本中；语法错误以 `FormatError` 报告源文件行号。
- 修复 OpenRouter `reasoning_details` 与 `reasoning_content` 共存覆盖、`reasoning.text`/多条 `reasoning.encrypted` 丢弃、重启首轮丢回放、`cache_write_tokens` 漏扣以及流式中途 `error.code` 错归为 400 的问题。
- 修复 Anthropic 流式 `signature_delta` 丢失与 `message_delta.usage` 空字段覆盖崩溃；修复 OpenAI Responses 流式交错 `output_index` 与 `response.done` 遗漏；修复 `Retry-After` HTTP-date 解析崩溃与 HTTP `402` 未归类为 `QuotaExhaustedError` 的问题。
- 修复 Web 前端多项缺陷：`message` 事件不再误清 `busy`；SSE 断线改为指数退避自动重连并重拉同步；流式更新改为 `requestAnimationFrame` 合并；滚动改为 follow/anchored 双态并新增回底按钮；补全 CJK 输入法 IME 守卫、发送失败回滚草稿、双重 `focus()` 去重、移除 `"runtime-0"` 硬编码，并将高亮改为纯 React 线性着色与分块 memo 渲染。

#### 文档

- 重构中英双语 `flowing-ref` 参考资料为六篇完整体系（含配套示例与测试夹具）；润色精简双语 `README.md` / `README.zh.md` 并补齐 `luna` 配置折叠说明与 CLI 子命令列表；新增面向其他 LLM 的 `llms.zh.md` 与 `llms.en.md` 使用约定与 docstring 查阅指南。

详细变更和用法见 [v0.1.4 详情](changelogs/v0.1.4.md)。

### English

Overhaul `.fya` parsing and field assembly with multi-section YAML and anonymous body blocks; expand the provider ecosystem, native wire protocols, and OAuth authentication; harden the HTTP server security baseline, debug endpoints, and Web UI Inspector/DebugBar; restructure the bilingual `flowing-ref` reference, polish both READMEs, and add `llms.zh.md` / `llms.en.md`.

#### Added

- Multiple YAML configuration sections: `.fya` accepts an initial `---` and YAML mapping sections before or after text and scripts. Fields are combined in source order, and duplicate top-level fields are rejected.
- Declarative field assembly: `flowing.parser.FieldSpec` and `flowing.parser.assemble_fields` apply declared policies directly to a caller-owned assembly target, shared by the Agent, Tool, and Skill loaders.
- Anonymous `.fya` body blocks: write Markdown directly after `---` following the top-level YAML, mapped to Agent `system_prompt` and Skill `content`; fenced separators and pseudo-headers remain content, with legacy named-block syntax preserved.
- Provider ecosystem & native wire protocols: expanded built-in adapters to 54 (implementation reference: `pi-ai` commit `356d346e4`), adding pure-`httpx` `GoogleGenAIProvider` (`google` / `google-vertex`) and `BedrockConverseProvider` (`bedrock-converse`, pure-Python AWS SigV4 & EventStream decoder), plus `openai`, `openai-responses`, `openai-codex`, `azure-openai*`, `github-copilot*`, `mistral`, `openrouter-anthropic`, coding plans, cloud gateways, and major API vendors.
- Subscription OAuth & interactive CLI: added `flowing.providers._oauth` and async `Provider.resolve_auth()` with `providers.yaml` slot references and isolated `0600` credential files (cross-process locking, double-checked refresh, cancellation-shielded token rotation, no silent fallback) for 8 OAuth flows; upgraded `flowing-config` with OAuth registration, `providers login [slot]`/`logout [slot]` (direct slot targeting and `0600` credential storage), and provider-preferred parameter prompting.
- OpenRouter & message metadata: added `Usage.cost` (including BYOK accounting), `ProviderDelta.model`, `ThinkingBlock.redacted`, `ToolCallBlock.thought_signature`, OpenRouter `provider_routing`, attribution/`x-session-id` headers, Anthropic `cache_control` injection, and `native_finish_reason` silent empty-stop detection.
- HTTP security baseline and debug/command endpoints: added `flowing.interfaces._http_security` (`Host` validation, Origin/Fetch-Metadata CSRF fence, optional `FLOWING_SERVE_TOKEN` Bearer/cookie auth, security headers and CSP); added `GET /commands` (from shared `COMMAND_SPECS`), `GET/PATCH /agents/<id>/debug`, and `POST /agents/<id>/debug/eval` (reusing `repl-debug` agent/runtime evaluation); added optional `request_id` idempotency and `?wait=false` (`202`) on `POST /agents/<id>/message`, plus `?limit=&before=` pagination on `GET /agents/<id>/messages`.
- Web Inspector and Debug bar: added right-hand Inspector drawer (Controls / Tasks / Context / Snapshot), dockable bottom/right `DebugBar` (State, Attrs, `_private` toggle, Watch & Eval with live refresh), Turns TOC mode in `TreeView`, zero-flash Light/Dark/System theming, `/` command autocomplete, and per-agent draft persistence.

#### Changed

- `flowing-config models add` now prompts each provider's preferred reasoning parameters (`reasoning_effort` / `reasoning.effort`) first, places `extra_body` last, and only prompts legacy `thinking_budget` afterward for protocols that consume it; `base_url` is now optional for Azure, Vertex, and Cloudflare.
- Refactored `webui/` into modular components and rebuilt the single-file bundle; SSE `/stream` now emits `ready`, `status`, `tool_delta`, and enriched `turn_end` (`aborted`/`head`/`usage`); error responses include `X-Error-Code`; `GET /agents/<id>/tree` adds `parent_id`, `active`, `turn_end`, `tool_status`, `tool_calls`, and `timestamp`.

#### Fixed

- Text fences must start at column zero; info strings exclude backticks and accept symbols such as `c++`. Closing fences discard only trailing whitespace, preventing inline code from swallowing scripts and indented markers from closing fences prematurely.
- `$script` uses Python token boundaries and AST validation. Separators inside strings, brackets, and continuations remain script content; invalid syntax raises `FormatError` with the source file line number.
- Fixed OpenRouter `reasoning_details`/`reasoning_content` coexistence, `reasoning.text` and multi-encrypted replay across restarts, `cache_write_tokens` deduction, and mid-stream `error.code` classification.
- Fixed Anthropic streaming `signature_delta` loss and `message_delta.usage` null clobbering; fixed OpenAI Responses interleaved `output_index` streaming and `response.done` handling; fixed `Retry-After` HTTP-date parsing and HTTP `402` classification as `QuotaExhaustedError`.
- Fixed Web UI issues: `message` events no longer prematurely clear `busy`; added exponential-backoff SSE auto-reconnect with resync; batched live deltas with `requestAnimationFrame`; switched scrolling to follow/anchored modes with a jump-to-bottom button; added CJK IME composition guards, draft restoration on send failure, deduplicated initial `focus()`, removed the hardcoded `"runtime-0"` root check, and replaced `dangerouslySetInnerHTML` highlighting with pure-React linear tokenization and block-memoized Markdown.

#### Documentation

- Restructured the bilingual `flowing-ref` reference into six chapters with companion examples and test fixtures; streamlined `README.md` / `README.zh.md` with collapsible `luna` setup and CLI subcommand listings; added `llms.zh.md` and `llms.en.md` covering conventions, reference links, and docstring inspection commands.

See [v0.1.4 details](changelogs/v0.1.4.md) for the detailed changes and usage.

## [0.1.3] - 2026-10-29

### 中文

新增双向 JSON Schema 校验 Composable、空动作占位工具 `builtin::pass` 和显式 Runtime `project_root`；统一工具参数校验诊断，简化 Peers 目录提示；加固工作循环崩溃兜底与 OpenRouter 思考回放。

- 新增 `use_validate_turn_result` 与 `use_validate_enqueued_message`：分别校验最终回复和入站消息，支持 JSON Schema、可配置失败策略及统一诊断；最终回复 steer 修复默认不限次数，有限次数耗尽后回合以 error 结束；
- 新增 `builtin::pass` 形式化空动作，以及 `Runtime(project_root=...)` 嵌入构造方式；
- 工具 LLM 视角参数错误改用统一、稳定的字段诊断；Peers 目录提示只保留目录与必要说明；
- 修复工作循环崩溃时残余 waiter 挂起与回合身份残留，并修复 chat/completions 端点 `reasoning_details` 的解析和多轮回放。

详细变更和用法见 [v0.1.3 详情](changelogs/v0.1.3.md)。

### English

Add bidirectional JSON Schema validation Composables, the no-op `builtin::pass` tool, and explicit Runtime `project_root`; unify tool argument diagnostics and simplify the Peers catalog prompt; harden work-loop crash recovery and OpenRouter reasoning replay.

- Add `use_validate_turn_result` and `use_validate_enqueued_message` for final-reply and inbound-message validation, with JSON Schema, configurable failure policies, and unified diagnostics; final-reply steer repairs are unlimited by default, while exhausting a finite budget ends the turn with an error;
- Add the formal no-op `builtin::pass` tool and direct embedded construction through `Runtime(project_root=...)`;
- Use unified, stable field diagnostics for LLM-facing tool argument errors; keep only the catalog and essential guidance in the Peers prompt;
- Fix hanging residual waiters and stale turn identity on work-loop crashes, and fix `reasoning_details` parsing and multi-turn replay on chat/completions endpoints.

See [v0.1.3 details](changelogs/v0.1.3.md) for the detailed changes and usage.

## [0.1.2] - 2026-10-04

### 中文

`on_dequeue` 钩子消息级化（不兼容，批级变换迁移至 `before_turn` 或
覆写 `_dequeue`）；新增唯一出队接口 `Agent._dequeue_message()` 与
`Agent.count_context_messages()`；修复 `on_dequeue` 异常终止消息工作循环、
Windows 上 record store 退出时被 poison 及关联的 `close()` 挂死。

- **`on_dequeue` 消息级化（不兼容）**：value 由 `list[Message]` 改为单条
  `Message`，覆盖全部消费路径（回合启动批次与回合内 INTERRUPT/STEER
  吸收）；可改写、可 `raise Intercepted` 丢弃（等待者联动 cancelled）；
  丢弃 INTERRUPT 不再 abort 回合；批重塑（删除/替换/合并批次消息）迁移到
  `before_turn` 的 `pending_messages`，或覆写 `Agent._dequeue`；
- 新增 `Agent._dequeue_message(match)`：核心唯一出队接口（内部 API），
  覆写 `_dequeue` 时建议逐条经它出队以保持钩子覆盖；
- 新增 `Agent.count_context_messages()`：统计下一次 LLM 调用将看到的
  上下文消息数（与 `_assemble_context` 消息路径同口径，纯观测无缓存），
  供应用层与 Composable 做策略判据；
- 修复 `on_dequeue` handler 异常终止常驻消息工作循环的问题（钩子异常
  捕获记录、该消息等待者 cancelled、工作循环兜底同时覆盖 `_dequeue`）；
- 修复 Windows 上退出 REPL 时 record store 被 poison（`[WinError 5]`）——
  原子重写现在替换前关闭常驻写句柄；并修复墓碑压缩失败时 `close()`
  的 drain 屏障不被唤醒导致的永久挂死。

详细变更和用法见 [v0.1.2 详情](changelogs/v0.1.2.md)。

### English

The `on_dequeue` hook is now message-level (incompatible; move batch
transformation to `before_turn` or an `_dequeue` override); add the sole
dequeue entry point `Agent._dequeue_message()` and
`Agent.count_context_messages()`; fix `on_dequeue` exceptions killing the
message work loop, record store poisoning on exit on Windows, and the
related `close()` hang.

- **`on_dequeue` is now message-level (incompatible)**: its value changed
  from `list[Message]` to a single `Message`, dispatched across all
  consumption paths (turn-start batches and mid-turn INTERRUPT/STEER
  absorption); handlers may rewrite the message or drop it with
  `raise Intercepted` (waiter resolved as cancelled); dropping an INTERRUPT
  no longer aborts the turn; batch reshaping (remove/replace/merge) moves to
  `before_turn`'s `pending_messages` or an `Agent._dequeue` override;
- Add `Agent._dequeue_message(match)`: the sole core dequeue entry point
  (internal API); overrides of `_dequeue` should dequeue through it per
  message to preserve hook coverage;
- Add `Agent.count_context_messages()`: counts the messages the next LLM
  call would see (same path as `_assemble_context`; pure observation, no
  caching), for policy decisions in the application layer and Composables;
- Fix `on_dequeue` handler exceptions terminating the resident message work
  loop (hook exceptions are caught and logged, the message's waiter resolves
  as cancelled, and the loop guard covers `_dequeue` as a whole);
- Fix record store being poisoned on REPL exit on Windows (`[WinError 5]`) —
  the atomic rewrite now closes the resident write handle before replacement;
  also fix the permanent `close()` hang when tombstone compaction failed
  without waking the drain barrier.

See [v0.1.2 details](changelogs/v0.1.2.md) for the detailed changes and usage.

## [0.1.1] - 2026-10-01

### 中文

新增 Peers 定向交互插件、回合结束标志、既有消息的 XML 信封映射，以及独立的
Provider 与模型配置命令；修复 REPL 的重复输出、后台思考灰显、等待输入时阻塞
事件循环，以及工具参数校验失败结果缺失调用元数据的问题。

- 新增 `PeersPlugin` 与 `use_peers()`：同一 Runtime 内 Agent 之间按 `peers:`
  目录定向交互（`query-peer` / `message-peer` / `steer-peer`）；
- 新增 `TurnContext.finish` 回合结束标志；
- 三个 Provider 格式基类中映射为 `user` role 的非 `USER` 消息改用 XML 信封；
- 新增 `flowing-config providers` 与 `flowing-config models` 交互配置命令；
- `/messages` 新增 `v` / `verbose` 完整查看，REPL 启动时列出 Runtime 池中的
  全部 Agent；
- 修复 REPL 重复输出 Provider 正文、后台回合思考内容丢失灰显样式、等待输入
  时阻塞事件循环，以及 LLM 参数校验失败结果缺失工具别名与调用 ID。

详细变更和用法见 [v0.1.1 详情](changelogs/v0.1.1.md)。

### English

Add the Peers plugin for directed in-Runtime interaction, a turn-completion
flag, XML envelopes for existing messages mapped to the `user` role, and
standalone Provider and model configuration commands; fix duplicate REPL
output, lost dim styling for background thinking, event-loop blocking while
waiting for input, and missing call metadata on tool argument-validation
errors.

- Add `PeersPlugin` and `use_peers()` for directed agent-to-agent interaction
  within one Runtime through a `peers:` catalog (`query-peer` /
  `message-peer` / `steer-peer`);
- Add the `TurnContext.finish` turn-completion flag;
- Map non-`USER` messages to the `user` role as XML envelopes in the three
  provider format bases;
- Add the `flowing-config providers` and `flowing-config models` interactive
  configuration commands;
- Add `v` / `verbose` to `/messages` and list every agent in the Runtime pool
  at REPL startup;
- Fix duplicate Provider text in the REPL, lost dim styling for background
  turn thinking, event-loop blocking while waiting for input, and missing
  tool alias and call ID on LLM argument-validation error results.

See [v0.1.1 details](changelogs/v0.1.1.md) for the detailed changes and usage.

## [0.1.0] - 2026-09-25

### 中文

首个公开发布版本。

- 框架核心：消息驱动的工作循环、消息级树（fork 与历史手术）、现场组装的
  Context、三层能力描述（Tool / 子 Agent / Skill）、实例级钩子系统、
  provide-inject、自动持久化与崩溃恢复；
- 内置扩展：插件五个（skills / comm / cron / workflow / clipboard）与
  Composable（use_retry / use_compact / use_auto_compact /
  use_system_reminder / use_prompt_until）；
- 接口层八个子命令：repl / cli / repl-debug / run / test / serve / web /
  compile；
- Provider：OpenAI 与 Anthropic 两格式家族及各厂商 adapter，支持 MCP
  （stdio / SSE / streamable HTTP）；
- 双语文档：入门教程、详细教程、精简参考与 API 参考（700+ 测试用例通过）。

详细变更和用法见 [v0.1.0 详情](changelogs/v0.1.0.md)。

### English

First public release.

- Framework core: message-driven work loop, message-level tree (fork and
  history surgery), just-in-time assembled Context, three-layer capability
  description (Tool / subagent / Skill), instance-level hooks,
  provide-inject, automatic persistence and crash recovery;
- Built-in extensions: five plugins (skills / comm / cron / workflow /
  clipboard) and composables (use_retry / use_compact / use_auto_compact /
  use_system_reminder / use_prompt_until);
- Eight CLI subcommands: repl / cli / repl-debug / run / test / serve / web /
  compile;
- Providers: OpenAI and Anthropic format families with vendor adapters, plus
  MCP support (stdio / SSE / streamable HTTP);
- Bilingual documentation: beginner tutorial, detailed tutorial, concise
  reference, and API reference (700+ test cases passing).

See [v0.1.0 details](changelogs/v0.1.0.md) for the detailed changes and usage.

[0.1.3]: https://github.com/Nyanifold/flowing/releases/tag/v0.1.3
[0.1.2]: https://github.com/Nyanifold/flowing/releases/tag/v0.1.2
[0.1.1]: https://github.com/Nyanifold/flowing/releases/tag/v0.1.1
[0.1.0]: https://github.com/Nyanifold/flowing/releases/tag/v0.1.0
