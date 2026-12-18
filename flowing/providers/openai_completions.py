"""``flowing.providers.openai_completions`` —— OpenAI Completions 格式家族。

.. rubric:: 功能介绍

框架基类 :class:`OpenAICompletionsProvider` 收拢 OpenAI 兼容 wire
format（chat/completions）的请求/响应映射；内置厂商 adapter（DeepSeek
/ Kimi / Groq / OpenRouter）各为一个子类，只覆写厂商差异（默认端点、
凭证来源、厂商特有字段）。设计要点（显式继承树、禁止 compat flags）
见 :mod:`flowing.providers` 包 docstring。

本格式家族的工具结果映射约定：TOOL 消息的 ``content`` 块直接映射——
消息级 ``tool_call_id`` → tool 消息的 ``tool_call_id`` 位；
``StructBlock`` 恒投影为 ``json.dumps(ensure_ascii=False)`` 文本；
Chat Completions 的 tool 消息为文本-only——消息中的媒体块转移到紧随
tool 消息的合成 user 消息（固定措辞提示）。

响应侧事实：思考内容无官方字段，线上存在四种方言
（``reasoning_content`` / ``reasoning_details`` / ``reasoning`` /
``reasoning_text``），本基类在响应中记住端点实际使用的方言，回放
（多轮历史中的思考块）时以同一 key 写回；``tool_calls`` 的
``function.arguments`` 是 JSON 字符串，解析失败抛
:class:`flowing.errors.InvalidRequestError`。

``reasoning_details`` 方言存在两种形态：字符串按原文进思考块；列表
（OpenRouter 对 Responses 系模型回传的 item 序列，元素形如
``{"type": "reasoning.summary", "summary": ...}`` 与
``{"type": "reasoning.encrypted", "data": ...}``）逐项解析——
summary 元素的 ``summary`` 字段按序拼接为可读思考文本，首个
encrypted 元素的完整 JSON 存进 :attr:`ThinkingBlock.signature`
（与 Responses 家族同机制，供多轮原样回放）；回放时思考文本包装为
summary 元素、signature 还原的 encrypted item 原样写回，思考内容与
加密思维链均不丢失。

.. seealso::

    :mod:`flowing.providers.anthropic_messages` 另一格式家族。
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
from flowing.providers._http import (
    extract_error_message,
    is_content_policy_error,
    is_context_length_error,
    is_quota_exhausted_error,
    merge_config_headers,
    parse_retry_after,
    resolve_timeout,
)
from flowing.message import (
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
from flowing.providers.provider import (
    ModelConfigField,
    Provider,
    ProviderConfigField,
    ProviderDelta,
    ProviderResponse,
    Usage,
)


def _parse_extra_body(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("extra_body must be a YAML mapping")
    return value


class _HttpResponseError(Exception):
    """传输层非 2xx 响应的内部载体（归类前的原始事实；不属异常层次）。

    ``_post`` （唯一网络点）在非 2xx 时抛出；``generate()`` 捕获后经
    ``_classify_error`` 归类为 :mod:`flowing.errors` 类型。mock
    transport 测试以抛出本异常模拟各状态码。
    """

    def __init__(self, status_code: int, body: Any = None,
                 headers: dict[str, str] | None = None) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code
        self.body = body
        self.headers = headers or {}




class OpenAICompletionsProvider(Provider):
    """OpenAI Completions 格式的框架基类（``api_format="openai_completions"``）。

    .. rubric:: 功能介绍

    所有 OpenAI 兼容端点 adapter 的基类：实现请求/响应格式映射——把
    :class:`flowing.context.Context` 的三个字段映射为 chat/completions
    请求体（system 消息、messages 数组、tools 声明），把响应映射为
    :class:`ProviderResponse`，并把原始用量归一为 :class:`flowing.providers.Usage`
    （``prompt_tokens`` → ``input``，
    ``fresh_input = prompt_tokens - cached_tokens``）。子类只覆写差异：
    默认端点（``default_base_url``）、
    凭证来源、厂商特有字段。

    本类不直接实例化使用——实例化发生在具体厂商子类的懒创建链上
    （一个 providers.yaml 条目一个实例，见 :class:`Provider`）。

    .. rubric:: 使用示例

    .. code-block:: python

        from flowing.providers import OpenAICompletionsProvider, register_provider

        @register_provider
        class MyEndpointProvider(OpenAICompletionsProvider):
            name = "my-endpoint"
            default_base_url = "https://llm.example.com/v1"

    .. rubric:: 行为要点

    - 请求映射：``Context.system_prompt`` 逐段成为 system 消息；
      ``Context.messages`` 逐条按 kind 映射 role；``Context.tools`` 经
      白名单组装为 function 声明；``model.max_output_tokens`` 非
      ``None`` 时写入 ``max_tokens``。
    - 消息元数据：USER / EVENT / PEER / SUBAGENT 均映射为普通 ``user``
      消息。请求只包含 role 与 content，不携带原始 kind 和 source；服务端
      无法区分这几类消息，也无法获知 source。SYSTEM 与 TOOL 使用各自的
      API 映射。
    - 通用透传：models.yaml 条目中的 ``extra_body`` 字段（进
      ``ModelConfig._extra``，不参与 Parsable 求值）为 dict 时原样
      合入请求体，承载厂商私有参数；非 dict 抛
      :class:`flowing.errors.InvalidRequestError`。合入顺序：基类
      固定字段 → ``extra_body`` → adapter 专有字段，同名键后者覆盖
      前者。
    - 响应映射：响应含 ``tool_calls`` → ``finish=False``，其余 →
      ``finish=True``；原始 ``finish_reason`` 保留在
      ``provider_data["stop_reason"]``。
    - Usage 归一：``input = prompt_tokens``、
      ``fresh_input = prompt_tokens - cached_tokens``、
      ``cache_read = cached_tokens``、``cache_write = 0``、
      ``output = completion_tokens``、``total_tokens = input + output``；
      原始用量字段全量保留在 ``Usage.raw``。
    - 不做厂商探测（如按 ``base_url`` 猜测能力）——厂商差异属于子类覆写。
    - 前缀缓存由 OpenAI 服务端自动处理，adapter 不发送任何缓存标记；
      ``PromptBlock.cache`` 对本格式只是字节稳定性提示，不产生请求级
      效果。
    - 多模态输入仅将 ``ImageBlock`` 编码为 ``image_url``；其他媒体类型
      在本地抛出 :class:`flowing.errors.InvalidRequestError`，避免错误地
      作为图片提交。
    - 子类可覆写 :meth:`_additional_headers` 添加厂商请求头，并覆写
      :meth:`_provider_data_from_chunk` 收集流式响应元数据。

    .. seealso::

        :class:`flowing.providers.Provider` 抽象契约。
        :class:`flowing.providers.anthropic_messages.AnthropicMessagesProvider`
            另一格式家族基类。
    """

    api_format: ClassVar[str] = "openai_completions"
    known_model_fields: ClassVar[frozenset[str]] = frozenset()
    model_fields: ClassVar[tuple[ModelConfigField, ...]] = (
        ModelConfigField(
            name="extra_body",
            prompt="Additional request fields (YAML mapping)",
            parser=_parse_extra_body,
        ),
    )
    """配置工具可展示的 OpenAI 兼容扩展请求体字段。"""
    default_base_url: ClassVar[str | None] = None
    """子类覆写：厂商官方端点；条目配 ``base_url`` 时以条目为准（代理场景）。"""
    supports_stream_options: ClassVar[bool] = True
    """子类可设为 ``False``（如 Mistral）以抑制 ``stream_options`` 字段。"""
    config_fields: ClassVar[tuple[ProviderConfigField, ...]] = (
        ProviderConfigField(
            name="base_url",
            prompt="API endpoint",
            default_factory=lambda adapter_cls: adapter_cls.default_base_url,
            persist_default=False,
        ),
    )
    """本协议家族的配置项描述；端点默认值由具体 adapter 动态提供。"""

    _reasoning_dialect: str | None
    """入站扫描记住的思考方言 key（``reasoning_content`` / ``reasoning`` /
    ``reasoning_text`` / ``reasoning_details``），历史回放时同方言回写。"""

    # ── 网络点（唯一）──────────────────────────────────────────────────

    async def _post(self, path: str, body: dict) -> dict:
        """发起一次 POST 并返回解析后的 JSON（唯一网络点，子类/测试可覆写）。

        行为边界：非 2xx → :class:`_HttpResponseError` （归类在调用方）；
        超时 → :class:`ProviderTimeoutError`；传输层失败 →
        :class:`NetworkError`。OAuth 条目首次遇 401 时触发单次强制刷新重试。
        """
        import httpx

        for attempt in range(2):
            auth = await self.resolve_auth(force_refresh=(attempt == 1))
            base_url = auth.base_url or self.config.get("base_url") or self.default_base_url
            if not base_url:
                raise FlowingError(
                    f"provider entry is missing base_url (adapter {self.name!r} has no official default endpoint)")
            headers = {"Content-Type": "application/json"}
            if auth.api_key:
                headers["Authorization"] = f"Bearer {auth.api_key}"
            headers.update(auth.headers)
            headers.update(self._additional_headers())
            merge_config_headers(headers, self.config)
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
        """返回可合并到普通 POST 与 SSE 请求的厂商请求头。

        基类默认空映射，不改变既有 adapter 的请求头；子类返回值在
        ``Authorization`` 等基础头之后合并。
        """
        return {}

    # ── 请求映射（Context → chat/completions 请求体）────────────────────

    def _build_request(self, context: Context, model: ModelConfig) -> dict:
        """把 ``Context`` 三字段与模型规格映射为 chat/completions 请求体。"""
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": seg.content}
            for seg in context.system_prompt
        ]
        for msg in context.messages:
            messages.extend(self._map_message(msg))
        body: dict[str, Any] = {"model": model.model, "messages": messages}
        if context.tools:
            body["tools"] = [self._map_tool(d) for d in context.tools]
        if model.max_output_tokens is not None:
            body["max_tokens"] = model.max_output_tokens
        extra_body = model._extra.get("extra_body")
        if extra_body is not None:
            if not isinstance(extra_body, dict):
                raise InvalidRequestError(
                    f"models.yaml extra_body must be a mapping, "
                    f"got {type(extra_body).__name__}")
            body.update(extra_body)
        return body

    def _map_tool(self, definition) -> dict:
        """白名单组装：只取 name/description/parameters 三已知字段。"""
        params = definition.params_schema or {}
        return {
            "type": "function",
            "function": {
                "name": definition.name,
                "description": definition.description,
                "parameters": {
                    "type": "object",
                    "properties": params,
                    "required": [k for k, v in params.items() if "default" not in v],
                },
            },
        }

    def _map_content_blocks(self, msg: Message) -> tuple[str, list[MediaBlock]]:
        """纯内容块 → 拼接文本 + 媒体块列表（TOOL 消息文本-only 的预处理）。"""
        parts: list[str] = []
        media: list[MediaBlock] = []
        for block in msg.content:
            if isinstance(block, MediaBlock):
                media.append(block)
            elif isinstance(block, StructBlock):
                # StructBlock 恒投影为 json.dumps 文本（所有 adapter 统一）
                parts.append(json.dumps(block.data, ensure_ascii=False))
            elif isinstance(block, TextBlock):
                parts.append(block.text)
        return "".join(parts), media

    def _map_user_content(self, msg: Message) -> Any:
        """映射 user 内容；图片生成 ``image_url``，不支持媒体本地报错。"""
        text, media = self._map_content_blocks(msg)
        if not media:
            return text
        parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
        for m in media:
            parts.append(self._image_part(m))
        return parts

    def _image_part(self, media: MediaBlock) -> dict[str, Any]:
        """把静态图像编码为 OpenAI ``image_url`` part；拒绝其他媒体类型。"""
        if not isinstance(media, ImageBlock):
            raise InvalidRequestError(
                f"openai_completions does not support {media.type!r} media input")
        mime = media.mime_type or "application/octet-stream"
        return {"type": "image_url", "image_url": {
            "url": f"data:{mime};base64,{media.data}"}}

    @staticmethod
    def _is_reasoning_details_signature(signature: str | None) -> bool:
        """判断 ``ThinkingBlock.signature`` 是否承载 OpenRouter ``reasoning_details`` 结构。"""
        if not signature:
            return False
        s = signature.lstrip()
        if not (s.startswith("{") or s.startswith("[")):
            return False
        try:
            parsed = json.loads(s)
        except json.JSONDecodeError:
            return False
        if isinstance(parsed, dict):
            t = parsed.get("type")
            return isinstance(t, str) and t.startswith("reasoning.")
        if isinstance(parsed, list) and parsed:
            return all(
                isinstance(x, dict) and isinstance(x.get("type"), str)
                and x["type"].startswith("reasoning.")
                for x in parsed
            )
        return False

    def _replay_reasoning_details(self, blocks: list[ThinkingBlock]) -> list:
        """``reasoning_details`` 方言回放（无状态支持单对象与完整列表形态）。"""
        items: list[Any] = []
        for block in blocks:
            parsed: Any = None
            if block.signature:
                try:
                    parsed = json.loads(block.signature)
                except json.JSONDecodeError:
                    parsed = None
            if isinstance(parsed, list) and parsed:
                # 完整 reasoning_details 数组（含 reasoning.text / 多条 encrypted / summary）原样还原
                for item in parsed:
                    if isinstance(item, dict):
                        items.append(dict(item))
                continue
            if block.thinking:
                items.append({"type": "reasoning.summary",
                              "summary": block.thinking,
                              "format": "openai-responses-v1"})
            if isinstance(parsed, dict):
                items.append(parsed)
        return items

    @staticmethod
    def _apply_anthropic_cache_control(
        body: dict[str, Any], *, ttl: str | None = None
    ) -> None:
        """按 pi-ai 规则在 OpenAI Completions 请求体注入 Anthropic ``cache_control``。

        注入位置：
        1. 首条 ``system`` / ``developer`` 消息；
        2. 最后一个 ``tools`` 定义；
        3. 倒序最后一条含非空文本的 ``user`` / ``assistant`` / ``tool`` 消息。
        """
        cc: dict[str, Any] = {"type": "ephemeral"}
        if ttl == "1h":
            cc["ttl"] = "1h"

        messages = body.get("messages")
        if isinstance(messages, list):
            for msg in messages:
                if msg.get("role") in ("system", "developer"):
                    content = msg.get("content")
                    if isinstance(content, str) and content:
                        msg["content"] = [{"type": "text", "text": content, "cache_control": dict(cc)}]
                    elif isinstance(content, list):
                        for part in reversed(content):
                            if isinstance(part, dict) and part.get("type") == "text":
                                part["cache_control"] = dict(cc)
                                break
                    break

            for msg in reversed(messages):
                if msg.get("role") not in ("user", "assistant", "tool"):
                    continue
                content = msg.get("content")
                if isinstance(content, str) and content:
                    msg["content"] = [{"type": "text", "text": content, "cache_control": dict(cc)}]
                    break
                if isinstance(content, list):
                    tagged = False
                    for part in reversed(content):
                        if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                            part["cache_control"] = dict(cc)
                            tagged = True
                            break
                    if tagged:
                        break

        tools = body.get("tools")
        if isinstance(tools, list) and tools:
            last_tool = tools[-1]
            if isinstance(last_tool, dict):
                last_tool["cache_control"] = dict(cc)

    def _map_message(self, msg: Message) -> list[dict[str, Any]]:
        """单条消息 → chat/completions messages 数组元素（一对多：媒体转移）。"""
        if msg.kind is MessageKind.PROVIDER:
            out: dict[str, Any] = {"role": "assistant"}
            text_parts: list[str] = []
            tool_calls: list[dict[str, Any]] = []
            thinking_blocks: list[ThinkingBlock] = []
            for block in msg.content:
                if isinstance(block, ToolCallBlock):
                    tc_dict: dict[str, Any] = {
                        "id": block.id, "type": "function",
                        "function": {"name": block.name,
                                     "arguments": json.dumps(block.args, ensure_ascii=False)},
                    }
                    if block.thought_signature:
                        tc_dict["extra_content"] = {
                            "google": {"thought_signature": block.thought_signature}
                        }
                    tool_calls.append(tc_dict)
                elif isinstance(block, ThinkingBlock):
                    thinking_blocks.append(block)
                elif isinstance(block, StructBlock):
                    text_parts.append(json.dumps(block.data, ensure_ascii=False))
                elif isinstance(block, TextBlock):
                    text_parts.append(block.text)
            out["content"] = "".join(text_parts) or None
            if tool_calls:
                out["tool_calls"] = tool_calls
            if thinking_blocks:
                # 优先按已识别方言写回；若进程重启后 _reasoning_dialect 为 None，
                # 但签名本身携带 reasoning_details 结构，仍无状态原样回放。
                has_details_sig = any(
                    self._is_reasoning_details_signature(b.signature)
                    for b in thinking_blocks
                )
                if self._reasoning_dialect == "reasoning_details" or (
                    self._reasoning_dialect is None and has_details_sig
                ):
                    out["reasoning_details"] = self._replay_reasoning_details(
                        thinking_blocks)
                elif self._reasoning_dialect:
                    out[self._reasoning_dialect] = "".join(
                        b.thinking for b in thinking_blocks)
            return [out]
        if msg.kind is MessageKind.TOOL:
            # Chat Completions 的 tool 消息为文本-only → 媒体转移：媒体块
            # 攒入紧随 tool 消息的合成 user 消息（固定措辞提示）
            text, media = self._map_content_blocks(msg)
            tool_msg = {"role": "tool", "tool_call_id": msg.tool_call_id,
                        "content": text}
            if not media:
                return [tool_msg]
            follow_up = {"role": "user", "content": [
                {"type": "text",
                 "text": "[The tool results above include the following media content]"},
                *[self._image_part(m) for m in media],
            ]}
            return [tool_msg, follow_up]
        if msg.kind is MessageKind.SYSTEM:
            text, _ = self._map_content_blocks(msg)
            return [{"role": "system", "content": text}]
        # USER / EVENT / PEER / SUBAGENT → user
        return [{"role": "user", "content": self._map_user_content(msg)}]

    # ── 响应映射（chat/completions 响应 → ProviderResponse）──────────────

    _PLAIN_REASONING_KEYS: ClassVar[tuple[str, ...]] = (
        "reasoning_content", "reasoning", "reasoning_text")
    _REASONING_KEYS: ClassVar[tuple[str, ...]] = (
        "reasoning_content", "reasoning_details", "reasoning", "reasoning_text")
    """思考无官方字段的线上方言四种——入站扫描顺序（先见者胜出并记住）。"""

    @staticmethod
    def _merge_reasoning_detail(
        acc: list[dict[str, Any]], item: dict[str, Any]
    ) -> None:
        """按 pi-ai 规则增量合并流式 ``reasoning_details`` 条目。"""
        item_type = item.get("type")
        if item_type == "reasoning.text":
            text = item.get("text")
            sig = item.get("signature")
            if acc and acc[-1].get("type") == "reasoning.text" and (
                acc[-1].get("index") is None
                or item.get("index") is None
                or acc[-1].get("index") == item.get("index")
            ):
                if isinstance(text, str):
                    acc[-1]["text"] = str(acc[-1].get("text") or "") + text
                if isinstance(sig, str) and sig and not acc[-1].get("signature"):
                    acc[-1]["signature"] = sig
                for k in ("id", "format", "index"):
                    if acc[-1].get(k) is None and item.get(k) is not None:
                        acc[-1][k] = item[k]
                return
            acc.append(dict(item))
            return
        if item_type == "reasoning.summary":
            summary = item.get("summary")
            if acc and acc[-1].get("type") == "reasoning.summary" and (
                acc[-1].get("index") is None
                or item.get("index") is None
                or acc[-1].get("index") == item.get("index")
            ):
                if isinstance(summary, str):
                    acc[-1]["summary"] = str(acc[-1].get("summary") or "") + summary
                for k in ("id", "format", "index"):
                    if acc[-1].get(k) is None and item.get(k) is not None:
                        acc[-1][k] = item[k]
                return
            acc.append(dict(item))
            return
        # reasoning.encrypted 及其他类型离散保留
        acc.append(dict(item))

    @classmethod
    def _encode_reasoning_details_signature(
        cls, merged: list[dict[str, Any]]
    ) -> str | None:
        """从合并后的 ``reasoning_details`` 生成 ``ThinkingBlock.signature``。

        - 仅有单个 ``reasoning.encrypted`` 且不含 ``reasoning.text`` 时，保持单对象
          JSON 字符串（向后兼容既有契约）；
        - 含多条 ``reasoning.encrypted`` 或任何 ``reasoning.text`` 时，存完整数组 JSON。
        """
        encrypted = [x for x in merged if x.get("type") == "reasoning.encrypted"]
        text_items = [x for x in merged if x.get("type") == "reasoning.text"]
        if not encrypted and not text_items:
            return None
        if len(encrypted) == 1 and not text_items:
            return json.dumps(encrypted[0], ensure_ascii=False)
        return json.dumps(merged, ensure_ascii=False)

    @classmethod
    def _parse_reasoning_details(cls, items: list) -> tuple[str, str | None]:
        """``reasoning_details`` 列表形态逐项解析。

        - ``reasoning.summary``：提取 ``summary`` 拼入思考文本；
        - ``reasoning.text``：提取 ``text`` 拼入思考文本，保留 ``signature``；
        - ``reasoning.encrypted``：完整保留全部加密项进 signature（单条存对象 JSON，
          多条或含带签名 ``reasoning.text`` 时存完整列表 JSON）。
        """
        texts: list[str] = []
        merged: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                texts.append(json.dumps(item, ensure_ascii=False))
                continue
            item_type = item.get("type")
            if item_type == "reasoning.summary":
                summary = item.get("summary")
                texts.append(summary if isinstance(summary, str)
                             else json.dumps(item, ensure_ascii=False))
                cls._merge_reasoning_detail(merged, item)
            elif item_type == "reasoning.text":
                text = item.get("text")
                texts.append(text if isinstance(text, str)
                             else json.dumps(item, ensure_ascii=False))
                cls._merge_reasoning_detail(merged, item)
            elif item_type == "reasoning.encrypted":
                cls._merge_reasoning_detail(merged, item)
            else:
                texts.append(json.dumps(item, ensure_ascii=False))
                merged.append(dict(item))
        return "".join(texts), cls._encode_reasoning_details_signature(merged)

    def _validate_completion(
        self,
        finish_reason: str | None,
        native_finish_reason: str | None,
        has_visible_output: bool,
        provider_data: dict[str, Any],
    ) -> None:
        """响应完成态校验钩子（供子类如 OpenRouter 识别静默空响应或原生异常）。"""
        if native_finish_reason is not None:
            provider_data["native_finish_reason"] = native_finish_reason
        if finish_reason in ("error", "network_error"):
            detail = f" (native_finish_reason: {native_finish_reason})" if native_finish_reason else ""
            raise ServerError(f"Provider returned finish_reason: {finish_reason}{detail}")

    def _cost_from_usage(self, raw_usage: dict) -> float | None:
        """从原始 usage 提取计费金额（USD）；默认 ``None``，子类可覆写。"""
        return None

    def _map_response(self, resp: dict) -> ProviderResponse:
        """录制/真实响应 dict → ``ProviderResponse`` （usage 附着到消息）。"""
        choice = resp["choices"][0]
        raw_msg = choice.get("message") or {}
        blocks: list = []
        # 思考方言入站扫描：独立提取纯文本思考与结构化 reasoning_details，
        # 避免 reasoning_content 与 reasoning_details 共存时互相覆盖/丢失签名。
        raw_details = raw_msg.get("reasoning_details")
        plain_text: str | None = None
        plain_key: str | None = None
        for key in self._PLAIN_REASONING_KEYS:
            value = raw_msg.get(key)
            if value:
                plain_key = key
                plain_text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
                break
        if isinstance(raw_details, list) and raw_details:
            self._reasoning_dialect = "reasoning_details"
            detail_text, sig = self._parse_reasoning_details(raw_details)
            blocks.append(ThinkingBlock(thinking=detail_text or (plain_text or ""), signature=sig))
        elif raw_details and isinstance(raw_details, str):
            self._reasoning_dialect = "reasoning_details"
            blocks.append(ThinkingBlock(thinking=raw_details))
        elif plain_text is not None:
            self._reasoning_dialect = plain_key
            blocks.append(ThinkingBlock(thinking=plain_text))
        has_visible_text = bool(
            isinstance(raw_msg.get("content"), str) and raw_msg["content"].strip()
        )
        if raw_msg.get("content"):
            blocks.append(TextBlock(text=raw_msg["content"]))
        has_tool_call = False
        for tc in raw_msg.get("tool_calls") or []:
            has_tool_call = True
            try:
                args = json.loads(tc["function"].get("arguments") or "{}")
            except json.JSONDecodeError as exc:
                raise InvalidRequestError(
                    f"tool_call arguments are not valid JSON: {exc}") from exc
            thought_sig = (
                (tc.get("extra_content") or {}).get("google") or {}
            ).get("thought_signature")
            blocks.append(ToolCallBlock(
                id=tc["id"], name=tc["function"]["name"], args=args,
                thought_signature=thought_sig if isinstance(thought_sig, str) else None))
        msg = Message(kind=MessageKind.PROVIDER, content=blocks)
        raw_usage = resp.get("usage")
        if raw_usage:   # usage 附着契约：唯一权威落点是 message.usage
            msg.usage = self._usage_from_raw(raw_usage)
        finish_reason = choice.get("finish_reason")
        native_finish_reason = choice.get("native_finish_reason")
        provider_data: dict[str, Any] = {"stop_reason": finish_reason}
        self._validate_completion(
            finish_reason,
            native_finish_reason if isinstance(native_finish_reason, str) and native_finish_reason else None,
            has_visible_text or has_tool_call,
            provider_data,
        )
        return ProviderResponse(
            message=msg,
            model=resp.get("model", ""),
            finish=not has_tool_call,   # 默认准则：有 tool_call → False
            provider_data=provider_data,
        )

    # ── 错误归类（_HttpResponseError → flowing.errors 类型）──────────────

    def _classify_error(self, exc: "_HttpResponseError") -> ProviderError:
        """HTTP 状态码 → 异常分类（分类表见包 docstring；不重试不兜底）。"""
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
        if status == 422:
            if is_context_length_error(message):
                return ContextLengthError(message, **kwargs)
            return InvalidRequestError(message, **kwargs)
        if status >= 500:
            return ServerError(message, **kwargs)
        return ProviderError(message, **kwargs)

    # ── 契约方法 ─────────────────────────────────────────────────────────

    def __init__(self, config) -> None:
        super().__init__(config)
        self._reasoning_dialect = None   # 入站扫描前未知；不建连接（零启动成本）

    def _endpoint_path(self, model: ModelConfig) -> str:
        """返回请求路径（子类如 Azure 可覆写以附带 api-version）。"""
        return "/chat/completions"

    async def generate(
        self, context: Context, model: ModelConfig
    ) -> ProviderResponse:
        body = self._build_request(context, model)
        try:
            resp = await self._post(self._endpoint_path(model), body)
        except _HttpResponseError as exc:
            raise self._classify_error(exc) from exc
        return self._map_response(resp)

    def _usage_from_raw(self, raw_usage: dict) -> "Usage | None":
        """原始 usage dict → 归一 :class:`flowing.providers.Usage`（流 / 非流共用，口径一致）。

        cache 读取按厂商方言取值：OpenAI 系 ``prompt_tokens_details.cached_tokens``，
        无则回退 DeepSeek 的 ``prompt_cache_hit_tokens`` 与 Kimi 顶层
        ``cached_tokens``。统计口径与非流式原实现一致：``input`` 为含
        cache 读的毛输入，``fresh_input = input - cache_read``。
        """
        if not raw_usage:
            return None
        details = raw_usage.get("prompt_tokens_details") or {}
        cached = details.get("cached_tokens")
        if cached is None:
            cached = raw_usage.get("prompt_cache_hit_tokens")   # DeepSeek 顶层字段
        if cached is None:
            cached = raw_usage.get("cached_tokens")   # Kimi 顶层字段
        cached = cached or 0
        cache_write = details.get("cache_write_tokens") or 0
        prompt = raw_usage.get("prompt_tokens") or 0
        completion = raw_usage.get("completion_tokens") or 0
        reasoning_tokens = (
            (raw_usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
            or raw_usage.get("reasoning_tokens")
            or 0
        )
        total = raw_usage.get("total_tokens")
        return Usage(
            input=prompt,
            fresh_input=max(0, prompt - cached - cache_write),
            output=completion,
            cache_read=cached,
            cache_write=cache_write,
            reasoning=reasoning_tokens,
            total_tokens=total if isinstance(total, int) else (prompt + completion),
            raw=dict(raw_usage),
            cost=self._cost_from_usage(raw_usage),
        )

    # ── 流式（真 SSE）：正文 / 思考 / 工具调用逐 delta ───────────────────

    def _stream_headers(self) -> dict[str, str]:
        """流式请求头（多出 ``Accept: text/event-stream``）。"""
        headers = {"Content-Type": "application/json",
                   "Accept": "text/event-stream"}
        credential = self.get_credential()   # 凭证唯一入口，每次读取
        if credential:
            headers["Authorization"] = f"Bearer {credential}"
        headers.update(self._additional_headers())
        return headers

    def _provider_data_from_chunk(self, chunk: dict[str, Any]) -> dict[str, Any]:
        """提取单个 JSON SSE chunk 的厂商元数据；基类默认返回空映射。

        ``generate_stream`` 在解析每个有效 JSON chunk 后、检查 choices
        前调用，因此无 choices 的 usage / metadata chunk 也可被子类读取。
        """
        return {}

    def _parse_tool_args(self, raw: str) -> dict:
        """流式累积的工具参数 → 对象；委托 ``_http.parse_streaming_tool_args``。"""
        from flowing.providers._http import parse_streaming_tool_args

        return parse_streaming_tool_args(raw)

    async def generate_stream(
        self, context: Context, model: ModelConfig
    ) -> Any:
        """真 SSE 流式覆写：逐 delta 产出正文 / 思考 / 工具调用。

        替代基类“一次 generate() 包成单条 text delta”的回退——OpenAI /
        DeepSeek 家族的 chat/completions ``stream=true`` 响应在此逐 chunk
        解析。chunk 形态（``data: <json>``，``[DONE]`` 收尾）：

        - 思考：``choices[0].delta.<方言>``（DeepSeek ``reasoning_content``），
          按 :attr:`_REASONING_KEYS` 顺序首个非空者胜出，逐段产出
          ``kind="thinking"`` delta；记住方言供出站同 key 回写。
          ``reasoning_details`` 为列表时逐项解析（见
          :meth:`_parse_reasoning_details`）：summary 文本逐段产出
          thinking delta，encrypted item JSON 以空文本 thinking delta 的
          ``signature`` 携带（agent 累积时保留进 ``ThinkingBlock.signature``）。
        - 正文：``delta.content`` 非空 → ``kind="text"`` delta。
        - 工具：``delta.tool_calls[]`` 按流式 ``index``（缺省回退 ``id``）
          累积，首现的 ``id``/``name`` 生效、``function.arguments`` 逐段
          拼接；流结束后整段解析为参数对象，以携带完整
          :class:`ToolCallBlock` 的 ``block`` delta 产出。
        - 用量 / finish：请求带 ``stream_options.include_usage``；任一 chunk
          顶层 ``usage`` 覆盖末帧用量（可能出现在空 ``choices`` 的独立
          chunk 或 DeepSeek 的 finish chunk）；``finish_reason`` 经末帧
          ``provider_data["stop_reason"]`` 透出（completed 结局的
          finish_reason 来源，见 :meth:`flowing.agent.Agent.provider_gen`）。

        块 content_index 按“首现顺序”动态分配（pi 同款），与文本分块
        单一化一致——同一逻辑块的所有 delta 共享同一 index，agent 累积时
        依此归位。非 2xx / chunk 内 ``error`` 按 :meth:`_classify_error`
        归类上抛；超时 / 传输层失败同 :meth:`generate`。
        """
        import httpx
        from flowing.providers._http import open_stream_with_oauth_retry

        body = self._build_request(context, model)
        body["stream"] = True
        if self.supports_stream_options:
            body["stream_options"] = {"include_usage": True}

        def _build_stream_call(auth: Any) -> tuple[str, dict[str, str], dict[str, Any]]:
            base_url = auth.base_url or self.config.get("base_url") or self.default_base_url
            if not base_url:
                raise FlowingError(
                    f"provider entry is missing base_url (adapter {self.name!r} has no official default endpoint)")
            url = f"{str(base_url).rstrip('/')}{self._endpoint_path(model)}"
            headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
            if auth.api_key:
                headers["Authorization"] = f"Bearer {auth.api_key}"
            headers.update(auth.headers)
            headers.update(self._additional_headers())
            merge_config_headers(headers, self.config)
            return url, headers, {"json": body}

        cidx = {"next": 0}
        think_idx = {"v": None}     # 思考块 content_index
        text_idx = {"v": None}      # 正文块 content_index
        tools: dict[object, dict] = {}   # stream index/id -> {idx,id,name,args,thought_sig}
        finish_reason = None
        seen_done = False
        native_finish_reason: str | None = None
        stream_model: str | None = None
        has_visible_text = False
        streamed_reasoning_details: list[dict[str, Any]] = []
        streamed_thinking_text: list[str] = []
        last_usage: dict | None = None
        stream_provider_data: dict[str, Any] = {}

        async def _alloc() -> int:
            i = cidx["next"]
            cidx["next"] += 1
            return i

        async def _finalize_tools():
            # 流结束后按分配序把工具块作为 block delta 产出（参数整段解析）
            for key in sorted(tools, key=lambda k: tools[k]["idx"]):
                slot = tools[key]
                if slot["id"] is None or slot["name"] is None:
                    continue   # 残缺工具调用（缺 id/name）不产块
                block = ToolCallBlock(
                    id=slot["id"], name=slot["name"],
                    args=self._parse_tool_args(slot["args"]),
                    thought_signature=slot.get("thought_sig"))
                yield ProviderDelta(kind="tool_use", text="",
                                    content_index=slot["idx"], block=block)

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
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            seen_done = True
                            break
                        try:
                            chunk = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(chunk, dict):
                            continue
                        if chunk.get("error"):
                            err_obj = chunk["error"]
                            raw_code = err_obj.get("code") if isinstance(err_obj, dict) else None
                            parsed_code: int | None = None
                            if isinstance(raw_code, int) and not isinstance(raw_code, bool):
                                parsed_code = raw_code
                            elif isinstance(raw_code, str) and raw_code.isdigit():
                                parsed_code = int(raw_code)
                            raw_status = chunk.get("status")
                            status_code = (
                                parsed_code
                                if parsed_code is not None and parsed_code >= 400
                                else (raw_status if isinstance(raw_status, int) else 400)
                            )
                            raise self._classify_error(_HttpResponseError(
                                status_code,
                                {"error": err_obj}, {}))
                        if isinstance(chunk.get("model"), str) and chunk["model"]:
                            stream_model = chunk["model"]
                        stream_provider_data.update(
                            self._provider_data_from_chunk(chunk))
                        if chunk.get("usage") is not None:
                            last_usage = chunk["usage"]
                        choices = chunk.get("choices") or []
                        if not choices:
                            continue   # 独立 usage chunk（choices 为空）
                        choice = choices[0]
                        if choice.get("usage") is not None:
                            last_usage = choice["usage"]
                        if choice.get("finish_reason") is not None:
                            finish_reason = choice["finish_reason"]
                        if isinstance(choice.get("native_finish_reason"), str) and choice["native_finish_reason"]:
                            native_finish_reason = choice["native_finish_reason"]
                        delta = choice.get("delta") or {}
                        # 独立提取 reasoning_details 与纯文本思考，防止共存时丢失签名或文本
                        rv_details = delta.get("reasoning_details")
                        detail_text_emitted = False
                        if isinstance(rv_details, list) and rv_details:
                            self._reasoning_dialect = "reasoning_details"
                            if think_idx["v"] is None:
                                think_idx["v"] = await _alloc()
                            for item in rv_details:
                                if isinstance(item, dict):
                                    self._merge_reasoning_detail(streamed_reasoning_details, item)
                            text, sig = self._parse_reasoning_details(rv_details)
                            if text:
                                detail_text_emitted = True
                                streamed_thinking_text.append(text)
                                yield ProviderDelta(kind="thinking", text=text,
                                                    content_index=think_idx["v"])
                            if sig is not None:
                                yield ProviderDelta(kind="thinking", text="",
                                                    content_index=think_idx["v"],
                                                    signature=sig)
                        elif isinstance(rv_details, str) and rv_details:
                            self._reasoning_dialect = "reasoning_details"
                            if think_idx["v"] is None:
                                think_idx["v"] = await _alloc()
                            detail_text_emitted = True
                            streamed_thinking_text.append(rv_details)
                            yield ProviderDelta(kind="thinking", text=rv_details,
                                                content_index=think_idx["v"])
                        if not detail_text_emitted:
                            for key in self._PLAIN_REASONING_KEYS:
                                rv = delta.get(key)
                                if not rv:
                                    continue
                                if self._reasoning_dialect is None:
                                    self._reasoning_dialect = key
                                if think_idx["v"] is None:
                                    think_idx["v"] = await _alloc()
                                text = rv if isinstance(rv, str) else json.dumps(
                                    rv, ensure_ascii=False)
                                streamed_thinking_text.append(text)
                                yield ProviderDelta(kind="thinking", text=text,
                                                    content_index=think_idx["v"])
                                break
                        content = delta.get("content")
                        if content:
                            if isinstance(content, str) and content.strip():
                                has_visible_text = True
                            if text_idx["v"] is None:
                                text_idx["v"] = await _alloc()
                            yield ProviderDelta(kind="text", text=content,
                                                content_index=text_idx["v"])
                        for tc in delta.get("tool_calls") or []:
                            sidx = tc.get("index")
                            key = sidx if sidx is not None else tc.get("id")
                            if key is None:
                                continue
                            slot = tools.setdefault(
                                key, {"idx": None, "id": None, "name": None, "args": "", "thought_sig": None})
                            if slot["idx"] is None:
                                slot["idx"] = await _alloc()
                            if slot["id"] is None and tc.get("id"):
                                slot["id"] = tc["id"]
                            fn = tc.get("function") or {}
                            if slot["name"] is None and fn.get("name"):
                                slot["name"] = fn["name"]
                            slot["args"] += fn.get("arguments") or ""
                            tsig = ((tc.get("extra_content") or {}).get("google") or {}).get("thought_signature")
                            if isinstance(tsig, str) and tsig and slot["thought_sig"] is None:
                                slot["thought_sig"] = tsig
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(f"provider request timed out: {exc}") from exc
        except ssl.SSLError as exc:
            # 见 _post：部分 TLS 错误会从 httpcore 直接透出。
            raise NetworkError(f"provider network failure: {exc}") from exc
        except httpx.TransportError as exc:
            raise NetworkError(f"provider network failure: {exc}") from exc

        if not seen_done and finish_reason is None:
            raise NetworkError(
                "OpenAI Completions stream ended unexpectedly before finish_reason or [DONE]"
            )

        # 若流中收集到多条 encrypted 或带签名 reasoning.text，用完整 ThinkingBlock 定型
        if think_idx["v"] is not None and streamed_reasoning_details:
            final_sig = self._encode_reasoning_details_signature(streamed_reasoning_details)
            if final_sig is not None and final_sig.startswith("["):
                yield ProviderDelta(
                    kind="thinking", text="", content_index=think_idx["v"],
                    block=ThinkingBlock(
                        thinking="".join(streamed_thinking_text),
                        signature=final_sig,
                    ),
                )

        # 流结束：先产工具块（整段参数），再校验完成态并产末帧（usage + finish_reason）
        has_tools = False
        async for d in _finalize_tools():
            has_tools = True
            yield d
        stream_provider_data["stop_reason"] = finish_reason
        self._validate_completion(
            finish_reason,
            native_finish_reason,
            has_visible_text or has_tools,
            stream_provider_data,
        )
        yield ProviderDelta(
            kind="text", text="", content_index=cidx["next"],   # 未使用 index：末帧只载 usage/finish，不污染已累积块
            usage=self._usage_from_raw(last_usage) if last_usage else None,
            provider_data=stream_provider_data,
            model=stream_model,
        )
