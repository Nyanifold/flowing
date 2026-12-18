"""``flowing.providers.openrouter`` —— OpenRouter 内置 adapter（Completions + Anthropic 双协议）。

.. rubric:: 功能介绍

本模块承载 OpenRouter 聚合端点的两种内置实现（实现参考：pi-ai commit ``356d346e4``）：
- :class:`OpenRouterProvider`（``name="openrouter"``，继承
  :class:`~flowing.providers.openai_completions.OpenAICompletionsProvider`，
  默认 ``https://openrouter.ai/api/v1``）；
- :class:`OpenRouterAnthropicProvider`（``name="openrouter-anthropic"``，继承
  :class:`~flowing.providers.anthropic_messages.AnthropicMessagesProvider`，
  默认 ``https://openrouter.ai/api``，面向 ``anthropic/*`` 模型的原生 Messages 端点）。

能力要点：
- 归因头（``HTTP-Referer``、``X-OpenRouter-Title``、``X-OpenRouter-Categories``）、
  会话亲和头（``x-session-id``）与 ``X-OpenRouter-Metadata: enabled``；
- 完整 ``reasoning`` 请求对象（``effort`` / ``max_tokens`` / ``exclude`` / ``enabled``）与
  ``provider_routing`` 路由对象；
- 真实计费提取（``usage.cost`` 及 BYOK ``cost_details.upstream_inference_cost`` 合并）；
- ``native_finish_reason`` 追踪与静默空响应检测（非正常结束原因的空 ``stop`` 转为可重试 ``ServerError``）。

.. rubric:: 隐式上下文清洗

- **Anthropic 模型缓存断点注入**：在 :class:`OpenRouterProvider` 上调用 ``anthropic/*`` /
  ``~anthropic/*`` 模型且启用缓存（``PromptSegment.cache`` 非空或 ``cache_retention`` 为
  ``short``/``long``）时，隐式将首条 ``system``/``developer`` 消息与倒序最后一条非空
  ``user``/``assistant``/``tool`` 消息的字符串 ``content`` 转为内容块列表并附带
  ``cache_control: {"type": "ephemeral", ...}``，同时为末尾 ``tools`` 定义附带 ``cache_control``。
- 其余 OpenAI Completions 层隐式清洗（工具结果媒体转移至合成 ``user`` 消息、
  ``reasoning_details`` 无状态回放）见 :mod:`flowing.providers.openai_completions`。
"""

from __future__ import annotations

from collections.abc import Mapping
import math
import re
from typing import Any, ClassVar

from flowing.context import Context
from flowing.errors import InvalidRequestError, ServerError
from flowing.model import ModelConfig
from flowing.providers.anthropic_messages import AnthropicMessagesProvider
from flowing.providers.openai_completions import OpenAICompletionsProvider
from flowing.providers.provider import (
    ModelConfigField,
    ProviderConfigField,
    ProviderResponse,
    register_provider,
)

# 对应 pi-ai: packages/ai/src/utils/openrouter-finish-reason.ts CLEAN_STOP_NATIVE_REASONS
CLEAN_STOP_NATIVE_REASONS: frozenset[str] = frozenset({
    "stop",
    "end_turn",
    "stop_sequence",
    "eos",
    "complete",
    "completed",
    "pause_turn",
    "compaction",
    "end_of_stream",
})

_ANTHROPIC_MODEL_RE = re.compile(r"^~?anthropic/")


def _parse_reasoning_effort(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("reasoning.effort must be a string")
    return value


def _parse_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("must be an integer")
    return value


def _parse_bool(value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError("must be a boolean")
    return value


def _is_valid_cost(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0


def extract_openrouter_cost(raw_usage: Mapping[str, Any] | None) -> float | None:
    """按 pi-ai ``applyOpenRouterReportedCost`` 语义计算 OpenRouter 计费总额（USD）。

    - 非 BYOK：直接取 ``usage.cost``（须为有限非负数）；
    - BYOK（``is_byok=True``）：``usage.cost + upstream_cost``，其中 ``upstream_cost`` 优先取
      ``cost_details.upstream_inference_cost``，为 ``None`` 时须同时存在有效的
      ``upstream_inference_prompt_cost`` 与 ``upstream_inference_completions_cost``；
      若 BYOK 上游计费不完整则返回 ``None``，不误报仅平台费。
    """
    if not isinstance(raw_usage, Mapping):
        return None
    cost = raw_usage.get("cost")
    if not _is_valid_cost(cost):
        return None
    total = float(cost)
    if raw_usage.get("is_byok") is True:
        details = raw_usage.get("cost_details")
        if not isinstance(details, Mapping):
            return None
        upstream = details.get("upstream_inference_cost")
        if _is_valid_cost(upstream):
            total += float(upstream)
        else:
            prompt_c = details.get("upstream_inference_prompt_cost")
            comp_c = details.get("upstream_inference_completions_cost")
            if _is_valid_cost(prompt_c) and _is_valid_cost(comp_c):
                total += float(prompt_c) + float(comp_c)
            else:
                return None
    return total


DEFAULT_OPENROUTER_REFERER: str = "https://github.com/Nyanifold/flowing"
DEFAULT_OPENROUTER_TITLE: str = "Flowing"


def _openrouter_headers(config: Mapping[str, Any]) -> dict[str, str]:
    headers: dict[str, str] = {"X-OpenRouter-Metadata": "enabled"}
    if "http_referer" in config:
        referer = config.get("http_referer")
        if isinstance(referer, str) and referer.strip():
            headers["HTTP-Referer"] = referer.strip()
    else:
        headers["HTTP-Referer"] = DEFAULT_OPENROUTER_REFERER
    if "app_title" in config:
        title = config.get("app_title")
        if isinstance(title, str) and title.strip():
            headers["X-OpenRouter-Title"] = title.strip()
    else:
        headers["X-OpenRouter-Title"] = DEFAULT_OPENROUTER_TITLE
    categories = config.get("app_categories")
    if isinstance(categories, str) and categories.strip():
        headers["X-OpenRouter-Categories"] = categories.strip()
    elif isinstance(categories, (list, tuple)):
        joined = ",".join(str(c).strip() for c in categories if str(c).strip())
        if joined:
            headers["X-OpenRouter-Categories"] = joined
    session_id = config.get("session_id")
    if isinstance(session_id, str) and session_id.strip():
        headers["x-session-id"] = session_id.strip()
    return headers


@register_provider
class OpenRouterProvider(OpenAICompletionsProvider):
    """OpenRouter 内置 adapter（``name="openrouter"``，OpenAI Completions 协议）。"""

    name: ClassVar[str] = "openrouter"
    oauth_flow_id: ClassVar[str] = "openrouter"
    config_fields: ClassVar[tuple[ProviderConfigField, ...]] = (
        ProviderConfigField(
            name="http_referer",
            prompt="App URL (HTTP-Referer)",
            default=DEFAULT_OPENROUTER_REFERER,
            persist_default=False,
        ),
        ProviderConfigField(
            name="app_title",
            prompt="App title (X-OpenRouter-Title)",
            default=DEFAULT_OPENROUTER_TITLE,
            persist_default=False,
        ),
        ProviderConfigField(
            name="app_categories",
            prompt="App categories (X-OpenRouter-Categories)",
            default="",
            persist_default=False,
        ),
    )
    model_fields: ClassVar[tuple[ModelConfigField, ...]] = (
        ModelConfigField(
            name="reasoning.effort",
            prompt="Recommended: reasoning effort (none/minimal/low/medium/high/xhigh/max)",
            parser=_parse_reasoning_effort,
        ),
        ModelConfigField(
            name="provider_routing",
            prompt="OpenRouter provider routing mapping (e.g. {order: [Anthropic], allow_fallbacks: false})",
            parser=lambda v: v if isinstance(v, dict) else (_ for _ in ()).throw(ValueError("provider_routing must be a mapping")),
        ),
        ModelConfigField(
            name="cache_retention",
            prompt="Anthropic prompt cache retention (short/long/none)",
            parser=str,
        ),
        ModelConfigField(
            name="reasoning.enabled",
            prompt="Enable reasoning (true/false)",
            parser=_parse_bool,
        ),
        ModelConfigField(
            name="reasoning.exclude",
            prompt="Exclude reasoning from response (true/false)",
            parser=_parse_bool,
        ),
        ModelConfigField(
            name="reasoning.max_tokens",
            prompt="Legacy reasoning max tokens budget (prefer reasoning.effort)",
            parser=_parse_int,
        ),
    )
    default_base_url: ClassVar[str | None] = "https://openrouter.ai/api/v1"

    def _additional_headers(self) -> dict[str, str]:
        return _openrouter_headers(self.config)

    def _build_request(self, context: Context, model: ModelConfig) -> dict:
        body = super()._build_request(context, model)

        # 组装 OpenRouter reasoning 请求对象
        reasoning_updates: dict[str, Any] = {}
        for field_name, key, expected in (
            ("reasoning.effort", "effort", str),
            ("reasoning.max_tokens", "max_tokens", int),
            ("reasoning.exclude", "exclude", bool),
            ("reasoning.enabled", "enabled", bool),
        ):
            try:
                val = model[field_name]
            except KeyError:
                continue
            if expected is int and isinstance(val, bool):
                raise InvalidRequestError(
                    f"models.yaml {field_name} must be an int, got bool"
                )
            if not isinstance(val, expected):
                label = "string" if expected is str else expected.__name__
                raise InvalidRequestError(
                    f"models.yaml {field_name} must be a {label}, "
                    f"got {type(val).__name__}"
                )
            reasoning_updates[key] = val

        if reasoning_updates:
            reasoning = body.get("reasoning")
            if reasoning is None:
                reasoning = {}
            elif not isinstance(reasoning, dict):
                raise InvalidRequestError(
                    "OpenRouter reasoning request field must be a mapping when "
                    "reasoning.* is configured"
                )
            else:
                reasoning = dict(reasoning)
            reasoning.update(reasoning_updates)
            body["reasoning"] = reasoning

        # OpenRouter provider 路由对象（order / only / ignore / allow_fallbacks / sort / zdr / ...）
        # 字段名使用 provider_routing（避免与 ModelConfig.provider 条目名字段冲突）
        routing = model._extra.get("provider_routing")
        if routing is not None:
            if not isinstance(routing, dict):
                raise InvalidRequestError(
                    f"models.yaml provider_routing must be a mapping, got {type(routing).__name__}"
                )
            existing_routing = body.get("provider")
            if isinstance(existing_routing, dict):
                merged = dict(existing_routing)
                merged.update(routing)
                body["provider"] = merged
            else:
                body["provider"] = dict(routing)

        # 对 anthropic/* 模型支持显式 Anthropic cache_control 断点注入（对应 pi-ai）
        model_id = str(model.model or "")
        cache_retention = model._extra.get("cache_retention")
        has_cache_hint = any(
            getattr(seg, "cache", None) is not None for seg in context.system_prompt
        )
        if _ANTHROPIC_MODEL_RE.match(model_id) and cache_retention != "none" and (
            has_cache_hint or cache_retention in ("short", "long")
        ):
            ttl = "1h" if cache_retention == "long" or model._extra.get("cache_ttl") == "1h" else None
            self._apply_anthropic_cache_control(body, ttl=ttl)

        return body

    def _cost_from_usage(self, raw_usage: dict) -> float | None:
        return extract_openrouter_cost(raw_usage)

    def _validate_completion(
        self,
        finish_reason: str | None,
        native_finish_reason: str | None,
        has_visible_output: bool,
        provider_data: dict[str, Any],
    ) -> None:
        super()._validate_completion(
            finish_reason, native_finish_reason, has_visible_output, provider_data
        )
        if native_finish_reason and finish_reason and native_finish_reason != finish_reason:
            provider_data["raw_stop_reason"] = f"{finish_reason}.{native_finish_reason}"
        # 对应 pi-ai flagOpenRouterEmptyStop：
        # OpenRouter 常将上游异常（如 Gemini MALFORMED_RESPONSE）折算为 finish_reason="stop" + 空内容
        if (
            finish_reason == "stop"
            and not has_visible_output
            and native_finish_reason is not None
            and native_finish_reason.lower() not in CLEAN_STOP_NATIVE_REASONS
        ):
            raise ServerError(
                f"OpenRouter returned an empty response (native_finish_reason: {native_finish_reason})"
            )

    def _map_response(self, resp: dict) -> ProviderResponse:
        response = super()._map_response(resp)
        metadata = resp.get("openrouter_metadata")
        if isinstance(metadata, Mapping):
            response.provider_data["openrouter_metadata"] = dict(metadata)
        return response

    def _provider_data_from_chunk(self, chunk: dict) -> dict:
        metadata = chunk.get("openrouter_metadata")
        if isinstance(metadata, Mapping):
            return {"openrouter_metadata": dict(metadata)}
        return {}


@register_provider
class OpenRouterAnthropicProvider(AnthropicMessagesProvider):
    """OpenRouter Anthropic Messages 协议内置 adapter（``name="openrouter-anthropic"``）。

    用于 ``anthropic/*`` 模型直连 OpenRouter 的 ``/api/v1/messages`` 端点，
    完整保留 Anthropic 原生 Prompt Caching（含 ``1h`` TTL）与思考块语义。
    """

    name: ClassVar[str] = "openrouter-anthropic"
    oauth_flow_id: ClassVar[str] = "openrouter"
    config_fields: ClassVar[tuple[ProviderConfigField, ...]] = (
        ProviderConfigField(
            name="http_referer",
            prompt="App URL (HTTP-Referer)",
            default=DEFAULT_OPENROUTER_REFERER,
            persist_default=False,
        ),
        ProviderConfigField(
            name="app_title",
            prompt="App title (X-OpenRouter-Title)",
            default=DEFAULT_OPENROUTER_TITLE,
            persist_default=False,
        ),
        ProviderConfigField(
            name="app_categories",
            prompt="App categories (X-OpenRouter-Categories)",
            default="",
            persist_default=False,
        ),
    )
    default_base_url: ClassVar[str | None] = "https://openrouter.ai/api"

    def _additional_headers(self) -> dict[str, str]:
        return _openrouter_headers(self.config)

    def _cost_from_usage(self, raw_usage: dict) -> float | None:
        return extract_openrouter_cost(raw_usage)
