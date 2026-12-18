"""``flowing.providers.vendors`` —— 主流 API 厂商内置 adapter（对齐 pi-ai 目录）。

包含：
- :class:`XAIProvider`（``name="xai"``，OpenAI Responses + xAI OAuth）
- :class:`MetaProvider`（``name="meta"``，OpenAI Responses + Meta Muse OAuth）
- :class:`CerebrasProvider`（``name="cerebras"``）
- :class:`FireworksProvider`（``name="fireworks"``）与 :class:`FireworksAnthropicProvider`（``name="fireworks-anthropic"``）
- :class:`TogetherProvider`（``name="together"``，支持 ``reasoning: {enabled}``）
- :class:`BasetenProvider`（``name="baseten"``）
- :class:`NvidiaProvider`（``name="nvidia"``，附 ``NVCF-POLL-SECONDS: 3600``）
- :class:`HuggingFaceProvider`（``name="huggingface"``）
- :class:`AntLingProvider`（``name="ant-ling"``）
- :class:`MoonshotGlobalProvider`（``name="moonshot-global"``，``https://api.moonshot.ai/v1``）
"""

from __future__ import annotations

from typing import ClassVar

from flowing.context import Context
from flowing.model import ModelConfig
from flowing.providers.anthropic_messages import AnthropicMessagesProvider
from flowing.providers.openai_completions import OpenAICompletionsProvider
from flowing.providers.openai_responses import OpenAIResponsesProvider
from flowing.providers.provider import ModelConfigField, register_provider


@register_provider
class XAIProvider(OpenAIResponsesProvider):
    """xAI 官方端点内置 adapter（``name="xai"``，支持 API Key 与 SuperGrok OAuth）。"""

    name: ClassVar[str] = "xai"
    oauth_flow_id: ClassVar[str] = "xai"
    default_base_url: ClassVar[str | None] = "https://api.x.ai/v1"


@register_provider
class MetaProvider(OpenAIResponsesProvider):
    """Meta AI 官方端点内置 adapter（``name="meta"``，支持 API Key 与 Muse 订阅 OAuth）。"""

    name: ClassVar[str] = "meta"
    oauth_flow_id: ClassVar[str] = "meta"
    default_base_url: ClassVar[str | None] = "https://api.meta.ai/v1"


@register_provider
class CerebrasProvider(OpenAICompletionsProvider):
    """Cerebras 官方端点内置 adapter（``name="cerebras"``）。"""

    name: ClassVar[str] = "cerebras"
    default_base_url: ClassVar[str | None] = "https://api.cerebras.ai/v1"


@register_provider
class FireworksProvider(OpenAICompletionsProvider):
    """Fireworks AI OpenAI Completions 内置 adapter（``name="fireworks"``）。"""

    name: ClassVar[str] = "fireworks"
    default_base_url: ClassVar[str | None] = "https://api.fireworks.ai/inference/v1"


@register_provider
class FireworksAnthropicProvider(AnthropicMessagesProvider):
    """Fireworks AI Anthropic Messages 内置 adapter（``name="fireworks-anthropic"``）。"""

    name: ClassVar[str] = "fireworks-anthropic"
    default_base_url: ClassVar[str | None] = "https://api.fireworks.ai/inference"


@register_provider
class TogetherProvider(OpenAICompletionsProvider):
    """Together AI 官方端点内置 adapter（``name="together"``）。

    按 pi-ai ``thinkingFormat: "together"`` 规约：支持 ``reasoning_enabled`` /
    ``reasoning.enabled`` 写入 ``body["reasoning"] = {"enabled": bool}``。
    """

    name: ClassVar[str] = "together"
    default_base_url: ClassVar[str | None] = "https://api.together.ai/v1"
    model_fields: ClassVar[tuple[ModelConfigField, ...]] = (
        ModelConfigField(
            name="reasoning.enabled",
            prompt="Enable reasoning (true/false)",
            parser=lambda v: v if isinstance(v, bool) else (_ for _ in ()).throw(ValueError("must be a boolean")),
        ),
    )

    def _build_request(self, context: Context, model: ModelConfig) -> dict:
        body = super()._build_request(context, model)
        enabled = model._extra.get("reasoning.enabled")
        if enabled is None:
            enabled = model._extra.get("reasoning_enabled")
        if isinstance(enabled, bool):
            body["reasoning"] = {"enabled": enabled}
        return body


@register_provider
class BasetenProvider(OpenAICompletionsProvider):
    """Baseten 官方端点内置 adapter（``name="baseten"``）。"""

    name: ClassVar[str] = "baseten"
    default_base_url: ClassVar[str | None] = "https://inference.baseten.co/v1"


@register_provider
class NvidiaProvider(OpenAICompletionsProvider):
    """NVIDIA NIM 官方端点内置 adapter（``name="nvidia"``）。"""

    name: ClassVar[str] = "nvidia"
    default_base_url: ClassVar[str | None] = "https://integrate.api.nvidia.com/v1"

    def _additional_headers(self) -> dict[str, str]:
        return {"NVCF-POLL-SECONDS": "3600"}


@register_provider
class HuggingFaceProvider(OpenAICompletionsProvider):
    """Hugging Face Inference Router 内置 adapter（``name="huggingface"``）。"""

    name: ClassVar[str] = "huggingface"
    default_base_url: ClassVar[str | None] = "https://router.huggingface.co/v1"


@register_provider
class AntLingProvider(OpenAICompletionsProvider):
    """Ant Ling 官方端点内置 adapter（``name="ant-ling"``）。"""

    name: ClassVar[str] = "ant-ling"
    default_base_url: ClassVar[str | None] = "https://api.ant-ling.com/v1"


@register_provider
class MoonshotGlobalProvider(OpenAICompletionsProvider):
    """Moonshot AI 国际端点内置 adapter（``name="moonshot-global"``）。"""

    name: ClassVar[str] = "moonshot-global"
    default_base_url: ClassVar[str | None] = "https://api.moonshot.ai/v1"
