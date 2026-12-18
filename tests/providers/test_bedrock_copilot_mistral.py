"""Tests for AWS Bedrock Converse, GitHub Copilot, and Mistral providers."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import struct
import httpx
import pytest

from flowing.context import Context, PromptSegment
from flowing.message import (
    ImageBlock,
    Message,
    MessageKind,
    TextBlock,
    ThinkingBlock,
    ToolCallBlock,
)
from flowing.model import ModelConfig
from flowing.providers._oauth import ResolvedAuth
from flowing.providers.bedrock_converse import (
    BedrockConverseProvider,
    decode_eventstream_frames,
    sign_aws_sigv4,
)
from flowing.providers.github_copilot import (
    GitHubCopilotAnthropicProvider,
    GitHubCopilotProvider,
    GitHubCopilotResponsesProvider,
)
from flowing.providers.mistral import MistralProvider
from flowing.providers.provider import ProviderConfig


def _encode_eventstream_frame(headers: dict[str, str], payload: bytes) -> bytes:
    hdr_bytes = bytearray()
    for k, v in headers.items():
        kb = k.encode("utf-8")
        vb = v.encode("utf-8")
        hdr_bytes.append(len(kb))
        hdr_bytes.extend(kb)
        hdr_bytes.append(7)  # string header type
        hdr_bytes.extend(struct.pack(">H", len(vb)))
        hdr_bytes.extend(vb)
    total_len = 12 + len(hdr_bytes) + len(payload) + 4
    prelude = struct.pack(">III", total_len, len(hdr_bytes), 0)
    return prelude + bytes(hdr_bytes) + payload + struct.pack(">I", 0)


def test_aws_sigv4_signing_and_bedrock_request_mapping():
    signed = sign_aws_sigv4(
        method="POST",
        url="https://bedrock-runtime.us-east-1.amazonaws.com/model/anthropic.claude-sonnet-4-6/converse",
        headers={"Content-Type": "application/json"},
        body_bytes=b'{"messages":[]}',
        access_key_id="AKIAIOSFODNN7EXAMPLE",
        secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        region="us-east-1",
        service="bedrock",
        session_token="session-tok",
        now=datetime(2026, 12, 15, 0, 0, 0, tzinfo=timezone.utc),
    )
    assert signed["x-amz-date"] == "20261215T000000Z"
    assert signed["x-amz-security-token"] == "session-tok"
    assert signed["Authorization"].startswith(
        "AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/20261215/us-east-1/bedrock/aws4_request"
    )
    assert "x-amz-content-sha256" in signed

    p = BedrockConverseProvider(ProviderConfig({"aws_region": "us-west-2", "api_key": "br-bearer"}))
    ctx = Context(
        system_prompt=[PromptSegment(content="System", cache="static", name="sys")],
        tools=[],
        messages=[
            Message(kind=MessageKind.USER, content=[
                TextBlock(text="look"),
                ImageBlock(name="a.png", data="AAAA", mime_type="image/png"),
            ]),
            Message(kind=MessageKind.PROVIDER, content=[
                ThinkingBlock(thinking="thought", signature="sig1"),
                ThinkingBlock(thinking="", signature="redacted", redacted=True),
                ToolCallBlock(id="tu_1", name="search", args={"q": "x"}),
            ]),
            Message(kind=MessageKind.TOOL, tool_call_id="tu_1", tool_status="ok", content=[TextBlock(text="res")]),
        ],
    )
    body = p._build_request(ctx, ModelConfig(model="anthropic.claude-sonnet-4-6", provider="bedrock-converse", thinking_budget=2048))
    assert body["system"] == [{"text": "System"}, {"cachePoint": {"type": "default"}}]
    assert body["additionalModelRequestFields"] == {"thinking": {"type": "enabled", "budget_tokens": 2048}}
    assert body["messages"][0]["content"][1] == {"image": {"format": "png", "source": {"bytes": "AAAA"}}}
    assert body["messages"][1]["content"][0] == {"reasoningContent": {"reasoningText": {"text": "thought", "signature": "sig1"}}}
    assert body["messages"][1]["content"][1] == {"reasoningContent": {"redactedContent": "redacted"}}
    assert body["messages"][2]["content"][0]["toolResult"]["toolUseId"] == "tu_1"


@pytest.mark.asyncio
async def test_bedrock_converse_stream_eventstream_decoding(monkeypatch):
    frames = b"".join([
        _encode_eventstream_frame(
            {":event-type": "contentBlockDelta", ":message-type": "event"},
            json.dumps({"contentBlockIndex": 0, "delta": {"reasoningContent": {"text": "Thinking"}}}).encode(),
        ),
        _encode_eventstream_frame(
            {":event-type": "contentBlockDelta", ":message-type": "event"},
            json.dumps({"contentBlockIndex": 0, "delta": {"reasoningContent": {"signature": "sig_b"}}}).encode(),
        ),
        _encode_eventstream_frame(
            {":event-type": "contentBlockStop", ":message-type": "event"},
            json.dumps({"contentBlockIndex": 0}).encode(),
        ),
        _encode_eventstream_frame(
            {":event-type": "contentBlockDelta", ":message-type": "event"},
            json.dumps({"contentBlockIndex": 1, "delta": {"text": "Hello"}}).encode(),
        ),
        _encode_eventstream_frame(
            {":event-type": "contentBlockStart", ":message-type": "event"},
            json.dumps({"contentBlockIndex": 2, "start": {"toolUse": {"toolUseId": "t1", "name": "read"}}}).encode(),
        ),
        _encode_eventstream_frame(
            {":event-type": "contentBlockDelta", ":message-type": "event"},
            json.dumps({"contentBlockIndex": 2, "delta": {"toolUse": {"input": '{"path":"a.py"}'}}}).encode(),
        ),
        _encode_eventstream_frame(
            {":event-type": "contentBlockStop", ":message-type": "event"},
            json.dumps({"contentBlockIndex": 2}).encode(),
        ),
        _encode_eventstream_frame(
            {":event-type": "messageStop", ":message-type": "event"},
            json.dumps({"stopReason": "tool_use"}).encode(),
        ),
        _encode_eventstream_frame(
            {":event-type": "metadata", ":message-type": "event"},
            json.dumps({"usage": {"inputTokens": 50, "outputTokens": 20, "cacheReadInputTokens": 10, "cacheWriteInputTokens": 5}}).encode(),
        ),
    ])

    class _FakeResp:
        status_code = 200
        headers = {}
        async def aread(self): return b""
        async def aiter_bytes(self):
            # Yield in small arbitrary slices to verify incremental framing
            for i in range(0, len(frames), 17):
                yield frames[i : i + 17]

    class _FakeCtx:
        async def __aenter__(self): return _FakeResp()
        async def __aexit__(self, *a): return False

    class _FakeClient:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        def stream(self, *a, **kw): return _FakeCtx()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    p = BedrockConverseProvider(ProviderConfig({"aws_region": "us-east-1", "api_key": "br-tok"}))
    deltas = [d async for d in p.generate_stream(Context([], [], []), ModelConfig(model="anthropic.claude-sonnet-4-6", provider="bedrock-converse"))]

    stop_think = [d for d in deltas if d.kind == "thinking" and d.block is not None]
    assert stop_think[0].block.signature == "sig_b"
    assert "".join(d.text for d in deltas if d.kind == "text") == "Hello"
    tools = [d for d in deltas if d.kind == "tool_use" and d.block is not None]
    assert tools[0].block.args == {"path": "a.py"}
    usage = deltas[-1].usage
    assert usage.fresh_input == 50
    assert usage.cache_read == 10
    assert usage.cache_write == 5
    assert usage.input == 65
    assert usage.output == 20
    assert deltas[-1].provider_data["stop_reason"] == "tool_use"


@pytest.mark.asyncio
async def test_github_copilot_dynamic_headers_and_proxy_ep():
    token = "tid=1;proxy-ep=proxy.business.githubcopilot.com;exp=9999999999"
    p = GitHubCopilotProvider(ProviderConfig({"api_key": token}))
    auth = await p.resolve_auth()
    assert auth.base_url == "https://api.business.githubcopilot.com"

    ctx_agent_vision = Context([], [], [
        Message(kind=MessageKind.USER, content=[ImageBlock(name="x.png", data="AA", mime_type="image/png")]),
        Message(kind=MessageKind.PROVIDER, content=[TextBlock(text="ok")]),
    ])
    p._build_request(ctx_agent_vision, ModelConfig(model="gpt-5", provider="github-copilot"))
    hdrs = p._additional_headers()
    assert hdrs["X-Initiator"] == "agent"
    assert hdrs["Openai-Intent"] == "conversation-edits"
    assert hdrs["Copilot-Vision-Request"] == "true"
    assert hdrs["Copilot-Integration-Id"] == "vscode-chat"

    # Anthropic Copilot uses Bearer, not x-api-key
    pa = GitHubCopilotAnthropicProvider(ProviderConfig({"api_key": token}))
    pa._build_request(Context([], [], [Message(kind=MessageKind.USER, content=[TextBlock(text="hi")])]), ModelConfig(model="claude-sonnet-4.6", provider="github-copilot-anthropic"))
    ah = pa._build_headers(ResolvedAuth(api_key=token), stream=True)
    assert "x-api-key" not in ah
    assert ah["Authorization"] == f"Bearer {token}"
    assert ah["X-Initiator"] == "user"


def test_mistral_tool_call_id_normalization_and_bridging():
    p = MistralProvider(ProviderConfig({"api_key": "m-key"}))
    ctx = Context([], [], [
        Message(kind=MessageKind.PROVIDER, content=[
            ToolCallBlock(id="call_very_long_openai_id|rs_999", name="search", args={"q": "hi"}),
        ]),
        Message(kind=MessageKind.TOOL, tool_call_id="call_very_long_openai_id|rs_999", tool_status="ok", content=[TextBlock(text="res")]),
        Message(kind=MessageKind.USER, content=[TextBlock(text="next question")]),
    ])
    body = p._build_request(ctx, ModelConfig(model="mistral-large-latest", provider="mistral"))
    msgs = body["messages"]
    tc_id = msgs[0]["tool_calls"][0]["id"]
    assert len(tc_id) == 9 and tc_id.isalnum()
    assert msgs[1]["role"] == "tool"
    assert msgs[1]["tool_call_id"] == tc_id
    assert msgs[1]["name"] == "search"
    # Bridging assistant inserted between tool and user
    assert msgs[2]["role"] == "assistant"
    assert msgs[3]["role"] == "user"
