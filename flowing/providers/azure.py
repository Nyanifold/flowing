"""``flowing.providers.azure`` —— Azure OpenAI 内置 adapter（Responses + Completions）。

实现参考：pi-ai（commit ``356d346e4``）``packages/ai/src/api/azure-openai-responses.ts`` 与
``azure-openai-config.ts``：
- 支持通过 ``base_url`` 或 ``resource_name``（生成
  ``https://<resource>.openai.azure.com/openai/v1``）定位端点；
- 使用 ``api-key`` 请求头认证（不发送 ``Authorization: Bearer``）；
- 支持可选 ``api_version`` 查询参数与 ``deployment_name_map`` 模型→部署名映射。

.. rubric:: 隐式上下文清洗

- **端点与部署名改写**：裸 Azure 域名（``*.openai.azure.com`` / ``*.cognitiveservices.azure.com`` /
  ``*.ai.azure.com``）及 ``/openai`` 路径自动规范化为 ``/openai/v1``；命中
  ``deployment_name_map`` 时将请求体 ``model`` 隐式改写为对应 Azure 部署名。
"""

from __future__ import annotations

from typing import Any, ClassVar
from urllib.parse import urlencode

from flowing.context import Context
from flowing.model import ModelConfig
from flowing.providers.openai_completions import OpenAICompletionsProvider
from flowing.providers.openai_responses import OpenAIResponsesProvider
from flowing.providers.provider import ProviderConfigField, register_provider


def _normalize_azure_base_url(url: str) -> str:
    clean = url.strip().rstrip("/")
    for suffix in ("/openai/v1/responses", "/openai/v1/chat/completions"):
        if clean.endswith(suffix):
            return clean[: -len(suffix)] + "/openai/v1"
    if clean.endswith("/openai"):
        return clean + "/v1"
    if clean.endswith(".openai.azure.com") or clean.endswith(".cognitiveservices.azure.com") or clean.endswith(".ai.azure.com"):
        return clean + "/openai/v1"
    return clean


def _resolve_azure_base_url(config: Any) -> str | None:
    base_url = config.get("base_url")
    if isinstance(base_url, str) and base_url.strip():
        return _normalize_azure_base_url(base_url)
    resource = config.get("resource_name")
    if isinstance(resource, str) and resource.strip():
        return f"https://{resource.strip()}.openai.azure.com/openai/v1"
    return None


def _resolve_azure_deployment(config: Any, model_id: str) -> str:
    dep_map = config.get("deployment_name_map")
    if isinstance(dep_map, dict) and model_id in dep_map:
        return str(dep_map[model_id])
    if isinstance(dep_map, str) and dep_map.strip():
        for pair in dep_map.split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                if k.strip() == model_id and v.strip():
                    return v.strip()
    return model_id


@register_provider
class AzureOpenAIProvider(OpenAIResponsesProvider):
    """Azure OpenAI Responses 内置 adapter（``name="azure-openai"``）。"""

    name: ClassVar[str] = "azure-openai"
    default_base_url: ClassVar[str | None] = None
    config_fields: ClassVar[tuple[ProviderConfigField, ...]] = (
        ProviderConfigField(name="base_url", prompt="Custom Azure endpoint (optional if resource_name is set)", default="", persist_default=False),
        ProviderConfigField(name="resource_name", prompt="Azure OpenAI resource name", default="", persist_default=False),
        ProviderConfigField(name="api_version", prompt="Azure API version (optional)", default="", persist_default=False),
        ProviderConfigField(name="deployment_name_map", prompt="Deployment map (model=deployment,...)", default="", persist_default=False),
    )

    def _endpoint_path(self, model: ModelConfig) -> str:
        api_version = self.config.get("api_version")
        if isinstance(api_version, str) and api_version.strip():
            return f"/responses?{urlencode({'api-version': api_version.strip()})}"
        return "/responses"

    def _build_headers(self, auth: Any, *, stream: bool = False) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if stream:
            headers["Accept"] = "text/event-stream"
        if auth.api_key:
            headers["api-key"] = auth.api_key
        headers.update(auth.headers)
        headers.update(self._additional_headers())
        return headers

    async def resolve_auth(self, *, force_refresh: bool = False) -> Any:
        auth = await super().resolve_auth(force_refresh=force_refresh)
        if not auth.base_url:
            resolved = _resolve_azure_base_url(self.config)
            if resolved:
                auth.base_url = resolved
        return auth

    def _build_request(self, context: Context, model: ModelConfig) -> dict:
        body = super()._build_request(context, model)
        body["model"] = _resolve_azure_deployment(self.config, str(model.model or ""))
        return body


@register_provider
class AzureOpenAICompletionsProvider(OpenAICompletionsProvider):
    """Azure OpenAI Chat Completions 内置 adapter（``name="azure-openai-completions"``）。"""

    name: ClassVar[str] = "azure-openai-completions"
    default_base_url: ClassVar[str | None] = None
    config_fields: ClassVar[tuple[ProviderConfigField, ...]] = (
        ProviderConfigField(name="base_url", prompt="Custom Azure endpoint (optional if resource_name is set)", default="", persist_default=False),
        ProviderConfigField(name="resource_name", prompt="Azure OpenAI resource name", default="", persist_default=False),
        ProviderConfigField(name="api_version", prompt="Azure API version (optional)", default="", persist_default=False),
        ProviderConfigField(name="deployment_name_map", prompt="Deployment map (model=deployment,...)", default="", persist_default=False),
    )

    def _endpoint_path(self, model: ModelConfig) -> str:
        api_version = self.config.get("api_version")
        if isinstance(api_version, str) and api_version.strip():
            return f"/chat/completions?{urlencode({'api-version': api_version.strip()})}"
        return "/chat/completions"

    async def resolve_auth(self, *, force_refresh: bool = False) -> Any:
        auth = await super().resolve_auth(force_refresh=force_refresh)
        if not auth.base_url:
            resolved = _resolve_azure_base_url(self.config)
            if resolved:
                auth.base_url = resolved
        if auth.api_key:
            auth.headers["api-key"] = auth.api_key
            auth.api_key = None  # 阻止基类写 Authorization: Bearer
        return auth

    def _build_request(self, context: Context, model: ModelConfig) -> dict:
        body = super()._build_request(context, model)
        body["model"] = _resolve_azure_deployment(self.config, str(model.model or ""))
        return body
