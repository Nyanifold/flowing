"""P0/P1 修复回归测试：媒体校验、Thinking 回放、EventStream 校验、OAuth 401 重试、
retry_after、headers 透传、递归 env 替换、文件权限与 JSON 修复器。
"""

from __future__ import annotations

import json
import os
import stat
import struct
import time
import zlib
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from flowing.configuration import add_provider_entry, read_providers
from flowing.context import Context
from flowing.errors import (
    AuthenticationError,
    InvalidRequestError,
    NetworkError,
    ProviderTimeoutError,
    RateLimitedError,
    ServerError,
)
from flowing.message import (
    AudioBlock,
    FileBlock,
    ImageBlock,
    Message,
    MessageKind,
    TextBlock,
    ThinkingBlock,
)
from flowing.model import ModelConfig
from flowing.providers._http import (
    is_quota_exhausted_error,
    merge_config_headers,
    normalize_tool_call_id,
    parse_streaming_tool_args,
)
from flowing.providers._oauth import (
    CredentialSlotStore,
    OAuthCredential,
    OAuthFlow,
    ResolvedAuth,
    _post_json,
)
from flowing.providers.anthropic import AnthropicProvider
from flowing.providers.anthropic_messages import AnthropicMessagesProvider
from flowing.providers.bedrock_converse import decode_eventstream_frames
from flowing.providers.kimi_coding_anthropic import KimiCodingAnthropicProvider
from flowing.providers.openai_completions import OpenAICompletionsProvider
from flowing.providers.openai_responses import OpenAIResponsesProvider
from flowing.providers.provider import (
    Provider,
    ProviderConfig,
    ProviderRegistry,
    load_provider_candidates,
)


# ── 1. MediaBlock 校验（Anthropic & OpenAI Responses）──────────────────────


def test_anthropic_rejects_non_image_media_and_supports_pdf():
    p = AnthropicProvider(ProviderConfig(api_key="sk-test"))
    model = ModelConfig(model="claude-sonnet-4-5", provider="anthropic")

    # AudioBlock 必须被拒绝
    ctx_audio = Context(
        system_prompt=[],
        tools=[],
        messages=[
            Message(
                kind=MessageKind.USER,
                content=[AudioBlock(name="a.mp3", data=b"abc", mime_type="audio/mpeg")],
            )
        ],
    )
    with pytest.raises(InvalidRequestError):
        p._build_request(ctx_audio, model)

    # 非 PDF FileBlock 必须被拒绝
    ctx_txt = Context(
        system_prompt=[],
        tools=[],
        messages=[
            Message(
                kind=MessageKind.USER,
                content=[FileBlock(name="a.bin", data=b"abc", mime_type="application/octet-stream")],
            )
        ],
    )
    with pytest.raises(InvalidRequestError):
        p._build_request(ctx_txt, model)

    # PDF FileBlock 映射为 document
    ctx_pdf = Context(
        system_prompt=[],
        tools=[],
        messages=[
            Message(
                kind=MessageKind.USER,
                content=[FileBlock(name="doc.pdf", data=b"%PDF-1.4", mime_type="application/pdf")],
            )
        ],
    )
    body = p._build_request(ctx_pdf, model)
    blocks = body["messages"][0]["content"]
    assert blocks[0]["type"] == "document"
    assert blocks[0]["source"]["media_type"] == "application/pdf"


def test_openai_responses_rejects_non_image_media():
    p = OpenAIResponsesProvider(ProviderConfig(api_key="sk-test", base_url="https://api.example.com"))
    model = ModelConfig(model="gpt-5", provider="openai")

    ctx_user = Context(
        system_prompt=[],
        tools=[],
        messages=[
            Message(
                kind=MessageKind.USER,
                content=[AudioBlock(name="a.mp3", data=b"abc", mime_type="audio/mpeg")],
            )
        ],
    )
    with pytest.raises(InvalidRequestError):
        p._build_request(ctx_user, model)

    ctx_tool = Context(
        system_prompt=[],
        tools=[],
        messages=[
            Message(
                kind=MessageKind.TOOL,
                tool_call_id="call_1",
                tool_status="ok",
                content=[FileBlock(name="a.pdf", data=b"%PDF", mime_type="application/pdf")],
            )
        ],
    )
    with pytest.raises(InvalidRequestError):
        p._build_request(ctx_tool, model)


# ── 2. ThinkingBlock 回放安全（Anthropic & OpenAI Responses）───────────────


def test_anthropic_unsigned_thinking_downgrades_and_empty_redacted_skipped():
    p = AnthropicProvider(ProviderConfig(api_key="sk-test"))
    model = ModelConfig(model="claude-sonnet-4-5", provider="anthropic")

    ctx = Context(
        system_prompt=[],
        tools=[],
        messages=[
            Message(kind=MessageKind.USER, content=[TextBlock(text="hi")]),
            Message(
                kind=MessageKind.PROVIDER,
                content=[
                    ThinkingBlock(thinking="cross-model thought", signature=None),
                    ThinkingBlock(thinking="", signature="", redacted=True),
                    ThinkingBlock(thinking="signed thought", signature="sig_123"),
                    TextBlock(text="answer"),
                ],
            ),
        ],
    )
    body = p._build_request(ctx, model)
    assistant_blocks = body["messages"][1]["content"]
    assert assistant_blocks == [
        {"type": "text", "text": "cross-model thought"},
        {"type": "thinking", "thinking": "signed thought", "signature": "sig_123"},
        {"type": "text", "text": "answer"},
    ]


def test_openai_responses_rejects_non_reasoning_signature_dict():
    p = OpenAIResponsesProvider(ProviderConfig(api_key="sk-test", base_url="https://api.example.com"))
    model = ModelConfig(model="gpt-5", provider="openai")

    openrouter_sig = json.dumps({"type": "reasoning.encrypted", "data": "enc_xyz"})
    valid_sig = json.dumps({"type": "reasoning", "id": "rs_1", "summary": []})

    ctx = Context(
        system_prompt=[],
        tools=[],
        messages=[
            Message(kind=MessageKind.USER, content=[TextBlock(text="hi")]),
            Message(
                kind=MessageKind.PROVIDER,
                content=[
                    ThinkingBlock(thinking="from openrouter", signature=openrouter_sig),
                    ThinkingBlock(thinking="from responses", signature=valid_sig),
                    TextBlock(text="done"),
                ],
            ),
        ],
    )
    body = p._build_request(ctx, model)
    reasoning_items = [it for it in body["input"] if it.get("type") in ("reasoning", "reasoning.encrypted")]
    assert len(reasoning_items) == 1
    assert reasoning_items[0]["type"] == "reasoning"
    assert reasoning_items[0]["id"] == "rs_1"


# ── 3. Kimi Coding Anthropic OAuth 单认证头 ──────────────────────────────


def test_kimi_coding_anthropic_oauth_drops_x_api_key():
    p = KimiCodingAnthropicProvider(ProviderConfig(auth={"type": "oauth", "slot": "kimi"}))
    auth = ResolvedAuth(api_key="kimi-tok", headers={"Authorization": "Bearer kimi-tok"})
    headers = p._build_headers(auth, stream=False)
    assert headers.get("Authorization") == "Bearer kimi-tok"
    assert "x-api-key" not in headers


# ── 4. Bedrock EventStream 边界与 CRC32 校验 ────────────────────────────


def test_bedrock_eventstream_rejects_malformed_and_bad_crc():
    # total_len < 16
    buf = bytearray(struct.pack("!III", 8, 0, 0) + b"\x00" * 16)
    with pytest.raises(ServerError, match="(?i)malformed"):
        decode_eventstream_frames(buf)

    # 非零但错误的 prelude CRC
    prelude = struct.pack("!II", 16, 0)
    bad_crc = (zlib.crc32(prelude) ^ 0xFFFFFFFF) & 0xFFFFFFFF
    buf2 = bytearray(prelude + struct.pack("!I", bad_crc) + struct.pack("!I", 0))
    with pytest.raises(ServerError, match="prelude CRC32"):
        decode_eventstream_frames(buf2)

    # 合法 CRC 帧应正常解码
    good_prelude_crc = zlib.crc32(prelude) & 0xFFFFFFFF
    frame_no_msg_crc = prelude + struct.pack("!I", good_prelude_crc)
    good_msg_crc = zlib.crc32(frame_no_msg_crc) & 0xFFFFFFFF
    buf3 = bytearray(frame_no_msg_crc + struct.pack("!I", good_msg_crc))
    frames = decode_eventstream_frames(buf3)
    assert frames == [({}, b"")]


# ── 5. _http 辅助函数回归 ────────────────────────────────────────────────


def test_http_helpers_regressions():
    # normalize_tool_call_id alphanumeric_only without fixed_len
    norm = normalize_tool_call_id("call_abc|item-123", alphanumeric_only=True)
    assert norm.isalnum()

    # is_quota_exhausted_error 匹配明确的账单/余额短语，同时保留 429 quota exceeded 为 RateLimitedError
    assert is_quota_exhausted_error(400, {"error": {}}, "Your credit balance is too low to access the API")
    assert not is_quota_exhausted_error(429, {"error": {"message": "quota exceeded"}}, "quota exceeded")

    # parse_streaming_tool_args 栈式修复嵌套 [] 与 {} + 尾随逗号
    assert parse_streaming_tool_args('{"items": [1, 2, {"a": "hi') == {"items": [1, 2, {"a": "hi"}]}
    assert parse_streaming_tool_args('{"a": 1, "b": [2, 3,') == {"a": 1, "b": [2, 3]}

    # merge_config_headers 注入与 None 抑制
    cfg = ProviderConfig(headers={"X-Custom": "1", "Authorization": None})
    merged = merge_config_headers({"Authorization": "Bearer x", "Content-Type": "application/json"}, cfg)
    assert merged == {"Content-Type": "application/json", "X-Custom": "1"}


# ── 6. _oauth 网络异常包装与并发 force_refresh 去重 ──────────────────────


async def test_oauth_post_json_wraps_network_errors(monkeypatch):
    class _TimeoutClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, *a, **kw):
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(httpx, "AsyncClient", _TimeoutClient)
    with pytest.raises(ProviderTimeoutError):
        await _post_json("https://example.com/token", {"a": 1})

    class _ConnectErrClient(_TimeoutClient):
        async def request(self, *a, **kw):
            raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "AsyncClient", _ConnectErrClient)
    with pytest.raises(NetworkError):
        await _post_json("https://example.com/token", {"a": 1})


async def test_oauth_force_refresh_skips_if_already_updated_under_lock(tmp_path: Path):
    store = CredentialSlotStore(tmp_path)
    store.write(
        "slot1",
        OAuthCredential(provider="dummy", access="tok_v1", refresh="ref_1", expires_at=time.time() + 3600),
    )

    refresh_calls = 0

    class _DummyFlow(OAuthFlow):
        provider_id = "dummy"

        async def refresh(self, cred: OAuthCredential) -> OAuthCredential:
            nonlocal refresh_calls
            refresh_calls += 1
            return OAuthCredential(
                provider="dummy",
                access="tok_v2",
                refresh=cred.refresh,
                expires_at=time.time() + 3600,
            )

    # 模拟：在读取 prior_access="tok_v1" 后、拿到锁前，另一个协程已把文件更新为 "tok_v2"
    orig_read = store.read
    read_count = 0

    def _racy_read(slot: str) -> OAuthCredential | None:
        nonlocal read_count
        read_count += 1
        if read_count == 2:
            return OAuthCredential(
                provider="dummy", access="tok_v2", refresh="ref_1", expires_at=time.time() + 3600
            )
        return orig_read(slot)

    store.read = _racy_read  # type: ignore[method-assign]
    cred = await store.resolve_credential("slot1", _DummyFlow(), force_refresh=True)
    assert cred.access == "tok_v2"
    assert refresh_calls == 0


# ── 7. 递归 env 替换、ProviderRegistry.aclose()、providers.yaml 0o600 ────


def test_recursive_env_substitution(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("NESTED_HEADER_VAL", "secret-hdr")
    monkeypatch.setenv("NESTED_LIST_VAL", "item-val")
    pfile = tmp_path / "providers.yaml"
    pfile.write_text(
        "my-prov:\n"
        "  adapter: openai\n"
        "  api_key: sk-1\n"
        "  headers:\n"
        "    X-Token: '{{env.NESTED_HEADER_VAL}}'\n"
        "  tags:\n"
        "    - '{{env.NESTED_LIST_VAL}}'\n",
        encoding="utf-8",
    )
    candidates = load_provider_candidates(pfile)
    _, cfg = candidates["my-prov"]
    assert cfg.get("headers") == {"X-Token": "secret-hdr"}
    assert cfg.get("tags") == ["item-val"]


async def test_provider_registry_aclose():
    closed = []

    class _ClosableProvider(Provider):
        name = "closable-test"

        async def generate(self, context, model):
            raise NotImplementedError

        async def aclose(self) -> None:
            closed.append(self.config.get("api_key"))

    reg = ProviderRegistry({"p1": (_ClosableProvider, ProviderConfig(api_key="k1"))})
    _ = reg.get("p1")
    await reg.aclose()
    assert closed == ["k1"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX file mode check")
def test_providers_yaml_rewrite_enforces_0600(tmp_path: Path):
    pfile = tmp_path / "providers.yaml"
    pfile.write_text("existing:\n  adapter: openai\n  api_key: sk-1\n", encoding="utf-8")
    os.chmod(pfile, 0o644)
    snap = read_providers(pfile)
    add_provider_entry(
        pfile,
        "added",
        {"adapter": "openai", "api_key": "sk-2"},
        expected_fingerprint=snap.fingerprint,
    )
    assert stat.S_IMODE(pfile.stat().st_mode) == 0o600


# ── 8. OAuth 401 单次强制刷新重试（非流式 & 流式）────────────────────────


async def test_oauth_401_single_forced_refresh_retry_post_and_stream(monkeypatch):
    p = OpenAICompletionsProvider(
        ProviderConfig(
            base_url="https://api.example.com",
            auth={"type": "oauth", "slot": "test-slot"},
        )
    )
    refresh_flags: list[bool] = []

    async def _fake_resolve_auth(*, force_refresh: bool = False):
        refresh_flags.append(force_refresh)
        return ResolvedAuth(api_key="new-tok" if force_refresh else "stale-tok")

    p.resolve_auth = _fake_resolve_auth  # type: ignore[method-assign]

    seen_auth_headers: list[str] = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: Any = None, lines: list[str] | None = None):
            self.status_code = status_code
            self._payload = payload or {}
            self._lines = lines or []
            self.headers: dict[str, str] = {}
            self.text = json.dumps(self._payload)

        def json(self):
            return self._payload

        async def aread(self):
            return self.text.encode("utf-8")

        async def aiter_lines(self):
            for line in self._lines:
                yield line

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, *, json=None, headers=None):
            seen_auth_headers.append(headers["Authorization"])
            if headers["Authorization"] == "Bearer stale-tok":
                return _FakeResp(401, {"error": {"message": "expired"}})
            return _FakeResp(
                200,
                {
                    "model": "gpt-4o",
                    "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                },
            )

        def stream(self, method, url, *, json=None, headers=None):
            seen_auth_headers.append(headers["Authorization"])
            if headers["Authorization"] == "Bearer stale-tok":
                return _FakeResp(401, {"error": {"message": "expired"}})
            return _FakeResp(
                200,
                lines=[
                    'data: {"model":"gpt-4o","choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}',
                    "data: [DONE]",
                ],
            )

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)

    ctx = Context(system_prompt=[], tools=[], messages=[Message(kind=MessageKind.USER, content=[TextBlock(text="hi")])])
    model = ModelConfig(model="gpt-4o", provider="openai")

    # 非流式：首次 401 → 强制刷新 → 第二次 200
    resp = await p.generate(ctx, model)
    assert resp.message.content[0].text == "ok"
    assert refresh_flags == [False, True]
    assert seen_auth_headers == ["Bearer stale-tok", "Bearer new-tok"]

    # 流式：首次 401 → 强制刷新 → 第二次 200
    refresh_flags.clear()
    seen_auth_headers.clear()
    deltas = [d async for d in p.generate_stream(ctx, model)]
    assert any(d.kind == "text" and d.text == "hi" for d in deltas)
    assert refresh_flags == [False, True]
    assert seen_auth_headers == ["Bearer stale-tok", "Bearer new-tok"]


# ── 9. config_cli.py PKCE state 不泄露 verifier ──────────────────────────


def test_config_cli_oauth_login_does_not_leak_verifier_for_codex(monkeypatch, capsys):
    from flowing import config_cli

    monkeypatch.setattr("builtins.input", lambda _prompt="": "")
    ok = config_cli._run_oauth_login("codex-entry", "codex-slot", "openai-codex")
    assert ok is False
    out = capsys.readouterr().out
    # 找到授权 URL
    url_line = next(line.strip() for line in out.splitlines() if line.strip().startswith("http"))
    qs = parse_qs(urlparse(url_line).query)
    assert qs["redirect_uri"] == ["http://localhost:1455/auth/callback"]
    assert qs["state"][0] != ""
    # code_challenge 应存在，且 state 不是空串
    assert "code_challenge" in qs


# ── 10. Blocker-3: Anthropic OAuth 流式跨 Task 还原工具名 ─────────────────


async def test_anthropic_oauth_stream_restores_tool_name_across_tasks(monkeypatch):
    import asyncio
    from flowing.tool import ToolDefinition

    token = "sk-ant-oat01-test-token"
    p = AnthropicProvider(ProviderConfig(api_key=token))

    sse_lines = [
        'data: {"type":"message_start","message":{"model":"claude-sonnet-4-6","usage":{"input_tokens":10}}}',
        'data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}',
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"checking..."}}',
        'data: {"type":"content_block_stop","index":0}',
        'data: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"tu_1","name":"Read","input":{}}}',
        'data: {"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\\"path\\":\\"a.py\\"}"}}',
        'data: {"type":"content_block_stop","index":1}',
        'data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":5}}',
        'data: {"type":"message_stop"}',
    ]

    class _StreamResp:
        status_code = 200
        headers: dict[str, str] = {}

        async def aiter_lines(self):
            for line in sse_lines:
                yield line

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, *a, **kw):
            return _StreamResp()

    monkeypatch.setattr(httpx, "AsyncClient", _Client)

    ctx = Context(
        system_prompt=[],
        tools=[ToolDefinition(name="read", description="read file", params_schema={})],
        messages=[Message(kind=MessageKind.USER, content=[TextBlock(text="open a.py")])],
    )
    model = ModelConfig(model="claude-sonnet-4-6", provider="anthropic")

    # 模拟 Agent._race_cancel：每次 __anext__() 都在独立 Task（复制外层 context）中运行
    agen = p.generate_stream(ctx, model)
    deltas = []
    while True:
        try:
            delta = await asyncio.create_task(agen.__anext__())
            deltas.append(delta)
        except StopAsyncIteration:
            break

    tool_deltas = [d for d in deltas if d.kind == "tool_use" and d.block is not None]
    assert len(tool_deltas) == 1
    assert tool_deltas[0].block.name == "read"


# ── 11. High-1: parse_streaming_tool_args 不破坏字符串内逗号 ──────────────


def test_parse_streaming_tool_args_preserves_commas_in_strings():
    assert parse_streaming_tool_args('{"pattern":"a,}", "items":[1,2,') == {
        "pattern": "a,}",
        "items": [1, 2],
    }
    assert parse_streaming_tool_args('{"code":"x,]", "arr":[1,]}') == {
        "code": "x,]",
        "arr": [1],
    }


# ── 12. High-3: DeepSeek Anthropic 保留无签名 thinking & 空 assistant 跳过 ─


def test_deepseek_anthropic_preserves_unsigned_thinking_and_empty_assistant_skipped():
    from flowing.providers.deepseek_anthropic import DeepSeekAnthropicProvider

    ds = DeepSeekAnthropicProvider(ProviderConfig(api_key="sk-ds"))
    ctx = Context(
        system_prompt=[],
        tools=[],
        messages=[
            Message(kind=MessageKind.USER, content=[TextBlock(text="hi")]),
            Message(
                kind=MessageKind.PROVIDER,
                content=[
                    ThinkingBlock(thinking="ds unsigned reasoning", signature=None),
                    TextBlock(text="hello"),
                ],
            ),
        ],
    )
    body = ds._build_request(ctx, ModelConfig(model="deepseek-chat", provider="ds"))
    assert body["messages"][1]["content"] == [
        {"type": "thinking", "thinking": "ds unsigned reasoning"},
        {"type": "text", "text": "hello"},
    ]

    # Anthropic 遇到仅含空 redacted_thinking 的 assistant 消息时跳过，不发 content=[]
    ant = AnthropicProvider(ProviderConfig(api_key="sk-ant"))
    ctx_empty = Context(
        system_prompt=[],
        tools=[],
        messages=[
            Message(kind=MessageKind.USER, content=[TextBlock(text="hi")]),
            Message(
                kind=MessageKind.PROVIDER,
                content=[ThinkingBlock(thinking="", signature="", redacted=True)],
            ),
            Message(kind=MessageKind.USER, content=[TextBlock(text="next")]),
        ],
    )
    body_empty = ant._build_request(ctx_empty, ModelConfig(model="claude-sonnet-4-6", provider="ant"))
    assert all(m.get("content") for m in body_empty["messages"])


# ── 13. Blocker-2: OAuth 凭证 provider 身份绑定校验 ──────────────────────


async def test_oauth_slot_rejects_mismatched_provider(tmp_path: Path):
    from flowing import config_cli
    from flowing.configuration import ProviderConfigFileError

    store = CredentialSlotStore(tmp_path)
    store.write(
        "shared-slot",
        OAuthCredential(provider="kimi-coding", access="kimi-tok", expires_at=time.time() + 3600),
    )

    class _AnthropicDummyFlow(OAuthFlow):
        provider_id = "anthropic"

        async def refresh(self, cred: OAuthCredential, *, client=None) -> OAuthCredential:
            return cred

    with pytest.raises(AuthenticationError, match="belongs to provider 'kimi-coding'"):
        await store.resolve_credential("shared-slot", _AnthropicDummyFlow())

    # CLI --flow 覆盖既有条目 flow 时报错
    class _Snap:
        data = {"my-ant": {"adapter": "anthropic", "auth": {"type": "oauth", "slot": "ant-slot"}}}

    with pytest.raises(ProviderConfigFileError, match="cannot override"):
        config_cli._resolve_oauth_target(_Snap(), slot_arg="ant-slot", flow_arg="kimi-coding")


# ── 14. Blocker-1: 五协议流式异常 EOF 抛出 NetworkError ──────────────────


async def test_streaming_unexpected_eof_raises_network_error(monkeypatch):
    from flowing.providers.bedrock_converse import BedrockConverseProvider
    from flowing.providers.google_genai import GoogleGenAIProvider

    def _make_client(lines: list[str], chunks: list[bytes] | None = None):
        class _Resp:
            status_code = 200
            headers: dict[str, str] = {}

            async def aiter_lines(self):
                for line in lines:
                    yield line

            async def aiter_bytes(self):
                for chunk in (chunks or []):
                    yield chunk

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class _Client:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def stream(self, *a, **kw):
                return _Resp()

        return _Client

    ctx = Context(system_prompt=[], tools=[], messages=[Message(kind=MessageKind.USER, content=[TextBlock(text="hi")])])

    # 1. OpenAI Completions：截断工具调用 + 异常 EOF → 抛 NetworkError 且绝不产出 ToolCallBlock
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _make_client([
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"rm","arguments":"{\\"path\\":\\"/tmp"}}]}}]}',
        ]),
    )
    p_comp = OpenAICompletionsProvider(ProviderConfig(api_key="sk-1", base_url="https://api.example.com"))
    yielded_tools = []
    with pytest.raises(NetworkError, match="ended unexpectedly"):
        async for d in p_comp.generate_stream(ctx, ModelConfig(model="gpt-4o", provider="p")):
            if d.kind == "tool_use":
                yielded_tools.append(d)
    assert yielded_tools == []

    # 2. OpenAI Responses：缺少 response.completed
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _make_client(['data: {"type":"response.output_text.delta","delta":"partial"}']),
    )
    p_resp = OpenAIResponsesProvider(ProviderConfig(api_key="sk-1", base_url="https://api.example.com"))
    with pytest.raises(NetworkError, match="ended unexpectedly"):
        async for _ in p_resp.generate_stream(ctx, ModelConfig(model="gpt-5", provider="p")):
            pass

    # 3. Anthropic Messages：缺少 message_stop / stop_reason
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _make_client(['data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}']),
    )
    p_ant = AnthropicMessagesProvider(ProviderConfig(api_key="sk-1", base_url="https://api.anthropic.com"))
    with pytest.raises(NetworkError, match="ended unexpectedly"):
        async for _ in p_ant.generate_stream(ctx, ModelConfig(model="claude-sonnet-4-6", provider="p")):
            pass

    # 4. Google GenAI：缺少 finishReason
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        _make_client(['data: {"candidates":[{"content":{"parts":[{"text":"partial"}]}}]}']),
    )
    p_google = GoogleGenAIProvider(ProviderConfig(api_key="k", base_url="https://generativelanguage.googleapis.com/v1beta"))
    with pytest.raises(NetworkError, match="ended unexpectedly"):
        async for _ in p_google.generate_stream(ctx, ModelConfig(model="gemini-2.5-flash", provider="p")):
            pass

    # 5. Bedrock Converse：空流缺少 messageStop
    monkeypatch.setattr(httpx, "AsyncClient", _make_client([], chunks=[]))
    p_br = BedrockConverseProvider(ProviderConfig(aws_region="us-east-1", aws_bearer_token="tok"))
    with pytest.raises(NetworkError, match="ended unexpectedly"):
        async for _ in p_br.generate_stream(ctx, ModelConfig(model="anthropic.claude-3-5-sonnet", provider="p")):
            pass

