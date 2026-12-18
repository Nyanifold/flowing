"""OpenRouter & OpenAI Completions pi-ai equivalence unit tests."""

from __future__ import annotations

import json
import httpx
import pytest

from flowing.context import Context, PromptSegment
from flowing.errors import ContextLengthError, QuotaExhaustedError, ServerError
from flowing.message import Message, MessageKind, TextBlock, ThinkingBlock, ToolCallBlock
from flowing.model import ModelConfig
from flowing.providers.openrouter import (
    OpenRouterAnthropicProvider,
    OpenRouterProvider,
    extract_openrouter_cost,
)
from flowing.providers.provider import ProviderConfig


def _make_stream_client(lines: list[str], status_code: int = 200):
    class _FakeResp:
        def __init__(self):
            self.status_code = status_code
            self.headers = {}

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
            self.captured_headers = None
            self.captured_body = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, **kw):
            self.captured_headers = kw.get("headers")
            self.captured_body = kw.get("json")
            return _FakeCtx()

    client = _FakeClient()
    return client


def test_openrouter_headers_attribution_and_session():
    p = OpenRouterProvider(ProviderConfig({
        "api_key": "sk-or-1",
        "http_referer": "https://flowing.dev",
        "app_title": "Flowing",
        "app_categories": ["cli-agent", "coding"],
        "session_id": "sess-99",
    }))
    h = p._additional_headers()
    assert h["X-OpenRouter-Metadata"] == "enabled"
    assert h["HTTP-Referer"] == "https://flowing.dev"
    assert h["X-OpenRouter-Title"] == "Flowing"
    assert h["X-OpenRouter-Categories"] == "cli-agent,coding"
    assert h["x-session-id"] == "sess-99"


def test_openrouter_reasoning_and_provider_routing_and_anthropic_cache():
    p = OpenRouterProvider(ProviderConfig({"api_key": "sk-or-1"}))
    ctx = Context(
        system_prompt=[PromptSegment(content="You are helpful.", cache="static", name="system")],
        tools=[],
        messages=[Message(kind=MessageKind.USER, content=[TextBlock(text="Hi")])],
    )
    model = ModelConfig(
        model="anthropic/claude-sonnet-4.6",
        provider="openrouter",
        extra={
            "reasoning.effort": "high",
            "reasoning.max_tokens": 4096,
            "reasoning.exclude": False,
            "reasoning.enabled": True,
            "provider_routing": {"order": ["Anthropic"], "allow_fallbacks": False},
            "cache_retention": "long",
        },
    )
    body = p._build_request(ctx, model)
    assert body["reasoning"] == {
        "effort": "high",
        "max_tokens": 4096,
        "exclude": False,
        "enabled": True,
    }
    assert body["provider"] == {"order": ["Anthropic"], "allow_fallbacks": False}
    # Anthropic cache_control injected with 1h TTL on system and last user message
    assert body["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert body["messages"][1]["content"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}


def test_openrouter_cost_and_byok():
    assert extract_openrouter_cost({"cost": 0.012}) == pytest.approx(0.012)
    assert extract_openrouter_cost({
        "cost": 0.001,
        "is_byok": True,
        "cost_details": {"upstream_inference_cost": 0.025},
    }) == pytest.approx(0.026)
    assert extract_openrouter_cost({
        "cost": 0.001,
        "is_byok": True,
        "cost_details": {
            "upstream_inference_cost": None,
            "upstream_inference_prompt_cost": 0.01,
            "upstream_inference_completions_cost": 0.02,
        },
    }) == pytest.approx(0.031)


def test_openrouter_usage_cache_write_deducted_from_fresh_input():
    p = OpenRouterProvider(ProviderConfig({"api_key": "sk-or-1"}))
    u = p._usage_from_raw({
        "prompt_tokens": 1000,
        "completion_tokens": 200,
        "total_tokens": 1200,
        "prompt_tokens_details": {"cached_tokens": 300, "cache_write_tokens": 200},
        "completion_tokens_details": {"reasoning_tokens": 50},
        "cost": 0.005,
    })
    assert u is not None
    assert u.input == 1000
    assert u.cache_read == 300
    assert u.cache_write == 200
    assert u.fresh_input == 500
    assert u.reasoning == 50
    assert u.cost == pytest.approx(0.005)


def test_reasoning_text_and_multiple_encrypted_stateless_replay():
    p = OpenRouterProvider(ProviderConfig({"api_key": "sk-or-1"}))
    details = [
        {"type": "reasoning.text", "text": "Step 1. ", "signature": "sig-a", "format": "anthropic-claude-v1", "index": 0},
        {"type": "reasoning.text", "text": "Step 2.", "format": "anthropic-claude-v1", "index": 0},
        {"type": "reasoning.encrypted", "data": "enc-1", "index": 1},
        {"type": "reasoning.encrypted", "data": "enc-2", "index": 2},
    ]
    resp = {"choices": [{"message": {"role": "assistant", "reasoning_details": details, "content": "Done"}, "finish_reason": "stop"}]}
    out = p._map_response(resp)
    tb = out.message.content[0]
    assert isinstance(tb, ThinkingBlock)
    assert tb.thinking == "Step 1. Step 2."
    assert "reasoning.text" not in tb.thinking
    sig_items = json.loads(tb.signature)
    assert isinstance(sig_items, list)
    assert len(sig_items) == 3  # merged reasoning.text + 2 encrypted items
    assert sig_items[0]["text"] == "Step 1. Step 2."
    assert sig_items[0]["signature"] == "sig-a"

    # Fresh provider instance (simulating process restart: _reasoning_dialect is None!)
    fresh = OpenRouterProvider(ProviderConfig({"api_key": "sk-or-1"}))
    assert fresh._reasoning_dialect is None
    mapped = fresh._map_message(out.message)[0]
    assert mapped["reasoning_details"] == sig_items


def test_tool_call_gemini_thought_signature_roundtrip():
    p = OpenRouterProvider(ProviderConfig({"api_key": "sk-or-1"}))
    resp = {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "search", "arguments": '{"q":"hi"}'},
                    "extra_content": {"google": {"thought_signature": "gem-sig-123"}},
                }],
            },
            "finish_reason": "tool_calls",
        }]
    }
    mapped = p._map_response(resp)
    tc = mapped.message.content[0]
    assert isinstance(tc, ToolCallBlock)
    assert tc.thought_signature == "gem-sig-123"
    out_msg = p._map_message(mapped.message)[0]
    assert out_msg["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "gem-sig-123"


@pytest.mark.asyncio
async def test_openrouter_stream_midstream_error_code_and_empty_stop(monkeypatch):
    # 1. Mid-stream error with error.code = 502 -> retryable ServerError (not 400 InvalidRequestError)
    lines_err = [
        'data: {"error": {"code": 502, "message": "Provider returned error", "metadata": {"raw": "upstream timeout"}}}\n',
    ]
    client = _make_stream_client(lines_err)
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: client)
    p = OpenRouterProvider(ProviderConfig({"api_key": "sk-or-1"}))
    with pytest.raises(ServerError, match="upstream timeout"):
        async for _ in p.generate_stream(Context([], [], []), ModelConfig(model="auto", provider="openrouter")):
            pass

    # 2. Silent empty stop with non-clean native_finish_reason -> retryable ServerError
    lines_empty = [
        'data: {"model": "google/gemini-2.5-pro", "choices": [{"index": 0, "delta": {"reasoning": "hmm"}, "finish_reason": null}]}\n',
        'data: {"model": "google/gemini-2.5-pro", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop", "native_finish_reason": "MALFORMED_RESPONSE"}]}\n',
        "data: [DONE]\n",
    ]
    client2 = _make_stream_client(lines_empty)
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: client2)
    with pytest.raises(ServerError, match="MALFORMED_RESPONSE"):
        async for _ in p.generate_stream(Context([], [], []), ModelConfig(model="auto", provider="openrouter")):
            pass


@pytest.mark.asyncio
async def test_openrouter_stream_routed_model_in_delta(monkeypatch):
    lines = [
        'data: {"model": "anthropic/claude-sonnet-4.6", "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": null}]}\n',
        'data: {"model": "anthropic/claude-sonnet-4.6", "choices": [{"index": 0, "delta": {}, "finish_reason": "stop", "native_finish_reason": "end_turn"}]}\n',
        "data: [DONE]\n",
    ]
    client = _make_stream_client(lines)
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: client)
    p = OpenRouterProvider(ProviderConfig({"api_key": "sk-or-1"}))
    deltas = [d async for d in p.generate_stream(Context([], [], []), ModelConfig(model="auto", provider="openrouter"))]
    assert deltas[-1].model == "anthropic/claude-sonnet-4.6"
    assert deltas[-1].provider_data["raw_stop_reason"] == "stop.end_turn"


def test_openrouter_402_and_overflow_classification():
    from flowing.providers.openai_completions import _HttpResponseError

    p = OpenRouterProvider(ProviderConfig({"api_key": "sk-or-1"}))
    err_402 = p._classify_error(_HttpResponseError(402, {"error": {"message": "Insufficient credits"}}, {}))
    assert isinstance(err_402, QuotaExhaustedError)

    err_ctx = p._classify_error(_HttpResponseError(
        400, {"error": {"message": "This endpoint's maximum context length is 200000 tokens"}}, {}
    ))
    assert isinstance(err_ctx, ContextLengthError)


def test_openrouter_anthropic_provider_registered():
    p = OpenRouterAnthropicProvider(ProviderConfig({"api_key": "sk-or-1", "app_title": "Flowing"}))
    assert p.default_base_url == "https://openrouter.ai/api"
    assert p._additional_headers()["X-OpenRouter-Title"] == "Flowing"
    assert p._additional_headers()["HTTP-Referer"] == "https://github.com/Nyanifold/flowing"
    assert p._cost_from_usage({"cost": 0.03}) == pytest.approx(0.03)


def test_openrouter_default_attribution_headers_and_opt_out():
    p_default = OpenRouterProvider(ProviderConfig({"api_key": "sk-or-1"}))
    h = p_default._additional_headers()
    assert h["HTTP-Referer"] == "https://github.com/Nyanifold/flowing"
    assert h["X-OpenRouter-Title"] == "Flowing"

    p_opt_out = OpenRouterProvider(
        ProviderConfig({"api_key": "sk-or-1", "http_referer": "", "app_title": ""})
    )
    h2 = p_opt_out._additional_headers()
    assert "HTTP-Referer" not in h2
    assert "X-OpenRouter-Title" not in h2
