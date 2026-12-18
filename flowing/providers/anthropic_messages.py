"""``flowing.providers.anthropic_messages`` —— Anthropic Messages 格式家族。

.. rubric:: 功能介绍

框架基类 :class:`AnthropicMessagesProvider` 收拢 Anthropic Messages API
的请求/响应映射（system 数组、content blocks、tool_use / tool_result、
手动前缀缓存 ``cache_control``）；内置厂商 adapter（Anthropic 官方端点、
AWS Bedrock）各为一个子类。设计要点见 :mod:`flowing.providers` 包
docstring。

本格式家族的工具结果映射约定：TOOL 消息的 ``content`` 块直接
映射进 user 消息内的 ``tool_result`` 块——消息级 ``tool_call_id`` →
``tool_use_id``，``tool_status="error"`` → ``is_error: true``；媒体块
原生内嵌于 ``tool_result.content`` （image / document），无需转移；
``StructBlock`` 恒投影为 ``json.dumps(ensure_ascii=False)`` 文本。
同一连续段的多条 TOOL 消息归并为一条 user 消息的多 ``tool_result``
块（Anthropic 对并行 tool_use 的配对要求），遇到非 TOOL 消息即断段。

映射为普通 user 消息的 Message（SYSTEM / USER / EVENT / PEER / SUBAGENT）
只发送 role 与 content，不携带原始 kind 和 source；服务端无法区分这些
消息类别，也无法获知 source。TOOL 使用独立的 ``tool_result`` 映射。

响应侧事实：``thinking`` 块的 ``signature`` 为不透明签名字符串，多轮
回放必须原样带回；``tool_use`` 的 ``input`` 为已解析 JSON 对象。

.. seealso::

    :mod:`flowing.providers.openai_completions` 另一格式家族。
    :mod:`flowing.providers.openai_responses` Responses 格式家族。
    :class:`flowing.providers.Provider` 抽象契约。
"""

from __future__ import annotations

from typing import Any, ClassVar

import json
import ssl

from flowing.context import Context
from flowing.errors import (
    AuthenticationError,
    ContentPolicyError,
    ContextLengthError,
    FlowingError,
    InvalidRequestError,
    NetworkError,
    ProviderError,
    ProviderTimeoutError,
    QuotaExhaustedError,
    RateLimitedError,
    RequestTooLargeError,
    ServerError,
)
from flowing.message import (
    FileBlock,
    ImageBlock,
    MediaBlock,
    Message,
    MessageKind,
    StructBlock,
    TextBlock,
    ThinkingBlock,
    ToolCallBlock,
)
from flowing.model import ModelConfig
from flowing.providers._http import (
    extract_error_message,
    is_content_policy_error,
    is_context_length_error,
    is_quota_exhausted_error,
    merge_config_headers,
    parse_retry_after,
    resolve_timeout,
)
from flowing.providers.provider import (
    ModelConfigField,
    Provider,
    ProviderConfigField,
    ProviderDelta,
    ProviderResponse,
    Usage,
)


class _HttpResponseError(Exception):
    """传输层非 2xx 响应的内部载体（与 openai 家族同构；归类前原始事实）。"""

    def __init__(self, status_code: int, body: Any = None,
                 headers: dict[str, str] | None = None) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code
        self.body = body
        self.headers = headers or {}




class AnthropicMessagesProvider(Provider):
    """Anthropic Messages 格式的框架基类（``api_format="anthropic_messages"``）。

    .. rubric:: 功能介绍

    Anthropic Messages API 家族 adapter 的基类：实现 system 数组、
    content blocks、tool_use / tool_result 的格式映射与 Usage 映射。
    子类只覆写差异：默认端点、凭证来源、厂商特有字段。

    本类不直接实例化使用——实例化发生在具体厂商子类的懒创建链上
    （一个 providers.yaml 条目一个实例，见 :class:`Provider`）。

    .. rubric:: 使用示例

    .. code-block:: python

        from flowing.providers import AnthropicMessagesProvider, register_provider

        @register_provider
        class MyAnthropicProvider(AnthropicMessagesProvider):
            name = "my-anthropic"
            default_base_url = "https://my-proxy.example.com"

    .. rubric:: 行为要点

    - 消息元数据：SYSTEM / USER / EVENT / PEER / SUBAGENT 均映射为普通
      ``user`` 消息。请求只包含 role 与 content，不携带原始 kind 和
      source；服务端无法区分这几类消息，也无法获知 source。TOOL 使用
      ``tool_result`` 映射，PROVIDER 使用 assistant 映射。
    - 手动前缀缓存：仅 ``cache="static"`` 的 PromptSegment 设置
      ``cache_control: {"type": "ephemeral"}``；``cache="dynamic"`` 与
      ``cache="session"`` 均不标记（不标记 = 不缓存）。
    - 响应映射：``stop_reason == "tool_use"`` → ``finish=False``，其余
      → ``finish=True``；原始 ``stop_reason`` 保留在
      ``provider_data["stop_reason"]``。
    - Usage 映射：``fresh_input`` / ``output`` 直取原生 ``input_tokens``
      / ``output_tokens`` （Anthropic 原生 input 不含 cache）；
      ``input = fresh_input + cache_read + cache_write`` 按恒等式组装；
      ``cache_creation_input_tokens`` / ``cache_read_input_tokens`` 升入
      一等字段，同时原样保留在 ``Usage.raw``。
    - 并行工具结果的归并：同一连续段的多条 TOOL 消息聚合为一条 user
      消息的多 ``tool_result`` 块（Anthropic 要求同一 assistant 回合的
      并行 tool_use 的全部结果收进紧随的一条 user 消息，逐条各出会被
      API 拒绝）；配对锚按消息顺序保持；遇到非 TOOL 消息即断段，孤立
      单条 TOOL 消息独立映射。

    .. seealso::

        :class:`flowing.providers.openai_completions.OpenAICompletionsProvider`
            对照的格式家族。
        :class:`flowing.context.PromptSegment` ``cache`` 三值语义。
    """

    api_format: ClassVar[str] = "anthropic_messages"
    allow_unsigned_thinking: ClassVar[bool] = False
    """是否允许回放无签名 ``ThinkingBlock``（Anthropic 官方要求签名故为 ``False``，DeepSeek 兼容端点为 ``True``）。"""
    known_model_fields: ClassVar[frozenset[str]] = frozenset({"thinking_budget"})
    default_base_url: ClassVar[str | None] = None
    model_fields: ClassVar[tuple[ModelConfigField, ...]] = (
        ModelConfigField(
            name="reasoning_effort",
            prompt="Recommended: reasoning effort for adaptive thinking (low/medium/high/xhigh/max)",
            parser=str,
        ),
        ModelConfigField(
            name="cache_retention",
            prompt="Prompt cache retention (short/long/none)",
            parser=str,
        ),
        ModelConfigField(
            name="thinking_type",
            prompt="Thinking mode override (adaptive/enabled/disabled; defaults to adaptive with reasoning_effort)",
            parser=str,
        ),
        ModelConfigField(
            name="extra_body",
            prompt="Additional request fields (YAML mapping)",
            parser=lambda v: v if isinstance(v, dict) else (_ for _ in ()).throw(ValueError("extra_body must be a mapping")),
        ),
    )
    """子类覆写：厂商官方端点；条目配 ``base_url`` 时以条目为准。"""
    config_fields: ClassVar[tuple[ProviderConfigField, ...]] = (
        ProviderConfigField(
            name="base_url",
            prompt="API endpoint",
            default_factory=lambda adapter_cls: adapter_cls.default_base_url,
            persist_default=False,
        ),
    )
    """本协议家族的配置项描述；端点默认值由具体 adapter 动态提供。"""

    anthropic_version: ClassVar[str] = "2023-06-01"
    """``anthropic-version`` 请求头值。"""

    # ── 网络点（唯一）──────────────────────────────────────────────────

    async def _post(self, path: str, body: dict) -> dict:
        """发起一次 POST 并返回解析后的 JSON（唯一网络点，子类/测试可覆写）。

        行为边界与 openai 家族同构：非 2xx → :class:`_HttpResponseError`；
        超时 → :class:`ProviderTimeoutError`；传输层失败 →
        :class:`NetworkError`。
        """
        import httpx

        for attempt in range(2):
            auth = await self.resolve_auth(force_refresh=(attempt == 1))
            base_url = auth.base_url or self.config.get("base_url") or self.default_base_url
            if not base_url:
                raise FlowingError(
                    f"provider entry is missing base_url (adapter {self.name!r} has no official default endpoint)")
            headers = self._build_headers(auth, stream=False)
            try:
                async with httpx.AsyncClient(timeout=resolve_timeout(self.config)) as client:
                    resp = await client.post(
                        f"{str(base_url).rstrip('/')}{path}", json=body, headers=headers)
            except httpx.TimeoutException as exc:
                raise ProviderTimeoutError(f"provider request timed out: {exc}") from exc
            except ssl.SSLError as exc:
                # httpcore/anyio 某些 TLS 错误不会包装成 httpx.TransportError；
                # 仍属于响应未完成的网络层故障，应归一为可重试的 NetworkError。
                raise NetworkError(f"provider network failure: {exc}") from exc
            except httpx.TransportError as exc:
                raise NetworkError(f"provider network failure: {exc}") from exc
            if resp.status_code == 401 and attempt == 0 and self._is_oauth_entry():
                continue
            if resp.status_code >= 400:
                try:
                    err_body: Any = resp.json()
                except Exception:
                    err_body = resp.text
                raise _HttpResponseError(resp.status_code, err_body, dict(resp.headers))
            return resp.json()
        raise AssertionError("unreachable")

    def _additional_headers(self) -> dict[str, str]:
        """返回可合并到普通 POST 与 SSE 请求的厂商请求头。"""
        return {}

    def _build_headers(self, auth: Any, *, stream: bool = False) -> dict[str, str]:
        """组装 Anthropic Messages 请求头（子类可覆写以切换 Bearer / OAuth 伪装头）。"""
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "anthropic-version": self.anthropic_version,
        }
        if stream:
            headers["Accept"] = "text/event-stream"
        if auth.api_key:
            headers["x-api-key"] = auth.api_key
        headers.update(auth.headers)
        headers.update(self._additional_headers())
        merge_config_headers(headers, self.config)
        return headers

    def _cost_from_usage(self, raw_usage: dict) -> float | None:
        """从原始 usage 提取计费金额（USD）；默认 ``None``，子类可覆写。"""
        return None

    def _provider_data_from_chunk(self, ev: dict[str, Any]) -> dict[str, Any]:
        """提取单个 SSE 事件的厂商元数据；默认空映射。"""
        return {}

    def _map_outbound_tool_name(self, name: str) -> str:
        """出站工具名映射钩子（供 Anthropic OAuth 大小写映射覆写）。"""
        return name

    def _build_tool_name_reverse_map(self, context: Context) -> dict[str, str]:
        """为本次请求构造入站工具名还原表（默认空表，Anthropic OAuth 覆写）。"""
        return {}

    def _map_inbound_tool_name(
        self, name: str, reverse_map: dict[str, str] | None = None
    ) -> str:
        """入站工具名映射钩子（供 Anthropic OAuth 还原工具名覆写）。"""
        return name

    # ── 请求映射 ─────────────────────────────────────────────────────────

    def _build_request(self, context: Context, model: ModelConfig) -> dict:
        """把 ``Context`` 三字段与模型规格映射为 Anthropic Messages 请求体。"""
        cache_retention = model._extra.get("cache_retention")
        cache_ttl = model._extra.get("cache_ttl")
        cc_obj: dict[str, Any] = {"type": "ephemeral"}
        if cache_retention == "long" or cache_ttl == "1h":
            cc_obj["ttl"] = "1h"

        body: dict[str, Any] = {
            "model": model.model,
            "system": [
                {"type": "text", "text": seg.content,
                 **({"cache_control": dict(cc_obj)}
                    if seg.cache == "static" and cache_retention != "none" else {})}
                for seg in context.system_prompt
            ],
            "messages": self._map_messages(context.messages),
            "max_tokens": model.max_output_tokens or 8192,   # Anthropic 必填
        }
        if context.tools:
            body["tools"] = [self._map_tool(d) for d in context.tools]

        # 思考配置：支持 disabled / Adaptive Thinking（Claude 4.6+）/ 传统 thinking_budget
        thinking_type = model._extra.get("thinking_type")
        reasoning_effort = model._extra.get("reasoning_effort") or model._extra.get("effort")
        if thinking_type == "disabled":
            body["thinking"] = {"type": "disabled"}
        elif thinking_type == "adaptive":
            body["thinking"] = {"type": "adaptive"}
            if isinstance(reasoning_effort, str) and reasoning_effort:
                body["output_config"] = {"effort": reasoning_effort}
        elif model.thinking_budget:
            body["thinking"] = {"type": "enabled",
                                "budget_tokens": model.thinking_budget}
        elif isinstance(reasoning_effort, str) and reasoning_effort:
            body["thinking"] = {"type": "adaptive"}
            body["output_config"] = {"effort": reasoning_effort}

        # 扩展缓存断点（tools 末尾 + 最后一条 user 消息末尾，对应 pi-ai）
        if cache_retention != "none" and (cache_retention in ("short", "long") or cache_ttl == "1h"):
            if body.get("tools"):
                body["tools"][-1]["cache_control"] = dict(cc_obj)
            if body.get("messages"):
                for msg in reversed(body["messages"]):
                    if msg.get("role") != "user":
                        continue
                    content = msg.get("content")
                    if isinstance(content, list) and content:
                        last_blk = content[-1]
                        if isinstance(last_blk, dict) and last_blk.get("type") not in ("thinking", "redacted_thinking"):
                            last_blk["cache_control"] = dict(cc_obj)
                            break

        extra_body = model._extra.get("extra_body")
        if extra_body is not None:
            if not isinstance(extra_body, dict):
                raise InvalidRequestError(
                    f"models.yaml extra_body must be a mapping, got {type(extra_body).__name__}"
                )
            body.update(extra_body)
        return body

    def _map_tool(self, definition) -> dict:
        """白名单组装：只取 name/description/parameters 三已知字段。"""
        params = definition.params_schema or {}
        return {
            "name": self._map_outbound_tool_name(definition.name),
            "description": definition.description,
            "input_schema": {
                "type": "object",
                "properties": params,
                "required": [k for k, v in params.items() if "default" not in v],
            },
        }

    def _map_plain_blocks(self, msg: Message) -> list[dict[str, Any]]:
        """纯内容块 → Anthropic content 块（媒体原生内嵌，无需转移）。"""
        out: list[dict[str, Any]] = []
        for block in msg.content:
            if isinstance(block, StructBlock):
                # StructBlock 恒投影为 json.dumps 文本（所有 adapter 统一）
                out.append({"type": "text",
                            "text": json.dumps(block.data, ensure_ascii=False)})
            elif isinstance(block, ImageBlock):
                out.append({
                    "type": "image",
                    "source": {"type": "base64",
                               "media_type": block.mime_type or "application/octet-stream",
                               "data": block.data},
                })
            elif isinstance(block, FileBlock) and (block.mime_type or "").lower() == "application/pdf":
                out.append({
                    "type": "document",
                    "source": {"type": "base64",
                               "media_type": "application/pdf",
                               "data": block.data},
                })
            elif isinstance(block, MediaBlock):
                raise InvalidRequestError(
                    f"anthropic_messages does not support {block.type!r} media input"
                )
            elif isinstance(block, TextBlock):
                out.append({"type": "text", "text": block.text})
        return out

    def _map_messages(self, messages) -> list[dict[str, Any]]:
        """消息序列 → Anthropic messages 数组（连续 TOOL 段归并为一条 user 消息）。

        Anthropic 要求同一 assistant 回合的并行 tool_use 的全部
        tool_result 收进紧随的一条 user 消息；框架的并行工具批会产生
        连续多条 TOOL 消息，逐条各出 user 消息会被 API 拒绝。本方法把
        同一连续段的 TOOL 消息按序聚合成一条 user 消息的多
        ``tool_result`` 块（配对锚 ``tool_use_id`` 与块的对应按消息
        顺序保持，不打乱）；遇到非 TOOL 消息即断段，孤立单条 TOOL
        消息独立映射。
        """
        out: list[dict[str, Any]] = []
        tool_results: list[dict[str, Any]] = []
        for msg in messages:
            if msg.kind is MessageKind.TOOL:
                tool_results.append(self._map_tool_result(msg))
                continue
            if tool_results:
                out.append({"role": "user", "content": tool_results})
                tool_results = []
            out.extend(self._map_message(msg))
        if tool_results:
            out.append({"role": "user", "content": tool_results})
        return out

    def _map_tool_result(self, msg: Message) -> dict[str, Any]:
        """单条 TOOL 消息 → 一个 ``tool_result`` 块（归并段与孤立形态共用）。

        消息级 ``tool_call_id`` → ``tool_use_id``；``tool_status="error"``
        → ``is_error: true``；空 content 兜底（返回 Task 路径的 pending
        收据等；async gen 路径的 pending 收据带内容——首 yield + “后台
        任务 ID”块——按正常 tool_result 映射）。
        """
        return {
            "type": "tool_result",
            "tool_use_id": msg.tool_call_id,
            "content": self._map_plain_blocks(msg) or [
                {"type": "text", "text": ""}],
            **({"is_error": True} if msg.tool_status == "error" else {}),
        }

    def _map_message(self, msg: Message) -> list[dict[str, Any]]:
        """单条消息 → Anthropic messages 数组元素。"""
        if msg.kind is MessageKind.PROVIDER:
            content: list[dict[str, Any]] = []
            for block in msg.content:
                if isinstance(block, ToolCallBlock):
                    content.append({"type": "tool_use", "id": block.id,
                                    "name": self._map_outbound_tool_name(block.name),
                                    "input": block.args})
                elif isinstance(block, ThinkingBlock):
                    if block.redacted:
                        if block.signature:
                            content.append({"type": "redacted_thinking",
                                            "data": block.signature})
                    elif block.signature:
                        # thinking 块的 signature 为不透明签名字符串，回放原样带回
                        content.append({"type": "thinking", "thinking": block.thinking,
                                        "signature": block.signature})
                    elif block.thinking and block.thinking.strip():
                        if self.allow_unsigned_thinking:
                            # DeepSeek 等兼容端点允许无签名 thinking 块原样回放
                            content.append({"type": "thinking", "thinking": block.thinking})
                        else:
                            # 无签名（如跨模型切入或中断流）的思考块降级为文本，避免 Anthropic 400
                            content.append({"type": "text", "text": block.thinking})
                elif isinstance(block, StructBlock):
                    content.append({"type": "text", "text": json.dumps(
                        block.data, ensure_ascii=False)})
                elif isinstance(block, TextBlock):
                    content.append({"type": "text", "text": block.text})
            if not content:
                return []
            return [{"role": "assistant", "content": content}]
        if msg.kind is MessageKind.TOOL:
            # 孤立单条 TOOL 消息：一条 user 消息含单 tool_result 块；
            # 连续段的归并在 _map_messages 完成（共用 _map_tool_result）
            return [{"role": "user", "content": [self._map_tool_result(msg)]}]
        return [{"role": "user", "content": self._map_plain_blocks(msg)}]

    # ── 响应映射 ─────────────────────────────────────────────────────────

    def _map_response(
        self, resp: dict, *, reverse_map: dict[str, str] | None = None
    ) -> ProviderResponse:
        """录制/真实响应 dict → ``ProviderResponse`` （usage 附着到消息）。"""
        blocks: list = []
        for raw in resp.get("content") or []:
            btype = raw.get("type")
            if btype == "text":
                blocks.append(TextBlock(text=raw.get("text", "")))
            elif btype == "thinking":
                blocks.append(ThinkingBlock(thinking=raw.get("thinking", ""),
                                            signature=raw.get("signature")))
            elif btype == "redacted_thinking":
                blocks.append(ThinkingBlock(thinking="",
                                            signature=raw.get("data"),
                                            redacted=True))
            elif btype == "tool_use":
                blocks.append(ToolCallBlock(
                    id=raw["id"],
                    name=self._map_inbound_tool_name(raw["name"], reverse_map),
                    args=raw.get("input") or {}))
        msg = Message(kind=MessageKind.PROVIDER, content=blocks)
        raw_usage = resp.get("usage")
        if raw_usage:   # Anthropic 原生 input_tokens 不含 cache，按恒等式归一组装
            msg.usage = self._usage_from_anthropic(raw_usage)
        stop_reason = resp.get("stop_reason")
        has_tool_call = any(b.type == "tool_call" for b in blocks)
        return ProviderResponse(
            message=msg,
            model=resp.get("model", ""),
            finish=not has_tool_call and stop_reason != "tool_use",
            provider_data={"stop_reason": stop_reason},
        )

    # ── 错误归类 ─────────────────────────────────────────────────────────

    def _classify_error(self, exc: "_HttpResponseError") -> ProviderError:
        """HTTP 状态码 → 异常分类（分类表见包 docstring；与 openai 家族同口径）。"""
        status = exc.status_code
        message = extract_error_message(exc.body, str(exc.body or exc))
        retry_after = parse_retry_after(
            exc.headers.get("retry-after") or exc.headers.get("Retry-After")
        )
        kwargs: dict[str, Any] = {
            "status_code": status,
            "retry_after": retry_after,
        }
        if status in (401, 403):
            return AuthenticationError(message, **kwargs)
        if is_quota_exhausted_error(status, exc.body, message):
            return QuotaExhaustedError(message, **kwargs)
        if status == 429:
            return RateLimitedError(message, **kwargs)
        if status == 413:
            return RequestTooLargeError(message, **kwargs)
        if status == 400:
            if is_context_length_error(message):
                return ContextLengthError(message, **kwargs)
            if is_content_policy_error(message):
                return ContentPolicyError(message, **kwargs)
            return InvalidRequestError(message, **kwargs)
        if status >= 500:
            return ServerError(message, **kwargs)
        return ProviderError(message, **kwargs)

    # ── 契约方法 ─────────────────────────────────────────────────────────

    async def generate(
        self, context: Context, model: ModelConfig
    ) -> ProviderResponse:
        """非流式单次生成（映射 / 错误归类见各 ``_*`` 方法）。

        .. rubric:: 行为要点

        - 把组装好的上下文映射为 Anthropic Messages 请求体并 POST 到
          ``/v1/messages``；非 2xx 响应经错误归类映射为
          :mod:`flowing.errors` 中的明确类型后上抛（不重试、不兜底）。
        - 2xx 响应映射为 :class:`ProviderResponse`，用量附着到
          ``message.usage``。

        .. seealso:: 同 :meth:`flowing.providers.Provider.generate` 契约。
        """
        body = self._build_request(context, model)
        reverse_map = self._build_tool_name_reverse_map(context)
        try:
            resp = await self._post("/v1/messages", body)
        except _HttpResponseError as exc:
            raise self._classify_error(exc) from exc
        return self._map_response(resp, reverse_map=reverse_map)

    # ── 流式（真 SSE）：正文 / 思考 / 工具调用逐 delta ───────────────────

    def _stream_headers(self) -> dict[str, str]:
        """流式请求头（多出 ``Accept: text/event-stream``）。"""
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "anthropic-version": self.anthropic_version,
        }
        credential = self.get_credential()   # 凭证唯一入口，每次读取
        if credential:
            headers["x-api-key"] = credential
        return headers

    def _usage_from_anthropic(self, raw: dict) -> "Usage | None":
        """原始 usage → 归一 :class:`flowing.providers.Usage`（Anthropic 恒等式组装，同非流式）。"""
        if not raw:
            return None
        fresh = raw.get("input_tokens") or 0
        cache_read = raw.get("cache_read_input_tokens") or 0
        cache_write = raw.get("cache_creation_input_tokens") or 0
        output = raw.get("output_tokens") or 0
        reasoning = (raw.get("output_tokens_details") or {}).get("thinking_tokens") or 0
        return Usage(
            input=fresh + cache_read + cache_write,
            fresh_input=fresh,
            output=output,
            cache_read=cache_read,
            cache_write=cache_write,
            reasoning=reasoning,
            total_tokens=fresh + cache_read + cache_write + output,
            raw=dict(raw),
            cost=self._cost_from_usage(raw),
        )

    def _parse_tool_input(self, raw: str) -> dict:
        """工具参数 partial JSON 片段 → 对象；委托 ``_http.parse_streaming_tool_args``。"""
        from flowing.providers._http import parse_streaming_tool_args

        return parse_streaming_tool_args(raw)

    async def generate_stream(
        self, context: Context, model: ModelConfig
    ) -> Any:
        """真 SSE 流式覆写：逐 delta 产出正文 / 思考 / 工具调用。

        Anthropic Messages ``stream=true`` 响应逐帧解析。帧为
        ``data: <json>``（类型在 JSON 的 ``type`` 字段），事件序列：
        ``message_start`` → ``content_block_start/delta/stop``（可多条）→
        ``message_delta`` → ``message_stop``。

        - 正文：``content_block_delta`` 的 ``text_delta`` → ``kind="text"``。
        - 思考：``thinking_delta`` → ``kind="thinking"``；签名来自
          ``content_block_start`` 的 ``signature``（附在首条 thinking delta
          上，agent 累积时保留到 ``ThinkingBlock.signature``——Anthropic
          多轮回放必需）。
        - 工具：``tool_use`` 块的 ``input_json_delta`` 逐段拼 JSON，
          ``content_block_stop`` 时以完整 :class:`ToolCallBlock` 的
          ``block`` delta 产出。
        - 用量 / stop：``message_start.usage`` 的 input / cache 与
          ``message_delta.usage`` 的 output 合并为末帧 usage；
          ``message_delta.delta.stop_reason`` 经
          ``provider_data["stop_reason"]`` 透出。
        - 帧内 ``error``（含 overloaded 等在流中途触发）按 :meth:`_classify_error`
          归类上抛。
        """
        import httpx
        from flowing.providers._http import open_stream_with_oauth_retry

        body = self._build_request(context, model)
        body["stream"] = True
        reverse_map = self._build_tool_name_reverse_map(context)

        def _build_stream_call(auth: Any) -> tuple[str, dict[str, str], dict[str, Any]]:
            base_url = auth.base_url or self.config.get("base_url") or self.default_base_url
            if not base_url:
                raise FlowingError(
                    f"provider entry is missing base_url (adapter {self.name!r} has no official default endpoint)")
            url = f"{str(base_url).rstrip('/')}/v1/messages"
            return url, self._build_headers(auth, stream=True), {"json": body}

        # 按 Anthropic content index 维持各块累积状态
        blocks: dict[int, dict[str, Any]] = {}
        usage_raw: dict[str, Any] = {}
        stop_reason = None
        seen_terminal = False
        stream_model: str | None = None
        stream_provider_data: dict[str, Any] = {}

        try:
            async with open_stream_with_oauth_retry(
                self, _build_stream_call, resolve_timeout(self.config)
            ) as resp:
                if resp.status_code >= 400:
                    try:
                        err_bytes = await resp.aread()
                    except Exception:
                        err_bytes = b""
                    try:
                        err_body = json.loads(err_bytes or b"{}")
                    except Exception:
                        err_body = (err_bytes or b"").decode("utf-8", "replace")
                    raise self._classify_error(
                        _HttpResponseError(resp.status_code, err_body,
                                           dict(resp.headers)))
                async for raw_line in resp.aiter_lines():
                        line = raw_line.strip()
                        if not line.startswith("data:"):
                            continue   # event:/空行等跳过
                        data = line[5:].strip()
                        if not data:
                            continue
                        try:
                            ev = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        stream_provider_data.update(self._provider_data_from_chunk(ev))
                        etype = ev.get("type")
                        if etype == "error":
                            err = ev.get("error") or {}
                            err_type = str(err.get("type") or "")
                            status_map = {
                                "rate_limit_error": 429,
                                "authentication_error": 401,
                                "permission_error": 403,
                                "invalid_request_error": 400,
                                "request_too_large": 413,
                                "overloaded_error": 529,
                            }
                            raise self._classify_error(_HttpResponseError(
                                status_map.get(err_type, 502), {"error": err}))
                        if etype == "message_start":
                            msg = ev.get("message") or {}
                            if isinstance(msg.get("model"), str) and msg["model"]:
                                stream_model = msg["model"]
                            for k, v in (msg.get("usage") or {}).items():
                                if v is not None:
                                    usage_raw[k] = v
                            continue
                        if etype == "message_delta":
                            d = ev.get("delta") or {}
                            if d.get("stop_reason"):
                                stop_reason = d["stop_reason"]
                            for k, v in (ev.get("usage") or {}).items():
                                if v is not None:
                                    usage_raw[k] = v
                            continue
                        if etype == "message_stop" or etype == "stream_end":
                            seen_terminal = True
                            break
                        if etype == "ping":
                            continue
                        if etype == "content_block_start":
                            idx = ev.get("index", 0)
                            cb = ev.get("content_block") or {}
                            btype = cb.get("type")
                            if btype == "thinking":
                                blocks[idx] = {
                                    "type": "thinking", "text": "",
                                    "signature": cb.get("signature"),
                                    "sig_from_delta": False,
                                }
                                if cb.get("thinking"):
                                    blocks[idx]["text"] = cb["thinking"]
                                    yield ProviderDelta(
                                        kind="thinking", text=cb["thinking"],
                                        content_index=idx,
                                        signature=cb.get("signature"))
                            elif btype == "redacted_thinking":
                                data_blob = cb.get("data") or ""
                                blocks[idx] = {
                                    "type": "redacted_thinking",
                                    "data": data_blob,
                                }
                                yield ProviderDelta(
                                    kind="thinking", text="", content_index=idx,
                                    block=ThinkingBlock(
                                        thinking="", signature=data_blob, redacted=True
                                    ),
                                )
                            elif btype == "text":
                                blocks[idx] = {"type": "text", "text": ""}
                                if cb.get("text"):
                                    blocks[idx]["text"] = cb["text"]
                                    yield ProviderDelta(
                                        kind="text", text=cb["text"],
                                        content_index=idx)
                            elif btype == "tool_use":
                                raw_input = cb.get("input")
                                if not raw_input:
                                    args_seed = ""
                                elif isinstance(raw_input, str):
                                    args_seed = raw_input
                                else:
                                    args_seed = json.dumps(
                                        raw_input, ensure_ascii=False)
                                blocks[idx] = {
                                    "type": "tool_use", "id": cb.get("id"),
                                    "name": self._map_inbound_tool_name(cb.get("name") or "", reverse_map),
                                    "args": args_seed,
                                }
                            continue
                        if etype == "content_block_delta":
                            idx = ev.get("index", 0)
                            d = ev.get("delta") or {}
                            dtype = d.get("type")
                            slot = blocks.get(idx)
                            if dtype == "text_delta" and d.get("text"):
                                text = d["text"]
                                if slot is None:
                                    slot = {"type": "text", "text": ""}
                                    blocks[idx] = slot
                                slot["text"] += text
                                yield ProviderDelta(kind="text", text=text,
                                                    content_index=idx)
                            elif dtype == "thinking_delta" and d.get("thinking"):
                                text = d["thinking"]
                                sig = slot.get("signature") if slot else None
                                if slot is None:
                                    slot = {"type": "thinking", "text": "", "signature": None, "sig_from_delta": False}
                                    blocks[idx] = slot
                                slot["text"] += text
                                # 签名附在首条 thinking delta（agent 保留首见签名）
                                yield ProviderDelta(kind="thinking", text=text,
                                                    content_index=idx, signature=sig)
                            elif dtype == "signature_delta" and d.get("signature"):
                                if slot is None:
                                    slot = {"type": "thinking", "text": "", "signature": "", "sig_from_delta": True}
                                    blocks[idx] = slot
                                slot["signature"] = (slot.get("signature") or "") + d["signature"]
                                slot["sig_from_delta"] = True
                            elif dtype == "input_json_delta" and d.get("partial_json"):
                                if slot is None:
                                    slot = {"type": "tool_use", "id": None,
                                            "name": None, "args": ""}
                                    blocks[idx] = slot
                                slot["args"] += d["partial_json"]
                            continue
                        if etype == "content_block_stop":
                            idx = ev.get("index", 0)
                            slot = blocks.get(idx)
                            if slot and slot["type"] == "thinking" and slot.get("sig_from_delta"):
                                # Anthropic 在最后一个 thinking_delta 之后才下发 signature_delta，
                                # 在 block 结束时产出完整 ThinkingBlock 确保签名不丢失
                                yield ProviderDelta(
                                    kind="thinking", text="", content_index=idx,
                                    signature=slot.get("signature"),
                                    block=ThinkingBlock(
                                        thinking=slot.get("text", ""),
                                        signature=slot.get("signature"),
                                    ),
                                )
                            elif slot and slot["type"] == "tool_use" \
                                    and slot.get("id") and slot.get("name"):
                                yield ProviderDelta(
                                    kind="tool_use", text="", content_index=idx,
                                    block=ToolCallBlock(
                                        id=slot["id"], name=slot["name"],
                                        args=self._parse_tool_input(slot["args"])))
                            continue
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(f"provider request timed out: {exc}") from exc
        except ssl.SSLError as exc:
            # 见 _post：部分 TLS 错误会从 httpcore 直接透出。
            raise NetworkError(f"provider network failure: {exc}") from exc
        except httpx.TransportError as exc:
            raise NetworkError(f"provider network failure: {exc}") from exc

        if not seen_terminal and stop_reason is None:
            raise NetworkError(
                "Anthropic Messages stream ended unexpectedly before message_stop"
            )

        free_index = (max(blocks) + 1) if blocks else 0
        stream_provider_data["stop_reason"] = stop_reason
        yield ProviderDelta(
            kind="text", text="", content_index=free_index,
            usage=self._usage_from_anthropic(usage_raw) if usage_raw else None,
            provider_data=stream_provider_data,
            model=stream_model,
        )
