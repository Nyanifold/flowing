"""``flowing.providers.gateways`` —— 云网关内置 adapter（Cloudflare / Vercel）。

实现参考：pi-ai（commit ``356d346e4``）
- ``packages/ai/src/api/cloudflare.ts`` & ``packages/ai/src/providers/cloudflare-auth.ts``
- ``packages/ai/src/providers/vercel-ai-gateway.ts``
"""

from __future__ import annotations

import os
from typing import Any, ClassVar

from flowing.providers.anthropic_messages import AnthropicMessagesProvider
from flowing.providers.openai_completions import OpenAICompletionsProvider
from flowing.providers.provider import ProviderConfigField, register_provider


def _cloudflare_gateway_base_url(config: Any, suffix: str) -> str | None:
    explicit = config.get("base_url")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().rstrip("/")
    account_id = config.get("account_id") or os.environ.get("CLOUDFLARE_ACCOUNT_ID")
    gateway_id = config.get("gateway_id") or os.environ.get("CLOUDFLARE_GATEWAY_ID")
    if account_id and gateway_id:
        return f"https://gateway.ai.cloudflare.com/v1/{account_id}/{gateway_id}/{suffix}"
    return None


@register_provider
class CloudflareAIGatewayProvider(OpenAICompletionsProvider):
    """Cloudflare AI Gateway（OpenAI 兼容 ``/compat``，``name="cloudflare-ai-gateway"``）。

    按 pi-ai ``cloudflare-auth.ts`` 规约：
    - 端点为 ``https://gateway.ai.cloudflare.com/v1/{account_id}/{gateway_id}/compat``；
    - 发送 ``cf-aig-authorization: Bearer <key>`` 并清空 ``Authorization`` 头（BYOK 上游密钥由网关管理）。
    """

    name: ClassVar[str] = "cloudflare-ai-gateway"
    default_base_url: ClassVar[str | None] = None
    config_fields: ClassVar[tuple[ProviderConfigField, ...]] = (
        ProviderConfigField(name="base_url", prompt="Custom gateway endpoint (optional if account_id/gateway_id set)", default="", persist_default=False),
        ProviderConfigField(name="account_id", prompt="Cloudflare Account ID", default="", persist_default=False),
        ProviderConfigField(name="gateway_id", prompt="Cloudflare AI Gateway ID", default="", persist_default=False),
    )

    async def resolve_auth(self, *, force_refresh: bool = False) -> Any:
        auth = await super().resolve_auth(force_refresh=force_refresh)
        if not auth.base_url:
            resolved = _cloudflare_gateway_base_url(self.config, "compat")
            if resolved:
                auth.base_url = resolved
        if auth.api_key:
            auth.headers["cf-aig-authorization"] = f"Bearer {auth.api_key}"
            auth.api_key = None  # 清空 Authorization 头，避免覆盖网关内上游凭据
        return auth


@register_provider
class CloudflareAIGatewayAnthropicProvider(AnthropicMessagesProvider):
    """Cloudflare AI Gateway（Anthropic ``/anthropic``，``name="cloudflare-ai-gateway-anthropic"``）。"""

    name: ClassVar[str] = "cloudflare-ai-gateway-anthropic"
    default_base_url: ClassVar[str | None] = None
    config_fields: ClassVar[tuple[ProviderConfigField, ...]] = (
        ProviderConfigField(name="base_url", prompt="Custom gateway endpoint (optional if account_id/gateway_id set)", default="", persist_default=False),
        ProviderConfigField(name="account_id", prompt="Cloudflare Account ID", default="", persist_default=False),
        ProviderConfigField(name="gateway_id", prompt="Cloudflare AI Gateway ID", default="", persist_default=False),
    )

    async def resolve_auth(self, *, force_refresh: bool = False) -> Any:
        auth = await super().resolve_auth(force_refresh=force_refresh)
        if not auth.base_url:
            resolved = _cloudflare_gateway_base_url(self.config, "anthropic")
            if resolved:
                auth.base_url = resolved
        if auth.api_key:
            auth.headers["cf-aig-authorization"] = f"Bearer {auth.api_key}"
            auth.api_key = None  # 清空 x-api-key 头
        return auth


@register_provider
class CloudflareWorkersAIProvider(OpenAICompletionsProvider):
    """Cloudflare Workers AI 内置 adapter（``name="cloudflare-workers-ai"``）。"""

    name: ClassVar[str] = "cloudflare-workers-ai"
    default_base_url: ClassVar[str | None] = None
    config_fields: ClassVar[tuple[ProviderConfigField, ...]] = (
        ProviderConfigField(name="base_url", prompt="Custom Workers AI endpoint (optional if account_id set)", default="", persist_default=False),
        ProviderConfigField(name="account_id", prompt="Cloudflare Account ID", default="", persist_default=False),
    )

    async def resolve_auth(self, *, force_refresh: bool = False) -> Any:
        auth = await super().resolve_auth(force_refresh=force_refresh)
        if not auth.base_url and not self.config.get("base_url"):
            account_id = self.config.get("account_id") or os.environ.get("CLOUDFLARE_ACCOUNT_ID")
            if account_id:
                auth.base_url = f"https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1"
        return auth


@register_provider
class VercelAIGatewayProvider(AnthropicMessagesProvider):
    """Vercel AI Gateway 内置 adapter（``name="vercel-ai-gateway"``）。"""

    name: ClassVar[str] = "vercel-ai-gateway"
    default_base_url: ClassVar[str | None] = "https://ai-gateway.vercel.sh"
