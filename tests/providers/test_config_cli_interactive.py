"""Tests for interactive flowing-config provider/model registration & OAuth login/logout."""

from __future__ import annotations

import builtins
import pytest

from flowing import config_cli
from flowing.configuration import read_models, read_providers
from flowing.providers import default_slot_store


def _feed_inputs(monkeypatch, answers: list[str]):
    it = iter(answers)
    monkeypatch.setattr(builtins, "input", lambda prompt="": next(it))


def test_interactive_provider_add_oauth_login_list_logout(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FLOWING_CONFIG_HOME", str(tmp_path))
    providers_path = tmp_path / "providers.yaml"

    # Add kimi-coding entry with OAuth; slot does not exist yet -> auto-jumps into login, press Enter to skip
    _feed_inputs(monkeypatch, [
        "kimi-sub",      # entry name
        "kimi-coding",   # adapter
        "2",             # OAuth subscription login
        "",              # default slot = kimi-sub
        "",              # optional base_url
        "",              # leave Access token blank to skip inline login
    ])
    rc = config_cli.main(["providers", "add", str(providers_path)])
    assert rc == 0

    data = read_providers(providers_path).data
    assert data["kimi-sub"]["adapter"] == "kimi-coding"
    assert data["kimi-sub"]["auth"] == {"type": "oauth", "slot": "kimi-sub"}
    assert "api_key" not in data["kimi-sub"]

    # List shows credentials=missing
    rc = config_cli.main(["providers", "list", str(providers_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "oauth (slot=kimi-sub, credentials=missing)" in out

    # Login directly by slot name (flowing-config providers login <slot>)
    _feed_inputs(monkeypatch, [
        "access-token-1234",  # access token
        "refresh-tok-1",      # refresh token
        "3600",               # expires_in
    ])
    rc = config_cli.main(["providers", "login", "kimi-sub", "--path", str(providers_path)])
    assert rc == 0
    cred = default_slot_store().read("kimi-sub")
    assert cred is not None and cred.access == "access-token-1234" and cred.refresh == "refresh-tok-1"

    # List now shows credentials=configured with middle-masked token (not full token!)
    rc = config_cli.main(["providers", "list", str(providers_path)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "oauth (slot=kimi-sub, credentials=configured, token=acce...1234)" in out
    assert "access-token-1234" not in out

    # Add another OAuth provider with inline login completed immediately
    _feed_inputs(monkeypatch, [
        "or-oauth",             # entry name
        "openrouter",           # adapter
        "2",                    # OAuth
        "",                     # slot = or-oauth
        "",                     # base_url
        "",                     # http_referer
        "",                     # app_title
        "",                     # app_categories
        "sk-or-v1-9876543210",  # inline Access token!
        "",                     # refresh token
        "",                     # expires_in
    ])
    rc = config_cli.main(["providers", "add", str(providers_path)])
    assert rc == 0
    or_cred = default_slot_store().read("or-oauth")
    assert or_cred is not None and or_cred.access == "sk-or-v1-9876543210"

    # Logout directly by slot name
    rc = config_cli.main(["providers", "logout", "kimi-sub", "--path", str(providers_path)])
    assert rc == 0
    assert default_slot_store().read("kimi-sub") is None

    # Pre-login a standalone slot with --flow before adding to providers.yaml
    _feed_inputs(monkeypatch, [
        "standalone-access",
        "",
        "",
    ])
    rc = config_cli.main(["providers", "login", "custom-slot", "--flow", "openrouter", "--path", str(providers_path)])
    assert rc == 0
    standalone = default_slot_store().read("custom-slot")
    assert standalone is not None and standalone.access == "standalone-access" and standalone.provider == "openrouter"


def test_interactive_provider_add_azure_optional_base_url(tmp_path, monkeypatch):
    providers_path = tmp_path / "providers.yaml"
    _feed_inputs(monkeypatch, [
        "az-prod",               # entry name
        "azure-openai",          # adapter
        "env.AZURE_OPENAI_API_KEY",  # api_key
        "",                      # base_url skipped (optional!)
        "my-azure-res",          # resource_name
        "2025-04-01-preview",    # api_version
        "gpt-5=dep-5",           # deployment_name_map
    ])
    rc = config_cli.main(["providers", "add", str(providers_path)])
    assert rc == 0
    entry = read_providers(providers_path).data["az-prod"]
    assert entry["adapter"] == "azure-openai"
    assert entry["api_key"] == "{{env.AZURE_OPENAI_API_KEY}}"
    assert "base_url" not in entry
    assert entry["resource_name"] == "my-azure-res"
    assert entry["api_version"] == "2025-04-01-preview"


def test_interactive_model_add_suggests_new_adapter_model_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWING_CONFIG_HOME", str(tmp_path))
    providers_path = tmp_path / "providers.yaml"
    models_path = tmp_path / "models.yaml"

    # First register an anthropic provider (API key mode)
    _feed_inputs(monkeypatch, [
        "ant-main",
        "anthropic",
        "1",                       # API key
        "env.ANTHROPIC_API_KEY",
        "",                        # default base_url
    ])
    assert config_cli.main(["providers", "add", str(providers_path)]) == 0

    # Now add a model referencing ant-main:
    # context_window -> max_output_tokens -> reasoning_effort (preferred!) -> cache_retention -> thinking_type -> extra_body -> legacy thinking_budget
    _feed_inputs(monkeypatch, [
        "claude-opus",     # model entry name
        "ant-main",        # provider entry name
        "claude-opus-4-6", # API model ID
        "200000",          # context_window
        "16384",           # max_output_tokens
        "high",            # reasoning_effort (preferred first!)
        "long",            # cache_retention
        "",                # thinking_type (skip; defaults to adaptive)
        "",                # extra_body
        "",                # legacy thinking_budget (skip)
        "",                # finish additional fields
    ])
    assert config_cli.main(["models", "add", str(models_path)]) == 0
    entry = read_models(models_path).data["claude-opus"]
    assert entry["provider"] == "ant-main"
    assert entry["reasoning_effort"] == "high"
    assert entry["cache_retention"] == "long"
    assert "thinking_budget" not in entry

    # OpenAI adapter does NOT prompt legacy thinking_budget at all
    _feed_inputs(monkeypatch, [
        "openai-main",
        "openai",
        "env.OPENAI_API_KEY",
        "",
    ])
    assert config_cli.main(["providers", "add", str(providers_path)]) == 0
    _feed_inputs(monkeypatch, [
        "gpt5",            # model entry name
        "openai-main",     # provider entry name
        "gpt-5",           # API model ID
        "400000",          # context_window
        "32768",           # max_output_tokens
        "high",            # reasoning_effort (preferred)
        "",                # extra_body
        "",                # finish additional fields (no thinking_budget prompt!)
    ])
    assert config_cli.main(["models", "add", str(models_path)]) == 0
    gpt5 = read_models(models_path).data["gpt5"]
    assert gpt5["reasoning_effort"] == "high"
    assert "thinking_budget" not in gpt5
