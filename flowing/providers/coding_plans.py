"""``flowing.providers.coding_plans`` —— 主流 Coding-Plan / Token-Plan 内置 adapter。

实现参考：pi-ai（commit ``356d346e4``）``packages/ai/src/providers/all.ts`` 与各 provider 定义：
- Z.AI / 智谱 Coding（``zai``、``zai-coding-cn``）
- MiniMax（``minimax``、``minimax-cn``，Anthropic Messages 协议）
- Qwen Token Plan（``qwen-token-plan`` / ``-cn`` / ``-individual`` / ``-individual-cn``）
- Xiaomi & Token Plan（``xiaomi`` / ``xiaomi-token-plan-{ams,cn,sgp}``）
- OpenCode（``opencode`` / ``opencode-anthropic``，附 ``x-opencode-session`` / ``x-opencode-client``）
"""

from __future__ import annotations

from typing import ClassVar

from flowing.providers.anthropic_messages import AnthropicMessagesProvider
from flowing.providers.openai_completions import OpenAICompletionsProvider
from flowing.providers.provider import ProviderConfigField, register_provider


@register_provider
class ZaiProvider(OpenAICompletionsProvider):
    """Z.AI Coding 国际端点内置 adapter（``name="zai"``）。"""

    name: ClassVar[str] = "zai"
    default_base_url: ClassVar[str | None] = "https://api.z.ai/api/coding/paas/v4"


@register_provider
class ZaiCodingCNProvider(OpenAICompletionsProvider):
    """智谱 Z.AI Coding 国内端点内置 adapter（``name="zai-coding-cn"``）。"""

    name: ClassVar[str] = "zai-coding-cn"
    default_base_url: ClassVar[str | None] = "https://open.bigmodel.cn/api/coding/paas/v4"


@register_provider
class MiniMaxProvider(AnthropicMessagesProvider):
    """MiniMax 国际端点内置 adapter（``name="minimax"``，Anthropic Messages 协议）。"""

    name: ClassVar[str] = "minimax"
    default_base_url: ClassVar[str | None] = "https://api.minimax.io/anthropic"


@register_provider
class MiniMaxCNProvider(AnthropicMessagesProvider):
    """MiniMax 国内端点内置 adapter（``name="minimax-cn"``，Anthropic Messages 协议）。"""

    name: ClassVar[str] = "minimax-cn"
    default_base_url: ClassVar[str | None] = "https://api.minimaxi.com/anthropic"


@register_provider
class QwenTokenPlanProvider(OpenAICompletionsProvider):
    """Qwen Token Plan Team 国际端点内置 adapter（``name="qwen-token-plan"``）。"""

    name: ClassVar[str] = "qwen-token-plan"
    default_base_url: ClassVar[str | None] = "https://token-plan.maas.qwencloudapi.com/compatible-mode/v1"


@register_provider
class QwenTokenPlanCNProvider(OpenAICompletionsProvider):
    """Qwen Token Plan Team 国内端点内置 adapter（``name="qwen-token-plan-cn"``）。"""

    name: ClassVar[str] = "qwen-token-plan-cn"
    default_base_url: ClassVar[str | None] = "https://token-plan.maas.qianwenaiapi.com/compatible-mode/v1"


@register_provider
class QwenTokenPlanIndividualProvider(OpenAICompletionsProvider):
    """Qwen Token Plan Individual 国际端点内置 adapter（``name="qwen-token-plan-individual"``）。"""

    name: ClassVar[str] = "qwen-token-plan-individual"
    default_base_url: ClassVar[str | None] = "https://token-plan.maas.qwencloudapi.com/compatible-mode/v1"


@register_provider
class QwenTokenPlanIndividualCNProvider(OpenAICompletionsProvider):
    """Qwen Token Plan Individual 国内端点内置 adapter（``name="qwen-token-plan-individual-cn"``）。"""

    name: ClassVar[str] = "qwen-token-plan-individual-cn"
    default_base_url: ClassVar[str | None] = "https://token-plan.maas.qianwenaiapi.com/compatible-mode/v1"


@register_provider
class XiaomiProvider(OpenAICompletionsProvider):
    """Xiaomi MiMo 官方端点内置 adapter（``name="xiaomi"``）。"""

    name: ClassVar[str] = "xiaomi"
    default_base_url: ClassVar[str | None] = "https://api.xiaomimimo.com/v1"


@register_provider
class XiaomiTokenPlanAMSProvider(OpenAICompletionsProvider):
    """Xiaomi Token Plan AMS 端点内置 adapter（``name="xiaomi-token-plan-ams"``）。"""

    name: ClassVar[str] = "xiaomi-token-plan-ams"
    default_base_url: ClassVar[str | None] = "https://token-plan-ams.xiaomimimo.com/v1"


@register_provider
class XiaomiTokenPlanCNProvider(OpenAICompletionsProvider):
    """Xiaomi Token Plan CN 端点内置 adapter（``name="xiaomi-token-plan-cn"``）。"""

    name: ClassVar[str] = "xiaomi-token-plan-cn"
    default_base_url: ClassVar[str | None] = "https://token-plan-cn.xiaomimimo.com/v1"


@register_provider
class XiaomiTokenPlanSGPProvider(OpenAICompletionsProvider):
    """Xiaomi Token Plan SGP 端点内置 adapter（``name="xiaomi-token-plan-sgp"``）。"""

    name: ClassVar[str] = "xiaomi-token-plan-sgp"
    default_base_url: ClassVar[str | None] = "https://token-plan-sgp.xiaomimimo.com/v1"


def _opencode_headers(config) -> dict[str, str]:
    headers: dict[str, str] = {"x-opencode-client": str(config.get("client_name") or "flowing")}
    session_id = config.get("session_id")
    if isinstance(session_id, str) and session_id.strip():
        headers["x-opencode-session"] = session_id.strip()
    return headers


@register_provider
class OpenCodeProvider(OpenAICompletionsProvider):
    """OpenCode Zen / Go Completions 内置 adapter（``name="opencode"``）。"""

    name: ClassVar[str] = "opencode"
    default_base_url: ClassVar[str | None] = "https://opencode.ai/zen/v1"
    config_fields: ClassVar[tuple[ProviderConfigField, ...]] = (
        ProviderConfigField(name="session_id", prompt="OpenCode session ID (optional)", default="", persist_default=False),
        ProviderConfigField(name="client_name", prompt="OpenCode client header", default="flowing", persist_default=False),
    )

    def _additional_headers(self) -> dict[str, str]:
        return _opencode_headers(self.config)


@register_provider
class OpenCodeAnthropicProvider(AnthropicMessagesProvider):
    """OpenCode Zen / Go Anthropic Messages 内置 adapter（``name="opencode-anthropic"``）。"""

    name: ClassVar[str] = "opencode-anthropic"
    default_base_url: ClassVar[str | None] = "https://opencode.ai/zen"
    config_fields: ClassVar[tuple[ProviderConfigField, ...]] = (
        ProviderConfigField(name="session_id", prompt="OpenCode session ID (optional)", default="", persist_default=False),
        ProviderConfigField(name="client_name", prompt="OpenCode client header", default="flowing", persist_default=False),
    )

    def _additional_headers(self) -> dict[str, str]:
        return _opencode_headers(self.config)
