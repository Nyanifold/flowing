"""Tests for OpenAI official, OpenAI Responses, Codex, and Azure OpenAI providers."""

from __future__ import annotations

import base64
import json
import httpx
import pytest

from flowing.context import Context, PromptSegment
from flowing.message import Message, MessageKind, TextBlock, ToolCallBlock
from flowing.model import ModelConfig
from flowing.providers._oauth import ResolvedAuth
from flowing.providers.azure import AzureOpenAICompletionsProvider, AzureOpenAIProvider
from flowing.providers.openai import (
    OpenAICodexProvider,
    OpenAIProvider,
    OpenAIResponsesOfficialProvider,
)
from flowing.providers.provider import ProviderConfig


def _make_jwt(account_id: str) -> str:
    h = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
    p = base64.urlsafe_b64encode(
        json.dumps({"https://api.openai.com/auth": {"chatgpt_account_id": account_id}}).encode()
    ).rstrip(b"=").decode()
    return f"{h}.{p}.sig"


def test_openai_official_and_chatgpt_signin_field_stripping():
    p_comp = OpenAIProvider(ProviderConfig({"api_key": "sk-proj-1"}))
    assert p_comp.default_base_url == "https://api.openai.com/v1"

    # API key mode keeps max_output_tokens
    p_resp_key = OpenAIResponsesOfficialProvider(ProviderConfig({"api_key": "sk-proj-1"}))
    ctx = Context([], [], [Message(kind=MessageKind.USER, content=[TextBlock(text="hi")])])
    model = ModelConfig(
        model="gpt-5",
        provider="openai-responses",
        max_output_tokens=2048,
        extra={"reasoning.effort": "high"},
    )
    body_key = p_resp_key._build_request(ctx, model)
    assert body_key["max_output_tokens"] == 2048
    assert body_key["reasoning"] == {"effort": "high", "summary": "auto"}

    # ChatGPT OAuth token (non sk-) strips unsupported fields
    p_resp_oauth = OpenAIResponsesOfficialProvider(ProviderConfig({"api_key": "eyJ_chatgpt_jwt"}))
    body_oauth = p_resp_oauth._build_request(ctx, model)
    assert "max_output_tokens" not in body_oauth
    assert "temperature" not in body_oauth


def test_openai_codex_headers_instructions_and_path():
    token = _make_jwt("acct_codex_9")
    p = OpenAICodexProvider(ProviderConfig({
        "api_key": token,
        "originator": "flowing",
        "session_id": "sess-codex",
    }))
    assert p.default_base_url == "https://chatgpt.com/backend-api"
    assert p._endpoint_path(ModelConfig(model="gpt-5-codex", provider="openai-codex")) == "/codex/responses"

    headers = p._build_headers(ResolvedAuth(api_key=token), stream=True)
    assert headers["chatgpt-account-id"] == "acct_codex_9"
    assert headers["OpenAI-Beta"] == "responses=experimental"
    assert headers["originator"] == "flowing"
    assert headers["session-id"] == "sess-codex"

    ctx = Context(
        system_prompt=[PromptSegment(content="System rule", cache="static", name="sys")],
        tools=[],
        messages=[Message(kind=MessageKind.USER, content=[TextBlock(text="code it")])],
    )
    body = p._build_request(
        ctx,
        ModelConfig(model="gpt-5-codex", provider="openai-codex", max_output_tokens=4096),
    )
    assert body["instructions"] == "System rule"
    assert all(item.get("role") != "system" for item in body["input"])
    assert "max_output_tokens" not in body


@pytest.mark.asyncio
async def test_azure_openai_responses_and_completions():
    p_resp = AzureOpenAIProvider(ProviderConfig({
        "api_key": "az-key",
        "resource_name": "my-res",
        "api_version": "2025-04-01-preview",
        "deployment_name_map": "gpt-5=dep-gpt5",
    }))
    auth = await p_resp.resolve_auth()
    assert auth.base_url == "https://my-res.openai.azure.com/openai/v1"
    headers = p_resp._build_headers(auth, stream=False)
    assert headers["api-key"] == "az-key"
    assert "Authorization" not in headers
    assert p_resp._endpoint_path(ModelConfig(model="gpt-5", provider="azure-openai")) == (
        "/responses?api-version=2025-04-01-preview"
    )
    body = p_resp._build_request(Context([], [], []), ModelConfig(model="gpt-5", provider="azure-openai"))
    assert body["model"] == "dep-gpt5"

    p_comp = AzureOpenAICompletionsProvider(ProviderConfig({
        "api_key": "az-key",
        "resource_name": "my-res",
        "deployment_name_map": {"gpt-4o": "dep-4o"},
    }))
    auth_c = await p_comp.resolve_auth()
    assert auth_c.base_url == "https://my-res.openai.azure.com/openai/v1"
    assert auth_c.headers["api-key"] == "az-key"
    assert auth_c.api_key is None
    body_c = p_comp._build_request(Context([], [], []), ModelConfig(model="gpt-4o", provider="azure-openai-completions"))
    assert body_c["model"] == "dep-4o"


@pytest.mark.asyncio
async def test_openai_responses_interleaved_output_indices(monkeypatch):
    lines = [
        'data: {"type":"response.created","response":{"model":"gpt-5-2026"}}\n',
        'data: {"type":"response.output_item.added","output_index":0,"item":{"type":"message"}}\n',
        'data: {"type":"response.output_item.added","output_index":1,"item":{"type":"function_call","call_id":"c1","name":"read","arguments":""}}\n',
        'data: {"type":"response.output_text.delta","output_index":0,"delta":"Hello "}\n',
        'data: {"type":"response.function_call_arguments.delta","output_index":1,"delta":"{\\"path\\":\\"a.py\\"}"}\n',
        'data: {"type":"response.output_text.delta","output_index":0,"delta":"world"}\n',
        'data: {"type":"response.output_item.done","output_index":1,"item":{"type":"function_call","call_id":"c1","name":"read"}}\n',
        'data: {"type":"response.output_item.done","output_index":0,"item":{"type":"message"}}\n',
        'data: {"type":"response.completed","response":{"model":"gpt-5-2026","status":"completed","usage":{"input_tokens":10,"output_tokens":5,"total_tokens":15}}}\n',
    ]

    class _FakeResp:
        status_code = 200
        headers = {}
        async def aread(self): return b"{}"
        def aiter_lines(self):
            async def _g():
                for line in lines:
                    yield line
            return _g()

    class _FakeCtx:
        async def __aenter__(self): return _FakeResp()
        async def __aexit__(self, *a): return False

    class _FakeClient:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def stream(self, *a, **kw): return _FakeCtx()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    p = OpenAIResponsesOfficialProvider(ProviderConfig({"api_key": "sk-1"}))
    deltas = [d async for d in p.generate_stream(Context([], [], []), ModelConfig(model="gpt-5", provider="openai-responses"))]
    text = "".join(d.text for d in deltas if d.kind == "text")
    assert text == "Hello world"
    tool_deltas = [d for d in deltas if d.kind == "tool_use" and d.block is not None]
    assert len(tool_deltas) == 1
    assert isinstance(tool_deltas[0].block, ToolCallBlock)
    assert tool_deltas[0].block.args == {"path": "a.py"}
    assert deltas[-1].model == "gpt-5-2026"
