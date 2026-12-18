"""``flowing.providers._oauth`` —— 订阅验证（OAuth / Token 刷新）与凭证槽位存储。

本模块遵循“配置与动态凭证分离”原则：
- ``providers.yaml`` 中条目仅存引用（``auth: {type: oauth, slot: <name>}``）；
- 实际 OAuth 凭证落盘于 ``$FLOWING_CONFIG_HOME/credentials/<slot>.json``（权限 ``0600``）；
- 刷新受进程内 ``asyncio.Lock`` + 跨进程 ``fcntl.flock`` 双重检查保护，刷新开始后通过
  ``asyncio.shield`` 防止调用方取消导致单次 ``refresh_token`` 轮转丢失；
- 绝不静默回退到环境变量或静态 ``api_key``，避免订阅刷新失败误扣按量计费余额。
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import tempfile
import time
from typing import Any, Callable
from urllib.parse import urlencode, urlsplit

import httpx

from flowing.errors import AuthenticationError, NetworkError, ProviderTimeoutError

DEFAULT_REFRESH_SKEW_SECONDS: float = 300.0
DEFAULT_REFRESH_TIMEOUT_SECONDS: float = 15.0


@dataclass
class ResolvedAuth:
    """单次请求解析后的认证结果（对应 pi-ai ``ModelAuth``）。

    订阅验证不仅可能提供 ``api_key``，还可能需要改写认证头（如 Bearer 替代
    ``x-api-key``）、附加客户端身份头，或动态覆写 ``base_url``（如 GitHub Copilot
    从会话令牌 ``proxy-ep`` 解析推理端点）。
    """

    api_key: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    base_url: str | None = None


@dataclass
class OAuthCredential:
    """持久化于 ``credentials/<slot>.json`` 的 OAuth 凭证。"""

    access: str
    refresh: str = ""
    expires_at: float = 0.0
    provider: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def needs_refresh(self, skew_seconds: float = DEFAULT_REFRESH_SKEW_SECONDS) -> bool:
        if self.expires_at <= 0:
            return False
        return time.time() + skew_seconds >= self.expires_at

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "type": "oauth",
            "provider": self.provider,
            "access": self.access,
            "refresh": self.refresh,
            "expires_at": self.expires_at,
            "extra": dict(self.extra),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> OAuthCredential:
        return cls(
            access=str(data.get("access") or ""),
            refresh=str(data.get("refresh") or ""),
            expires_at=float(data.get("expires_at") or 0.0),
            provider=str(data.get("provider") or ""),
            extra=dict(data.get("extra") or {}),
        )


def default_credentials_dir() -> Path:
    """返回默认凭证目录 ``$FLOWING_CONFIG_HOME/credentials``。"""
    home = os.environ.get("FLOWING_CONFIG_HOME")
    base = Path(home).expanduser() if home else Path.home() / ".flowing"
    return base / "credentials"


def _validate_slot_name(slot: str) -> str:
    if not slot or not re.fullmatch(r"[A-Za-z0-9._-]+", slot) or slot in (".", ".."):
        raise ValueError(f"invalid credential slot name: {slot!r}")
    return slot


def generate_pkce() -> tuple[str, str]:
    """生成 PKCE S256 ``(verifier, challenge)``。"""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def decode_jwt_payload(token: str) -> dict[str, Any]:
    """无验签解码 JWT payload（用于提取 ``chatgpt_account_id`` 等 claim）。"""
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    payload_b64 = parts[1]
    padding = "=" * (-len(payload_b64) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload_b64 + padding)
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _normalize_domain(url_or_host: str) -> str:
    text = url_or_host.strip()
    parsed = urlsplit(text if "://" in text else f"https://{text}")
    return (parsed.hostname or text.strip("/")).lower()


def extract_copilot_base_url(copilot_token: str, enterprise_url: str | None = None) -> str:
    """从 GitHub Copilot 会话令牌 ``proxy-ep=proxy.<host>`` 提取推理 ``base_url``。"""
    match = re.search(r"(?:^|;)proxy-ep=([^;]+)", copilot_token)
    if match:
        ep = match.group(1).strip()
        if ep.startswith("https://") or ep.startswith("http://"):
            return ep.rstrip("/")
        if ep.startswith("proxy."):
            return f"https://api.{ep[len('proxy.'):]}"
        return f"https://{ep}"
    if enterprise_url:
        host = _normalize_domain(enterprise_url)
        return f"https://copilot-api.{host}"
    return "https://api.individual.githubcopilot.com"


class OAuthFlow:
    """订阅 OAuth 协议抽象基类（对应 pi-ai ``OAuthAuth``）。"""

    provider_id: str = ""
    is_subscription: bool = True
    refresh_skew_seconds: float = DEFAULT_REFRESH_SKEW_SECONDS

    def build_authorize_url(
        self,
        *,
        redirect_uri: str,
        state: str,
        code_challenge: str,
        **kwargs: Any,
    ) -> str:
        raise NotImplementedError(f"{self.provider_id} does not use browser authorize URL")

    async def refresh(
        self,
        credential: OAuthCredential,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> OAuthCredential:
        raise NotImplementedError

    def to_auth(self, credential: OAuthCredential) -> ResolvedAuth:
        return ResolvedAuth(api_key=credential.access)


class AnthropicOAuthFlow(OAuthFlow):
    """Anthropic Claude Pro/Max OAuth（PKCE S256）。

    实现参考：pi-ai（commit ``356d346e4``）``packages/ai/src/auth/oauth/anthropic.ts``。
    """

    provider_id = "anthropic"
    CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
    AUTHORIZE_URL = "https://claude.ai/oauth/authorize"
    TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
    SCOPES = (
        "org:create_api_key user:profile user:inference "
        "user:sessions:claude_code user:mcp_servers user:file_upload"
    )
    refresh_skew_seconds = 300.0

    def build_authorize_url(
        self,
        *,
        redirect_uri: str,
        state: str,
        code_challenge: str,
        **kwargs: Any,
    ) -> str:
        params = {
            "code": "true",
            "client_id": self.CLIENT_ID,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": self.SCOPES,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        return f"{self.AUTHORIZE_URL}?{urlencode(params)}"

    async def exchange_code(
        self,
        *,
        code: str,
        state: str,
        code_verifier: str,
        redirect_uri: str,
        client: httpx.AsyncClient | None = None,
    ) -> OAuthCredential:
        payload = {
            "grant_type": "authorization_code",
            "client_id": self.CLIENT_ID,
            "code": code,
            "state": state,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        }
        data = await _post_json(self.TOKEN_URL, payload, client=client)
        expires_in = float(data.get("expires_in") or 3600)
        return OAuthCredential(
            provider=self.provider_id,
            access=str(data["access_token"]),
            refresh=str(data.get("refresh_token") or ""),
            expires_at=time.time() + expires_in,
        )

    async def refresh(
        self,
        credential: OAuthCredential,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> OAuthCredential:
        if not credential.refresh:
            raise AuthenticationError("Anthropic OAuth credential has no refresh token")
        payload = {
            "grant_type": "refresh_token",
            "client_id": self.CLIENT_ID,
            "refresh_token": credential.refresh,
        }
        data = await _post_json(self.TOKEN_URL, payload, client=client)
        expires_in = float(data.get("expires_in") or 3600)
        return OAuthCredential(
            provider=self.provider_id,
            access=str(data["access_token"]),
            refresh=str(data.get("refresh_token") or credential.refresh),
            expires_at=time.time() + expires_in,
            extra=dict(credential.extra),
        )


class OpenAICodexOAuthFlow(OAuthFlow):
    """OpenAI Codex（ChatGPT Plus/Pro 订阅后端）OAuth。

    实现参考：pi-ai（commit ``356d346e4``）``packages/ai/src/auth/oauth/openai-codex.ts``。
    """

    provider_id = "openai-codex"
    CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
    AUTHORIZE_URL = "https://auth.openai.com/oauth/authorize"
    TOKEN_URL = "https://auth.openai.com/oauth/token"
    DEVICE_USERCODE_URL = "https://auth.openai.com/api/accounts/deviceauth/usercode"
    DEVICE_TOKEN_URL = "https://auth.openai.com/api/accounts/deviceauth/token"
    DEVICE_REDIRECT_URI = "https://auth.openai.com/deviceauth/callback"
    SCOPE = "openid profile email offline_access"
    JWT_CLAIM_PATH = "https://api.openai.com/auth"
    refresh_skew_seconds = 300.0

    @classmethod
    def extract_account_id(cls, access_token: str) -> str | None:
        payload = decode_jwt_payload(access_token)
        auth_claim = payload.get(cls.JWT_CLAIM_PATH)
        if isinstance(auth_claim, dict):
            account_id = auth_claim.get("chatgpt_account_id")
            if isinstance(account_id, str) and account_id:
                return account_id
        return None

    def build_authorize_url(
        self,
        *,
        redirect_uri: str,
        state: str,
        code_challenge: str,
        originator: str = "flowing",
        **kwargs: Any,
    ) -> str:
        params = {
            "response_type": "code",
            "client_id": self.CLIENT_ID,
            "redirect_uri": redirect_uri,
            "scope": self.SCOPE,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
            "id_token_add_organizations": "true",
            "codex_cli_simplified_flow": "true",
            "originator": originator,
        }
        return f"{self.AUTHORIZE_URL}?{urlencode(params)}"

    async def refresh(
        self,
        credential: OAuthCredential,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> OAuthCredential:
        if not credential.refresh:
            raise AuthenticationError("OpenAI Codex OAuth credential has no refresh token")
        data = await _post_form(
            self.TOKEN_URL,
            {
                "grant_type": "refresh_token",
                "refresh_token": credential.refresh,
                "client_id": self.CLIENT_ID,
            },
            client=client,
        )
        access = str(data["access_token"])
        expires_in = float(data.get("expires_in") or 3600)
        extra = dict(credential.extra)
        account_id = self.extract_account_id(access)
        if account_id:
            extra["account_id"] = account_id
        return OAuthCredential(
            provider=self.provider_id,
            access=access,
            refresh=str(data.get("refresh_token") or credential.refresh),
            expires_at=time.time() + expires_in,
            extra=extra,
        )

    def to_auth(self, credential: OAuthCredential) -> ResolvedAuth:
        headers: dict[str, str] = {}
        account_id = credential.extra.get("account_id") or self.extract_account_id(credential.access)
        if isinstance(account_id, str) and account_id:
            headers["chatgpt-account-id"] = account_id
        return ResolvedAuth(api_key=credential.access, headers=headers)


class OpenAIChatGPTOAuthFlow(OAuthFlow):
    """OpenAI Direct（Sign in with ChatGPT）动态客户端注册 OAuth。

    实现参考：pi-ai（commit ``356d346e4``）``packages/ai/src/auth/oauth/openai-chatgpt.ts``。
    """

    provider_id = "openai"
    DYNAMIC_CLIENT_ID = "dynamic_agent_client"
    AUTHORIZE_URL = "https://auth.openai.com/api/accounts/authorize"
    TOKEN_URL = "https://auth.openai.com/api/accounts/oauth/token"
    RESOURCE = "https://api.openai.com/v1"
    SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
    refresh_skew_seconds = 180.0

    async def refresh(
        self,
        credential: OAuthCredential,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> OAuthCredential:
        client_id = credential.extra.get("client_id")
        if not credential.refresh or not client_id:
            raise AuthenticationError("OpenAI ChatGPT OAuth credential missing refresh token or client_id")
        data = await _post_form(
            self.TOKEN_URL,
            {
                "grant_type": "refresh_token",
                "refresh_token": credential.refresh,
                "client_id": str(client_id),
                "resource": self.RESOURCE,
            },
            client=client,
        )
        expires_in = float(data.get("expires_in") or 3600)
        return OAuthCredential(
            provider=self.provider_id,
            access=str(data["access_token"]),
            refresh=str(data.get("refresh_token") or credential.refresh),
            expires_at=time.time() + expires_in,
            extra=dict(credential.extra),
        )


class GitHubCopilotOAuthFlow(OAuthFlow):
    """GitHub Copilot 两段换票 OAuth（Device Flow + ``copilot_internal/v2/token``）。

    实现参考：pi-ai（commit ``356d346e4``）``packages/ai/src/auth/oauth/github-copilot.ts``。
    """

    provider_id = "github-copilot"
    CLIENT_ID = "Iv1.b507a08c87ecfe98"
    SCOPE = "read:user"
    COPILOT_HEADERS = {
        "User-Agent": "GitHubCopilotChat/0.35.0",
        "Editor-Version": "vscode/1.107.0",
        "Editor-Plugin-Version": "copilot-chat/0.35.0",
        "Copilot-Integration-Id": "vscode-chat",
    }
    refresh_skew_seconds = 300.0

    async def refresh(
        self,
        credential: OAuthCredential,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> OAuthCredential:
        if not credential.refresh:
            raise AuthenticationError("GitHub Copilot OAuth credential has no GitHub refresh token")
        domain = _normalize_domain(str(credential.extra.get("enterprise_url") or "github.com"))
        url = f"https://api.{domain}/copilot_internal/v2/token"
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {credential.refresh}",
            **self.COPILOT_HEADERS,
        }
        data = await _get_json(url, headers=headers, client=client)
        token = str(data.get("token") or "")
        if not token:
            raise AuthenticationError("GitHub Copilot token refresh returned no token")
        expires_at = float(data.get("expires_at") or (time.time() + 1800))
        return OAuthCredential(
            provider=self.provider_id,
            access=token,
            refresh=credential.refresh,
            expires_at=expires_at,
            extra=dict(credential.extra),
        )

    def to_auth(self, credential: OAuthCredential) -> ResolvedAuth:
        enterprise_url = credential.extra.get("enterprise_url")
        base_url = extract_copilot_base_url(
            credential.access,
            enterprise_url if isinstance(enterprise_url, str) else None,
        )
        return ResolvedAuth(
            api_key=credential.access,
            headers=dict(self.COPILOT_HEADERS),
            base_url=base_url,
        )


class KimiCodingOAuthFlow(OAuthFlow):
    """Kimi Code 会员 RFC 8628 Device Flow OAuth。

    实现参考：pi-ai（commit ``356d346e4``）``packages/ai/src/auth/oauth/kimi-coding.ts`` 与
    kimi-code（commit ``a731006e0``）``packages/oauth/src/oauth.ts``。
    """

    provider_id = "kimi-coding"
    CLIENT_ID = "17e5f671-d194-4dfb-9706-5516cb48c098"
    DEFAULT_OAUTH_HOST = "https://auth.kimi.com"
    refresh_skew_seconds = 300.0

    def _oauth_host(self, credential: OAuthCredential) -> str:
        host = (
            credential.extra.get("oauth_host")
            or os.environ.get("KIMI_CODE_OAUTH_HOST")
            or os.environ.get("KIMI_OAUTH_HOST")
            or self.DEFAULT_OAUTH_HOST
        )
        return str(host).rstrip("/")

    async def refresh(
        self,
        credential: OAuthCredential,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> OAuthCredential:
        if not credential.refresh:
            raise AuthenticationError("Kimi Code OAuth credential has no refresh token")
        token_url = f"{self._oauth_host(credential)}/api/oauth/token"
        data = await _post_form(
            token_url,
            {
                "client_id": self.CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": credential.refresh,
            },
            client=client,
        )
        expires_in = float(data.get("expires_in") or 3600)
        return OAuthCredential(
            provider=self.provider_id,
            access=str(data["access_token"]),
            refresh=str(data.get("refresh_token") or credential.refresh),
            expires_at=time.time() + expires_in,
            extra=dict(credential.extra),
        )

    def to_auth(self, credential: OAuthCredential) -> ResolvedAuth:
        return ResolvedAuth(
            api_key=credential.access,
            headers={"Authorization": f"Bearer {credential.access}"},
        )


class MetaOAuthFlow(OAuthFlow):
    """Meta Muse 订阅 OAuth（Device Flow identity token + 每 24h 重铸 API Key）。

    实现参考：pi-ai（commit ``356d346e4``）``packages/ai/src/auth/oauth/meta.ts``。
    """

    provider_id = "meta"
    CLIENT_ID = "1031625952748946"
    DEVICE_AUTH_URL = "https://auth.meta.com/oidc/device/authorization/"
    DEVICE_TOKEN_URL = "https://auth.meta.com/oidc/device/token/"
    KEY_MINT_URL = "https://api.meta.ai/muse-code/key"
    KEY_TTL_SECONDS = 24 * 3600.0
    refresh_skew_seconds = 300.0

    async def refresh(
        self,
        credential: OAuthCredential,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> OAuthCredential:
        if not credential.refresh:
            raise AuthenticationError("Meta OAuth credential has no identity token")
        data = await _post_json(
            self.KEY_MINT_URL,
            {},
            headers={
                "Authorization": f"Bearer {credential.refresh}",
                "x-api-version": "1.0.0",
            },
            client=client,
        )
        api_key = str(data.get("api_key") or data.get("key") or "")
        if not api_key:
            raise AuthenticationError("Meta key mint response did not contain an API key")
        return OAuthCredential(
            provider=self.provider_id,
            access=api_key,
            refresh=credential.refresh,
            expires_at=time.time() + self.KEY_TTL_SECONDS,
            extra=dict(credential.extra),
        )


class XAIOAuthFlow(OAuthFlow):
    """xAI SuperGrok / X Premium Device Flow OAuth。

    实现参考：pi-ai（commit ``356d346e4``）``packages/ai/src/auth/oauth/xai.ts``。
    """

    provider_id = "xai"
    CLIENT_ID = "b1a00492-073a-47ea-816f-4c329264a828"
    DEVICE_CODE_URL = "https://auth.x.ai/oauth2/device/code"
    TOKEN_URL = "https://auth.x.ai/oauth2/token"
    SCOPE = "openid profile email offline_access grok-cli:access api:access"
    refresh_skew_seconds = 300.0

    async def refresh(
        self,
        credential: OAuthCredential,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> OAuthCredential:
        if not credential.refresh:
            raise AuthenticationError("xAI OAuth credential has no refresh token")
        data = await _post_form(
            self.TOKEN_URL,
            {
                "grant_type": "refresh_token",
                "refresh_token": credential.refresh,
                "client_id": self.CLIENT_ID,
            },
            client=client,
        )
        expires_in = float(data.get("expires_in") or 3600)
        return OAuthCredential(
            provider=self.provider_id,
            access=str(data["access_token"]),
            refresh=str(data.get("refresh_token") or credential.refresh),
            expires_at=time.time() + expires_in,
            extra=dict(credential.extra),
        )


class OpenRouterOAuthFlow(OAuthFlow):
    """OpenRouter PKCE OAuth（一次性换永久 API Key，无刷新）。

    实现参考：pi-ai（commit ``356d346e4``）``packages/ai/src/auth/oauth/openrouter.ts``。
    """

    provider_id = "openrouter"
    is_subscription = False
    AUTHORIZE_URL = "https://openrouter.ai/auth"
    KEY_EXCHANGE_URL = "https://openrouter.ai/api/v1/auth/keys"

    def build_authorize_url(
        self,
        *,
        redirect_uri: str,
        state: str = "",
        code_challenge: str,
        **kwargs: Any,
    ) -> str:
        params = {
            "callback_url": redirect_uri,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        return f"{self.AUTHORIZE_URL}?{urlencode(params)}"

    async def exchange_code(
        self,
        *,
        code: str,
        code_verifier: str,
        client: httpx.AsyncClient | None = None,
    ) -> OAuthCredential:
        data = await _post_json(
            self.KEY_EXCHANGE_URL,
            {
                "code": code,
                "code_verifier": code_verifier,
                "code_challenge_method": "S256",
            },
            client=client,
        )
        key = str(data.get("key") or "")
        if not key:
            raise AuthenticationError("OpenRouter OAuth key exchange returned no key")
        return OAuthCredential(
            provider=self.provider_id,
            access=key,
            refresh="",
            expires_at=0.0,  # 永久 key，永不过期
        )

    async def refresh(
        self,
        credential: OAuthCredential,
        *,
        client: httpx.AsyncClient | None = None,
    ) -> OAuthCredential:
        return credential


_OAUTH_FLOWS: dict[str, OAuthFlow] = {
    flow.provider_id: flow
    for flow in (
        AnthropicOAuthFlow(),
        OpenAICodexOAuthFlow(),
        OpenAIChatGPTOAuthFlow(),
        GitHubCopilotOAuthFlow(),
        KimiCodingOAuthFlow(),
        MetaOAuthFlow(),
        XAIOAuthFlow(),
        OpenRouterOAuthFlow(),
    )
}


def get_oauth_flow(provider_id: str) -> OAuthFlow | None:
    """按 Provider ID 获取内置 OAuth 流程定义。"""
    return _OAUTH_FLOWS.get(provider_id)


def register_oauth_flow(flow: OAuthFlow) -> None:
    """注册自定义 OAuth 流程定义。"""
    _OAUTH_FLOWS[flow.provider_id] = flow


def _lock_file_blocking(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX)


def _unlock_file_blocking(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


class CredentialSlotStore:
    """``$FLOWING_CONFIG_HOME/credentials/<slot>.json`` 原子读写与跨进程刷新锁管理器。"""

    def __init__(self, base_dir: Path | None = None) -> None:
        self._base_dir = base_dir
        self._locks: dict[str, asyncio.Lock] = {}

    @property
    def base_dir(self) -> Path:
        return self._base_dir if self._base_dir is not None else default_credentials_dir()

    def slot_path(self, slot: str) -> Path:
        return self.base_dir / f"{_validate_slot_name(slot)}.json"

    def _lock_path(self, slot: str) -> Path:
        return self.base_dir / f"{_validate_slot_name(slot)}.lock"

    def _in_process_lock(self, slot: str) -> asyncio.Lock:
        lock = self._locks.get(slot)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[slot] = lock
        return lock

    def read(self, slot: str) -> OAuthCredential | None:
        path = self.slot_path(slot)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise AuthenticationError(f"Failed to read OAuth credential slot {slot!r}: {exc}") from exc
        if not isinstance(data, dict):
            raise AuthenticationError(f"Invalid OAuth credential slot {slot!r}")
        return OAuthCredential.from_dict(data)

    def write(self, slot: str, credential: OAuthCredential) -> Path:
        path = self.slot_path(slot)
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        payload = json.dumps(credential.to_dict(), ensure_ascii=False, indent=2) + "\n"
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{slot}.", suffix=".tmp")
        try:
            os.chmod(tmp_name, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
        return path

    def delete(self, slot: str) -> None:
        path = self.slot_path(slot)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _assert_provider_match(slot: str, cred: OAuthCredential, flow: OAuthFlow) -> None:
        if cred.provider and flow.provider_id and cred.provider != flow.provider_id:
            raise AuthenticationError(
                f"OAuth credential slot {slot!r} belongs to provider {cred.provider!r}, "
                f"expected {flow.provider_id!r}"
            )

    async def resolve_credential(
        self,
        slot: str,
        flow: OAuthFlow,
        *,
        force_refresh: bool = False,
        client: httpx.AsyncClient | None = None,
    ) -> OAuthCredential:
        """读取并在需要时刷新槽位凭证（双重检查 + 跨进程文件锁 + 刷新屏蔽取消）。"""
        cred = self.read(slot)
        if cred is None or not cred.access:
            raise AuthenticationError(
                f"OAuth credential slot {slot!r} is missing or empty; please sign in first"
            )
        self._assert_provider_match(slot, cred, flow)
        if not force_refresh and not cred.needs_refresh(flow.refresh_skew_seconds):
            return cred
        prior_access = cred.access

        async with self._in_process_lock(slot):
            # 进程内二次检查：若并发请求已刷新则直接复用新令牌
            current = self.read(slot)
            if current is None or not current.access:
                raise AuthenticationError(f"OAuth credential slot {slot!r} is missing or empty")
            self._assert_provider_match(slot, current, flow)
            if current.access != prior_access and not current.needs_refresh(flow.refresh_skew_seconds):
                return current
            if not force_refresh and not current.needs_refresh(flow.refresh_skew_seconds):
                return current

            return await asyncio.shield(
                self._locked_refresh(
                    slot, flow, force_refresh=force_refresh, prior_access=prior_access, client=client
                )
            )

    async def _locked_refresh(
        self,
        slot: str,
        flow: OAuthFlow,
        *,
        force_refresh: bool,
        prior_access: str,
        client: httpx.AsyncClient | None,
    ) -> OAuthCredential:
        lock_file = self._lock_path(slot)
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock_file, "a+", encoding="utf-8")
        try:
            await asyncio.to_thread(_lock_file_blocking, fh.fileno())
            # 跨进程二次检查：可能已被另一进程刚刷新落盘
            current = self.read(slot)
            if current is None or not current.access:
                raise AuthenticationError(f"OAuth credential slot {slot!r} is missing or empty")
            self._assert_provider_match(slot, current, flow)
            if current.access != prior_access and not current.needs_refresh(flow.refresh_skew_seconds):
                return current
            if not force_refresh and not current.needs_refresh(flow.refresh_skew_seconds):
                return current
            updated = await flow.refresh(current, client=client)
            self._assert_provider_match(slot, updated, flow)
            self.write(slot, updated)
            return updated
        finally:
            try:
                _unlock_file_blocking(fh.fileno())
            finally:
                fh.close()


_DEFAULT_SLOT_STORE = CredentialSlotStore()


def default_slot_store() -> CredentialSlotStore:
    return _DEFAULT_SLOT_STORE


async def _send_oauth_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    form_body: dict[str, str] | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    try:
        if client is not None:
            resp = await client.request(method, url, json=json_body, data=form_body, headers=headers)
        else:
            async with httpx.AsyncClient(timeout=DEFAULT_REFRESH_TIMEOUT_SECONDS) as c:
                resp = await c.request(method, url, json=json_body, data=form_body, headers=headers)
    except httpx.TimeoutException as exc:
        raise ProviderTimeoutError(f"OAuth token request timed out: {exc}") from exc
    except ssl.SSLError as exc:
        raise NetworkError(f"OAuth token request TLS failure: {exc}") from exc
    except httpx.TransportError as exc:
        raise NetworkError(f"OAuth token request network failure: {exc}") from exc
    return _parse_oauth_response(resp)


async def _post_json(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    req_headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    return await _send_oauth_request("POST", url, headers=req_headers, json_body=payload, client=client)


async def _post_form(
    url: str,
    payload: dict[str, str],
    *,
    headers: dict[str, str] | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    req_headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept": "application/json",
    }
    if headers:
        req_headers.update(headers)
    return await _send_oauth_request("POST", url, headers=req_headers, form_body=payload, client=client)


async def _get_json(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    return await _send_oauth_request("GET", url, headers=headers, client=client)


def _parse_oauth_response(resp: httpx.Response) -> dict[str, Any]:
    if resp.status_code >= 400:
        raise AuthenticationError(
            f"OAuth token request failed with HTTP {resp.status_code}: {resp.text[:300]}"
        )
    try:
        data = resp.json()
    except ValueError as exc:
        raise AuthenticationError(f"OAuth endpoint returned invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise AuthenticationError("OAuth endpoint returned non-object JSON payload")
    return data
