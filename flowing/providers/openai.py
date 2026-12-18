"""``flowing.providers.openai`` —— OpenAI 官方与 Codex 订阅内置 adapter。

本模块注册三个内置 adapter：
- :class:`OpenAIProvider`（``name="openai"``，``/chat/completions``）；
- :class:`OpenAIResponsesOfficialProvider`（``name="openai-responses"``，``/responses``，
  支持 API Key 与 Sign in with ChatGPT OAuth）；
- :class:`OpenAICodexProvider`（``name="openai-codex"``，``https://chatgpt.com/backend-api``，
  ChatGPT Plus/Pro 订阅后端 Responses 协议，实现参考：pi-ai（commit ``356d346e4``）
  ``packages/ai/src/api/openai-codex-responses.ts``）。

.. rubric:: 隐式上下文清洗

- :class:`OpenAIResponsesOfficialProvider`（Sign in with ChatGPT OAuth 模式，检测到
  ``api.openai.com`` 上非 ``sk-`` 令牌时）：隐式剥离后端不支持的顶层字段
  ``max_output_tokens``、``temperature``、``prompt_cache_retention``、
  ``prompt_cache_options``。
- :class:`OpenAICodexProvider`：将 ``input`` 中全部 ``role == "system"`` 消息（含
  ``context.system_prompt`` 与对话内 ``MessageKind.SYSTEM``）提取并合并到顶层必填字段
  ``instructions``（为空时兜底 ``"You are a helpful assistant."``），从 ``input`` 中移除
  这些系统项，剥离 ``max_output_tokens`` / ``temperature``，并强制 ``stream: true``。
"""

from __future__ import annotations

from typing import Any, ClassVar

from flowing.context import Context
from flowing.model import ModelConfig
from flowing.providers._oauth import OpenAICodexOAuthFlow
from flowing.providers.openai_completions import OpenAICompletionsProvider
from flowing.providers.openai_responses import OpenAIResponsesProvider
from flowing.providers.provider import ModelConfigField, ProviderConfigField, register_provider


def is_chatgpt_signin_token(token: str | None) -> bool:
    """判断是否为 Sign in with ChatGPT OAuth 令牌（非 ``sk-`` 前缀）。"""
    return bool(token and not token.startswith("sk-"))


@register_provider
class OpenAIProvider(OpenAICompletionsProvider):
    """OpenAI 官方 Chat Completions 内置 adapter（``name="openai"``）。"""

    name: ClassVar[str] = "openai"
    default_base_url: ClassVar[str | None] = "https://api.openai.com/v1"
    model_fields: ClassVar[tuple[ModelConfigField, ...]] = (
        ModelConfigField(
            name="reasoning_effort",
            prompt="Recommended: reasoning effort (minimal/low/medium/high/xhigh)",
            parser=str,
        ),
    )

    def _build_request(self, context: Context, model: ModelConfig) -> dict:
        body = super()._build_request(context, model)
        effort = model._extra.get("reasoning_effort") or model._extra.get("reasoning.effort")
        if isinstance(effort, str) and effort:
            body["reasoning_effort"] = effort
        return body


@register_provider
class OpenAIResponsesOfficialProvider(OpenAIResponsesProvider):
    """OpenAI 官方 Responses 内置 adapter（``name="openai-responses"``）。

    支持 ``OPENAI_API_KEY`` 与 Sign in with ChatGPT OAuth（对应 pi-ai
    ``openai-responses.ts`` 的 ``isChatGPTSignIn()`` 字段剥离规则）。
    """

    name: ClassVar[str] = "openai-responses"
    oauth_flow_id: ClassVar[str] = "openai"
    default_base_url: ClassVar[str | None] = "https://api.openai.com/v1"

    def _is_chatgpt_oauth(self, api_key: str | None = None) -> bool:
        auth_cfg = self.config.get("auth")
        if isinstance(auth_cfg, dict) and auth_cfg.get("type") == "oauth":
            return True
        base_url = str(self.config.get("base_url") or self.default_base_url or "")
        if "api.openai.com" not in base_url:
            return False
        token = api_key if api_key is not None else self.get_credential()
        return is_chatgpt_signin_token(token)

    def _build_request(self, context: Context, model: ModelConfig) -> dict:
        body = super()._build_request(context, model)
        if self._is_chatgpt_oauth():
            # 对应 pi-ai openai-responses.ts:358-376：Sign in with ChatGPT 拒绝以下字段
            for unsupported in (
                "prompt_cache_retention",
                "prompt_cache_options",
                "max_output_tokens",
                "temperature",
            ):
                body.pop(unsupported, None)
        return body


@register_provider
class OpenAICodexProvider(OpenAIResponsesProvider):
    """OpenAI Codex（ChatGPT Plus/Pro 订阅后端）内置 adapter（``name="openai-codex"``）。

    实现参考：pi-ai（commit ``356d346e4``）``packages/ai/src/api/openai-codex-responses.ts``：
    - 默认端点 ``https://chatgpt.com/backend-api``，路径 ``/codex/responses``；
    - 从 JWT ``https://api.openai.com/auth`` claim 提取 ``chatgpt_account_id``
      写入 ``chatgpt-account-id`` 请求头；
    - 附 ``originator``、``OpenAI-Beta: responses=experimental``、``session-id``；
    - 将系统提示词提升至顶层 ``instructions`` 字段（Codex 后端要求 ``instructions``
      为必填顶层字符串，且 ``input`` 不包含 ``system`` 角色消息），并剥离
      ``max_output_tokens`` / ``temperature``。
    """

    name: ClassVar[str] = "openai-codex"
    oauth_flow_id: ClassVar[str] = "openai-codex"
    default_base_url: ClassVar[str | None] = "https://chatgpt.com/backend-api"
    config_fields: ClassVar[tuple[ProviderConfigField, ...]] = (
        ProviderConfigField(name="originator", prompt="Codex originator", default="flowing", persist_default=False),
        ProviderConfigField(name="session_id", prompt="Session ID (optional)", default="", persist_default=False),
    )

    def _endpoint_path(self, model: ModelConfig) -> str:
        base_url = str(self.config.get("base_url") or self.default_base_url or "").rstrip("/")
        if base_url.endswith("/codex/responses"):
            return ""
        if base_url.endswith("/codex"):
            return "/responses"
        return "/codex/responses"

    def _build_headers(self, auth: Any, *, stream: bool = False) -> dict[str, str]:
        headers = super()._build_headers(auth, stream=stream)
        headers["OpenAI-Beta"] = "responses=experimental"
        originator = self.config.get("originator") or "flowing"
        headers["originator"] = str(originator)
        session_id = self.config.get("session_id")
        if isinstance(session_id, str) and session_id.strip():
            headers["session-id"] = session_id.strip()
            headers["x-client-request-id"] = session_id.strip()
        if "chatgpt-account-id" not in headers and auth.api_key:
            account_id = OpenAICodexOAuthFlow.extract_account_id(auth.api_key)
            if account_id:
                headers["chatgpt-account-id"] = account_id
        return headers

    def _build_request(self, context: Context, model: ModelConfig) -> dict:
        body = super()._build_request(context, model)
        # Codex 后端：将所有 system 消息（含 system_prompt 与对话内 SYSTEM）提取至顶层 instructions
        sys_parts: list[str] = []
        filtered_input: list[dict[str, Any]] = []
        for item in body.get("input") or []:
            if isinstance(item, dict) and item.get("role") == "system":
                c = item.get("content")
                if isinstance(c, str) and c:
                    sys_parts.append(c)
                continue
            filtered_input.append(item)
        body["instructions"] = "\n\n".join(sys_parts) if sys_parts else "You are a helpful assistant."
        body["input"] = filtered_input
        body["stream"] = True
        # Codex 后端不支持 max_output_tokens / temperature
        body.pop("max_output_tokens", None)
        body.pop("temperature", None)
        return body

    async def generate(self, context: Context, model: ModelConfig) -> Any:
        """Codex 后端强制要求 ``stream: true``，非流式调用复用流式通道拼装完整响应。"""
        from flowing.message import Message, MessageKind, TextBlock, ThinkingBlock, ToolCallBlock
        from flowing.providers.provider import ProviderResponse

        accumulated: dict[int, Any] = {}
        final_usage = None
        final_provider_data: dict[str, Any] = {}
        final_model = ""
        async for delta in self.generate_stream(context, model):
            if delta.block is not None:
                accumulated[delta.content_index] = delta.block
            elif delta.kind == "thinking":
                ex = accumulated.get(delta.content_index)
                if isinstance(ex, ThinkingBlock):
                    accumulated[delta.content_index] = ThinkingBlock(
                        thinking=ex.thinking + delta.text,
                        signature=ex.signature or delta.signature,
                    )
                else:
                    accumulated[delta.content_index] = ThinkingBlock(
                        thinking=delta.text, signature=delta.signature,
                    )
            elif delta.text or delta.content_index in accumulated:
                ex = accumulated.get(delta.content_index)
                accumulated[delta.content_index] = TextBlock(
                    text=(ex.text if isinstance(ex, TextBlock) else "") + delta.text
                )
            if delta.usage is not None:
                final_usage = delta.usage
            if delta.provider_data is not None:
                final_provider_data = delta.provider_data
            if delta.model:
                final_model = delta.model
        blocks = [accumulated[i] for i in sorted(accumulated)]
        msg = Message(kind=MessageKind.PROVIDER, content=blocks, usage=final_usage)
        has_tools = any(isinstance(b, ToolCallBlock) for b in blocks)
        return ProviderResponse(
            message=msg,
            model=final_model or str(model.model or ""),
            finish=not has_tools,
            provider_data=final_provider_data,
        )
