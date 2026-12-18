"""Tests for Google Gemini & Google Vertex AI providers."""

from __future__ import annotations

import json
import httpx
import pytest

from flowing.context import Context, PromptSegment
from flowing.errors import ContentPolicyError
from flowing.message import (
    ImageBlock,
    Message,
    MessageKind,
    TextBlock,
    ThinkingBlock,
    ToolCallBlock,
)
from flowing.model import ModelConfig
from flowing.providers.google_genai import (
    GoogleProvider,
    GoogleVertexProvider,
    uses_google_thinking_level,
)
from flowing.providers.provider import ProviderConfig


class _ToolDef:
    def __init__(self, name: str):
        self.name = name
        self.description = "tool desc"
        self.params_schema = {"q": {"type": "string"}}


def test_google_thinking_level_vs_budget_and_request_mapping():
    assert uses_google_thinking_level("gemini-3.1-pro-preview")
    assert uses_google_thinking_level("gemini-4-argon")
    assert uses_google_thinking_level("gemma-4-27b")
    assert not uses_google_thinking_level("gemini-2.5-pro")

    p = GoogleProvider(ProviderConfig({"api_key": "goog-key"}))
    ctx = Context(
        system_prompt=[PromptSegment(content="Be concise.", cache="static", name="sys")],
        tools=[_ToolDef("search")],
        messages=[
            Message(kind=MessageKind.USER, content=[
                TextBlock(text="Find this"),
                ImageBlock(name="img.png", data="AAAA", mime_type="image/png"),
            ]),
            Message(kind=MessageKind.PROVIDER, content=[
                ThinkingBlock(thinking="Plan", signature="c2lnMQ=="),
                ToolCallBlock(id="fc_1", name="search", args={"q": "cat"}, thought_signature="dHNpZw=="),
            ]),
            Message(kind=MessageKind.TOOL, tool_call_id="fc_1", tool_status="ok", content=[TextBlock(text="found")]),
        ],
    )
    body3 = p._build_request(
        ctx,
        ModelConfig(model="gemini-3-flash-preview", provider="google", max_output_tokens=4096, extra={"reasoning_effort": "high"}),
    )
    assert body3["systemInstruction"] == {"parts": [{"text": "Be concise."}]}
    assert body3["generationConfig"]["maxOutputTokens"] == 4096
    assert body3["generationConfig"]["thinkingConfig"] == {"includeThoughts": True, "thinkingLevel": "HIGH"}
    assert body3["contents"][0]["parts"][1] == {"inlineData": {"mimeType": "image/png", "data": "AAAA"}}
    assert body3["contents"][1]["parts"][0] == {"text": "Plan", "thought": True, "thoughtSignature": "c2lnMQ=="}
    assert body3["contents"][1]["parts"][1] == {
        "functionCall": {"name": "search", "args": {"q": "cat"}, "id": "fc_1"},
        "thoughtSignature": "dHNpZw==",
    }
    assert body3["contents"][2]["parts"][0] == {
        "functionResponse": {"name": "search", "id": "fc_1", "response": {"output": "found"}}
    }

    body25 = p._build_request(
        ctx,
        ModelConfig(model="gemini-2.5-pro", provider="google", thinking_budget=8192),
    )
    assert body25["generationConfig"]["thinkingConfig"] == {"includeThoughts": True, "thinkingBudget": 8192}


@pytest.mark.asyncio
async def test_google_stream_thoughts_tools_and_usage(monkeypatch):
    lines = [
        'data: {"responseId":"resp_1","modelVersion":"gemini-3-pro-001","candidates":[{"content":{"parts":[{"text":"Thinking...","thought":true,"thoughtSignature":"c2ln"}]}}]}\n',
        'data: {"candidates":[{"content":{"parts":[{"text":"Hello!"}]}}]}\n',
        'data: {"candidates":[{"content":{"parts":[{"functionCall":{"id":"fc_9","name":"search","args":{"q":"hi"}},"thoughtSignature":"dHNpZw=="}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":100,"cachedContentTokenCount":30,"candidatesTokenCount":20,"thoughtsTokenCount":15}}\n',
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
    p = GoogleProvider(ProviderConfig({"api_key": "goog-key"}))
    deltas = [d async for d in p.generate_stream(Context([], [], []), ModelConfig(model="gemini-3-pro", provider="google"))]
    think = [d for d in deltas if d.kind == "thinking"]
    assert think[0].text == "Thinking..."
    assert think[0].signature == "c2ln"
    tool_deltas = [d for d in deltas if d.kind == "tool_use" and d.block is not None]
    assert len(tool_deltas) == 1
    assert tool_deltas[0].block.thought_signature == "dHNpZw=="
    final_usage = deltas[-1].usage
    assert final_usage is not None
    assert final_usage.input == 100
    assert final_usage.cache_read == 30
    assert final_usage.fresh_input == 70
    assert final_usage.reasoning == 15
    assert final_usage.output == 35
    assert final_usage.total_tokens == 135
    assert deltas[-1].model == "gemini-3-pro-001"


def test_google_prompt_block_raises_content_policy():
    p = GoogleProvider(ProviderConfig({"api_key": "goog-key"}))
    with pytest.raises(ContentPolicyError, match="SAFETY"):
        p._map_response({"promptFeedback": {"blockReason": "SAFETY"}})


@pytest.mark.asyncio
async def test_google_vertex_endpoint_and_bearer():
    p = GoogleVertexProvider(ProviderConfig({
        "project": "my-proj",
        "location": "us-central1",
        "auth_token": "ya29.bearer",
    }))
    auth = await p.resolve_auth()
    assert auth.base_url == "https://us-central1-aiplatform.googleapis.com/v1/projects/my-proj/locations/us-central1/publishers/google"
    assert auth.headers["Authorization"] == "Bearer ya29.bearer"
    assert auth.api_key is None

    p_global = GoogleVertexProvider(ProviderConfig({"project": "my-proj", "location": "global", "api_key": "vk"}))
    auth_g = await p_global.resolve_auth()
    assert auth_g.base_url == "https://aiplatform.googleapis.com/v1/projects/my-proj/locations/global/publishers/google"
