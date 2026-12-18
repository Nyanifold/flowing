"""``flowing.interfaces._http_security`` —— serve / web 共享的 HTTP 安全基线中间件。

借鉴 ``pi``（Host/Fetch-Metadata/默认安全头）、``deepseek-harness``
（Origin 权威域校验与 Cookie 交换）及 ``kimi-code``（Bearer 校验与
``FLOWING_ALLOWED_HOSTS`` 配置），在最小依赖下为本地/内网 HTTP API
提供 DNS Rebinding、CSRF、跨站读取与点击劫持防护：

- 默认绑定 ``127.0.0.1`` 且未配置 token 时，本地工具（curl / httpx /
  本机浏览器）零摩擦直连；
- 若配置了 ``auth_token``（或环境变量 ``FLOWING_SERVE_TOKEN``），除
  ``GET /healthz`` 外所有端点要求 ``Authorization: Bearer <token>``
  或合法签名 Cookie（``GET /?token=<t>`` 自动换发 ``HttpOnly;
  SameSite=Strict`` Cookie）。
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import os
import urllib.parse
from collections.abc import Iterable

from aiohttp import web

AUTH_COOKIE_NAME = "flowing_auth"
_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _json_error(status: int, code: str, message: str) -> web.Response:
    import json

    return web.Response(
        text=json.dumps({"error": message}, ensure_ascii=False),
        status=status,
        content_type="application/json",
        headers={"X-Error-Code": code},
    )


def _strip_host_port(raw: str) -> str | None:
    """从 Host / Origin netloc 提取规范化 hostname（小写、去方括号与端口）。

    包含 userinfo（``@``）、控制字符或非法结构时返回 ``None``。
    """
    value = raw.strip()
    if not value or any(ord(c) < 0x20 or c.isspace() for c in value):
        return None
    if "@" in value:
        return None
    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            return None
        host = value[1:end]
        rest = value[end + 1:]
        if rest and not (rest.startswith(":") and rest[1:].isdigit()):
            return None
        return host.lower()
    if value.count(":") > 1:
        # 未加方括号的 IPv6 字面量（正常 HTTP Host 不会出现，兼容处理）
        return value.lower()
    if ":" in value:
        host, port = value.rsplit(":", 1)
        if not port.isdigit():
            return None
        return host.lower()
    return value.lower()


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _parse_allowed_hosts(bind_host: str | None, extra: Iterable[str] | None = None) -> tuple[str, ...]:
    hosts: list[str] = []
    if bind_host:
        norm = _strip_host_port(bind_host)
        if norm and norm not in ("0.0.0.0", "::"):
            hosts.append(norm)
    env_raw = os.environ.get("FLOWING_ALLOWED_HOSTS", "")
    for item in env_raw.split(","):
        s = item.strip().lower()
        if s:
            hosts.append(s)
    if extra:
        for item in extra:
            s = item.strip().lower()
            if s:
                hosts.append(s)
    return tuple(dict.fromkeys(hosts))


def is_wildcard_host(host: str) -> bool:
    return host.strip() in ("0.0.0.0", "::", "")


def resolve_auth_token(explicit: str | None = None) -> str | None:
    if explicit is not None:
        return explicit or None
    env = os.environ.get("FLOWING_SERVE_TOKEN", "").strip()
    return env or None


def make_cookie_value(token: str) -> str:
    """派生与原始 token 绑定的 Cookie 值（避免直接把 token 落入 Cookie 明文）。"""
    return hmac.new(token.encode("utf-8"), b"flowing-auth-cookie-v1", hashlib.sha256).hexdigest()


def is_host_allowed(
    host_header: str,
    *,
    allowed_hosts: tuple[str, ...],
    allow_any_ip: bool = False,
) -> bool:
    host = _strip_host_port(host_header)
    if host is None:
        return False
    if host in _LOOPBACK_HOSTS or host.endswith(".localhost"):
        return True
    if host in allowed_hosts:
        return True
    for pattern in allowed_hosts:
        if pattern.startswith(".") and (host == pattern[1:] or host.endswith(pattern)):
            return True
    if allow_any_ip and _is_ip_literal(host):
        return True
    return False


def _origin_matches_host(origin: str, host_header: str) -> bool:
    origin_s = origin.strip()
    if origin_s.lower() == "null":
        return False
    try:
        parsed = urllib.parse.urlsplit(origin_s)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    origin_host = _strip_host_port(parsed.netloc)
    req_host = _strip_host_port(host_header)
    if origin_host is None or req_host is None:
        return False
    # 同权威域匹配（主机名 + 端口一致；忽略默认端口差异）
    default_port = 443 if parsed.scheme == "https" else 80
    origin_port = parsed.port or default_port
    req_port = None
    if host_header.startswith("["):
        end = host_header.find("]")
        if end >= 0 and host_header[end + 1:].startswith(":"):
            req_port = int(host_header[end + 2:])
    elif host_header.count(":") == 1:
        port_s = host_header.rsplit(":", 1)[1]
        if port_s.isdigit():
            req_port = int(port_s)
    if req_port is None:
        req_port = default_port
    return origin_host == req_host and origin_port == req_port


def _is_authorized(request: web.Request, token: str) -> bool:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        candidate = auth[7:].strip()
        if candidate and hmac.compare_digest(candidate, token):
            return True
    cookie_val = request.cookies.get(AUTH_COOKIE_NAME, "")
    if cookie_val and hmac.compare_digest(cookie_val, make_cookie_value(token)):
        return True
    return False


def build_security_middlewares(
    *,
    bind_host: str | None = "127.0.0.1",
    auth_token: str | None = None,
    allowed_hosts: Iterable[str] | None = None,
) -> list:
    """构建 Host 校验、CSRF 围栏、可选鉴权与安全响应头中间件列表。"""
    resolved_token = resolve_auth_token(auth_token)
    extra_hosts = _parse_allowed_hosts(bind_host, allowed_hosts)
    disable_host_check = os.environ.get("FLOWING_DISABLE_HOST_CHECK", "") == "1"
    # 绑定通配地址时允许任意 IP 字面量（非域名），仍拦截未知域名防 DNS Rebinding
    allow_any_ip = bool(bind_host and is_wildcard_host(bind_host))

    @web.middleware
    async def _security_middleware(request: web.Request, handler):
        # 1. Host 头校验（防 DNS Rebinding）
        raw_hosts = request.headers.getall("Host", [])
        if len(raw_hosts) > 1:
            return _json_error(403, "invalid_host", "multiple Host headers are not allowed")
        host_header = raw_hosts[0] if raw_hosts else ""
        if not disable_host_check and host_header:
            if not is_host_allowed(
                host_header,
                allowed_hosts=extra_hosts,
                allow_any_ip=allow_any_ip,
            ):
                return _json_error(403, "untrusted_host", f"untrusted Host header: {host_header}")

        # 2. Fetch Metadata & Origin CSRF 围栏（仅拦截浏览器跨站写请求；无 Origin 的 CLI/httpx 放行）
        if request.method in _UNSAFE_METHODS:
            fetch_site = request.headers.get("Sec-Fetch-Site", "").strip().lower()
            if fetch_site == "cross-site":
                return _json_error(403, "cross_site_forbidden", "cross-site requests are not allowed")
            origin = request.headers.get("Origin")
            if origin is not None and host_header:
                if not _origin_matches_host(origin, host_header):
                    return _json_error(403, "origin_mismatch", "request Origin does not match Host")

        # 3. 可选 Bearer / Cookie 鉴权（/healthz 免鉴权）
        if resolved_token and request.path != "/healthz":
            # 浏览器首跳：GET /?token=<t> 换发 HttpOnly SameSite=Strict Cookie 后重定向去 token
            if request.method == "GET" and request.path == "/":
                q_token = request.query.get("token", "")
                if q_token and hmac.compare_digest(q_token, resolved_token):
                    resp = web.HTTPFound("/")
                    resp.set_cookie(
                        AUTH_COOKIE_NAME,
                        make_cookie_value(resolved_token),
                        httponly=True,
                        samesite="Strict",
                        path="/",
                        secure=request.secure,
                        max_age=30 * 24 * 3600,
                    )
                    return resp
            if not _is_authorized(request, resolved_token):
                return _json_error(401, "unauthorized", "authentication required")

        response = await handler(request)

        # 4. 默认安全响应头
        headers = response.headers
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("Referrer-Policy", "no-referrer")
        headers.setdefault("X-Frame-Options", "DENY")
        if request.path != "/" and not request.path.startswith("/assets/"):
            headers.setdefault("Cache-Control", "no-store")
        return response

    return [_security_middleware]
