"""``flowing.providers.bedrock_converse`` —— AWS Bedrock Converse / ConverseStream 原生协议。

实现参考：pi-ai（commit ``356d346e4``）``packages/ai/src/api/bedrock-converse-stream.ts``。

纯 Python + ``httpx`` 实现（零 ``boto3`` 依赖）：
- 支持 **AWS SigV4 签名**（``aws_access_key_id`` / ``aws_secret_access_key`` / 可选
  ``aws_session_token``）与 **Bedrock Bearer Token**（``AWS_BEARER_TOKEN_BEDROCK`` / ``api_key``）；
- 完整支持 ``/model/{modelId}/converse`` 与 ``/model/{modelId}/converse-stream``（含纯 Python
  AWS EventStream 二进制帧解码器）；
- 支持 ``system`` + ``cachePoint``、``toolConfig``、``reasoningContent``（含 ``signature`` 与
  ``redactedContent``）、多模态图像与缓存读写用量统计。

.. rubric:: 隐式上下文清洗

发送前本 adapter 会对上下文执行以下隐式清洗，以满足 Bedrock Converse 校验规则：
1. **空白文本剔除与占位**：剔除纯空白 ``TextBlock``；若 ``user`` 或 ``toolResult``
   内容块为空，自动填充占位块 ``{"text": "<empty>"}``（Bedrock 拒绝空文本块）；
2. **空思考块跳过**：跳过空签名的 ``redacted`` 思考块与纯空白 ``ThinkingBlock``；
3. **Tool Use ID 规范化**：将 ``toolUse.toolUseId`` 与 ``toolResult.toolUseId`` 统一
   确定性清洗为 ``[a-zA-Z0-9_-]{1,64}``；
4. **连续工具结果归并**：连续多条 ``TOOL`` 消息自动合并为单条 ``role: "user"`` 消息；
5. **缓存断点注入**：``cache_retention`` 为 ``short``/``long`` 时自动向 ``system``、
   ``toolConfig.tools`` 及最后一条 ``user`` 消息末尾追加 ``cachePoint``（``long`` 附 ``ttl: "1h"``）。
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
import ssl
import struct
from typing import Any, ClassVar
from urllib.parse import quote, urlsplit
import zlib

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
    normalize_tool_call_id,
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


class _HttpResponseError(Exception):
    def __init__(self, status_code: int, body: Any, headers: dict[str, str] | None = None) -> None:
        super().__init__(f"HTTP {status_code}: {body}")
        self.status_code = status_code
        self.body = body
        self.headers = headers or {}


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sign_aws_sigv4(
    *,
    method: str,
    url: str,
    headers: dict[str, str],
    body_bytes: bytes,
    access_key_id: str,
    secret_access_key: str,
    region: str,
    service: str = "bedrock",
    session_token: str | None = None,
    now: datetime | None = None,
) -> dict[str, str]:
    """纯标准库 AWS Signature Version 4 签名，返回包含签名头的新字典。"""
    dt = now or datetime.now(timezone.utc)
    amz_date = dt.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = dt.strftime("%Y%m%d")

    parsed = urlsplit(url)
    host = parsed.netloc
    # Bedrock modelId 含 ':' 时路径需两次编码（SigV4 canonical URI 规则）
    canonical_uri = quote(parsed.path or "/", safe="/-_.~")
    canonical_query = parsed.query

    payload_hash = hashlib.sha256(body_bytes).hexdigest()
    signed_headers_map: dict[str, str] = {k.lower(): v.strip() for k, v in headers.items()}
    signed_headers_map["host"] = host
    signed_headers_map["x-amz-date"] = amz_date
    signed_headers_map["x-amz-content-sha256"] = payload_hash
    if session_token:
        signed_headers_map["x-amz-security-token"] = session_token

    sorted_keys = sorted(signed_headers_map.keys())
    canonical_headers = "".join(f"{k}:{signed_headers_map[k]}\n" for k in sorted_keys)
    signed_headers_str = ";".join(sorted_keys)

    canonical_request = "\n".join([
        method.upper(),
        canonical_uri,
        canonical_query,
        canonical_headers,
        signed_headers_str,
        payload_hash,
    ])
    credential_scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        credential_scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])

    k_date = _hmac_sha256(("AWS4" + secret_access_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    k_signing = _hmac_sha256(k_service, "aws4_request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    out = dict(headers)
    out["Host"] = host
    out["x-amz-date"] = amz_date
    out["x-amz-content-sha256"] = payload_hash
    if session_token:
        out["x-amz-security-token"] = session_token
    out["Authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key_id}/{credential_scope}, "
        f"SignedHeaders={signed_headers_str}, Signature={signature}"
    )
    return out


def decode_eventstream_frames(buffer: bytearray) -> list[tuple[dict[str, str], bytes]]:
    """从 AWS EventStream 二进制缓冲中增量解出完整帧 ``(headers, payload)``。

    校验帧长度、边界与非零 CRC32，防止畸形帧导致死循环或越界。
    """
    frames: list[tuple[dict[str, str], bytes]] = []
    while len(buffer) >= 12:
        total_len, headers_len, prelude_crc = struct.unpack(">III", buffer[:12])
        if total_len < 16 or headers_len > total_len - 16:
            buffer.clear()
            raise ServerError(
                f"Malformed Bedrock EventStream frame: total_len={total_len}, headers_len={headers_len}"
            )
        if len(buffer) < total_len:
            break
        frame = bytes(buffer[:total_len])
        del buffer[:total_len]
        if prelude_crc != 0 and (zlib.crc32(frame[:8]) & 0xFFFFFFFF) != prelude_crc:
            raise ServerError("Bedrock EventStream prelude CRC32 mismatch")
        message_crc = struct.unpack(">I", frame[total_len - 4 : total_len])[0]
        if message_crc != 0 and (zlib.crc32(frame[: total_len - 4]) & 0xFFFFFFFF) != message_crc:
            raise ServerError("Bedrock EventStream message CRC32 mismatch")
        pos = 12
        headers_end = 12 + headers_len
        hdrs: dict[str, str] = {}
        while pos < headers_end:
            name_len = frame[pos]
            pos += 1
            if pos + name_len + 1 > headers_end:
                raise ServerError("Truncated Bedrock EventStream header name")
            name = frame[pos : pos + name_len].decode("utf-8", "replace")
            pos += name_len
            vtype = frame[pos]
            pos += 1
            if vtype == 7:  # string
                if pos + 2 > headers_end:
                    raise ServerError("Truncated Bedrock EventStream string length")
                vlen = struct.unpack(">H", frame[pos : pos + 2])[0]
                pos += 2
                if pos + vlen > headers_end:
                    raise ServerError("Truncated Bedrock EventStream string value")
                val = frame[pos : pos + vlen].decode("utf-8", "replace")
                pos += vlen
                hdrs[name] = val
            elif vtype == 6:  # bytes
                if pos + 2 > headers_end:
                    raise ServerError("Truncated Bedrock EventStream bytes length")
                vlen = struct.unpack(">H", frame[pos : pos + 2])[0]
                pos += 2
                if pos + vlen > headers_end:
                    raise ServerError("Truncated Bedrock EventStream bytes value")
                pos += vlen
            elif vtype in (0, 1):  # bool true/false
                pass
            elif vtype == 2:  # byte
                pos += 1
            elif vtype == 3:  # short
                pos += 2
            elif vtype == 4:  # int
                pos += 4
            elif vtype in (5, 8):  # long / timestamp
                pos += 8
            elif vtype == 9:  # uuid
                pos += 16
            else:
                break
        payload = frame[headers_end : total_len - 4]
        frames.append((hdrs, payload))
    return frames


def _bedrock_image_format(mime_type: str | None) -> str:
    m = (mime_type or "image/png").lower()
    if "jpeg" in m or "jpg" in m:
        return "jpeg"
    if "gif" in m:
        return "gif"
    if "webp" in m:
        return "webp"
    return "png"


@register_provider
class BedrockConverseProvider(Provider):
    """AWS Bedrock 原生 Converse / ConverseStream 内置 adapter（``name="bedrock-converse"``）。"""

    name: ClassVar[str] = "bedrock-converse"
    api_format: ClassVar[str] = "bedrock_converse"
    known_model_fields: ClassVar[frozenset[str]] = frozenset({"thinking_budget"})
    model_fields: ClassVar[tuple[ModelConfigField, ...]] = (
        ModelConfigField(
            name="reasoning_effort",
            prompt="Recommended: reasoning effort for adaptive thinking (low/medium/high/max)",
            parser=str,
        ),
        ModelConfigField(name="cache_retention", prompt="Prompt cache retention (short/long/none)", parser=str),
        ModelConfigField(name="thinking_type", prompt="Thinking mode override (adaptive/enabled)", parser=str),
        ModelConfigField(
            name="extra_body",
            prompt="Additional request fields (YAML mapping)",
            parser=lambda v: v if isinstance(v, dict) else (_ for _ in ()).throw(ValueError("extra_body must be a mapping")),
        ),
    )
    default_base_url: ClassVar[str | None] = None
    config_fields: ClassVar[tuple[ProviderConfigField, ...]] = (
        ProviderConfigField(name="aws_region", prompt="AWS Region", default="us-east-1", persist_default=False),
        ProviderConfigField(name="aws_access_key_id", prompt="AWS Access Key ID (for SigV4)", default="", sensitive=True, persist_default=False),
        ProviderConfigField(name="aws_secret_access_key", prompt="AWS Secret Access Key (for SigV4)", default="", sensitive=True, persist_default=False),
        ProviderConfigField(name="aws_session_token", prompt="AWS Session Token (optional)", default="", sensitive=True, persist_default=False),
        ProviderConfigField(name="base_url", prompt="Custom Bedrock endpoint (optional)", default="", persist_default=False),
    )

    def _region(self, model_id: str = "") -> str:
        # 若 model_id 为 Bedrock 推理配置 ARN（arn:aws...:bedrock:<region>:...），优先取 ARN 内区域
        if model_id.startswith("arn:"):
            parts = model_id.split(":")
            if len(parts) >= 4 and parts[3]:
                return parts[3]
        return str(
            self.config.get("aws_region")
            or os.environ.get("AWS_REGION")
            or os.environ.get("AWS_DEFAULT_REGION")
            or "us-east-1"
        )

    def _base_url(self, model_id: str = "") -> str:
        explicit = self.config.get("base_url")
        if isinstance(explicit, str) and explicit.strip():
            return explicit.strip().rstrip("/")
        return f"https://bedrock-runtime.{self._region(model_id)}.amazonaws.com"

    def _prepare_headers(
        self, *, url: str, body_bytes: bytes, auth: Any, stream: bool, model_id: str = ""
    ) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if stream:
            headers["Accept"] = "application/vnd.amazon.eventstream"
        headers.update(auth.headers)
        merge_config_headers(headers, self.config)

        # 1. Bedrock Bearer Token 优先（显式 api_key 或 AWS_BEARER_TOKEN_BEDROCK）
        bearer = auth.api_key or os.environ.get("AWS_BEARER_TOKEN_BEDROCK")
        ak = self.config.get("aws_access_key_id") or os.environ.get("AWS_ACCESS_KEY_ID")
        sk = self.config.get("aws_secret_access_key") or os.environ.get("AWS_SECRET_ACCESS_KEY")
        st = self.config.get("aws_session_token") or os.environ.get("AWS_SESSION_TOKEN")

        if bearer:
            headers["Authorization"] = f"Bearer {bearer}"
            return headers
        if ak and sk:
            return sign_aws_sigv4(
                method="POST",
                url=url,
                headers=headers,
                body_bytes=body_bytes,
                access_key_id=str(ak),
                secret_access_key=str(sk),
                region=self._region(model_id),
                service="bedrock",
                session_token=str(st) if st else None,
            )
        return headers

    def _build_request(self, context: Context, model: ModelConfig) -> dict[str, Any]:
        body: dict[str, Any] = {
            "messages": self._map_messages(context.messages),
        }
        cache_retention = model._extra.get("cache_retention")
        cache_point: dict[str, Any] = {"cachePoint": {"type": "default"}}
        if cache_retention == "long":
            cache_point = {"cachePoint": {"type": "default", "ttl": "1h"}}

        if context.system_prompt:
            sys_blocks: list[dict[str, Any]] = []
            for seg in context.system_prompt:
                if seg.content and seg.content.strip():
                    sys_blocks.append({"text": seg.content})
                    if seg.cache == "static" and cache_retention != "none":
                        sys_blocks.append(dict(cache_point))
            if sys_blocks:
                body["system"] = sys_blocks

        if context.tools:
            tool_items: list[dict[str, Any]] = []
            for d in context.tools:
                params = d.params_schema or {}
                tool_items.append({
                    "toolSpec": {
                        "name": d.name,
                        "description": d.description or "",
                        "inputSchema": {
                            "json": {
                                "type": "object",
                                "properties": params,
                                "required": [k for k, v in params.items() if "default" not in v],
                            }
                        },
                    }
                })
            if cache_retention in ("short", "long"):
                tool_items.append(dict(cache_point))
            body["toolConfig"] = {"tools": tool_items}

        # 最后一条 user 消息末尾附加 cachePoint（对应 pi-ai）
        if cache_retention in ("short", "long") and body.get("messages"):
            for m in reversed(body["messages"]):
                if m.get("role") == "user" and isinstance(m.get("content"), list) and m["content"]:
                    m["content"].append(dict(cache_point))
                    break

        inf_cfg: dict[str, Any] = {}
        if model.max_output_tokens is not None:
            inf_cfg["maxTokens"] = model.max_output_tokens
        if inf_cfg:
            body["inferenceConfig"] = inf_cfg

        # Claude on Bedrock 思考配置（优先 reasoning_effort / adaptive，兼容传统 thinking_budget）
        additional: dict[str, Any] = {}
        reasoning_effort = model._extra.get("reasoning_effort") or model._extra.get("effort")
        if model._extra.get("thinking_type") == "adaptive":
            additional["thinking"] = {"type": "adaptive"}
            if isinstance(reasoning_effort, str) and reasoning_effort:
                additional["output_config"] = {"effort": reasoning_effort}
        elif model.thinking_budget:
            additional["thinking"] = {"type": "enabled", "budget_tokens": model.thinking_budget}
        elif isinstance(reasoning_effort, str) and reasoning_effort:
            additional["thinking"] = {"type": "adaptive"}
            additional["output_config"] = {"effort": reasoning_effort}
        if additional:
            body["additionalModelRequestFields"] = additional

        extra_body = model._extra.get("extra_body")
        if isinstance(extra_body, dict):
            body.update(extra_body)
        return body

    def _map_plain_blocks(self, msg: Message) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for block in msg.content:
            if isinstance(block, TextBlock):
                if block.text and block.text.strip():
                    out.append({"text": block.text})
            elif isinstance(block, StructBlock):
                out.append({"text": json.dumps(block.data, ensure_ascii=False)})
            elif isinstance(block, ImageBlock):
                out.append({
                    "image": {
                        "format": _bedrock_image_format(block.mime_type),
                        "source": {"bytes": block.data},
                    }
                })
            elif isinstance(block, MediaBlock):
                raise InvalidRequestError(
                    f"bedrock_converse does not support {block.type!r} media input"
                )
        return out

    def _map_messages(self, messages: list[Message]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        tool_results: list[dict[str, Any]] = []

        def _flush() -> None:
            nonlocal tool_results
            if tool_results:
                out.append({"role": "user", "content": tool_results})
                tool_results = []

        for msg in messages:
            if msg.kind is MessageKind.TOOL:
                tr_content = self._map_plain_blocks(msg) or [{"text": "<empty>"}]
                tr: dict[str, Any] = {
                    "toolUseId": normalize_tool_call_id(str(msg.tool_call_id or ""), max_len=64),
                    "content": tr_content,
                }
                if msg.tool_status == "error":
                    tr["status"] = "error"
                tool_results.append({"toolResult": tr})
                continue
            _flush()
            if msg.kind is MessageKind.PROVIDER:
                content: list[dict[str, Any]] = []
                for block in msg.content:
                    if isinstance(block, ThinkingBlock):
                        if block.redacted:
                            if block.signature:
                                content.append({"reasoningContent": {"redactedContent": block.signature}})
                        elif block.thinking and block.thinking.strip():
                            rt: dict[str, Any] = {"text": block.thinking}
                            if block.signature:
                                rt["signature"] = block.signature
                            content.append({"reasoningContent": {"reasoningText": rt}})
                    elif isinstance(block, TextBlock):
                        if block.text and block.text.strip():
                            content.append({"text": block.text})
                    elif isinstance(block, StructBlock):
                        content.append({"text": json.dumps(block.data, ensure_ascii=False)})
                    elif isinstance(block, ToolCallBlock):
                        content.append({
                            "toolUse": {
                                "toolUseId": normalize_tool_call_id(block.id, max_len=64),
                                "name": block.name,
                                "input": block.args,
                            }
                        })
                if content:
                    out.append({"role": "assistant", "content": content})
            else:
                out.append({"role": "user", "content": self._map_plain_blocks(msg) or [{"text": "<empty>"}]})
        _flush()
        return out

    def _usage_from_raw(self, raw_usage: dict[str, Any] | None) -> Usage | None:
        if not raw_usage:
            return None
        fresh = raw_usage.get("inputTokens") or 0
        output = raw_usage.get("outputTokens") or 0
        cache_read = raw_usage.get("cacheReadInputTokens") or 0
        cache_write = raw_usage.get("cacheWriteInputTokens") or 0
        total_in = fresh + cache_read + cache_write
        return Usage(
            input=total_in,
            fresh_input=fresh,
            output=output,
            cache_read=cache_read,
            cache_write=cache_write,
            reasoning=0,
            total_tokens=total_in + output,
            raw=dict(raw_usage),
        )

    def _map_response(self, resp: dict[str, Any], default_model: str = "") -> ProviderResponse:
        msg_raw = (resp.get("output") or {}).get("message") or {}
        blocks: list[Any] = []
        has_tool_call = False
        for item in msg_raw.get("content") or []:
            if not isinstance(item, dict):
                continue
            if "text" in item:
                blocks.append(TextBlock(text=str(item["text"])))
            elif "reasoningContent" in item:
                rc = item["reasoningContent"] or {}
                if "redactedContent" in rc:
                    blocks.append(ThinkingBlock(
                        thinking="", signature=str(rc["redactedContent"]), redacted=True
                    ))
                elif "reasoningText" in rc:
                    rt = rc["reasoningText"] or {}
                    blocks.append(ThinkingBlock(
                        thinking=str(rt.get("text") or ""),
                        signature=rt.get("signature"),
                    ))
            elif "toolUse" in item:
                has_tool_call = True
                tu = item["toolUse"] or {}
                blocks.append(ToolCallBlock(
                    id=str(tu.get("toolUseId") or ""),
                    name=str(tu.get("name") or ""),
                    args=dict(tu.get("input") or {}),
                ))
        msg = Message(kind=MessageKind.PROVIDER, content=blocks)
        if isinstance(resp.get("usage"), dict):
            msg.usage = self._usage_from_raw(resp["usage"])
        stop_reason = resp.get("stopReason")
        return ProviderResponse(
            message=msg,
            model=default_model,
            finish=not has_tool_call and stop_reason != "tool_use",
            provider_data={"stop_reason": stop_reason},
        )

    def _classify_error(self, exc: _HttpResponseError) -> ProviderError:
        status = exc.status_code
        message = extract_error_message(exc.body, str(exc.body or exc))
        retry_after = parse_retry_after(
            exc.headers.get("retry-after") or exc.headers.get("Retry-After")
        )
        kwargs: dict[str, Any] = {"status_code": status, "retry_after": retry_after}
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

    async def generate(self, context: Context, model: ModelConfig) -> ProviderResponse:
        import httpx

        raw_model_id = str(model.model or "")
        model_id = quote(raw_model_id, safe="")
        body = self._build_request(context, model)
        body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
        for attempt in range(2):
            auth = await self.resolve_auth(force_refresh=(attempt == 1))
            base_url = auth.base_url or self._base_url(raw_model_id)
            url = f"{base_url}/model/{model_id}/converse"
            headers = self._prepare_headers(url=url, body_bytes=body_bytes, auth=auth, stream=False, model_id=raw_model_id)
            try:
                async with httpx.AsyncClient(timeout=resolve_timeout(self.config)) as client:
                    resp = await client.post(url, content=body_bytes, headers=headers)
            except httpx.TimeoutException as exc:
                raise ProviderTimeoutError(f"provider request timed out: {exc}") from exc
            except ssl.SSLError as exc:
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
                raise self._classify_error(_HttpResponseError(resp.status_code, err_body, dict(resp.headers)))
            return self._map_response(resp.json(), default_model=str(model.model or ""))
        raise AssertionError("unreachable")

    async def generate_stream(self, context: Context, model: ModelConfig) -> Any:
        import httpx
        from flowing.providers._http import open_stream_with_oauth_retry

        raw_model_id = str(model.model or "")
        model_id = quote(raw_model_id, safe="")
        body = self._build_request(context, model)
        body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")

        def _build_stream_call(auth: Any) -> tuple[str, dict[str, str], dict[str, Any]]:
            base_url = auth.base_url or self._base_url(raw_model_id)
            url = f"{base_url}/model/{model_id}/converse-stream"
            headers = self._prepare_headers(url=url, body_bytes=body_bytes, auth=auth, stream=True, model_id=raw_model_id)
            return url, headers, {"content": body_bytes}

        blocks: dict[int, dict[str, Any]] = {}
        last_usage: dict[str, Any] | None = None
        stop_reason: str | None = None
        buf = bytearray()

        try:
            async with open_stream_with_oauth_retry(
                self, _build_stream_call, resolve_timeout(self.config)
            ) as resp:
                if resp.status_code >= 400:
                    err_bytes = await resp.aread()
                    try:
                        err_body = json.loads(err_bytes or b"{}")
                    except Exception:
                        err_body = (err_bytes or b"").decode("utf-8", "replace")
                    raise self._classify_error(_HttpResponseError(resp.status_code, err_body, dict(resp.headers)))
                async for raw_chunk in resp.aiter_bytes():
                        buf.extend(raw_chunk)
                        for hdrs, payload in decode_eventstream_frames(buf):
                            msg_type = hdrs.get(":message-type")
                            if msg_type in ("exception", "error"):
                                exc_type = hdrs.get(":exception-type") or hdrs.get(":error-code") or "BedrockException"
                                try:
                                    err_obj = json.loads(payload.decode("utf-8", "replace")) if payload else hdrs.get(":error-message", "")
                                except Exception:
                                    err_obj = payload.decode("utf-8", "replace")
                                low_exc = exc_type.lower()
                                if "throttl" in low_exc:
                                    status_code = 429
                                elif "validation" in low_exc:
                                    status_code = 400
                                elif "accessdenied" in low_exc or "unauthoriz" in low_exc:
                                    status_code = 403
                                else:
                                    status_code = 500
                                raise self._classify_error(_HttpResponseError(status_code, {"error": {"message": f"{exc_type}: {err_obj}"}}, {}))
                            event_type = hdrs.get(":event-type")
                            if not payload:
                                continue
                            try:
                                ev = json.loads(payload.decode("utf-8"))
                            except Exception:
                                continue
                            if event_type == "contentBlockStart":
                                idx = int(ev.get("contentBlockIndex", 0))
                                start = ev.get("start") or {}
                                if "toolUse" in start:
                                    tu = start["toolUse"]
                                    blocks[idx] = {
                                        "type": "tool_use",
                                        "id": tu.get("toolUseId"),
                                        "name": tu.get("name"),
                                        "args": "",
                                    }
                            elif event_type == "contentBlockDelta":
                                idx = int(ev.get("contentBlockIndex", 0))
                                delta = ev.get("delta") or {}
                                if "text" in delta and delta["text"]:
                                    blocks.setdefault(idx, {"type": "text"})
                                    yield ProviderDelta(kind="text", text=str(delta["text"]), content_index=idx)
                                elif "toolUse" in delta:
                                    slot = blocks.setdefault(idx, {"type": "tool_use", "id": None, "name": None, "args": ""})
                                    slot["args"] += str((delta["toolUse"] or {}).get("input") or "")
                                elif "reasoningContent" in delta:
                                    rc = delta["reasoningContent"] or {}
                                    slot = blocks.setdefault(idx, {"type": "thinking", "text": "", "signature": None, "sig_updated": False})
                                    if "text" in rc and rc["text"]:
                                        slot["text"] += str(rc["text"])
                                        yield ProviderDelta(kind="thinking", text=str(rc["text"]), content_index=idx, signature=slot.get("signature"))
                                    if "signature" in rc and rc["signature"]:
                                        slot["signature"] = (slot.get("signature") or "") + str(rc["signature"])
                                        slot["sig_updated"] = True
                                    if "redactedContent" in rc:
                                        rslot = blocks.setdefault(idx, {"type": "redacted_thinking", "data": ""})
                                        rslot["type"] = "redacted_thinking"
                                        rslot["data"] = str(rslot.get("data") or "") + str(rc["redactedContent"])
                            elif event_type == "contentBlockStop":
                                idx = int(ev.get("contentBlockIndex", 0))
                                slot = blocks.get(idx)
                                if slot and slot["type"] == "redacted_thinking" and slot.get("data"):
                                    yield ProviderDelta(
                                        kind="thinking", text="", content_index=idx,
                                        block=ThinkingBlock(thinking="", signature=str(slot["data"]), redacted=True),
                                    )
                                elif slot and slot["type"] == "thinking" and slot.get("sig_updated"):
                                    yield ProviderDelta(
                                        kind="thinking", text="", content_index=idx,
                                        signature=slot.get("signature"),
                                        block=ThinkingBlock(thinking=slot.get("text", ""), signature=slot.get("signature")),
                                    )
                                elif slot and slot["type"] == "tool_use" and slot.get("id") and slot.get("name"):
                                    try:
                                        parsed = json.loads(slot["args"] or "{}")
                                    except json.JSONDecodeError:
                                        parsed = {}
                                    yield ProviderDelta(
                                        kind="tool_use", text="", content_index=idx,
                                        block=ToolCallBlock(
                                            id=str(slot["id"]),
                                            name=str(slot["name"]),
                                            args=parsed if isinstance(parsed, dict) else {},
                                        ),
                                    )
                            elif event_type == "messageStop":
                                stop_reason = ev.get("stopReason")
                            elif event_type == "metadata":
                                if isinstance(ev.get("usage"), dict):
                                    last_usage = ev["usage"]
        except httpx.TimeoutException as exc:
            raise ProviderTimeoutError(f"provider request timed out: {exc}") from exc
        except ssl.SSLError as exc:
            raise NetworkError(f"provider network failure: {exc}") from exc
        except httpx.TransportError as exc:
            raise NetworkError(f"provider network failure: {exc}") from exc

        if stop_reason is None:
            raise NetworkError(
                "Bedrock Converse stream ended unexpectedly before messageStop"
            )

        free_idx = (max(blocks) + 1) if blocks else 0
        yield ProviderDelta(
            kind="text", text="", content_index=free_idx,
            usage=self._usage_from_raw(last_usage) if last_usage else None,
            provider_data={"stop_reason": stop_reason},
            model=str(model.model or ""),
        )
