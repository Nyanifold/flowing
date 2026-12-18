"""Anthropic Messages & Claude Pro/Max OAuth pi-ai equivalence unit tests."""

from __future__ import annotations

import json
import httpx
import pytest

from flowing.context import Context, PromptSegment
from flowing.message import Message, MessageKind, TextBlock, ThinkingBlock, ToolCallBlock
from flowing.model import ModelConfig
from flowing.providers.anthropic import (
    AnthropicProvider,
    CLAUDE_CODE_SYSTEM_PROMPT,
    is_claude_oauth_token,
    to_claude_code_name,
)
from flowing.providers._oauth import ResolvedAuth
from flowing.providers.provider import ProviderConfig


class _ToolDef:
    def __init__(self, name: str, description: str = "desc"):
        self.name = name
        self.description = description
        self.params_schema = {"path": {"type": "string"}}


def _make_stream_client(lines: list[str]):
    class _FakeResp:
        status_code = 200
        headers = {}

        async def aread(self):
            return b"{}"

        def aiter_lines(self):
            async def _g():
                for line in lines:
                    yield line
            return _g()

    class _FakeCtx:
        async def __aenter__(self):
            return _FakeResp()

        async def __aexit__(self, *a):
            return False

    class _FakeClient:
        def __init__(self, *a, **k):
            self.headers = None
            self.body = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, **kw):
            self.headers = kw.get("headers")
            self.body = kw.get("json")
            return _FakeCtx()

    return _FakeClient()


@pytest.mark.asyncio
async def test_anthropic_stream_signature_delta_and_redacted_thinking(monkeypatch):
    lines = [
        'data: {"type":"message_start","message":{"id":"m1","model":"claude-sonnet-4-6","usage":{"input_tokens":10,"cache_read_input_tokens":5,"cache_creation_input_tokens":2}}}\n',
        'data: {"type":"content_block_start","index":0,"content_block":{"type":"thinking","thinking":""}}\n',
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"Step A"}}\n',
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"sig_part_1"}}\n',
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"signature_delta","signature":"_part_2"}}\n',
        'data: {"type":"content_block_stop","index":0}\n',
        'data: {"type":"content_block_start","index":1,"content_block":{"type":"redacted_thinking","data":"opaque_redacted_blob"}}\n',
        'data: {"type":"content_block_stop","index":1}\n',
        'data: {"type":"content_block_start","index":2,"content_block":{"type":"text","text":""}}\n',
        'data: {"type":"content_block_delta","index":2,"delta":{"type":"text_delta","text":"Answer"}}\n',
        'data: {"type":"content_block_stop","index":2}\n',
        'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":8}}\n',
        'data: {"type":"message_stop"}\n',
    ]
    client = _make_stream_client(lines)
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: client)
    p = AnthropicProvider(ProviderConfig({"api_key": "sk-ant-api-1"}))
    deltas = [d async for d in p.generate_stream(Context([], [], []), ModelConfig(model="claude-sonnet-4-6", provider="anthropic"))]

    # signature_delta is emitted on content_block_stop with full concatenated signature
    stop_think = [d for d in deltas if d.kind == "thinking" and d.content_index == 0 and d.block is not None]
    assert len(stop_think) == 1
    assert isinstance(stop_think[0].block, ThinkingBlock)
    assert stop_think[0].block.thinking == "Step A"
    assert stop_think[0].block.signature == "sig_part_1_part_2"

    # redacted_thinking emitted as ThinkingBlock(redacted=True)
    redacted_deltas = [d for d in deltas if d.content_index == 1 and d.block is not None]
    assert len(redacted_deltas) == 1
    assert redacted_deltas[0].block.redacted is True
    assert redacted_deltas[0].block.signature == "opaque_redacted_blob"

    # final delta has routed model
    assert deltas[-1].model == "claude-sonnet-4-6"


def test_anthropic_adaptive_thinking_and_1h_caching_and_redacted_replay():
    p = AnthropicProvider(ProviderConfig({"api_key": "sk-ant-api-1"}))
    ctx = Context(
        system_prompt=[PromptSegment(content="Sys", cache="static", name="system")],
        tools=[_ToolDef("read")],
        messages=[
            Message(
                kind=MessageKind.PROVIDER,
                content=[
                    ThinkingBlock(thinking="thought", signature="sig1"),
                    ThinkingBlock(thinking="", signature="redacted_data", redacted=True),
                    TextBlock(text="ok"),
                ],
            ),
            Message(kind=MessageKind.USER, content=[TextBlock(text="next")]),
        ],
    )
    model = ModelConfig(
        model="claude-opus-4-6",
        provider="anthropic",
        extra={"thinking_type": "adaptive", "reasoning_effort": "high", "cache_retention": "long"},
    )
    body = p._build_request(ctx, model)
    assert body["thinking"] == {"type": "adaptive"}
    assert body["output_config"] == {"effort": "high"}
    assert body["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert body["tools"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert body["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    # redacted_thinking replayed faithfully
    assert body["messages"][0]["content"][1] == {"type": "redacted_thinking", "data": "redacted_data"}


def test_anthropic_claude_pro_max_oauth_headers_system_and_tool_casing():
    token = "sk-ant-oat01-secret-token"
    assert is_claude_oauth_token(token)
    assert to_claude_code_name("read") == "Read"

    p = AnthropicProvider(ProviderConfig({"api_key": token}))
    headers = p._build_headers(ResolvedAuth(api_key=token), stream=True)
    assert "x-api-key" not in headers
    assert headers["Authorization"] == f"Bearer {token}"
    assert headers["user-agent"].startswith("claude-cli/")
    assert headers["x-app"] == "cli"
    assert headers["anthropic-dangerous-direct-browser-access"] == "true"
    assert "claude-code-20250219" in headers["anthropic-beta"]
    assert "oauth-2025-04-20" in headers["anthropic-beta"]

    ctx = Context(
        system_prompt=[PromptSegment(content="Custom prompt", cache="dynamic", name="sys")],
        tools=[_ToolDef("read"), _ToolDef("bash")],
        messages=[Message(kind=MessageKind.USER, content=[TextBlock(text="hi")])],
    )
    body = p._build_request(ctx, ModelConfig(model="claude-sonnet-4-6", provider="anthropic"))
    assert body["system"][0]["text"] == CLAUDE_CODE_SYSTEM_PROMPT
    assert [t["name"] for t in body["tools"]] == ["Read", "Bash"]

    # Inbound tool name restored to lowercase original
    resp = p._map_response({
        "model": "claude-sonnet-4-6",
        "stop_reason": "tool_use",
        "content": [{"type": "tool_use", "id": "tu_1", "name": "Read", "input": {"path": "a.py"}}],
    })
    tc = resp.message.content[0]
    assert isinstance(tc, ToolCallBlock)
    assert tc.name == "read"
