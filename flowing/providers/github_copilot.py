"""``flowing.providers.github_copilot`` —— GitHub Copilot 内置 adapter（三协议）。

实现参考：pi-ai（commit ``356d346e4``）``packages/ai/src/providers/github-copilot.ts``、
``src/auth/oauth/github-copilot.ts`` 与 ``src/api/github-copilot-headers.ts``：
- 静态编辑器身份头：``User-Agent``、``Editor-Version``、``Editor-Plugin-Version``、
  ``Copilot-Integration-Id: vscode-chat``；
- 逐请求动态头：``X-Initiator``（最后消息为 ``PROVIDER``/``TOOL`` 时为 ``"agent"``，
  否则 ``"user"``）、``Openai-Intent: conversation-edits``、存在图片时附
  ``Copilot-Vision-Request: true``；
- 支持 GitHub Copilot OAuth（两段换票 + ``proxy-ep`` 动态 ``base_url``）；
- Anthropic 协议形态使用 ``Authorization: Bearer`` 替代 ``x-api-key``。
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, ClassVar

from flowing.context import Context
from flowing.message import ImageBlock, MessageKind
from flowing.model import ModelConfig
from flowing.providers._oauth import GitHubCopilotOAuthFlow, extract_copilot_base_url
from flowing.providers.anthropic_messages import AnthropicMessagesProvider
from flowing.providers.openai_completions import OpenAICompletionsProvider
from flowing.providers.openai_responses import OpenAIResponsesProvider
from flowing.providers.provider import register_provider

COPILOT_STATIC_HEADERS: dict[str, str] = dict(GitHubCopilotOAuthFlow.COPILOT_HEADERS)
_COPILOT_DYNAMIC_HEADERS: ContextVar[dict[str, str]] = ContextVar("_copilot_dynamic_headers", default={})


def build_copilot_dynamic_headers(context: Context) -> dict[str, str]:
    """对应 pi-ai ``buildCopilotDynamicHeaders``。"""
    last_msg = context.messages[-1] if context.messages else None
    is_agent = last_msg is not None and last_msg.kind in (MessageKind.PROVIDER, MessageKind.TOOL)
    headers: dict[str, str] = {
        "X-Initiator": "agent" if is_agent else "user",
        "Openai-Intent": "conversation-edits",
    }
    has_images = any(
        isinstance(b, ImageBlock)
        for m in context.messages
        for b in m.content
    )
    if has_images:
        headers["Copilot-Vision-Request"] = "true"
    return headers


@register_provider
class GitHubCopilotProvider(OpenAICompletionsProvider):
    """GitHub Copilot OpenAI Completions 内置 adapter（``name="github-copilot"``）。"""

    name: ClassVar[str] = "github-copilot"
    oauth_flow_id: ClassVar[str] = "github-copilot"
    default_base_url: ClassVar[str | None] = "https://api.individual.githubcopilot.com"

    def _additional_headers(self) -> dict[str, str]:
        return {**COPILOT_STATIC_HEADERS, **_COPILOT_DYNAMIC_HEADERS.get()}

    async def resolve_auth(self, *, force_refresh: bool = False) -> Any:
        auth = await super().resolve_auth(force_refresh=force_refresh)
        if not auth.base_url and auth.api_key and "proxy-ep=" in auth.api_key:
            auth.base_url = extract_copilot_base_url(auth.api_key)
        return auth

    def _build_request(self, context: Context, model: ModelConfig) -> dict:
        _COPILOT_DYNAMIC_HEADERS.set(build_copilot_dynamic_headers(context))
        return super()._build_request(context, model)


@register_provider
class GitHubCopilotAnthropicProvider(AnthropicMessagesProvider):
    """GitHub Copilot Anthropic Messages 内置 adapter（``name="github-copilot-anthropic"``）。"""

    name: ClassVar[str] = "github-copilot-anthropic"
    oauth_flow_id: ClassVar[str] = "github-copilot"
    default_base_url: ClassVar[str | None] = "https://api.individual.githubcopilot.com"

    def _build_headers(self, auth: Any, *, stream: bool = False) -> dict[str, str]:
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "anthropic-version": self.anthropic_version,
        }
        if stream:
            headers["Accept"] = "text/event-stream"
        # Copilot Anthropic 端点使用 Authorization: Bearer 而非 x-api-key
        if auth.api_key:
            headers["Authorization"] = f"Bearer {auth.api_key}"
        headers.update(auth.headers)
        headers.update(COPILOT_STATIC_HEADERS)
        headers.update(_COPILOT_DYNAMIC_HEADERS.get())
        return headers

    async def resolve_auth(self, *, force_refresh: bool = False) -> Any:
        auth = await super().resolve_auth(force_refresh=force_refresh)
        if not auth.base_url and auth.api_key and "proxy-ep=" in auth.api_key:
            auth.base_url = extract_copilot_base_url(auth.api_key)
        return auth

    def _build_request(self, context: Context, model: ModelConfig) -> dict:
        _COPILOT_DYNAMIC_HEADERS.set(build_copilot_dynamic_headers(context))
        return super()._build_request(context, model)


@register_provider
class GitHubCopilotResponsesProvider(OpenAIResponsesProvider):
    """GitHub Copilot OpenAI Responses 内置 adapter（``name="github-copilot-responses"``）。"""

    name: ClassVar[str] = "github-copilot-responses"
    oauth_flow_id: ClassVar[str] = "github-copilot"
    default_base_url: ClassVar[str | None] = "https://api.individual.githubcopilot.com"

    def _additional_headers(self) -> dict[str, str]:
        return {**COPILOT_STATIC_HEADERS, **_COPILOT_DYNAMIC_HEADERS.get()}

    async def resolve_auth(self, *, force_refresh: bool = False) -> Any:
        auth = await super().resolve_auth(force_refresh=force_refresh)
        if not auth.base_url and auth.api_key and "proxy-ep=" in auth.api_key:
            auth.base_url = extract_copilot_base_url(auth.api_key)
        return auth

    def _build_request(self, context: Context, model: ModelConfig) -> dict:
        _COPILOT_DYNAMIC_HEADERS.set(build_copilot_dynamic_headers(context))
        return super()._build_request(context, model)
