"""Tests for shared HTTP helpers and OAuth credential slot storage."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
import os
import stat
import time
from typing import Any

import httpx
import pytest

from flowing.errors import AuthenticationError
from flowing.providers._http import (
    extract_error_message,
    is_context_length_error,
    is_quota_exhausted_error,
    normalize_tool_call_id,
    parse_retry_after,
)
from flowing.providers._oauth import (
    AnthropicOAuthFlow,
    CredentialSlotStore,
    GitHubCopilotOAuthFlow,
    KimiCodingOAuthFlow,
    MetaOAuthFlow,
    OAuthCredential,
    OpenAICodexOAuthFlow,
    OpenRouterOAuthFlow,
    XAIOAuthFlow,
    extract_copilot_base_url,
    generate_pkce,
    get_oauth_flow,
)
from flowing.providers.provider import ProviderConfig
from flowing.providers.anthropic import AnthropicProvider


def test_parse_retry_after_seconds_and_http_date():
    assert parse_retry_after("2.5") == 2.5
    assert parse_retry_after(3) == 3.0
    assert parse_retry_after(None) is None
    assert parse_retry_after("not-a-date") is None

    future = datetime.now(timezone.utc) + timedelta(seconds=30)
    parsed = parse_retry_after(format_datetime(future, usegmt=True))
    assert parsed is not None
    assert 20.0 <= parsed <= 35.0


def test_extract_error_message_with_openrouter_metadata_raw():
    body = {
        "error": {
            "message": "Provider returned error",
            "code": 502,
            "metadata": {"raw": "upstream rate limited"},
        }
    }
    msg = extract_error_message(body)
    assert "Provider returned error" in msg
    assert "upstream rate limited" in msg


def test_error_matchers():
    assert is_context_length_error("This model's maximum context length is 128000 tokens")
    assert is_context_length_error("Request exceeds the maximum allowed input length of 64000 tokens")
    assert is_quota_exhausted_error(402, None, "Insufficient credits")
    assert is_quota_exhausted_error(
        429,
        {"error": {"type": "exceeded_current_quota_error"}},
        "quota exceeded",
    )
    assert not is_quota_exhausted_error(429, {"error": {"type": "rate_limit"}}, "too many requests")


def test_normalize_tool_call_id():
    assert normalize_tool_call_id("call_abc123") == "call_abc123"
    # Pipe-separated OpenAI Responses ID
    norm = normalize_tool_call_id("call_123|rs_item_456")
    assert "|" not in norm
    assert len(norm) <= 40
    assert norm != normalize_tool_call_id("call_123|rs_item_789")
    # Mistral 9-char alphanumeric
    m_id = normalize_tool_call_id("call_very_long_id_12345", alphanumeric_only=True, fixed_len=9)
    assert len(m_id) == 9
    assert m_id.isalnum() and m_id.isascii()


def test_pkce_and_copilot_base_url():
    verifier, challenge = generate_pkce()
    assert len(verifier) >= 43
    assert len(challenge) >= 43
    assert verifier != challenge

    assert extract_copilot_base_url("tid=1;proxy-ep=proxy.individual.githubcopilot.com;exp=9") == (
        "https://api.individual.githubcopilot.com"
    )
    assert extract_copilot_base_url("tid=1;exp=9", enterprise_url="ghe.example.com") == (
        "https://copilot-api.ghe.example.com"
    )


def test_codex_jwt_account_id_extraction():
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(
        json.dumps({"https://api.openai.com/auth": {"chatgpt_account_id": "acct_42"}}).encode()
    ).rstrip(b"=").decode()
    token = f"{header}.{payload}.sig"
    assert OpenAICodexOAuthFlow.extract_account_id(token) == "acct_42"
    flow = OpenAICodexOAuthFlow()
    auth = flow.to_auth(OAuthCredential(access=token, refresh="rt", expires_at=time.time() + 3600))
    assert auth.headers["chatgpt-account-id"] == "acct_42"


@pytest.mark.asyncio
async def test_credential_slot_store_atomic_write_and_double_checked_refresh(tmp_path):
    store = CredentialSlotStore(base_dir=tmp_path)
    cred = OAuthCredential(
        provider="kimi-coding",
        access="old-access",
        refresh="rt-1",
        expires_at=time.time() - 10,  # expired
    )
    path = store.write("kimi-personal", cred)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600

    refresh_calls = 0

    class FakeFlow(KimiCodingOAuthFlow):
        async def refresh(self, c: OAuthCredential, *, client=None) -> OAuthCredential:
            nonlocal refresh_calls
            refresh_calls += 1
            await asyncio.sleep(0.02)
            return OAuthCredential(
                provider=c.provider,
                access="new-access",
                refresh="rt-2",
                expires_at=time.time() + 3600,
            )

    flow = FakeFlow()
    r1, r2 = await asyncio.gather(
        store.resolve_credential("kimi-personal", flow),
        store.resolve_credential("kimi-personal", flow),
    )
    assert r1.access == "new-access"
    assert r2.access == "new-access"
    assert refresh_calls == 1
    persisted = store.read("kimi-personal")
    assert persisted is not None and persisted.refresh == "rt-2"


@pytest.mark.asyncio
async def test_provider_resolve_auth_oauth_no_silent_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWING_CONFIG_HOME", str(tmp_path))
    p = AnthropicProvider(ProviderConfig({
        "adapter": "anthropic",
        "api_key": "sk-should-not-be-used",
        "auth": {"type": "oauth", "slot": "missing-slot"},
    }))
    with pytest.raises(AuthenticationError, match="missing or empty"):
        await p.resolve_auth()


def test_builtin_oauth_flows_registered():
    for name in ("anthropic", "openai-codex", "openai", "github-copilot", "kimi-coding", "meta", "xai", "openrouter"):
        assert get_oauth_flow(name) is not None
