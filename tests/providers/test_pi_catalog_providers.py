"""Tests for pi-ai catalog parity providers (coding plans, gateways, vendors)."""

from __future__ import annotations

import pytest

from flowing.context import Context
from flowing.model import ModelConfig
from flowing.providers import provider_adapters
from flowing.providers.coding_plans import OpenCodeAnthropicProvider, OpenCodeProvider
from flowing.providers.gateways import (
    CloudflareAIGatewayAnthropicProvider,
    CloudflareAIGatewayProvider,
    CloudflareWorkersAIProvider,
    VercelAIGatewayProvider,
)
from flowing.providers.provider import ProviderConfig
from flowing.providers.vendors import (
    MetaProvider,
    NvidiaProvider,
    TogetherProvider,
    XAIProvider,
)


def test_all_pi_catalog_providers_registered():
    adapters = provider_adapters()
    expected = {
        # Existing 12
        "anthropic", "bedrock", "deepseek", "deepseek-anthropic", "deepseek-responses",
        "groq", "kimi-coding", "kimi-coding-anthropic", "moonshot", "moonshot-anthropic",
        "moonshot-responses", "openrouter",
        # New core & dual-protocol
        "openrouter-anthropic", "openai", "openai-responses", "openai-codex",
        "azure-openai", "azure-openai-completions", "google", "google-vertex",
        "bedrock-converse", "github-copilot", "github-copilot-anthropic",
        "github-copilot-responses", "mistral",
        # Coding plans
        "zai", "zai-coding-cn", "minimax", "minimax-cn",
        "qwen-token-plan", "qwen-token-plan-cn", "qwen-token-plan-individual",
        "qwen-token-plan-individual-cn", "xiaomi", "xiaomi-token-plan-ams",
        "xiaomi-token-plan-cn", "xiaomi-token-plan-sgp", "opencode", "opencode-anthropic",
        # Gateways
        "cloudflare-ai-gateway", "cloudflare-ai-gateway-anthropic",
        "cloudflare-workers-ai", "vercel-ai-gateway",
        # Vendors
        "xai", "meta", "cerebras", "fireworks", "fireworks-anthropic",
        "together", "baseten", "nvidia", "huggingface", "ant-ling", "moonshot-global",
    }
    missing = expected - set(dict(adapters).keys())
    assert not missing, f"Missing registered adapters: {missing}"


@pytest.mark.asyncio
async def test_cloudflare_gateways_auth_and_endpoints():
    cf = CloudflareAIGatewayProvider(ProviderConfig({
        "api_key": "cf-key",
        "account_id": "acc123",
        "gateway_id": "gw456",
    }))
    auth = await cf.resolve_auth()
    assert auth.base_url == "https://gateway.ai.cloudflare.com/v1/acc123/gw456/compat"
    assert auth.headers["cf-aig-authorization"] == "Bearer cf-key"
    assert auth.api_key is None

    cfa = CloudflareAIGatewayAnthropicProvider(ProviderConfig({
        "api_key": "cf-key",
        "account_id": "acc123",
        "gateway_id": "gw456",
    }))
    autha = await cfa.resolve_auth()
    assert autha.base_url == "https://gateway.ai.cloudflare.com/v1/acc123/gw456/anthropic"
    assert autha.headers["cf-aig-authorization"] == "Bearer cf-key"
    assert autha.api_key is None

    cfw = CloudflareWorkersAIProvider(ProviderConfig({"api_key": "cf-key", "account_id": "acc123"}))
    authw = await cfw.resolve_auth()
    assert authw.base_url == "https://api.cloudflare.com/client/v4/accounts/acc123/ai/v1"
    assert authw.api_key == "cf-key"

    vercel = VercelAIGatewayProvider(ProviderConfig({"api_key": "v-key"}))
    assert vercel.default_base_url == "https://ai-gateway.vercel.sh"


def test_vendor_and_coding_plan_quirks():
    # Together reasoning.enabled
    tog = TogetherProvider(ProviderConfig({"api_key": "t-key"}))
    body = tog._build_request(Context([], [], []), ModelConfig(model="deepseek-r1", provider="together", extra={"reasoning.enabled": True}))
    assert body["reasoning"] == {"enabled": True}

    # NVIDIA poll header
    nv = NvidiaProvider(ProviderConfig({"api_key": "n-key"}))
    assert nv._additional_headers()["NVCF-POLL-SECONDS"] == "3600"

    # OpenCode headers
    oc = OpenCodeProvider(ProviderConfig({"api_key": "oc-key", "session_id": "s1"}))
    assert oc._additional_headers() == {"x-opencode-client": "flowing", "x-opencode-session": "s1"}
    oca = OpenCodeAnthropicProvider(ProviderConfig({"api_key": "oc-key", "session_id": "s2"}))
    assert oca._additional_headers() == {"x-opencode-client": "flowing", "x-opencode-session": "s2"}

    # xAI & Meta OAuth flow bindings
    assert XAIProvider.oauth_flow_id == "xai"
    assert MetaProvider.oauth_flow_id == "meta"
