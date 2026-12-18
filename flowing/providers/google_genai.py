"""``flowing.providers.google_genai`` —— Google Gemini / Vertex AI 原生格式家族。

实现参考：pi-ai（commit ``356d346e4``）``packages/ai/src/api/google-generative-ai.ts``、
``google-vertex.ts`` 与 ``google-shared.ts``。

本模块包含：
- :class:`GoogleGenAIProvider`（``api_format="google_generative_ai"``）：纯 ``httpx`` 实现
  Gemini ``generateContent`` / ``streamGenerateContent?alt=sse`` 协议；
- :class:`GoogleProvider`（``name="google"``，默认
  ``https://generativelanguage.googleapis.com/v1beta``，``x-goog-api-key`` 认证）；
- :class:`GoogleVertexProvider`（``name="google-vertex"``，Vertex AI 端点，支持
  ``project`` / ``location``、Express Mode、API Key 与 Bearer Token 认证）。

.. rubric:: 隐式上下文清洗

发送前本 adapter 会对上下文执行以下隐式清洗：
1. **连续工具结果归并**：连续多条 ``TOOL`` 消息合并为单条 ``role: "user"`` turn，并从
   前序 ``ToolCallBlock`` 自动回填 ``functionResponse.name``；
2. **Gemini < 3 工具结果图片转移**：Gemini 3+ 将工具结果图片内嵌于 ``functionResponse.parts``，
   Gemini < 3 自动将图片拆出为紧随其后的合成 ``user`` 消息（前缀 ``"Tool result image:"``）；
   纯图片工具结果自动补文本 ``"(see attached image)"``；
3. **非法 ``thoughtSignature`` 过滤**：不符合 base64 规则（非 4 字节对齐或含非法字符）的
   ``thoughtSignature`` 在回放时静默省略，避免触发 Google ``TYPE_BYTES`` 400 错误；
4. **对话内 ``SYSTEM`` 降级与空消息兜底**：``context.messages`` 内的 ``MessageKind.SYSTEM``
   映射为 ``role: "user"``；空 ``user`` 消息补 ``[{"text": ""}]``；
5. **入站重复工具调用 ID 去重**：单次响应中若出现重复的 ``functionCall.id``，自动生成
   唯一 ID 替换。
"""

from __future__ import annotations

import json
import os
import re
import ssl
from typing import Any, ClassVar
import uuid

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
    register_provider,
)

_BASE64_SIG_RE = re.compile(r"^[A-Za-z0-9+/]+={0,2}$")
_GEMINI_3_RE = re.compile(r"gemini-3(?:\.\d+)?-(?:pro|flash)", re.I)
_GEMINI_MAJOR_RE = re.compile(r"gemini(?:-live)?-(\d+)", re.I)
_GEMMA_4_RE = re.compile(r"gemma-?4", re.I)

_ERROR_FINISH_REASONS: frozenset[str] = frozenset({
    "SAFETY",
    "PROHIBITED_CONTENT",
    "BLOCKLIST",
    "SPII",
    "RECITATION",
    "MODEL_ARMOR",
    "MALFORMED_FUNCTION_CALL",
    "MISSING_THOUGHT_SIGNATURE",
    "UNEXPECTED_TOOL_CALL",
})

_CONTENT_POLICY_FINISH_REASONS: frozenset[str] = frozenset({
    "SAFETY",
    "PROHIBITED_CONTENT",
    "BLOCKLIST",
    "SPII",
    "RECITATION",
    "MODEL_ARMOR",
})

_GOOGLE_THINKING_LEVELS: dict[str, str] = {
    "minimal": "MINIMAL",
    "low": "LOW",
    "medium": "MEDIUM",
    "high": "HIGH",
    "xhigh": "XHIGH",
    "max": "XHIGH",
}


class _HttpResponseError(Exception):
    def __init__(self, status_code: int, body: Any, headers: dict[str, str] | None = None) -> None:
        super().__init__(f"HTTP {status_code}: {body}")
        self.status_code = status_code
        self.body = body
        self.headers = headers or {}


def uses_google_thinking_level(model_id: str) -> bool:
    """判断 Gemini 模型是否使用离散 ``thinkingLevel``（Gemini 3/4、Gemma 4）而非 ``thinkingBudget``。"""
    low = model_id.lower()
    if _GEMINI_3_RE.search(low):
        return True
    m = _GEMINI_MAJOR_RE.search(low)
    if m and int(m.group(1)) >= 4:
        return True
    if low in ("gemini-flash-latest", "gemini-flash-lite-latest"):
        return True
    return bool(_GEMMA_4_RE.search(low))


def _gemini_major_version(model_id: str) -> int | None:
    m = _GEMINI_MAJOR_RE.search(model_id.lower())
    return int(m.group(1)) if m else None


def _supports_multimodal_function_response(model_id: str) -> bool:
    major = _gemini_major_version(model_id)
    return major is not None and major >= 3


def _is_valid_thought_signature(sig: str | None) -> bool:
    return bool(sig and len(sig) % 4 == 0 and _BASE64_SIG_RE.fullmatch(sig))


def _parse_extra_body(value: object) -> dict:
    if not isinstance(value, dict):
        raise ValueError("extra_body must be a mapping")
    return dict(value)


class GoogleGenAIProvider(Provider):
    """Google Gemini / Vertex AI ``generateContent`` 格式家族基类。"""

    api_format: ClassVar[str] = "google_generative_ai"
    known_model_fields: ClassVar[frozenset[str]] = frozenset({"thinking_budget"})
    model_fields: ClassVar[tuple[ModelConfigField, ...]] = (
        ModelConfigField(
            name="reasoning_effort",
            prompt="Thinking level / effort (minimal/low/medium/high/xhigh)",
            parser=str,
        ),
        ModelConfigField(
            name="thinking_type",
            prompt="Thinking mode override ('disabled' to turn off)",
            parser=str,
        ),
        ModelConfigField(
            name="extra_body",
            prompt="Additional request fields (YAML mapping)",
            parser=_parse_extra_body,
        ),
    )
    default_base_url: ClassVar[str | None] = None
    config_fields: ClassVar[tuple[ProviderConfigField, ...]] = (
        ProviderConfigField(
            name="base_url",
            prompt="API endpoint",
            default_factory=lambda adapter_cls: adapter_cls.default_base_url,
            persist_default=False,
        ),
    )

    def _additional_headers(self) -> dict[str, str]:
        return {}

    def _build_headers(self, auth: Any, *, stream: bool = False) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if stream:
            headers["Accept"] = "text/event-stream"
        if auth.api_key:
            headers["x-goog-api-key"] = auth.api_key
        headers.update(auth.headers)
        headers.update(self._additional_headers())
        merge_config_headers(headers, self.config)
        return headers

    def _model_endpoint(self, base_url: str, model_id: str, *, stream: bool) -> str:
        clean_model = model_id.removeprefix("models/")
        action = "streamGenerateContent?alt=sse" if stream else "generateContent"
        return f"{base_url.rstrip('/')}/models/{clean_model}:{action}"

    # ── 请求映射 ─────────────────────────────────────────────────────────

    def _build_request(self, context: Context, model: ModelConfig) -> dict[str, Any]:
        # 预建 tool_call_id -> tool_name 索引，供 functionResponse 使用
        tool_name_by_id: dict[str, str] = {}
        for msg in context.messages:
            if msg.kind is MessageKind.PROVIDER:
                for b in msg.content:
                    if isinstance(b, ToolCallBlock):
                        tool_name_by_id[b.id] = b.name

        body: dict[str, Any] = {
            "contents": self._map_messages(
                context.messages, tool_name_by_id, model_id=str(model.model or "")
            ),
        }

        if context.system_prompt:
            sys_text = "\n\n".join(seg.content for seg in context.system_prompt if seg.content)
            if sys_text:
                body["systemInstruction"] = {"parts": [{"text": sys_text}]}

        if context.tools:
            body["tools"] = [{
                "functionDeclarations": [self._map_tool(d) for d in context.tools],
            }]

        gen_cfg: dict[str, Any] = {}
        if model.max_output_tokens is not None:
            gen_cfg["maxOutputTokens"] = model.max_output_tokens

        thinking_cfg = self._build_thinking_config(model)
        if thinking_cfg is not None:
            gen_cfg["thinkingConfig"] = thinking_cfg

        if gen_cfg:
            body["generationConfig"] = gen_cfg

        extra_body = model._extra.get("extra_body")
        if extra_body is not None:
            if not isinstance(extra_body, dict):
                raise InvalidRequestError(
                    f"models.yaml extra_body must be a mapping, got {type(extra_body).__name__}"
                )
            body.update(extra_body)
        return body

    def _build_thinking_config(self, model: ModelConfig) -> dict[str, Any] | None:
        model_id = str(model.model or "")
        low = model_id.lower()
        thinking_type = model._extra.get("thinking_type")
        effort = model._extra.get("reasoning_effort") or model._extra.get("thinking_level")
        if thinking_type == "disabled":
            if uses_google_thinking_level(model_id):
                return {"thinkingLevel": "MINIMAL"}
            return {"thinkingBudget": 0}
        if isinstance(effort, str) and effort.lower() in _GOOGLE_THINKING_LEVELS:
            eff = effort.lower()
            if uses_google_thinking_level(model_id):
                return {
                    "includeThoughts": True,
                    "thinkingLevel": _GOOGLE_THINKING_LEVELS[eff],
                }
            # Gemini 2.5 分模型预算表（对应 pi-ai google-shared.ts:108-149）
            if "2.5-pro" in low:
                budget_map = {"minimal": 128, "low": 2048, "medium": 8192, "high": 32768, "xhigh": 32768, "max": 32768}
            elif "2.5-flash-lite" in low:
                budget_map = {"minimal": 512, "low": 2048, "medium": 8192, "high": 24576, "xhigh": 24576, "max": 24576}
            elif "2.5-flash" in low:
                budget_map = {"minimal": 128, "low": 2048, "medium": 8192, "high": 24576, "xhigh": 24576, "max": 24576}
            else:
                budget_map = {"minimal": -1, "low": -1, "medium": -1, "high": -1, "xhigh": -1, "max": -1}
            return {
                "includeThoughts": True,
                "thinkingBudget": model.thinking_budget if model.thinking_budget is not None else budget_map[eff],
            }
        if model.thinking_budget is not None:
            if model.thinking_budget == 0:
                return {"thinkingBudget": 0}
            # -1 表示 Gemini 2.5 动态思考预算，必须保留 includeThoughts=True
            return {"includeThoughts": True, "thinkingBudget": model.thinking_budget}
        return None

    def _map_tool(self, definition) -> dict[str, Any]:
        params = definition.params_schema or {}
        decl: dict[str, Any] = {
            "name": definition.name,
            "description": definition.description or "",
        }
        if params:
            decl["parameters"] = {
                "type": "object",
                "properties": params,
                "required": [k for k, v in params.items() if "default" not in v],
            }
        return decl

    def _map_plain_parts(self, msg: Message) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        for block in msg.content:
            if isinstance(block, TextBlock):
                if block.text:
                    parts.append({"text": block.text})
            elif isinstance(block, StructBlock):
                parts.append({"text": json.dumps(block.data, ensure_ascii=False)})
            elif isinstance(block, ImageBlock):
                parts.append({
                    "inlineData": {
                        "mimeType": block.mime_type or "application/octet-stream",
                        "data": block.data,
                    }
                })
            elif isinstance(block, MediaBlock):
                raise InvalidRequestError(
                    f"google_generative_ai does not support {block.type!r} media input"
                )
        return parts

    def _map_tool_response_part(
        self,
        msg: Message,
        tool_name_by_id: dict[str, str],
        *,
        multimodal_inline: bool = True,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        texts: list[str] = []
        media_parts: list[dict[str, Any]] = []
        for block in msg.content:
            if isinstance(block, TextBlock):
                texts.append(block.text)
            elif isinstance(block, StructBlock):
                texts.append(json.dumps(block.data, ensure_ascii=False))
            elif isinstance(block, ImageBlock):
                media_parts.append({
                    "inlineData": {
                        "mimeType": block.mime_type or "application/octet-stream",
                        "data": block.data,
                    }
                })
            elif isinstance(block, MediaBlock):
                raise InvalidRequestError(
                    f"google_generative_ai does not support {block.type!r} media input"
                )
        text_val = "\n".join(t for t in texts if t) if texts else ("(see attached image)" if media_parts else "")
        resp_obj = {"error": text_val} if msg.tool_status == "error" else {"output": text_val}
        fn_resp: dict[str, Any] = {
            "name": tool_name_by_id.get(msg.tool_call_id or "", msg.tool_call_id or "tool"),
            "response": resp_obj,
        }
        if msg.tool_call_id:
            fn_resp["id"] = msg.tool_call_id
        deferred_media: list[dict[str, Any]] = []
        if media_parts:
            if multimodal_inline:
                fn_resp["parts"] = media_parts
            else:
                deferred_media = media_parts
        return {"functionResponse": fn_resp}, deferred_media

    def _map_messages(
        self,
        messages: list[Message],
        tool_name_by_id: dict[str, str],
        *,
        model_id: str = "",
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        tool_parts: list[dict[str, Any]] = []
        deferred_tool_images: list[dict[str, Any]] = []
        multimodal_inline = _supports_multimodal_function_response(model_id) if model_id else True

        def _flush_tools() -> None:
            nonlocal tool_parts, deferred_tool_images
            if tool_parts:
                out.append({"role": "user", "parts": tool_parts})
                tool_parts = []
            if deferred_tool_images:
                out.append({"role": "user", "parts": [{"text": "Tool result image:"}, *deferred_tool_images]})
                deferred_tool_images = []

        for msg in messages:
            if msg.kind is MessageKind.TOOL:
                part, extra_imgs = self._map_tool_response_part(
                    msg, tool_name_by_id, multimodal_inline=multimodal_inline
                )
                tool_parts.append(part)
                deferred_tool_images.extend(extra_imgs)
                continue
            _flush_tools()
            if msg.kind is MessageKind.PROVIDER:
                parts: list[dict[str, Any]] = []
                for block in msg.content:
                    if isinstance(block, ThinkingBlock):
                        if block.thinking or _is_valid_thought_signature(block.signature):
                            part: dict[str, Any] = {"text": block.thinking, "thought": True}
                            if _is_valid_thought_signature(block.signature):
                                part["thoughtSignature"] = block.signature
                            parts.append(part)
                    elif isinstance(block, TextBlock):
                        if block.text:
                            parts.append({"text": block.text})
                    elif isinstance(block, StructBlock):
                        parts.append({"text": json.dumps(block.data, ensure_ascii=False)})
                    elif isinstance(block, ToolCallBlock):
                        fc: dict[str, Any] = {"name": block.name, "args": block.args}
                        if block.id:
                            fc["id"] = block.id
                        part = {"functionCall": fc}
                        if _is_valid_thought_signature(block.thought_signature):
                            part["thoughtSignature"] = block.thought_signature
                        parts.append(part)
                if parts:
                    out.append({"role": "model", "parts": parts})
            elif msg.kind is MessageKind.SYSTEM:
                parts = self._map_plain_parts(msg)
                if parts:
                    out.append({"role": "user", "parts": parts})
            else:
                parts = self._map_plain_parts(msg)
                out.append({"role": "user", "parts": parts or [{"text": ""}]})

        _flush_tools()
        return out

    # ── 响应映射 ─────────────────────────────────────────────────────────

    def _usage_from_raw(self, raw_usage: dict[str, Any] | None) -> Usage | None:
        if not raw_usage:
            return None
        prompt = raw_usage.get("promptTokenCount") or 0
        cache_read = raw_usage.get("cachedContentTokenCount") or 0
        candidates = raw_usage.get("candidatesTokenCount") or 0
        thoughts = raw_usage.get("thoughtsTokenCount") or 0
        output = candidates + thoughts
        return Usage(
            input=prompt,
            fresh_input=max(0, prompt - cache_read),
            output=output,
            cache_read=cache_read,
            cache_write=0,
            reasoning=thoughts,
            total_tokens=prompt + output,
            raw=dict(raw_usage),
        )

    def _map_response(self, resp: dict[str, Any], default_model: str = "") -> ProviderResponse:
        feedback = resp.get("promptFeedback")
        if isinstance(feedback, dict) and feedback.get("blockReason"):
            raise ContentPolicyError(
                f"Google prompt blocked: {feedback.get('blockReason')}",
                status_code=400,
            )
        candidates = resp.get("candidates") or []
        candidate = candidates[0] if candidates else {}
        content = candidate.get("content") or {}
        blocks: list[Any] = []
        has_tool_call = False
        seen_tc_ids: set[str] = set()
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            if part.get("thought") is True:
                blocks.append(ThinkingBlock(
                    thinking=str(part.get("text") or ""),
                    signature=part.get("thoughtSignature"),
                ))
            elif part.get("text") is not None and str(part["text"]):
                blocks.append(TextBlock(text=str(part["text"])))
            if isinstance(part.get("functionCall"), dict):
                has_tool_call = True
                fc = part["functionCall"]
                tc_id = str(fc.get("id") or "")
                if not tc_id or tc_id in seen_tc_ids:
                    tc_id = f"call_{uuid.uuid4().hex[:12]}"
                seen_tc_ids.add(tc_id)
                blocks.append(ToolCallBlock(
                    id=tc_id,
                    name=str(fc.get("name") or ""),
                    args=dict(fc.get("args") or {}),
                    thought_signature=part.get("thoughtSignature"),
                ))
        msg = Message(kind=MessageKind.PROVIDER, content=blocks)
        raw_usage = resp.get("usageMetadata")
        if isinstance(raw_usage, dict) and raw_usage:
            msg.usage = self._usage_from_raw(raw_usage)
        finish_reason = candidate.get("finishReason")
        if isinstance(finish_reason, str) and finish_reason in _CONTENT_POLICY_FINISH_REASONS:
            raise ContentPolicyError(f"Google response blocked: {finish_reason}", status_code=400)
        if isinstance(finish_reason, str) and finish_reason in _ERROR_FINISH_REASONS:
            raise ServerError(f"Google response error finishReason: {finish_reason}")
        provider_data: dict[str, Any] = {"stop_reason": finish_reason}
        if resp.get("responseId"):
            provider_data["response_id"] = resp["responseId"]
        return ProviderResponse(
            message=msg,
            model=str(resp.get("modelVersion") or default_model),
            finish=not has_tool_call,
            provider_data=provider_data,
        )

    # ── 错误归类 ─────────────────────────────────────────────────────────

    def _classify_error(self, exc: _HttpResponseError) -> ProviderError:
        status = exc.status_code
        body = exc.body
        # Gemini streamGenerateContent?alt=sse 错误可能包装为 [{"error": {...}}]
        if isinstance(body, list) and body and isinstance(body[0], dict):
            body = body[0]
        message = extract_error_message(body, str(body or exc))
        retry_after = parse_retry_after(
            exc.headers.get("retry-after") or exc.headers.get("Retry-After")
        )
        kwargs: dict[str, Any] = {"status_code": status, "retry_after": retry_after}
        if status in (401, 403):
            return AuthenticationError(message, **kwargs)
        if status == 408:
            return ProviderTimeoutError(message, **kwargs)
        if is_quota_exhausted_error(status, body, message):
            return QuotaExhaustedError(message, **kwargs)
        if status == 429:
            return RateLimitedError(message, **kwargs)
        if status == 413:
            return RequestTooLargeError(message, **kwargs)
        if status == 400:
            if "api_key_invalid" in message.lower() or "api key not valid" in message.lower():
                return AuthenticationError(message, **kwargs)
            if is_context_length_error(message):
                return ContextLengthError(message, **kwargs)
            if is_content_policy_error(message):
                return ContentPolicyError(message, **kwargs)
            return InvalidRequestError(message, **kwargs)
        if status >= 500:
            return ServerError(message, **kwargs)
        return ProviderError(message, **kwargs)

    # ── 契约方法 ─────────────────────────────────────────────────────────

    async def _post_url(self, url: str, body: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        import httpx

        seen_tc_ids: set[str] = set()
        try:
            async with httpx.AsyncClient(timeout=resolve_timeout(self.config)) as client:
                resp = await client.post(url, json=body, headers=headers)
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(f"provider request timed out: {exc}") from exc
        except ssl.SSLError as exc:
            raise NetworkError(f"provider network failure: {exc}") from exc
        except httpx.TransportError as exc:
            raise NetworkError(f"provider network failure: {exc}") from exc
        if resp.status_code >= 400:
            try:
                err_body: Any = resp.json()
            except Exception:
                err_body = resp.text
            raise _HttpResponseError(resp.status_code, err_body, dict(resp.headers))
        return resp.json()

    async def generate(self, context: Context, model: ModelConfig) -> ProviderResponse:
        body = self._build_request(context, model)
        for attempt in range(2):
            auth = await self.resolve_auth(force_refresh=(attempt == 1))
            base_url = auth.base_url or self.config.get("base_url") or self.default_base_url
            if not base_url:
                raise FlowingError(
                    f"provider entry is missing base_url (adapter {self.name!r} has no official default endpoint)"
                )
            url = self._model_endpoint(str(base_url), str(model.model or ""), stream=False)
            headers = self._build_headers(auth, stream=False)
            try:
                resp = await self._post_url(url, body, headers)
            except _HttpResponseError as exc:
                if exc.status_code == 401 and attempt == 0 and self._is_oauth_entry():
                    continue
                raise self._classify_error(exc) from exc
            return self._map_response(resp, default_model=str(model.model or ""))
        raise AssertionError("unreachable")

    async def generate_stream(self, context: Context, model: ModelConfig) -> Any:
        import httpx
        from flowing.providers._http import open_stream_with_oauth_retry

        body = self._build_request(context, model)

        def _build_stream_call(auth: Any) -> tuple[str, dict[str, str], dict[str, Any]]:
            base_url = auth.base_url or self.config.get("base_url") or self.default_base_url
            if not base_url:
                raise FlowingError(
                    f"provider entry is missing base_url (adapter {self.name!r} has no official default endpoint)"
                )
            url = self._model_endpoint(str(base_url), str(model.model or ""), stream=True)
            return url, self._build_headers(auth, stream=True), {"json": body}

        cidx = 0
        cur_kind: str | None = None
        cur_idx: int = -1
        cur_think_text: list[str] = []
        cur_think_sig: str | None = None
        last_usage: dict[str, Any] | None = None
        finish_reason: str | None = None
        stream_model: str | None = None
        provider_data: dict[str, Any] = {}

        seen_tc_ids: set[str] = set()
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
                        _HttpResponseError(resp.status_code, err_body, dict(resp.headers))
                    )
                async for raw_line in resp.aiter_lines():
                        line = raw_line.strip()
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if not data or data == "[DONE]":
                            continue
                        try:
                            chunk = json.loads(data)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(chunk, dict):
                            continue
                        if chunk.get("error"):
                            err_obj = chunk["error"]
                            code = err_obj.get("code") if isinstance(err_obj, dict) else 400
                            raise self._classify_error(_HttpResponseError(
                                code if isinstance(code, int) else 400, {"error": err_obj}, {}
                            ))
                        feedback = chunk.get("promptFeedback")
                        if isinstance(feedback, dict) and feedback.get("blockReason"):
                            raise ContentPolicyError(
                                f"Google prompt blocked: {feedback.get('blockReason')}",
                                status_code=400,
                            )
                        if isinstance(chunk.get("modelVersion"), str) and chunk["modelVersion"]:
                            stream_model = chunk["modelVersion"]
                        if chunk.get("responseId") and "response_id" not in provider_data:
                            provider_data["response_id"] = chunk["responseId"]
                        if isinstance(chunk.get("usageMetadata"), dict):
                            last_usage = chunk["usageMetadata"]
                        candidates = chunk.get("candidates") or []
                        if not candidates:
                            continue
                        cand = candidates[0]
                        if cand.get("finishReason"):
                            finish_reason = cand["finishReason"]
                        parts = (cand.get("content") or {}).get("parts") or []
                        for part in parts:
                            if not isinstance(part, dict):
                                continue
                            if part.get("thought") is True:
                                if cur_kind != "thinking":
                                    cur_kind = "thinking"
                                    cur_idx = cidx
                                    cidx += 1
                                    cur_think_text = []
                                    cur_think_sig = None
                                text = str(part.get("text") or "")
                                sig = part.get("thoughtSignature")
                                if isinstance(sig, str) and sig:
                                    cur_think_sig = sig
                                if text:
                                    cur_think_text.append(text)
                                    yield ProviderDelta(
                                        kind="thinking", text=text,
                                        content_index=cur_idx, signature=cur_think_sig,
                                    )
                                elif sig:
                                    yield ProviderDelta(
                                        kind="thinking", text="",
                                        content_index=cur_idx, signature=cur_think_sig,
                                        block=ThinkingBlock(
                                            thinking="".join(cur_think_text),
                                            signature=cur_think_sig,
                                        ),
                                    )
                            elif part.get("text") is not None:
                                text = str(part["text"])
                                if text:
                                    if cur_kind != "text":
                                        cur_kind = "text"
                                        cur_idx = cidx
                                        cidx += 1
                                    yield ProviderDelta(kind="text", text=text, content_index=cur_idx)
                            if isinstance(part.get("functionCall"), dict):
                                cur_kind = None
                                fc = part["functionCall"]
                                tc_id = str(fc.get("id") or "")
                                if not tc_id or tc_id in seen_tc_ids:
                                    tc_id = f"call_{uuid.uuid4().hex[:12]}"
                                seen_tc_ids.add(tc_id)
                                idx = cidx
                                cidx += 1
                                yield ProviderDelta(
                                    kind="tool_use", text="", content_index=idx,
                                    block=ToolCallBlock(
                                        id=tc_id,
                                        name=str(fc.get("name") or ""),
                                        args=dict(fc.get("args") or {}),
                                        thought_signature=part.get("thoughtSignature"),
                                    ),
                                )
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(f"provider request timed out: {exc}") from exc
        except ssl.SSLError as exc:
            raise NetworkError(f"provider network failure: {exc}") from exc
        except httpx.TransportError as exc:
            raise NetworkError(f"provider network failure: {exc}") from exc

        if finish_reason is None:
            raise NetworkError(
                "Google GenAI stream ended unexpectedly before finishReason"
            )
        if isinstance(finish_reason, str) and finish_reason in _CONTENT_POLICY_FINISH_REASONS:
            raise ContentPolicyError(f"Google response blocked: {finish_reason}", status_code=400)
        if isinstance(finish_reason, str) and finish_reason in _ERROR_FINISH_REASONS:
            raise ServerError(f"Google response error finishReason: {finish_reason}")
        provider_data["stop_reason"] = finish_reason
        yield ProviderDelta(
            kind="text", text="", content_index=cidx,
            usage=self._usage_from_raw(last_usage) if last_usage else None,
            provider_data=provider_data,
            model=stream_model,
        )


@register_provider
class GoogleProvider(GoogleGenAIProvider):
    """Google Gemini API 官方内置 adapter（``name="google"``）。"""

    name: ClassVar[str] = "google"
    default_base_url: ClassVar[str | None] = "https://generativelanguage.googleapis.com/v1beta"


@register_provider
class GoogleVertexProvider(GoogleGenAIProvider):
    """Google Vertex AI Gemini 内置 adapter（``name="google-vertex"``）。

    支持 ``project`` + ``location`` 自动拼装 Vertex AI 端点，以及 ``api_key``（``x-goog-api-key``）
    或 ``auth_token``（``Authorization: Bearer``）认证。
    """

    name: ClassVar[str] = "google-vertex"
    default_base_url: ClassVar[str | None] = None
    config_fields: ClassVar[tuple[ProviderConfigField, ...]] = (
        ProviderConfigField(name="base_url", prompt="Custom Vertex endpoint (optional if project is set)", default="", persist_default=False),
        ProviderConfigField(name="project", prompt="Google Cloud Project ID", default="", persist_default=False),
        ProviderConfigField(name="location", prompt="Google Cloud Location", default="us-central1", persist_default=False),
        ProviderConfigField(name="auth_token", prompt="GCP Bearer Access Token (optional)", default="", sensitive=True, persist_default=False),
    )

    def _resolve_vertex_base_url(self) -> str | None:
        explicit = self.config.get("base_url")
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip().rstrip("/")
        project = self.config.get("project") or os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCLOUD_PROJECT")
        location = str(self.config.get("location") or os.environ.get("GOOGLE_CLOUD_LOCATION") or "us-central1").strip()
        if not project:
            # Vertex AI Express Mode：仅提供 API Key 时直连 publishers/google
            if self.get_credential():
                return "https://aiplatform.googleapis.com/v1/publishers/google"
            return None
        if location.lower() == "global":
            host = "https://aiplatform.googleapis.com"
        else:
            host = f"https://{location}-aiplatform.googleapis.com"
        return f"{host}/v1/projects/{project}/locations/{location}/publishers/google"

    async def resolve_auth(self, *, force_refresh: bool = False) -> Any:
        auth = await super().resolve_auth(force_refresh=force_refresh)
        if not auth.base_url:
            resolved = self._resolve_vertex_base_url()
            if resolved:
                auth.base_url = resolved
        bearer = self.config.get("auth_token")
        if isinstance(bearer, str) and bearer.strip():
            auth.headers["Authorization"] = f"Bearer {bearer.strip()}"
            auth.api_key = None
        return auth
